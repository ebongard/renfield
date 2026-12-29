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
from services.agent_service import (
    KNOWLEDGE_SEARCH_TOOL,
    AgentContext,
    AgentService,
    internal_filter_for_turn,
)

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

    @pytest.mark.parametrize("chosen", [{"mcp.homeassistant.HassTurnOn": 1}, {}])
    async def test_a_chosen_offer_passes_the_pin(self, monkeypatch, chosen):
        """`{}` is the pre-selection's "no tool needed": with the switch on
        the search still joins it."""
        agent = _agent(TOOLS)
        agent.request_knowledge_base()

        async def _choose(*_a, **_k):
            return chosen

        monkeypatch.setattr(agent, "_choose_tools", _choose)

        offer = await agent._preselect_tools("x", MagicMock(), "m")

        assert KNOWLEDGE_SEARCH_TOOL in offer

    async def test_negative_control_without_the_switch_the_chosen_offer_is_kept(self, monkeypatch):
        agent = _agent(TOOLS)

        async def _choose(*_a, **_k):
            return {"mcp.homeassistant.HassTurnOn": 1}

        monkeypatch.setattr(agent, "_choose_tools", _choose)

        assert KNOWLEDGE_SEARCH_TOOL not in await agent._preselect_tools("x", MagicMock(), "m")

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

    async def test_without_the_tool_in_the_registry_the_prompt_does_not_name_it(self, quiet):
        """A prompt that names a tool the step schema forbids makes the model
        report a search that never ran."""
        agent = _agent({"mcp.homeassistant.HassTurnOn": object()})
        agent.request_knowledge_base()

        prompt = await agent._build_agent_prompt("Wie lange?", AgentContext(original_message="x"))

        assert "WISSENSBASIS EINGESCHALTET" not in prompt

    async def test_negative_control_without_the_switch_the_prompt_says_nothing(self, quiet):
        agent = _agent(TOOLS)

        prompt = await agent._build_agent_prompt("Wie lange?", AgentContext(original_message="x"))

        assert "WISSENSBASIS EINGESCHALTET" not in prompt


class TestTheRegistryOfTheTurn:
    """With the switch on, a turn still runs as the role its area settled;
    the search tool joins that role's registry."""

    @staticmethod
    def _role(tools):
        from types import SimpleNamespace
        return SimpleNamespace(internal_tools=tools)

    def test_a_scoped_role_gains_the_search_tool(self):
        tools = ["internal.device_controls"]
        assert internal_filter_for_turn(self._role(tools), True) == [
            "internal.device_controls", KNOWLEDGE_SEARCH_TOOL]
        assert tools == ["internal.device_controls"]  # the role's own list is not changed

    def test_a_role_that_has_it_and_the_unscoped_role_stay_as_they_are(self):
        assert internal_filter_for_turn(self._role(None), True) is None
        has = [KNOWLEDGE_SEARCH_TOOL]
        assert internal_filter_for_turn(self._role(has), True) is has

    def test_negative_control_without_the_switch_nothing_joins(self):
        tools = ["internal.device_controls"]
        assert internal_filter_for_turn(self._role(tools), False) is tools


