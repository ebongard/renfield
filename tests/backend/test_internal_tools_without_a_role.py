"""An internal tool that no role lists is a known, short set.

A new `internal.*` tool is two steps: the definition, and its name in a
role's `internal_tools` (agent_roles.yaml). Skipping the second made the agent
report "no tool available" at least three times. This test names the core
tools that are MEANT to stand outside every role; a new tool that lands in
the set by omission fails it (review of the agent architecture, 2026-12-24).
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from services import tool_areas
from services.agent_router import _parse_roles, load_roles_config
from services.agent_tools import AgentToolRegistry

pytestmark = [pytest.mark.unit, pytest.mark.backend]
ROLES_YAML = Path(__file__).resolve().parents[2] / "config" / "agent_roles.yaml"

# Reachable from a turn that chose no single area. Add a name here only on
# purpose; a tool that belongs to an area goes into that role instead.
MEANT_TO_HAVE_NO_ROLE = {
    "internal.list_my_memories",        # what the assistant knows about me
    "internal.find_contact",            # contacts
    "internal.scan_document_contacts",  # contacts
    "internal.paperless_commit_upload",     # second step of a chat upload
    "internal.simba_commit_upload",         # second step of a chat upload
    "internal.forward_attachment_to_simba",  # only where Simba is connected
}


@pytest.fixture
def shipped_areas():
    saved = list(tool_areas._AREAS)
    tool_areas.set_tool_areas(_parse_roles(load_roles_config(str(ROLES_YAML))))
    yield
    tool_areas._AREAS[:] = saved


@pytest.fixture
def every_core_tool(monkeypatch):
    """The core registry with every optional feature switched on."""
    from utils.config import settings

    monkeypatch.setattr(settings, "contact_points_enabled", True)
    monkeypatch.setattr("services.telephony_outbound.enabled", lambda: True)
    monkeypatch.setattr("services.telephony_call_list.enabled", lambda: True)
    mcp = MagicMock()
    mcp.get_all_tools.return_value = []
    registry = AgentToolRegistry(mcp_manager=mcp, _init_only=True)
    registry._register_internal_tools(None, simba_available=True)
    return list(registry._tools)


def test_the_core_tools_without_a_role_are_the_known_set(shipped_areas, every_core_tool):
    assert len(every_core_tool) > len(MEANT_TO_HAVE_NO_ROLE), "the registry is empty: the test checks nothing"
    unlisted = set(tool_areas.internal_tools_without_a_role(every_core_tool))
    assert unlisted == MEANT_TO_HAVE_NO_ROLE, (
        "an internal tool is listed by no role in config/agent_roles.yaml -- add it to its role's "
        f"`internal_tools`, or to MEANT_TO_HAVE_NO_ROLE on purpose: {sorted(unlisted ^ MEANT_TO_HAVE_NO_ROLE)}"
    )


def test_only_internal_tools_are_reported(shipped_areas):
    names = ["mcp.files.list_files", "internal.list_my_memories", "internal.knowledge_search"]
    assert tool_areas.internal_tools_without_a_role(names) == ["internal.list_my_memories"]


@pytest.mark.asyncio
async def test_the_start_up_report_names_them_and_never_raises(shipped_areas, monkeypatch):
    from api import lifecycle

    lines: list[str] = []
    monkeypatch.setattr(lifecycle.logger, "warning", lambda msg, *a: lines.append(str(msg).format(*a) if a else str(msg)))

    class _Registry:
        def get_tool_names(self):
            return ["internal.list_my_memories", "internal.knowledge_search"]

    async def create(**_kw):
        return _Registry()

    monkeypatch.setattr("services.agent_tools.AgentToolRegistry.create", create)
    await lifecycle._report_internal_tools_without_a_role(None)
    assert len(lines) == 1 and "internal.list_my_memories" in lines[0]
    assert "internal.knowledge_search" not in lines[0]

    async def broken(**_kw):
        raise RuntimeError("registry down")

    monkeypatch.setattr("services.agent_tools.AgentToolRegistry.create", broken)
    await lifecycle._report_internal_tools_without_a_role(None)
    assert len(lines) == 2 and "RuntimeError" in lines[1]
