"""Internal tools on a turn that has nobody behind it.

`user_permissions=None` used to mean "no permission model" at every gate. It is
also what an unrecognised voice or a token without a user carries -- so the
callers nobody had identified passed the admin gates, read the first user's
memories and reached tools the intent classifier was never offered.
"""
import ast
import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest

from models.permissions import Permission
from services import tool_gate

pytestmark = [pytest.mark.unit]

NO_QUERY = MagicMock(side_effect=AssertionError("must not reach the database"))


@pytest.fixture
def auth(monkeypatch):
    def _set(on: bool):
        monkeypatch.setattr(tool_gate.settings, "auth_enabled", on)
    return _set


class TestTheGate:
    @pytest.mark.parametrize("permissions, refused", [
        (None, True),                 # nobody behind the turn
        ([], True),
        (["rag.use"], True),
        (["admin"], False),
    ])
    def test_under_auth_an_absent_list_lacks_everything(self, auth, permissions, refused):
        auth(True)
        assert tool_gate.lacks(permissions, Permission.ADMIN) is refused

    @pytest.mark.parametrize("permissions", [None, [], ["rag.use"]])
    def test_NEGATIVE_auth_off_has_no_permission_model(self, auth, permissions):
        auth(False)
        assert tool_gate.lacks(permissions, Permission.ADMIN) is False

    def test_a_turn_without_a_user_is_anonymous_only_under_auth(self, auth):
        auth(True)
        assert tool_gate.anonymous_under_auth(None) and not tool_gate.anonymous_under_auth(7)
        auth(False)
        assert not tool_gate.anonymous_under_auth(None)


class TestAdminToolsRefuseAnUnidentifiedTurn:
    async def _call(self, name, permissions, monkeypatch):
        if name == "system_health":
            from services import system_health_tool as mod
            monkeypatch.setattr(mod, "AsyncSessionLocal", NO_QUERY)
            return await mod.system_health({}, mcp_manager=None, user_id=None, user_permissions=permissions)
        if name == "reextract":
            from services import paperless_reextract_tool as mod
            return await mod.reextract_paperless_metadata(
                {}, mcp_manager=None, user_id=None, user_permissions=permissions)
        from services import kb_maintenance_tool as mod
        monkeypatch.setattr(mod, "AsyncSessionLocal", NO_QUERY)
        fn = {"reindex": mod.reindex_documents, "refile": mod.refile_to_paperless}[name]
        return await fn({}, user_id=None, user_permissions=permissions)

    @pytest.mark.parametrize("permissions", [None, [], ["rag.use"]])
    @pytest.mark.parametrize("name", ["system_health", "reextract", "reindex", "refile"])
    async def test_refused_under_auth(self, auth, monkeypatch, name, permissions):
        auth(True)
        out = await self._call(name, permissions, monkeypatch)
        assert out["success"] is False and out["action_taken"] is False
        assert "Berechtigung" in out["message"]

    @pytest.mark.parametrize("name", ["system_health", "reextract", "reindex", "refile"])
    async def test_NEGATIVE_auth_off_passes_the_gate(self, auth, monkeypatch, name):
        auth(False)
        monkeypatch.setattr(tool_gate, "lacks", MagicMock(wraps=tool_gate.lacks))
        for mod in ("system_health_tool", "paperless_reextract_tool", "kb_maintenance_tool"):
            monkeypatch.setattr(f"services.{mod}.lacks", tool_gate.lacks)
        try:
            out = await self._call(name, None, monkeypatch)
        except AssertionError as e:
            assert "must not reach the database" in str(e)  # past the gate
        else:
            assert "Berechtigung" not in out.get("message", "")
        tool_gate.lacks.assert_called_once()


