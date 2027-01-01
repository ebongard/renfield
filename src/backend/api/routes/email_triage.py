"""Review of triaged email attachments (/brain/review). See services/email_triage.py."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from services import email_triage as triage
from services.auth_service import get_optional_user
from services.database import get_db
from utils.config import settings

router = APIRouter()


class TriageItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    mailbox_id: str
    verdict: str
    status: str
    sender: str | None = None
    subject: str | None = None
    filename: str | None = None
    created_at: datetime | None = None
    can_move: bool = False


class TriageListResponse(BaseModel):
    items: list[TriageItemOut]
    skipped: int


def _require_user(user) -> None:
    if settings.auth_enabled and user is None:
        raise HTTPException(status_code=401, detail="Authentication required")


def _answer(outcome: str) -> dict:
    if outcome == "ok":
        return {"success": True}
    status = {"not_found": 404, "already_resolved": 409, "retry": 503}.get(outcome, 422)
    raise HTTPException(status_code=status, detail=outcome)


@router.get("", response_model=TriageListResponse)
async def list_items(db: AsyncSession = Depends(get_db), user=Depends(get_optional_user)):
    _require_user(user)
    found = await triage.list_items(db, user)
    return TriageListResponse(
        items=[
            TriageItemOut.model_validate(i).model_copy(update={"can_move": triage.can_move(i, user)})
            for i in found["items"]
        ],
        skipped=found["skipped"],
    )


@router.post("/{item_id}/import")
async def import_item(item_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_optional_user)):
    _require_user(user)
    return _answer(await triage.approve(db, item_id, user))


class MoveRequest(BaseModel):
    peer_id: int


@router.post("/{item_id}/move")
async def move_item(
    item_id: int, body: MoveRequest,
    db: AsyncSession = Depends(get_db), user=Depends(get_optional_user),
):
    """Hand the attachment to a connected instance instead of filing it here."""
    _require_user(user)
    return _answer(await triage.move(db, item_id, user, body.peer_id))


@router.post("/{item_id}/reject")
async def reject_item(item_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_optional_user)):
    _require_user(user)
    return _answer(await triage.reject(db, item_id, user))
