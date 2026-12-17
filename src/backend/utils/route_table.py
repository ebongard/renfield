"""Is a path mounted on this app?

Asked by matching, not by reading ``app.routes``: newer FastAPI versions keep
the routes of ``include_router()`` out of that list (one entry per included
router), so a search for ``route.path`` there finds nothing and says
"not mounted" for a route that answers (#1788). ``BaseRoute.matches`` is the
interface the router itself dispatches through, in both generations.
"""

from __future__ import annotations

from starlette.applications import Starlette
from starlette.routing import Match


def route_is_mounted(app: Starlette, path: str, *, websocket: bool = False) -> bool:
    """True when some route of ``app`` matches ``path``.

    ``path`` is a CONCRETE path (``/api/items/7``), not a template. The HTTP
    method is not considered: a path that exists for another method counts as
    mounted.
    """
    scope = {
        "type": "websocket" if websocket else "http",
        "path": path,
        "root_path": "",
        "method": "GET",
        "headers": [],
        "query_string": b"",
        "path_params": {},
    }
    return any(route.matches(scope)[0] != Match.NONE for route in app.routes)
