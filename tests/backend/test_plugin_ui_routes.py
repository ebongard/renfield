"""Plugin pages over HTTP (#1742, phase 0b): the manifest for the shell, the
built UI files, the feature flag, and plugin permissions in the role API.

Real Postgres, real sessions: a user is a row with a role, a request carries a
bearer token, and the permission is checked the way production checks it
(token -> user -> role). Every refusal stands next to the request that is
answered, so a harness that refuses everything cannot pass.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.backend.plugin_ui_kit import CSS_FILE, CSS_SOURCE, ENTRY_FILE, ENTRY_SOURCE, build_ui, hashed_name
from utils import plugin_registry as registry
from utils.config import settings
from utils.plugin_registry import register_plugin

pytestmark = [pytest.mark.asyncio, pytest.mark.database]

ASSET = f"/api/plugins/sample/ui/{ENTRY_FILE}"


class _NoRevocations:
    """Stands in for Redis behind the token blacklist: nothing is revoked."""

    async def exists(self, key):
        return 0


@pytest.fixture(autouse=True)
def _empty_registry():
    registry.clear_registry()
    yield
    registry.clear_registry()


@pytest.fixture
def sample_plugin(tmp_path):
    """A loaded plugin with a page that needs ``sample.use``."""
    return register_plugin(
        plugin_id="sample",
        version="0.3.0",
        permissions={"sample.use": "Use the sample extension"},
        ui_dir=build_ui(tmp_path / "sample-ui"),
    )


@pytest.fixture
def session_factory(async_engine):
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
async def app(session_factory, monkeypatch):
    """The plugin, role and config routers as ``main`` mounts them; auth ON,
    plugin pages ON. Each request gets a session of its own."""
    from api.routes import config as config_routes
    from api.routes import plugin_ui, roles
    from services.database import get_db
    from services.token_blacklist import token_blacklist

    async def _get_db():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "plugin_ui_enabled", True)
    monkeypatch.setattr(token_blacklist, "_get_redis", lambda: _NoRevocations())

    app = FastAPI()
    app.include_router(plugin_ui.router, prefix="/api/plugins")
    app.include_router(roles.router, prefix="/api/roles")
    app.include_router(config_routes.router, prefix="/api/config")
    app.dependency_overrides[get_db] = _get_db
    return app


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


@pytest.fixture
def login(session_factory):
    """Create a user with a role of its own and return its bearer headers."""

    async def _login(username: str, permissions: tuple[str, ...]) -> dict[str, str]:
        from models.database import Role, User
        from services.auth_service import create_access_token

        async with session_factory() as session:
            role = Role(name=f"role-{username}", permissions=list(permissions), is_system=False)
            session.add(role)
            await session.flush()
            user = User(username=username, password_hash="x", role_id=role.id)
            session.add(user)
            await session.commit()
            token = create_access_token({"sub": str(user.id), "username": username})
        return {"Authorization": f"Bearer {token}"}

    return _login


# ---- the manifest ----------------------------------------------------------


async def test_the_manifest_has_the_shape_the_shell_validates(client, login, sample_plugin):
    kim = await login("kim", ("chat.own", "sample.use"))
    response = await client.get("/api/plugins/ui", headers=kim)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache, private"
    assert response.json() == {
        "plugins": [
            {
                "id": "sample",
                "version": "0.3.0",
                "api_version": 1,
                "entry": ASSET,
                "css": f"/api/plugins/sample/ui/{CSS_FILE}",
                "route": "/plugins/sample",
                "nav": {
                    "label": {"de": "Beispiel-Erweiterung", "en": "Sample extension"},
                    "icon": "puzzle",
                    "section": "main",
                },
                "permission": "sample.use",
            }
        ]
    }


async def test_the_manifest_lists_only_what_the_caller_may_see(client, login, tmp_path, sample_plugin):
    register_plugin(
        plugin_id="open",
        version="1.0.0",
        ui_dir=build_ui(tmp_path / "open-ui", plugin_id="open", permission=None),
    )
    kim = await login("kim", ("chat.own", "sample.use"))
    nora = await login("nora", ("chat.own",))

    def ids(response):
        assert response.status_code == 200
        return [entry["id"] for entry in response.json()["plugins"]]

    assert ids(await client.get("/api/plugins/ui", headers=kim)) == ["open", "sample"]
    # Without the permission: the entry is absent, the open one stays.
    assert ids(await client.get("/api/plugins/ui", headers=nora)) == ["open"]


async def test_admin_does_not_imply_a_plugin_permission(client, login, sample_plugin):
    """``admin`` implies nothing in the backend. An admin whose role does not
    carry the string gets no page -- the plugin's API would answer 403."""
    ada = await login("ada", ("admin", "roles.manage"))
    ada_with = await login("ada2", ("admin", "sample.use"))
    assert (await client.get("/api/plugins/ui", headers=ada)).json() == {"plugins": []}
    assert (await client.get(ASSET, headers=ada)).status_code == 404
    assert len((await client.get("/api/plugins/ui", headers=ada_with)).json()["plugins"]) == 1


