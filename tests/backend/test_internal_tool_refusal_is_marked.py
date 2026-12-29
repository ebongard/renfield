"""An internal tool that refuses for want of identity or permission says so
in a field, not only in its sentence.

A spoken turn reads the field: a refused request is answered with one fixed
sentence instead of the model's wording (`voice_agent_turn`). Until
2026-12-27 only the MCP gate and the ha_glue tools set it; the tools below
returned a plain failure, and the spoken path could not tell a refusal from
an outage.
"""
from __future__ import annotations

import pytest

from services import telephony_call_list, tool_gate
from services.document_dedupe_tool import find_duplicate_documents
from services.kb_maintenance_tool import refile_to_paperless, reindex_documents
from services.paperless_reextract_tool import reextract_paperless_metadata
from services.system_health_tool import system_health

pytestmark = [pytest.mark.unit, pytest.mark.backend]


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(tool_gate.settings, "auth_enabled", True)


def test_the_mark_keeps_the_result_and_adds_the_field():
    plain = {"success": False, "message": "x"}
    assert tool_gate.refused(plain) == {"success": False, "message": "x", "permission_denied": True}
    assert "permission_denied" not in plain


@pytest.mark.parametrize("tool", [
    reindex_documents, refile_to_paperless, reextract_paperless_metadata, system_health,
])
async def test_a_turn_without_the_permission_is_refused_and_marked(auth_on, tool):
    result = await tool({}, user_permissions=[])

    assert result["success"] is False
    assert result["permission_denied"] is True


async def test_a_turn_without_a_user_is_refused_and_marked(auth_on, monkeypatch):
    monkeypatch.setattr(tool_gate.settings, "document_dedupe_enabled", True)

    result = await find_duplicate_documents({}, user_id=None)

    assert result["success"] is False
    assert result["permission_denied"] is True


class TestCallList:
    async def test_an_unidentified_turn_is_refused_and_marked(self, auth_on, monkeypatch):
        monkeypatch.setattr(telephony_call_list, "enabled", lambda: True)

        result = await telephony_call_list.list_calls({}, user_id=None, user_permissions=None)

        assert result["success"] is False
        assert result["permission_denied"] is True

    async def test_negative_control_a_switched_off_call_list_is_no_refusal(self, auth_on, monkeypatch):
        """Not a matter of who asks: the feature is off for everybody."""
        monkeypatch.setattr(telephony_call_list, "enabled", lambda: False)

        result = await telephony_call_list.list_calls({}, user_id=None, user_permissions=None)

        assert result["success"] is False
        assert "permission_denied" not in result
