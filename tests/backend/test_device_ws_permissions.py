"""A turn on `/ws/device` acts as the user of its handshake token.

The socket authenticated, and then ran every intent with
`user_permissions=None` -- which every MCP and internal-tool gate reads as "no
permission model in effect". Under auth any token that opened the socket could
run every tool, whatever the role behind it.

Passing the permissions is not enough: the intent name is model output, the
executor runs any `internal.*` name it is handed, and several of those tools
check no permission themselves. So the socket also runs only what the
classifier was offered, runs nothing without an active user, and takes a
session only from its own device.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from ha_glue.api.websocket import device_handler as dh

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
        {"user_id": True},  # int(True) is 1, a real user id
    ])
    async def test_a_token_that_names_no_user_is_refused(self, cfg, auth_result):
        looked_up = cfg(auth=True, user=["mcp.*"])
        assert await dh._turn_identity(auth_result) is None
        assert looked_up == []

    async def test_a_user_who_is_gone_or_disabled_is_refused(self, cfg):
        """Not run with `user_id=None`: tools with an owner fallback read
        that as the first user, so disabling someone widened what their
        still-open socket could read."""
        cfg(auth=True, user=None)
        assert await dh._turn_identity(JWT) is None

    async def test_a_failed_lookup_is_refused(self, cfg):
        cfg(auth=True, user=ConnectionError("db down"))
        assert await dh._turn_identity(JWT) is None

    async def test_a_user_without_permissions_still_has_an_identity(self, cfg):
        cfg(auth=True, user=[])
        assert await dh._turn_identity(JWT) == (7, [])


class TestTheExecutorGetsTheIdentity:
    @pytest.fixture
    def turn(self, monkeypatch):
        """Drive one text turn; returns what the executor was called with."""
        calls: list[dict] = []

        class _Executor:
            def __init__(self, **_kw):
                pass

            async def execute(self, intent, **kwargs):
                calls.append({"intent": intent["intent"], **kwargs})
                return {"success": False, "message": "nein"}

        monkeypatch.setattr("services.action_executor.ActionExecutor", _Executor)
        piper = MagicMock()
        piper.synthesize_to_bytes = AsyncMock(return_value=None)
        monkeypatch.setattr("services.piper_service.get_piper_service", lambda: piper)

        async def _run(auth_result, *, pass_it=True, intent="mcp.paperless.search_documents"):
            app = MagicMock()
            app.state.ollama.extract_intent = AsyncMock(return_value={"intent": intent, "parameters": {}})
            manager = MagicMock()
            for name in ("send_action_result", "send_stream_chunk", "send_response_text", "end_session"):
                setattr(manager, name, AsyncMock())
            manager.get_device_by_session.return_value.capabilities.has_display = True
            kwargs = {"auth_result": auth_result} if pass_it else {}
            await dh._process_text_input(app, manager, "s1", "such die rechnung", **kwargs)
            shown = [c.args[1] for c in manager.send_response_text.await_args_list]
            return (calls[-1] if calls else None), shown

        return _run

    async def test_auth_on_passes_the_users_permissions_and_id(self, cfg, turn):
        cfg(auth=True, user=["mcp.homeassistant"])
        call, _shown = await turn(JWT)
        assert call == {"intent": "mcp.paperless.search_documents",
                        "user_permissions": ["mcp.homeassistant"], "user_id": 7}

    @pytest.mark.parametrize("auth_result, user", [
        ({"device_id": "panel-1"}, ["mcp.*"]),   # the token names no user
        (JWT, None),                               # disabled while connected
        (JWT, ConnectionError("db down")),
    ])
    async def test_auth_on_without_an_active_user_runs_nothing_and_says_so(self, cfg, turn, auth_result, user):
        cfg(auth=True, user=user)
        call, shown = await turn(auth_result)
        assert call is None
        assert dh._REFUSED["identity"] in shown[-1]

    async def test_a_caller_that_forgets_the_auth_result_runs_nothing_under_auth(self, cfg, turn):
        cfg(auth=True, user=["mcp.*"])
        call, _shown = await turn(None, pass_it=False)
        assert call is None

    async def test_NEGATIVE_auth_off_stays_without_a_permission_model(self, cfg, turn):
        cfg(auth=False)
        call, _shown = await turn(None)
        assert call == {"intent": "mcp.paperless.search_documents", "user_permissions": None, "user_id": None}

    @pytest.mark.parametrize("auth", [True, False])
    @pytest.mark.parametrize("intent", [
        "internal.device_action",                   # one server-side route only
        "internal.forward_attachment_to_paperless",  # an agent role's tool
        "internal.list_my_memories",
        "internal.does_not_exist",
        ["mcp.paperless.search_documents"],          # not even a name
    ])
    async def test_an_intent_the_classifier_was_not_offered_does_not_run(self, cfg, turn, intent, auth):
        """The name is model output. The executor runs any `internal.*` it is
        handed, and several of those tools check no permission themselves."""
        cfg(auth=auth, user=["mcp.*", "admin"])
        call, shown = await turn(JWT, intent=intent)
        assert call is None
        assert dh._REFUSED["intent"] in shown[-1]

    async def test_NEGATIVE_an_offered_internal_intent_runs(self, cfg, turn, monkeypatch):
        monkeypatch.setattr(dh.intent_registry, "is_intent_available",
                            lambda name: name == "internal.get_user_location")
        cfg(auth=True, user=["rooms.read"])
        call, _shown = await turn(JWT, intent="internal.get_user_location")
        assert call["intent"] == "internal.get_user_location"


class TestASessionBelongsToItsDevice:
    def _manager(self, sessions: dict[str, str]):
        manager = MagicMock()
        manager.get_session.side_effect = lambda sid: (
            MagicMock(device_id=sessions[sid]) if sid in sessions else None)
        return manager

    async def test_only_the_devices_own_session_is_accepted(self):
        manager = self._manager({"s-mine": "panel-1", "s-other": "panel-2"})
        assert dh._owns_session(manager, "s-mine", "panel-1")
        assert not dh._owns_session(manager, "s-other", "panel-1")   # another panel's speech
        assert not dh._owns_session(manager, "s-gone", "panel-1")
        assert not dh._owns_session(manager, "s-mine", None)          # not registered yet
        assert not dh._owns_session(manager, ["s-mine"], "panel-1")

    async def test_every_frame_that_names_a_session_is_checked(self):
        """`audio`, `audio_end` and `text` take the session id from the frame."""
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(dh.device_websocket).lstrip())
        checks = [n for n in ast.walk(tree)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_owns_session"]
        assert len(checks) == 3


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
    for call in starts:
        passed = [kw.value for kw in call.keywords if kw.arg == "auth_result"]
        assert len(passed) == 1 and isinstance(passed[0], ast.Name) and passed[0].id == "auth_result"