async def test_with_auth_on_nothing_is_answered_without_identity(client, login, sample_plugin):
    kim = await login("kim", ("sample.use",))
    for path in ("/api/plugins/ui", ASSET):
        assert (await client.get(path)).status_code == 401, path
        assert (await client.get(path, headers={"Authorization": "Bearer not-a-token"})).status_code == 401
        # Control: the same request with a session is answered.
        assert (await client.get(path, headers=kim)).status_code == 200, path


async def test_with_auth_off_everything_is_visible(client, monkeypatch, sample_plugin):
    monkeypatch.setattr(settings, "auth_enabled", False)
    response = await client.get("/api/plugins/ui")
    assert [entry["id"] for entry in response.json()["plugins"]] == ["sample"]
    asset = await client.get(ASSET)
    assert asset.status_code == 200
    assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"


async def test_a_plugin_without_a_usable_ui_yields_no_entry(client, login, tmp_path):
    """Registered, but its bundle is missing; and one that has no page at all."""
    register_plugin(plugin_id="unbuilt", version="1", ui_dir=tmp_path / "nowhere")
    register_plugin(plugin_id="headless", version="1", permissions=["headless.use"])
    kim = await login("kim", ("headless.use",))
    assert (await client.get("/api/plugins/ui", headers=kim)).json() == {"plugins": []}
    assert (await client.get("/api/plugins/unbuilt/ui/manifest.json", headers=kim)).status_code == 404
    assert (await client.get("/api/plugins/headless/ui/x.js", headers=kim)).status_code == 404


# ---- the flag --------------------------------------------------------------


async def test_flag_off_answers_404_before_any_authentication(client, login, monkeypatch, sample_plugin):
    kim = await login("kim", ("sample.use",))
    monkeypatch.setattr(settings, "plugin_ui_enabled", False)
    for path in ("/api/plugins/ui", ASSET):
        for headers in ({}, kim):
            response = await client.get(path, headers=headers)
            assert response.status_code == 404, (path, headers)
            # Indistinguishable from a route that does not exist.
            assert response.json() == (await client.get("/api/no-such-route")).json()
    # Control: the same two requests with the flag on.
    monkeypatch.setattr(settings, "plugin_ui_enabled", True)
    assert (await client.get("/api/plugins/ui", headers=kim)).status_code == 200
    assert (await client.get(ASSET, headers=kim)).status_code == 200


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_shell_learns_the_flag_from_the_feature_endpoint(client, login, monkeypatch, enabled):
    monkeypatch.setattr(settings, "plugin_ui_enabled", enabled)
    kim = await login("kim", ("chat.own",))
    response = await client.get("/api/config/features", headers=kim)
    assert response.status_code == 200
    assert response.json()["plugin_ui_enabled"] is enabled


def test_the_flag_is_off_by_default_and_the_routes_are_mounted():
    from main import app
    from utils.config import Settings

    assert Settings.model_fields["plugin_ui_enabled"].default is False
    from utils.route_table import route_is_mounted

    assert route_is_mounted(app, "/api/plugins/ui")
    assert route_is_mounted(app, "/api/plugins/sample/ui/assets/entry.js")
    # Control: the real app has no catch-all that would answer for anything.
    assert not route_is_mounted(app, "/api/plugins-absent/ui")


