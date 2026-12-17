"""Registry of what a startup plugin contributes beyond hook handlers (#1742, phase 0b).

A plugin named in ``PLUGIN_MODULES`` calls :func:`register_plugin` from its
entry callable, next to its ``register_hook`` calls, and declares up to three
things:

* **permissions** -- strings of the form ``<plugin id>.<name>``. The role API
  accepts them and lists them as assignable; nothing else changes about how a
  permission is checked (exact match, see ``models.permissions.has_permission``).
* **a built web UI** -- a directory inside the installed package that holds the
  output of the plugin's UI build and a ``manifest.json``. Entry file, style
  sheet, host-API version, navigation entry and the permission a viewer needs
  are READ FROM THAT FILE; none of them can be passed in Python, so the module
  and the bundle cannot disagree.
* **a migration chain** -- an Alembic ``Config`` factory and the name of the
  chain's own version table (``utils.plugin_migrations`` runs it).

The registry is process-local and filled once, at startup. A plugin whose
entry callable raises is rolled back (:func:`loading`), so a plugin that failed
to load contributes nothing. Serving and the manifest endpoint live in
``api.routes.plugin_ui``; this module has no FastAPI imports and no database
access, so the migration CLI can use it without an application.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

#: Plugin id: URL segment, i18n namespace suffix and permission prefix. The
#: shell validates manifest entries against the same pattern.
ID_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,39}")
#: One path below a plugin's UI directory, as the shell accepts it.
ASSET_PATH_PATTERN = re.compile(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*")
#: An unquoted Postgres identifier; the version table name is interpolated
#: into SQL by ``utils.plugin_db_revisions``.
VERSION_TABLE_PATTERN = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_PERMISSION_NAME_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,39}(\.[a-z][a-z0-9_-]{0,39})*")
_LANGUAGE_PATTERN = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})?")
_ICON_PATTERN = re.compile(r"[a-z0-9-]{1,40}")
#: ``<stem>-<hex>.<ext>``: where a build puts a content hash. The name alone
#: proves nothing (a date is hex too) -- see :func:`carries_its_content_hash`.
_CONTENT_HASH_NAME = re.compile(r".+-([0-9a-f]{8,64})\.[A-Za-z0-9]+")

MANIFEST_FILE = "manifest.json"
_MANIFEST_MAX_BYTES = 256 * 1024
_LABEL_MAX_CHARS = 80
_VERSION_MAX_CHARS = 64
_ENTRY_SUFFIXES = (".js", ".mjs")
_CSS_SUFFIXES = (".css",)
_NAV_SECTIONS = ("main", "admin")
#: The core's own table; a plugin chain must never write into it.
_CORE_VERSION_TABLE = "alembic_version"


class PluginRegistrationError(ValueError):
    """The Python side of a registration is invalid; the plugin fails to load."""


class PluginUiError(ValueError):
    """The built UI is missing or its manifest is unusable."""


@dataclass(frozen=True)
class PluginMigrations:
    """A plugin's own Alembic chain.

    ``alembic_config`` returns the chain's ``alembic.config.Config``; the core
    reads heads and history from it and runs ``upgrade head`` through it, so
    the plugin's own ``env.py`` stays in charge of the connection.
    ``version_table`` is the table that ``env.py`` configures -- the core reads
    the current revision from it, also from a pod that does not carry the
    plugin. After every upgrade the core checks that the table holds the head,
    so a name that differs from ``env.py`` fails loudly instead of reporting
    "behind" forever.
    """

    alembic_config: Callable[[], Any]
    version_table: str


@dataclass(frozen=True)
class PluginUi:
    """A plugin's built UI, as read from its ``manifest.json``."""

    directory: Path
    version: str
    api_version: int
    entry: str
    css: str | None
    nav_label: Mapping[str, str]
    nav_icon: str | None
    nav_section: str
    permission: str | None
    #: The manifest's files (paths as served) whose name is PROVEN to change
    #: with their content. Only these may be cached without revalidation.
    immutable: frozenset[str] = frozenset()


