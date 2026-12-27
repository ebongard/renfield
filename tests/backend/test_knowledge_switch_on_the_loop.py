"""The knowledge-base switch of the chat input is a request to the loop.

Until 2026-12-27 it forced the knowledge-base path: a turn with the switch on
reached no tool, and when the search found nothing the answer came from the
model as plain conversation. Now the search tool is pinned into the turn's
offer and the prompt says where a question of knowledge is looked up first;
every other tool stays reachable.
"""
from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from services import agent_service
from services.agent_service import KNOWLEDGE_SEARCH_TOOL, AgentContext, AgentService

pytestmark = [pytest.mark.unit, pytest.mark.backend]

HANDLER = Path(agent_service.__file__).parents[1] / "api" / "websocket" / "chat_handler.py"


def _agent(tools: dict) -> AgentService:
    registry = MagicMock()
    registry._tools = tools
    registry.get_tool_names.return_value = list(tools)
    registry.build_tools_prompt.return_value = ""
    return AgentService(registry)


TOOLS = {KNOWLEDGE_SEARCH_TOOL: object(), "mcp.homeassistant.HassTurnOn": object()}


class TestThePin:
    def test_the_search_tool_joins_an_offer_that_lacks_it(self):
        agent = _agent(TOOLS)
        agent.request_knowledge_base()

        offer = agent._pin_knowledge_search({"mcp.homeassistant.HassTurnOn": TOOLS["mcp.homeassistant.HassTurnOn"]})

        assert set(offer) == set(TOOLS)

    def test_the_other_tools_of_the_offer_stay(self):
        agent = _agent(TOOLS)
        agent.request_knowledge_base()
        given = {"mcp.homeassistant.HassTurnOn": TOOLS["mcp.homeassistant.HassTurnOn"]}

        offer = agent._pin_knowledge_search(given)

        assert "mcp.homeassistant.HassTurnOn" in offer
        assert KNOWLEDGE_SEARCH_TOOL not in given  # the caller's dict is not changed

    def test_negative_control_without_the_switch_nothing_is_pinned(self):
        agent = _agent(TOOLS)
        given = {"mcp.homeassistant.HassTurnOn": TOOLS["mcp.homeassistant.HassTurnOn"]}

        assert agent._pin_knowledge_search(given) is given

    def test_the_whole_registry_needs_no_pin(self):
        agent = _agent(TOOLS)
        agent.request_knowledge_base()

        assert agent._pin_knowledge_search(None) is None

    def test_a_registry_without_the_tool_leaves_the_offer_alone(self):
        agent = _agent({"mcp.homeassistant.HassTurnOn": object()})
        agent.request_knowledge_base()
        given = {"mcp.homeassistant.HassTurnOn": object()}

        assert agent._pin_knowledge_search(given) is given

    @pytest.mark.parametrize("chosen", [{"mcp.homeassistant.HassTurnOn": 1}, None])
    async def test_every_way_the_offer_is_settled_passes_the_pin(self, monkeypatch, chosen):
        agent = _agent(TOOLS)
        agent.request_knowledge_base()

        async def _choose(*_a, **_k):
            return chosen

        monkeypatch.setattr(agent, "_choose_tools", _choose)

        offer = await agent._preselect_tools("x", MagicMock(), "m")

        assert offer is None or KNOWLEDGE_SEARCH_TOOL in offer

    async def test_the_fail_closed_area_offer_passes_the_pin_too(self, monkeypatch):
        agent = _agent(TOOLS)
        agent.request_knowledge_base()

        async def _choose(*_a, **_k):
            agent._area_offer = {"mcp.homeassistant.HassTurnOn": 1}
            return None

        monkeypatch.setattr(agent, "_choose_tools", _choose)

        offer = await agent._preselect_tools("x", MagicMock(), "m")

        assert set(offer) == set(TOOLS)