class TestOnlyOfferedIntentsRun:
    def test_what_the_classifier_was_offered(self, monkeypatch):
        from services.intent_registry import intent_registry as reg

        monkeypatch.setattr(reg, "is_intent_available", lambda name: name == "knowledge.search")
        assert reg.is_offered("knowledge.search")
        assert reg.is_offered("mcp.paperless.search_documents")   # gated per call
        for name in ("internal.device_action", "internal.list_my_memories",
                     "internal.forward_attachment_to_paperless", "internal.ingest_file",
                     "internal.nope", None, ["knowledge.search"]):
            assert not reg.is_offered(name), name

    @pytest.mark.parametrize("module_name, function", [
        ("api.routes.chat", None),
        ("api.websocket.chat_handler", None),
        ("ha_glue.api.websocket.satellite_handler", None),
        ("ha_glue.api.websocket.device_handler", "_process_text_input"),
    ])
    def test_every_path_that_runs_a_classified_intent_asks_first(self, module_name, function):
        """A classified intent reaches the executor only in a branch behind
        `is_offered`. Found on the syntax tree: a loop body that calls
        `executor.execute(intent_candidate, ...)` also calls `is_offered`."""
        import importlib

        module = importlib.import_module(module_name)
        tree = ast.parse(inspect.getsource(module))

        def calls(node, attr):
            return [n for n in ast.walk(node) if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute) and n.func.attr == attr]

        def classified(call):
            return bool(call.args) and isinstance(call.args[0], ast.Name) and call.args[0].id in (
                "intent_candidate", "intent")

        if function:
            # No loop: the check is an `elif` and the execution its `else`.
            scope = next(n for n in ast.walk(tree)
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == function)
            guards = [n for n in ast.walk(scope) if isinstance(n, ast.If) and calls(n.test, "is_offered")]
            assert len(guards) == 1
            assert not [c for c in calls(ast.Module(body=guards[0].body, type_ignores=[]), "execute")]
            assert [c for c in calls(ast.Module(body=guards[0].orelse, type_ignores=[]), "execute") if classified(c)]
            return

        # The INNERMOST loop that executes a classified intent: before that
        # statement stands `if not is_offered(...): continue`.
        loops = [n for n in ast.walk(tree) if isinstance(n, (ast.For, ast.AsyncFor))
                 and any(classified(c) for stmt in n.body
                         if not isinstance(stmt, (ast.For, ast.AsyncFor, ast.While))
                         for c in calls(stmt, "execute"))
                 and isinstance(n.target, ast.Name) and n.target.id == "intent_candidate"]
        assert loops, "no classified-intent execution found -- the test lost its subject"
        for loop in loops:
            run_at = next(i for i, stmt in enumerate(loop.body)
                          if any(classified(c) for c in calls(stmt, "execute")))
            guards = [stmt for stmt in loop.body[:run_at]
                      if isinstance(stmt, ast.If) and calls(stmt.test, "is_offered")
                      and any(isinstance(b, ast.Continue) for b in stmt.body)]
            assert guards, f"{module_name}: executes a classified intent unchecked"


class TestDeviceActionNeedsHaControl:
    async def _hook(self, permissions, monkeypatch):
        from ha_glue import bootstrap

        ran = AsyncMock(return_value={"success": True, "action_taken": True, "message": "an"})
        service = MagicMock()
        service.execute = ran
        monkeypatch.setattr("ha_glue.services.internal_tools.InternalToolService",
                            MagicMock(return_value=service))
        out = await bootstrap.ha_glue_execute_tool(
            intent="internal.device_action", parameters={"entity_id": "light.x", "action": "toggle"},
            user_permissions=permissions, user_id=7,
        )
        return out, ran

    @pytest.mark.parametrize("permissions", [[], ["ha.read"]])
    async def test_a_user_without_ha_control_switches_nothing(self, monkeypatch, permissions):
        out, ran = await self._hook(permissions, monkeypatch)
        assert out["success"] is False and out["permission_denied"] is True
        assert "Geräte" in out["message"]   # not the announcement wording
        ran.assert_not_awaited()

    @pytest.mark.parametrize("permissions", [["ha.control"], None])
    async def test_NEGATIVE_ha_control_or_no_list_switches(self, monkeypatch, permissions):
        # None stays open at this hook ON PURPOSE, also under auth: a spoken
        # announcement by an unrecognised voice must work, and the
        # `device_action` frame route checks HA_CONTROL itself and passes no
        # list. `device_action` is in no tool list, so only that route gets here.
        out, ran = await self._hook(permissions, monkeypatch)
        assert out["success"] is True
        ran.assert_awaited_once()


