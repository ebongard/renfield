"""Tests for the per-turn privacy object and the turn-privacy hook events.

Every behaviour is paired with a negative control: the same setup with the one
condition flipped must produce the opposite result, so a test that passes for
the wrong reason fails its control.
"""

import asyncio
import dataclasses
import time

import pytest
from loguru import logger

from services import turn_privacy
from services.turn_privacy import TurnContext, TurnPrivacy, open_turn
from utils import hooks
from utils.hooks import (
    HOOK_EVENTS,
    _register_dedicated_hook,
    clear_hooks,
    is_local_only,
    on_clear_hooks,
    register_hook,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate_hooks():
    clear_hooks()
    yield
    clear_hooks()


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setattr(turn_privacy.settings, "turn_privacy_enabled", True)


@pytest.fixture
def flag_off(monkeypatch):
    monkeypatch.setattr(turn_privacy.settings, "turn_privacy_enabled", False)


def _turn(state=TurnPrivacy.UNKNOWN):
    return TurnContext(channel="web", session_id="s-1", user_id=7, state=state)


async def _open(**overrides):
    kwargs = dict(
        channel="web", session_id="s-1", user_id=7, message="hello", lang="de",
    )
    kwargs.update(overrides)
    return await open_turn(**kwargs)


# --- transitions ---------------------------------------------------------


class TestTransitions:
    def test_default_state_is_unknown(self):
        turn = _turn()
        assert turn.state is TurnPrivacy.UNKNOWN
        assert not turn.is_private_turn

    def test_private_turn_stays_private_on_mark_normal(self):
        turn = _turn()
        turn.mark_private(source="test")
        turn.mark_normal()
        assert turn.state is TurnPrivacy.PRIVATE
        assert turn.is_private_turn

    def test_control_unknown_turn_becomes_normal(self):
        turn = _turn()
        turn.mark_normal()
        assert turn.state is TurnPrivacy.NORMAL
        assert not turn.is_private_turn

    def test_normal_turn_can_still_become_private(self):
        turn = _turn()
        turn.mark_normal()
        turn.mark_private(source="test")
        assert turn.is_private_turn

    def test_direct_assignment_cannot_leave_private(self):
        turn = _turn(TurnPrivacy.PRIVATE)
        with pytest.raises(ValueError):
            turn.state = TurnPrivacy.NORMAL
        assert turn.is_private_turn

    def test_control_direct_assignment_from_unknown_is_allowed(self):
        turn = _turn()
        turn.state = TurnPrivacy.NORMAL
        assert turn.state is TurnPrivacy.NORMAL

    def test_identity_semantics(self):
        assert _turn() != _turn()
        same = _turn()
        assert same == same

    def test_mark_private_logs_only_the_source_code(self):
        lines: list[str] = []
        sink = logger.add(lambda m: lines.append(str(m)), level="INFO")
        try:
            turn = _turn()
            turn.mark_private(source="classifier my secret words")
        finally:
            logger.remove(sink)
        joined = "\n".join(lines)
        assert "turn marked private" in joined
        # Spaces are replaced, so a sentence cannot pass as a source code.
        assert "my secret words" not in joined
        assert "classifier_my_secret_words" in joined


# --- open_turn: flag ----------------------------------------------------------


class TestOpenTurnFlag:
    async def test_flag_off_calls_no_hook(self, flag_off):
        calls = []

        async def classifier(**kwargs):
            calls.append(kwargs)
            return "private"

        register_hook("classify_turn", classifier, local_only=True)
        turn = await _open()
        assert calls == []
        assert turn.state is TurnPrivacy.UNKNOWN

    async def test_control_flag_on_calls_the_hook(self, flag_on):
        calls = []

        async def classifier(**kwargs):
            calls.append(kwargs)
            return "private"

        register_hook("classify_turn", classifier, local_only=True)
        turn = await _open()
        assert len(calls) == 1
        assert calls[0]["turn"] is turn
        assert set(calls[0]) == {
            "turn", "message", "user_id", "session_id", "channel", "lang",
        }
        assert turn.is_private_turn

    async def test_sticky_private_is_honoured_with_flag_off(self, flag_off):
        calls = []

        async def classifier(**kwargs):
            calls.append(kwargs)
            return "normal"

        register_hook("classify_turn", classifier, local_only=True)
        turn = await _open(sticky_private=True)
        assert turn.is_private_turn
        assert calls == []

    async def test_control_sticky_private_with_flag_on_skips_classifier(self, flag_on):
        calls = []

        async def classifier(**kwargs):
            calls.append(kwargs)
            return "normal"

        register_hook("classify_turn", classifier, local_only=True)
        sticky = await _open(sticky_private=True)
        assert sticky.is_private_turn and calls == []
        not_sticky = await _open()
        assert not_sticky.state is TurnPrivacy.NORMAL and len(calls) == 1


# --- open_turn: classification ---------------------------------------------------


class TestOpenTurnClassification:
    async def test_classifier_error_makes_turn_private(self, flag_on):
        async def broken(**_):
            raise RuntimeError("boom")

        register_hook("classify_turn", broken, local_only=True)
        assert (await _open()).is_private_turn

    async def test_control_classifier_returning_none_leaves_unknown(self, flag_on):
        async def silent(**_):
            return None

        register_hook("classify_turn", silent, local_only=True)
        assert (await _open()).state is TurnPrivacy.UNKNOWN

    async def test_error_wins_over_normal_answers(self, flag_on):
        async def normal(**_):
            return "normal"

        async def broken(**_):
            raise RuntimeError("boom")

        register_hook("classify_turn", normal, local_only=True)
        register_hook("classify_turn", broken, local_only=True)
        assert (await _open()).is_private_turn

    async def test_all_normal_makes_turn_normal(self, flag_on):
        async def a(**_):
            return "normal"

        async def b(**_):
            return TurnPrivacy.NORMAL

        async def abstain(**_):
            return None

        for fn in (a, b, abstain):
            register_hook("classify_turn", fn, local_only=True)
        assert (await _open()).state is TurnPrivacy.NORMAL

    async def test_control_one_private_among_normal_makes_turn_private(self, flag_on):
        async def a(**_):
            return "normal"

        async def b(**_):
            return "private"

        async def c(**_):
            return "normal"

        for fn in (a, b, c):
            register_hook("classify_turn", fn, local_only=True)
        assert (await _open()).is_private_turn

    async def test_no_classifier_leaves_unknown(self, flag_on):
        assert (await _open()).state is TurnPrivacy.UNKNOWN

    async def test_malformed_answer_makes_turn_private(self, flag_on):
        async def odd(**_):
            return {"verdict": "normal"}

        register_hook("classify_turn", odd, local_only=True)
        assert (await _open()).is_private_turn

    async def test_control_explicit_unknown_is_an_abstention(self, flag_on):
        async def unsure(**_):
            return "unknown"

        async def normal(**_):
            return "normal"

        register_hook("classify_turn", unsure, local_only=True)
        register_hook("classify_turn", normal, local_only=True)
        assert (await _open()).state is TurnPrivacy.NORMAL

    async def test_handler_marking_private_itself_is_kept(self, flag_on):
        async def marks(*, turn, **_):
            turn.mark_private(source="test_handler")
            return None

        async def normal(**_):
            return "normal"

        register_hook("classify_turn", marks, local_only=True)
        register_hook("classify_turn", normal, local_only=True)
        assert (await _open()).is_private_turn


# --- hook registry: events + local_only ------------------------------------------


class TestHookRegistry:
    def test_turn_privacy_events_are_declared(self):
        assert {"classify_turn", "tool_policy"} <= HOOK_EVENTS

    def test_control_unknown_event_still_rejected(self):
        async def fn(**_):
            return None

        with pytest.raises(ValueError):
            register_hook("classify_turns", fn)

    def test_local_only_is_stored_and_queryable(self):
        async def local(**_):
            return None

        register_hook("retrieve_context", local, local_only=True)
        assert is_local_only("retrieve_context", local)

    def test_control_default_is_not_local_only(self):
        async def remote(**_):
            return None

        register_hook("retrieve_context", remote)
        assert not is_local_only("retrieve_context", remote)

    def test_local_only_is_per_event(self):
        async def fn(**_):
            return None

        register_hook("retrieve_context", fn, local_only=True)
        register_hook("post_message", fn)
        assert is_local_only("retrieve_context", fn)
        assert not is_local_only("post_message", fn)

    def test_unregistered_handler_is_not_local_only(self):
        from utils.hooks import _hooks

        async def fn(**_):
            return None

        register_hook("retrieve_context", fn, local_only=True)
        _hooks["retrieve_context"].remove(fn)
        assert not is_local_only("retrieve_context", fn)

    def test_reregistration_without_mark_drops_it(self):
        from utils.hooks import _hooks

        async def fn(**_):
            return None

        register_hook("retrieve_context", fn, local_only=True)
        _hooks["retrieve_context"].remove(fn)
        register_hook("retrieve_context", fn)
        assert not is_local_only("retrieve_context", fn)

    def test_clear_hooks_drops_local_only_marks(self):
        async def fn(**_):
            return None

        from utils import hooks

        register_hook("retrieve_context", fn, local_only=True)
        assert hooks._hook_local_only
        clear_hooks()
        assert not hooks._hook_local_only


# --- registration rule: classify_turn / tool_policy must be local_only -------


async def _noop(**_):
    return None


class TestLocalOnlyRequired:
    @pytest.mark.parametrize("event", ["classify_turn", "tool_policy"])
    def test_unmarked_handler_is_refused(self, event):
        with pytest.raises(ValueError, match="local_only=True"):
            register_hook(event, _noop)
        assert not hooks.is_hook_registered(event, _noop)

    @pytest.mark.parametrize("event", ["classify_turn", "tool_policy"])
    def test_control_marked_handler_registers(self, event):
        register_hook(event, _noop, local_only=True)
        assert hooks.is_hook_registered(event, _noop)
        assert is_local_only(event, _noop)

    @pytest.mark.parametrize("event", ["classify_turn", "tool_policy"])
    def test_explicit_false_is_refused_too(self, event):
        with pytest.raises(ValueError, match="local_only"):
            register_hook(event, _noop, local_only=False)

    def test_rule_is_scoped_to_the_two_events(self):
        register_hook("retrieve_context", _noop)
        assert hooks.is_hook_registered("retrieve_context", _noop)
        assert not is_local_only("retrieve_context", _noop)

    def test_dedicated_refusal_wins_even_with_mark(self):
        with pytest.raises(ValueError, match="register_obligation_source"):
            register_hook("collect_obligations", _noop, local_only=True)
        assert not hooks.is_hook_registered("collect_obligations", _noop)

    def test_control_normal_event_with_mark_registers(self):
        register_hook("post_message", _noop, local_only=True)
        assert is_local_only("post_message", _noop)

    def test_dedicated_path_never_carries_a_mark(self):
        register_hook("retrieve_context", _noop, local_only=True)
        _register_dedicated_hook("collect_obligations", _noop)
        assert hooks.is_hook_registered("collect_obligations", _noop)
        assert not is_local_only("collect_obligations", _noop)
        # Control: the mark on the other event is untouched.
        assert is_local_only("retrieve_context", _noop)


class TestClearHooksResetsMarks:
    def test_clear_resets_marks_and_runs_callbacks(self):
        calls = []

        def reset():
            calls.append(1)

        on_clear_hooks(reset)
        try:
            register_hook("classify_turn", _noop, local_only=True)
            clear_hooks()
            assert calls == [1]
            assert not is_local_only("classify_turn", _noop)
            assert not hooks._hook_local_only
            register_hook("retrieve_context", _noop)
            assert not is_local_only("retrieve_context", _noop)
            register_hook("retrieve_context", _noop, local_only=True)
            assert is_local_only("retrieve_context", _noop)
        finally:
            hooks._clear_callbacks.remove(reset)

    def test_control_without_clear_the_mark_stays(self):
        register_hook("classify_turn", _noop, local_only=True)
        assert is_local_only("classify_turn", _noop)
        assert hooks._hook_local_only


# --- classification time bound ----------------------------------------------


def _capture_info():
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="INFO")
    return lines, sink


