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

import re
from dataclasses import dataclass
from enum import StrEnum

from loguru import logger

from utils.config import settings
from utils.hooks import run_hooks_with_errors

# Logged source codes are short identifiers, never content.
_SOURCE_MAX_LEN = 40
_SOURCE_UNSAFE = re.compile(r"[^A-Za-z0-9_.:-]")


class TurnPrivacy(StrEnum):
    UNKNOWN = "unknown"
    NORMAL = "normal"
    PRIVATE = "private"


def _safe_source(source: str) -> str:
    return _SOURCE_UNSAFE.sub("_", str(source))[:_SOURCE_MAX_LEN] or "unspecified"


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
        ``classifier_error``) and is the only thing logged."""
        if self.state is TurnPrivacy.PRIVATE:
            return
        self.state = TurnPrivacy.PRIVATE
        logger.info(
            f"turn marked private (source={_safe_source(source)}, channel={self.channel})"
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
    """
    turn = TurnContext(channel=channel, session_id=session_id, user_id=user_id)

    if sticky_private:
        turn.mark_private(source="sticky")
        return turn

    if not settings.turn_privacy_enabled:
        return turn

    results, errors = await run_hooks_with_errors(
        "classify_turn",
        turn=turn,
        message=message,
        user_id=user_id,
        session_id=session_id,
        channel=channel,
        lang=lang,
    )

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
