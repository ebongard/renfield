"""The plugin registry (#1742, phase 0b): what a plugin may declare, how a
built UI is read, which files below it exist for the outside, and that a
plugin which failed to load leaves nothing behind.

No database, no application. Every refusal has its control next to it: the
same call in its valid form is accepted.
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from tests.backend.plugin_ui_kit import CSS_FILE, ENTRY_FILE, build_ui
from utils import plugin_registry as registry
from utils.plugin_registry import (
    PluginMigrations,
    PluginRegistrationError,
    PluginUiError,
    load_ui,
    register_plugin,
    resolve_asset,
)

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _empty_registry():
    registry.clear_registry()
    yield
    registry.clear_registry()


def _chain(table: str = "alembic_version_sample") -> PluginMigrations:
    return PluginMigrations(alembic_config=lambda: None, version_table=table)


# ---- the Python side of a registration -----------------------------------


def test_a_plugin_registers_permissions_ui_and_a_chain(tmp_path):
    plugin = register_plugin(
        plugin_id="sample",
        version="0.3.0",
        permissions={"sample.use": "Use the sample extension"},
        ui_dir=build_ui(tmp_path / "ui"),
        migrations=_chain(),
    )
    assert registry.get_plugin("sample") is plugin
    assert plugin.ui is not None and plugin.ui_error is None
    assert plugin.migrations.version_table == "alembic_version_sample"
    assert registry.plugin_permission_values() == {"sample.use"}
    assert registry.plugin_permission_entries() == [
        {
            "value": "sample.use",
            "name": "PLUGIN_SAMPLE_USE",
            "description": "Use the sample extension",
            "plugin": "sample",
        }
    ]


@pytest.mark.parametrize(
    "plugin_id",
    ["Sample", "9lives", "", "has_underscore", "a" * 41, "../etc", "sample/ui", None],
)
def test_an_id_outside_the_strict_pattern_is_refused(plugin_id):
    with pytest.raises(PluginRegistrationError):
        register_plugin(plugin_id=plugin_id, version="1")
    assert registry.registered_plugins() == []


@pytest.mark.parametrize("plugin_id", ["ui", "mcp", "admin", "kb", "roles", "plugins"])
def test_an_id_that_would_read_like_a_core_permission_is_reserved(plugin_id):
    """``<id>.<name>`` must never look like ``kb.all`` or ``mcp.weather``."""
    with pytest.raises(PluginRegistrationError, match="reserved"):
        register_plugin(plugin_id=plugin_id, version="1")


@pytest.mark.parametrize(
    "permission",
    ["admin", "kb.all", "mcp.sample", "other.use", "sample", "sample.", "sample.Use", "sample.a b"],
)
def test_a_permission_outside_the_plugins_own_namespace_is_refused(permission):
    with pytest.raises(PluginRegistrationError):
        register_plugin(plugin_id="sample", version="1", permissions=[permission])
    # Control: the same registration with a permission of its own passes.
    register_plugin(plugin_id="sample", version="1", permissions=["sample.use", "sample.reports.read"])
    assert registry.plugin_permission_values() == {"sample.use", "sample.reports.read"}


def test_permissions_as_one_string_are_refused():
    """A classic slip: ``permissions="sample.use"`` would iterate characters."""
    with pytest.raises(PluginRegistrationError):
        register_plugin(plugin_id="sample", version="1", permissions="sample.use")


@pytest.mark.parametrize("table", ["alembic_version", "Alembic", "t; DROP TABLE users", "", "a" * 64])
def test_an_unusable_version_table_is_refused(table):
    with pytest.raises(PluginRegistrationError):
        register_plugin(plugin_id="sample", version="1", migrations=_chain(table))


def test_two_plugins_cannot_share_a_version_table():
    register_plugin(plugin_id="first", version="1", migrations=_chain("alembic_version_shared"))
    with pytest.raises(PluginRegistrationError, match="already belongs"):
        register_plugin(plugin_id="second", version="1", migrations=_chain("alembic_version_shared"))
    # Control: a table of its own is fine.
    register_plugin(plugin_id="second", version="1", migrations=_chain("alembic_version_second"))


def test_migrations_must_be_the_declared_type():
    with pytest.raises(PluginRegistrationError):
        register_plugin(plugin_id="sample", version="1", migrations={"version_table": "x"})


def test_a_version_is_required():
    with pytest.raises(PluginRegistrationError):
        register_plugin(plugin_id="sample", version=" ")


# ---- the built UI: read from the manifest, never from Python --------------


def test_the_manifest_decides_entry_css_and_api_version(tmp_path):
    ui = load_ui("sample", "0.1.0", build_ui(tmp_path / "ui", api_version=7), {"sample.use": "x"})
    assert (ui.api_version, ui.entry, ui.css) == (7, ENTRY_FILE, CSS_FILE)
    assert ui.version == "0.3.0"  # the bundle's own version wins over the module's
    assert ui.nav_label == {"de": "Beispiel-Erweiterung", "en": "Sample extension"}
    assert (ui.nav_icon, ui.nav_section, ui.permission) == ("puzzle", "main", "sample.use")
    assert ui.directory == (tmp_path / "ui").resolve()


def test_bare_file_names_in_the_manifest_mean_the_same_files(tmp_path):
    ui = load_ui(
        "sample", "0.1.0", build_ui(tmp_path / "ui", entry=ENTRY_FILE, css=CSS_FILE), {"sample.use": "x"}
    )
    assert (ui.entry, ui.css) == (ENTRY_FILE, CSS_FILE)


def test_optional_manifest_fields_fall_back(tmp_path):
    directory = build_ui(
        tmp_path / "ui",
        css=None,
        version=...,
        permission=None,
        nav={"label": {"en": "Sample", "x": "", "DE": "ignored"}, "icon": "Not An Icon"},
    )
    ui = load_ui("sample", "0.1.0", directory, {})
    assert ui.css is None and ui.permission is None
    assert ui.version == "0.1.0"
    assert ui.nav_label == {"en": "Sample"} and ui.nav_icon is None and ui.nav_section == "main"


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"id": "other"}, "not the registered id"),
        ({"api_version": "1"}, "api_version"),
        ({"api_version": True}, "api_version"),
        ({"api_version": 0}, "api_version"),
        ({"api_version": ...}, "api_version"),
        ({"entry": "missing-0123456789.js"}, "names no file"),
        ({"entry": "/api/plugins/other/ui/" + ENTRY_FILE}, "names no file"),
        ({"entry": "../" + ENTRY_FILE}, "names no file"),
        ({"entry": CSS_FILE}, "must end with"),
        ({"entry": 5}, "not a string"),
        ({"css": ENTRY_FILE}, "must end with"),
        ({"nav": ...}, "nav"),
        ({"nav": {"label": {}}}, "nav.label"),
        ({"nav": {"label": {"en": "Sample"}, "section": "footer"}}, "nav.section"),
        ({"permission": "sample.other"}, "neither registered"),
        ({"permission": "mcp.sample"}, "neither registered"),
        ({"permission": 7}, "neither registered"),
    ],
)
def test_an_unusable_manifest_is_refused_with_its_reason(tmp_path, overrides, reason):
    directory = build_ui(tmp_path / "ui", **overrides)
    with pytest.raises(PluginUiError, match=reason):
        load_ui("sample", "0.1.0", directory, {"sample.use": "x"})
    # Control: the untouched build in the same place loads.
    assert load_ui("sample", "0.1.0", build_ui(tmp_path / "ui"), {"sample.use": "x"}).entry == ENTRY_FILE


def test_a_core_permission_may_guard_a_page(tmp_path):
    ui = load_ui("sample", "0.1.0", build_ui(tmp_path / "ui", permission="admin"), {})
    assert ui.permission == "admin"


def test_a_missing_or_broken_bundle_is_refused(tmp_path):
    with pytest.raises(PluginUiError, match="does not exist"):
        load_ui("sample", "1", tmp_path / "nowhere", {})
    a_file = tmp_path / "file"
    a_file.write_text("x")
    with pytest.raises(PluginUiError, match="not a directory"):
        load_ui("sample", "1", a_file, {})
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(PluginUiError, match="not built"):
        load_ui("sample", "1", empty, {})
    (empty / "manifest.json").write_text("{ not json")
    with pytest.raises(PluginUiError, match="not readable JSON"):
        load_ui("sample", "1", empty, {})
    (empty / "manifest.json").write_text(json.dumps(["a", "list"]))
    with pytest.raises(PluginUiError, match="not a JSON object"):
        load_ui("sample", "1", empty, {})
    (empty / "manifest.json").write_text(json.dumps({"pad": "x" * (300 * 1024)}))
    with pytest.raises(PluginUiError, match="larger than"):
        load_ui("sample", "1", empty, {})


def test_a_broken_ui_does_not_take_the_plugin_down(tmp_path):
    """The API of a plugin stays up when its page was not built; the page is
    simply not served, and the reason is kept for the deploy gate."""
    plugin = register_plugin(
        plugin_id="sample", version="1", permissions=["sample.use"], ui_dir=tmp_path / "not-built"
    )
    assert plugin.ui is None
    assert "does not exist" in plugin.ui_error
    assert registry.plugin_permission_values() == {"sample.use"}


# ---- which files exist for the outside ------------------------------------


def test_only_regular_files_below_the_directory_resolve(tmp_path):
    root = build_ui(tmp_path / "ui").resolve()
    (root / "chunks").mkdir()
    (root / "chunks" / "part-0123abcd.js").write_text("export {};")
    assert resolve_asset(root, ENTRY_FILE) == root / ENTRY_FILE
    assert resolve_asset(root, "chunks/part-0123abcd.js") == root / "chunks" / "part-0123abcd.js"

    outside = tmp_path / "secret.js"
    outside.write_text("export const secret = 1;")
    (root / ".env").write_text("TOKEN=x")
    (root / ".hidden").mkdir()
    (root / ".hidden" / "file.js").write_text("x")
    for attempt in [
        "../secret.js",
        "chunks/../../secret.js",
        "/etc/passwd",
        str(outside),
        "",
        ".",
        "..",
        ".env",
        ".hidden/file.js",
        "chunks",  # a directory
        "chunks/",
        "chunks//part-0123abcd.js",
        "missing.js",
        "chunks\\part-0123abcd.js",
        "plugin%2e%2e.js",
        ENTRY_FILE + "\x00.css",
        None,
    ]:
        assert resolve_asset(root, attempt) is None, attempt


def test_a_symlink_that_leaves_the_directory_is_refused(tmp_path):
    root = build_ui(tmp_path / "ui").resolve()
    outside = tmp_path / "secret.js"
    outside.write_text("export const secret = 1;")
    outside_dir = tmp_path / "elsewhere"
    outside_dir.mkdir()
    (outside_dir / "leak.js").write_text("x")
    (root / "escape.js").symlink_to(outside)
    (root / "linked").symlink_to(outside_dir, target_is_directory=True)
    (root / "loop.js").symlink_to(root / "loop.js")
    assert resolve_asset(root, "escape.js") is None
    assert resolve_asset(root, "linked/leak.js") is None
    assert resolve_asset(root, "loop.js") is None
    # Control: a symlink that stays inside is an ordinary file of the bundle.
    (root / "alias.js").symlink_to(root / ENTRY_FILE)
    assert resolve_asset(root, "alias.js") == root / ENTRY_FILE


def test_the_manifest_cannot_name_a_file_through_an_escaping_symlink(tmp_path):
    directory = build_ui(tmp_path / "ui")
    outside = tmp_path / "secret.js"
    outside.write_text("x")
    (directory / "escape.js").symlink_to(outside)
    (directory / "manifest.json").write_text(
        (directory / "manifest.json").read_text().replace(ENTRY_FILE, "escape.js")
    )
    with pytest.raises(PluginUiError, match="names no file"):
        load_ui("sample", "1", directory, {"sample.use": "x"})


# ---- loading: only what loaded contributes ---------------------------------


def _module(monkeypatch, name: str, register) -> str:
    monkeypatch.setitem(sys.modules, name, SimpleNamespace(register=register))
    return f"{name}:register"


async def test_a_plugin_that_raises_after_registering_leaves_nothing(monkeypatch):
    def register():
        register_plugin(plugin_id="broken", version="1", permissions=["broken.use"])
        raise RuntimeError("late failure")

    def register_ok():
        register_plugin(plugin_id="fine", version="1", permissions=["fine.use"])

    await registry.load_plugin_spec(_module(monkeypatch, "fake_fine_plugin", register_ok))
    with pytest.raises(RuntimeError, match="late failure"):
        await registry.load_plugin_spec(_module(monkeypatch, "fake_broken_plugin", register))
    # The earlier plugin is untouched, the failed one is gone.
    assert [plugin.id for plugin in registry.registered_plugins()] == ["fine"]
    assert registry.plugin_permission_values() == {"fine.use"}


async def test_the_startup_loader_rolls_a_failed_plugin_back(monkeypatch):
    """Through ``api.lifecycle``: the failed plugin is recorded as failed and
    contributes no permission; the loader itself does not raise."""
    from api import lifecycle

    def register():
        register_plugin(plugin_id="broken", version="1", permissions=["broken.use"])
        raise RuntimeError("late failure")

    def register_ok():
        register_plugin(plugin_id="fine", version="1", permissions=["fine.use"])

    monkeypatch.setattr(lifecycle, "_plugin_status", {})
    broken = _module(monkeypatch, "fake_broken_plugin", register)
    fine = _module(monkeypatch, "fake_fine_plugin", register_ok)
    await lifecycle._load_one_plugin(broken)
    await lifecycle._load_one_plugin(fine)
    assert lifecycle.failed_plugins() == [broken]
    assert registry.plugin_permission_values() == {"fine.use"}


async def test_an_async_entry_callable_and_a_bare_module_load(monkeypatch):
    async def register():
        register_plugin(plugin_id="later", version="1")

    await registry.load_plugin_spec(_module(monkeypatch, "fake_async_plugin", register))
    assert registry.get_plugin("later").source == "fake_async_plugin:register"
    monkeypatch.setitem(sys.modules, "fake_bare_plugin", SimpleNamespace())
    await registry.load_plugin_spec("fake_bare_plugin")  # import only, nothing to call


async def test_an_id_cannot_be_taken_over_by_another_plugin(monkeypatch):
    def first():
        register_plugin(plugin_id="sample", version="1", permissions=["sample.use"])

    def second():
        register_plugin(plugin_id="sample", version="9", permissions=["sample.everything"])

    spec = _module(monkeypatch, "fake_first_plugin", first)
    await registry.load_plugin_spec(spec)
    with pytest.raises(PluginRegistrationError, match="already registered"):
        await registry.load_plugin_spec(_module(monkeypatch, "fake_second_plugin", second))
    assert registry.get_plugin("sample").version == "1"
    # Control: the SAME plugin registering again (idempotent entry callable) is fine.
    await registry.load_plugin_spec(spec)
    assert registry.plugin_permission_values() == {"sample.use"}


def test_only_a_name_that_matches_the_content_counts_as_hashed(tmp_path):
    """Immutable caching rests on this: the hex digits in the name must be the
    leading digits of the file's SHA-256, not just any hex digits."""
    import hashlib

    content = b"export default 1;\n"
    digest = hashlib.sha256(content).hexdigest()
    names = {
        f"plugin-{digest[:10]}.js": True,
        f"plugin-{digest[:8]}.js": True,
        f"plugin-{digest}.js": True,
        f"plugin-{digest[:7]}.js": False,  # too short to mean anything
        f"plugin.{digest[:10]}.js": False,  # not the build's form
        f"plugin-{digest[1:11]}.js": False,  # hex, but not this content's
        "locale-20270101.js": False,
        "icons-facade00.js": False,
        "plugin.js": False,
    }
    for name, expected in names.items():
        (tmp_path / name).write_bytes(content)
        assert registry.carries_its_content_hash(tmp_path / name) is expected, name
    # Same name, other bytes: no longer a content hash.
    (tmp_path / f"plugin-{digest[:10]}.js").write_bytes(content + b"//")
    assert registry.carries_its_content_hash(tmp_path / f"plugin-{digest[:10]}.js") is False
    assert registry.carries_its_content_hash(tmp_path / "gone-0123456789.js") is False