class TestToolsThatReadTheCallersOwnData:
    async def test_no_memories_without_a_user_under_auth(self, auth, monkeypatch):
        """The owner resolver falls back to the first user -- right for a
        write in single-user mode, wrong for a read by a stranger."""
        from services import memory_list_tool as mod

        auth(True)
        monkeypatch.setattr("services.database.AsyncSessionLocal", _session_cm())
        service = MagicMock()
        service._resolve_owner_user_id = AsyncMock(return_value=1)
        service.list_for_user = AsyncMock(side_effect=AssertionError("read someone's memories"))
        monkeypatch.setattr("services.conversation_memory_service.ConversationMemoryService",
                            MagicMock(return_value=service))
        out = await mod.list_my_memories({}, user_id=None)
        assert out["data"]["results_count"] == 0
        service._resolve_owner_user_id.assert_not_awaited()

    async def test_NEGATIVE_single_user_mode_still_resolves_the_owner(self, auth, monkeypatch):
        from services import memory_list_tool as mod

        auth(False)
        monkeypatch.setattr("services.database.AsyncSessionLocal", _session_cm())
        service = MagicMock()
        service._resolve_owner_user_id = AsyncMock(return_value=None)
        monkeypatch.setattr("services.conversation_memory_service.ConversationMemoryService",
                            MagicMock(return_value=service))
        await mod.list_my_memories({}, user_id=None)
        service._resolve_owner_user_id.assert_awaited_once_with(None)

    @pytest.mark.parametrize("auth_on, looked_up", [(True, False), (False, True)])
    async def test_an_attachment_id_alone_reaches_no_file_under_auth(self, auth, monkeypatch, auth_on, looked_up):
        """The session ties an upload to its owner; the id is a running
        number. Auth off (one user) keeps the lookup by id -- the control."""
        from services import chat_upload_tool as mod

        auth(auth_on)
        opened = MagicMock(side_effect=RuntimeError("stop at the lookup"))
        monkeypatch.setattr("services.database.AsyncSessionLocal", opened)
        out = await mod.forward_attachment_to_paperless(
            {"attachment_id": 3}, mcp_manager=MagicMock(), session_id=None, user_id=7)
        assert out["success"] is False
        assert opened.called is looked_up

    @pytest.mark.parametrize("user_id, permissions", [(None, None), (None, ["mcp.*"]), (7, None)])
    async def test_ingest_needs_a_user_and_their_permissions_under_auth(self, auth, monkeypatch, user_id, permissions):
        from services import folder_ingest_tool as mod

        auth(True)
        monkeypatch.setattr(mod.settings, "folder_ingest_enabled", True)
        mcp = MagicMock()
        mcp.execute_tool = AsyncMock()
        out = await mod.ingest_file({"path": "/scans/a.pdf"}, mcp_manager=mcp,
                                    user_id=user_id, user_permissions=permissions)
        assert out["success"] is False
        mcp.execute_tool.assert_not_awaited()

    async def test_ingest_reads_the_file_with_the_callers_permissions(self, auth, monkeypatch):
        from services import folder_ingest_tool as mod

        auth(True)
        monkeypatch.setattr(mod.settings, "folder_ingest_enabled", True)
        mcp = MagicMock()
        mcp.execute_tool = AsyncMock(return_value={"success": False, "message": "Permission denied"})
        out = await mod.ingest_file({"path": "/scans/a.pdf"}, mcp_manager=mcp,
                                    user_id=7, user_permissions=["rag.use"])
        assert out["success"] is False
        assert mcp.execute_tool.await_args.kwargs == {"user_permissions": ["rag.use"], "user_id": 7}

    async def test_document_names_need_a_user_under_auth(self, auth, monkeypatch):
        from services import kb_maintenance_tool as mod

        auth(True)
        monkeypatch.setattr(mod, "AsyncSessionLocal", NO_QUERY)
        out = await mod.list_chunkless_documents({}, user_id=None, user_permissions=None)
        assert out["success"] is False

    @pytest.mark.parametrize("auth_on, ran", [(True, False), (False, True)])
    async def test_the_duplicate_detector_runs_for_nobody_under_auth(self, auth, monkeypatch, auth_on, ran):
        from services import document_dedupe_tool as mod

        auth(auth_on)
        monkeypatch.setattr(mod.settings, "document_dedupe_enabled", True)
        opened = MagicMock(side_effect=RuntimeError("stop at the detector"))
        monkeypatch.setattr(mod, "AsyncSessionLocal", opened)
        try:
            await mod.find_duplicate_documents({}, user_id=None)
        except RuntimeError:
            pass
        assert opened.called is ran

    async def test_filing_status_needs_a_user_under_auth(self, auth, monkeypatch):
        """`list_unfiled_documents` scoped only a KNOWN non-admin; a turn
        without a user saw the whole corpus, name search included."""
        from services import kb_maintenance_tool as mod

        auth(True)
        opened = MagicMock(side_effect=RuntimeError("stop at the query"))
        monkeypatch.setattr(mod, "AsyncSessionLocal", opened)
        out = await mod.list_unfiled_documents({"query": "rechnung"}, user_id=None, user_permissions=None)
        assert out["success"] is False and not opened.called

    @pytest.mark.parametrize("permissions, scoped", [(["rag.use"], True), (["admin"], False)])
    async def test_a_non_admin_lists_only_their_own_documents(self, auth, monkeypatch, permissions, scoped):
        from services import kb_maintenance_tool as mod

        auth(True)
        seen = []

        class _Db:
            async def execute(self, stmt):
                seen.append(str(stmt))
                result = MagicMock()
                result.scalar.return_value = 0
                result.all.return_value = []
                return result

        monkeypatch.setattr(mod, "AsyncSessionLocal", _session_cm(_Db()))
        out = await mod.list_chunkless_documents({}, user_id=7, user_permissions=permissions)
        assert out["success"] is True
        assert all(("owner_user_id" in sql) is scoped for sql in seen), seen


def _session_cm(db=None):
    class _Cm:
        async def __aenter__(self):
            return db if db is not None else MagicMock()

        async def __aexit__(self, *exc):
            return False

    return MagicMock(side_effect=lambda: _Cm())