class TestThePrompt:
    @pytest.fixture
    def quiet(self, monkeypatch):
        from services import intent_feedback_service

        class _Feedback:
            def __init__(self, _db):
                pass

            async def find_similar_corrections(self, *_a, **_k):
                return []

        monkeypatch.setattr(intent_feedback_service, "IntentFeedbackService", _Feedback)

    @pytest.mark.parametrize(("lang", "marker"), [("de", "WISSENSBASIS EINGESCHALTET"), ("en", "KNOWLEDGE BASE ON")])
    async def test_the_prompt_names_the_switch_and_the_tool(self, quiet, lang, marker):
        agent = _agent(TOOLS)
        agent.request_knowledge_base()

        prompt = await agent._build_agent_prompt("Wie lange?", AgentContext(original_message="x"), lang=lang)

        assert marker in prompt and KNOWLEDGE_SEARCH_TOOL in prompt

    async def test_negative_control_without_the_switch_the_prompt_says_nothing(self, quiet):
        agent = _agent(TOOLS)

        prompt = await agent._build_agent_prompt("Wie lange?", AgentContext(original_message="x"))

        assert "WISSENSBASIS EINGESCHALTET" not in prompt


class TestTheChatHandler:
    def test_the_switch_reaches_the_agent_of_the_turn(self):
        """`use_rag` becomes `agent.request_knowledge_base()` -- read from the
        syntax tree: an `if` over use_rag whose body makes that call."""
        tree = ast.parse(HANDLER.read_text(encoding="utf-8"))
        hits = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.If)
            and "use_rag" in ast.unparse(node.test)
            and any(
                isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                and c.func.attr == "request_knowledge_base"
                for c in ast.walk(node)
            )
        ]
        assert len(hits) == 1


class TestEveryPromptVariantCarriesTheHint:
    """The first cut hung the hint on `{room_context}`, a slot only three of
    the eight variants have: a documents or general turn never saw it, and a
    test on one variant would not have noticed."""

    @pytest.fixture
    def quiet(self, monkeypatch):
        from services import intent_feedback_service

        class _Feedback:
            def __init__(self, _db):
                pass

            async def find_similar_corrections(self, *_a, **_k):
                return []

        monkeypatch.setattr(intent_feedback_service, "IntentFeedbackService", _Feedback)

    @staticmethod
    def _variants() -> list[str]:
        import yaml

        path = Path(agent_service.__file__).parents[1] / "prompts" / "agent.yaml"
        keys = yaml.safe_load(path.read_text(encoding="utf-8"))["de"]
        return sorted(k for k in keys if k == "agent_prompt" or k.startswith("agent_prompt_"))

    def test_the_variants_are_found_at_all(self):
        assert len(self._variants()) >= 8

    async def test_the_hint_is_in_each_of_them(self, quiet):
        missing = []
        for key in self._variants():
            agent = _agent(TOOLS)
            agent._prompt_key = key
            agent.request_knowledge_base()
            prompt = await agent._build_agent_prompt("Wie lange?", AgentContext(original_message="x"))
            if "WISSENSBASIS EINGESCHALTET" not in prompt:
                missing.append(key)
        assert not missing, f"prompt variants without the knowledge hint: {missing}"


class TestTheSpokenChannel:
    """An answer that is read aloud carries no chat form. Said in the prompt,
    in the slot every variant has -- the first attempt hung on
    `{room_context}` and was measured without ever reaching most turns."""

    quiet = TestEveryPromptVariantCarriesTheHint.quiet

    async def test_a_satellite_turn_gets_the_hint_in_every_variant(self, quiet):
        missing = []
        for key in TestEveryPromptVariantCarriesTheHint._variants():
            agent = _agent(TOOLS)
            agent._prompt_key = key
            prompt = await agent._build_agent_prompt(
                "Wer hat angerufen?", AgentContext(original_message="x"),
                room_context={"room_name": "Kueche", "device_type": "satellite"},
            )
            if "GESPROCHENE ANTWORT" not in prompt:
                missing.append(key)
        assert not missing, f"prompt variants without the spoken-channel hint: {missing}"

    @pytest.mark.parametrize("room", [None, {"room_name": "Kueche", "device_type": "web_panel"}, {"room_name": "Kueche"}])
    async def test_negative_control_a_displayed_answer_gets_none(self, quiet, room):
        agent = _agent(TOOLS)

        prompt = await agent._build_agent_prompt(
            "Wer hat angerufen?", AgentContext(original_message="x"), room_context=room)

        assert "GESPROCHENE ANTWORT" not in prompt
