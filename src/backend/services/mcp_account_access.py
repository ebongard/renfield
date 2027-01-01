"""Who may use which account of a multi-account MCP server.

A server such as ``email`` serves several mailboxes through one connection. A
permission covers the whole server, so it cannot say that one mailbox is personal
and another belongs to a group. The ``account_access`` stanza in
``mcp_servers.yaml`` names the readers of each account:

    account_access:
      argument: account          # tool argument that names the account
      list_tool: list_accounts   # its result is reduced to the readable accounts
      readers:
        personal: [anna]
        info: [anna, ben]

Admins may use every account. Everybody else needs to be listed, and everything
unclear is refused: no identified user, no list, an unknown account. This applies
on top of the server's permissions, never instead of them.
"""

import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from loguru import logger

from utils.config import settings
from utils.log_safety import error_text_without_content

#: Same text for a foreign and an unknown account: the answer must not reveal
#: which accounts exist.
DENIED = "Permission denied: no access to this account"


@dataclass(frozen=True)
class AccountAccess:
    argument: str
    list_tool: str | None = None
    readers: dict[str, frozenset[str]] = field(default_factory=dict)


def parse_account_access(raw: Any) -> AccountAccess | None:
    """Parse the stanza. Absent => None (not restricted).

    Raises on a malformed stanza, which drops the server: starting it without
    the restriction somebody asked for would open every account.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"argument", "list_tool", "readers"}:
        raise ValueError("account_access: expected argument, list_tool and readers")
    argument, list_tool, readers = raw.get("argument"), raw.get("list_tool"), raw.get("readers") or {}
    if not isinstance(argument, str) or not argument:
        raise ValueError("account_access.argument must name a tool argument")
    if list_tool is not None and not isinstance(list_tool, str):
        raise ValueError("account_access.list_tool must be a tool name")
    if not isinstance(readers, dict):
        raise ValueError("account_access.readers must map an account to a list of usernames")
    for account, names in readers.items():
        if not isinstance(account, str) or not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError("account_access.readers must map an account to a list of usernames")
    return AccountAccess(argument, list_tool, {a: frozenset(n) for a, n in readers.items()})


async def _username(user_id: int) -> str | None:
    from sqlalchemy import select

    from models.database import User
    from services.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        return (
            await db.execute(select(User.username).where(User.id == user_id, User.is_active.is_(True)))
        ).scalar_one_or_none()


async def readable_accounts(
    access: AccountAccess, user_permissions: list[str] | None, user_id: int | None
) -> frozenset[str] | None:
    """The accounts this caller may use; None = all of them."""
    from models.permissions import Permission, has_permission

    if not settings.auth_enabled:
        return None
    if user_id is None:
        return frozenset()
    if has_permission(user_permissions or [], Permission.ADMIN):
        return None
    try:
        username = await _username(user_id)
    except Exception as e:
        logger.error(f"account_access: user lookup failed, denying: {error_text_without_content(e)}")
        return frozenset()
    return frozenset(a for a, names in access.readers.items() if username in names)


def is_allowed(access: AccountAccess, readable: frozenset[str] | None, tool: str, arguments: dict) -> bool:
    if readable is None:
        return True
    if tool == access.list_tool:
        return bool(readable)
    account = arguments.get(access.argument)
    return isinstance(account, str) and account in readable


def filter_account_list(readable: frozenset[str], result: Any) -> Any:
    """Reduce a ``{"accounts": [{"name": ...}]}`` result to the readable accounts.

    A result of any other shape is replaced, not passed on: it could name accounts.
    """
    accounts: list[dict] = []
    try:
        if getattr(result, "isError", False):
            raise ValueError("tool error")
        for item in result.content:
            accounts += [a for a in json.loads(item.text)["accounts"] if a["name"] in readable]
        text, is_error = json.dumps({"accounts": accounts}, ensure_ascii=False), False
    except (ValueError, KeyError, TypeError, AttributeError):
        text, is_error = "Account list not available", True
    return SimpleNamespace(isError=is_error, content=[SimpleNamespace(type="text", text=text)])
