"""Addressee reviews on ``/brain/review`` (#1850).

An auto-ingested document whose addressee is ambiguous (one recipient line
names two people, or a name/alias two people share) is filed under the admin
account and gets a review row; an admin names the person here, and the
document is re-homed through the same rule as at ingest
(``services/document_addressee.resolve_review``).

Admins only: a non-admin lists nothing and cannot resolve (uniform 404). Auth
off = one trust domain, everyone may. Gated on
``ingest_addressee_ownership_enabled`` (404 when off).
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from models.permissions import Permission, has_permission
from services.auth_service import get_optional_user
from services.database import get_db
from services.document_addressee import ReviewError, list_pending_reviews, resolve_review
from utils.config import settings

router = APIRouter()


def _require_enabled() -> None:
    if not settings.ingest_addressee_ownership_enabled:
        raise HTTPException(status_code=404, detail="Addressee reviews not enabled")


def _may_review(user) -> bool:
    """Auth off: everyone. Auth on: a signed-in user whose role holds ``admin``."""
    if not settings.auth_enabled:
        return True
    return user is not None and has_permission(user.get_permissions(), Permission.ADMIN)


class AddresseeCandidate(BaseModel):
    id: int
    username: str
    name: str


class AddresseeReview(BaseModel):
    id: int
    document_id: int
    document_name: str | None = None
    #: ``recipient_names_several`` | ``alias_claimed_by_several``
    reason: str
    created_at: datetime | None = None
    candidates: list[AddresseeCandidate]


class AddresseeReviewList(BaseModel):
    reviews: list[AddresseeReview]


class ResolveRequest(BaseModel):
    user_id: int


class ResolveResponse(BaseModel):
    document_id: int
    owner_id: int | None
    moved: bool
    #: Why the document stayed where it was (``target_duplicate``, ...), else None.
    reason: str | None = None


@router.get("/addressee-reviews", response_model=AddresseeReviewList)
async def list_addressee_reviews(
    db: AsyncSession = Depends(get_db), user=Depends(get_optional_user),
):
    _require_enabled()
    if settings.auth_enabled and user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not _may_review(user):
        return AddresseeReviewList(reviews=[])
    return AddresseeReviewList(
        reviews=[AddresseeReview(**r) for r in await list_pending_reviews(db)],
    )


@router.post("/addressee-reviews/{review_id}/resolve", response_model=ResolveResponse)
async def resolve_addressee_review(
    review_id: int,
    body: ResolveRequest,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_optional_user),
):
    _require_enabled()
    if settings.auth_enabled and user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not _may_review(user):
        raise HTTPException(status_code=404, detail="Review not found")
    try:
        outcome = await resolve_review(
            db, review_id, user_id=body.user_id, resolved_by=getattr(user, "id", None),
        )
    except ReviewError as refused:
        if refused.code == "not_found":
            raise HTTPException(status_code=404, detail="Review not found") from None
        status = 409 if refused.code == "not_pending" else 422
        raise HTTPException(status_code=status, detail=refused.code) from None
    return ResolveResponse(
        document_id=outcome.document_id, owner_id=outcome.owner_id,
        moved=outcome.moved, reason=outcome.reason,
    )
