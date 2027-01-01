"""The documents agent repeats the both-sources rule right before the step directive.

Measured 2026-12-22 against a captured real prompt (``AGENT_PROMPT_DUMP_DIR``, one
household session): with about 16 000 characters of conversation and memory context
between the REGELN and the end, qwen3.6 searched only Paperless in 62 of 62 replays,
although the rule "ALWAYS search BOTH sources" stood in the REGELN. Extra wording at
the rule or in the conversation block changed nothing (0/30). The same rule placed
directly before the step directive: 16 of 16 replays called internal.knowledge_search
AND mcp.paperless.search_documents. Position, not wording, decided.

The reminder alone pushed the period rule out: "… für 2025" got both tools but "2025"
in the query text instead of a date filter (0/5, before 5/5). So the reminder carries
the period rule too (a period is the DOCUMENT date: date_from/date_to in both tools).

Held here: in de and en the documents prompt ends with that reminder immediately before
``{step_directive}``, and the reminder repeats both rules exactly as they stand in the
REGELN, so they cannot drift apart. A unit test proves the text is in the prompt,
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
_PERIOD_RULE = {
    "de": "- ZEITRAUM = DOKUMENTDATUM:",
    "en": "- PERIOD = DOCUMENT DATE:",
}
# The period rule has an exception (a due date is not a document date). A reminder that
# names the rule without its exception pushed the exception out: the deadline case set
# the document window in 4 of 4 runs (2026-12-22).
_DEADLINE_RULE = {
    "de": "- Fragen nach Fristen/Faelligkeiten",
    "en": "- Questions about deadlines/due dates",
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
    assert "date_from/date_to" in last_block


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
def test_reminder_repeats_the_rule_word_for_word(lang: str) -> None:
    prompt = _documents_prompt(lang)
    lines = prompt.splitlines()
    rule_line = next((line for line in lines if line.startswith(_RULE[lang])), None)
    assert rule_line, "the both-sources rule left the REGELN"
    period_line = next((line for line in lines if line.startswith(_PERIOD_RULE[lang])), None)
    assert period_line, "the period rule left the REGELN"
    deadline_line = next((line for line in lines if line.startswith(_DEADLINE_RULE[lang])), None)
    assert deadline_line, "the deadline exception left the REGELN"
    reminder_line = next((line for line in lines if line.startswith(_REMINDER[lang])), None)
    assert reminder_line, "the reminder left the prompt"
    rule = rule_line.removeprefix("- ")
    period = period_line.removeprefix("- ")
    deadline = deadline_line.removeprefix("- ")
    assert reminder_line == f"{_REMINDER[lang]}{rule}. {period}. {deadline}."


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
def test_old_paperless_date_names_are_not_taught(lang: str) -> None:
    """created_after/created_before read like the upload; the prompt teaches date_from/date_to."""
    prompt = _documents_prompt(lang)
    assert "created_after" not in prompt and "created_before" not in prompt
