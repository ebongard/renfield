"""Tests for the per-turn privacy object and the turn-privacy hook events.

Every behaviour is paired with a negative control: the same setup with the one
condition flipped must produce the opposite result, so a test that passes for
the wrong reason fails its control.
"""

import pytest

from services import turn_privacy
from services.turn_privacy import TurnContext, TurnPrivacy, open_turn
from utils.hooks import (
    HOOK_EVENTS,
    clear_hooks,
    is_local_only,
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
        from loguru import logger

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

        register_hook("classify_turn", classifier)
        turn = await _open()
        assert calls == []
        assert turn.state is TurnPrivacy.UNKNOWN

    async def test_control_flag_on_calls_the_hook(self, flag_on):
        calls = []

        async def classifier(**kwargs):
            calls.append(kwargs)
            return "private"

        register_hook("classify_turn", classifier)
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

        register_hook("classify_turn", classifier)
        turn = await _open(sticky_private=True)
        assert turn.is_private_turn
        assert calls == []

    async def test_control_sticky_private_with_flag_on_skips_classifier(self, flag_on):
        calls = []

        async def classifier(**kwargs):
            calls.append(kwargs)
            return "normal"

        register_hook("classify_turn", classifier)
        sticky = await _open(sticky_private=True)
        assert sticky.is_private_turn and calls == []
        not_sticky = await _open()
        assert not_sticky.state is TurnPrivacy.NORMAL and len(calls) == 1


# --- open_turn: classification ---------------------------------------------------


class TestOpenTurnClassification:
    async def test_classifier_error_makes_turn_private(self, flag_on):
        async def broken(**_):
            raise RuntimeError("boom")

        register_hook("classify_turn", broken)
        assert (await _open()).is_private_turn

    async def test_control_classifier_returning_none_leaves_unknown(self, flag_on):
        async def silent(**_):
            return None

        register_hook("classify_turn", silent)
        assert (await _open()).state is TurnPrivacy.UNKNOWN

    async def test_error_wins_over_normal_answers(self, flag_on):
        async def normal(**_):
            return "normal"

        async def broken(**_):
            raise RuntimeError("boom")

        register_hook("classify_turn", normal)
        register_hook("classify_turn", broken)
        assert (await _open()).is_private_turn

    async def test_all_normal_makes_turn_normal(self, flag_on):
        async def a(**_):
            return "normal"

        async def b(**_):
            return TurnPrivacy.NORMAL

        async def abstain(**_):
            return None

        for fn in (a, b, abstain):
            register_hook("classify_turn", fn)
        assert (await _open()).state is TurnPrivacy.NORMAL

    async def test_control_one_private_among_normal_makes_turn_private(self, flag_on):
        async def a(**_):
            return "normal"

        async def b(**_):
            return "private"

        async def c(**_):
            return "normal"

        for fn in (a, b, c):
            register_hook("classify_turn", fn)
        assert (await _open()).is_private_turn

    async def test_no_classifier_leaves_unknown(self, flag_on):
        assert (await _open()).state is TurnPrivacy.UNKNOWN

    async def test_malformed_answer_makes_turn_private(self, flag_on):
        async def odd(**_):
            return {"verdict": "normal"}

        register_hook("classify_turn", odd)
        assert (await _open()).is_private_turn

    async def test_control_explicit_unknown_is_an_abstention(self, flag_on):
        async def unsure(**_):
            return "unknown"

        async def normal(**_):
            return "normal"

        register_hook("classify_turn", unsure)
        register_hook("classify_turn", normal)
        assert (await _open()).state is TurnPrivacy.NORMAL

    async def test_handler_marking_private_itself_is_kept(self, flag_on):
        async def marks(*, turn, **_):
            turn.mark_private(source="test_handler")
            return None

        async def normal(**_):
            return "normal"

        register_hook("classify_turn", marks)
        register_hook("classify_turn", normal)
        assert (await _open()).is_private_turn


# --- hook registry: events + local_only ------------------------------------------


class TestHookRegistry:
    def test_turn_privacy_events_are_registered(self):
        assert {"classify_turn", "tool_policy"} <= HOOK_EVENTS

        async def fn(**_):
            return None

        register_hook("classify_turn", fn)
        register_hook("tool_policy", fn)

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
