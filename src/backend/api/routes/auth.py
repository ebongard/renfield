"""
Authentication API Routes

Provides endpoints for user authentication:
- Login (username/password → JWT tokens)
- Register (create new user account)
- Refresh (get new access token using refresh token)
- Me (get current user info)
"""
import asyncio
import hmac
import secrets
from datetime import UTC, datetime
from typing import Literal

import numpy as np
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.security import OAuth2PasswordRequestForm
from loguru import logger
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from models.database import Role, User
from models.database import Speaker as SpeakerModel
from models.permissions import Permission, get_all_permissions
from services.api_rate_limiter import limiter
from services.auth_service import (
    create_access_token,
    create_refresh_token,
    create_user,
    decode_token,
    get_optional_user,
    get_role_by_name,
    get_user_by_id,
    oauth2_scheme,
    require_auth,
    require_permission,
    validate_password,
)
from services.database import get_db
from utils.config import settings
from utils.log_safety import error_text_without_content, frames_without_content

router = APIRouter()


# =============================================================================
# HttpOnly-cookie session helpers (JWT cookie migration)
# =============================================================================
# The token issuers below ALSO set these cookies (in addition to the JSON body,
# which stays for backward-compat) when auth_cookie_enabled. The cookie carries
# the SAME JWT the body returns — it is purely an additional, XSS-safe transport.

def _set_auth_cookies(
    response: Response | None,
    *,
    access_token: str,
    refresh_token: str | None = None,
) -> None:
    """Set the HttpOnly access (+ optional refresh) cookie and a JS-readable
    double-submit CSRF cookie. No-op unless ``auth_cookie_enabled``. ``response``
    is None only on direct unit calls (FastAPI always injects it on a request)."""
    if not settings.auth_cookie_enabled or response is None:
        return
    common = dict(
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        domain=settings.cookie_domain,
    )
    # Access: sent on every request (Path=/), HttpOnly so JS/XSS can't read it.
    response.set_cookie(
        settings.auth_cookie_name,
        access_token,
        httponly=True,
        path="/",
        max_age=settings.access_token_expire_minutes * 60,
        **common,
    )
    # Refresh: scoped to the refresh endpoint so it's never sent elsewhere.
    if refresh_token is not None:
        response.set_cookie(
            settings.refresh_cookie_name,
            refresh_token,
            httponly=True,
            path="/api/auth/refresh",
            max_age=settings.refresh_token_expire_days * 86400,
            **common,
        )
    # CSRF: NOT HttpOnly — the SPA reads it and echoes it as X-CSRF-Token; the
    # middleware compares header == cookie (stateless double-submit).
    response.set_cookie(
        settings.csrf_cookie_name,
        secrets.token_urlsafe(32),
        httponly=False,
        path="/",
        max_age=settings.access_token_expire_minutes * 60,
        **common,
    )


def _clear_auth_cookies(response: Response | None) -> None:
    """Expire all three session cookies (logout). No-op unless enabled."""
    if not settings.auth_cookie_enabled or response is None:
        return
    for name, path in (
        (settings.auth_cookie_name, "/"),
        (settings.refresh_cookie_name, "/api/auth/refresh"),
        (settings.csrf_cookie_name, "/"),
    ):
        response.delete_cookie(
            name,
            path=path,
            domain=settings.cookie_domain,
            secure=settings.cookie_secure,
            samesite=settings.cookie_samesite,
        )


# =============================================================================
# Request/Response Models
# =============================================================================

class TokenResponse(BaseModel):
    """Response model for successful authentication.

    🛑 `access_token`/`refresh_token` are OPTIONAL because the password path for
    an account with `voice_second_factor_enabled` deliberately issues NO
    tokens: the first factor has passed and the login is not finished. In that
    case `second_factor` and `second_factor_ticket` are present and the client
    has to follow up with `POST /auth/voice` carrying ticket + recording.
    """
    access_token: str | None = None
    refresh_token: str | None = None
    token_type: str = "bearer"
    expires_in: int  # seconds
    # #694: tells the client the user must rotate their password before the
    # token unlocks anything beyond /change-password. Enforced server-side in
    # get_current_user; this flag lets the SPA redirect straight to the form.
    must_change_password: bool = False
    #: Set when the login still needs a second factor. Today only `"voice"`.
    #: If the field is absent, the login is complete with this call.
    second_factor: str | None = None
    #: The one-shot ticket for the second factor. Short-lived, bound to the
    #: address, redeemable once (`services/voice_second_factor_store`).
    second_factor_ticket: str | None = None


class RefreshRequest(BaseModel):
    """Request model for token refresh. The token is OPTIONAL so a cookie-mode
    client can POST an empty/absent body and let the handler read the HttpOnly
    refresh cookie: a *present* body `{}` with a required field would 422 at the
    validation layer BEFORE the handler's cookie dual-read runs (only an omitted
    body maps to None). Presence is validated in-handler."""
    refresh_token: str | None = None


class LogoutRequest(BaseModel):
    """Optional logout body — carries the refresh token so it can be revoked too
    (security audit H4). Optional for backward compatibility with clients that
    POST /logout with no body (only the access token is then revoked)."""
    refresh_token: str | None = None


