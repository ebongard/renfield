"""A reply that needed a repair stage says which one.

The agent step is bound to a schema, so the stages behind the direct parse
should be idle. The conversation bench counts this line before a stage is
removed (review of the agent architecture, stage 1).
"""
from __future__ import annotations

import pytest

from services import agent_service
from services.agent_service import _parse_agent_json

pytestmark = [pytest.mark.unit, pytest.mark.backend]


@pytest.fixture
def stages(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(agent_service.logger, "info", lambda _msg, *a: seen.extend(str(x) for x in a))
    return seen


def test_clean_json_names_no_stage(stages):
    assert _parse_agent_json('{"action": "final_answer"}') == {"action": "final_answer"}
    assert stages == []


@pytest.mark.parametrize(("raw", "stage"), [
    ('```json\n{"action": "x"}\n```', "code_block"),
    ('Gern: {"action": "x"} fertig', "balanced_braces"),
    ('{"action": "x", "answer": "a\nb"}', "control_chars"),
])
def test_a_repaired_reply_names_its_stage(stages, raw, stage):
    assert _parse_agent_json(raw)["action"] == "x"
    assert stages == [stage]


def test_an_unreadable_reply_names_no_stage(stages):
    assert _parse_agent_json("kein json") is None
    assert stages == []
