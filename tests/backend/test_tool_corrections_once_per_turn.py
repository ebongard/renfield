"""The correction lookup of the agent prompt runs once per turn.

`_build_agent_prompt` is called for every step and again in every budget
pass. With a stored correction each build embedded the same message again
(review of the agent architecture, 2026-12-24, finding 8).
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest

from services.agent_service import AgentContext, AgentService
from services.agent_tools import AgentToolRegistry

pytestmark = [pytest.mark.unit, pytest.mark.backend]


def _agent() -> AgentService:
    mcp = MagicMock()
    mcp.get_all_tools.return_value = []
    return AgentService(AgentToolRegistry(mcp_manager=mcp, _init_only=True))


@pytest.fixture
def lookups(monkeypatch):
    """Counts the lookups; `state["fail"]` makes the next ones raise."""
    state = {"calls": 0, "fail": False}

    class _Service:
        def __init__(self, _db):
            pass

        async def find_similar_corrections(self, message, feedback_type, user_id=None):
            state["calls"] += 1
            if state["fail"]:
                raise RuntimeError("embedding server down")
            return [{"x": 1}]

        def format_agent_corrections(self, similar, lang="de"):
            return "KORREKTUR-MARKE"

    @asynccontextmanager
    async def _session():
        yield object()

    monkeypatch.setattr("services.intent_feedback_service.IntentFeedbackService", _Service)
    monkeypatch.setattr("services.database.AsyncSessionLocal", _session)
    return state


@pytest.mark.asyncio
async def test_two_builds_of_one_turn_look_up_once(lookups):
    agent, ctx = _agent(), AgentContext(original_message="Scanne das.")
    first = await agent._build_agent_prompt("Scanne das.", ctx, lang="de")
    second = await agent._build_agent_prompt("Scanne das.", ctx, lang="de")
    assert lookups["calls"] == 1
    assert "KORREKTUR-MARKE" in first and "KORREKTUR-MARKE" in second


@pytest.mark.asyncio
async def test_a_new_turn_looks_up_again(lookups):
    agent = _agent()
    await agent._build_agent_prompt("a", AgentContext(original_message="a"), lang="de")
    await agent._build_agent_prompt("b", AgentContext(original_message="b"), lang="de")
    assert lookups["calls"] == 2


@pytest.mark.asyncio
async def test_a_failed_lookup_is_not_kept_for_the_turn(lookups):
    agent, ctx = _agent(), AgentContext(original_message="Scanne das.")
    lookups["fail"] = True
    assert "KORREKTUR-MARKE" not in await agent._build_agent_prompt("Scanne das.", ctx, lang="de")
    lookups["fail"] = False
    assert "KORREKTUR-MARKE" in await agent._build_agent_prompt("Scanne das.", ctx, lang="de")
    assert lookups["calls"] == 2