class SsoExchangeRequest(BaseModel):
    """Exchange a one-time SSO hand-off code for the session tokens.

    Replaces the URL-fragment token hand-off: the SPA receives an opaque
    ``code`` (+ ``state``) in the callback URL and POSTs it here with the PKCE
    ``code_verifier`` it generated when starting the login. See
    docs/design/sso-token-handoff-hardening.md."""
    code: str
    code_verifier: str
    state: str


class RegisterRequest(BaseModel):
    """Request model for user registration."""
    username: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=8)
    email: EmailStr | None = None


class UserResponse(BaseModel):
    """Response model for user information."""
    id: int
    username: str
    first_name: str | None = None
    last_name: str | None = None
    email: str | None
    role: str
    role_id: int
    permissions: list[str]
    is_active: bool
    personality_style: str = "freundlich"
    personality_prompt: str | None = None
    created_at: datetime
    last_login: datetime | None
    speaker_id: int | None
    # Security (review M5): surface the forced-rotation flag so /auth/me and the
    # login response are actionable (the frontend can force a password change).
    must_change_password: bool = False
    # 🛑 Same reason, one level further: without this field a person could not
    # even SEE whether their own account requires the voice -- the state lived
    # only in the administration list, which is closed to them. A consent under
    # Art. 9 GDPR that you cannot inspect is not one.
    voice_second_factor_enabled: bool = False

    class Config:
        from_attributes = True


class ChangePasswordRequest(BaseModel):
    """Request model for password change."""
    current_password: str
    new_password: str = Field(..., min_length=8)


class SsoProviderEntry(BaseModel):
    """One usable redirect provider — a "Sign in with …" button on the login page."""
    id: str
    display_name: str
    #: Where the SPA sends the browser after the renfield logout of a session
    #: that began with this provider; None = no IdP logout.
    logout_url: str | None = None


class AuthStatusResponse(BaseModel):
    """Response model for authentication status."""
    auth_enabled: bool
    allow_registration: bool
    authenticated: bool
    user: UserResponse | None = None
    features: dict[str, bool] = {}
    # HttpOnly-cookie session mode (JWT cookie migration). The SPA reads this to
    # decide whether "logged in?" is discovered via /me (cookie, not JS-readable)
    # vs the legacy localStorage-token gate. Off → byte-identical legacy behavior.
    auth_cookie_enabled: bool = False
    # Redirect providers usable right now (SSO_HANDOFF_ENABLED, enabled, fully
    # configured — the same gate as /sso/start). Empty when none is: the login
    # page then shows only the password form.
    sso_providers: list[SsoProviderEntry] = []
    # "visible" | "collapsed" (LOGIN_PASSWORD_FORM). Always "visible" while
    # sso_providers is empty — the form must never be hidden behind a link
    # when it is the only way in.
    password_form: Literal["visible", "collapsed"] = "visible"


# =============================================================================
# Endpoints
# =============================================================================

