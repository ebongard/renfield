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


def _service(role):
    svc = AgentService.__new__(AgentService)
    reg = AgentToolRegistry.__new__(AgentToolRegistry)
    reg._tools = {n: ToolDefinition(name=n, description=f"does {n}") for n in NAMES}
    svc.tool_registry = reg
    svc.role = role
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
async def test_flag_on_general_chooses_an_area_first_and_offers_only_its_tools(monkeypatch):
    import services.agent_service as mod
    monkeypatch.setattr(mod.settings, "agent_preselect_areas", True)
    client, prompts = _client([["documents"], ["mcp.paperless.search_documents"]])
    chosen = await _service(GENERAL)._preselect_tools("Welche Rechnungen habe ich?", client, "m")
    assert list(chosen) == ["mcp.paperless.search_documents"]
    assert len(prompts) == 2
    assert "- documents:" in prompts[0] and "- keiner:" in prompts[0]
    assert "- none:" not in prompts[0]
    stage2 = prompts[1]
    assert "mcp.paperless.search_documents" in stage2 and "internal.knowledge_search" in stage2
    assert "mcp.weather.get_weather" not in stage2 and "mcp.homeassistant.HassTurnOn" not in stage2


@pytest.mark.asyncio
async def test_flag_off_is_the_one_stage_path(monkeypatch):
    import services.agent_service as mod
    monkeypatch.setattr(mod.settings, "agent_preselect_areas", False)
    client, prompts = _client([["mcp.paperless.search_documents"]])
    await _service(GENERAL)._preselect_tools("Welche Rechnungen habe ich?", client, "m")
    assert len(prompts) == 1 and "mcp.weather.get_weather" in prompts[0]


@pytest.mark.asyncio
async def test_a_scoped_role_never_takes_the_area_stage(monkeypatch):
    import services.agent_service as mod
    monkeypatch.setattr(mod.settings, "agent_preselect_areas", True)
    client, prompts = _client([["mcp.paperless.search_documents"]])
    await _service(DOCUMENTS)._preselect_tools("Welche Rechnungen habe ich?", client, "m")
    assert len(prompts) == 1


@pytest.mark.asyncio
async def test_a_failed_area_stage_falls_back_to_all_tools(monkeypatch):
    import services.agent_service as mod
    monkeypatch.setattr(mod.settings, "agent_preselect_areas", True)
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
async def test_choosing_no_area_chooses_from_all_tools(monkeypatch):
    import services.agent_service as mod
    monkeypatch.setattr(mod.settings, "agent_preselect_areas", True)
    client, prompts = _client([["keiner"], ["mcp.weather.get_weather"]])
    await _service(GENERAL)._preselect_tools("Wie entkalke ich die Kaffeemaschine?", client, "m")
    assert len(prompts) == 2
    for name in NAMES:
        assert name in prompts[1]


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
