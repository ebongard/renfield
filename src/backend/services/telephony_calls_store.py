"""Calls Renfield answered itself (#1696): the stored note + transcript and the notification.

The row is written when the call starts and every turn is appended at once, so a
crash or a deploy mid-call still leaves a call with what was said so far.

The notification is created in two steps, like the voicemail transcript:
1. ``process_webhook`` with a fixed text that holds only the numbers. That is
   the only text the notification pipeline embeds or checks against suppressions.
2. The caller's own words (name, reason, callback number as stated) are written
   into the created rows afterwards, which become ``confidential``.
Caller text therefore never reaches the embedding model, a dedup or an LLM.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from utils.config import settings

logger = logging.getLogger(__name__)

EVENT_TYPE = "telephony.call_note"
MAX_TURNS_STORED = 60
MAX_TURN_CHARS = 500
NAME_CHARS = 80
REASON_CHARS = 300
NOTE_SUFFIX = "(vom Anrufer genannt, nicht geprüft)"
# Ends where nothing happened from the caller's point of view: the gateway sent the
# caller to the answering machine (its own notification follows) -- no call note.
SILENT_ENDS = {"connect_failed"}
ABORTED = "aborted"  # the pod died mid-call: finish() never ran
# Longer than any call can last (Asterisk cuts at AGENT_MAX_SECONDS = 300 s).
ORPHAN_AFTER = timedelta(minutes=10)


def clean_note(note: dict | None) -> dict:
    """Bounded, printable note fields; callback digits only. Missing fields are dropped."""
    from services.caller_lookup import _clean

    note = note if isinstance(note, dict) else {}
    out = {}
    name = _clean(_strip_markup(str(note.get("name") or "")), NAME_CHARS)
    reason = _clean(_strip_markup(str(note.get("reason") or "")), REASON_CHARS)
    callback = "".join(ch for ch in str(note.get("callback") or "") if ch.isdigit() or ch == "+")[:20]
    if name:
        out["name"] = name
    if reason:
        out["reason"] = reason
    if len(callback.lstrip("+")) >= 3:
        out["callback"] = callback
    return out


def _strip_markup(text: str) -> str:
    """Tags, markdown characters and links out, before ``_clean`` bounds the text."""
    import re

    text = re.sub(r"<[^>]*>", "", text)
    text = re.sub(r"[<>\[\]{}`*_#|]", "", text)
    return re.sub(r"(?i)\b(?:https?://|www\.)\S+", "(Link entfernt)", text)


def note_text(note: dict) -> str:
    parts = []
    if note.get("name"):
        parts.append(f"Name: {note['name']}")
    if note.get("reason"):
        parts.append(f"Anliegen: {note['reason']}")
    if note.get("callback"):
        from services.telephony_client import format_number

        parts.append(f"Rückruf: {format_number(note['callback'])}")
    return " · ".join(parts)


class DbCallRecorder:
    """CallRecorder for message mode (``telephony_call.CallRecorder`` contract)."""

    def __init__(self, offer: dict):
        self.offer = offer
        self.call_id = str(offer.get("call_id") or "")[:64]
        self.turns = 0

    async def start(self, offer: dict) -> None:
        from sqlalchemy.dialects.postgresql import insert

        from models.database import TelephonyCall, _utcnow
        from services.database import AsyncSessionLocal
        from services.telephony_client import _plain_number

        caller = str(offer.get("caller") or "")
        values = {
            "call_id": self.call_id,
            "line": _plain_number(offer.get("did")),
            "caller": _plain_number(caller) or ("anonymous" if caller == "anonymous" else None),
            "expires_at": _utcnow() + timedelta(days=settings.telephony_agent_retention_days),
            "transcript": [],
        }
        async with AsyncSessionLocal() as db:
            await db.execute(insert(TelephonyCall).values(**values).on_conflict_do_nothing(index_elements=["call_id"]))
            await db.commit()

    async def turn(self, speaker: str, text: str) -> None:
        from sqlalchemy import select

        from models.database import TelephonyCall
        from services.database import AsyncSessionLocal

        self.turns += 1
        if self.turns > MAX_TURNS_STORED:
            return
        entry = {"s": "caller" if speaker == "caller" else "renfield", "t": str(text or "")[:MAX_TURN_CHARS]}
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(select(TelephonyCall).where(TelephonyCall.call_id == self.call_id).with_for_update())
            ).scalar_one_or_none()
            if row is None:
                return
            row.transcript = [*(row.transcript or []), entry]  # a new list: JSON columns don't track in place
            await db.commit()

    async def finish(self, reason: str, dialogue) -> None:
        from sqlalchemy import select

        from models.database import TelephonyCall, _utcnow
        from services.database import AsyncSessionLocal

        note = clean_note(getattr(dialogue, "note", None))
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(select(TelephonyCall).where(TelephonyCall.call_id == self.call_id).with_for_update())
            ).scalar_one_or_none()
            if row is None:
                return
            row.ended_at = _utcnow()
            row.end_reason = str(reason)[:24]
            row.note = note or None
            record_id, caller, line = row.id, row.caller, row.line
            await db.commit()
        if reason in SILENT_ENDS:
            return
        await notify_call(record_id, self.call_id, caller, line, note, reason)


async def notify_call(record_id: int, call_id: str, caller, line, note: dict, reason: str) -> int:
    """One notification per active user (with that user's caller-lookup name hint);
    the caller's own words are only written in afterwards."""
    from services.database import AsyncSessionLocal
    from services.notification_service import NotificationService
    from services.telephony_client import CALL_NOTE_TYPE, notify_users, recipient_user_ids

    event = {"type": CALL_NOTE_TYPE, "call_id": call_id, "caller": caller or "", "did": line, "record_id": record_id}
    async with AsyncSessionLocal() as db:
        users = await recipient_user_ids(db)
        resolve = None
        if settings.caller_lookup_enabled and settings.contact_points_enabled:
            from services.caller_lookup import resolve_caller as resolve
        sent = await notify_users(event, users, NotificationService(db).process_webhook, resolve)
    refresh = await _write_note_into_rows(call_id, note, reason)
    await _refresh_bells(refresh)
    return sent


async def _write_note_into_rows(call_id: str, note: dict, reason: str) -> list[int]:
    from sqlalchemy import select

    from models.database import Notification
    from services.database import AsyncSessionLocal

    text = note_text(note)
    if text:
        suffix = f": {text} {NOTE_SUFFIX}"
    elif reason == ABORTED:
        suffix = ": Gespräch abgebrochen, die Mitschrift bis dahin steht auf der Anrufseite"
    elif reason == "caller_hangup":
        suffix = ": aufgelegt, ohne Nachricht"
    else:
        suffix = ": keine Nachricht"
    refresh: list[int] = []
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(Notification)
                .where(
                    Notification.event_type == EVENT_TYPE,
                    Notification.source_data["call_id"].as_string() == call_id,
                )
                .with_for_update()
            )
        ).scalars().all()
        for row in rows:
            data = dict(row.source_data or {})
            if data.get("note_written"):
                continue
            row.message = f"{row.message}{suffix}"
            row.privacy = "confidential"  # third-party words: never on a shared display
            data["note_written"] = True
            row.source_data = data
            if row.target_user_id is not None:
                refresh.append(row.target_user_id)
        await db.commit()
    return refresh


