"""D25: this turn's steps stand next to the question (`AGENT_STEPS_LAST`).

The occasion (2026-12-24): "Öffne das zweite." -- the agent opened document
522, read it, and opened it again, and again, until the loop guard cut the
turn into a summary. The step block stood in the MIDDLE of the prompt, about
6 000 characters before "Was ist der nächste Schritt?". On two recorded
decision points qwen3.6 repeated the call 4 of 4 times; with the block moved
directly before the directive it finished 4 of 4 times. Qwen4 finished either
way.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from services.agent_service import AgentContext, AgentService, AgentStep
from services.agent_tools import AgentToolRegistry
from utils.config import Settings, settings

pytestmark = pytest.mark.unit

_DIRECTIVE = "Was ist der nächste Schritt?"


def _agent() -> AgentService:
    mcp = MagicMock()
    mcp.get_all_tools.return_value = []
    return AgentService(AgentToolRegistry(mcp_manager=mcp, _init_only=True))


def _context(with_steps: bool) -> AgentContext:
    ctx = AgentContext(original_message="Öffne das zweite.")
    if with_steps:
        ctx.steps.append(AgentStep(step_number=1, step_type="tool_call",
                                   tool="mcp.paperless.get_document", parameters={"document_id": 522}))
        ctx.steps.append(AgentStep(step_number=1, step_type="tool_result",
                                   tool="mcp.paperless.get_document", content="BEITRAG-112-80", success=True))
    return ctx


async def _prompt(with_steps: bool = True) -> str:
    return await _agent()._build_agent_prompt("Öffne das zweite.", _context(with_steps), lang="de")


def test_dark_by_default():
    assert Settings.model_fields["agent_steps_last"].default is False


async def test_flag_on_puts_the_steps_directly_before_the_directive(monkeypatch):
    monkeypatch.setattr(settings, "agent_steps_last", True)
    prompt = await _prompt()
    assert prompt.count("BISHERIGE SCHRITTE:") == 1
    steps_at, rules_at, directive_at = (
        prompt.index("BISHERIGE SCHRITTE:"), prompt.index("REGELN:"), prompt.rindex(_DIRECTIVE))
    assert rules_at < steps_at < directive_at
    # nothing but the steps between the header and the directive
    assert "REGELN" not in prompt[steps_at:directive_at]
    assert "BEITRAG-112-80" in prompt[steps_at:directive_at]


async def test_flag_off_keeps_the_steps_in_the_middle(monkeypatch):
    monkeypatch.setattr(settings, "agent_steps_last", False)
    prompt = await _prompt()
    assert prompt.index("BISHERIGE SCHRITTE:") < prompt.index("REGELN:")


async def test_same_content_either_way(monkeypatch):
    monkeypatch.setattr(settings, "agent_steps_last", False)
    off = await _prompt()
    monkeypatch.setattr(settings, "agent_steps_last", True)
    on = await _prompt()
    assert sorted(off.split()) == sorted(on.split())


async def test_the_first_step_is_untouched(monkeypatch):
    monkeypatch.setattr(settings, "agent_steps_last", False)
    off = await _prompt(with_steps=False)
    monkeypatch.setattr(settings, "agent_steps_last", True)
    assert await _prompt(with_steps=False) == off