@router.post("/login", response_model=TokenResponse)
@limiter.limit(settings.api_rate_limit_auth)
async def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
    response: Response = None,
):
    """
    Authenticate user and return JWT tokens.

    Uses OAuth2 password flow (username + password in form data).
    Returns access token (short-lived) and refresh token (long-lived).
    """
    # Pluggable auth provider registry (ebongard/renfield#591). This
    # generalizes the pre-registry "authenticate hook → bcrypt fallback"
    # two-step without breaking it: the legacy `authenticate` hook is still
    # honored first; the DB/LDAP/social providers run the credential walk;
    # `post_authenticate` is fired exactly once before the JWT is minted.
    # See auth/login_flow.py for the full resolution + standalone-fallback
    # contract.
    from auth.login_flow import resolve_login
    from services.api_rate_limiter import client_ip_is_spoof_resistant, get_client_ip
    from services.login_lockout import login_lockout
    from utils.metrics import record_login_failure

    # Account lockout (#693): a locked username is rejected BEFORE the credential
    # walk (so a lockout also stops password-guessing that happens to be
    # correct). Response is the SAME opaque 401 as bad credentials — never a
    # distinct status — so it is not a username-enumeration oracle. The event is
    # observable via the log + metric, not the response. Scoped per (username,
    # client IP) with a username-wide backstop — but ONLY when the IP is
    # spoof-resistant (TRUSTED_PROXIES set): on the legacy XFF[0] path a client
    # could rotate a forged header to dodge the per-IP lock and face only the
    # higher backstop, or forge the owner's address to lock them out. Without
    # trusted proxies the lockout stays username-only at the strict threshold.
    client_ip = get_client_ip(request) if client_ip_is_spoof_resistant() else None
    if await login_lockout.is_locked(form_data.username, client_ip):
        record_login_failure("locked_out")
        logger.warning(
            f"Login rejected: account locked out (username={form_data.username!r}, ip={client_ip})"
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    outcome = await resolve_login(
        db=db,
        username=form_data.username,
        password=form_data.password,
        channel="web",
    )

    if outcome is None:
        # Bad credentials OR a registered post_authenticate consumer declined
        # to resolve — both are an opaque 401 (do not leak which).
        record_login_failure("bad_credentials")
        tripped = await login_lockout.record_failure(form_data.username, client_ip)
        logger.warning(
            f"Login failed: bad credentials (username={form_data.username!r}, ip={client_ip})"
            + (" — lockout tripped" if tripped else "")
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Re-load on the request session to mint tokens / update last_login, and
    # enforce is_active uniformly. NOTE: pre-registry, a legacy `authenticate`
    # hook returning a *disabled* User would still get tokens (only the bcrypt
    # path checked is_active). The registry path now rejects inactive users on
    # every path (intended hardening). The response is the SAME opaque 401 as
    # bad credentials — never a distinct 403 — so login does not leak whether a
    # disabled account exists (no user-enumeration oracle).
    user = await get_user_by_id(db, outcome.user_id)
    if not user or not user.is_active:
        # A disabled/vanished account is the SAME opaque 401 (no 403) so login
        # never leaks that the account exists. A failed attempt here still counts
        # toward lockout (a valid-username-but-disabled probe is still a probe).
        record_login_failure("inactive")
        await login_lockout.record_failure(form_data.username, client_ip)
        logger.warning(
            f"Login failed: account missing or inactive (username={form_data.username!r}, ip={client_ip})"
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Successful auth — clear the username backstop + THIS address's counters.
    # Another address's lock stays: the owner's phone must not free the attacker.
    await login_lockout.clear(form_data.username, client_ip)

    # Update last login time
    user.last_login = datetime.now(UTC).replace(tzinfo=None)
    await db.commit()

    # 🛑 SECOND FACTOR: this is where the password path ends for an account that
    # requires the voice. NO tokens, NO cookies -- only a one-shot ticket that
    # `POST /auth/voice` redeems. An additional factor that already grants
    # access after the first one is not a factor.
    #
    # `voice_auth_enabled` has to be ON for this: with the voice path switched
    # off nobody could redeem the ticket, and an account with the flag would be
    # locked out. So the hurdle only applies when there is also a door --
    # otherwise the password path continues normally and the consent lies
    # dormant.
    # 🛑 The check lives in `services/voice_factor_preconditions`, NOT here. This
    # used to test only `voice_auth_enabled` -- but redeeming at `/auth/voice`
    # requires more (speaker recognition on, a linked profile, embeddings), and
    # every gap between raising the hurdle and clearing it is a lockout,
    # because there is no fallback to the password alone. If a precondition is
    # missing, the hurdle lies DORMANT (with a WARNING) and the consent stays
    # stored.
    from services.voice_factor_preconditions import second_factor_applies

    if await second_factor_applies(db, user):
        from services.voice_second_factor_store import issue_ticket

        ticket = await issue_ticket(user.id, client_ip, outcome.provider_id)
        if ticket is None:
            # 🛑 Fail-closed. Without a ticket there is no second factor, and
            # without a second factor there is no login for this account. A
            # Redis outage must not silently remove the hurdle.
            record_login_failure("voice_2fa_ticket_unavailable")
            logger.error(
                f"Login blocked: voice second factor required but no ticket could be "
                f"issued (user={user.username})"
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Second factor temporarily unavailable",
            )
        logger.info(f"Login first factor passed, voice second factor pending: {user.username}")
        return TokenResponse(
            access_token=None,
            refresh_token=None,
            token_type="bearer",
            expires_in=0,
            must_change_password=user.must_change_password,
            second_factor="voice",
            second_factor_ticket=ticket,
        )

    # Every check has passed: identity, active account, no second factor
    # pending. Tell the plugins BEFORE the tokens exist, in this request — a
    # consumer may keep something the provider handed over during this login.
    # Never raises; a consumer failure does not undo the login.
    from auth.login_flow import notify_login_granted

    await notify_login_granted(user_id=user.id, provider_id=outcome.provider_id, channel="web")

    # Create tokens. `sub` (= renfield user id) is the only consumed identity
    # claim; the cosmetic `username` claim now carries display_name (no
    # consumer reads it — verified design decision #6).
    access_token = create_access_token(
        data={"sub": str(user.id), "username": outcome.display_name},
        token_epoch=user.token_epoch,
    )
    refresh_token = create_refresh_token(user.id, token_epoch=user.token_epoch)

    logger.info(
        f"User logged in: {user.username} "
        f"(provider={outcome.provider_id})"
    )

    _set_auth_cookies(response, access_token=access_token, refresh_token=refresh_token)

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.access_token_expire_minutes * 60,
        must_change_password=user.must_change_password,
    )


@router.post("/refresh", response_model=TokenResponse)
@limiter.limit(settings.api_rate_limit_auth)
async def refresh_token(
    request: Request,
    refresh_request: RefreshRequest | None = None,
    db: AsyncSession = Depends(get_db),
    response: Response = None,
):
    """
    Get a new access token using a refresh token.

    Refresh tokens are long-lived and can only be used to get new access tokens.
    Dual-read: the HttpOnly refresh cookie is preferred when auth_cookie_enabled,
    else the request body (Bearer/legacy clients) — so both models keep working.
    """
    refresh_jwt: str | None = None
    if settings.auth_cookie_enabled:
        refresh_jwt = request.cookies.get(settings.refresh_cookie_name)
    if not refresh_jwt and refresh_request is not None:
        refresh_jwt = refresh_request.refresh_token
    if not refresh_jwt:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = decode_token(refresh_jwt)

    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type",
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
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Session-revocation epoch (security audit H3/H4): a refresh token minted
    # before the user's token_epoch was bumped (password change / revoke-all) is
    # dead, so it cannot be traded for a fresh access token.
    if int(payload.get("epoch", 0) or 0) < int(user.token_epoch or 0):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token has been revoked",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # #698: refresh-token rotation WITH reuse-detection. A refresh token is
    # single-use. (1) If its jti is already blacklisted it was spent (rotated) or
    # revoked → this is a replay of a stolen/old token → reject. (2) Otherwise
    # blacklist it now so it can never be replayed. NB: decode_token() only
    # validates signature/exp and does NOT consult the blacklist (that check lives
    # in get_current_user, for access tokens), so /refresh must do it explicitly.
    # The check fails CLOSED — a Redis outage rejects the refresh with 503 (try
    # again, session kept; #1797) rather than silently honoring a possibly-revoked
    # token. Without this a
    # stolen refresh token stayed valid its full 30-day life, revocable only by
    # rotating SECRET_KEY.
    old_jti = payload.get("jti")
    old_exp = payload.get("exp")
    if old_jti:
        from services.auth_service import revocation_status_or_503
        from services.token_blacklist import token_blacklist
        if await revocation_status_or_503(token_blacklist, old_jti):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token already used or revoked",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if old_exp:
            import time
            ttl = int(old_exp - time.time())
            if ttl > 0:
                await token_blacklist.add(old_jti, ttl)

    # Create new tokens
    access_token = create_access_token(
        data={"sub": str(user.id), "username": user.username},
        token_epoch=user.token_epoch,
    )
    new_refresh_token = create_refresh_token(user.id, token_epoch=user.token_epoch)

    _set_auth_cookies(response, access_token=access_token, refresh_token=new_refresh_token)

    return TokenResponse(
        access_token=access_token,
        refresh_token=new_refresh_token,
        token_type="bearer",
        expires_in=settings.access_token_expire_minutes * 60,
        # #694: a token refresh must carry the still-current flag, else the SPA
        # would think rotation is done and stop redirecting to /change-password
        # (while the server keeps returning opaque 403s).
        must_change_password=user.must_change_password,
    )


@router.post("/sso/exchange", response_model=TokenResponse)
@limiter.limit(settings.api_rate_limit_auth)
async def sso_exchange(
    request: Request,
    exchange: SsoExchangeRequest,
    db: AsyncSession = Depends(get_db),
    response: Response = None,
):
    """Exchange a one-time SSO hand-off code for the session tokens.

    The token-in-URL replacement: a federated login redirects the SPA to
    ``…/auth/callback?code=&state=`` (opaque code only); the SPA POSTs the code +
    its PKCE ``code_verifier`` + ``state`` here and gets the tokens in the body.
    The code is single-use (atomic GETDEL) and PKCE/state-bound, so a leaked code
    is worthless. Every failure returns the SAME opaque 400 — no oracle for
    which check failed. Gated by ``sso_handoff_enabled`` (404 when off). See
    docs/design/sso-token-handoff-hardening.md.
    """
    if not settings.sso_handoff_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    from services.sso_handoff_store import consume_handoff_code, verify_pkce_s256

    bad = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid or expired authorization code",
    )
    # Consume first (single-use): even a wrong verifier/state burns the code, so
    # an attacker who raced the victim to a leaked code can't retry it.
    session = await consume_handoff_code(exchange.code)
    if session is None:
        raise bad
    if not verify_pkce_s256(exchange.code_verifier, session.code_challenge):
        raise bad
    # constant-time state compare (CSRF binding to the initiating tab)
    if not hmac.compare_digest(exchange.state, session.state):
        raise bad

    # Re-validate the user and mint the tokens NOW (not at callback time), so no
    # token ever sat in Redis and must_change_password reflects current state.
    user = await get_user_by_id(db, session.user_id)
    if not user or not user.is_active:
        raise bad

    access_token = create_access_token(
        data={"sub": str(user.id), "username": user.username},
        token_epoch=user.token_epoch,
    )
    refresh_token = create_refresh_token(user.id, token_epoch=user.token_epoch)

    logger.info(f"SSO hand-off exchanged: user={user.username} provider={session.provider!r}")
    # Set cookies too, so when Reva's emitter flips to ?code= the exchange lands
    # cookie-native for free (the fragment→localStorage path stays for now).
    _set_auth_cookies(response, access_token=access_token, refresh_token=refresh_token)
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.access_token_expire_minutes * 60,
        must_change_password=user.must_change_password,
    )


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit(settings.api_rate_limit_auth)
async def register(
    request: Request,
    register_request: RegisterRequest,
    db: AsyncSession = Depends(get_db)
):
    """
    Register a new user account.

    New users are assigned the "Gast" (Guest) role by default.
    Registration can be disabled via settings.
    """
    if not settings.allow_registration:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Registration is disabled"
        )

    # Validate password
    is_valid, error = validate_password(register_request.password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error
        )

    # Get default role (Gast)
    default_role = await get_role_by_name(db, "Gast")
    if not default_role:
        # Fallback: get any non-admin role
        result = await db.execute(
            select(Role).where(Role.name != "Admin").limit(1)
        )
        default_role = result.scalar_one_or_none()

        if not default_role:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="No default role available"
            )

    # Create user
    user = await create_user(
        db=db,
        username=register_request.username,
        password=register_request.password,
        role_id=default_role.id,
        email=register_request.email
    )

    logger.info(f"New user registered: {user.username}")

    return UserResponse(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        role=user.role.name,
        role_id=user.role_id,
        permissions=user.get_permissions(),
        is_active=user.is_active,
        personality_style=user.personality_style,
        personality_prompt=user.personality_prompt,
        created_at=user.created_at,
        last_login=user.last_login,
        speaker_id=user.speaker_id,
        must_change_password=user.must_change_password,
        voice_second_factor_enabled=bool(user.voice_second_factor_enabled),
    )


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(
    user: User = Depends(require_auth)
):
    """
    Get information about the currently authenticated user.

    Returns user details including role and permissions.
    """
    return UserResponse(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        role=user.role.name,
        role_id=user.role_id,
        permissions=user.get_permissions(),
        is_active=user.is_active,
        personality_style=user.personality_style,
        personality_prompt=user.personality_prompt,
        created_at=user.created_at,
        last_login=user.last_login,
        speaker_id=user.speaker_id,
        # WITHOUT this the flagged user is soft-locked: ProtectedRoute decides
        # the forced-rotation redirect from /auth/me, the model default is
        # False, and get_current_user 403s every other path — so the app loads
        # and every request fails with no way to reach /change-password.
        must_change_password=user.must_change_password,
        voice_second_factor_enabled=bool(user.voice_second_factor_enabled),
    )


