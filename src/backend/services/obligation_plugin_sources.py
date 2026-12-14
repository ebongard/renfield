"""Obligations contributed by plugins — the ONE place the hook is asked (#1748).

A plugin has deadlines that do not belong to a document (e.g. a billing
deadline of a period). It must not write ``document_facts``; instead it
registers a handler for the ``collect_obligations`` hook and is ASKED, per
user, what is open right now:

    async def collect_obligations(*, user_id: int, today: date, **_) -> list[dict]

Each item is a dict with ``source``, ``key``, ``due``, ``title`` and an
optional ``detail`` (see :func:`_parse_item`). Nothing is stored: an item a
handler no longer returns is gone. The consumers (deadline notifier, weekly
digest, agenda route, ``.ics`` export) all go through
:class:`PluginObligationCollector`, which is where the guarantees live:

  * **No handler registered = nothing happens** — an empty result without a
    single await, so every consumer stays byte-identical.
  * **A raising handler is logged and skipped**, a **slow one is cut off**
    after ``HOOK_TIMEOUT_SECONDS`` and benched for the rest of the collector's
    life (one scheduler run), so a hung plugin costs one timeout per run, not
    one per user.
  * **A malformed item is dropped and logged**, never rendered raw. Title and
    detail are plain text: control characters removed, whitespace collapsed,
    length capped. The log line never carries the text itself.
  * **Owner-scoped by construction**: the handler is asked for ONE user and
    the result is shown to that user only. There is no circle tier here.

``Collected.authoritative`` says whether the answer is the COMPLETE current
set (at least one handler, all answered, nothing dropped). Only then may the
notifier forget ledger rows of items that are no longer in it.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from utils.hooks import get_hook_handlers, has_hook
from utils.log_safety import error_text_without_content

HOOK_EVENT = "collect_obligations"

# One handler call for one user. A plugin answers from its own tables; anything
# slower than this is broken, and the run for document obligations must not
# wait for it.
HOOK_TIMEOUT_SECONDS = 5.0

# Bounds on what one handler may hand over for one user.
MAX_ITEMS_PER_HANDLER = 200
MAX_TITLE_CHARS = 160
MAX_DETAIL_CHARS = 500

# `source` names the contributing plugin (its id); `key` is the plugin's stable
# identity of the obligation. Both end up in the reminder ledger, in log lines
# and in calendar UIDs, hence the narrow alphabets.
_SOURCE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class PluginObligation:
    """One open obligation of one user, as contributed by a plugin."""

    source: str
    key: str
    due: date
    title: str
    detail: str = ""


@dataclass
class Collected:
    items: list[PluginObligation] = field(default_factory=list)
    # True only when at least one handler was asked, every handler answered
    # and no item was dropped: the list IS the user's complete current set.
    authoritative: bool = False


def _plain(value: Any, limit: int) -> str | None:
    """``value`` as one line of plain text, or None if it is not a string.

    Control characters (including line breaks) become spaces, runs of
    whitespace collapse, the result is capped. Markup is NOT interpreted or
    stripped — every consumer renders this as text, the same way it renders a
    document obligation's ``kind``.
    """
    if not isinstance(value, str):
        return None
    cleaned = "".join(ch if ch.isprintable() else " " for ch in value)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _parse_due(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _parse_item(raw: Any) -> tuple[PluginObligation | None, str]:
    """(item, "") for a well-formed item, (None, reason) otherwise.

    Schema — a dict with:
      * ``source``: str, ``[a-z][a-z0-9_-]{0,31}`` (the plugin's id)
      * ``key``:    str, ``[A-Za-z0-9._:-]{1,128}``, stable for the obligation
      * ``due``:    ``datetime.date`` or ISO ``YYYY-MM-DD`` string
      * ``title``:  non-empty plain text
      * ``detail``: plain text, optional
    Unknown keys are ignored. The reason never quotes a value.
    """
    if not isinstance(raw, dict):
        return None, "not a dict"
    source, key = raw.get("source"), raw.get("key")
    if not isinstance(source, str) or not _SOURCE_RE.match(source):
        return None, "bad source"
    if not isinstance(key, str) or not _KEY_RE.match(key):
        return None, "bad key"
    due = _parse_due(raw.get("due"))
    if due is None:
        return None, "bad due"
    title = _plain(raw.get("title"), MAX_TITLE_CHARS)
    if not title:
        return None, "bad title"
    detail = _plain(raw.get("detail", ""), MAX_DETAIL_CHARS)
    if detail is None:
        return None, "bad detail"
    return PluginObligation(source=source, key=key, due=due, title=title, detail=detail), ""


def _label(fn: Any) -> str:
    return getattr(fn, "__qualname__", repr(fn))


class PluginObligationCollector:
    """Asks every ``collect_obligations`` handler for one user's open items.

    Create ONE per scheduler run (or per request): it remembers the handlers
    that timed out and does not ask them again.
    """

    def __init__(self, *, timeout: float = HOOK_TIMEOUT_SECONDS):
        self._timeout = timeout
        self._benched: set[int] = set()

    async def collect(self, user_id: int, today: date) -> Collected:
        handlers = get_hook_handlers(HOOK_EVENT)
        if not handlers:
            return Collected()

        complete = True
        seen: set[tuple[str, str]] = set()
        items: list[PluginObligation] = []
        for fn in handlers:
            if id(fn) in self._benched:
                complete = False
                continue
            try:
                result = await asyncio.wait_for(
                    fn(user_id=user_id, today=today), timeout=self._timeout
                )
            except TimeoutError:
                self._benched.add(id(fn))
                complete = False
                logger.warning(
                    f"Plugin obligations: {_label(fn)} exceeded {self._timeout:g}s for user {user_id}"
                    " — skipped for the rest of this run"
                )
                continue
            except Exception as e:
                complete = False
                logger.warning(
                    f"Plugin obligations: {_label(fn)} failed for user {user_id}: "
                    f"{type(e).__name__}: {error_text_without_content(e)}"
                )
                continue

            if result is None:
                continue
            if not isinstance(result, (list, tuple)):
                complete = False
                logger.warning(
                    f"Plugin obligations: {_label(fn)} returned {type(result).__name__}, not a list — ignored"
                )
                continue
            if len(result) > MAX_ITEMS_PER_HANDLER:
                complete = False
                logger.warning(
                    f"Plugin obligations: {_label(fn)} returned {len(result)} items for user {user_id}"
                    f" — only the first {MAX_ITEMS_PER_HANDLER} are used"
                )
            for raw in result[:MAX_ITEMS_PER_HANDLER]:
                item, reason = _parse_item(raw)
                if item is None:
                    complete = False
                    logger.warning(
                        f"Plugin obligations: {_label(fn)} item dropped for user {user_id} ({reason})"
                    )
                    continue
                identity = (item.source, item.key)
                if identity in seen:
                    logger.warning(
                        f"Plugin obligations: {_label(fn)} repeated {item.source}/{item.key}"
                        f" for user {user_id} — first one kept"
                    )
                    continue
                seen.add(identity)
                items.append(item)

        items.sort(key=lambda o: (o.due, o.source, o.key))
        return Collected(items=items, authoritative=complete)


def plugin_obligations_registered() -> bool:
    """Whether any plugin contributes obligations at all — the dark default
    every consumer checks before it does anything new."""
    return has_hook(HOOK_EVENT)


async def askable_user_ids(db: AsyncSession) -> list[int]:
    """The users a scheduler run asks the handlers about: active people.

    Document obligations enumerate their owners from ``document_facts``; a
    plugin's obligations have no row in the core, so the only way to find
    their owners is to ask for everyone. Device accounts are not people.
    """
    rows = await db.execute(
        text(
            "SELECT id FROM users WHERE is_active IS TRUE "
            "AND is_device_account IS NOT TRUE ORDER BY id"
        )
    )
    return [int(r[0]) for r in rows.fetchall()]