def test_the_built_files_of_the_manifest_are_marked_immutable(tmp_path):
    plugin = register_plugin(plugin_id="sample", version="0.3.0", permissions=["sample.use"], ui_dir=build_ui(tmp_path / "ui"))
    assert plugin.ui.immutable == frozenset({ENTRY_FILE, CSS_FILE})


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("rental.manage", True),
        ("sample.use.more", True),
        ("my-plugin.read_all", True),
        ("rental", False),
        ("rental.", False),
        (".manage", False),
        ("Rental.manage", False),
        ("rental.Manage", False),
        ("kb.retired", False),  # a core prefix: never a plugin's
        ("admin.all", False),
        ("mcp.server.tool", False),
        ("ui.page", False),
        ("adminn", False),
        ("", False),
    ],
)
def test_the_shape_of_a_plugin_permission(value, expected):
    assert registry.is_plugin_permission_shaped(value) is expected


def test_configured_specs_are_trimmed_deduplicated_and_ordered():
    assert registry.configured_plugin_specs(" a.b:c ", "d.e:f, a.b:c ,,g") == ["a.b:c", "d.e:f", "g"]
    assert registry.configured_plugin_specs("", "") == []


# ---- who may see a page (the pure decision) --------------------------------


def test_visibility_fails_closed_without_a_user_when_auth_is_on(tmp_path, monkeypatch):
    """``get_current_user`` refuses a missing session before this is asked; if
    a None ever got through with auth on, the answer is still no."""
    from api.routes.plugin_ui import may_see
    from models.database import Role, User
    from utils.config import settings

    guarded = load_ui("sample", "1", build_ui(tmp_path / "a"), {"sample.use": "x"})
    open_page = load_ui("sample", "1", build_ui(tmp_path / "b", permission=None), {})
    holder = User(username="kim", role=Role(name="r1", permissions=["sample.use"]))
    other = User(username="nora", role=Role(name="r2", permissions=["chat.own", "admin"]))
    roleless = User(username="lone")

    monkeypatch.setattr(settings, "auth_enabled", True)
    assert may_see(guarded, None) is False
    assert may_see(open_page, None) is False
    assert may_see(guarded, holder) is True
    assert may_see(guarded, other) is False  # admin implies nothing
    assert may_see(guarded, roleless) is False
    assert may_see(open_page, other) is True

    monkeypatch.setattr(settings, "auth_enabled", False)
    assert may_see(guarded, None) is True
