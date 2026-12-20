"""Per-turn privacy state.

One ``TurnContext`` per conversational turn, passed by reference to everything
the turn runs (gather children and created tasks share the same object). Its
state only ever moves TOWARD private:

    unknown -> normal     (mark_normal, only from unknown)
    unknown -> private    (mark_private)
    normal  -> private    (mark_private)
    private -> private    (final)

``open_turn`` builds the object at the start of a turn. With
``TURN_PRIVACY_ENABLED=false`` it calls no hook and returns an unknown turn.

Nothing here touches the database; the conversation-level sticky flag is read
by the caller and handed in as ``sticky_private``.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from enum import StrEnum

from loguru import logger

from utils.config import settings
from utils.hooks import run_hooks_with_errors_until

# Logged codes (source, channel) are short identifiers, never content.
_CODE_MAX_LEN = 40
_CODE_UNSAFE = re.compile(r"[^A-Za-z0-9_.:-]")

# Upper bound for the whole ``classify_turn`` round. A safety bound, not a
# tuning knob: a stuck classifier must not hang the turn. Exceeding it makes
# the turn private (fail-closed, like a raising handler).
CLASSIFY_TIMEOUT_SECONDS = 5.0


class TurnPrivacy(StrEnum):
    UNKNOWN = "unknown"
    NORMAL = "normal"
    PRIVATE = "private"


def _safe_code(value: object) -> str:
    return _CODE_UNSAFE.sub("_", str(value))[:_CODE_MAX_LEN] or "unspecified"


@dataclass(eq=False)
class TurnContext:
    """The privacy state of one turn. Identity semantics (``eq=False``).

    Change ``state`` only through ``mark_private`` / ``mark_normal``; a direct
    assignment that would leave PRIVATE raises.
    """

    channel: str
    session_id: str | None
    user_id: int | None
    state: TurnPrivacy = TurnPrivacy.UNKNOWN

    def __setattr__(self, name: str, value: object) -> None:
        if (
            name == "state"
            and getattr(self, "state", None) is TurnPrivacy.PRIVATE
            and value != TurnPrivacy.PRIVATE
        ):
            raise ValueError("a private turn cannot become non-private")
        if name == "state":
            value = TurnPrivacy(value)
        super().__setattr__(name, value)

    @property
    def is_private_turn(self) -> bool:
        return self.state is TurnPrivacy.PRIVATE

    def mark_private(self, *, source: str) -> None:
        """Make this turn private. One-way. ``source`` is a short code (e.g.
        ``classifier_error``); it and the channel are the only things logged,
        both reduced to a short code."""
        if self.state is TurnPrivacy.PRIVATE:
            return
        self.state = TurnPrivacy.PRIVATE
        logger.info(
            f"turn marked private (source={_safe_code(source)}, "
            f"channel={_safe_code(self.channel)})"
        )

    def mark_normal(self) -> None:
        """Mark the turn normal. Only from unknown; a no-op otherwise."""
        if self.state is TurnPrivacy.UNKNOWN:
            self.state = TurnPrivacy.NORMAL


async def open_turn(
    *,
    channel: str,
    session_id: str | None,
    user_id: int | None,
    message: str,
    lang: str,
    sticky_private: bool = False,
) -> TurnContext:
    """Create the TurnContext for a new turn.

    ``sticky_private`` is the conversation-level flag, read by the caller. It
    is honoured even with the feature flag off (owner decision: a conversation
    that once held a private turn stays private if the flag is switched off).
    With the flag off and no sticky flag no hook runs and the turn is unknown.

    With the flag on, the ``classify_turn`` hooks decide (see the event's
    contract in ``utils/hooks.py``): a raising handler or an unrecognised
    answer makes THIS turn private; any ``"private"`` makes it private;
    unanimous ``"normal"`` (None ignored) makes it normal; else unknown.
    The whole classification is bounded by ``CLASSIFY_TIMEOUT_SECONDS``; when
    it runs out the hooks are cancelled, no further handler starts, and the
    turn is private (``classifier_timeout``) — decided by the clock, so a
    handler that swallows the cancellation and answers late cannot make the
    turn normal.

    Notes for the wiring PR (no behaviour here yet):

    - ``sticky_private`` is honoured even with ``TURN_PRIVACY_ENABLED=false``.
      The wiring must guarantee that nothing sets the conversation-level
      sticky flag while the feature flag is off, or a switched-off feature
      would still make conversations private.
    - The ``tool_policy`` call order in its contract (``utils/hooks.py``:
      host checks, then policies, then ``verify_tool_call``) must be pinned
      by a test when the event is fired.
    """
    turn = TurnContext(channel=channel, session_id=session_id, user_id=user_id)

    if sticky_private:
        turn.mark_private(source="sticky")
        return turn

    if not settings.turn_privacy_enabled:
        return turn

    # The clock decides whether the round ran out, not the TimeoutError: on
    # Python 3.11 ``wait_for`` returns the inner result when a handler
    # swallows the cancellation and returns after the deadline. The same
    # deadline stops the runner from starting further handlers, so a
    # swallowed cancellation cannot let the rest run unbounded.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CLASSIFY_TIMEOUT_SECONDS
    try:
        results, errors = await asyncio.wait_for(
            run_hooks_with_errors_until(
                "classify_turn",
                deadline,
                turn=turn,
                message=message,
                user_id=user_id,
                session_id=session_id,
                channel=channel,
                lang=lang,
            ),
            timeout=CLASSIFY_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        timed_out = True
    else:
        timed_out = loop.time() >= deadline
    if timed_out:
        turn.mark_private(source="classifier_timeout")
        return turn

    if errors:
        turn.mark_private(source="classifier_error")
        return turn

    answers: set[TurnPrivacy] = set()
    for result in results:
        try:
            answers.add(TurnPrivacy(result))
        except (ValueError, TypeError):
            turn.mark_private(source="classifier_malformed")
            return turn
    # An explicit "unknown" is an abstention, like None.
    answers.discard(TurnPrivacy.UNKNOWN)

    if TurnPrivacy.PRIVATE in answers:
        turn.mark_private(source="classifier")
    elif answers == {TurnPrivacy.NORMAL}:
        turn.mark_normal()
    # No answer leaves the turn as it is (unknown, or private if a handler
    # marked it itself — mark_normal is a no-op then).
    return turn
