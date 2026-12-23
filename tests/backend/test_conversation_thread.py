"""The conversation thread: the answer and the tool data of a turn travel apart.

Before the split the tool data block stood in FRONT of the answer in the
history content, so every consumer of the history got it: the router saw it
instead of the answer, and the tool-less `conversation` role copied it into
its replies and invented actions (conversation bench 2026-12-22). These tests
pin the split at each consumer.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.conversation_thread import (
    ACTION_BLOCK_HEAD,
    answer_of,
    tool_data_of,
    tools_used,
    turn_header,
    with_tool_data,
)

SUMMARY = "mcp.paperless.search_documents → 2 Ergebnisse:\n  - id=412, title=Rechnung Malerarbeiten"
ASSISTANT = {
    "role": "assistant",
    "content": "Ich habe zwei Rechnungen gefunden.",
    "metadata": {"action_summary": SUMMARY, "agent_role": "general",
                 "tools_used": ["mcp.paperless.search_documents", "mcp.paperless.get_document"]},
}


@pytest.mark.unit
class TestThread:
    def test_the_content_is_the_answer(self):
        assert answer_of(ASSISTANT) == "Ich habe zwei Rechnungen gefunden."

    def test_a_legacy_entry_is_cut_back_to_its_answer(self):
        legacy = {"role": "assistant", "content": f"{ACTION_BLOCK_HEAD}{SUMMARY}]\n\nErledigt."}
        assert answer_of(legacy) == "Erledigt."

    def test_the_agent_view_is_the_shape_the_agent_always_saw(self):
        assert with_tool_data(ASSISTANT) == (
            "[Aktionsergebnis — Verwende diese Daten für Folgeanfragen (IDs, Titel, etc.):\n"
            f"{SUMMARY}]\n\nIch habe zwei Rechnungen gefunden."
        )

    def test_without_data_the_agent_view_is_the_answer(self):
        assert with_tool_data({"role": "assistant", "content": "Hallo"}) == "Hallo"

    def test_only_an_assistant_turn_has_tool_data(self):
        user = {"role": "user", "content": "x", "metadata": {"action_summary": SUMMARY}}
        assert tool_data_of(user) is None
        assert tool_data_of(ASSISTANT) == SUMMARY

    def test_tools_used_keeps_first_call_order_without_repeats(self):
        outcomes = [("mcp.a.x", False), ("mcp.a.x", True), ("internal.b", True)]
        assert tools_used(outcomes) == ["mcp.a.x", "internal.b"]

    def test_turn_header_names_role_and_tools(self):
        assert turn_header(ASSISTANT) == "general; paperless.search_documents, paperless.get_document"
        assert turn_header({"role": "user", "content": "x"}) == ""


def _router_prompt_for(history: list[dict]) -> str:
    from services.agent_router import AgentRouter
    from tests.backend.test_agent_router import SAMPLE_CONFIG

    client = MagicMock()
    client.chat = AsyncMock(return_value=MagicMock(message=MagicMock(content='{"role": "general"}')))
    ollama = MagicMock(client=client)
    router = AgentRouter(SAMPLE_CONFIG)
    with patch("services.agent_router.settings") as mock_settings:
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_model = "test-model"
        mock_settings.agent_ollama_url = None
        mock_settings.agent_router_model = None
        mock_settings.agent_router_url = None
        import asyncio

        asyncio.run(router.classify("Öffne das zweite.", ollama, conversation_history=history))
    return client.chat.call_args.kwargs["messages"][0]["content"]


@pytest.mark.unit
class TestRouterSeesTheThread:
    def test_the_router_sees_the_answer_and_who_gave_it(self):
        prompt = _router_prompt_for([{"role": "user", "content": "Welche Rechnungen?"}, ASSISTANT])
        assert "Assistant [general; paperless.search_documents, paperless.get_document]: " \
               "Ich habe zwei Rechnungen gefunden." in prompt
        assert "Aktionsergebnis" not in prompt
        assert "id=412" not in prompt

    def test_the_router_prompt_carries_the_follow_up_rule(self):
        prompt = _router_prompt_for([ASSISTANT])
        assert "FOLGEFRAGEN" in prompt
