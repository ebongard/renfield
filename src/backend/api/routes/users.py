"""
User Management API Routes

Provides endpoints for managing users:
- List all users (admin)
- Get user details (admin)
- Create user (admin)
- Update user (admin)
- Delete user (admin)
- Reset password (admin)
- Link/unlink speaker (admin)
"""
import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from loguru import logger
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.database import Role, Speaker, User
from models.permissions import (
    Permission,
    has_permission,
    missing_grantable_permissions,
)
from services.auth_service import (
    acquire_last_admin_guard_lock,
    active_admin_ids,
    get_password_hash,
    get_role_by_id,
    get_user_or_default,
    require_permission,
    validate_password,
)
from services.database import get_db
from services.login_lockout import LockoutStoreUnavailable, login_lockout
from services.voice_factor_preconditions import voice_factor_lock_id
from utils.config import settings
from utils.hooks import run_hooks
from utils.log_safety import logged_content

router = APIRouter()


def _escape_like(value: str) -> str:
    """Escape LIKE special characters to prevent wildcard injection."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _reject_role_escalation(caller: "User | None", target_role: "Role") -> None:
    """
    Enforce grant-only-what-you-hold on role ASSIGNMENT (security audit H2).

    A ``users.manage`` holder may only assign a role whose permission set is a
    subset of the caller's own — otherwise a low-privilege operator could mint or
    promote a user into Admin and inherit it. Admin callers may assign anything.
    ``caller is None`` is auth-off / single-user mode → allowed.
    """
    if caller is None:
        return
    not_grantable = missing_grantable_permissions(
        caller.get_permissions(), target_role.permissions or []
    )
    if not_grantable:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Cannot assign a role with permissions you do not hold: "
                f"{sorted(not_grantable)}"
            ),
        )


# =============================================================================
# Request/Response Models
# =============================================================================

#: Bounds of ``users.addressee_aliases`` (#1850).
MAX_ADDRESSEE_ALIASES = 20
MAX_ADDRESSEE_ALIAS_LENGTH = 100


class UserResponse(BaseModel):
    """Response model for user information."""
    id: int
    username: str
    first_name: str | None = None
    last_name: str | None = None
    email: str | None
    role_id: int
    role_name: str
    permissions: list[str]
    is_active: bool
    # A DEVICE account, not a person (auth-on cutover D-4b): the identity an
    # unrecognised satellite voice runs as. Gates on the satellite path read
    # this flag, never a username — so it has to be settable somewhere, and an
    # admin route is that somewhere (the alternative was a hand-written UPDATE
    # against the production DB).
    is_device_account: bool = False
    # Per-person consent that logging in requires the voice. Same reasoning as
    # `is_device_account` next to it: it has to be settable SOMEWHERE, and the
    # alternative would be a hand-written UPDATE against the production
    # database. It is set via `POST /{id}/voice-second-factor` -- not via the
    # general PATCH, because turning it on and off do NOT carry the same
    # permission (see there).
    voice_second_factor_enabled: bool = False
    # Further names the addressee rule matches this person by (#1850): a
    # married name, an issuer's spelling, "Familie Muster". Admin-maintained.
    addressee_aliases: list[str] = []
    personality_style: str = "freundlich"
    personality_prompt: str | None = None
    speaker_id: int | None
    speaker_name: str | None
    created_at: datetime
    updated_at: datetime
    last_login: datetime | None
    # True while a login lockout (per-IP or username-wide) is held in Redis for
    # this username — read-only admin signal; cleared via POST /{id}/unlock.
    locked_out: bool = False

    class Config:
        from_attributes = True


class UserListResponse(BaseModel):
    """Response model for user list."""
    users: list[UserResponse]
    total: int
    page: int
    page_size: int


class CreateUserRequest(BaseModel):
    """Request model for creating a user."""
    username: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=8)
    email: EmailStr | None = None
    first_name: str | None = Field(None, max_length=100)
    last_name: str | None = Field(None, max_length=100)
    role_id: int
    is_active: bool = True
    is_device_account: bool = False
    personality_style: str = Field("freundlich", max_length=20)
    personality_prompt: str | None = None


class UpdateUserRequest(BaseModel):
    """Request model for updating a user."""
    username: str | None = Field(None, min_length=3, max_length=100)
    email: EmailStr | None = None
    first_name: str | None = None
    last_name: str | None = None
    role_id: int | None = None
    is_active: bool | None = None
    is_device_account: bool | None = None
    personality_style: str | None = Field(None, max_length=20)
    personality_prompt: str | None = None
    # The whole list (replaces the stored one); [] clears it (#1850).
    addressee_aliases: list[str] | None = Field(None, max_length=MAX_ADDRESSEE_ALIASES)

    @field_validator("addressee_aliases")
    @classmethod
    def _aliases_match_like_names(cls, value: list[str] | None) -> list[str] | None:
        """Each alias must be matchable (two words after folding, like first +
        last name); blanks and duplicates (by their folded form) are dropped."""
        if value is None:
            return None
        from services.document_addressee import alias_key

        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            alias = (raw or "").strip()
            if not alias:
                continue
            if len(alias) > MAX_ADDRESSEE_ALIAS_LENGTH:
                raise ValueError("alias_too_long")
            key = alias_key(alias)
            if not key:
                raise ValueError("alias_needs_two_words")
            if key not in seen:
                seen.add(key)
                out.append(alias)
        return out


class ResetPasswordRequest(BaseModel):
    """Request model for resetting a user's password."""
    new_password: str = Field(..., min_length=8)