class TestClassifyTimeout:
    @staticmethod
    def _slow(delay, state):
        async def classifier(**_):
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                state["cancelled"] = True
                raise
            state["finished"] = True
            return "normal"

        return classifier

    async def test_classifier_past_timeout_makes_turn_private(self, flag_on, monkeypatch):
        monkeypatch.setattr(turn_privacy, "CLASSIFY_TIMEOUT_SECONDS", 0.01)
        state: dict = {}
        register_hook("classify_turn", self._slow(1.0, state), local_only=True)
        lines, sink = _capture_info()
        start = time.monotonic()
        try:
            turn = await _open()
        finally:
            logger.remove(sink)
        elapsed = time.monotonic() - start
        assert turn.is_private_turn
        assert elapsed < 0.5  # the bound cut the 1 s classifier short
        assert state == {"cancelled": True}
        assert any("source=classifier_timeout" in line for line in lines)

    async def test_control_same_classifier_within_timeout_is_normal(self, flag_on, monkeypatch):
        monkeypatch.setattr(turn_privacy, "CLASSIFY_TIMEOUT_SECONDS", 5.0)
        state: dict = {}
        register_hook("classify_turn", self._slow(0.02, state), local_only=True)
        turn = await _open()
        assert turn.state is TurnPrivacy.NORMAL
        assert state == {"finished": True}

    async def test_flag_off_does_not_call_slow_classifier(self, flag_off, monkeypatch):
        monkeypatch.setattr(turn_privacy, "CLASSIFY_TIMEOUT_SECONDS", 0.01)
        state: dict = {}
        register_hook("classify_turn", self._slow(1.0, state), local_only=True)
        start = time.monotonic()
        turn = await _open()
        assert time.monotonic() - start < 0.5
        assert turn.state is TurnPrivacy.UNKNOWN
        assert state == {}

    def test_default_bound_is_five_seconds(self):
        assert turn_privacy.CLASSIFY_TIMEOUT_SECONDS == 5.0


