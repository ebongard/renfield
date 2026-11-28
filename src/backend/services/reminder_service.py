"""
Reminder service -- timer-based reminders

Parses relative time expressions ("in 30 Minuten", "in 2 Stunden", "um 18:00")
and creates reminder rows. A background loop checks periodically for reminders
that have come due and delivers them as notifications.
"""

import re
from datetime import UTC, datetime, timedelta

from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import REMINDER_CANCELLED, REMINDER_FIRED, REMINDER_PENDING, Reminder
from utils.config import settings
from utils.log_safety import error_text_without_content, logged_content


def naive_utc_to_local(dt_naive_utc: datetime) -> datetime:
    """Inverse of `ReminderService._naive_local_to_naive_utc`: a stored naive-UTC
    trigger time as an aware LOCAL datetime, for anything shown or spoken to the
    user. Module-level so it survives tests that replace the service class."""
    from services.daypart_service import _resolve_tz

    return dt_naive_utc.replace(tzinfo=UTC).astimezone(_resolve_tz())


class ReminderService:
    """CRUD + duration parsing for reminders."""

    def __init__(self, db: AsyncSession):
        self.db = db

    # ------------------------------------------------------------------
    # Duration Parsing
    # ------------------------------------------------------------------

    @staticmethod
    def _naive_local_to_naive_utc(dt_naive_local: datetime) -> datetime:
        """Interpret a naive wall-clock datetime as LOCAL time and return it as
        naive UTC — the storage/comparison convention used everywhere else in
        this service (`get_due_reminders` compares against naive-UTC `now()`).

        Without this, "um 18:00" / a naive ISO would be read as 18:00 UTC, i.e.
        20:00 for a CEST user — an off-by-offset firing time. The local zone is
        resolved via daypart's `_resolve_tz` (DAYPART_TIMEZONE → ha_glue presence
        tz → UTC); imported lazily to avoid an import cycle.
        """
        from services.daypart_service import _resolve_tz

        return (
            dt_naive_local.replace(tzinfo=_resolve_tz())
            .astimezone(UTC)
            .replace(tzinfo=None)
        )

    @staticmethod
    def parse_duration(text: str) -> timedelta | datetime | None:
        """
        Parse a relative duration or absolute time from text.

        Supported patterns:
        - "in 30 Minuten" / "in 30 minutes"
        - "in 2 Stunden" / "in 2 hours"
        - "in 1 Stunde" / "in 1 hour"
        - "um 18:00" / "at 18:00"  (interpreted in the local timezone)
        - ISO datetime strings (naive = local; tz-aware = respected)

        All returned datetimes are naive UTC. Returns timedelta for relative,
        datetime for absolute, None if unparseable.
        """
        text = text.strip()

        # Try ISO datetime first. A tz-aware value is converted to naive UTC (an
        # LLM-emitted "...+00:00" would otherwise raise "can't compare
        # offset-naive and offset-aware datetimes" on the naive comparison path,
        # #1146); a naive value is interpreted as LOCAL wall-clock and converted
        # to naive UTC so the fire time matches what the user meant.
        try:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is not None:
                return parsed.astimezone(UTC).replace(tzinfo=None)
            return ReminderService._naive_local_to_naive_utc(parsed)
        except ValueError:
            pass

        # Relative: "in X Minuten/minutes"
        m = re.match(
            r"in\s+(\d+)\s+(Minuten?|minutes?|min)",
            text,
            re.IGNORECASE,
        )
        if m:
            return timedelta(minutes=int(m.group(1)))

        # Relative: "in X Stunden/hours"
        m = re.match(
            r"in\s+(\d+)\s+(Stunden?|hours?|hrs?|h)",
            text,
            re.IGNORECASE,
        )
        if m:
            return timedelta(hours=int(m.group(1)))

        # Relative: "in X Sekunden/seconds"
        m = re.match(
            r"in\s+(\d+)\s+(Sekunden?|seconds?|sec|s)",
            text,
            re.IGNORECASE,
        )
        if m:
            return timedelta(seconds=int(m.group(1)))

        # Absolute: "um HH:MM" / "at HH:MM"
        m = re.match(
            r"(?:um|at)\s+(\d{1,2}):(\d{2})",
            text,
            re.IGNORECASE,
        )
        if m:
            hour, minute = int(m.group(1)), int(m.group(2))
            # Build the target in the LOCAL zone (so "um 18:00" means 18:00 local),
            # roll to tomorrow if already past, then store as naive UTC.
            from services.daypart_service import _resolve_tz

            tz = _resolve_tz()
            now_local = datetime.now(tz)
            target_local = now_local.replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )
            if target_local <= now_local:
                target_local += timedelta(days=1)
            return target_local.astimezone(UTC).replace(tzinfo=None)

        return None

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    async def create_reminder(
        self,
        message: str,
        trigger_at_str: str,
        room: str | None = None,
        user_id: int | None = None,
        session_id: str | None = None,
        delivery_channel: str | None = None,
    ) -> Reminder:
        """Create a new reminder. Parses trigger_at_str as relative or absolute."""
        parsed = self.parse_duration(trigger_at_str)
        if parsed is None:
            raise ValueError(f"Could not parse trigger time: '{trigger_at_str}'")

        if isinstance(parsed, timedelta):
            trigger_at = datetime.now(UTC).replace(tzinfo=None) + parsed
        else:
            trigger_at = parsed

        if trigger_at <= datetime.now(UTC).replace(tzinfo=None):
            raise ValueError("Trigger time must be in the future")

        # Resolve room name
        room_id = None
        room_name = room
        if room:
            from models.database import Room
            result = await self.db.execute(
                select(Room).where(Room.name == room)
            )
            room_obj = result.scalar_one_or_none()
            if room_obj:
                room_id = room_obj.id
                room_name = room_obj.name

        reminder = Reminder(
            message=message,
            trigger_at=trigger_at,
            room_id=room_id,
            room_name=room_name,
            user_id=user_id,
            session_id=session_id,
            status=REMINDER_PENDING,
            delivery_channel=delivery_channel,
        )
        self.db.add(reminder)
        await self.db.commit()
        await self.db.refresh(reminder)

        logger.info(f"⏰ Reminder #{reminder.id} erstellt: {logged_content(message)} trigger={trigger_at}")
        return reminder

    async def list_pending(
        self, user_id: int | None = None, restrict_to_user: bool = False
    ) -> list[Reminder]:
        """List pending reminders.

        ``restrict_to_user`` limits the list to ``user_id``'s own reminders — set
        for authenticated non-admins; a reminder's text is personal."""
        query = select(Reminder).where(Reminder.status == REMINDER_PENDING)
        if restrict_to_user:
            query = query.where(Reminder.user_id == user_id)
        result = await self.db.execute(query.order_by(Reminder.trigger_at))
        return list(result.scalars().all())

    async def cancel(
        self, reminder_id: int, user_id: int | None = None, restrict_to_user: bool = False
    ) -> bool:
        """Cancel a pending reminder.

        With ``restrict_to_user``, someone else's reminder is reported as missing."""
        query = select(Reminder).where(
            Reminder.id == reminder_id,
            Reminder.status == REMINDER_PENDING,
        )
        if restrict_to_user:
            query = query.where(Reminder.user_id == user_id)
        result = await self.db.execute(query)
        reminder = result.scalar_one_or_none()
        if not reminder:
            return False

        reminder.status = REMINDER_CANCELLED
        await self.db.commit()
        return True

    async def get_due_reminders(self) -> list[Reminder]:
        """Get all reminders that are past their trigger time and still pending."""
        now = datetime.now(UTC).replace(tzinfo=None)
        result = await self.db.execute(
            select(Reminder).where(
                Reminder.status == REMINDER_PENDING,
                Reminder.trigger_at <= now,
            )
        )
        return list(result.scalars().all())

    async def claim_for_firing(self, reminder_id: int) -> bool:
        """Atomically move a PENDING reminder to FIRED before it is delivered.

        The checker reads due reminders, then delivers them one by one, and
        delivery commits in between -- so a cancel landing after the read used to
        be overwritten by ``mark_fired`` and the cancelled text spoken anyway.
        One conditional UPDATE decides the race: False means it was cancelled
        (or claimed by another checker) since the read, and must not fire.
        """
        result = await self.db.execute(
            update(Reminder)
            .where(Reminder.id == reminder_id, Reminder.status == REMINDER_PENDING)
            .values(status=REMINDER_FIRED, fired_at=datetime.now(UTC).replace(tzinfo=None))
        )
        await self.db.commit()
        return result.rowcount == 1

    async def release_claim(self, reminder_id: int) -> None:
        """Undo a claim whose delivery failed, so the next check retries it."""
        await self.db.execute(
            update(Reminder)
            .where(Reminder.id == reminder_id, Reminder.status == REMINDER_FIRED)
            .values(status=REMINDER_PENDING, fired_at=None)
        )
        await self.db.commit()

    async def mark_fired(self, reminder_id: int, notification_id: int | None = None) -> None:
        """Mark a reminder as fired."""
        result = await self.db.execute(
            select(Reminder).where(Reminder.id == reminder_id)
        )
        reminder = result.scalar_one_or_none()
        if reminder:
            reminder.status = REMINDER_FIRED
            reminder.fired_at = datetime.now(UTC).replace(tzinfo=None)
            if notification_id:
                reminder.notification_id = notification_id
            await self.db.commit()


