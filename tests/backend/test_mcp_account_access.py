"""Per-account readers on a multi-account MCP server. All names are invented."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services import mcp_account_access as access_mod
from services.mcp_account_access import DENIED, parse_account_access
from services.mcp_client import MCPManager, MCPServerConfig, MCPServerState, MCPToolInfo

STANZA = {
    "argument": "account",
    "list_tool": "list_accounts",
    "readers": {"anna": ["anna"], "info": ["anna", "ben"], "nobody": []},
}
USERS = {1: "root", 2: "anna", 3: "ben", 4: "carl"}
MEMBER = ["mcp.*"]  # a household role may hold mcp.* without being admin
ADMIN = ["admin", "mcp.*"]


def _result(payload, error=False):
    return SimpleNamespace(isError=error, content=[SimpleNamespace(type="text", text=json.dumps(payload))])


@pytest.fixture
def mail(monkeypatch):
    monkeypatch.setattr("utils.config.settings.auth_enabled", True)

    async def username(user_id):
        return USERS.get(user_id)

    monkeypatch.setattr(access_mod, "_username", username)
    manager, session = MCPManager(), AsyncMock()
    session.call_tool = AsyncMock(return_value=_result({"count": 0}))
    for name in ("read_email", "list_accounts"):
        manager._tool_index[f"mcp.email.{name}"] = MCPToolInfo("email", name, f"mcp.email.{name}", name)
    manager._servers["email"] = MCPServerState(
        config=MCPServerConfig(name="email", streaming=True, account_access=parse_account_access(STANZA)),
        connected=True, session=session,
    )
    return SimpleNamespace(manager=manager, session=session)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("user_id,permissions,account,allowed", [
    (2, MEMBER, "anna", True),
    (2, MEMBER, "info", True),
    (3, MEMBER, "info", True),
    (3, MEMBER, "anna", False),
    (4, MEMBER, "info", False),
    (2, MEMBER, "nobody", False),
    (2, MEMBER, "unknown", False),
    (2, MEMBER, None, False),
    (2, MEMBER, ["anna"], False),
    (99, MEMBER, "info", False),      # deleted or inactive
    (None, None, "info", False),      # unidentified caller
    (None, ADMIN, "info", False),
    (1, ADMIN, "anna", True),
    (1, ADMIN, "unknown", True),      # the server answers for itself
])
async def test_who_may_read(mail, user_id, permissions, account, allowed):
    args = {} if account is None else {"account": account}
    result = await mail.manager.execute_tool("mcp.email.read_email", args, permissions, user_id)
    assert result["success"] is allowed
    assert mail.session.call_tool.await_count == (1 if allowed else 0)
    if not allowed:
        assert result["message"] == DENIED and result["permission_denied"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_readers_do_not_replace_the_permission(mail):
    result = await mail.manager.execute_tool("mcp.email.read_email", {"account": "anna"}, [], 2)
    assert not result["success"] and "mcp.email" in result["message"]
    mail.session.call_tool.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_streaming_does_not_bypass_the_check(mail):
    call = mail.manager.execute_tool_streaming("mcp.email.read_email", {"account": "anna"}, MEMBER, 3)
    assert [r["message"] async for r in call] == [DENIED]
    mail.session.call_tool.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("user_id,permissions,names", [
    (1, ADMIN, ["anna", "info", "nobody"]), (2, MEMBER, ["anna", "info"]), (3, MEMBER, ["info"]),
])
async def test_account_list_shows_only_readable_accounts(mail, user_id, permissions, names):
    mail.session.call_tool.return_value = _result({"accounts": [{"name": n} for n in ("anna", "info", "nobody")]})
    result = await mail.manager.execute_tool("mcp.email.list_accounts", {}, permissions, user_id)
    assert [a["name"] for a in json.loads(result["message"])["accounts"]] == names
    assert [a["name"] for a in json.loads(result["data"][0]["text"])["accounts"]] == names


@pytest.mark.unit
@pytest.mark.asyncio
async def test_account_list_is_refused_without_any_account(mail):
    assert (await mail.manager.execute_tool("mcp.email.list_accounts", {}, MEMBER, 4))["message"] == DENIED


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    _result({"error": "Available: ['anna']"}), _result(["anna"]), _result({"accounts": [{"name": "anna"}]}, error=True),
])
async def test_unexpected_account_list_is_not_passed_on(mail, answer):
    mail.session.call_tool.return_value = answer
    result = await mail.manager.execute_tool("mcp.email.list_accounts", {}, MEMBER, 3)
    assert not result["success"] and "anna" not in json.dumps(result)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_failed_user_lookup_denies(mail, monkeypatch):
    monkeypatch.setattr(access_mod, "_username", AsyncMock(side_effect=RuntimeError("db down")))
    assert (await mail.manager.execute_tool("mcp.email.read_email", {"account": "anna"}, MEMBER, 2))["message"] == DENIED


@pytest.mark.unit
@pytest.mark.asyncio
async def test_auth_disabled_keeps_single_user_mode(mail, monkeypatch):
    monkeypatch.setattr("utils.config.settings.auth_enabled", False)
    assert (await mail.manager.execute_tool("mcp.email.read_email", {"account": "anna"}))["success"]


@pytest.mark.unit
@pytest.mark.parametrize("raw", [
    [], "anna", {}, {"argument": ""}, {"argument": "account", "reader": {}},
    {"argument": "account", "readers": ["anna"]}, {"argument": "account", "readers": {"info": "anna"}},
    {"argument": "account", "readers": {"info": [1]}},
])
def test_malformed_stanza_drops_the_server(raw, tmp_path):
    with pytest.raises(ValueError):
        parse_account_access(raw)
    config = tmp_path / "mcp.yaml"
    config.write_text(json.dumps({"servers": [{"name": "email", "url": "http://x", "account_access": raw}]}))
    manager = MCPManager()
    manager.load_config(str(config))
    assert "email" not in manager._servers


@pytest.mark.unit
def test_stanza_is_loaded_and_optional(tmp_path):
    config = tmp_path / "mcp.yaml"
    config.write_text(json.dumps({"servers": [
        {"name": "email", "url": "http://x", "account_access": STANZA}, {"name": "weather", "url": "http://x"}]}))
    manager = MCPManager()
    manager.load_config(str(config))
    assert manager._servers["email"].config.account_access.readers["info"] == {"anna", "ben"}
    assert manager._servers["weather"].config.account_access is None