@dataclass(frozen=True)
class RegisteredPlugin:
    id: str
    version: str
    #: permission string -> description (for the role editor)
    permissions: Mapping[str, str]
    ui: PluginUi | None
    #: Why a declared UI is not served; None when there is none or it is fine.
    ui_error: str | None
    migrations: PluginMigrations | None
    #: The ``PLUGIN_MODULES`` spec that registered it (None outside the loader).
    source: str | None


_plugins: dict[str, RegisteredPlugin] = {}
_loading_spec: str | None = None


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

#: First segments of core permissions that no longer exist in ``Permission``
#: but may still sit in stored roles (``plugins.use`` / ``plugins.manage`` of
#: the YAML plugin system removed in #133). A plugin taking such an id would
#: hand its permission to every role that still carries the old string, and
#: the role API would read the stale string as "permission of a plugin that is
#: gone". Add a prefix here whenever a core permission family is retired.
_RETIRED_CORE_PREFIXES = frozenset({"plugins"})


def _reserved_ids() -> frozenset[str]:
    """Ids a plugin must not take: ``<id>.<name>`` would then read like a core
    or an MCP permission, and ``ui`` is the manifest endpoint's own segment."""
    from models.permissions import Permission

    return frozenset({"ui", "mcp", *_RETIRED_CORE_PREFIXES, *(p.value.split(".", 1)[0] for p in Permission)})


def _core_permission_values() -> frozenset[str]:
    from models.permissions import Permission

    return frozenset(p.value for p in Permission)


def _validated_permissions(
    plugin_id: str, permissions: Mapping[str, str] | Iterable[str]
) -> dict[str, str]:
    if isinstance(permissions, str):
        raise PluginRegistrationError("permissions must be a list or a mapping, not one string")
    items = permissions.items() if isinstance(permissions, Mapping) else ((p, p) for p in permissions)
    result: dict[str, str] = {}
    prefix = f"{plugin_id}."
    for value, description in items:
        if not isinstance(value, str) or not value.startswith(prefix) \
                or not _PERMISSION_NAME_PATTERN.fullmatch(value[len(prefix):]):
            raise PluginRegistrationError(
                f"plugin {plugin_id!r}: permission {value!r} must have the form "
                f"'{plugin_id}.<name>' (lowercase letters, digits, '_', '-', '.')"
            )
        result[value] = description if isinstance(description, str) and description.strip() else value
    return result


def _validated_migrations(plugin_id: str, migrations: PluginMigrations | None) -> PluginMigrations | None:
    if migrations is None:
        return None
    if not isinstance(migrations, PluginMigrations) or not callable(migrations.alembic_config):
        raise PluginRegistrationError(
            f"plugin {plugin_id!r}: migrations must be a PluginMigrations with a callable alembic_config"
        )
    table = migrations.version_table
    if not isinstance(table, str) or not VERSION_TABLE_PATTERN.fullmatch(table):
        raise PluginRegistrationError(
            f"plugin {plugin_id!r}: version_table {table!r} is not a plain lowercase identifier"
        )
    if table == _CORE_VERSION_TABLE:
        raise PluginRegistrationError(
            f"plugin {plugin_id!r}: version_table must not be the core's {_CORE_VERSION_TABLE!r}"
        )
    for other in _plugins.values():
        if other.id != plugin_id and other.migrations and other.migrations.version_table == table:
            raise PluginRegistrationError(
                f"plugin {plugin_id!r}: version_table {table!r} already belongs to plugin {other.id!r}"
            )
    return migrations