@router.post("/change-password")
async def change_password(
    request: ChangePasswordRequest,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
    response: Response = None,
):
    """
    Change the current user's password.

    Requires the current password for verification.
    """
    from services.auth_service import get_password_hash, verify_password

    # Verify current password
    if not verify_password(request.current_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect"
        )

    # Validate new password
    is_valid, error = validate_password(request.new_password)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error
        )

    # Reject reuse (login audit): the new password must differ from the current
    # one AND must not be the operator-set DEFAULT_ADMIN_PASSWORD — otherwise the
    # forced rotation is ceremonial and a weak/shared bootstrap credential stays
    # standing. Both checks are constant-time via bcrypt verify / hmac.
    if verify_password(request.new_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must differ from the current password",
        )
    default_admin_pw = settings.default_admin_password.get_secret_value()
    # Compare as bytes: hmac.compare_digest raises TypeError on non-ASCII str
    # (umlaut passwords are common here), which would surface as a 500 and block
    # a legitimate password change / soft-lock the forced-rotation admin.
    if default_admin_pw and hmac.compare_digest(
        request.new_password.encode("utf-8"), default_admin_pw.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must not be the default admin password",
        )

    # Update password and clear the forced-rotation flag (review M5): the flag
    # was set (e.g. for an auto-generated admin password) but never cleared, so
    # the control was inert. Clearing it here makes the rotation gate functional.
    user.password_hash = get_password_hash(request.new_password)
    user.must_change_password = False
    # Session revocation on credential change (security audit H3/H4): bump the
    # token_epoch so EVERY outstanding access + refresh token for this user
    # (including any stolen by an attacker) is immediately invalidated. We then
    # mint a fresh pair carrying the new epoch and return them, so the device that
    # performed the change stays logged in while all others are cut.
    user.token_epoch = int(user.token_epoch or 0) + 1
    await db.commit()

    access_token = create_access_token(
        data={"sub": str(user.id), "username": user.username},
        token_epoch=user.token_epoch,
    )
    refresh_token = create_refresh_token(user.id, token_epoch=user.token_epoch)

    logger.info(f"Password changed for user: {user.username} (all other sessions revoked)")

    # Re-set cookies with the fresh pair so THIS device stays logged in; other
    # devices' cookies are now epoch-stale and rejected at get_current_user.
    _set_auth_cookies(response, access_token=access_token, refresh_token=refresh_token)

    return {
        "message": "Password changed successfully",
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "expires_in": settings.access_token_expire_minutes * 60,
    }