async def _fire_by_call(reminder: Reminder) -> bool:
    """Ring the owner for a reminder marked "call" (#1683). False = deliver as notification instead.

    Re-checks everything at FIRING time (flag, permission, confirmed number): the role or the
    number may have changed since the reminder was set. Never raises -- any doubt means the
    ordinary notification, so a reminder is never lost. A call that is not answered comes back
    as ``call_result`` and becomes a notification there (``telephony_outbound``).
    """
    from models.database import REMINDER_CHANNEL_CALL

    if reminder.delivery_channel != REMINDER_CHANNEL_CALL or reminder.user_id is None:
        return False
    try:
        from sqlalchemy.orm import selectinload

        from models.database import User
        from services import telephony_outbound
        from services.database import AsyncSessionLocal
        from services.phone_call_tool import own_number

        if not telephony_outbound.enabled():
            return False
        async with AsyncSessionLocal() as db:
            user = (
                await db.execute(select(User).options(selectinload(User.role)).where(User.id == reminder.user_id))
            ).scalar_one_or_none()
            permissions = user.get_permissions() if user is not None else []
        number, refusal = await own_number(reminder.user_id, permissions)
        if refusal:
            logger.info(f"⏰ Reminder #{reminder.id}: no call, falls back to a notification")
            return False
        text = " ".join(reminder.message.split())[: settings.telephony_call_max_chars]
        await telephony_outbound.place_call(
            user_id=reminder.user_id, number=number, text=f"Erinnerung: {text}", purpose="reminder"
        )
        return True
    except Exception as e:
        logger.info(f"⏰ Reminder #{reminder.id}: call not placed ({type(e).__name__}), falls back to a notification")
        return False