class LinkSpeakerRequest(BaseModel):
    """Request model for linking a speaker to a user."""
    speaker_id: int


class VoiceSecondFactorState(BaseModel):
    """State of the second factor on ONE'S OWN account -- consent plus blocker.

    `blocker` carries one of the machine-readable codes from
    `services/voice_factor_preconditions` (`voice_path_off`, `recognition_off`,
    `no_profile`, `no_embeddings`) or `None`. The UI translates it; no
    sentence goes out from here on purpose (see the guard on the 409 response).
    """
    enabled: bool
    blocker: str | None = None


class VoiceSecondFactorRequest(BaseModel):
    """Turn the voice as a second login factor on or off."""
    enabled: bool
    # 🛑 Required only when turning it off FOR YOURSELF. Reason in the route's
    # docstring: a token from BEFORE the consent survives it (the epoch bump is
    # deliberately omitted) and could otherwise revoke it.
    current_password: str | None = None


# =============================================================================
# Endpoints
# =============================================================================

@router.get("", response_model=UserListResponse)
async def list_users(
    page: int = 1,
    page_size: int = 50,
    search: str | None = None,
    role_id: int | None = None,
    is_active: bool | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission(Permission.USERS_VIEW))
):
    """
    List all users with optional filtering.

    Requires: users.view permission
    """
    # Base query
    query = select(User).options(selectinload(User.role), selectinload(User.speaker))

    # Apply filters
    if search:
        safe_search = _escape_like(search)
        query = query.where(
            User.username.ilike(f"%{safe_search}%") |
            User.email.ilike(f"%{safe_search}%")
        )
    if role_id:
        query = query.where(User.role_id == role_id)
    if is_active is not None:
        query = query.where(User.is_active == is_active)

    # Get total count
    count_query = select(func.count()).select_from(query.subquery())
    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # Apply pagination
    offset = (page - 1) * page_size
    query = query.order_by(User.username).offset(offset).limit(page_size)

    result = await db.execute(query)
    users = result.scalars().all()

    # One Redis SCAN for the whole page (fail-open → nobody shows as locked).
    # 🛑 The SCAN also returns the second factor's lockouts: those live in the
    # same key space, just under `voice2fa:<id>` instead of the username
    # (separate, so a failed voice attempt does not lock the password path as
    # well). Previously only the username was checked -- the list reported
    # "not locked" while the person could not get in.
    locked = await login_lockout.locked_usernames()

    return UserListResponse(
        users=[
            UserResponse(
                id=user.id,
                username=user.username,
                first_name=user.first_name,
                last_name=user.last_name,
                addressee_aliases=list(user.addressee_aliases or []),
                email=user.email,
                role_id=user.role_id,
                role_name=user.role.name if user.role else "Unknown",
                permissions=user.get_permissions(),
                is_active=user.is_active,
                is_device_account=bool(user.is_device_account),
                voice_second_factor_enabled=bool(user.voice_second_factor_enabled),
                personality_style=user.personality_style,
                personality_prompt=user.personality_prompt,
                speaker_id=user.speaker_id,
                speaker_name=user.speaker.name if user.speaker else None,
                created_at=user.created_at,
                updated_at=user.updated_at,
                last_login=user.last_login,
                locked_out=(
                    user.username.strip().lower() in locked
                    or voice_factor_lock_id(user.id) in locked
                ),
            )
            for user in users
        ],
        total=total,
        page=page,
        page_size=page_size
    )


