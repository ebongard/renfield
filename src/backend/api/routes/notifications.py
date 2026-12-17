"""
Notification API routes -- proactive notifications

Endpoints:
- POST /webhook           -- HA -> Renfield (Bearer token auth)
- GET  /                  -- list, with filters
- PATCH /{id}/acknowledge -- acknowledge
- DELETE /{id}            -- discard (soft delete)
- POST /token             -- generate a webhook token (admin)

Phase 2:
- POST /{id}/suppress        -- suppress similar notifications
- GET  /suppressions         -- list the active suppressions
- DELETE /suppressions/{id}  -- lift a suppression

Reminders:
- POST /reminders            -- create a reminder
- GET  /reminders            -- list the reminders
- DELETE /reminders/{id}     -- cancel a reminder

Scheduling (Cron-basiert) is handled externally via n8n/HA automations → webhook.
See docs/PROACTIVE_SCHEDULING_TEMPLATES.md for templates.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.notifications_schemas import (
    NotificationListResponse,
    NotificationResponse,
    ReminderListResponse,
    ReminderRequest,
    ReminderResponse,
    SuppressionListResponse,
    SuppressionResponse,
    SuppressRequest,
    TokenResponse,
    WebhookRequest,
    WebhookResponse,
)
from models.database import User
from models.permissions import Permission
from services.api_rate_limiter import limiter
from services.auth_service import get_current_user, require_permission
from services.database import get_db
from services.notification_service import NotificationService
from utils.config import settings
from utils.log_safety import error_text_without_content

router = APIRouter()


def _viewer_scope(current_user: User | None) -> tuple[bool, int | None]:
    """(restrict_to_viewer, viewer_id) for the notification and reminder routes.

    Auth off (single household): no restriction, as before. Auth on: an admin
    (ADMIN or NOTIFICATIONS_MANAGE) sees everything; everyone else only what is
    addressed to them or public. Anonymous callers are refused — these lists
    carry personal content. ADMIN implies no other permission in
    PERMISSION_HIERARCHY, so it is checked explicitly: a custom admin-only role
    must not be scoped like an ordinary member."""
    if not settings.auth_enabled:
        return False, None
    if current_user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    if NotificationService.viewer_is_unrestricted(current_user):
        return False, current_user.id
    return True, current_user.id


def _bell_scope(current_user: User | None) -> tuple[bool, int | None]:
    """(restrict_to_viewer, viewer_id) for the bell (#1653): always ONLY the viewer's
    own notifications -- admins too, so an admin's badge never counts everyone's
    personal calls. Auth off: the single household sees everything."""
    if not settings.auth_enabled:
        return False, None
    if current_user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return True, current_user.id


def _require_bell() -> None:
    if not settings.notification_bell_enabled:
        raise HTTPException(status_code=404, detail="Not found")


def _notification_link(n) -> str | None:
    """The page a notification points to; never taken from sender-controlled text."""
    data = n.source_data if isinstance(getattr(n, "source_data", None), dict) else {}
    record = data.get("call_record_id")
    if n.event_type == "telephony.call_note" and isinstance(record, int) and not isinstance(record, bool):
        return f"/calls/{record}"
    # A bundled deadline reminder (#1742): the deadlines view at the document's
    # next obligation (the view has no document filter; its #frist- anchor
    # scrolls to and highlights the row). Built from the payload's ids only.
    facts = data.get("document_fact_ids")
    if (n.event_type == "obligation.deadline" and isinstance(facts, list) and facts
            and isinstance(facts[0], int) and not isinstance(facts[0], bool)):
        return f"/brain/fristen#frist-{facts[0]}"
    return None


def _notification_to_response(n) -> NotificationResponse:
    """Convert DB Notification to response schema."""
    return NotificationResponse(
        id=n.id,
        event_type=n.event_type,
        title=n.title,
        message=n.message,
        urgency=n.urgency,
        room_name=n.room_name,
        source=n.source,
        status=n.status,
        tts_delivered=n.tts_delivered,
        enriched=getattr(n, "enriched", False) or False,
        original_message=getattr(n, "original_message", None),
        created_at=n.created_at.isoformat() if n.created_at else "",
        delivered_at=n.delivered_at.isoformat() if n.delivered_at else None,
        acknowledged_at=n.acknowledged_at.isoformat() if n.acknowledged_at else None,
        link=_notification_link(n),
    )


# ==========================================================================
# Webhook Endpoint (Token-Authenticated, not user-authenticated)
# ==========================================================================

@router.post("/webhook", response_model=WebhookResponse)
@limiter.limit(settings.api_rate_limit_default)
async def receive_webhook(
    request: Request,
    body: WebhookRequest,
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Receive notification webhook from HA automation.

    Authenticated via Bearer token (stored in SystemSetting, not user JWT).
    """
    if not settings.proactive_enabled:
        raise HTTPException(status_code=503, detail="Proactive notifications are disabled")

    # Validate Bearer token
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")

    token = authorization.removeprefix("Bearer ").strip()
    service = NotificationService(db)

    if not await service.verify_webhook_token(token):
        raise HTTPException(status_code=403, detail="Invalid webhook token")

    try:
        result = await service.process_webhook(
            event_type=body.event_type,
            title=body.title,
            message=body.message,
            urgency=body.urgency,
            room=body.room,
            tts=body.tts,
            data=body.data,
            enrich=body.enrich,
            privacy=body.privacy,
            target_user_id=body.target_user_id,
        )
        return WebhookResponse(**result)
    except ValueError as e:
        # Dedup / suppression
        raise HTTPException(status_code=429, detail=str(e))
    except Exception as e:
        logger.error(f"❌ Webhook processing error: {error_text_without_content(e)}")
        raise HTTPException(status_code=500, detail="Internal error processing notification")


# ==========================================================================
# CRUD Endpoints (User-Authenticated)
# ==========================================================================

@router.get("", response_model=NotificationListResponse)
@limiter.limit(settings.api_rate_limit_chat)
async def list_notifications(
    request: Request,
    room_id: int | None = None,
    urgency: str | None = None,
    status: str | None = None,
    since: str | None = None,
    limit: int = 50,
    offset: int = 0,
    mine: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """List notifications with optional filters — scoped to the caller.

    ``mine=true`` returns what the bell shows (#1653): the notifications addressed
    to the caller (admins too), newest first, without dismissed ones. The other
    filters do not apply to it."""
    if mine:
        _require_bell()
        restrict, viewer_id = _bell_scope(current_user)
        rows = await NotificationService(db).list_bell(viewer_id, restrict, limit=min(limit, 200))
        return NotificationListResponse(
            notifications=[_notification_to_response(n) for n in rows],
            total=len(rows), limit=limit, offset=0,
        )
    restrict, viewer_id = _viewer_scope(current_user)
    service = NotificationService(db)

    since_dt = None
    if since:
        try:
            since_dt = datetime.fromisoformat(since)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid 'since' datetime format")

    notifications = await service.list_notifications(
        room_id=room_id,
        urgency=urgency,
        status=status,
        since=since_dt,
        limit=min(limit, 200),
        offset=offset,
        viewer_id=viewer_id,
        restrict_to_viewer=restrict,
    )

    return NotificationListResponse(
        notifications=[_notification_to_response(n) for n in notifications],
        total=len(notifications),
        limit=limit,
        offset=offset,
    )


@router.get("/unread-count")
@limiter.limit(settings.api_rate_limit_chat)
async def unread_count(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """The bell badge (#1653): unread notifications addressed to the viewer."""
    _require_bell()
    restrict, viewer_id = _bell_scope(current_user)
    count = await NotificationService(db).count_unread(viewer_id, restrict)
    return {"count": count}


@router.post("/acknowledge-all")
@limiter.limit(settings.api_rate_limit_chat)
async def acknowledge_all_notifications(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """Mark all read in the bell (#1653) -- only what the bell shows the viewer."""
    _require_bell()
    restrict, viewer_id = _bell_scope(current_user)
    acknowledged = await NotificationService(db).acknowledge_all(
        acknowledged_by=current_user.username if current_user else None,
        viewer_id=viewer_id,
        restrict_to_viewer=restrict,
    )
    return {"success": True, "acknowledged": acknowledged}


@router.patch("/{notification_id}/acknowledge")
@limiter.limit(settings.api_rate_limit_chat)
async def acknowledge_notification(
    notification_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """Mark a notification as acknowledged."""
    restrict, viewer_id = _viewer_scope(current_user)
    service = NotificationService(db)
    acknowledged_by = current_user.username if current_user else None

    success = await service.acknowledge(
        notification_id, acknowledged_by=acknowledged_by,
        viewer_id=viewer_id, restrict_to_viewer=restrict,
    )
    if not success:
        raise HTTPException(status_code=404, detail="Notification not found")

    return {"success": True, "notification_id": notification_id}


@router.delete("/{notification_id}")
@limiter.limit(settings.api_rate_limit_chat)
async def dismiss_notification(
    notification_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """Dismiss (soft delete) a notification."""
    restrict, viewer_id = _viewer_scope(current_user)
    service = NotificationService(db)

    success = await service.dismiss(
        notification_id, viewer_id=viewer_id, restrict_to_viewer=restrict
    )
    if not success:
        raise HTTPException(status_code=404, detail="Notification not found")

    return {"success": True, "notification_id": notification_id}


# ==========================================================================
# Suppression Endpoints (Phase 2c)
# ==========================================================================

@router.post("/{notification_id}/suppress", response_model=SuppressionResponse)
@limiter.limit(settings.api_rate_limit_chat)
async def suppress_notification(
    notification_id: int,
    request: Request,
    body: SuppressRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """Create a suppression rule from a notification."""
    restrict, _viewer_id = _viewer_scope(current_user)
    service = NotificationService(db)
    user_id = current_user.id if current_user else None
    reason = body.reason if body else None

    suppression = await service.suppress_similar(
        notification_id=notification_id,
        reason=reason,
        user_id=user_id,
        restrict_to_viewer=restrict,
    )
    if not suppression:
        raise HTTPException(status_code=404, detail="Notification not found")

    return SuppressionResponse(
        id=suppression.id,
        event_pattern=suppression.event_pattern,
        reason=suppression.reason,
        is_active=suppression.is_active,
        created_at=suppression.created_at.isoformat() if suppression.created_at else "",
    )


@router.get("/suppressions", response_model=SuppressionListResponse)
@limiter.limit(settings.api_rate_limit_chat)
async def list_suppressions(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """List active suppression rules — the caller's own plus global ones."""
    restrict, viewer_id = _viewer_scope(current_user)
    service = NotificationService(db)
    suppressions = await service.list_suppressions(
        viewer_id=viewer_id, restrict_to_viewer=restrict
    )

    return SuppressionListResponse(
        suppressions=[
            SuppressionResponse(
                id=s.id,
                event_pattern=s.event_pattern,
                reason=s.reason,
                is_active=s.is_active,
                created_at=s.created_at.isoformat() if s.created_at else "",
            )
            for s in suppressions
        ]
    )


@router.delete("/suppressions/{suppression_id}")
@limiter.limit(settings.api_rate_limit_chat)
async def delete_suppression(
    suppression_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """Deactivate a suppression rule — only one's own (admins: any)."""
    restrict, viewer_id = _viewer_scope(current_user)
    service = NotificationService(db)

    success = await service.delete_suppression(
        suppression_id, viewer_id=viewer_id, restrict_to_viewer=restrict
    )
    if not success:
        raise HTTPException(status_code=404, detail="Suppression not found")

    return {"success": True, "suppression_id": suppression_id}


# ==========================================================================
# Reminder Endpoints
# ==========================================================================

@router.post("/reminders", response_model=ReminderResponse, status_code=201)
@limiter.limit(settings.api_rate_limit_chat)
async def create_reminder(
    request: Request,
    body: ReminderRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """Create a new reminder."""
    from services.reminder_service import ReminderService

    service = ReminderService(db)
    try:
        reminder = await service.create_reminder(
            message=body.message,
            trigger_at_str=body.trigger_at,
            room=body.room,
            user_id=current_user.id if current_user else None,
            session_id=body.session_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return ReminderResponse(
        id=reminder.id,
        message=reminder.message,
        trigger_at=reminder.trigger_at.isoformat() if reminder.trigger_at else "",
        room_name=reminder.room_name,
        status=reminder.status,
        created_at=reminder.created_at.isoformat() if reminder.created_at else "",
        fired_at=reminder.fired_at.isoformat() if reminder.fired_at else None,
    )


@router.get("/reminders", response_model=ReminderListResponse)
@limiter.limit(settings.api_rate_limit_chat)
async def list_reminders(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """List pending reminders — the caller's own (admins: all)."""
    from services.reminder_service import ReminderService

    restrict, viewer_id = _viewer_scope(current_user)
    service = ReminderService(db)
    reminders = await service.list_pending(user_id=viewer_id, restrict_to_user=restrict)

    return ReminderListResponse(
        reminders=[
            ReminderResponse(
                id=r.id,
                message=r.message,
                trigger_at=r.trigger_at.isoformat() if r.trigger_at else "",
                room_name=r.room_name,
                status=r.status,
                created_at=r.created_at.isoformat() if r.created_at else "",
                fired_at=r.fired_at.isoformat() if r.fired_at else None,
            )
            for r in reminders
        ]
    )


@router.delete("/reminders/{reminder_id}")
@limiter.limit(settings.api_rate_limit_chat)
async def cancel_reminder(
    reminder_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    """Cancel a pending reminder — only one's own (admins: any)."""
    from services.reminder_service import ReminderService

    restrict, viewer_id = _viewer_scope(current_user)
    service = ReminderService(db)
    success = await service.cancel(reminder_id, user_id=viewer_id, restrict_to_user=restrict)
    if not success:
        raise HTTPException(status_code=404, detail="Reminder not found or already fired")

    return {"success": True, "reminder_id": reminder_id}


# ==========================================================================
# Token Management (Admin only)
# ==========================================================================

@router.post("/token", response_model=TokenResponse)
@limiter.limit(settings.api_rate_limit_admin)
async def generate_token(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(require_permission(Permission.NOTIFICATIONS_MANAGE)),
):
    """Generate or rotate the webhook authentication token."""
    service = NotificationService(db)
    token = await service.generate_webhook_token()
    return TokenResponse(token=token)
