"""Stage 5: one loop. A turn runs the unscoped role and its pre-selection asks
the model for the area; no router model, no embedding layer and no model
planner stand in front of it (docs/design/agent-optimization-loop.md).
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.agent_router import AgentRouter, _parse_roles, load_roles_config

pytestmark = [pytest.mark.unit, pytest.mark.backend]
ROOT = Path(__file__).resolve().parents[2]
ROLES_YAML = ROOT / "config" / "agent_roles.yaml"
CHAT_HANDLER = ROOT / "src" / "backend" / "api" / "websocket" / "chat_handler.py"


@pytest.fixture
def router():
    r = AgentRouter.__new__(AgentRouter)
    r.roles = _parse_roles(load_roles_config(str(ROLES_YAML)))
    return r


def _entity(domain):
    return SimpleNamespace(entity_matches=[SimpleNamespace(id="X-1")], inferred_domain=domain)


class TestSettledRole:
    def test_it_asks_no_model(self):
        assert not inspect.iscoroutinefunction(AgentRouter.settled_role)
        assert "ollama" not in inspect.signature(AgentRouter.settled_role).parameters

    def test_an_open_turn_runs_the_unscoped_role(self, router):
        role = router.settled_role("Mach das Licht im Flur an.", None)
        assert role.name == "general" and role.route_layer == "single_loop"
        assert role.mcp_servers is None and role.internal_tools is None

    def test_the_role_the_user_picked_is_kept(self, router):
        role = router.settled_role("Mach das Licht im Flur an.", None, role_hint="documents")
        assert role.name == "documents" and role.route_layer == "role_hint"

    def test_an_unknown_hint_settles_nothing(self, router):
        assert router.settled_role("x", None, role_hint="no_such_role").name == "general"

    def test_an_entity_of_one_domain_settles_that_role(self, router):
        role = router.settled_role("Zeige mir X-1", _entity("smart_home"))
        assert role.name == "smart_home" and role.route_layer == "entity_id"

    def test_an_entity_of_an_unknown_domain_settles_nothing(self, router):
        assert router.settled_role("Zeige mir X-1", _entity("no_such_role")).name == "general"

    def test_the_hint_wins_over_the_entity(self, router):
        role = router.settled_role("Zeige mir X-1", _entity("smart_home"), role_hint="documents")
        assert role.name == "documents"

    def test_the_knowledge_switch_settles_the_knowledge_path(self, router):
        """Until stage 5 the switch only worked when the router model had
        called the turn conversation."""
        role = router.settled_role("Was steht im Mietvertrag?", None, knowledge_requested=True)
        assert role.name == "knowledge" and role.route_layer == "knowledge_switch"
        assert role.has_agent_loop is False

    def test_the_picked_role_wins_over_the_knowledge_switch(self, router):
        role = router.settled_role("x", None, role_hint="documents", knowledge_requested=True)
        assert role.name == "documents"

    def test_the_knowledge_switch_wins_over_an_entity(self, router):
        role = router.settled_role("Zeige X-1", _entity("smart_home"), knowledge_requested=True)
        assert role.name == "knowledge"

    def test_settling_does_not_change_the_registered_role(self, router):
        router.settled_role("x", None, role_hint="documents")
        assert router.roles["documents"].route_layer != "role_hint"


class TestChatPath:
    """What the chat path calls, read from its syntax tree (not its prose)."""

    @pytest.fixture(scope="class")
    def called(self):
        tree = ast.parse(CHAT_HANDLER.read_text())
        return {
            n.func.attr for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        }

    def test_it_settles_the_role_without_the_router_model(self, called):
        assert "settled_role" in called
        assert "classify_with_context" not in called and "classify" not in called

    def test_it_runs_no_model_planner(self, called):
        assert "detect_multi_domain" not in called

    def test_a_plugin_plan_is_still_run(self, called):
        assert "run_orchestrated" in called
