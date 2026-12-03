"""Calls Renfield answered itself (#1696): list, read, delete.

The note and transcript are the caller's words (third-party personal data). Who
may see them = who got the notification: every active human account of the
instance (``telephony_client.recipient_user_ids``), never a device account, and
only with authentication on. 404 unless telephony AND the inbound agent are on: an
instance without the agent has no calls to show. Stored calls still expire (cleanup
task, ungated) after the agent is switched off.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import TelephonyCall, User
from services.auth_service import get_optional_user
from services.database import get_db
from utils.config import settings

router = APIRouter()

LIST_LIMIT = 100


class CallTurn(BaseModel):
    speaker: str
    text: str


class CallSummary(BaseModel):
    id: int
    started_at: datetime
    ended_at: datetime | None
    end_reason: str | None
    caller: str | None
    line: str | None
    name: str | None = None
    reason: str | None = None
    callback: str | None = None
    expires_at: datetime


class CallDetail(CallSummary):
    transcript: list[CallTurn]


def _viewer(user: User | None) -> User:
    if not (settings.telephony_enabled and settings.telephony_inbound_agent_enabled):
        raise HTTPException(status_code=404, detail="Not found")
    if not settings.auth_enabled or user is None:
        raise HTTPException(status_code=403, detail="Nur mit Anmeldung verfügbar")
    if not user.is_active or getattr(user, "is_device_account", False):
        raise HTTPException(status_code=403, detail="Keine Berechtigung")
    return user


def _summary(row: TelephonyCall) -> dict:
    note = row.note if isinstance(row.note, dict) else {}
    return {
        "id": row.id,
        "started_at": row.started_at,
        "ended_at": row.ended_at,
        "end_reason": row.end_reason,
        "caller": row.caller,
        "line": row.line,
        "name": note.get("name"),
        "reason": note.get("reason"),
        "callback": note.get("callback"),
        "expires_at": row.expires_at,
    }


@router.get("", response_model=list[CallSummary])
async def list_calls(user: User | None = Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    _viewer(user)
    rows = (
        await db.execute(select(TelephonyCall).order_by(TelephonyCall.started_at.desc()).limit(LIST_LIMIT))
    ).scalars().all()
    return [_summary(r) for r in rows]


@router.get("/{call_id}", response_model=CallDetail)
async def get_call(call_id: int, user: User | None = Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    _viewer(user)
    row = (await db.execute(select(TelephonyCall).where(TelephonyCall.id == call_id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Not found")
    turns = [
        {"speaker": "caller" if t.get("s") == "caller" else "renfield", "text": str(t.get("t", ""))}
        for t in (row.transcript or [])
        if isinstance(t, dict)
    ]
    return {**_summary(row), "transcript": turns}


@router.delete("/{call_id}", status_code=204)
async def delete_call(call_id: int, user: User | None = Depends(get_optional_user), db: AsyncSession = Depends(get_db)):
    from services.telephony_calls_store import delete_call as _delete

    _viewer(user)
    if not await _delete(db, call_id):
        raise HTTPException(status_code=404, detail="Not found")