@router.get("/{user_id}", response_model=UserResponse)
async def get_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission(Permission.USERS_VIEW))
):
    """
    Get a specific user by ID.

    Requires: users.view permission
    """
    result = await db.execute(
        select(User)
        .options(selectinload(User.role), selectinload(User.speaker))
        .where(User.id == user_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    return UserResponse(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        addressee_aliases=list(user.addressee_aliases or []),
        email=user.email,
        role_id=user.role_id,
        role_name=user.role.name if user.role else "Unknown",
        permissions=user.get_permissions(),
        is_active=user.is_active,
        is_device_account=bool(user.is_device_account),
        voice_second_factor_enabled=bool(user.voice_second_factor_enabled),
        personality_style=user.personality_style,
        personality_prompt=user.personality_prompt,
        speaker_id=user.speaker_id,
        speaker_name=user.speaker.name if user.speaker else None,
        created_at=user.created_at,
        updated_at=user.updated_at,
        last_login=user.last_login,
        locked_out=(
            await login_lockout.has_any_lock(user.username)
            or await login_lockout.has_any_lock(voice_factor_lock_id(user.id))
        ),
    )


@router.post("", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    request: CreateUserRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission(Permission.USERS_MANAGE))
):
    """
    Create a new user.

    Requires: users.manage permission
    """
    # Check username uniqueness
    existing = await db.execute(select(User).where(User.username == request.username))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already exists"
        )

    # Check email uniqueness if provided
    if request.email:
        existing = await db.execute(select(User).where(User.email == request.email))
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email already registered"
            )

    # Verify role exists
    role = await get_role_by_id(db, request.role_id)
    if not role:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Role not found"
        )

    # Grant-only-what-you-hold (security audit H2): a non-admin users.manage
    # holder cannot mint an account whose role carries permissions above their
    # own (e.g. create a new Admin).
    _reject_role_escalation(current_user, role)

    # Validate password
    is_valid, error = validate_password(request.password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error
        )

    # Create user
    user = User(
        username=request.username,
        first_name=request.first_name,
        last_name=request.last_name,
        email=request.email,
        password_hash=get_password_hash(request.password),
        role_id=request.role_id,
        is_active=request.is_active,
        is_device_account=request.is_device_account,
        personality_style=request.personality_style,
        personality_prompt=request.personality_prompt,
    )

    db.add(user)
    await db.commit()
    await db.refresh(user, ["role"])

    await run_hooks("household_graph_changed", kind="user", mutation="created")
    logger.info(f"Created user: {user.username} by {current_user.username if current_user else 'system'}")

    return UserResponse(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        addressee_aliases=list(user.addressee_aliases or []),
        email=user.email,
        role_id=user.role_id,
        role_name=role.name,
        permissions=user.get_permissions(),
        is_active=user.is_active,
        is_device_account=bool(user.is_device_account),
        voice_second_factor_enabled=bool(user.voice_second_factor_enabled),
        personality_style=user.personality_style,
        personality_prompt=user.personality_prompt,
        speaker_id=user.speaker_id,
        speaker_name=None,
        created_at=user.created_at,
        updated_at=user.updated_at,
        last_login=user.last_login
    )