@router.post("/logout")
async def logout(
    user: User = Depends(require_auth),
    token: str = Depends(oauth2_scheme),
    logout_request: LogoutRequest | None = None,
    request: Request = None,
    response: Response = None,
):
    """
    Logout the current user by revoking their access token AND, when supplied,
    their refresh token (security audit H4 — otherwise a stolen refresh token
    kept minting fresh access tokens for 30 days after "logout").

    Each token's JTI is added to a Redis blacklist with TTL matching its
    remaining lifetime. If a revocation write fails (Redis unreachable) we return
    503 rather than a misleading 200 (security audit M6) — the client must retry
    so it never believes a session is dead when it is not.
    """
    import time

    from services.token_blacklist import token_blacklist

    write_failed = False

    async def _revoke(raw_token: str | None, expected_type: str) -> None:
        nonlocal write_failed
        if not raw_token:
            return
        payload = decode_token(raw_token)
        if not payload or payload.get("type") != expected_type:
            return
        jti = payload.get("jti")
        exp = payload.get("exp")
        if not jti or not exp:
            return
        ttl = int(exp - time.time())
        if ttl > 0 and not await token_blacklist.add(jti, ttl):
            write_failed = True

    # The refresh token to revoke: body (Bearer clients) or the HttpOnly cookie.
    refresh_to_revoke = logout_request.refresh_token if logout_request else None
    if not refresh_to_revoke and settings.auth_cookie_enabled and request is not None:
        refresh_to_revoke = request.cookies.get(settings.refresh_cookie_name)

    # Revoke the REFRESH token first (audit review): it is the long-lived
    # replay risk (30d), so if the blacklist write fails partway we must not have
    # already burned the access-token write (which would 401 the retry at
    # require_auth while leaving the refresh token live). Refresh first → a 503
    # retry can still reach here to revoke it.
    await _revoke(refresh_to_revoke, "refresh")
    # ...then the access token authenticating this request.
    await _revoke(token, "access")

    if write_failed:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Logout could not be completed — revocation store unavailable, please retry",
        )

    # Expire the session cookies on this device (no-op unless cookie mode is on).
    _clear_auth_cookies(response)

    logger.info(f"User logged out: {user.username}")
    return {"message": "Successfully logged out"}