def resolve_asset(root: Path, relative: str) -> Path | None:
    """The regular file ``relative`` names below ``root``, or None.

    ``root`` must already be resolved. Refused: anything that is not a plain
    relative path of ``[A-Za-z0-9._-]`` segments, any segment starting with a
    dot (dotfiles, ``..``), a path that does not exist, a directory, and a path
    whose real location lies outside ``root`` (a symlink pointing out).
    """
    if not isinstance(relative, str) or not ASSET_PATH_PATTERN.fullmatch(relative):
        return None
    if any(segment.startswith(".") for segment in relative.split("/")):
        return None
    try:
        resolved = (root / relative).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_relative_to(root) or not resolved.is_file():
        return None
    return resolved


def carries_its_content_hash(path: Path) -> bool:
    """Whether the file's name ends in the leading digits of its own SHA-256.

    ``plugin-3f9a0c41d2.js`` qualifies only if the file's SHA-256 starts with
    ``3f9a0c41d2`` -- the form the plugin SDK's build writes. A name that only
    looks like a hash (``locale-20270101.json``, ``icons-facade00.svg``) does
    not: nothing ties it to the content, so a later release may put other
    bytes under the same name.
    """
    match = _CONTENT_HASH_NAME.fullmatch(path.name)
    if match is None:
        return False
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest().startswith(match.group(1))


def _manifest_asset(root: Path, plugin_id: str, value: object, suffixes: tuple[str, ...], field: str) -> str:
    """A manifest file reference as a path relative to the UI directory.

    The build may write the bare file name or the URL the shell will request
    (``/api/plugins/<id>/ui/<file>``); both name the same file.
    """
    if not isinstance(value, str):
        raise PluginUiError(f"manifest '{field}' is not a string")
    url_root = f"/api/plugins/{plugin_id}/ui/"
    relative = value[len(url_root):] if value.startswith(url_root) else value
    if not relative.endswith(suffixes):
        raise PluginUiError(f"manifest '{field}' must end with {' or '.join(suffixes)}")
    if resolve_asset(root, relative) is None:
        raise PluginUiError(f"manifest '{field}' names no file below the UI directory")
    return relative


def _manifest_nav(raw: object) -> tuple[dict[str, str], str | None, str]:
    if not isinstance(raw, dict):
        raise PluginUiError("manifest 'nav' is missing")
    labels: dict[str, str] = {}
    raw_labels = raw.get("label")
    if isinstance(raw_labels, dict):
        for language, label in raw_labels.items():
            if isinstance(language, str) and _LANGUAGE_PATTERN.fullmatch(language) \
                    and isinstance(label, str) and label.strip():
                labels[language] = label.strip()[:_LABEL_MAX_CHARS]
    if not labels:
        raise PluginUiError("manifest 'nav.label' has no usable entry")
    icon = raw.get("icon")
    icon = icon if isinstance(icon, str) and _ICON_PATTERN.fullmatch(icon) else None
    section = raw.get("section", "main")
    if section not in _NAV_SECTIONS:
        raise PluginUiError(f"manifest 'nav.section' must be one of {_NAV_SECTIONS}")
    return labels, icon, section


