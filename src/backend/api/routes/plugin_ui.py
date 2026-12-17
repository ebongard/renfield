"""Plugin pages: the manifest for the shell and the built UI files (#1742, phase 0b).

``GET /api/plugins/ui``
    Which plugin pages exist for the caller. Only plugins that loaded and
    registered a usable UI (``utils.plugin_registry``), only entries the caller
    may see. The shape is the shell's ``PluginUiEntry``.

``GET /api/plugins/<id>/ui/<path>``
    One file of a plugin's built UI, from the directory the plugin registered
    and from nowhere else.

Both are dark behind ``PLUGIN_UI_ENABLED``: off, they answer the same 404 an
unknown route gives, before any authentication.

Who may fetch a file
--------------------
The same callers that get the plugin's manifest entry. With auth on that means
a session (401 without one) that holds the entry's permission; a plugin the
caller may not see answers 404, exactly like one that does not exist.

The files are code, not data, and a first-party bundle holds no secret -- but
"new routes fail closed when auth is on" has no exception for static files, a
private plugin's bundle would otherwise be readable by anyone who reaches the
instance, and it would reveal which plugins an instance runs. The shell's
``import()`` and its ``<link rel="stylesheet">`` are same-origin requests and
carry the session cookie, so both cookie-mode instances work unchanged.
A client that authenticates with a bearer header only (``AUTH_COOKIE_ENABLED``
off, or the mobile app shell on another origin) gets 401 on a plain
``import()``: it has to fetch the file through the API client and import a
blob URL. That is the open risk named in the issue; it is decided here in
favour of the closed door.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import FileResponse

from models.database import User
from services.auth_service import get_current_user
from utils.config import settings
from utils.plugin_registry import PluginUi, RegisteredPlugin, get_plugin, registered_plugins, resolve_asset

router = APIRouter()

#: What a built UI may contain. Anything else is not served: no HTML (it would
#: be a same-origin document under /api), no file whose type a browser would
#: have to guess.
MEDIA_TYPES: dict[str, str] = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".map": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}

_ONE_YEAR_SECONDS = 31_536_000
#: An SVG opened as a document can run script with the origin's authority.
_INERT_DOCUMENT_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


def _require_enabled() -> None:
    if not settings.plugin_ui_enabled:
        # Same body as FastAPI's answer for a route that does not exist.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


async def _caller(
    _enabled: None = Depends(_require_enabled),
    user: User | None = Depends(get_current_user),
) -> User | None:
    """The caller, resolved only once the feature is on.

    Auth on: ``get_current_user`` refuses a missing or invalid session with
    401. Auth off: None (single-user mode, everything is visible).
    """
    return user


def may_see(ui: PluginUi, user: User | None) -> bool:
    """Whether the caller gets this plugin page. Fails closed.

    A plugin permission is matched exactly, as ``require_permission`` does on
    the plugin's own API routes: ``admin`` implies nothing in the backend
    (``PERMISSION_HIERARCHY``), so an admin whose role does not carry the
    string sees no page -- its API would answer 403 anyway.
    """
    if not settings.auth_enabled:
        return True
    if user is None:
        return False
    if ui.permission is None:
        return True
    return user.has_permission(ui.permission)


def manifest_entry(plugin: RegisteredPlugin, ui: PluginUi) -> dict:
    """One entry of the manifest; mirrors ``PluginUiEntry`` in the shell."""
    root = f"/api/plugins/{plugin.id}/ui"
    return {
        "id": plugin.id,
        "version": ui.version,
        "api_version": ui.api_version,
        "entry": f"{root}/{ui.entry}",
        "css": f"{root}/{ui.css}" if ui.css else None,
        "route": f"/plugins/{plugin.id}",
        "nav": {
            "label": dict(ui.nav_label),
            "icon": ui.nav_icon,
            "section": ui.nav_section,
        },
        "permission": ui.permission,
    }


@router.get("/ui")
async def plugin_ui_manifest(response: Response, user: User | None = Depends(_caller)) -> dict:
    """The plugin pages available to the caller."""
    # Filtered per caller: never to be reused for somebody else.
    response.headers["Cache-Control"] = "no-cache, private"
    return {
        "plugins": [
            manifest_entry(plugin, plugin.ui)
            for plugin in registered_plugins()
            if plugin.ui is not None and may_see(plugin.ui, user)
        ]
    }


def cache_control(ui: PluginUi, asset_path: str) -> str:
    """Immutable for a file whose name is proven to change with its content,
    revalidation for everything else.

    Proven are the manifest's entry and stylesheet when their name carries the
    leading digits of their own SHA-256 (``PluginUi.immutable``, checked at
    registration). A name that merely looks hashed -- a date, a hex-looking
    word -- is revalidated: a later release could put other bytes under it and
    a browser would keep the old ones for a year.
    """
    if asset_path not in ui.immutable:
        return "no-cache"
    # With auth on the response depends on the session: no shared cache.
    scope = "private" if settings.auth_enabled else "public"
    return f"{scope}, max-age={_ONE_YEAR_SECONDS}, immutable"


@router.get("/{plugin_id}/ui/{asset_path:path}")
async def plugin_ui_asset(
    plugin_id: str,
    asset_path: str,
    user: User | None = Depends(_caller),
) -> FileResponse:
    """One file of a plugin's built UI."""
    not_found = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    plugin = get_plugin(plugin_id)
    if plugin is None or plugin.ui is None or not may_see(plugin.ui, user):
        raise not_found
    path = resolve_asset(plugin.ui.directory, asset_path)
    if path is None:
        raise not_found
    media_type = MEDIA_TYPES.get(path.suffix.lower())
    if media_type is None:
        raise not_found
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": cache_control(plugin.ui, asset_path),
    }
    if media_type == "image/svg+xml":
        headers["Content-Security-Policy"] = _INERT_DOCUMENT_CSP
    return FileResponse(path, media_type=media_type, headers=headers)