def _usable_sso_providers() -> list[SsoProviderEntry]:
    """The login page's provider buttons. Same gate as ``POST /sso/start``
    (``SSO_HANDOFF_ENABLED`` + ``registry.redirect_provider``), so a listed
    button always leads somewhere. A provider whose metadata raises is left out
    with a WARNING rather than taking the status endpoint (and with it the
    login page) down."""
    if not settings.sso_handoff_enabled:
        return []
    from auth.registry import get_registry

    registry = get_registry()
    entries: list[SsoProviderEntry] = []
    for provider_id in registry.redirect_entries("web"):
        provider = registry.redirect_provider(provider_id, "web")
        if provider is None:
            continue
        # logout_url is optional metadata: a bug there must not take the login
        # button away (/sso/start would still accept the provider) — no IdP
        # logout for it instead, with a WARNING.
        logout_url: str | None = None
        try:
            logout_url = provider.logout_url("web")
        except Exception as e:
            logger.warning(
                f"auth status: logout_url of provider {provider_id!r} failed "
                f"({type(e).__name__}) — listed without IdP logout"
            )
        entries.append(SsoProviderEntry(
            id=provider_id,
            display_name=getattr(provider, "display_name", "") or provider_id,
            logout_url=logout_url,
        ))
    return entries


async def _status_user(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
) -> User | None:
    """``get_optional_user``, but an unreachable revocation store reads as
    anonymous: ``/status`` must answer during an outage — the frontend needs
    ``auth_enabled`` and the feature flags to render at all (#1797)."""
    try:
        return await get_optional_user(token, db, request)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            return None
        raise


@router.get("/status", response_model=AuthStatusResponse)
async def get_auth_status(
    user: User | None = Depends(_status_user)
):
    """
    Get authentication status and settings.

    Returns whether auth is enabled, if user is authenticated, etc.
    Useful for frontend to determine what to show. This endpoint MUST
    be reachable without credentials — the frontend calls it before
    the user has logged in, precisely to decide whether to show a
    login page. Depends on ``get_optional_user`` (returns None when
    no token is present) instead of ``get_current_user`` (which
    raises 401 when auth is enabled but no token is supplied).
    """
    user_response = None
    if user:
        user_response = UserResponse(
            id=user.id,
            username=user.username,
            first_name=user.first_name,
            last_name=user.last_name,
            email=user.email,
            role=user.role.name,
            role_id=user.role_id,
            permissions=user.get_permissions(),
            is_active=user.is_active,
            personality_style=user.personality_style,
            personality_prompt=user.personality_prompt,
            created_at=user.created_at,
            last_login=user.last_login,
            speaker_id=user.speaker_id,
            must_change_password=user.must_change_password,
            voice_second_factor_enabled=bool(user.voice_second_factor_enabled),
        )

    sso_providers = _usable_sso_providers()
    password_form = (
        settings.login_password_form if sso_providers else "visible"
    )

    return AuthStatusResponse(
        sso_providers=sso_providers,
        password_form=password_form,
        auth_enabled=settings.auth_enabled,
        allow_registration=settings.allow_registration,
        authenticated=user is not None,
        user=user_response,
        features=settings.features,
        auth_cookie_enabled=settings.auth_cookie_enabled,
    )


@router.get("/permissions")
async def list_all_permissions(user: User = Depends(require_permission(Permission.ROLES_VIEW))):
    """
    List all available permissions in the system.

    Gated on ROLES_VIEW (#1116): an anonymous caller could otherwise enumerate
    the permission taxonomy. require_permission short-circuits to ALLOW when
    AUTH_ENABLED=false (returns None WITHOUT a user lookup, so single-user mode
    works even with no user rows), and rejects auth-on + missing/insufficient
    credentials. Consistent with /api/roles/permissions/all.
    NOTE: `require_auth` / `get_user_or_default` are wrong here — the former
    raises 401 even auth-off, the latter needs a real user row to exist.
    """
    return get_all_permissions()


# =============================================================================
# Voice Authentication Endpoints
# =============================================================================