# --- log hygiene, replace(), sticky short-circuit ---------------------------


class TestLogAndStateEdges:
    def test_channel_is_reduced_to_a_short_code_in_the_log(self):
        channel = "web\nINJECT " + "x" * 40 + " secret text"
        lines, sink = _capture_info()
        try:
            TurnContext(channel=channel, session_id="s-1", user_id=7).mark_private(
                source="test",
            )
        finally:
            logger.remove(sink)
        [line] = [line for line in lines if "turn marked private" in line]
        assert "\n" not in line
        assert "secret" not in line
        logged = line.split("channel=", 1)[1].rstrip(")")
        assert len(logged) <= 40
        assert logged.startswith("web_INJECT_")

    def test_control_clean_channel_is_logged_verbatim(self):
        lines, sink = _capture_info()
        try:
            _turn().mark_private(source="test")
        finally:
            logger.remove(sink)
        assert any("channel=web)" in line for line in lines)

    def test_second_mark_private_logs_nothing(self):
        turn = _turn()
        lines, sink = _capture_info()
        try:
            turn.mark_private(source="first")
            turn.mark_private(source="second")
        finally:
            logger.remove(sink)
        marks = [line for line in lines if "turn marked private" in line]
        # Control within the test: the first mark did log.
        assert len(marks) == 1 and "source=first" in marks[0]
        assert turn.is_private_turn

    def test_empty_codes_are_named_unspecified(self):
        assert turn_privacy._safe_code("") == "unspecified"

    def test_replace_leaves_the_private_original_private(self):
        original = _turn()
        original.mark_private(source="test")
        copy = dataclasses.replace(original, state=TurnPrivacy.NORMAL)
        assert original.is_private_turn
        assert copy is not original
        assert copy.state is TurnPrivacy.NORMAL

    def test_string_state_is_coerced_and_invalid_raises(self):
        turn = _turn()
        turn.state = "private"
        assert turn.state is TurnPrivacy.PRIVATE
        with pytest.raises(ValueError):
            _turn().state = "secret"

    async def test_sticky_short_circuits_before_a_raising_classifier(self, flag_on):
        calls = []

        async def broken(**_):
            calls.append(1)
            raise RuntimeError("boom")

        register_hook("classify_turn", broken, local_only=True)
        lines, sink = _capture_info()
        try:
            turn = await _open(sticky_private=True)
        finally:
            logger.remove(sink)
        assert turn.is_private_turn
        assert calls == []
        assert any("source=sticky" in line for line in lines)
        # Control: without sticky the raising classifier runs and decides.
        lines, sink = _capture_info()
        try:
            turn = await _open()
        finally:
            logger.remove(sink)
        assert turn.is_private_turn and calls == [1]
        assert any("source=classifier_error" in line for line in lines)