async def _refresh_bells(user_ids: list[int]) -> None:
    from services.notification_service import NotificationService

    for uid in user_ids:
        try:
            await NotificationService._emit_changed(uid, "updated")
        except Exception as e:  # a bell refresh never matters more than the note
            logger.debug("Bell refresh failed: %s", type(e).__name__)


async def close_orphans() -> int:
    """Calls whose session died with the pod (deploy, crash): mark them aborted and notify once."""
    from sqlalchemy import select

    from models.database import TelephonyCall, _utcnow
    from services.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(TelephonyCall)
                .where(TelephonyCall.ended_at.is_(None), TelephonyCall.started_at < _utcnow() - ORPHAN_AFTER)
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()
        found = [(r.id, r.call_id, r.caller, r.line) for r in rows]
        for r in rows:
            r.ended_at = _utcnow()
            r.end_reason = ABORTED
        await db.commit()
    for record_id, call_id, caller, line in found:
        await notify_call(record_id, call_id, caller, line, {}, ABORTED)
    return len(found)


async def cleanup_expired(db) -> int:
    """Delete calls past ``expires_at`` and their notifications. Returns the number of calls."""
    from sqlalchemy import delete, select

    from models.database import Notification, TelephonyCall, _utcnow

    ids = (
        await db.execute(select(TelephonyCall.call_id).where(TelephonyCall.expires_at < _utcnow()))
    ).scalars().all()
    if not ids:
        return 0
    await db.execute(
        delete(Notification).where(
            Notification.event_type == EVENT_TYPE, Notification.source_data["call_id"].as_string().in_(ids)
        )
    )
    await db.execute(delete(TelephonyCall).where(TelephonyCall.call_id.in_(ids)))
    await db.commit()
    return len(ids)


async def delete_call(db, record_id: int) -> bool:
    """Delete one call and its notifications (a user's "delete" on the call page)."""
    from sqlalchemy import delete, select

    from models.database import Notification, TelephonyCall

    call_id = (
        await db.execute(select(TelephonyCall.call_id).where(TelephonyCall.id == record_id))
    ).scalar_one_or_none()
    if call_id is None:
        return False
    await db.execute(
        delete(Notification).where(
            Notification.event_type == EVENT_TYPE, Notification.source_data["call_id"].as_string() == call_id
        )
    )
    await db.execute(delete(TelephonyCall).where(TelephonyCall.id == record_id))
    await db.commit()
    return True
