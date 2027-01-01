"""A server that prefixes its tools with their origin (Home Assistant:
``intent__HassTurnOn``) is known to Renfield by the part behind the prefix.

On 2027-01-01 Home Assistant had renamed all 21 tools that way. Nothing in
``prompt_tools`` matched any more, the agent was offered no smart home tool, and
the server counted as healthy.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.mcp_client import (
    MCPManager,
    MCPServerConfig,
    MCPServerState,
    configured_tools_all_unknown,
)


def _raw(*names: str) -> list:
    return [
        SimpleNamespace(name=n, description=f"does {n}", inputSchema={"properties": {}})
        for n in names
    ]


def _install(config: MCPServerConfig, *names: str) -> tuple[MCPManager, MCPServerState]:
    manager = MCPManager()
    state = MCPServerState(config=config, connected=True)
    manager._servers[config.name] = state
    manager._install_discovered_tools(state, _raw(*names))
    return manager, state


def _ha(**extra) -> MCPServerConfig:
    return MCPServerConfig(name="homeassistant", tool_name_prefix_separator="__", **extra)


@pytest.mark.unit
def test_a_prefixed_tool_is_offered_under_its_plain_name():
    _, state = _install(
        _ha(prompt_tools=["HassTurnOn", "GetLiveContext"]),
        "intent__HassTurnOn", "homeassistant__GetLiveContext", "todo__get_items",
    )
    assert sorted(t.namespaced_name for t in state.tools) == [
        "mcp.homeassistant.GetLiveContext", "mcp.homeassistant.HassTurnOn",
    ]


@pytest.mark.unit
def test_without_the_setting_the_server_s_names_stand_as_they_are():
    """Negative control: the same tool list, no separator configured."""
    _, state = _install(
        MCPServerConfig(name="homeassistant", prompt_tools=["HassTurnOn"]),
        "intent__HassTurnOn",
    )
    assert state.tools == []
    assert state.all_discovered_tools[0].original_name == "intent__HassTurnOn"


@pytest.mark.unit
async def test_the_call_goes_out_under_the_server_s_own_name():
    manager, state = _install(_ha(), "intent__HassTurnOn")
    state.session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(
        isError=False, content=[SimpleNamespace(type="text", text="ok")],
    )))
    result = await manager.execute_tool("mcp.homeassistant.HassTurnOn", {"name": "lamp"})
    assert result["success"] is True, result
    assert state.session.call_tool.await_args.args == ("intent__HassTurnOn", {"name": "lamp"})


@pytest.mark.unit
def test_a_tool_the_server_does_not_prefix_keeps_its_name():
    _, state = _install(_ha(), "GetLiveContext")
    info = state.tools[0]
    assert (info.original_name, info.call_name) == ("GetLiveContext", "GetLiveContext")


@pytest.mark.unit
def test_two_tools_that_would_share_a_name_keep_their_full_names():
    _, state = _install(_ha(), "light__Set", "fan__Set", "intent__HassTurnOn")
    assert sorted(t.original_name for t in state.tools) == [
        "HassTurnOn", "fan__Set", "light__Set",
    ]


@pytest.mark.unit
def test_a_plain_tool_is_not_hidden_by_a_prefixed_one_of_the_same_name():
    _, state = _install(_ha(), "Set", "light__Set")
    assert sorted(t.original_name for t in state.tools) == ["Set", "light__Set"]


@pytest.mark.unit
def test_a_hint_is_found_under_the_plain_name():
    _, state = _install(
        _ha(tool_hints={"HassTurnOn": "only for lights"}), "intent__HassTurnOn",
    )
    assert state.tools[0].hint == "only for lights"


@pytest.mark.unit
def test_the_probe_tool_is_found_under_the_plain_name():
    _, state = _install(_ha(), "homeassistant__GetLiveContext")
    assert any(t.original_name == "GetLiveContext" for t in state.all_discovered_tools)


# --- the server counts as impaired when the YAML's names match nothing -------

@pytest.mark.unit
def test_a_filter_that_matches_no_tool_of_the_server_is_an_impairment():
    manager, state = _install(
        MCPServerConfig(name="homeassistant", prompt_tools=["HassTurnOn", "HassTurnOff"]),
        "intent__HassTurnOn", "intent__HassTurnOff",
    )
    assert configured_tools_all_unknown(state) is True
    assert manager._server_health("homeassistant", state, plugin_failed=set()) == (
        "degraded", "tools_unmatched",
    )


@pytest.mark.unit
def test_one_name_that_still_matches_keeps_the_server_healthy():
    manager, state = _install(
        MCPServerConfig(name="srv", prompt_tools=["kept", "dropped_by_the_server"]), "kept",
    )
    assert manager._server_health("srv", state, plugin_failed=set()) == ("healthy", None)


@pytest.mark.unit
def test_a_server_without_a_filter_is_not_judged_by_it():
    manager, state = _install(MCPServerConfig(name="srv"), "anything")
    assert configured_tools_all_unknown(state) is False
    assert manager._server_health("srv", state, plugin_failed=set()) == ("healthy", None)


@pytest.mark.unit
def test_the_alert_names_what_to_check():
    from services.mcp_health_monitor import _alert_reason, _reconnect_cannot_help
    srv = {"name": "homeassistant", "impaired_code": "tools_unmatched"}
    assert "prompt_tools" in _alert_reason(None, srv)
    assert _reconnect_cannot_help(srv) is True


@pytest.mark.unit
def test_the_shipped_configuration_names_the_separator_for_home_assistant():
    from pathlib import Path

    import yaml
    config = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "config" / "mcp_servers.yaml").read_text())
    stanza = next(s for s in config["servers"] if s["name"] == "homeassistant")
    assert stanza["tool_name_prefix_separator"] == "__"