# --- tester edges: every fail-closed source, cancellation, registry identity ---


async def _private_source_of(**overrides) -> tuple[TurnContext, list[str]]:
    lines, sink = _capture_info()
    try:
        turn = await _open(**overrides)
    finally:
        logger.remove(sink)
    return turn, [line for line in lines if "turn marked private" in line]


class TestFailClosedSources:
    """Each private outcome names its own source; a normal outcome logs none."""

    @pytest.mark.parametrize(
        ("answer", "source"),
        [
            ("private", "classifier"),
            (TurnPrivacy.PRIVATE, "classifier"),
            ({"verdict": "normal"}, "classifier_malformed"),
        ],
    )
    async def test_private_outcome_logs_its_source(self, flag_on, answer, source):
        async def classifier(**_):
            return answer

        register_hook("classify_turn", classifier, local_only=True)
        turn, marks = await _private_source_of()
        assert turn.is_private_turn
        assert len(marks) == 1 and f"source={source}," in marks[0]

    async def test_control_normal_outcome_logs_no_private_mark(self, flag_on):
        async def classifier(**_):
            return "normal"

        register_hook("classify_turn", classifier, local_only=True)
        turn, marks = await _private_source_of()
        assert turn.state is TurnPrivacy.NORMAL
        assert marks == []

    @pytest.mark.parametrize(
        "answer",
        [1, 0, True, False, ["normal"], "PRIVATE", "Normal", "normal ", b"normal", 0.5],
    )
    async def test_any_unrecognised_answer_is_private(self, flag_on, answer):
        async def classifier(**_):
            return answer

        register_hook("classify_turn", classifier, local_only=True)
        turn, marks = await _private_source_of()
        assert turn.is_private_turn
        assert "source=classifier_malformed," in marks[0]

    async def test_control_exact_lowercase_answer_is_recognised(self, flag_on):
        async def classifier(**_):
            return "normal"

        register_hook("classify_turn", classifier, local_only=True)
        assert (await _open()).state is TurnPrivacy.NORMAL

    async def test_handler_raising_timeout_error_is_an_error_not_a_timeout(
        self, flag_on,
    ):
        # A TimeoutError raised INSIDE a handler is caught by
        # run_hooks_with_errors; it must not be mistaken for the round bound.
        async def classifier(**_):
            raise TimeoutError("upstream slow")

        register_hook("classify_turn", classifier, local_only=True)
        turn, marks = await _private_source_of()
        assert turn.is_private_turn
        assert "source=classifier_error," in marks[0]
        assert "classifier_timeout" not in marks[0]