async def check_due_reminders():
    """Check for and fire due reminders. Called periodically by lifecycle."""
    if not settings.proactive_reminders_enabled:
        return

    from services.database import AsyncSessionLocal
    from services.notification_service import NotificationService

    try:
        async with AsyncSessionLocal() as db:
            service = ReminderService(db)
            due = await service.get_due_reminders()

            for reminder in due:
                # Claim first: a reminder cancelled since get_due_reminders()
                # must stay silent (#264 race).
                if not await service.claim_for_firing(reminder.id):
                    logger.info(f"⏰ Reminder #{reminder.id} skipped: cancelled before it fired")
                    continue
                if await _fire_by_call(reminder):
                    # The phone rings already: never release the claim, a retry would ring twice.
                    try:
                        await service.mark_fired(reminder.id)
                        logger.info(f"⏰ Reminder #{reminder.id} fired as a call")
                    except Exception as e:
                        logger.warning(
                            f"⚠️ Reminder #{reminder.id} called, stays claimed: {error_text_without_content(e)}"
                        )
                    continue
                try:
                    notification_service = NotificationService(db)
                    # A reminder that belongs to someone fires as THEIR personal
                    # notification. Fired as public-without-recipient, its text was
                    # listed to every user and spoken/pushed without the presence
                    # gate — the reminder list hid it, the notification did not.
                    owned = reminder.user_id is not None
                    result = await notification_service.process_webhook(
                        event_type="reminder.fired",
                        title="Erinnerung",
                        message=reminder.message,
                        urgency="info",
                        room=reminder.room_name,
                        tts=True,
                        privacy="personal" if owned else "public",
                        target_user_id=reminder.user_id,
                    )
                    await service.mark_fired(
                        reminder.id,
                        notification_id=result.get("notification_id"),
                    )
                    logger.info(f"⏰ Reminder #{reminder.id} fired")
                except Exception as e:
                    logger.warning(f"⚠️ Failed to fire reminder #{reminder.id}: {error_text_without_content(e)}")
                    try:
                        await db.rollback()
                        await service.release_claim(reminder.id)
                    except Exception as release_error:
                        logger.warning(
                            f"⚠️ Reminder #{reminder.id} stays claimed, will not retry: {error_text_without_content(release_error)}"
                        )
    except Exception as e:
        logger.warning(f"⚠️ Reminder check failed: {error_text_without_content(e)}")