class TestTheChatHandler:
    @staticmethod
    def _loop_branch() -> str:
        """The source of the block that builds the agent of a loop turn."""
        lines = HANDLER.read_text(encoding="utf-8").split("\n")
        start = next(i for i, line in enumerate(lines) if "_knowledge_requested = bool(" in line)
        end = next(i for i in range(start, len(lines)) if "agent.run(" in lines[i])
        return "\n".join(lines[start:end])

    def test_the_switch_needs_the_knowledge_base_to_be_enabled(self):
        assert "_knowledge_requested = bool(use_rag and settings.rag_enabled)" in self._loop_branch()

    def test_the_switch_reaches_registry_agent_and_executor(self):
        branch = ast.parse(__import__("textwrap").dedent(self._loop_branch()))
        calls = {
            (c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", "")): c
            for c in ast.walk(branch) if isinstance(c, ast.Call)
        }
        assert "_knowledge_requested" in ast.unparse(calls["internal_filter_for_turn"])
        guarded = [
            n for n in ast.walk(branch)
            if isinstance(n, ast.If) and ast.unparse(n.test) == "_knowledge_requested"
            and "request_knowledge_base" in ast.unparse(n)
        ]
        assert len(guarded) == 1
        executor = ast.unparse(calls["ActionExecutor"])
        assert "knowledge_base_id=knowledge_base_id if _knowledge_requested else None" in executor


class TestThePickedKnowledgeBase:
    """The picker next to the switch scoped the forced path; on the loop the
    search ran over every knowledge base the asker reaches."""

    async def test_the_executor_hands_its_knowledge_base_to_the_search(self, monkeypatch):
        from services import knowledge_tool
        from services.action_executor import ActionExecutor

        seen = {}

        async def _search(params, *, user_id=None, knowledge_base_id=None):
            seen.update(params=params, user_id=user_id, kb=knowledge_base_id)
            return {"success": True, "message": "", "action_taken": False}

        monkeypatch.setattr(knowledge_tool, "knowledge_search", _search)

        await ActionExecutor(knowledge_base_id=7).execute(
            {"intent": KNOWLEDGE_SEARCH_TOOL, "parameters": {"query": "x", "knowledge_base_id": 99}},
            user_id=3,
        )

        assert seen["kb"] == 7 and seen["user_id"] == 3

    async def test_negative_control_no_picked_base_searches_them_all(self, monkeypatch):
        from services import knowledge_tool
        from services.action_executor import ActionExecutor

        seen = {}

        async def _search(params, *, user_id=None, knowledge_base_id=None):
            seen["kb"] = knowledge_base_id
            return {"success": True, "message": "", "action_taken": False}

        monkeypatch.setattr(knowledge_tool, "knowledge_search", _search)

        await ActionExecutor().execute(
            {"intent": KNOWLEDGE_SEARCH_TOOL, "parameters": {"query": "x", "knowledge_base_id": 99}})

        assert seen["kb"] is None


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

    async def test_a_spoken_turn_gets_the_hint_in_every_variant(self, quiet):
        missing = []
        for key in TestEveryPromptVariantCarriesTheHint._variants():
            agent = _agent(TOOLS)
            agent._prompt_key = key
            agent.answer_is_spoken()
            prompt = await agent._build_agent_prompt("Wer hat angerufen?", AgentContext(original_message="x"))
            if "GESPROCHENE ANTWORT" not in prompt:
                missing.append(key)
        assert not missing, f"prompt variants without the spoken-channel hint: {missing}"

    @pytest.mark.parametrize("room", [None, {"room_name": "Kueche", "device_type": "satellite"}])
    async def test_negative_control_a_room_alone_does_not_make_an_answer_spoken(self, quiet, room):
        """The room context of a typed turn can name a satellite's room."""
        agent = _agent(TOOLS)

        prompt = await agent._build_agent_prompt(
            "Wer hat angerufen?", AgentContext(original_message="x"), room_context=room)

        assert "GESPROCHENE ANTWORT" not in prompt

    @pytest.mark.parametrize("spoken", [True, False])
    async def test_a_summary_exit_is_spoken_too(self, spoken):
        """Step budget, loop, timeout and failed tools word their answer in a
        prompt of their own."""
        agent = _agent(TOOLS)
        if spoken:
            agent.answer_is_spoken()
        seen = {}

        class _Client:
            async def chat(self, **kwargs):
                seen["messages"] = kwargs["messages"]
                return MagicMock(message=MagicMock(content="ok"))

        await agent._summarize_results(
            ["ein Ergebnis"], AgentContext(original_message="x"), "Wer hat angerufen?",
            MagicMock(), "m", "de", agent_client=_Client(),
        )

        prompt = " ".join(m["content"] for m in seen["messages"])
        assert ("GESPROCHENE ANTWORT" in prompt) is spoken
