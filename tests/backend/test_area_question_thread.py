"""The area question sees which AREA the previous turn ran in.

Before, it carried the tool stage's block: the tools of the previous turn and
a rule about tools. A follow-up without an object was then placed by the
wording of the previous answer (conversation bench 2026-12-28).
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services import agent_service as svc
from services.conversation_thread import TOOLS_USED_KEY
from services.prompt_manager import prompt_manager
from tests.backend import test_preselect_areas as areas

pytestmark = pytest.mark.unit


@pytest.fixture
def household_areas():
    saved = list(areas.tool_areas._AREAS)
    areas.tool_areas.set_tool_areas(areas._parse_roles(areas.load_roles_config(str(areas.ROLES_YAML))))
    yield
    areas.tool_areas._AREAS[:] = saved


def _history(*tools: str) -> list[dict]:
    return [
        {"role": "user", "content": "Wer hat den Preis bekommen?"},
        {"role": "assistant", "content": "Eine Autorin.", "metadata": {TOOLS_USED_KEY: list(tools)}},
    ]


@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_block_names_the_area_of_the_previous_turn(lang, household_areas):
    block = svc._area_thread(_history("mcp.search.web_search"), lang)

    assert "research" in block
    assert "mcp.search.web_search" in block
    assert "documents" not in block


_LIGHT = "mcp.homeassistant.HassTurnOn"


def _ran(metadata: dict) -> list[dict]:
    return [
        {"role": "user", "content": "Mach das Licht an."},
        {"role": "assistant", "content": "Das Licht ist an.",
         "metadata": {TOOLS_USED_KEY: [_LIGHT], **metadata}},
    ]


def test_a_tool_two_areas_list_names_both_when_the_turn_recorded_no_area(household_areas):
    # The control: without a recorded area the block falls back to every
    # area that lists the tool. If this stops naming two, the tests below
    # prove nothing.
    block = svc._area_thread(_ran({}), "de")

    assert "Bereich des vorherigen Zugs: smart_home, routine" in block


@pytest.mark.parametrize("metadata", [
    {"agent_role": "smart_home"},              # chat path
    {"intent": "agent.smart_home"},            # satellite path: no agent_role
])
def test_the_block_names_the_area_the_turn_ran_in(metadata, household_areas):
    block = svc._area_thread(_ran(metadata), "de")

    assert "Bereich des vorherigen Zugs: smart_home\n" in block


@pytest.mark.parametrize("metadata", [
    {"agent_role": "general"},                 # ran without an area
    {"intent": "homeassistant.turn_on"},       # not an agent turn
    {"intent": "agent."},
])
def test_a_recorded_role_that_is_no_area_falls_back_to_the_tools(metadata, household_areas):
    block = svc._area_thread(_ran(metadata), "de")

    assert "Bereich des vorherigen Zugs: smart_home, routine" in block


def test_a_previous_turn_without_tools_has_no_area(household_areas):
    block = svc._area_thread(_history(), "de")

    assert "Bereich des vorherigen Zugs: -" in block


def test_no_previous_exchange_adds_nothing(household_areas):
    assert svc._area_thread(None, "de") == ""
    assert svc._area_thread([{"role": "user", "content": "Hallo"}], "de") == ""


@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_rule_speaks_of_areas_not_of_tools_to_pick(lang):
    text = prompt_manager.get(
        "agent", "tool_area_thread", lang=lang, previous_message="m", previous_answer="a",
        previous_tools="t", previous_areas="research",
    )
    tool_block = prompt_manager.get(
        "agent", "tool_preselect_thread", lang=lang, previous_message="m", previous_answer="a",
        previous_tools="t",
    )

    assert "research" in text
    # The tool stage's instruction to pick tools has no place in a question
    # whose answer is a list of areas.
    instruction = {"de": "waehle die Tools", "en": "pick the tools"}[lang]
    assert instruction in tool_block, "the control phrase left the tool block: the test checks nothing"
    assert instruction not in text


async def test_the_area_question_sends_the_area_block(household_areas):
    sent = []

    async def chat(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(message=SimpleNamespace(content=json.dumps(["research"])))

    client = MagicMock()
    client.chat = chat

    picked = await svc.choose_areas(
        "Was hat sie geschrieben?", client, "m", "de", _history("mcp.search.web_search"),
    )

    assert picked == ["research"]
    prompt = sent[0]["messages"][0]["content"]
    assert "Bereich des vorherigen Zugs: research" in prompt
    assert "waehle die Tools" not in prompt


async def test_the_tool_stage_keeps_its_own_block():
    block = svc._preselect_thread(_history("mcp.search.web_search"), "de")

    assert "waehle die Tools" in block
    assert "Bereich des vorherigen Zugs" not in block
