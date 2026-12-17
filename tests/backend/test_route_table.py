"""``utils.route_table.route_is_mounted`` (#1788).

The lookup it replaces read ``app.routes`` and compared ``route.path``. With
the FastAPI in the production image an included router is ONE entry there, so
that lookup answered "not mounted" for every route of every included router --
while the harness, which ran an older FastAPI, stayed green.
"""
from __future__ import annotations

import pytest
from fastapi import APIRouter, FastAPI
from starlette.requests import Request

from utils.route_table import route_is_mounted

pytestmark = [pytest.mark.unit, pytest.mark.backend]


def _app() -> FastAPI:
    app = FastAPI()
    router = APIRouter()

    @router.get("/items/{item_id}/files/{rest:path}")
    def item(item_id: str, rest: str):  # pragma: no cover - never called
        return None

    @router.post("/write-only")
    def write():  # pragma: no cover - never called
        return None

    @router.websocket("/live")
    async def live(ws):  # pragma: no cover - never called
        return None

    app.include_router(router, prefix="/api")

    @app.get("/direct")
    def direct():  # pragma: no cover - never called
        return None

    return app


def test_a_route_of_an_included_router_is_found():
    app = _app()
    assert route_is_mounted(app, "/api/items/7/files/a/b.js")
    assert route_is_mounted(app, "/direct")
    # Control: a path nobody mounted.
    assert not route_is_mounted(app, "/api/absent")
    assert not route_is_mounted(app, "/api/items")


def test_the_method_does_not_matter():
    assert route_is_mounted(_app(), "/api/write-only")


def test_sockets_and_http_paths_are_told_apart():
    app = _app()
    assert route_is_mounted(app, "/api/live", websocket=True)
    assert not route_is_mounted(app, "/api/live")
    assert not route_is_mounted(app, "/direct", websocket=True)


def test_the_feature_flag_sees_a_surface_mounted_through_a_router(monkeypatch):
    """The caller this was written for: the flag must turn True once the
    richer surface is mounted via ``include_router`` -- the way an adapter
    mounts it."""
    from api.routes import config as config_routes

    app = FastAPI()
    request = Request({"type": "http", "app": app, "headers": [], "method": "GET", "path": "/"})
    assert config_routes._reva_wissensbasis_mounted(request) is False

    router = APIRouter()

    @router.get("/me/mix")
    def mix():  # pragma: no cover - never called
        return None

    app.include_router(router, prefix="/api/wissensbasis")
    assert config_routes._reva_wissensbasis_mounted(request) is True


def test_the_ha_glue_fixture_mounts_each_router_once():
    """The test harness mounts the ha_glue routers on the shared app before
    each test that needs them. With the old lookup every call mounted all of
    them again; the list of the app's routes must not grow on a second call."""
    from tests.backend.conftest import _ensure_ha_glue_routes as ensure_ha_glue_routes

    app = FastAPI()
    ensure_ha_glue_routes(app)
    once = len(app.routes)
    assert once > 4, "the control: the first call mounted something"
    assert route_is_mounted(app, "/ws/satellite", websocket=True)
    assert route_is_mounted(app, "/api/presence/status")
    ensure_ha_glue_routes(app)
    assert len(app.routes) == once
