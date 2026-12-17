"""
Authentication Service for Renfield

Provides JWT-based authentication, password hashing, and permission checks.
"""
import secrets
from datetime import UTC, datetime, timedelta
from typing import Union
from uuid import uuid4

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from loguru import logger
from passlib.context import CryptContext
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.database import Role, User
from models.permissions import DEFAULT_ROLES, Permission
from services.database import get_db
from utils.config import settings

# Password hashing context
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# Precomputed bcrypt hash used to equalize login timing on the "user not found"
# path (security audit M3). Without it, authenticate_user early-returns for an
# unknown username WITHOUT running bcrypt (~0ms) while a real username spends a
# full bcrypt round (~250ms) — a timing oracle that enumerates valid usernames,
# defeating the deliberately-opaque 401. We run one throwaway verify against this
# hash on the not-found branch so both branches cost the same. Computed once at
# import (a single bcrypt round) to stay valid against the live bcrypt backend.
_DUMMY_PASSWORD_HASH = pwd_context.hash("renfield-login-timing-equalizer")

# OAuth2 scheme for token extraction (the Authorization: Bearer header). Kept as
# the private base extractor; the public `oauth2_scheme` dependency below reads a
# cookie first (JWT HttpOnly-cookie migration). tokenUrl is where a token is minted.
_bearer_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)


async def _cookie_or_bearer_token(request: Request) -> str | None:
    """Resolve the access token cookie-first, then Bearer header.

    When ``auth_cookie_enabled`` and the HttpOnly access cookie is present it
    wins; otherwise fall back to ``Authorization: Bearer`` — so the Reva
    fragment→localStorage→Bearer path, the voice-server, and any legacy client
    keep working (the migration's backward-compat seam). Never raises (mirrors
    ``auto_error=False``): returns ``None`` when no token. Flag off → behaves
    exactly like the bare bearer scheme. (The CSRF middleware independently
    re-derives cookie-vs-bearer from access-cookie presence on the raw request.)
    """
    if settings.auth_cookie_enabled:
        cookie_token = request.cookies.get(settings.auth_cookie_name)
        if cookie_token:
            return cookie_token
    return await _bearer_scheme(request)


# The dependency every auth dependency injects. Rebinding it here (instead of the
# raw OAuth2PasswordBearer) makes all of get_current_user/get_optional_user/
# require_auth/require_permission/get_user_or_default cookie-aware with zero
# call-site edits.
oauth2_scheme = _cookie_or_bearer_token

# JWT configuration
ALGORITHM = "HS256"

# Endpoints a user with must_change_password=True may still reach (#694). A
# flagged user is otherwise 403'd until they rotate their password — but they
# must be able to actually DO the rotation (change-password), see their own
# state (me/status), and log out. Matched on the full request path.
_PASSWORD_CHANGE_ALLOWED_PATHS = frozenset({
    "/api/auth/change-password",
    "/api/auth/me",
    "/api/auth/status",
    "/api/auth/logout",
})


