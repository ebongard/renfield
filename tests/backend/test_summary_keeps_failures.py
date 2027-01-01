"""D23: the summary keeps the failed calls beside the results (2026-12-24).

Conversation bench, "Zeig mir meine letzten drei Arztrechnungen": Paperless
timed out, the knowledge base answered "0 results", the loop guard ended the
turn in the summary -- which saw only the successes and told the user
"Ich konnte keine Arztrechnungen finden", 5 of 5. The Paperless outage was gone.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from services.agent_service import AgentContext, AgentService, AgentStep
from services.agent_tools import AgentToolRegistry

pytestmark = pytest.mark.unit

_TIMEOUT = '{"error": "Paperless antwortet nicht (Zeitüberschreitung nach 30 s)"}'
_EMPTY = 'No results in knowledge base | Daten: {"results_count": 0}'


def _service() -> AgentService:
    mcp = MagicMock()
    mcp.get_all_tools.return_value = []
    return AgentService(AgentToolRegistry(mcp_manager=mcp, _init_only=True), max_steps=3)


def _ctx(*results: tuple[bool, str]) -> AgentContext:
    ctx = AgentContext(original_message="Zeig mir meine letzten drei Arztrechnungen")
    for n, (ok, text) in enumerate(results, start=1):
        ctx.steps.append(AgentStep(step_number=n, step_type="tool_result", content=text, success=ok))
    return ctx


async def _summary_prompt(ctx: AgentContext) -> tuple[str, AgentStep]:
    seen: list[dict] = []

    async def chat(**kwargs):
        seen.append(kwargs)
        resp = MagicMock()
        resp.message = MagicMock()
        resp.message.content = "Antwort."
        return resp

    client = MagicMock()
    client.chat = chat
    ollama = MagicMock()
    step = await _service()._build_summary_answer(
        ctx, 3, ctx.original_message, ollama, "m", lang="de", agent_client=client, trigger="same_tool",
    )
    return seen[-1]["messages"][-1]["content"], step


async def test_a_failed_source_stays_in_the_summary_beside_an_empty_one():
    prompt, step = await _summary_prompt(_ctx((False, _TIMEOUT), (True, _EMPTY)))
    assert "Zeitüberschreitung" in prompt
    assert "FEHLGESCHLAGEN" in prompt
    assert "0" in prompt and "results_count" in prompt
    assert step.content == "Antwort."


async def test_without_failures_the_prompt_is_the_old_one():
    prompt, _ = await _summary_prompt(_ctx((True, _EMPTY)))
    assert "FEHLGESCHLAGEN" not in prompt
    assert "Folgende Tool-Ergebnisse wurden gesammelt" in prompt


async def test_only_failures_still_take_the_honest_failure_prompt():
    prompt, step = await _summary_prompt(_ctx((False, _TIMEOUT)))
    assert "Alle Werkzeugaufrufe sind fehlgeschlagen" in prompt
    assert step.data == {"incomplete": True}