# ---- the files -------------------------------------------------------------


async def test_script_and_stylesheet_come_with_their_types_and_headers(client, login, sample_plugin):
    kim = await login("kim", ("sample.use",))
    script = await client.get(ASSET, headers=kim)
    assert script.status_code == 200
    assert script.text == ENTRY_SOURCE
    assert script.headers["content-type"] == "text/javascript; charset=utf-8"
    assert script.headers["x-content-type-options"] == "nosniff"
    # Content-hashed name: cacheable for good, but never in a shared cache --
    # with auth on the answer depends on the session.
    assert script.headers["cache-control"] == "private, max-age=31536000, immutable"

    css = await client.get(f"/api/plugins/sample/ui/{CSS_FILE}", headers=kim)
    assert css.status_code == 200 and css.text == CSS_SOURCE
    assert css.headers["content-type"] == "text/css; charset=utf-8"
    assert css.headers["x-content-type-options"] == "nosniff"
    assert css.headers["cache-control"] == "private, max-age=31536000, immutable"


async def test_names_without_a_content_hash_are_revalidated(client, login, sample_plugin):
    kim = await login("kim", ("sample.use",))
    directory = sample_plugin.ui.directory
    (directory / "plain.js").write_text("export {};")
    (directory / "my-component.js").write_text("export {};")  # looks random, is not a hash
    # Hex digits that are a date or a word, not a hash: a later release may
    # put other bytes under the same name.
    lookalikes = ("locale-20270101.json", "report.20261213.css", "icons-facade00.svg")
    for name in lookalikes:
        (directory / name).write_text("{}")
    # A true content hash in the name, but not one of the manifest's files:
    # nothing checked it at registration, so it is revalidated as well.
    stray = hashed_name("chunk", ".js", "export {};")
    (directory / stray).write_text("export {};")
    for name in ("manifest.json", "plain.js", "my-component.js", *lookalikes, stray):
        response = await client.get(f"/api/plugins/sample/ui/{name}", headers=kim)
        assert response.status_code == 200, name
        assert response.headers["cache-control"] == "no-cache", name
        assert response.headers["x-content-type-options"] == "nosniff"
    # Control: the manifest's own, truly hashed entry is cached for good.
    assert "immutable" in (await client.get(ASSET, headers=kim)).headers["cache-control"]
    assert (await client.get("/api/plugins/sample/ui/manifest.json", headers=kim)).headers[
        "content-type"
    ].startswith("application/json")