@router.patch("/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: int,
    request: UpdateUserRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission(Permission.USERS_MANAGE))
):
    """
    Update a user.

    Requires: users.manage permission
    """
    result = await db.execute(
        select(User)
        .options(selectinload(User.role), selectinload(User.speaker))
        .where(User.id == user_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    # Check username uniqueness if changing
    if request.username and request.username != user.username:
        existing = await db.execute(select(User).where(User.username == request.username))
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Username already exists"
            )
        user.username = request.username

    # Check email uniqueness if changing
    if request.email is not None and request.email != user.email:
        if request.email:  # Not removing email
            existing = await db.execute(select(User).where(User.email == request.email))
            if existing.scalar_one_or_none():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Email already registered"
                )
        user.email = request.email

    # Update role if specified
    if request.role_id is not None and request.role_id != user.role_id:
        role = await get_role_by_id(db, request.role_id)
        if not role:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Role not found"
            )

        # Block self-role-change (security audit H2): an operator must not change
        # their OWN role — the sole safe path to elevate a user is via another
        # admin. Mirrors the existing self-deactivation guard below.
        if current_user and user.id == current_user.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot change your own role",
            )

        # Grant-only-what-you-hold (security audit H2): cannot promote a user into
        # a role more privileged than the caller (e.g. assign Admin).
        _reject_role_escalation(current_user, role)

        # Last-admin guard (security audit M5): if this reassignment demotes the
        # target OUT of admin, refuse when no other active admin would remain.
        target_is_admin = user.role and has_permission(
            user.role.permissions or [], Permission.ADMIN
        )
        new_role_is_admin = has_permission(role.permissions or [], Permission.ADMIN)
        if target_is_admin and not new_role_is_admin:
            await acquire_last_admin_guard_lock(db)
            admin_ids = await active_admin_ids(db)
            if not (admin_ids - {user.id}):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Refusing: this would leave the instance with no admin",
                )

        user.role_id = request.role_id

    # Update first/last name if provided
    if request.first_name is not None:
        user.first_name = request.first_name or None
    if request.last_name is not None:
        user.last_name = request.last_name or None

    # Update active status
    if request.is_active is not None:
        # Prevent deactivating yourself
        if current_user and user.id == current_user.id and not request.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot deactivate your own account"
            )
        # Last-admin guard (security audit M5): deactivating the final active
        # admin would lock the instance out of user/role management.
        if not request.is_active and user.is_active:
            if user.role and has_permission(user.role.permissions or [], Permission.ADMIN):
                await acquire_last_admin_guard_lock(db)
                admin_ids = await active_admin_ids(db)
                if not (admin_ids - {user.id}):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Refusing: this would leave the instance with no admin",
                    )
        user.is_active = request.is_active

    # Mark (or unmark) the account as a device identity. Never your own: a
    # device account collects no memories and books no presence, so flagging
    # the account you are logged in with would silently stop your own traces.
    if request.is_device_account is not None:
        if current_user and user.id == current_user.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot mark your own account as a device account",
            )
        user.is_device_account = request.is_device_account

    if request.addressee_aliases is not None:
        user.addressee_aliases = list(request.addressee_aliases)

    # Update personality fields
    if request.personality_style is not None:
        user.personality_style = request.personality_style
    if request.personality_prompt is not None:
        user.personality_prompt = request.personality_prompt or None

    await db.commit()
    await db.refresh(user, ["role", "speaker"])

    await run_hooks("household_graph_changed", kind="user", mutation="updated")
    logger.info(f"Updated user: {user.username} by {current_user.username if current_user else 'system'}")

    return UserResponse(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        addressee_aliases=list(user.addressee_aliases or []),
        email=user.email,
        role_id=user.role_id,
        role_name=user.role.name if user.role else "Unknown",
        permissions=user.get_permissions(),
        is_active=user.is_active,
        is_device_account=bool(user.is_device_account),
        voice_second_factor_enabled=bool(user.voice_second_factor_enabled),
        personality_style=user.personality_style,
        personality_prompt=user.personality_prompt,
        speaker_id=user.speaker_id,
        speaker_name=user.speaker.name if user.speaker else None,
        created_at=user.created_at,
        updated_at=user.updated_at,
        last_login=user.last_login
    )


def _blocking_table(err: IntegrityError) -> str | None:
    """Which table still references the user, from the FK violation itself.

    Postgres says it plainly: *update or delete on table "users" violates
    foreign key constraint "atoms_owner_user_id_fkey" **on table "atoms"***.
    Reading it off the error rather than enumerating tables is the whole point —
    there are 36 blocking FKs to `users.id` today, and the next migration can add
    one without anybody remembering this route.
    """
    # NB the message names TWO tables: *on table "users" … on table "atoms"*.
    # The one we want is the second — the table still holding the reference.
    m = re.search(r'violates foreign key constraint "[^"]+" on table "([^"]+)"', str(err))
    if m:
        return m.group(1)
    orig = getattr(err, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        name = getattr(candidate, "constraint_name", None)
        if name:
            return str(name)
    return None


@router.delete("/{user_id}")
async def delete_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission(Permission.USERS_MANAGE))
):
    """
    Delete a user.

    Cannot delete yourself.

    Requires: users.manage permission
    """
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    # Prevent self-deletion
    if current_user and user.id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete your own account"
        )

    # Last-admin guard (security audit M5): deleting the final active admin would
    # lock the instance out of user/role management. active_admin_ids already
    # counts only active admins, so an inactive-admin target is unaffected.
    await acquire_last_admin_guard_lock(db)
    admin_ids = await active_admin_ids(db)
    if user.id in admin_ids and not (admin_ids - {user.id}):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Refusing: this would leave the instance with no admin",
        )

    # A user who still holds data cannot be deleted, and that is deliberate.
    # 36 foreign keys reference `users.id` WITHOUT `ON DELETE` — atoms (the
    # ownership spine: every graph node, note, conversation and memory registers
    # one), circle memberships, notifications, reminders, proposals. Postgres
    # refuses the parent DELETE, and before this the request died with a 500 that
    # named nothing.
    #
    # The fix is NOT a cascade: a member's atoms are household-tier knowledge the
    # others still read, and deleting an account must never be a quiet way to
    # delete that. So: let the database decide — it knows all 36, and it will
    # know the 37th — and turn its refusal into an answer the operator can act on.
    #
    # Catching beats pre-counting here: a pre-check would have to enumerate every
    # referencing table (and go stale), and it would still race — the victim's own
    # satellite turn can write an atom between the count and the DELETE.
    username = user.username
    try:
        # SAVEPOINT: a failed DELETE must not take the surrounding transaction
        # with it. Without it the session is poisoned and a plain rollback would
        # also discard whatever else the request had done.
        async with db.begin_nested():
            await db.delete(user)
        await db.commit()
    except IntegrityError as err:
        blocked_by = _blocking_table(err)
        logger.info(
            f"Refused to delete user '{username}': still referenced by {blocked_by}"
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            # Structured: the frontend translates on `code` (CLAUDE.md i18n rule),
            # `blocked_by` says which table for the operator and the logs.
            detail={"code": "user_still_referenced", "blocked_by": blocked_by},
        ) from err

    await run_hooks("household_graph_changed", kind="user", mutation="deleted")
    logger.info(f"Deleted user: {username} by {current_user.username if current_user else 'system'}")

    return {"message": f"User '{username}' deleted successfully"}