def load_ui(plugin_id: str, version: str, ui_dir: Path | str, permissions: Mapping[str, str]) -> PluginUi:
    """Read and validate a built UI. Raises :class:`PluginUiError` with the reason."""
    try:
        root = Path(ui_dir).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PluginUiError(f"UI directory does not exist ({type(exc).__name__})") from exc
    if not root.is_dir():
        raise PluginUiError("UI directory is not a directory")
    manifest_path = resolve_asset(root, MANIFEST_FILE)
    if manifest_path is None:
        raise PluginUiError(f"no {MANIFEST_FILE} in the UI directory (UI not built?)")
    if manifest_path.stat().st_size > _MANIFEST_MAX_BYTES:
        raise PluginUiError(f"{MANIFEST_FILE} is larger than {_MANIFEST_MAX_BYTES} bytes")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PluginUiError(f"{MANIFEST_FILE} is not readable JSON ({type(exc).__name__})") from exc
    if not isinstance(raw, dict):
        raise PluginUiError(f"{MANIFEST_FILE} is not a JSON object")

    if "id" in raw and raw["id"] != plugin_id:
        raise PluginUiError(f"manifest 'id' {raw['id']!r} is not the registered id {plugin_id!r}")
    api_version = raw.get("api_version")
    if not isinstance(api_version, int) or isinstance(api_version, bool) or api_version < 1:
        raise PluginUiError("manifest 'api_version' is not a positive integer")
    entry = _manifest_asset(root, plugin_id, raw.get("entry"), _ENTRY_SUFFIXES, "entry")
    css = None
    if raw.get("css") is not None:
        css = _manifest_asset(root, plugin_id, raw["css"], _CSS_SUFFIXES, "css")
    labels, icon, section = _manifest_nav(raw.get("nav"))

    permission = raw.get("permission")
    if permission is not None:
        if not isinstance(permission, str) or (
            permission not in permissions and permission not in _core_permission_values()
        ):
            raise PluginUiError(
                f"manifest 'permission' {permission!r} is neither registered by the plugin "
                "nor a core permission"
            )
    manifest_version = raw.get("version")
    if not isinstance(manifest_version, str) or not manifest_version.strip():
        manifest_version = version
    # Checked once, here: the registry is filled at startup and an image's
    # files do not change afterwards.
    immutable = frozenset(
        name for name in (entry, css) if name is not None and carries_its_content_hash(root / name)
    )
    return PluginUi(
        directory=root,
        version=manifest_version.strip()[:_VERSION_MAX_CHARS],
        api_version=api_version,
        entry=entry,
        css=css,
        nav_label=labels,
        nav_icon=icon,
        nav_section=section,
        permission=permission,
        immutable=immutable,
    )


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def register_plugin(
    *,
    plugin_id: str,
    version: str,
    permissions: Mapping[str, str] | Iterable[str] = (),
    ui_dir: Path | str | None = None,
    migrations: PluginMigrations | None = None,
) -> RegisteredPlugin:
    """Declare what a plugin contributes. Call it from the plugin's entry callable.

    Raises :class:`PluginRegistrationError` for an invalid id, permission or
    migration declaration -- the plugin then fails to load, which is what
    ``PLUGIN_REQUIRED`` judges. A declared UI that is missing or broken does
    NOT raise: the plugin's API stays available, the page is not served, the
    reason is logged and kept in ``ui_error``, and the deploy gate refuses an
    image in that state.

    Registering the same id again from the same plugin replaces the earlier
    declaration (entry callables are idempotent); from another plugin it is
    refused.
    """
    if not isinstance(plugin_id, str) or not ID_PATTERN.fullmatch(plugin_id):
        raise PluginRegistrationError(
            f"plugin id {plugin_id!r} must match [a-z][a-z0-9-]{{0,39}}"
        )
    if plugin_id in _reserved_ids():
        raise PluginRegistrationError(f"plugin id {plugin_id!r} is reserved")
    existing = _plugins.get(plugin_id)
    if existing is not None and existing.source != _loading_spec:
        raise PluginRegistrationError(
            f"plugin id {plugin_id!r} is already registered by {existing.source or 'another caller'}"
        )
    if not isinstance(version, str) or not version.strip():
        raise PluginRegistrationError(f"plugin {plugin_id!r}: version must be a non-empty string")
    version = version.strip()[:_VERSION_MAX_CHARS]

    granted = _validated_permissions(plugin_id, permissions)
    chain = _validated_migrations(plugin_id, migrations)

    ui: PluginUi | None = None
    ui_error: str | None = None
    if ui_dir is not None:
        try:
            ui = load_ui(plugin_id, version, ui_dir, granted)
        except PluginUiError as exc:
            ui_error = str(exc)
            logger.error(f"Plugin {plugin_id}: UI not served -- {ui_error}")

    plugin = RegisteredPlugin(
        id=plugin_id,
        version=version,
        permissions=granted,
        ui=ui,
        ui_error=ui_error,
        migrations=chain,
        source=_loading_spec,
    )
    _plugins[plugin_id] = plugin
    logger.info(
        f"Plugin registered: {plugin_id} {version} "
        f"(permissions={len(granted)}, ui={'yes' if ui else 'no'}, "
        f"migrations={'yes' if chain else 'no'})"
    )
    return plugin