async def test_an_svg_is_served_inert(client, login, sample_plugin):
    kim = await login("kim", ("sample.use",))
    (sample_plugin.ui.directory / "logo-0123456789.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    response = await client.get("/api/plugins/sample/ui/logo-0123456789.svg", headers=kim)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml"
    assert "sandbox" in response.headers["content-security-policy"]


async def test_nothing_outside_the_bundle_and_no_unknown_type_is_served(client, login, tmp_path, sample_plugin):
    kim = await login("kim", ("sample.use",))
    directory = sample_plugin.ui.directory
    outside = tmp_path / "secret.js"
    outside.write_text("export const secret = 1;")
    (directory / "escape.js").symlink_to(outside)
    (directory / ".env").write_text("TOKEN=x")
    (directory / "page.html").write_text("<script>alert(1)</script>")
    (directory / "notes").write_text("no extension")
    (directory / "sub").mkdir()
    for attempt in [
        "%2e%2e/secret.js",
        "..%2fsecret.js",
        "%2e%2e%2fsecret.js",
        "sub/%2e%2e/%2e%2e/secret.js",
        "escape.js",  # symlink out of the directory
        ".env",
        "page.html",  # never a same-origin document under /api
        "notes",
        "sub",
        "missing-0123456789.js",
        "plugin-0123456789.js%00.css",
        "",
    ]:
        response = await client.get(f"/api/plugins/sample/ui/{attempt}", headers=kim)
        assert response.status_code == 404, attempt
        assert "secret" not in response.text
    assert (await client.get("/api/plugins/nosuch/ui/" + ENTRY_FILE, headers=kim)).status_code == 404
    assert (await client.get("/api/plugins/Sample/ui/" + ENTRY_FILE, headers=kim)).status_code == 404
    # Control: the directory does serve its own file through the same client.
    assert (await client.get(ASSET, headers=kim)).status_code == 200


async def test_a_file_of_a_plugin_the_caller_may_not_see_does_not_exist(client, login, sample_plugin):
    nora = await login("nora", ("chat.own",))
    kim = await login("kim", ("sample.use",))
    assert (await client.get(ASSET, headers=nora)).status_code == 404
    assert (await client.get(ASSET, headers=kim)).status_code == 200


async def test_a_manifest_file_whose_name_only_looks_hashed_is_revalidated(client, login, tmp_path):
    """The manifest names the entry, but only the content proves the hash: a
    hand-named ``plugin-20270101.js`` would keep its name over releases."""
    directory = build_ui(tmp_path / "dated-ui")
    (directory / "plugin-20270101.js").write_text(ENTRY_SOURCE)
    (directory / "plugin-cafe0123ab.css").write_text(CSS_SOURCE)
    build_ui(directory, entry="plugin-20270101.js", css="plugin-cafe0123ab.css")
    plugin = register_plugin(
        plugin_id="sample", version="0.3.0", permissions={"sample.use": "Use"}, ui_dir=directory
    )
    assert plugin.ui is not None and plugin.ui.immutable == frozenset()
    kim = await login("kim", ("sample.use",))
    for name in ("plugin-20270101.js", "plugin-cafe0123ab.css"):
        response = await client.get(f"/api/plugins/sample/ui/{name}", headers=kim)
        assert response.status_code == 200, name
        assert response.headers["cache-control"] == "no-cache", name


# ---- plugin permissions in the role API -------------------------------------


@pytest.fixture
async def admin(login):
    return await login("admin-ada", ("admin", "roles.manage", "roles.view"))


async def test_a_registered_plugin_permission_can_be_granted_and_then_works(
    client, login, session_factory, admin, sample_plugin
):
    """The way an admin really does it: create a role through the API, give it
    to a user, and that user gets the page."""
    created = await client.post(
        "/api/roles", json={"name": "sample-users", "permissions": ["chat.own", "sample.use"]}, headers=admin
    )
    assert created.status_code == 201, created.text
    assert created.json()["permissions"] == ["chat.own", "sample.use"]

    from models.database import User
    from services.auth_service import create_access_token

    async with session_factory() as session:
        user = User(username="lea", password_hash="x", role_id=created.json()["id"])
        session.add(user)
        await session.commit()
        lea = {"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}
    assert [e["id"] for e in (await client.get("/api/plugins/ui", headers=lea)).json()["plugins"]] == ["sample"]
    assert (await client.get(ASSET, headers=lea)).status_code == 200


async def test_an_unregistered_plugin_string_is_still_refused(client, admin, sample_plugin):
    """The negative control of the fix: not a prefix rule. A string no loaded
    plugin registered is refused, on create and on update."""
    for permission in ("sample.other", "rental.manage", "sample.use.more", "sample"):
        response = await client.post(
            "/api/roles", json={"name": f"r-{permission}", "permissions": [permission]}, headers=admin
        )
        assert response.status_code == 400, permission
        assert response.json()["detail"] == f"Invalid permission: {permission}"

    role = (await client.post("/api/roles", json={"name": "plain", "permissions": ["chat.own"]}, headers=admin)).json()
    refused = await client.patch(f"/api/roles/{role['id']}", json={"permissions": ["rental.manage"]}, headers=admin)
    assert refused.status_code == 400
    accepted = await client.patch(
        f"/api/roles/{role['id']}", json={"permissions": ["chat.own", "sample.use"]}, headers=admin
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["permissions"] == ["chat.own", "sample.use"]
    # Unchanged by the fix: any ``mcp.*`` string is still accepted (dynamic).
    mcp = await client.patch(
        f"/api/roles/{role['id']}", json={"permissions": ["mcp.sample.read"]}, headers=admin
    )
    assert mcp.status_code == 200, mcp.text


async def test_without_the_plugin_its_permission_cannot_be_granted(client, admin):
    """No plugin loaded: the role API behaves exactly as before."""
    response = await client.post("/api/roles", json={"name": "no-plugin", "permissions": ["sample.use"]}, headers=admin)
    assert response.status_code == 400
    listed = await client.get("/api/roles/permissions/all", headers=admin)
    assert all("plugin" not in entry for entry in listed.json())


async def test_a_role_keeps_the_permission_of_a_plugin_that_is_gone(client, admin, sample_plugin):
    """The role editor sends the whole list back. A string the role already
    carries must not make every later edit fail once its plugin is not loaded
    -- but it cannot be ADDED to another role then."""
    role = (
        await client.post("/api/roles", json={"name": "keeper", "permissions": ["sample.use"]}, headers=admin)
    ).json()
    registry.clear_registry()  # the plugin is no longer installed

    edited = await client.patch(
        f"/api/roles/{role['id']}",
        json={"description": "edited", "permissions": ["sample.use", "chat.own"]},
        headers=admin,
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["permissions"] == ["sample.use", "chat.own"]
    other = (await client.post("/api/roles", json={"name": "other", "permissions": []}, headers=admin)).json()
    added = await client.patch(f"/api/roles/{other['id']}", json={"permissions": ["sample.use"]}, headers=admin)
    assert added.status_code == 400


async def test_a_stale_string_that_is_no_plugin_permission_is_refused_as_before(
    client, admin, session_factory, sample_plugin
):
    """What the role API did before plugins existed, and still does: a role
    that carries an unknown string which no plugin could have registered (a
    removed core permission, a typo written straight to the database) is
    refused on update until the string is taken out -- with a plugin loaded
    and without one. Only a plugin-shaped string is kept."""
    from models.database import Role

    stale = ["kb.retired", "adminn", "Sample.use", "ui.page", "plugins.use", "rental.manage"]
    async with session_factory() as session:
        role = Role(name="legacy", permissions=["chat.own", *stale], is_system=False)
        session.add(role)
        await session.commit()
        role_id = role.id

    for loaded in (True, False):
        if not loaded:
            registry.clear_registry()
        for permission in stale[:-1]:
            refused = await client.patch(
                f"/api/roles/{role_id}", json={"permissions": ["chat.own", permission]}, headers=admin
            )
            assert refused.status_code == 400, (loaded, permission)
            assert refused.json()["detail"] == f"Invalid permission: {permission}"
        # Control: the same role, the same request shape, the one held string
        # that has the form of a plugin permission.
        kept = await client.patch(
            f"/api/roles/{role_id}", json={"permissions": ["chat.own", "rental.manage"]}, headers=admin
        )
        assert kept.status_code == 200, (loaded, kept.text)


async def test_grant_only_what_you_hold_covers_plugin_permissions(client, login, admin, sample_plugin):
    """A delegated role manager without ``sample.use`` cannot hand it out."""
    delegate = await login("dana", ("roles.manage", "roles.view", "chat.own"))
    holder = await login("hanna", ("roles.manage", "roles.view", "sample.use"))
    refused = await client.post("/api/roles", json={"name": "by-delegate", "permissions": ["sample.use"]}, headers=delegate)
    assert refused.status_code == 403
    assert (
        await client.post("/api/roles", json={"name": "by-holder", "permissions": ["sample.use"]}, headers=holder)
    ).status_code == 201


async def test_assignable_permissions_list_the_plugins_strings(client, admin, sample_plugin):
    listed = (await client.get("/api/roles/permissions/all", headers=admin)).json()
    assert {
        "value": "sample.use",
        "name": "PLUGIN_SAMPLE_USE",
        "description": "Use the sample extension",
        "plugin": "sample",
    } in listed
    # The core entries are still there and carry no plugin marker.
    core = next(entry for entry in listed if entry["value"] == "kb.own")
    assert "plugin" not in core