@router.post("/{user_id}/reset-password")
async def reset_password(
    user_id: int,
    request: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission(Permission.USERS_MANAGE))
):
    """
    Reset a user's password.

    Requires: users.manage permission
    """
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    # Validate password
    is_valid, error = validate_password(request.new_password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error
        )

    user.password_hash = get_password_hash(request.new_password)
    # Session revocation on admin-driven reset (security audit H3): the reset is
    # the canonical lever pulled when an account is compromised, so it MUST
    # invalidate the attacker's live access + refresh tokens. Bump the epoch (no
    # re-issue — the admin is not the session owner). Force a rotation too so the
    # temporary password can't linger.
    user.token_epoch = int(user.token_epoch or 0) + 1
    user.must_change_password = True
    await db.commit()

    logger.info(f"Password reset for user: {user.username} by {current_user.username if current_user else 'system'} (sessions revoked)")

    return {"message": f"Password reset for user '{user.username}'"}


@router.post("/{user_id}/unlock")
async def unlock_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission(Permission.USERS_MANAGE))
):
    """
    Clear every login lockout (per-IP and username-wide) held for a user.

    Before this route the only way out of a lock was to wait it out or delete
    Redis keys by hand (BL-0125). Idempotent: unlocking an unlocked user is a
    200 with ``cleared_keys=0``. The action is an audit-relevant admin lever, so
    it is logged at WARNING with actor and target.

    Requires: users.manage permission
    """
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    try:
        # Both counters: the password path's and the second factor's. A
        # button that clears only one reports "unlocked" and leaves the person
        # locked out.
        cleared = await login_lockout.unlock(user.username)
        cleared += await login_lockout.unlock(voice_factor_lock_id(user.id))
    except LockoutStoreUnavailable:
        # Never a false "cleared": with Redis down the lock may still stand.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Lockout store unreachable — nothing was cleared, retry later"
        )
    logger.warning(
        f"🔓 Login lockout cleared for user {user.username!r} by "
        f"{current_user.username if current_user else 'system'} "
        f"(audit: admin unlock, {cleared} Redis keys removed)"
    )
    return {
        "message": f"Login lockout cleared for user '{user.username}'",
        "cleared_keys": cleared,
    }


@router.post("/{user_id}/link-speaker", response_model=UserResponse)
async def link_speaker(
    user_id: int,
    request: LinkSpeakerRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission(Permission.USERS_MANAGE))
):
    """
    Link a speaker profile to a user for voice authentication.

    Requires: users.manage permission
    """
    # Get user
    result = await db.execute(
        select(User)
        .options(selectinload(User.role))
        .where(User.id == user_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    # Get speaker
    result = await db.execute(select(Speaker).where(Speaker.id == request.speaker_id))
    speaker = result.scalar_one_or_none()

    if not speaker:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Speaker not found"
        )

    # Check if speaker is already linked to another user
    result = await db.execute(
        select(User).where(User.speaker_id == request.speaker_id)
    )
    existing_link = result.scalar_one_or_none()

    if existing_link and existing_link.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Speaker is already linked to user '{existing_link.username}'"
        )

    user.speaker_id = request.speaker_id
    await db.commit()
    await db.refresh(user, ["speaker"])

    logger.info(f"Linked speaker '{logged_content(speaker.name)}' to user '{user.username}' by {current_user.username if current_user else 'system'}")

    return UserResponse(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        addressee_aliases=list(user.addressee_aliases or []),
        email=user.email,
        role_id=user.role_id,
        role_name=user.role.name if user.role else "Unknown",
        permissions=user.get_permissions(),
        is_active=user.is_active,
        is_device_account=bool(user.is_device_account),
        voice_second_factor_enabled=bool(user.voice_second_factor_enabled),
        personality_style=user.personality_style,
        personality_prompt=user.personality_prompt,
        speaker_id=user.speaker_id,
        speaker_name=speaker.name,
        created_at=user.created_at,
        updated_at=user.updated_at,
        last_login=user.last_login
    )


