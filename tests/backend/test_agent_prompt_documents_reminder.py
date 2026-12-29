"""The documents agent repeats the both-sources rule right before the step directive.

Measured 2026-12-22 against a captured real prompt (``AGENT_PROMPT_DUMP_DIR``, one
household session): with about 16 000 characters of conversation and memory context
between the REGELN and the end, qwen3.6 searched only Paperless in 62 of 62 replays,
although the rule "ALWAYS search BOTH sources" stood in the REGELN. Extra wording at
the rule or in the conversation block changed nothing (0/30). The same rule placed
directly before the step directive: 16 of 16 replays called internal.knowledge_search
AND mcp.paperless.search_documents. Position, not wording, decided.

Held here: in de and en the documents prompt ends with that reminder immediately before
``{step_directive}``, and the reminder names both tools exactly like the rule in the
REGELN, so the two cannot drift apart. A unit test proves the text is in the prompt,
not that the model follows it — that is ``bin/measure-agent-step.py``.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

AGENT_YAML = Path(__file__).resolve().parents[2] / "src" / "backend" / "prompts" / "agent.yaml"

_REMINDER = {
    "de": "ERINNERUNG: ",
    "en": "REMINDER: ",
}
_RULE = {
    "de": "- Bei INHALTLICHEN Dokumenten-Suchen",
    "en": "- For CONTENT document searches",
}


def _documents_prompt(lang: str) -> str:
    return yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))[lang]["agent_prompt_documents"]


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
def test_reminder_is_the_block_right_before_the_step_directive(lang: str) -> None:
    prompt = _documents_prompt(lang)
    head, sep, _ = prompt.rpartition("{step_directive}")
    assert sep, "documents prompt lost its step directive"
    last_block = head.rstrip("\n").rsplit("\n\n", 1)[-1]
    assert last_block.startswith(_REMINDER[lang]), last_block[:80]
    assert "internal.knowledge_search" in last_block
    assert "mcp.paperless.search_documents" in last_block


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
def test_reminder_repeats_the_rule_word_for_word(lang: str) -> None:
    prompt = _documents_prompt(lang)
    rule_line = next((line for line in prompt.splitlines() if line.startswith(_RULE[lang])), None)
    assert rule_line, "the both-sources rule left the REGELN"
    rule = rule_line.removeprefix("- ")
    reminder_line = next((line for line in prompt.splitlines() if line.startswith(_REMINDER[lang])), None)
    assert reminder_line, "the reminder left the prompt"
    assert reminder_line == f"{_REMINDER[lang]}{rule}."