class TestTimeoutDiscardsPartialAnswers:
    async def test_normal_then_hanging_classifier_is_private(self, flag_on, monkeypatch):
        monkeypatch.setattr(turn_privacy, "CLASSIFY_TIMEOUT_SECONDS", 0.05)

        async def quick_normal(**_):
            return "normal"

        async def hangs(**_):
            await asyncio.sleep(5)
            return "normal"

        register_hook("classify_turn", quick_normal, local_only=True)
        register_hook("classify_turn", hangs, local_only=True)
        turn, marks = await _private_source_of()
        # The finished "normal" answer must not survive a timed-out round.
        assert turn.is_private_turn
        assert "source=classifier_timeout," in marks[0]

    async def test_control_normal_then_quick_classifier_is_normal(self, flag_on, monkeypatch):
        monkeypatch.setattr(turn_privacy, "CLASSIFY_TIMEOUT_SECONDS", 0.5)

        async def quick_normal(**_):
            return "normal"

        async def quick_abstain(**_):
            await asyncio.sleep(0.01)
            return None

        register_hook("classify_turn", quick_normal, local_only=True)
        register_hook("classify_turn", quick_abstain, local_only=True)
        turn, marks = await _private_source_of()
        assert turn.state is TurnPrivacy.NORMAL
        assert marks == []