@router.delete("/{user_id}/link-speaker", response_model=UserResponse)
async def unlink_speaker(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission(Permission.USERS_MANAGE))
):
    """
    Unlink a speaker profile from a user.

    Requires: users.manage permission
    """
    result = await db.execute(
        select(User)
        .options(selectinload(User.role))
        .where(User.id == user_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    if not user.speaker_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User has no linked speaker"
        )

    user.speaker_id = None
    await db.commit()

    logger.info(f"Unlinked speaker from user '{user.username}' by {current_user.username if current_user else 'system'}")

    return UserResponse(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        addressee_aliases=list(user.addressee_aliases or []),
        email=user.email,
        role_id=user.role_id,
        role_name=user.role.name if user.role else "Unknown",
        permissions=user.get_permissions(),
        is_active=user.is_active,
        is_device_account=bool(user.is_device_account),
        voice_second_factor_enabled=bool(user.voice_second_factor_enabled),
        personality_style=user.personality_style,
        personality_prompt=user.personality_prompt,
        speaker_id=None,
        speaker_name=None,
        created_at=user.created_at,
        updated_at=user.updated_at,
        last_login=user.last_login
    )


@router.get("/{user_id}/voice-second-factor", response_model=VoiceSecondFactorState)
async def get_voice_second_factor(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_user_or_default)
):
    """Read consent and REASON on your own account.

    🛑 WHY THIS ROUTE EXISTS
    ------------------------
    The "my account" page knew only the instance-wide half of the
    preconditions (via the feature flags) and showed a reason only when the
    consent was already in place. Anyone who had not consented yet -- so
    every person in the initial state -- saw a blank "off", exactly the same
    regardless of how many preconditions were missing, and the UI
    offered a switch-on that was bound to fail with a 409. Measured in the
    household on 2026-09-29: on 6 of 7 accounts the account-bound half was the
    blocker -- precisely the half the page could not see.

    🛑 YOUR OWN ACCOUNT ONLY. The reason names a property of a person's speaker
    profile; it belongs to them. Administration sees the state through the user
    list anyway and derives its dormancy from flags and the speaker list -- a
    read route onto OTHER accounts would be new attack surface with no new
    benefit.

    Requires: signed in, and `user_id` is your own account.
    """
    # Same order as on the write path: caller first, then instance mode, then
    # permission -- and the permission BEFORE the database, so the answer does
    # not reveal which ids exist.
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    if not settings.auth_enabled:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                "Consent needs an authenticated person — this instance runs with "
                "authentication disabled."
            ),
        )
    if user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only read the second-factor state of your own account.",
        )

    from services.voice_factor_preconditions import voice_factor_blocker

    return VoiceSecondFactorState(
        enabled=bool(current_user.voice_second_factor_enabled),
        blocker=await voice_factor_blocker(db, current_user),
    )