class VoiceAuthResponse(BaseModel):
    """Response of the SECOND factor.

    🛑 Deliberately narrow. Until the review of 2026-09-27 this model carried
    `speaker_id`, `speaker_name`, `confidence`, `user_id` and `username` -- and
    returned them to an unauthenticated caller on EVERY failure. That was two
    attacks at once: a name list of the household without credentials, and a
    gradient (change the recording, watch the cosine rise, stop at the
    threshold) -- exactly the feedback a replay needs.

    Since the rework into an additional factor it is moot anyway: the caller
    has passed the first factor and knows who they are. There is nothing to
    communicate beyond: it worked, or it did not.
    """
    success: bool
    access_token: str | None = None
    refresh_token: str | None = None
    token_type: str = "bearer"
    expires_in: int = 0
    # 🛑 Every other login path reports this. Without the field an account with
    # a forced password change would slip past it here.
    must_change_password: bool = False
    message: str


@router.post("/voice", response_model=VoiceAuthResponse)
@limiter.limit(settings.api_rate_limit_auth)
async def voice_authenticate(
    request: Request,
    response: Response,
    ticket: str = Form(...),
    audio_file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db)
):
    """The SECOND factor: the voice confirms a login that already passed.

    FLOW
    ----
    1. `POST /auth/login` with username and password. For an account with
       `voice_second_factor_enabled` that returns NO tokens but
       `second_factor="voice"` and a `second_factor_ticket`.
    2. This route with the ticket and a recording. The ticket names the user,
       so the check is 1:1 against THEIR profile (`verify_speaker`) -- nothing
       is identified.
    3. Only here do tokens and cookies come into existence.

    🛑 WHY IT HAS THIS SHAPE AND NOT THE OLD ONE
    ---------------------------------------------
    Until 2026-09-27 this route was the FIRST factor: recording in, tokens out.
    An audio recording of the voice was enough for a complete login, with no
    liveness check and no second factor. The review found five issues in it;
    three of them disappear through THIS shape rather than through a guard:

    * **The name oracle** (1:N identification returned real names and the
      cosine score to unauthenticated callers) -- nothing is identified any
      more.
    * **The coin flip** (`identify_speaker` was argmax without a runner-up
      margin, which recognition has) -- at 1:1 there is no runner-up.
    * **Name enumeration** -- without a ticket you do not reach the check.

    What REMAINS and why it is accepted: a recording can fool the second
    factor. As the FIRST factor that was the whole door; as the SECOND the
    attacker also needs the password. That is the gain.

    🛑 NO FALLBACK. An account with the flag does not get in without the voice --
    not even after many failed attempts. A fallback the attacker can trigger
    themselves cancels the factor. Recovery is an administrator turning
    `voice_second_factor_enabled` off for that person.
    """
    # The same checker as in `/auth/login`, so raising and clearing the hurdle
    # cannot drift apart.
    from services.voice_factor_preconditions import voice_path_blocker

    path_blocked = voice_path_blocker()
    if path_blocked:
        return VoiceAuthResponse(
            success=False,
            message="Voice authentication is disabled"
        )

    from services.api_rate_limiter import client_ip_is_spoof_resistant, get_client_ip
    from services.login_lockout import login_lockout
    from services.voice_second_factor_store import consume_ticket
    from utils.metrics import record_login_failure

    client_ip = get_client_ip(request) if client_ip_is_spoof_resistant() else None

    # 🛑 ONE failure, ONE response. No field, no text and no status code
    # distinguishes "unknown ticket" from "voice does not match" from "account
    # disabled". Same principle as the password path, which does not separate
    # "unknown user" from "wrong password". The diagnosis is in the log, where
    # the operator sees it and the attacker does not.
    def _refused(reason: str) -> VoiceAuthResponse:
        logger.info(f"Voice second factor refused: {reason}")
        record_login_failure("voice_second_factor")
        return VoiceAuthResponse(
            success=False,
            message="Voice authentication failed",
        )

    pending = await consume_ticket(ticket, client_ip)
    if pending is None:
        # Unknown, already used, expired, or from a different address. No user
        # is known at this point, so there is nothing to lock out -- the
        # per-address rate limit is the whole protection here, and it is enough
        # because no ticket comes into existence without the password.
        return _refused("ticket invalid, expired, reused, or bound elsewhere")

    # From here the user is KNOWN, because the first factor has passed. That is
    # why the lockout may target the user rather than the address: a stranger
    # cannot lock an account out that way, because without the password they
    # would not get this far.
    from services.voice_factor_preconditions import voice_factor_lock_id

    lock_key = voice_factor_lock_id(pending.user_id)
    if await login_lockout.is_locked(lock_key, client_ip):
        record_login_failure("voice_2fa_locked_out")
        logger.warning(
            f"Voice second factor rejected: locked out (user={pending.user_id})"
        )
        return VoiceAuthResponse(
            success=False, message="Voice authentication failed"
        )

    audio_bytes = await audio_file.read()
    if len(audio_bytes) == 0:
        return _refused("empty audio")

    try:
        from services.speaker_service import get_speaker_service

        user_result = await db.execute(
            select(User)
            .options(selectinload(User.role))
            .where(User.id == pending.user_id)
        )
        user = user_result.scalar_one_or_none()

        # Check again rather than trusting the ticket: between the first and
        # second factor the account can have been disabled or the consent
        # revoked.
        if not user or not user.is_active or not user.voice_second_factor_enabled:
            return _refused(f"user {pending.user_id} not eligible at redemption time")
        if not user.speaker_id:
            # Consent without a linked profile: nothing to check against.
            # Fail-closed, do not let through.
            return _refused(f"user {user.id} has no linked speaker profile")

        speaker_result = await db.execute(
            select(SpeakerModel)
            .options(selectinload(SpeakerModel.embeddings))
            .where(SpeakerModel.id == user.speaker_id)
        )
        speaker = speaker_result.scalar_one_or_none()
        if not speaker or not speaker.embeddings:
            return _refused(f"speaker {user.speaker_id} has no embeddings")

        speaker_service = get_speaker_service()

        # 🛑 THE EMBEDDING COMES FROM THE VOICE-SERVER, NOT FROM THIS PROCESS.
        #
        # This used to be `speaker_service.extract_embedding_from_bytes`. That
        # path could NEVER have worked in production, for two reasons:
        #
        # 1. `SpeakerService` keeps it closed.
        #    `speaker_inprocess_embeddings_enabled` defaults to `False` and is
        #    set in no ConfigMap, so it is off on both instances; the central
        #    guard then returns `None`. Its own docstring names "voice-login"
        #    as a covered caller.
        # 2. Even open it would be the WRONG VECTOR SPACE. What is stored are
        #    voice-server ONNX embeddings (`speaker_enrollment_service`), what
        #    would be computed is SpeechBrain -- the guard calls that "silently
        #    corrupts identity".
        #
        # So the same path as enrolment: `stt()` against the voice-server, with
        # a short-lived service token, because nobody is signed in here yet
        # (precedent: `speaker_enrollment_service._service_token`,
        # `meeting_pipeline._service_token`). `verify_speaker` is untouched --
        # it is pure cosine similarity and does not depend on the guard.
        from services.speaker_enrollment_service import _service_token
        from services.voice_server_client import VoiceServerError
        from services.voice_server_client import stt as voice_server_stt

        try:
            stt_result = await voice_server_stt(
                audio_bytes,
                filename=audio_file.filename or "voice-second-factor",
                auth_token=_service_token(),
            )
        except VoiceServerError as e:
            # Not `_refused`: this is an operational error, not a failed
            # attempt by the person. It must not be counted against them.
            logger.error(f"Voice second factor: voice-server unavailable ({error_text_without_content(e)})")
            return VoiceAuthResponse(
                success=False,
                message="Voice authentication temporarily unavailable",
            )

        raw_embedding = stt_result.get("speaker_embedding")
        if not raw_embedding:
            return _refused("voice-server returned no embedding (too short / silent?)")

        # 🛑 H3, closed with this: a minimum duration SERVER-SIDE. The 1.5 s in
        # the UI are guidance -- an attacker posts straight to the API. The
        # voice-server measures the recording itself, and that is the only
        # number that can be trusted here.
        duration_s = stt_result.get("audio_duration_s")
        if duration_s is not None and duration_s < settings.speaker_recognition_min_duration_s:
            return _refused(
                f"sample too short ({duration_s:.2f}s < "
                f"{settings.speaker_recognition_min_duration_s}s)"
            )

        query_embedding = np.asarray(raw_embedding, dtype=np.float32)
        if not np.all(np.isfinite(query_embedding)):
            # A NaN slips through every threshold comparison (NaN < x is False).
            return _refused("non-finite embedding from voice-server")

        # 🛑 VERIFY, do not identify: against the embeddings of EXACTLY this
        # profile. That is the core of the rework -- no argmax over all
        # speakers, hence no runner-up, no margin, and no name to return.
        claimed = [
            speaker_service.embedding_from_base64(e.embedding)
            for e in speaker.embeddings
        ]
        verified, score = await asyncio.to_thread(
            speaker_service.verify_speaker, query_embedding, claimed
        )
        if not verified or score < settings.voice_auth_min_confidence:
            tripped = await login_lockout.record_failure(lock_key, client_ip)
            if tripped:
                logger.warning(
                    f"Voice second factor lockout tripped (user={user.id}) — "
                    f"recovery is an admin disabling voice_second_factor_enabled"
                )
            return _refused(
                f"voice did not verify for user {user.id} (score {score:.2f} < "
                f"{settings.voice_auth_min_confidence})"
            )

        # Both factors passed.
        user.last_login = datetime.now(UTC).replace(tzinfo=None)
        await db.commit()

        from auth.login_flow import notify_login_granted

        await notify_login_granted(
            user_id=user.id, provider_id=pending.provider_id, channel="web",
        )

        access_token = create_access_token(
            data={"sub": str(user.id), "username": user.username},
            token_epoch=user.token_epoch,
        )
        refresh_token = create_refresh_token(user.id, token_epoch=user.token_epoch)
        _set_auth_cookies(response, access_token=access_token, refresh_token=refresh_token)
        await login_lockout.clear(lock_key, client_ip)

        logger.info(
            f"Voice second factor passed: {user.username} (score {score:.2f})"
        )
        return VoiceAuthResponse(
            success=True,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=settings.access_token_expire_minutes * 60,
            must_change_password=user.must_change_password,
            message="Voice authentication successful",
        )

    except Exception as e:
        logger.error(f"Voice second factor error: {type(e).__name__}: {error_text_without_content(e)}")
        logger.error(f"at {frames_without_content(e)}")
        return VoiceAuthResponse(
            success=False,
            message="Voice authentication failed"
        )