class TestOuterCancellation:
    async def test_cancelling_the_turn_propagates_and_is_not_a_timeout(self, flag_on):
        started = asyncio.Event()

        async def hangs(**_):
            started.set()
            await asyncio.sleep(5)

        register_hook("classify_turn", hangs, local_only=True)
        lines, sink = _capture_info()
        try:
            task = asyncio.create_task(_open())
            await asyncio.wait_for(started.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            logger.remove(sink)
        # A cancelled turn is not swallowed into "private by timeout".
        assert not any("classifier_timeout" in line for line in lines)

    async def test_control_bound_expiry_is_converted_not_propagated(
        self, flag_on, monkeypatch,
    ):
        monkeypatch.setattr(turn_privacy, "CLASSIFY_TIMEOUT_SECONDS", 0.01)

        async def hangs(**_):
            await asyncio.sleep(5)

        register_hook("classify_turn", hangs, local_only=True)
        turn = await _open()  # returns instead of raising
        assert turn.is_private_turn


class TestSwallowedCancellation:
    """A handler that catches the CancelledError of the round bound and
    returns makes ``wait_for`` (Python 3.11) hand back its result instead of
    raising TimeoutError. The clock, not the exception, must decide."""

    @staticmethod
    def _swallows(delay, answer, state):
        async def classifier(**_):
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                state["swallowed"] = True
            return answer

        return classifier

    async def test_late_normal_after_swallowed_cancel_is_private(
        self, flag_on, monkeypatch,
    ):
        monkeypatch.setattr(turn_privacy, "CLASSIFY_TIMEOUT_SECONDS", 0.02)
        state: dict = {}
        register_hook(
            "classify_turn", self._swallows(1.0, "normal", state), local_only=True,
        )
        turn, marks = await _private_source_of()
        assert state == {"swallowed": True}  # the cancel really was swallowed
        assert turn.is_private_turn
        assert len(marks) == 1 and "source=classifier_timeout," in marks[0]

    async def test_control_fast_normal_handler_stays_normal(self, flag_on, monkeypatch):
        monkeypatch.setattr(turn_privacy, "CLASSIFY_TIMEOUT_SECONDS", 0.5)
        state: dict = {}
        register_hook(
            "classify_turn", self._swallows(0.0, "normal", state), local_only=True,
        )
        turn, marks = await _private_source_of()
        assert state == {}
        assert turn.state is TurnPrivacy.NORMAL
        assert marks == []

    async def test_no_handler_starts_after_a_swallowed_cancel(self, flag_on, monkeypatch):
        monkeypatch.setattr(turn_privacy, "CLASSIFY_TIMEOUT_SECONDS", 0.02)
        state: dict = {}
        later_calls = []

        async def later(**_):
            later_calls.append(1)
            await asyncio.sleep(5)  # unbounded once the cancel is spent
            return "normal"

        register_hook(
            "classify_turn", self._swallows(1.0, "normal", state), local_only=True,
        )
        register_hook("classify_turn", later, local_only=True)
        start = time.monotonic()
        turn = await _open()
        assert time.monotonic() - start < 0.5
        assert state == {"swallowed": True}
        assert later_calls == []
        assert turn.is_private_turn

    async def test_control_later_handler_runs_within_the_bound(self, flag_on, monkeypatch):
        monkeypatch.setattr(turn_privacy, "CLASSIFY_TIMEOUT_SECONDS", 0.5)
        state: dict = {}
        later_calls = []

        async def later(**_):
            later_calls.append(1)
            return "normal"

        register_hook(
            "classify_turn", self._swallows(0.0, "normal", state), local_only=True,
        )
        register_hook("classify_turn", later, local_only=True)
        turn = await _open()
        assert later_calls == [1]
        assert turn.state is TurnPrivacy.NORMAL


class TestRunHooksWithErrorsUntil:
    async def test_past_deadline_starts_no_handler(self):
        calls = []

        async def handler(**_):
            calls.append(1)
            return "x"

        register_hook("classify_turn", handler, local_only=True)
        now = asyncio.get_running_loop().time()
        results, errors = await hooks.run_hooks_with_errors_until("classify_turn", now)
        assert (results, errors, calls) == ([], [], [])

    async def test_control_future_deadline_runs_handler(self):
        calls = []

        async def handler(**_):
            calls.append(1)
            return "x"

        register_hook("classify_turn", handler, local_only=True)
        deadline = asyncio.get_running_loop().time() + 60
        results, errors = await hooks.run_hooks_with_errors_until(
            "classify_turn", deadline,
        )
        assert (results, errors, calls) == (["x"], [], [1])


class TestFlagOffTouchesNoHookMachinery:
    async def test_flag_off_never_enters_the_hook_runner(self, flag_off, monkeypatch):
        calls = []

        async def runner(*args, **kwargs):
            calls.append((args, kwargs))
            return [], []

        monkeypatch.setattr(turn_privacy, "run_hooks_with_errors_until", runner)
        turn = await _open()
        assert calls == []
        assert turn.state is TurnPrivacy.UNKNOWN

    async def test_control_flag_on_enters_the_hook_runner_once(self, flag_on, monkeypatch):
        calls = []

        async def runner(*args, **kwargs):
            calls.append((args, kwargs))
            return [], []

        monkeypatch.setattr(turn_privacy, "run_hooks_with_errors_until", runner)
        turn = await _open(message="invented text")
        assert len(calls) == 1
        assert calls[0][0][0] == "classify_turn"
        assert calls[0][1]["message"] == "invented text"
        assert turn.state is TurnPrivacy.UNKNOWN

    def test_setting_defaults_to_off(self):
        from utils.config import Settings

        assert Settings.model_fields["turn_privacy_enabled"].default is False

    def test_control_env_switches_it_on(self, monkeypatch):
        from utils.config import Settings

        monkeypatch.setenv("TURN_PRIVACY_ENABLED", "true")
        assert Settings().turn_privacy_enabled is True
        monkeypatch.setenv("TURN_PRIVACY_ENABLED", "false")
        assert Settings().turn_privacy_enabled is False


class TestLocalOnlyIdentity:
    def test_stale_mark_under_a_reused_id_is_not_trusted(self):
        async def registered(**_):
            return None

        async def other(**_):
            return None

        register_hook("retrieve_context", registered)
        # Simulate id reuse: a mark under the same key that points at a
        # DIFFERENT function object must not vouch for the registered one.
        hooks._hook_local_only[("retrieve_context", id(registered))] = other
        assert not is_local_only("retrieve_context", registered)

    def test_control_mark_pointing_at_the_function_itself_is_trusted(self):
        async def registered(**_):
            return None

        register_hook("retrieve_context", registered)
        hooks._hook_local_only[("retrieve_context", id(registered))] = registered
        assert is_local_only("retrieve_context", registered)

    def test_query_for_an_event_without_handlers_is_false_and_side_effect_free(self):
        assert not is_local_only("post_message", _noop)
        assert not is_local_only("no_such_event", _noop)
        assert "post_message" not in hooks._hooks
        assert "no_such_event" not in hooks._hooks

    def test_duplicate_registration_last_unmarked_drops_the_mark(self):
        register_hook("retrieve_context", _noop, local_only=True)
        register_hook("retrieve_context", _noop)
        # Fail-closed: the latest registration said "not local".
        assert not is_local_only("retrieve_context", _noop)

    def test_control_duplicate_registration_last_marked_keeps_the_mark(self):
        register_hook("retrieve_context", _noop)
        register_hook("retrieve_context", _noop, local_only=True)
        assert is_local_only("retrieve_context", _noop)

    def test_priority_and_mark_coexist(self):
        async def late(**_):
            return None

        async def early(**_):
            return None

        register_hook("classify_turn", late, priority=10, local_only=True)
        register_hook("classify_turn", early, local_only=True)
        assert hooks.get_hook_handlers("classify_turn") == [early, late]
        assert is_local_only("classify_turn", late)
        assert is_local_only("classify_turn", early)

    def test_refused_registration_leaves_no_mark_or_priority(self):
        with pytest.raises(ValueError):
            register_hook("tool_policy", _noop, priority=7)
        assert ("tool_policy", id(_noop)) not in hooks._hook_priorities
        assert ("tool_policy", id(_noop)) not in hooks._hook_local_only
        assert not hooks.has_hook("tool_policy")

    @pytest.mark.parametrize("event", ["classify_turn", "tool_policy"])
    def test_dedicated_path_is_no_bypass_of_the_local_only_rule(self, event):
        # _register_dedicated_hook skips register_hook's checks; it must
        # refuse every event that has no dedicated registration.
        with pytest.raises(ValueError, match="no dedicated registration"):
            _register_dedicated_hook(event, _noop)
        assert not hooks.is_hook_registered(event, _noop)