@router.post("/{user_id}/voice-second-factor", response_model=UserResponse)
async def set_voice_second_factor(
    user_id: int,
    request: VoiceSecondFactorRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_user_or_default)
):
    """Turn the voice on or off as a second login factor.

    🛑 TURNING IT ON AND TURNING IT OFF ARE NOT THE SAME RIGHT
    ----------------------------------------------------------
    An ECAPA voiceprint is biometric data (Art. 9 GDPR). The fact that a LOGIN
    requires it is a consent -- and nobody can give a consent on someone
    else's behalf. Therefore:

    * **Turning it on only for yourself** -- and being SIGNED IN is enough for
      that. Not even an administrator may impose it on another account; that
      would not be administration but forced biometric enrolment.

      🛑 The route therefore no longer requires `users.manage`. That used to stand
      in front of BOTH directions, which put the consent out of reach for the
      very person whose voice it is about: a household member without the
      management permission could neither consent nor see their own state. A
      consent under Art. 9 GDPR that only a third party can give is not one.
      Arming your own factor adds an ADDITIONAL hurdle on your own account --
      not an escalation.

      🛑 CORRECTION: this used to say that revoking required having passed the
      factor. That was WRONG. Turning it on does not bump `token_epoch`, so a
      token from BEFORE the consent survives it and renews itself via
      `/auth/refresh` (which does not check the factor). That is why turning it
      off for yourself now requires the password -- see below.
    * **Turning it off for yourself** (signed in is enough); **for another
      account only with `admin`.** That REMOVES a requirement, and it is
      exactly the documented recovery path when a microphone breaks or someone
      is hoarse: there is deliberately no fallback to the password alone
      (`.claude/rules/auth.md`).

      🛑 Why `admin` and not `users.manage`: the way back is also a way in.
      Whoever removes another account's second factor silently lowers its login
      to the password alone -- and can then try that password with no voice in
      the way. That is MORE than a password reset (which on its own does not
      get past an armed second factor). `users.manage` is a delegable
      permission without `admin` (`models/permissions.py`), and the same file
      explicitly defends this principal against escalation elsewhere. For your
      OWN account being signed in is enough: revoking your own factor is
      nobody's escalation.

    This route exists separately from the general `PATCH /{id}` because there
    both directions would carry the same permission -- the asymmetry could not
    be expressed.

    🛑 TURNING IT ON WITHOUT A PROFILE WOULD LOCK YOU OUT
    -----------------------------------------------------
    `POST /auth/voice` checks 1:1 against the linked speaker profile and
    refuses fail-closed when there is none. An account with the consent set but
    no profile with embeddings would therefore NEVER get in -- and the way out
    would be this route again. So it is checked here rather than repaired
    there.

    Requires: signed in. Your own account in both directions; turning it off on
    ANOTHER account requires `admin`, turning it on for another account is
    always a 403.
    """
    # 🛑 NO CALLER, NO DECISION -- and in BOTH directions.
    #
    # `get_user_or_default` always returns a user (with auth off, the
    # administrator), so `None` cannot arrive here. The guard stands anyway,
    # because the earlier `is not None` additions failed ASYMMETRICALLY: when
    # turning on, `None` closed the door (not me -> 403); when turning off it
    # opened it (the whole `elif` condition became False and the write went
    # through -- anyone could have taken anyone's factor away). A fault
    # tolerance that closes on one side and opens on the other is worse than
    # none: it looks like a safeguard.
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )

    # 🛑 WITHOUT AUTHENTICATION THERE IS NO "SELF", AND SO NO CONSENT EITHER.
    #
    # With `AUTH_ENABLED=false`, `get_user_or_default` resolves EVERY caller
    # to the administrator account. `is_self` would then be true, and whoever
    # reaches the port could impose the second factor on the administrator --
    # the switch-on direction deliberately does NOT check `voice_auth_enabled`
    # (see below), so the write would go through even on an instance with a
    # dormant voice path and would become armed the moment somebody sets
    # `AUTH_ENABLED=true`.
    #
    # This is a REGRESSION of that relaxation: previously `require_permission`
    # returned `None` in this mode, `is_self` was false, and turning it on
    # always ended in a 403. A consent under Art. 9 GDPR requires a person;
    # "whoever is at the port, resolved to admin" is not one.
    if not settings.auth_enabled:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                "Consent needs an authenticated person — this instance runs with "
                "authentication disabled."
            ),
        )

    # 🛑 PERMISSION BEFORE DATABASE. The decision "may this caller do this at
    # all" depends only on `user_id` and the caller -- not on the loaded
    # account. With the query first, the answer for an unauthorised caller
    # distinguished 404 (does not exist) from 403 (exists, not yours): an
    # enumeration oracle over the entire id space, open to every signed-in
    # member. Previously `require_permission(USERS_MANAGE)` denied entry
    # before the query; with the relaxation that protection falls away, so
    # the ordering has to replace it.
    is_self = user_id == current_user.id
    actor = current_user.username

    if request.enabled and not is_self:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Voice as a second factor can only be enabled by the account "
                "holder — a voiceprint requirement is a consent, not a setting."
            ),
        )
    if not request.enabled and not is_self and not has_permission(
        current_user.get_permissions(), Permission.ADMIN
    ):
        # Turning off someone else's factor is the way back AND a way in: it
        # silently lowers another account to the password alone.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Switching off someone else's second factor requires admin — it "
                "lowers that account to password-only."
            ),
        )

    result = await db.execute(
        select(User)
        .options(selectinload(User.role), selectinload(User.speaker))
        .where(User.id == user_id)
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    # 🛑 TURNING IT OFF FOR YOURSELF REQUIRES THE PASSWORD AGAIN.
    #
    # Turning it on does NOT bump `token_epoch` (an epoch jump would sign the
    # person out at the moment of consenting -- on a single-admin instance with
    # a jammed voice path, an immediate lockout). Consequence: a token from
    # BEFORE the consent survives it, renews itself via `/auth/refresh` (which
    # does not check the factor), and could otherwise remove the factor
    # permanently -- exactly what it protects against. That used to require
    # `users.manage`; with the relaxation that protection falls away.
    #
    # The password replaces it: whoever only captured a token does not get
    # through. Whoever also has the password was separated by the voice alone
    # anyway -- so the factor loses nothing it had before.
    #
    # 🛑 Requiring a VOICE sample would be circular: the person who cannot speak
    # is exactly the one who needs this path. For ANOTHER account the question
    # does not arise -- `admin` stands there, and an administrator does not
    # know the other person's password.
    if not request.enabled and is_self and user.voice_second_factor_enabled:
        from services.auth_service import verify_password

        if not request.current_password or not verify_password(
            request.current_password, user.password_hash
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Current password is required to remove your own second factor",
            )

    if request.enabled:
        # A device account does not speak. It does not sign in via
        # `/auth/login` either, so the hurdle would never apply to it -- but an
        # account with the consent set that can never redeem it is a state
        # nobody can use. Better said here than guessed at later.
        if user.is_device_account:
            from services.voice_factor_preconditions import DEVICE_ACCOUNT

            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=DEVICE_ACCOUNT,
            )

        # The same checker as in `/auth/login` and `/auth/voice`: an armed
        # consent that cannot be redeemed is not security but a trap.
        # `voice_auth_enabled` is deliberately NOT checked here -- otherwise
        # the cutover order (consents first, then the flag) would not be
        # possible; the dormancy is documented there.
        from services.voice_factor_preconditions import (
            RECOGNITION_OFF,
            voice_path_blocker,
            voice_profile_blocker,
        )

        blocker = await voice_profile_blocker(db, user)
        if blocker is None and voice_path_blocker() == RECOGNITION_OFF:
            blocker = RECOGNITION_OFF
        if blocker is not None:
            # 🛑 THE CODE GOES OUT, NOT THE SENTENCE.
            #
            # Three hard-coded ENGLISH sentences used to stand here, and they
            # were the only place the person learned the reason at all -- so a
            # German-speaking household member read English. That violates the
            # i18n rule, and the root was the construction: the
            # machine-readable codes already existed and served only as keys to
            # look up prose. Now the code goes out and the UI translates it --
            # the same codes that `GET /{id}/voice-second-factor` returns, so
            # there is ONE vocabulary.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=blocker,
            )
    user.voice_second_factor_enabled = bool(request.enabled)
    await db.commit()
    # NOT a bare `db.refresh(user)`: that also expires `role` and `speaker`,
    # which were fetched above with `selectinload` -- the next access to them
    # would be a lazy load outside the greenlet loop (MissingGreenlet). The
    # sessions run with `expire_on_commit=False`, so the commit is enough.

    # Logged because it is a consent: who gave it, when, and on which account
    # it was set or withdrawn.
    # 🛑 REMOVING a consent weighs more than granting one: it lowers an account
    # to the password alone. The same subsystem checker already writes a
    # WARNING when the hurdle goes dormant BY ITSELF
    # (`voice_factor_preconditions`) -- a human taking it away must not be
    # logged more quietly than it falling asleep on its own.
    if request.enabled:
        logger.info(f"Voice second factor enabled for user {user.id} by {actor}")
    else:
        logger.warning(
            f"Voice second factor REMOVED for user {user.id} by {actor} — "
            f"that account is back to password-only"
        )
    return UserResponse(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        addressee_aliases=list(user.addressee_aliases or []),
        email=user.email,
        role_id=user.role_id,
        role_name=user.role.name if user.role else "Unknown",
        permissions=user.get_permissions(),
        is_active=user.is_active,
        is_device_account=bool(user.is_device_account),
        voice_second_factor_enabled=bool(user.voice_second_factor_enabled),
        personality_style=user.personality_style,
        personality_prompt=user.personality_prompt,
        speaker_id=user.speaker_id,
        speaker_name=user.speaker.name if user.speaker else None,
        created_at=user.created_at,
        updated_at=user.updated_at,
        last_login=user.last_login,
    )
