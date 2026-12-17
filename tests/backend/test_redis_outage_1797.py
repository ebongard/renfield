"""A short Redis outage must not log users out or turn requests into 500s (#1797).

Two paths broke on 2026-12-17 while Redis was unreachable for ~45 s:

1. The revocation check failed closed with 401 → the frontend dropped every
   session. Now: still rejected, but 503 + Retry-After (session untouched).
2. slowapi handed the storage error to its default 429 handler, which crashed
   (``'TimeoutError' object has no attribute 'detail'``) → 500, and the
   synchronous check stalled the event loop for the whole socket hang. Now: the
   limiter falls back to in-memory counting and a Redis call is time-bounded.

Each behaviour has its negative control (reachable store / old configuration).
"""
import time
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from api.routes.auth import RefreshRequest, refresh_token
from models.database import Role, User
from services.api_rate_limiter import storage_options
from services.auth_service import create_access_token, create_refresh_token, get_current_user
from services.token_blacklist import RevocationCheckUnavailable

_UNAVAILABLE = AsyncMock(side_effect=RevocationCheckUnavailable("redis down"))


async def _mk_user(db, username: str) -> User:
    role = Role(name=f"R-{username}", permissions=["chat.own"])
    db.add(role)
    await db.commit()
    user = User(username=username, password_hash="x", role_id=role.id, is_active=True)
    db.add(user)
    await db.commit()
    await db.refresh(user, ["role"])
    return user


def _limiter_request(path="/api/auth/refresh"):
    """A real starlette Request so slowapi's @limiter.limit accepts a direct call."""
    from services.api_rate_limiter import limiter as app_limiter

    state = type("S", (), {})()
    state.limiter = app_limiter
    app = type("A", (), {})()
    app.state = state
    return Request({
        "type": "http", "method": "POST", "path": path,
        "headers": [], "client": ("127.0.0.1", 12345), "app": app,
    })


@pytest.fixture
def _auth_on(monkeypatch):
    from services import auth_service

    monkeypatch.setattr(auth_service.settings, "auth_enabled", True, raising=False)


# ---------------------------------------------------------------------------
# 1. Revocation store unreachable → 503, never 401
# ---------------------------------------------------------------------------

@pytest.mark.database
@pytest.mark.usefixtures("_auth_on")
class TestRevocationOutageAnswers503:
    async def test_access_token_check_answers_503_with_retry_after(self, db_session):
        user = await _mk_user(db_session, "outage-rest")
        tok = create_access_token({"sub": str(user.id)}, token_epoch=0)
        with patch("services.token_blacklist.token_blacklist.is_blacklisted", new=_UNAVAILABLE):
            with pytest.raises(HTTPException) as exc:
                await get_current_user(token=tok, db=db_session, request=None)
        assert exc.value.status_code == 503
        assert exc.value.headers["Retry-After"].isdigit()

    async def test_revoked_token_still_answers_401(self, db_session):
        """Negative control: a token the store KNOWS is revoked stays a 401."""
        user = await _mk_user(db_session, "outage-revoked")
        tok = create_access_token({"sub": str(user.id)}, token_epoch=0)
        with patch("services.token_blacklist.token_blacklist.is_blacklisted",
                   new=AsyncMock(return_value=True)):
            with pytest.raises(HTTPException) as exc:
                await get_current_user(token=tok, db=db_session, request=None)
        assert exc.value.status_code == 401

    async def test_reachable_store_lets_a_valid_token_through(self, db_session):
        """Negative control: with the store up the same token authenticates."""
        user = await _mk_user(db_session, "outage-ok")
        tok = create_access_token({"sub": str(user.id)}, token_epoch=0)
        with patch("services.token_blacklist.token_blacklist.is_blacklisted",
                   new=AsyncMock(return_value=False)):
            got = await get_current_user(token=tok, db=db_session, request=None)
        assert got.id == user.id

    async def test_optional_auth_passes_the_503_through(self, db_session):
        """Optional-auth routes must not downgrade an unverifiable token to
        anonymous — they would answer 401 "authentication required"."""
        from services.auth_service import get_optional_user

        user = await _mk_user(db_session, "outage-optional")
        tok = create_access_token({"sub": str(user.id)}, token_epoch=0)
        with patch("services.token_blacklist.token_blacklist.is_blacklisted", new=_UNAVAILABLE):
            with pytest.raises(HTTPException) as exc:
                await get_optional_user(token=tok, db=db_session, request=None)
        assert exc.value.status_code == 503

    async def test_optional_auth_still_anonymous_for_a_bad_token(self, db_session):
        """Negative control: an invalid token stays anonymous, as before."""
        from services.auth_service import get_optional_user

        assert await get_optional_user(token="not-a-jwt", db=db_session, request=None) is None

    async def test_auth_status_stays_reachable_during_the_outage(self, db_session):
        """/auth/status must answer (anonymous) — the SPA cannot render without it."""
        from api.routes.auth import _status_user

        user = await _mk_user(db_session, "outage-status")
        tok = create_access_token({"sub": str(user.id)}, token_epoch=0)
        with patch("services.token_blacklist.token_blacklist.is_blacklisted", new=_UNAVAILABLE):
            assert await _status_user(token=tok, db=db_session, request=None) is None
        with patch("services.token_blacklist.token_blacklist.is_blacklisted",
                   new=AsyncMock(return_value=False)):
            got = await _status_user(token=tok, db=db_session, request=None)
        assert got.id == user.id

    async def test_refresh_answers_503_and_does_not_spend_the_token(self, db_session):
        """The refresh token is NOT blacklisted while the check cannot run, so the
        same token still refreshes once Redis is back."""
        user = await _mk_user(db_session, "outage-refresh")
        rt = create_refresh_token(user.id, token_epoch=0)
        add = AsyncMock(return_value=True)
        with patch("services.token_blacklist.token_blacklist.is_blacklisted", new=_UNAVAILABLE), \
             patch("services.token_blacklist.token_blacklist.add", new=add):
            with pytest.raises(HTTPException) as exc:
                await refresh_token(
                    request=_limiter_request(),
                    refresh_request=RefreshRequest(refresh_token=rt),
                    db=db_session,
                )
        assert exc.value.status_code == 503
        add.assert_not_awaited()

    async def test_spent_refresh_token_still_answers_401(self, db_session):
        """Negative control: reuse detection is unchanged."""
        user = await _mk_user(db_session, "outage-reuse")
        rt = create_refresh_token(user.id, token_epoch=0)
        with patch("services.token_blacklist.token_blacklist.is_blacklisted",
                   new=AsyncMock(return_value=True)):
            with pytest.raises(HTTPException) as exc:
                await refresh_token(
                    request=_limiter_request(),
                    refresh_request=RefreshRequest(refresh_token=rt),
                    db=db_session,
                )
        assert exc.value.status_code == 401


