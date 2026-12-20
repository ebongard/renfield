"""
Feedback API Routes — Intent correction learning
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from loguru import logger
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import User
from models.permissions import Permission
from services.api_rate_limiter import limiter
from services.auth_service import get_current_user
from services.database import get_db
from utils.config import settings
from utils.log_safety import error_text_without_content

router = APIRouter()

VALID_FEEDBACK_TYPES = {"intent", "agent_tool", "complexity"}


def _owner_scope(current_user: User | None) -> int | None:
    """Whose corrections the caller may see or delete.

    None = every row: auth off (one household identity), or an admin. Else the
    caller's own id. A correction holds the user's message text, so under auth
    on a plain user never reaches another user's rows. No user under auth on
    is refused (fail-closed).
    """
    if not settings.auth_enabled:
        return None
    if current_user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    if current_user.has_permission(Permission.ADMIN.value):
        return None
    return current_user.id


class CorrectionRequest(BaseModel):
    message_text: str
    feedback_type: str
    original_value: str
    corrected_value: str
    context: dict | None = None

    @field_validator("feedback_type")
    @classmethod
    def validate_feedback_type(cls, v):
        if v not in VALID_FEEDBACK_TYPES:
            raise ValueError(f"feedback_type must be one of {VALID_FEEDBACK_TYPES}")
        return v


class CorrectionResponse(BaseModel):
    id: int
    message_text: str
    feedback_type: str
    original_value: str
    corrected_value: str
    created_at: str


@router.post("/correction", response_model=CorrectionResponse)
@limiter.limit(settings.api_rate_limit_chat)
async def submit_correction(
    request: Request,
    body: CorrectionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """Submit a correction for wrong intent/tool/complexity classification."""
    try:
        from services.intent_feedback_service import IntentFeedbackService
        service = IntentFeedbackService(db)

        correction = await service.save_correction(
            message_text=body.message_text,
            feedback_type=body.feedback_type,
            original_value=body.original_value,
            corrected_value=body.corrected_value,
            user_id=current_user.id if current_user else None,
            context=body.context,
        )

        return CorrectionResponse(
            id=correction.id,
            message_text=correction.message_text,
            feedback_type=correction.feedback_type,
            original_value=correction.original_value,
            corrected_value=correction.corrected_value,
            created_at=correction.created_at.isoformat(),
        )
    except Exception as e:
        logger.error(f"❌ Feedback error: {error_text_without_content(e)}")
        raise HTTPException(status_code=500, detail=error_text_without_content(e))


@router.get("/corrections")
async def list_corrections(
    feedback_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """List corrections: all for an admin (or auth off), else the caller's own."""
    try:
        owner_id = _owner_scope(current_user)
        if feedback_type and feedback_type not in VALID_FEEDBACK_TYPES:
            raise HTTPException(status_code=400, detail=f"Invalid feedback_type: {feedback_type}")

        from services.intent_feedback_service import IntentFeedbackService
        service = IntentFeedbackService(db)

        corrections = await service.list_corrections(
            feedback_type=feedback_type, limit=limit, offset=offset,
            owner_id=owner_id,
        )
        total = await service.get_correction_count(
            feedback_type=feedback_type, owner_id=owner_id,
        )

        return {
            "corrections": corrections,
            "total": total,
            "limit": limit,
            "offset": offset,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ List corrections error: {error_text_without_content(e)}")
        raise HTTPException(status_code=500, detail=error_text_without_content(e))


@router.delete("/corrections/{correction_id}")
async def delete_correction(
    correction_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """Delete a correction: any for an admin (or auth off), else only one's own.

    Another user's correction answers 404, like a missing one.
    """
    try:
        owner_id = _owner_scope(current_user)
        from services.intent_feedback_service import IntentFeedbackService
        service = IntentFeedbackService(db)

        success = await service.delete_correction(correction_id, owner_id=owner_id)
        if not success:
            raise HTTPException(status_code=404, detail="Correction not found")

        return {"success": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Delete correction error: {error_text_without_content(e)}")
        raise HTTPException(status_code=500, detail=error_text_without_content(e))
