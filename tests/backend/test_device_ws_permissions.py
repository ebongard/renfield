"""A turn on `/ws/device` acts as the user of its handshake token.

The socket authenticated, and then ran every intent with
`user_permissions=None` -- which every MCP and internal-tool gate reads as "no
permission model in effect". Under auth any token that opened the socket could
run every tool, whatever the role behind it.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from ha_glue.api.websocket import device_handler as dh
from models.permissions import has_mcp_permission

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

JWT = {"authenticated": True, "user_id": 7, "auth_method": "jwt"}


@pytest.fixture
def cfg(monkeypatch):
    """`cfg(auth=..., user=...)`: the auth flag and what the user lookup finds
    (a permission list, None for "no active user", an exception to raise)."""
    looked_up: list[int] = []

    def _set(*, auth: bool, user=None):
        monkeypatch.setattr(dh.settings, "auth_enabled", auth)

        async def _load(user_id):
            looked_up.append(user_id)
            if isinstance(user, Exception):
                raise user
            return user

        monkeypatch.setattr(dh, "_load_user_permissions", _load)
        return looked_up

    return _set


class TestTurnIdentity:
    async def test_auth_off_changes_nothing(self, cfg):
        looked_up = cfg(auth=False, user=["mcp.*"])
        assert await dh._turn_identity(JWT) == (None, None)
        assert looked_up == []

    async def test_the_user_of_the_token_with_their_permissions(self, cfg):
        cfg(auth=True, user=["mcp.homeassistant", "ha.control"])
        assert await dh._turn_identity(JWT) == (7, ["mcp.homeassistant", "ha.control"])

    async def test_a_user_id_from_a_device_token_is_a_string(self, cfg):
        looked_up = cfg(auth=True, user=["mcp.dlna"])
        assert await dh._turn_identity({"device_id": "panel-1", "user_id": "7"}) == (7, ["mcp.dlna"])
        assert looked_up == [7]

    @pytest.mark.parametrize("auth_result", [
        None, {}, {"authenticated": True, "device_id": "panel-1"},
        {"user_id": None}, {"user_id": "admin"}, {"authenticated": True, "auth_skipped": True},
    ])
    async def test_a_token_that_names_no_user_has_no_permissions(self, cfg, auth_result):
        looked_up = cfg(auth=True, user=["mcp.*"])
        assert await dh._turn_identity(auth_result) == (None, [])
        assert looked_up == []

    async def test_a_user_who_is_gone_or_disabled_has_no_permissions(self, cfg):
        cfg(auth=True, user=None)
        assert await dh._turn_identity(JWT) == (None, [])

    async def test_a_failed_lookup_denies(self, cfg):
        cfg(auth=True, user=ConnectionError("db down"))
        assert await dh._turn_identity(JWT) == (7, [])

    async def test_under_auth_the_result_is_never_the_allow_all_none(self, cfg):
        """`None` is what the gates read as "no permission model"; `[]` denies."""
        for user in (None, ConnectionError("x"), []):
            cfg(auth=True, user=user)
            for auth_result in (JWT, None, {"device_id": "panel-1"}):
                _uid, permissions = await dh._turn_identity(auth_result)
                assert permissions is not None
                assert not has_mcp_permission(permissions, "paperless")


class TestTheExecutorGetsTheIdentity:
    @pytest.fixture
    def turn(self, monkeypatch):
        """Drive one text turn; returns what the executor was called with."""
        calls: list[dict] = []

        class _Executor:
            def __init__(self, **_kw):
                pass

            async def execute(self, intent, **kwargs):
                calls.append(kwargs)
                return {"success": False, "message": "nein"}

        monkeypatch.setattr("services.action_executor.ActionExecutor", _Executor)
        piper = MagicMock()
        piper.synthesize_to_bytes = AsyncMock(return_value=None)
        monkeypatch.setattr("services.piper_service.get_piper_service", lambda: piper)

        async def _run(auth_result, *, pass_it=True):
            app = MagicMock()
            app.state.ollama.extract_intent = AsyncMock(
                return_value={"intent": "mcp.paperless.search_documents", "parameters": {}})
            manager = MagicMock()
            for name in ("send_action_result", "send_stream_chunk", "send_response_text", "end_session"):
                setattr(manager, name, AsyncMock())
            kwargs = {"auth_result": auth_result} if pass_it else {}
            await dh._process_text_input(app, manager, "s1", "such die rechnung", **kwargs)
            return calls[-1]

        return _run

    async def test_auth_on_passes_the_users_permissions_and_id(self, cfg, turn):
        cfg(auth=True, user=["mcp.homeassistant"])
        assert await turn(JWT) == {"user_permissions": ["mcp.homeassistant"], "user_id": 7}

    async def test_auth_on_without_a_user_denies_instead_of_allowing_all(self, cfg, turn):
        cfg(auth=True, user=["mcp.*"])
        assert await turn({"device_id": "panel-1"}) == {"user_permissions": [], "user_id": None}

    async def test_a_caller_that_forgets_the_auth_result_denies_under_auth(self, cfg, turn):
        cfg(auth=True, user=["mcp.*"])
        assert await turn(None, pass_it=False) == {"user_permissions": [], "user_id": None}

    async def test_NEGATIVE_auth_off_stays_without_a_permission_model(self, cfg, turn):
        cfg(auth=False)
        assert await turn(None) == {"user_permissions": None, "user_id": None}


def test_every_turn_entry_point_hands_the_handshake_identity_on():
    """Both frames that start a turn pass `auth_result`; one that did not
    would deny under auth (see above), so this guards the function, not the
    safety."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(dh.device_websocket).lstrip())
    starts = [
        call for call in ast.walk(tree)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
        and call.func.id in ("_process_device_session", "_process_text_input")
    ]
    assert len(starts) == 2
    assert all(any(kw.arg == "auth_result" for kw in call.keywords) for call in starts)
