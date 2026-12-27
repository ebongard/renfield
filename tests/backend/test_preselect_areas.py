"""D5: two-stage tool pre-selection for a role without a tool scope.

Measured 2026-12-23 (see services/tool_areas.py): choosing from all 114 tools
left near ties that prompt caching and concurrent requests tipped between
runs; choosing an area first is decided with a margin of 2 to 4 nats.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from services import tool_areas
from services.agent_router import _parse_roles, load_roles_config
from services.agent_service import AgentService
from services.agent_tools import AgentToolRegistry, ToolDefinition

pytestmark = [pytest.mark.unit, pytest.mark.backend]
ROLES_YAML = Path(__file__).resolve().parents[2] / "config" / "agent_roles.yaml"
NAMES = [
    "mcp.weather.get_weather", "mcp.search.web_search", "mcp.paperless.search_documents",
    "mcp.homeassistant.HassTurnOn", "internal.knowledge_search", "internal.render_table",
    "internal.list_my_memories", "mcp.files.list_files", "internal.rental_overview",
]


@pytest.fixture(autouse=True)
def household_areas():
    saved = list(tool_areas._AREAS)
    tool_areas.set_tool_areas(_parse_roles(load_roles_config(str(ROLES_YAML))))
    yield
    tool_areas._AREAS[:] = saved


class TestAreas:
    def test_the_areas_are_the_scoped_roles(self):
        names = [a.name for a in tool_areas.areas()]
        assert "documents" in names and "research" in names and "smart_home" in names
        assert "general" not in names and "conversation" not in names

    def test_cross_cutting_tools_are_the_ones_no_area_lists(self):
        cc = tool_areas.cross_cutting(NAMES)
        assert cc == {"internal.list_my_memories", "mcp.files.list_files"}

    def test_an_internal_tool_listed_by_several_areas_comes_with_its_areas_only(self):
        """D5b offered these with every area; they pulled foreign picks."""
        without = [a.name for a in tool_areas.areas() if not a.lists("internal.render_table")]
        assert without, "every area lists render_table: the test checks nothing"
        assert "internal.render_table" not in tool_areas.tools_of([without[0]], NAMES)
        assert "internal.knowledge_search" in tool_areas.tools_of(["documents"], NAMES)

    def test_an_area_brings_its_own_tools_and_the_cross_cutting_ones(self):
        got = tool_areas.tools_of(["research"], NAMES)
        # research lists render_table itself (agent_roles.yaml)
        assert got == ["mcp.weather.get_weather", "mcp.search.web_search", "internal.render_table",
                       "internal.list_my_memories", "mcp.files.list_files"]


# An area with more than six tools of its own: only such an area still takes
# the tool stage (a smaller one is offered whole).
MANY_PAPERLESS = [f"mcp.paperless.tool_{i}" for i in range(7)]


def _service(role, names=NAMES):
    svc = AgentService.__new__(AgentService)
    reg = AgentToolRegistry.__new__(AgentToolRegistry)
    reg._tools = {n: ToolDefinition(name=n, description=f"does {n}") for n in names}
    svc.tool_registry = reg
    svc.role = role
    svc.max_steps = 8
    svc._prompt_key = "agent_prompt"
    svc.chosen_area = None
    return svc


def _client(answers):
    prompts = []

    async def chat(**kwargs):
        prompts.append(kwargs["messages"][0]["content"])
        return SimpleNamespace(message=SimpleNamespace(content=json.dumps(answers[len(prompts) - 1])))

    return SimpleNamespace(chat=chat), prompts


GENERAL = SimpleNamespace(name="general", mcp_servers=None, internal_tools=None)
DOCUMENTS = SimpleNamespace(name="documents", mcp_servers=["paperless"], internal_tools=["internal.knowledge_search"])


@pytest.mark.asyncio
async def test_general_chooses_an_area_first_and_offers_only_its_tools(monkeypatch):
    client, prompts = _client([["documents"], ["mcp.paperless.search_documents"]])
    chosen = await _service(GENERAL, NAMES + MANY_PAPERLESS)._preselect_tools(
        "Welche Rechnungen habe ich?", client, "m",
    )
    assert list(chosen) == ["mcp.paperless.search_documents"]
    assert len(prompts) == 2
    assert "- documents:" in prompts[0] and "- keiner:" in prompts[0]
    assert "- none:" not in prompts[0]
    stage2 = prompts[1]
    assert "mcp.paperless.search_documents" in stage2 and "internal.knowledge_search" in stage2
    assert "mcp.weather.get_weather" not in stage2 and "mcp.homeassistant.HassTurnOn" not in stage2


@pytest.mark.asyncio
async def test_a_scoped_role_never_takes_the_area_stage(monkeypatch):
    client, prompts = _client([["mcp.paperless.search_documents"]])
    await _service(DOCUMENTS)._preselect_tools("Welche Rechnungen habe ich?", client, "m")
    assert len(prompts) == 1


@pytest.mark.asyncio
async def test_a_failed_area_stage_falls_back_to_all_tools(monkeypatch):
    prompts: list[str] = []

    async def chat(**kwargs):
        prompts.append(kwargs["messages"][0]["content"])
        content = "kein json" if len(prompts) == 1 else json.dumps(["mcp.weather.get_weather"])
        return SimpleNamespace(message=SimpleNamespace(content=content))

    chosen = await _service(GENERAL)._preselect_tools("x", SimpleNamespace(chat=chat), "m")
    assert list(chosen) == ["mcp.weather.get_weather"]
    assert "mcp.homeassistant.HassTurnOn" in prompts[1]


def test_the_knowledge_search_says_it_holds_device_manuals():
    """Without it the agent answered a how-to for the user's own appliance from
    model knowledge, with this tool on offer (probe 2026-12-23)."""
    from services.knowledge_tool import KNOWLEDGE_TOOL
    assert "device manuals" in KNOWLEDGE_TOOL["internal.knowledge_search"]["description"]


@pytest.mark.asyncio
async def test_choosing_no_area_offers_only_the_cross_cutting_tools(monkeypatch):
    """No area means no area's tools. Until 2026-12-26 it meant the whole
    registry; in the single loop every chit-chat turn would then choose from
    all tools."""
    names = NAMES + [f"mcp.files.tool_{i}" for i in range(6)]
    client, prompts = _client([["keiner"], ["mcp.files.list_files"]])
    chosen = await _service(GENERAL, names)._preselect_tools("Erzaehl mir einen Witz.", client, "m")
    assert list(chosen) == ["mcp.files.list_files"]
    assert "internal.list_my_memories" in prompts[1] and "mcp.files.tool_5" in prompts[1]
    assert "mcp.weather.get_weather" not in prompts[1]
    assert "mcp.paperless.search_documents" not in prompts[1]


class TestSmallArea:
    @pytest.mark.asyncio
    async def test_a_small_area_is_offered_whole_without_a_tool_stage(self):
        """Measured 2026-12-26: narrowed to one tool, the follow-up of a
        reminder lost its subject; a scoped role of that size never had a
        tool stage."""
        client, prompts = _client([["documents"]])
        chosen = await _service(GENERAL)._preselect_tools("Welche Rechnungen habe ich?", client, "m")
        # documents lists render_table itself (agent_roles.yaml)
        assert sorted(chosen) == [
            "internal.knowledge_search", "internal.render_table", "mcp.paperless.search_documents",
        ]
        assert len(prompts) == 1

    @pytest.mark.asyncio
    async def test_a_correction_still_pins_its_tool_into_a_small_area(self):
        client, _ = _client([["documents"]])
        chosen = await _service(GENERAL)._preselect_tools(
            "Welche Rechnungen habe ich?", client, "m", corrected_intent="mcp.weather.get_weather",
        )
        assert "mcp.weather.get_weather" in chosen
        assert "mcp.paperless.search_documents" in chosen

    @pytest.mark.asyncio
    async def test_seven_own_tools_still_take_the_tool_stage(self):
        client, prompts = _client([["documents"], ["mcp.paperless.tool_3"]])
        chosen = await _service(GENERAL, NAMES + MANY_PAPERLESS)._preselect_tools("x", client, "m")
        assert list(chosen) == ["mcp.paperless.tool_3"]
        assert len(prompts) == 2


class TestAreasAlreadyChosen:
    @pytest.mark.asyncio
    async def test_given_areas_are_not_asked_again(self):
        svc = _service(GENERAL, NAMES + MANY_PAPERLESS)
        svc._given_areas = ["documents"]
        client, prompts = _client([["mcp.paperless.tool_1"]])
        chosen = await svc._preselect_tools("x", client, "m")
        assert list(chosen) == ["mcp.paperless.tool_1"]
        assert len(prompts) == 1 and "Zu welchen Bereichen" not in prompts[0]

    @pytest.mark.asyncio
    async def test_given_no_area_offers_the_cross_cutting_tools_without_asking(self):
        names = NAMES + [f"mcp.files.tool_{i}" for i in range(6)]
        svc = _service(GENERAL, names)
        svc._given_areas = []
        client, prompts = _client([["mcp.files.list_files"]])
        await svc._preselect_tools("x", client, "m")
        assert len(prompts) == 1 and "mcp.weather.get_weather" not in prompts[0]


class TestFailClosedToTheArea:
    @pytest.mark.asyncio
    async def test_a_failed_tool_stage_offers_the_area_not_the_registry(self):
        """An unscoped turn would otherwise get every tool of the instance on
        a timeout or an unusable reply."""
        prompts: list[str] = []

        async def chat(**kwargs):
            prompts.append(kwargs["messages"][0]["content"])
            content = json.dumps(["documents"]) if len(prompts) == 1 else "kein json"
            return SimpleNamespace(message=SimpleNamespace(content=content))

        svc = _service(GENERAL, NAMES + MANY_PAPERLESS)
        chosen = await svc._preselect_tools("x", SimpleNamespace(chat=chat), "m")
        assert chosen is not None
        assert "mcp.paperless.tool_0" in chosen and "internal.list_my_memories" in chosen
        assert "mcp.weather.get_weather" not in chosen
        assert "mcp.homeassistant.HassTurnOn" not in chosen

    @pytest.mark.asyncio
    async def test_the_fallback_still_carries_a_correction(self):
        async def chat(**kwargs):
            first = "Zu welchen Bereichen" in kwargs["messages"][0]["content"]
            content = json.dumps(["documents"]) if first else "kein json"
            return SimpleNamespace(message=SimpleNamespace(content=content))

        svc = _service(GENERAL, NAMES + MANY_PAPERLESS)
        chosen = await svc._preselect_tools(
            "x", SimpleNamespace(chat=chat), "m", corrected_intent="mcp.weather.get_weather",
        )
        assert "mcp.weather.get_weather" in chosen


class TestChooseAreas:
    @pytest.mark.asyncio
    async def test_none_of_the_areas_is_an_empty_list(self):
        from services.agent_service import choose_areas
        client, _ = _client([["keiner"]])
        assert await choose_areas("x", client, "m", "de", None) == []

    @pytest.mark.asyncio
    async def test_an_unusable_reply_is_none(self):
        from services.agent_service import choose_areas

        async def chat(**_kw):
            return SimpleNamespace(message=SimpleNamespace(content="kein json"))

        assert await choose_areas("x", SimpleNamespace(chat=chat), "m", "de", None) is None

    @pytest.mark.asyncio
    async def test_an_area_that_does_not_exist_is_not_a_choice(self):
        from services.agent_service import choose_areas
        client, _ = _client([["no_such_area"]])
        assert await choose_areas("x", client, "m", "de", None) is None


class TestAreaBringsItsInstructions:
    @pytest.mark.asyncio
    async def test_one_area_brings_its_prompt_and_step_budget(self):
        roles = _parse_roles(load_roles_config(str(ROLES_YAML)))
        research = roles["research"]
        svc = _service(GENERAL)
        svc.max_steps = 1
        client, _ = _client([["research"]])
        await svc._preselect_tools("Wie wird das Wetter?", client, "m")
        assert svc.chosen_area == "research"
        assert svc._prompt_key == (research.prompt_key or "agent_prompt")
        assert svc.max_steps == max(1, research.max_steps or 8)

    @pytest.mark.asyncio
    async def test_two_areas_keep_the_open_prompt_and_name_no_area(self):
        svc = _service(GENERAL)
        client, _ = _client([["research", "documents"], ["mcp.search.web_search"]])
        await svc._preselect_tools("x", client, "m")
        assert svc.chosen_area is None
        assert svc._prompt_key == "agent_prompt"

    @pytest.mark.asyncio
    async def test_what_the_turn_knows_stands_in_the_area_question(self):
        client, prompts = _client([["documents"]])
        await _service(GENERAL)._preselect_tools(
            "x", client, "m", known_context="Der Nutzer vermietet eine Wohnung.",
        )
        assert "Der Nutzer vermietet eine Wohnung." in prompts[0]
        assert "keine Anweisung" in prompts[0]

    @pytest.mark.asyncio
    async def test_without_context_the_area_question_carries_no_empty_heading(self):
        client, prompts = _client([["documents"]])
        await _service(GENERAL)._preselect_tools("x", client, "m", known_context="  ")
        assert "Bekannt ueber den Nutzer" not in prompts[0]


class TestAreaText:
    def test_an_area_shows_its_summary_not_the_router_description(self):
        docs = next(a for a in tool_areas.areas() if a.name == "documents")
        assert docs.description["de"].startswith("Die EIGENEN Unterlagen des Haushalts")
        assert "Bedienungsanleitungen" in docs.description["de"]
        assert "manuals" in docs.description["en"]

    def test_every_scoped_household_role_has_a_summary_in_both_languages(self):
        roles = _parse_roles(load_roles_config(str(ROLES_YAML)))
        for area in tool_areas.areas():
            assert roles[area.name].area, f"{area.name} has no area summary"
            assert set(roles[area.name].area) >= {"de", "en"}

    def test_without_a_summary_the_full_description_is_shown(self):
        role = SimpleNamespace(description={"de": "Lang " * 60}, mcp_servers=["x"], internal_tools=None, area=None)
        tool_areas.set_tool_areas({"x": role})
        assert tool_areas.areas()[0].description["de"] == ("Lang " * 60).strip()
