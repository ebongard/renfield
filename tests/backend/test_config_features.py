"""Route test for GET /api/config/features (eng-review D11).

The Fakten panel's "extraction disabled" empty state depends on this endpoint
exposing `schicht_a_extraction_enabled` to the frontend. No DB needed — the
route reads `settings` + `get_user_or_default`, so this runs without Postgres.
"""
from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from utils.config import settings

pytestmark = [pytest.mark.asyncio]


def _auth_default(app) -> None:
    from models.database import User
    from services.auth_service import get_user_or_default
    app.dependency_overrides[get_user_or_default] = lambda: User(
        id=1, username="t", password_hash="x", is_active=True, role_id=1,
    )


async def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize("enabled", [True, False])
async def test_features_reports_schicht_a_flag(monkeypatch, enabled):
    monkeypatch.setattr(settings, "schicht_a_extraction_enabled", enabled)
    from main import app
    _auth_default(app)
    try:
        async with await _client(app) as c:
            resp = await c.get("/api/config/features")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json()["schicht_a_extraction_enabled"] is enabled


@pytest.mark.parametrize("enabled", [True, False])
async def test_features_reports_role_surfacing_flag(monkeypatch, enabled):
    """Item 6: the chat role badge is frontend-gated on this allowlisted flag."""
    monkeypatch.setattr(settings, "role_surfacing_enabled", enabled)
    from main import app
    _auth_default(app)
    try:
        async with await _client(app) as c:
            resp = await c.get("/api/config/features")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json()["role_surfacing_enabled"] is enabled


@pytest.mark.parametrize("enabled", [True, False])
async def test_features_reports_projects_flag(monkeypatch, enabled):
    """Business-instance Phase 1: the /projects nav is frontend-gated on this allowlisted flag."""
    monkeypatch.setattr(settings, "projects_enabled", enabled)
    from main import app
    _auth_default(app)
    try:
        async with await _client(app) as c:
            resp = await c.get("/api/config/features")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json()["projects_enabled"] is enabled


async def test_features_wissensbasis_reva_false_in_standalone():
    """Standalone Renfield does NOT mount the Reva-only /me/mix route, so the
    flag is False — the frontend then hides the Reva panels WITHOUT probing an
    endpoint that 404s (the console-noise fix)."""
    from main import app
    _auth_default(app)
    try:
        async with await _client(app) as c:
            resp = await c.get("/api/config/features")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json()["wissensbasis_reva_available"] is False


async def test_features_wissensbasis_reva_true_when_route_mounted():
    """When the Reva adapter has mounted /api/wissensbasis/me/mix, the route
    introspection reports the surface as available."""
    from main import app
    _auth_default(app)

    @app.get("/api/wissensbasis/me/mix")
    async def _fake_mix():  # pragma: no cover - presence is what matters
        return {}

    try:
        async with await _client(app) as c:
            resp = await c.get("/api/config/features")
        assert resp.status_code == 200
        assert resp.json()["wissensbasis_reva_available"] is True
    finally:
        app.dependency_overrides.clear()
        # Remove the temporary route so other tests see standalone topology.
        app.router.routes = [
            r for r in app.router.routes
            if getattr(r, "path", None) != "/api/wissensbasis/me/mix"
        ]
        app.openapi_schema = None


async def test_features_reports_chat_starters(monkeypatch):
    """Instance-dependent chat starters flow through the runtime config seam so
    one shared frontend image can differ per instance (business vs household)."""
    starters = ["Fasse die letzte Besprechung zusammen", "Welche Fristen stehen an?"]
    monkeypatch.setattr(settings, "chat_starters", starters)
    from main import app
    _auth_default(app)
    try:
        async with await _client(app) as c:
            resp = await c.get("/api/config/features")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json()["chat_starters"] == starters


async def test_features_chat_starters_default_empty(monkeypatch):
    """Unset => empty list; the frontend then falls back to its household i18n
    defaults (weather/light/music), so the household deploy is unchanged."""
    monkeypatch.setattr(settings, "chat_starters", [])
    from main import app
    _auth_default(app)
    try:
        async with await _client(app) as c:
            resp = await c.get("/api/config/features")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json()["chat_starters"] == []


@pytest.mark.parametrize("flag", ["voice_auth_enabled", "speaker_recognition_enabled"])
@pytest.mark.parametrize("enabled", [True, False])
async def test_features_reports_the_instance_half_of_the_voice_preconditions(
    monkeypatch, flag, enabled
):
    """🛑 Without these two the user administration reports "armed" while the
    second factor is in fact DORMANT.

    The preconditions have two halves
    (`services/voice_factor_preconditions`): instance-wide switches and the
    person's profile. The UI saw only the second. In the browser acceptance
    check on 2026-09-28 a row that had consented showed "armed" while
    `VOICE_AUTH_ENABLED=false` left the hurdle resting -- and inside the
    cutover window (consents first, then the flag) that is wrong for EVERY row,
    so precisely when it counts.

    No secret here: the flags say only whether a path is open, not who walks
    it.
    """
    monkeypatch.setattr(settings, flag, enabled)
    from main import app
    _auth_default(app)
    try:
        async with await _client(app) as c:
            resp = await c.get("/api/config/features")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json()[flag] is enabled


@pytest.mark.parametrize("enabled", [True, False])
async def test_features_reports_kg_description_proposals_flag(monkeypatch, enabled):
    """#1753: the review section for description proposals is bound to this flag."""
    monkeypatch.setattr(settings, "kg_description_proposals_enabled", enabled)
    from main import app
    _auth_default(app)
    try:
        async with await _client(app) as c:
            resp = await c.get("/api/config/features")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert resp.json()["kg_description_proposals_enabled"] is enabled


def test_kg_description_proposals_are_dark_by_default():
    from utils.config import Settings
    assert Settings.model_fields["kg_description_proposals_enabled"].default is False


@pytest.mark.parametrize(("enabled", "minutes"), [(True, 15), (False, 60)])
async def test_features_reports_continue_last_flag_and_window(monkeypatch, enabled, minutes):
    """The "continue last conversation" button on the empty chat state is
    frontend-gated on this flag; the window decides which conversation counts
    as recent."""
    monkeypatch.setattr(settings, "chat_continue_last_enabled", enabled)
    monkeypatch.setattr(settings, "chat_continue_last_window_minutes", minutes)
    from main import app
    _auth_default(app)
    try:
        async with await _client(app) as c:
            resp = await c.get("/api/config/features")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    body = resp.json()
    assert body["chat_continue_last_enabled"] is enabled
    assert body["chat_continue_last_window_minutes"] == minutes


def test_continue_last_is_dark_by_default_with_a_bounded_window():
    import pydantic

    from utils.config import Settings
    assert Settings.model_fields["chat_continue_last_enabled"].default is False
    assert Settings.model_fields["chat_continue_last_window_minutes"].default == 60
    # Negative control: a zero or negative window is refused at startup.
    with pytest.raises(pydantic.ValidationError):
        Settings(chat_continue_last_window_minutes=0)