# =============================================================================
# Password Utilities
# =============================================================================

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against a hash."""
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    """Generate password hash."""
    return pwd_context.hash(password)


def validate_password(password: str) -> tuple[bool, str]:
    """
    Validate password against policy.

    Returns:
        Tuple of (is_valid, error_message)
    """
    if len(password) < settings.password_min_length:
        return False, f"Password must be at least {settings.password_min_length} characters"
    return True, ""


# =============================================================================
# JWT Token Utilities
# =============================================================================

# Claim stamped on every token minted while DB_AUTH_ENABLED=false (#1345).
# With the local password provider off, decode_token refuses a token WITHOUT it:
# a session that began under db auth (a local password) does not outlive the
# switch, without any stored state or operator step. Flag on: no claim is
# stamped and none is required — token payloads stay byte-identical.
DB_AUTH_OFF_CLAIM = "nodb"


def _stamp_auth_posture(to_encode: dict) -> None:
    if not settings.db_auth_enabled:
        to_encode[DB_AUTH_OFF_CLAIM] = True


def create_access_token(
    data: dict,
    expires_delta: timedelta | None = None,
    token_epoch: int | None = None,
) -> str:
    """
    Create a JWT access token.

    Args:
        data: Payload data (should include "sub" for user identification)
        expires_delta: Optional custom expiration time
        token_epoch: The user's current ``token_epoch`` (security audit H3/H4).
            When provided it is embedded as the ``epoch`` claim; ``get_current_user``
            rejects a token whose ``epoch`` is older than the user's live
            ``token_epoch``, so bumping the column invalidates every outstanding
            token (session revocation on password change / logout).

    Returns:
        Encoded JWT token string
    """
    to_encode = data.copy()

    if expires_delta:
        expire = datetime.now(UTC).replace(tzinfo=None) + expires_delta
    else:
        expire = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=settings.access_token_expire_minutes)

    to_encode.update({
        "exp": expire,
        "type": "access",
        "jti": str(uuid4()),
    })
    if token_epoch is not None:
        to_encode["epoch"] = token_epoch
    _stamp_auth_posture(to_encode)

    encoded_jwt = jwt.encode(to_encode, settings.secret_key.get_secret_value(), algorithm=ALGORITHM)
    return encoded_jwt


def create_refresh_token(user_id: int, token_epoch: int | None = None) -> str:
    """
    Create a JWT refresh token.

    Refresh tokens have longer expiration and can only be used to get new access
    tokens. ``token_epoch`` is embedded (when provided) so a session-revocation
    epoch bump invalidates the refresh token too (security audit H3/H4).
    """
    expire = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=settings.refresh_token_expire_days)

    to_encode = {
        "sub": str(user_id),
        "exp": expire,
        "type": "refresh",
        "jti": str(uuid4()),
    }
    if token_epoch is not None:
        to_encode["epoch"] = token_epoch
    _stamp_auth_posture(to_encode)

    encoded_jwt = jwt.encode(to_encode, settings.secret_key.get_secret_value(), algorithm=ALGORITHM)
    return encoded_jwt


# WS-faucet token scopes. Each is a short-lived (~90s) type="access" token minted
# by /api/ws/token for a specific handshake and REJECTED by the REST API
# (get_current_user) so a token harvested from a WS URL / proxy log can't be
# replayed against /api/*.
#   "ws"    → renfield's own /ws/* (chat, kiosk, kg) — authenticate_websocket accepts it.
#   "voice" → the browser voice WS to the external voice-server, whose verify path
#             (internal_auth.verify) accepts any non-"ws" scope. This replaces the
#             full 24h access JWT the voice path used to ship in ?token= — the last
#             JS-readable long-lived-token exposure (JWT-cookie migration follow-up).
WS_FAUCET_SCOPES = frozenset({"ws", "voice"})


def create_ws_token_jwt(
    user_id: int, token_epoch: int | None = None, scope: str = "ws"
) -> str:
    """
    Mint a SHORT-LIVED, faucet-scoped access JWT for a browser WebSocket handshake
    (security audit M2 + voice-WS migration).

    The web client passes the token as ``?token=`` on the WebSocket URL, which
    lands in reverse-proxy access logs / history / Referer. Handing over the full
    24h API access token there is the vulnerability; this token instead:
      - lives only ``ws_jwt_expire_seconds`` (~90s) — long enough to open the
        socket, far too short to be useful if harvested from a log later, and
      - carries a faucet ``scope`` (``ws``/``voice``, see ``WS_FAUCET_SCOPES``),
        which :func:`get_current_user` REJECTS, so even within its lifetime it is
        useless against the REST API.
    It is a normal ``type="access"`` token. ``scope="ws"`` is accepted by
    ``authenticate_websocket`` (renfield's own /ws/*); ``scope="voice"`` is
    accepted by the voice-server's verify path but rejected by both the REST guard
    and ``authenticate_websocket`` (it's only for the voice handshake). Stateless
    (survives the single-replica Recreate restart), unlike the device token store.
    """
    if scope not in WS_FAUCET_SCOPES:
        raise ValueError(f"invalid WS faucet scope: {scope!r}")
    expire = datetime.now(UTC).replace(tzinfo=None) + timedelta(
        seconds=settings.ws_jwt_expire_seconds
    )
    to_encode = {
        "sub": str(user_id),
        "exp": expire,
        "type": "access",
        "scope": scope,
        "jti": str(uuid4()),
    }
    if token_epoch is not None:
        to_encode["epoch"] = token_epoch
    _stamp_auth_posture(to_encode)
    return jwt.encode(to_encode, settings.secret_key.get_secret_value(), algorithm=ALGORITHM)


def decode_token(token: str) -> dict | None:
    """
    Decode and validate a JWT token.

    With ``DB_AUTH_ENABLED=false`` a token minted before the switch (no
    ``DB_AUTH_OFF_CLAIM``) is invalid: every reader — REST, refresh, WebSocket,
    internal verify, logout — goes through here, so no pre-switch session
    survives (#1345).

    Returns:
        Decoded payload if valid, None otherwise
    """
    try:
        payload = jwt.decode(token, settings.secret_key.get_secret_value(), algorithms=[ALGORITHM])
    except JWTError as e:
        logger.debug(f"JWT decode error: {e}")
        return None
    if not settings.db_auth_enabled and payload.get(DB_AUTH_OFF_CLAIM) is not True:
        logger.debug("JWT refused: minted before DB_AUTH_ENABLED=false (pre-switch session)")
        return None
    return payload


# =============================================================================
# User Authentication
# =============================================================================

async def authenticate_user(
    db: AsyncSession,
    username: str,
    password: str
) -> User | None:
    """
    Authenticate a user by username and password.

    Args:
        db: Database session
        username: Username to authenticate
        password: Plain text password

    Returns:
        User object if authentication successful, None otherwise
    """
    result = await db.execute(
        select(User)
        .options(selectinload(User.role))
        .where(User.username == username)
    )
    user = result.scalar_one_or_none()

    if not user:
        # Spend one bcrypt round against a dummy hash so an unknown username costs
        # the same as a real one (security audit M3 — no timing enumeration oracle).
        verify_password(password, _DUMMY_PASSWORD_HASH)
        return None

    if not verify_password(password, user.password_hash):
        return None

    if not user.is_active:
        return None

    return user


# M5 last-admin guard — TOCTOU fix (#1116). The four guarded mutations
# (demote via role change, deactivate, delete, strip admin from a role) all
# read active_admin_ids() then mutate+commit. Without serialization, two
# concurrent txns targeting DIFFERENT admins on a 2-admin instance can both
# pass "would this leave zero admins?" and race to zero. Each guarded path
# takes this single transaction-scoped advisory lock BEFORE the check, so they
# serialize; the lock auto-releases at commit/rollback. Postgres-only — a no-op
# on sqlite (tests), where there is no cross-connection concurrency to guard.
_LAST_ADMIN_GUARD_LOCK_KEY = 0x4D354C41  # "M5LA" (M5 Last-Admin)


async def acquire_last_admin_guard_lock(db: AsyncSession) -> None:
    """Serialize the last-admin guards (see note above). Call before
    active_admin_ids() in every mutation that could remove an admin."""
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:k)"),
            {"k": _LAST_ADMIN_GUARD_LOCK_KEY},
        )


async def active_admin_ids(db: AsyncSession) -> set[int]:
    """
    Ids of ACTIVE users whose role currently grants ``Permission.ADMIN``
    (security audit M5 — last-admin lockout guard). The user/role mutation routes
    use this to refuse any operation that would leave the instance with zero
    admins (self-demotion, demoting/deleting the last admin, or stripping ``admin``
    from the only admin-granting role) — a lockout only a DB edit could recover.
    """
    from models.permissions import has_permission

    result = await db.execute(
        select(User.id, Role.permissions)
        .join(Role, User.role_id == Role.id)
        .where(User.is_active.is_(True))
    )
    return {
        uid for uid, perms in result.all()
        if has_permission(perms or [], Permission.ADMIN)
    }


async def get_user_by_id(db: AsyncSession, user_id: int) -> User | None:
    """Get a user by ID with role loaded."""
    result = await db.execute(
        select(User)
        .options(selectinload(User.role))
        .where(User.id == user_id)
    )
    return result.scalar_one_or_none()


async def get_user_by_username(db: AsyncSession, username: str) -> User | None:
    """Get a user by username with role loaded."""
    result = await db.execute(
        select(User)
        .options(selectinload(User.role))
        .where(User.username == username)
    )
    return result.scalar_one_or_none()


# =============================================================================
# FastAPI Dependencies
# =============================================================================

# Seconds a client is told to wait when the revocation store is unreachable.
REVOCATION_UNAVAILABLE_RETRY_AFTER = 5


async def revocation_status_or_503(blacklist, jti: str) -> bool:
    """Ask the revocation store; an unreachable store answers 503, never 401.

    Fail closed either way — the request is rejected. A 401 would tell the client
    its session is over and the frontend would drop it; the session is fine, only
    the check could not run (#1797).
    """
    from services.token_blacklist import RevocationCheckUnavailable

    try:
        return await blacklist.is_blacklisted(jti)
    except RevocationCheckUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication temporarily unavailable",
            headers={"Retry-After": str(REVOCATION_UNAVAILABLE_RETRY_AFTER)},
        ) from None


async def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
) -> User | None:
    """
    FastAPI dependency to get the current authenticated user.

    If auth is disabled, returns None (endpoints should handle this).
    If auth is enabled but token is invalid/missing, raises 401.

    ``request`` is auto-injected by FastAPI when this is used as a dependency;
    it is optional so the direct positional call in ``get_optional_user`` keeps
    working. It is used only to enforce ``must_change_password`` (#694).
    """
    # If auth is disabled, return None (anonymous access)
    if not settings.auth_enabled:
        return None

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = decode_token(token)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check token type
    if payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # A faucet-scoped token (security audit M2 + voice-WS migration) is ONLY valid
    # on its WebSocket handshake, never against the REST API — reject any WS-faucet
    # scope here so a short-lived ws/voice token harvested from a proxy log can't be
    # replayed as an API bearer.
    if payload.get("scope") in WS_FAUCET_SCOPES:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token scope",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check if token has been revoked (logout)
    jti = payload.get("jti")
    if jti:
        from services.token_blacklist import token_blacklist
        if await revocation_status_or_503(token_blacklist, jti):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token has been revoked",
                headers={"WWW-Authenticate": "Bearer"},
            )

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = await get_user_by_id(db, int(user_id))
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        from utils.metrics import record_authz_denied
        record_authz_denied("inactive_account")
        logger.warning(f"Access denied: inactive account (user_id={user.id})")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is disabled"
        )

    # Session-revocation epoch (security audit H3/H4). A token minted before the
    # user's token_epoch was last bumped (password change / explicit revoke) is
    # rejected. Tokens minted before this feature carry no `epoch` claim → 0;
    # existing users default token_epoch=0 → 0 < 0 is False, so no mass logout on
    # deploy. Enforced against DB truth, like the must_change_password gate.
    if int(payload.get("epoch", 0) or 0) < int(getattr(user, "token_epoch", 0) or 0):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Enforce forced password rotation (#694). A user flagged
    # must_change_password may reach only the allowlisted endpoints (change the
    # password, read own state, log out); everything else is 403 until they
    # rotate. Enforced here — the single chokepoint every authenticated route
    # passes through — using DB truth rather than a token claim, so a token
    # minted before the flag was set is still blocked. `request` is None only on
    # the internal get_optional_user path, which is fine to leave unenforced
    # (those endpoints already tolerate anonymous callers).
    if user.must_change_password and request is not None:
        if request.url.path not in _PASSWORD_CHANGE_ALLOWED_PATHS:
            from utils.metrics import record_authz_denied
            record_authz_denied("password_change_required")
            logger.warning(
                f"Access denied: password change required "
                f"(user_id={user.id}, path={request.url.path})"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="password_change_required",
            )

    return user


async def get_optional_user(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
) -> User | None:
    """
    FastAPI dependency to optionally get the current user.

    Returns None if not authenticated (doesn't raise exception).
    Useful for endpoints that work differently for authenticated vs anonymous users.
    """
    if not token:
        return None

    try:
        return await get_current_user(token, db, request)
    except HTTPException as exc:
        # A missing/invalid token → anonymous (the point of "optional"). But a
        # must_change_password user must NOT be silently downgraded to anonymous
        # here (#694 review): that would let an optional-auth endpoint serve its
        # anonymous branch to a flagged user instead of blocking them. Re-raise
        # the forced-rotation 403 so the gate holds consistently across required
        # and optional auth.
        if exc.status_code == status.HTTP_403_FORBIDDEN and exc.detail == "password_change_required":
            raise
        # The revocation store is down (#1797): the token is neither valid nor
        # invalid. Downgrading to anonymous would answer 401 "authentication
        # required" on optional-auth routes — the outage would read as "logged
        # out" again. Pass the 503 through.
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            raise
        return None


def require_auth(user: User = Depends(get_current_user)) -> User:
    """
    FastAPI dependency that requires authentication.

    Raises 401 if not authenticated (even when auth is disabled globally).
    """
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_user_or_default(
    current_user: User | None = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    """
    FastAPI dependency for routes that need a concrete User but
    support auth-disabled single-user deploys.

    - Auth enabled + authenticated → returns the User.
    - Auth enabled + missing/invalid token → 401 (raised by
      `get_current_user` before we run).
    - Auth disabled (AUTH_ENABLED=false) → resolves to the admin
      user (or the first user by id if `admin` is gone). Matches
      the Circles-v1 "single-user mode sees everything" pattern
      documented in CLAUDE.md.

    Use this for routes that need to scope data by user_id and
    must also work on solo / home deploys where auth is off.
    """
    if current_user is not None:
        return current_user

    # Auth-disabled: resolve to the admin user. Eager-load `role` here
    # — without it, downstream helpers that traverse `user.role.*`
    # (`user.has_permission(...)`, `user.get_permissions()`) trip
    # MissingGreenlet inside the async handler and silently return
    # the wrong answer when wrapped in try/except. Class of bug: the
    # `_user_is_admin` helper in api/routes/skills.py returned False
    # in auth-disabled deploys until #617 worked around it.
    admin = (await db.execute(
        select(User).where(User.username == "admin")
        .options(selectinload(User.role))
        .limit(1)
    )).scalar_one_or_none()
    if admin is not None:
        return admin
    # Admin was deleted/renamed — fall back to the first user by id.
    first = (await db.execute(
        select(User).options(selectinload(User.role)).order_by(User.id).limit(1)
    )).scalar_one_or_none()
    if first is not None:
        return first
    # No users at all — this is a bootstrap-edge deploy; fail loud.
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            "Auth is disabled and no users exist — bootstrap a user via "
            "`/api/auth/register` or seed the DB before using this endpoint."
        ),
    )


# =============================================================================
# Permission Checking Dependencies
# =============================================================================

def require_permission(permission: Union[Permission, str]):
    """
    Create a FastAPI dependency that requires a specific permission.

    Usage:
        @router.get("/admin/stats")
        async def admin_stats(user: User = Depends(require_permission(Permission.ADMIN))):
            ...
    """
    async def permission_checker(
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db)
    ) -> User:
        # If auth is disabled, allow access
        if not settings.auth_enabled:
            return user

        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Convert string to Permission enum if needed
        perm_value = permission.value if isinstance(permission, Permission) else permission

        if not user.has_permission(perm_value):
            from utils.metrics import record_authz_denied
            record_authz_denied(perm_value)
            logger.warning(
                f"Authz denied: user_id={user.id} lacks permission {perm_value!r}"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission required: {perm_value}"
            )

        return user

    return permission_checker


def require_any_permission(permissions: list[Union[Permission, str]]):
    """
    Create a FastAPI dependency that requires any of the specified permissions.
    """
    async def permission_checker(
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db)
    ) -> User:
        if not settings.auth_enabled:
            return user

        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )

        for permission in permissions:
            perm_value = permission.value if isinstance(permission, Permission) else permission
            if user.has_permission(perm_value):
                return user

        perm_values = [p.value if isinstance(p, Permission) else p for p in permissions]
        from utils.metrics import record_authz_denied
        record_authz_denied(",".join(perm_values))
        logger.warning(
            f"Authz denied: user_id={user.id} lacks any of {perm_values!r}"
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"One of these permissions required: {perm_values}"
        )

    return permission_checker


# =============================================================================
# Role Management
# =============================================================================

async def get_role_by_name(db: AsyncSession, name: str) -> Role | None:
    """Get a role by name."""
    result = await db.execute(select(Role).where(Role.name == name))
    return result.scalar_one_or_none()


async def get_role_by_id(db: AsyncSession, role_id: int) -> Role | None:
    """Get a role by ID."""
    result = await db.execute(select(Role).where(Role.id == role_id))
    return result.scalar_one_or_none()


async def ensure_default_roles(db: AsyncSession) -> list[Role]:
    """
    Ensure default system roles exist.

    Creates Admin, Familie, and Gast roles if they don't exist.
    Returns list of created/existing roles.
    """
    roles = []

    for role_config in DEFAULT_ROLES:
        existing = await get_role_by_name(db, role_config["name"])

        if existing:
            # Merge new permissions into existing system roles (additive only)
            if existing.is_system:
                expected = set(role_config["permissions"])
                current = set(existing.permissions or [])
                missing = expected - current
                if missing:
                    existing.permissions = list(current | expected)
                    logger.info(f"Updated system role {existing.name}: added {missing}")
            roles.append(existing)
        else:
            role = Role(
                name=role_config["name"],
                description=role_config["description"],
                permissions=role_config["permissions"],
                is_system=role_config["is_system"]
            )
            db.add(role)
            roles.append(role)
            logger.info(f"Created default role: {role_config['name']}")

    await db.commit()
    return roles


async def ensure_admin_user(db: AsyncSession) -> User | None:
    """
    Ensure a default admin user exists.

    Creates an admin user with default credentials if no users exist.

    Skipped when ``DB_AUTH_ENABLED=false`` (#1345): the local password provider
    is out of the walk, so a bootstrap password could never log in — it would
    be a dead credential, and a live one the day db auth is switched back on,
    beside the directory's authority. The first admin comes from the directory
    (identity consumer) or is promoted by an operator.
    """
    # Check if any users exist
    result = await db.execute(select(User).limit(1))
    existing_user = result.scalar_one_or_none()

    if existing_user:
        return None  # Users already exist, don't create default admin

    if not settings.db_auth_enabled:
        logger.warning(
            "DB_AUTH_ENABLED=false — default admin bootstrap skipped (a local "
            "password could not log in). Grant the Admin role to a directory "
            "user instead."
        )
        return None

    # Get or create admin role
    admin_role = await get_role_by_name(db, "Admin")
    if not admin_role:
        roles = await ensure_default_roles(db)
        admin_role = next((r for r in roles if r.name == "Admin"), None)

    if not admin_role:
        logger.error("Could not find or create Admin role")
        return None

    # Generate random password if default is still "changeme"
    configured_password = settings.default_admin_password.get_secret_value()
    if configured_password == "changeme":
        password = secrets.token_urlsafe(16)
        # Print to stdout only (not captured by file-based loggers)
        print(f"ADMIN_PASSWORD={password}")
        logger.warning(
            "Random admin password generated. "
            "Retrieve via: docker logs renfield-backend 2>&1 | grep ADMIN_PASSWORD"
        )
    else:
        password = configured_password

    # The bootstrap admin ALWAYS starts with must_change_password=True, even
    # when DEFAULT_ADMIN_PASSWORD is operator-set (login audit): otherwise a
    # weak/shared env password becomes a permanent standing credential. The
    # frontend forced-rotation gate makes this actionable in-app; change-password
    # rejects reuse of the same/default value so the rotation is real.
    must_change = True

    # Create default admin user
    admin_user = User(
        username=settings.default_admin_username,
        password_hash=get_password_hash(password),
        role_id=admin_role.id,
        is_active=True,
        must_change_password=must_change,
    )

    db.add(admin_user)
    await db.commit()
    await db.refresh(admin_user)

    logger.warning(
        f"Created default admin user '{settings.default_admin_username}'. "
        f"PLEASE CHANGE THE PASSWORD IMMEDIATELY!"
    )

    return admin_user


# =============================================================================
# User Registration
# =============================================================================

async def create_user(
    db: AsyncSession,
    username: str,
    password: str,
    role_id: int,
    email: str | None = None
) -> User:
    """
    Create a new user.

    Args:
        db: Database session
        username: Unique username
        password: Plain text password (will be hashed)
        role_id: ID of the role to assign
        email: Optional email address

    Returns:
        Created User object

    Raises:
        HTTPException if username/email already exists or role not found
    """
    # Check username availability
    existing = await get_user_by_username(db, username)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already exists"
        )

    # Check email availability if provided
    if email:
        result = await db.execute(select(User).where(User.email == email))
        if result.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email already registered"
            )

    # Verify role exists
    role = await get_role_by_id(db, role_id)
    if not role:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Role not found"
        )

    # Validate password
    is_valid, error = validate_password(password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error
        )

    # Create user
    user = User(
        username=username,
        email=email,
        password_hash=get_password_hash(password),
        role_id=role_id,
        is_active=True
    )

    db.add(user)
    await db.commit()
    await db.refresh(user)

    # Load role relationship
    await db.refresh(user, ["role"])

    logger.info(f"Created user: {username} with role: {role.name}")
    return user