# ---------------------------------------------------------------------------
# 2. Rate-limiter storage unreachable → no 500, bounded stall
# ---------------------------------------------------------------------------

# Port 1 on loopback: nothing listens, the connection is refused at once.
_REFUSED = "redis://127.0.0.1:1"
# TEST-NET-1 (RFC 5737): not routed, a connect hangs until its timeout.
_BLACKHOLE = "redis://192.0.2.1:6379"


def _limited_app(**limiter_kwargs):
    from slowapi import Limiter
    from slowapi.middleware import SlowAPIMiddleware
    from slowapi.util import get_remote_address

    limiter = Limiter(key_func=get_remote_address, default_limits=["100/minute"], **limiter_kwargs)

    async def ok(_request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/", ok)])
    app.state.limiter = limiter
    app.add_middleware(SlowAPIMiddleware)
    return TestClient(app, raise_server_exceptions=False)


class TestLimiterStorageOutage:
    @pytest.mark.unit
    def test_storage_options_only_for_redis(self):
        assert storage_options("memory://", 0.5) == {}
        opts = storage_options("redis://redis:6379", 0.5)
        assert opts == {"socket_timeout": 0.5, "socket_connect_timeout": 0.5}

    @pytest.mark.unit
    def test_old_configuration_answers_500(self):
        """Negative control — the bug as it was: no fallback → slowapi's default
        handler crashes on the storage error."""
        client = _limited_app(storage_uri=_REFUSED)
        assert client.get("/").status_code == 500

    @pytest.mark.unit
    def test_fallback_serves_the_request_and_keeps_limiting(self):
        client = _limited_app(
            storage_uri=_REFUSED,
            storage_options=storage_options(_REFUSED, 0.2),
            in_memory_fallback_enabled=True,
        )
        assert client.get("/").status_code == 200
        # Still limiting, in memory: the limit is enforced, not switched off.
        statuses = [client.get("/").status_code for _ in range(110)]
        assert 429 in statuses
        assert 500 not in statuses

    @pytest.mark.unit
    def test_unreachable_host_stalls_at_most_the_socket_timeout(self):
        client = _limited_app(
            storage_uri=_BLACKHOLE,
            storage_options=storage_options(_BLACKHOLE, 0.3),
            in_memory_fallback_enabled=True,
        )
        started = time.monotonic()
        first = client.get("/")
        first_s = time.monotonic() - started
        started = time.monotonic()
        second = client.get("/")
        second_s = time.monotonic() - started
        assert first.status_code == 200 and second.status_code == 200
        # One bounded wait to discover the outage, then no wait at all while the
        # fallback holds (slowapi re-probes with exponential backoff).
        assert first_s < 3.0
        assert second_s < 0.2

    @pytest.mark.unit
    def test_app_limiter_is_configured_with_the_fallback(self):
        """The production limiter itself carries the fallback (not just the test app)."""
        from services.api_rate_limiter import limiter

        assert limiter._in_memory_fallback_enabled is True
