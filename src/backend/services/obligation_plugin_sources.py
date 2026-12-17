"""Obligations contributed by plugins — the ONE place the hook is asked (#1748).

A plugin has deadlines that do not belong to a document (e.g. a billing
deadline of a period). It must not write ``document_facts``; instead it
registers a handler under its ``source`` and is ASKED, per user, what is open
right now:

    async def collect_obligations(*, user_id: int, today: date, **_) -> list[dict]

    register_obligation_source("billing", collect_obligations)

Each item is a dict with ``key``, ``due``, ``title`` and an optional
``detail`` (see :func:`_parse_item`). Nothing is stored: an item a handler no
longer returns is gone. The consumers (deadline notifier, weekly digest, agenda
route, ``.ics`` export) all go through :class:`PluginObligationCollector`,
which is where the guarantees live:

  * **No handler registered = nothing happens** — an empty result without a
    single await, so every consumer stays byte-identical.
  * **One handler speaks for one source**, the one it was registered under.
    It cannot contribute (or make the core forget) another plugin's items.
  * **A raising handler is logged and skipped**, a **slow one is cut off**
    after ``HOOK_TIMEOUT_SECONDS`` and benched for the rest of the collector's
    life (one scheduler run), so a hung plugin costs one timeout per run, not
    one per user. A handler that is not ``async def`` is never called.
  * **A malformed item is dropped and logged**, never rendered raw. Title and
    detail are plain text: control characters removed, whitespace collapsed,
    length capped. The log line never carries the text itself.
  * **Owner-scoped by construction**: the handler is asked for ONE user and
    the result is shown to that user only. There is no circle tier here.

``Collected.answered_sources`` names the sources whose answer is their
COMPLETE current set for that user (the handler answered, nothing dropped).
Only for those may the notifier forget ledger rows of items that are no longer
returned — a plugin that failed, or is not loaded at all, loses nothing because
another plugin answered.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from utils.hooks import (
    HookFn,
    _register_dedicated_hook,
    get_hook_handlers,
    has_hook,
    is_hook_registered,
    on_clear_hooks,
)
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
# and in calendar UIDs, hence the narrow alphabets. `:` is NOT in the source
# alphabet, so `<source>:<key>` splits in exactly one way.
_SOURCE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_WHITESPACE_RE = re.compile(r"\s+")

# source -> its handler. Handlers are compared with ``==``, never ``is`` or
# ``id()``: a bound method is a new object on every attribute access.
_declared: dict[str, Any] = {}
on_clear_hooks(_declared.clear)


def _is_async_handler(fn: Any) -> bool:
    """``async def`` function, or an object whose ``__call__`` is one."""
    if inspect.iscoroutinefunction(fn):
        return True
    return callable(fn) and inspect.iscoroutinefunction(type(fn).__call__)


def register_obligation_source(source: str, handler: HookFn) -> None:
    """Register ``handler`` as THE contributor of obligations for ``source``.

    Raises on a source outside its alphabet, a source that already has
    ANOTHER handler, a handler that already speaks for another source, or a
    handler that is not ``async def`` — a wrong declaration fails the plugin's
    load instead of silently contributing nothing. Registering the same
    handler for the same source again changes nothing.
    """
    if not isinstance(source, str) or not _SOURCE_RE.match(source):
        raise ValueError("obligation source must match [a-z][a-z0-9_-]{0,31}")
    if not _is_async_handler(handler):
        raise TypeError("an obligation handler must be an async callable")
    for taken, other in _declared.items():
        if not is_hook_registered(HOOK_EVENT, other):
            continue  # unloaded: its entry is stale, the source is free
        if taken == source and other != handler:
            # One handler per source: otherwise one of two could answer
            # "complete" for a set the other half of which failed.
            raise ValueError(f"obligation source {source!r} already has a handler")
        if taken != source and other == handler:
            raise ValueError(f"this handler already speaks for obligation source {taken!r}")
    _declared[source] = handler
    if not is_hook_registered(HOOK_EVENT, handler):
        _register_dedicated_hook(HOOK_EVENT, handler)


def _source_of(fn: Any) -> str | None:
    for source, handler in _declared.items():
        if handler == fn:
            return source
    return None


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
    # Sources whose handler answered and whose answer was taken whole: for
    # these the items ARE the user's complete current set.
    answered_sources: frozenset[str] = frozenset()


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


def _parse_item(raw: Any, source: str) -> tuple[PluginObligation | None, str]:
    """(item, "") for a well-formed item, (None, reason) otherwise.

    Schema — a dict with:
      * ``key``:    str, ``[A-Za-z0-9._:-]{1,128}``, stable for the obligation
      * ``due``:    ``datetime.date`` or ISO ``YYYY-MM-DD`` string
      * ``title``:  non-empty plain text
      * ``detail``: plain text, optional
      * ``source``: optional; if given it must be the handler's own source
    Unknown keys are ignored. The reason never quotes a value.
    """
    if not isinstance(raw, dict):
        return None, "not a dict"
    if raw.get("source", source) != source:
        return None, "foreign source"
    key = raw.get("key")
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
    """Asks every obligation handler for one user's open items.

    Create ONE per scheduler run (or per request): it remembers the handlers
    it will not ask (again) — timed out, not async, registered without a
    source — and says so once.
    """

    def __init__(self, *, timeout: float = HOOK_TIMEOUT_SECONDS):
        self._timeout = timeout
        self._benched: set[int] = set()

    def _bench(self, fn: Any, why: str) -> None:
        self._benched.add(id(fn))
        logger.warning(f"Plugin obligations: {_label(fn)} {why} — not asked in this run")

    async def collect(self, user_id: int, today: date) -> Collected:
        handlers = get_hook_handlers(HOOK_EVENT)
        if not handlers:
            return Collected()

        answered: set[str] = set()
        seen: set[tuple[str, str]] = set()
        items: list[PluginObligation] = []
        for fn in handlers:
            if id(fn) in self._benched:
                continue
            source = _source_of(fn)
            if source is None:
                self._bench(fn, "was registered without register_obligation_source")
                continue
            if not _is_async_handler(fn):
                # Calling it would run it to the end inside the event loop.
                self._bench(fn, "is not an async callable")
                continue
            try:
                result = await asyncio.wait_for(
                    fn(user_id=user_id, today=today), timeout=self._timeout
                )
            except TimeoutError:
                self._bench(fn, f"exceeded {self._timeout:g}s for user {user_id}")
                continue
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise  # the run itself is being cancelled
                # The handler cancelled ITSELF (or let an inner cancellation
                # escape). That is its failure, not the end of the run.
                logger.warning(
                    f"Plugin obligations: {_label(fn)} raised CancelledError for user {user_id} — skipped"
                )
                continue
            except Exception as e:
                logger.warning(
                    f"Plugin obligations: {_label(fn)} failed for user {user_id}: "
                    f"{type(e).__name__}: {error_text_without_content(e)}"
                )
                continue

            if result is None:
                result = []
            if not isinstance(result, (list, tuple)):
                logger.warning(
                    f"Plugin obligations: {_label(fn)} returned {type(result).__name__}, not a list — ignored"
                )
                continue
            complete = True
            if len(result) > MAX_ITEMS_PER_HANDLER:
                complete = False
                logger.warning(
                    f"Plugin obligations: {_label(fn)} returned {len(result)} items for user {user_id}"
                    f" — only the first {MAX_ITEMS_PER_HANDLER} are used"
                )
            for raw in result[:MAX_ITEMS_PER_HANDLER]:
                item, reason = _parse_item(raw, source)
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
            if complete:
                answered.add(source)

        items.sort(key=lambda o: (o.due, o.source, o.key))
        return Collected(items=items, answered_sources=frozenset(answered))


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
