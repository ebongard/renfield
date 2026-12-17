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