@contextmanager
def loading(spec: str) -> Iterator[None]:
    """Scope of one plugin's load step.

    Registrations made inside belong to ``spec``. If the block raises, the
    registry is put back to what it was before: a plugin that failed to load
    leaves no permission, no page and no migration chain behind.
    """
    global _loading_spec
    snapshot = dict(_plugins)
    previous = _loading_spec
    _loading_spec = spec
    try:
        yield
    except BaseException:
        _plugins.clear()
        _plugins.update(snapshot)
        raise
    finally:
        _loading_spec = previous


async def load_plugin_spec(spec: str) -> None:
    """Import ``package.module[:callable]`` and call the callable (sync or async).

    The one implementation of "load a startup plugin": the API startup
    (``api.lifecycle``) and the migration CLI both use it. Raises whatever the
    import or the callable raises; registrations made on the way are rolled
    back.
    """
    module_path, attr_name = spec.rsplit(":", 1) if ":" in spec else (spec, "")
    with loading(spec):
        module = importlib.import_module(module_path)
        if attr_name:
            result = getattr(module, attr_name)()
            if asyncio.iscoroutine(result):
                await result


def configured_plugin_specs(plugin_module: str, plugin_modules: str) -> list[str]:
    """The specs of ``PLUGIN_MODULE`` then ``PLUGIN_MODULES``, deduplicated, in order."""
    specs: list[str] = []
    for raw in [plugin_module, *plugin_modules.split(",")]:
        spec = raw.strip()
        if spec and spec not in specs:
            specs.append(spec)
    return specs


# ---------------------------------------------------------------------------
# Read access
# ---------------------------------------------------------------------------

def registered_plugins() -> list[RegisteredPlugin]:
    """Every registered plugin, ordered by id (a stable manifest order)."""
    return [_plugins[key] for key in sorted(_plugins)]


def get_plugin(plugin_id: str) -> RegisteredPlugin | None:
    return _plugins.get(plugin_id)


def is_plugin_permission_shaped(value: str) -> bool:
    """Whether ``value`` has the form a plugin permission has: ``<id>.<name>``
    with an id a plugin could register (so no core prefix, not ``mcp``).

    Says nothing about whether a plugin declares it. The role API uses it to
    tell the permission of a plugin that is gone from a stale or mistyped
    string, which it refuses as it always did.
    """
    plugin_id, dot, name = value.partition(".")
    return bool(
        dot
        and ID_PATTERN.fullmatch(plugin_id)
        and plugin_id not in _reserved_ids()
        and _PERMISSION_NAME_PATTERN.fullmatch(name)
    )


def plugin_permission_values() -> frozenset[str]:
    """Every permission string a loaded plugin registered."""
    return frozenset(value for plugin in _plugins.values() for value in plugin.permissions)


def plugin_permission_entries() -> list[dict[str, str]]:
    """Plugin permissions in the shape of ``models.permissions.get_all_permissions``,
    plus the declaring plugin's id."""
    return [
        {
            "value": value,
            "name": "PLUGIN_" + re.sub(r"[^A-Za-z0-9]", "_", value).upper(),
            "description": description,
            # Marks the entry as a plugin's and names it; core and MCP entries
            # carry no such field. The role editor groups by it.
            "plugin": plugin.id,
        }
        for plugin in registered_plugins()
        for value, description in sorted(plugin.permissions.items())
    ]


def clear_registry() -> None:
    """Forget every registration (tests; the registry is filled once per process)."""
    _plugins.clear()
