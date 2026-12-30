"""A correction made in the chat reaches the agent in a LATER chat.

The chat menu stores a correction under the type "intent"; the agent read the
type "agent_tool" alone, which nothing writes. So "correct & re-answer" worked
on the spot and the stored correction never came back (conversation bench
2026-12-29: 10 of 10 later turns kept the corrected-away tool on both models).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from models.database import EMBEDDING_DIMENSION, IntentCorrection
from services import agent_service as svc
from services.agent_service import AgentContext
from services.intent_feedback_service import (
    TOOL_CORRECTION_TYPES,
    IntentFeedbackService,
    corrected_choice,
)
from tests.backend import test_agent_steps_last as steps

_VEC = [0.01] * EMBEDDING_DIMENSION


def _stored(corrected: str, original: str = "agent.general", text: str = "Was steht an?") -> dict:
    return {"message_text": text, "original_value": original, "corrected_value": corrected}


# --- what a stored value names ------------------------------------------------

@pytest.mark.unit
def test_an_mcp_value_names_its_server_not_the_stand_in_tool():
    # The menu submits the server's first tool for the whole server.
    assert corrected_choice("mcp.scanner.list_scanners") == "ein Werkzeug von mcp.scanner"
    assert corrected_choice("mcp.scanner.list_scanners", "en") == "a tool of mcp.scanner"


@pytest.mark.unit
def test_an_internal_tool_is_named_as_it_is():
    assert corrected_choice("internal.knowledge_search") == "internal.knowledge_search"


@pytest.mark.unit
@pytest.mark.parametrize("value", ["knowledge.ask", "general.conversation"])
def test_the_fixed_menu_entries_are_put_in_words(value):
    words = corrected_choice(value)

    assert value not in words
    assert words


@pytest.mark.unit
def test_the_prompt_line_leaves_out_a_role_as_the_wrong_choice():
    line = IntentFeedbackService(None).format_agent_corrections(
        [_stored("mcp.calendar.list_calendars", original="agent.media")],
    )

    assert "mcp.calendar" in line
    assert "agent.media" not in line


@pytest.mark.unit
def test_the_prompt_line_keeps_a_tool_as_the_wrong_choice():
    line = IntentFeedbackService(None).format_agent_corrections(
        [_stored("mcp.calendar.list_calendars", original="mcp.jellyfin.get_next_up")],
    )

    assert "statt mcp.jellyfin.get_next_up" in line


# --- the lookup reads what the chat stores -------------------------------------

async def _row(db_session, feedback_type: str, text: str) -> IntentCorrection:
    row = IntentCorrection(
        message_text=text, feedback_type=feedback_type, original_value="agent.general",
        corrected_value="mcp.calendar.list_calendars", embedding=_VEC, user_id=None,
    )
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)
    return row


@pytest.mark.database
async def test_the_agent_lookup_finds_a_correction_stored_by_the_chat(db_session, monkeypatch):
    from utils.config import settings

    monkeypatch.setattr(settings, "auth_enabled", False)
    IntentFeedbackService._count_cache.clear()
    from_chat = await _row(db_session, "intent", "aus dem Chat")
    service = IntentFeedbackService(db_session)

    with patch.object(service, "_get_embedding", AsyncMock(return_value=_VEC)):
        found = await service.find_similar_corrections("Frage", feedback_type=TOOL_CORRECTION_TYPES)
        # The control: the type the agent used to read alone misses that row,
        # which is the gap this test exists for.
        IntentFeedbackService._count_cache.clear()
        old = await service.find_similar_corrections("Frage", feedback_type="agent_tool")

    assert [c["id"] for c in found] == [from_chat.id]
    assert old == []


@pytest.mark.database
async def test_a_complexity_correction_is_no_tool_correction(db_session, monkeypatch):
    from utils.config import settings

    monkeypatch.setattr(settings, "auth_enabled", False)
    IntentFeedbackService._count_cache.clear()
    await _row(db_session, "complexity", "andere Art")
    service = IntentFeedbackService(db_session)

    with patch.object(service, "_get_embedding", AsyncMock(return_value=_VEC)):
        found = await service.find_similar_corrections("Frage", feedback_type=TOOL_CORRECTION_TYPES)

    assert found == []


# --- the agent --------------------------------------------------------------------

@pytest.mark.unit
async def test_the_agent_prompt_names_the_handed_corrections_without_a_lookup():
    agent = steps._agent()
    agent.knows_corrections([_stored("mcp.calendar.list_calendars")])

    with patch(
        "services.intent_feedback_service.IntentFeedbackService.find_similar_corrections",
        AsyncMock(side_effect=AssertionError("looked up again")),
    ):
        prompt = await agent._build_agent_prompt(
            "Was steht an?", AgentContext(original_message="Was steht an?"), lang="de",
        )

    assert "ein Werkzeug von mcp.calendar" in prompt


@pytest.mark.unit
async def test_no_handed_correction_adds_no_block():
    agent = steps._agent()
    agent.knows_corrections([])

    prompt = await agent._build_agent_prompt(
        "Was steht an?", AgentContext(original_message="Was steht an?"), lang="de",
    )

    assert "TOOL-KORREKTUREN" not in prompt


# --- the tools a correction names reach a turn in another area ---------------------

def _registry(*names: str):
    return SimpleNamespace(_tools={n: object() for n in names})


@pytest.mark.unit
async def test_the_tools_come_from_the_unscoped_registry_through_the_turns_filter():
    whole = _registry("mcp.calendar.list_events", "mcp.calendar.create_event", "mcp.jellyfin.search")
    role, open_role = SimpleNamespace(name="media"), SimpleNamespace(
        mcp_servers=None, federation=None, internal_tools=None,
    )
    hooks = AsyncMock(return_value=[])

    with patch("services.agent_service.AgentToolRegistry.create", AsyncMock(return_value=whole)), \
            patch("utils.hooks.run_hooks", hooks):
        tools = await svc.tools_a_stored_correction_names(
            [_stored("mcp.calendar.list_calendars")], role, open_role, object(), "Was steht an?",
        )

    # The menu's stand-in tool means the server: all of its tools, no other.
    assert sorted(tools) == ["mcp.calendar.create_event", "mcp.calendar.list_events"]
    # The filter of the role the turn RUNS as, not of the unscoped one.
    assert hooks.await_args.kwargs["role"] is role
    assert hooks.await_args.kwargs["registry"] is whole


@pytest.mark.unit
async def test_a_tool_the_filter_removed_is_not_handed_over():
    whole = _registry("mcp.calendar.list_events")

    async def remove(_name, registry, **_kw):
        registry._tools.clear()

    with patch("services.agent_service.AgentToolRegistry.create", AsyncMock(return_value=whole)), \
            patch("utils.hooks.run_hooks", remove):
        tools = await svc.tools_a_stored_correction_names(
            [_stored("mcp.calendar.list_calendars")], SimpleNamespace(name="media"),
            SimpleNamespace(mcp_servers=None, federation=None, internal_tools=None), object(), "m",
        )

    assert tools == {}


@pytest.mark.unit
async def test_no_correction_builds_no_registry():
    create = AsyncMock(side_effect=AssertionError("built a registry"))

    with patch("services.agent_service.AgentToolRegistry.create", create):
        assert await svc.tools_a_stored_correction_names([], object(), object(), object(), "m") == {}


@pytest.mark.unit
def test_handed_tools_are_kept_per_agent():
    first, second = steps._agent(), steps._agent()
    first.knows_corrections([_stored("mcp.calendar.list_calendars")], {"mcp.calendar.list_events": object()})

    assert list(first._corrected_tools) == ["mcp.calendar.list_events"]
    assert second._corrected_tools == {}


@pytest.mark.unit
def test_a_stored_correction_brings_its_tools_into_the_turns_registry():
    agent = steps._agent()
    agent.tool_registry._tools = {"mcp.jellyfin.search": "own"}
    agent.knows_corrections(
        [_stored("mcp.calendar.list_calendars")],
        {"mcp.calendar.list_events": "beyond", "mcp.jellyfin.search": "other"},
    )

    assert agent._correction_for_turn(None) == "mcp.calendar.list_calendars"
    # Added from beyond the area; a tool the turn already holds keeps its own definition.
    assert agent.tool_registry._tools == {"mcp.jellyfin.search": "own", "mcp.calendar.list_events": "beyond"}
    # The tool stage pins the whole server from the registry it now finds them in.
    assert svc._tools_pinned_by_correction("mcp.calendar.list_calendars", agent.tool_registry._tools) == [
        "mcp.calendar.list_events",
    ]


@pytest.mark.unit
def test_an_explicit_correction_of_this_message_wins():
    agent = steps._agent()
    agent.tool_registry._tools = {}
    agent.knows_corrections([_stored("mcp.calendar.list_calendars")], {"mcp.calendar.list_events": "beyond"})

    assert agent._correction_for_turn("mcp.scanner.scan") == "mcp.scanner.scan"
    assert agent.tool_registry._tools == {}


@pytest.mark.unit
def test_without_a_stored_correction_nothing_changes():
    agent = steps._agent()
    agent.tool_registry._tools = {"a": 1}

    assert agent._correction_for_turn(None) is None
    assert agent.tool_registry._tools == {"a": 1}
