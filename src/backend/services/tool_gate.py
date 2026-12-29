"""The permission check of an internal tool, written once.

Five tools carried ``if settings.auth_enabled and user_permissions is not
None:`` -- an ABSENT list skipped the check. Absent is what a turn without a
person behind it carries (an unrecognised voice, a token that names no user),
so exactly the callers nobody had identified got the admin tools.
"""
from __future__ import annotations

from models.permissions import Permission, has_permission
from utils.config import settings


def lacks(user_permissions: list[str] | None, permission: Permission) -> bool:
    """Whether a turn must be refused for want of ``permission``.

    Auth off: never -- there is no permission model. Auth on: an absent list
    lacks everything, like an empty one.
    """
    if not settings.auth_enabled:
        return False
    return user_permissions is None or not has_permission(user_permissions, permission)


def anonymous_under_auth(user_id: int | None) -> bool:
    """Whether a turn has no user although auth is on. A tool that reads or
    writes "the caller's own" data has nobody to scope to then -- and must
    not fall back to an owner (the write-time fallback is the first user)."""
    return settings.auth_enabled and user_id is None


def refused(result: dict) -> dict:
    """Mark a tool result as a refusal for want of identity or permission.

    The flag is what a caller without a screen reads: a spoken turn answers a
    refused request with a fixed sentence instead of the model's wording
    (`voice_agent_turn`). Only for identity and permission -- a switched-off
    feature or a missing parameter is a plain failure.
    """
    return {**result, "permission_denied": True}
