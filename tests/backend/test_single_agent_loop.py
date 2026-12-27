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

    def test_the_knowledge_switch_settles_no_role(self):
        """A forced knowledge-base turn reached no tool: a command given with
        the switch on ran nothing. The switch is a request to the loop."""
        assert "knowledge_requested" not in inspect.signature(AgentRouter.settled_role).parameters

    def test_settling_does_not_change_the_registered_role(self, router):
        router.settled_role("x", None, role_hint="documents")
        assert router.roles["documents"].route_layer != "role_hint"


class TestRoleForTurn:
    """The area question is the one classification; one area runs its role."""

    @pytest.fixture
    def asked(self, monkeypatch):
        calls: list[dict] = []
        answer: dict = {"areas": None}

        async def choose_areas(message, client, model, lang, history, known_context=""):
            calls.append({"message": message, "history": history, "known": known_context})
            return answer["areas"]

        monkeypatch.setattr("services.agent_service.choose_areas", choose_areas)
        monkeypatch.setattr("utils.llm_client.get_agent_client", lambda *a, **k: (object(), "url"))
        return calls, answer

    @pytest.mark.asyncio
    async def test_one_area_runs_that_areas_role(self, router, asked):
        calls, answer = asked
        answer["areas"] = ["documents"]
        role, areas = await router.role_for_turn(
            "Welche Rechnungen habe ich?", None, conversation_history=[{"role": "user", "content": "a"}],
            known_context="Der Nutzer vermietet.",
        )
        assert role.name == "documents" and role.route_layer == "area"
        assert role.mcp_servers == router.roles["documents"].mcp_servers
        assert areas is None
        assert calls[0]["known"] == "Der Nutzer vermietet." and calls[0]["history"]

    @pytest.mark.asyncio
    async def test_with_the_knowledge_switch_one_area_keeps_the_whole_registry(self, router, asked):
        """The search tool is pinned into the offer and belongs to one area
        only: the turn keeps the unscoped role, the area still narrows."""
        asked[1]["areas"] = ["smart_home"]
        role, areas = await router.role_for_turn("Mach das Licht an.", None, knowledge_requested=True)
        assert role.name == "general" and role.internal_tools is None
        assert areas == ["smart_home"]

    @pytest.mark.asyncio
    async def test_with_the_knowledge_switch_a_picked_role_is_still_kept(self, router, asked):
        role, areas = await router.role_for_turn(
            "x", None, role_hint="documents", knowledge_requested=True)
        assert role.name == "documents" and areas is None
        assert asked[0] == []

    @pytest.mark.asyncio
    async def test_two_areas_run_the_unscoped_role_with_both_handed_on(self, router, asked):
        asked[1]["areas"] = ["documents", "reminders"]
        role, areas = await router.role_for_turn("x", None)
        assert role.name == "general" and areas == ["documents", "reminders"]

    @pytest.mark.asyncio
    async def test_no_area_is_not_a_failed_question(self, router, asked):
        asked[1]["areas"] = []
        role, areas = await router.role_for_turn("Erzaehl einen Witz.", None)
        assert role.name == "general" and areas == []

    @pytest.mark.asyncio
    async def test_a_failed_question_leaves_the_decision_to_the_agent(self, router, asked):
        asked[1]["areas"] = None
        role, areas = await router.role_for_turn("x", None)
        assert role.name == "general" and areas is None

    @pytest.mark.asyncio
    async def test_a_settled_turn_asks_nothing(self, router, asked):
        calls, answer = asked
        answer["areas"] = ["research"]
        role, areas = await router.role_for_turn("x", None, role_hint="documents")
        assert role.name == "documents" and areas is None and calls == []

    @pytest.mark.asyncio
    async def test_the_registered_role_keeps_its_layer(self, router, asked):
        asked[1]["areas"] = ["documents"]
        await router.role_for_turn("x", None)
        assert router.roles["documents"].route_layer != "area"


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
        assert "role_for_turn" in called
        assert "classify_with_context" not in called and "classify" not in called

    def test_it_runs_no_model_planner(self, called):
        assert "detect_multi_domain" not in called

    def test_a_plugin_plan_is_still_run(self, called):
        assert "run_orchestrated" in called

    def test_the_agent_gets_the_areas_the_turn_already_chose(self):
        tree = ast.parse(CHAT_HANDLER.read_text())
        built = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "AgentService"
        ]
        assert built, "the chat path builds no AgentService: the test checks nothing"
        assert all("chosen_areas" in {k.arg for k in n.keywords} for n in built)
