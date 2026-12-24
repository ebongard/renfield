"""D22: a content search in the own papers is offered every source (2026-12-24).

Qwen4 offered only Paperless for "Such mir die Versicherungsrechnungen ... für
2025" (0/3), and the documents agent then could not search the knowledge base.
The rule names no tool -- a new source is covered without an edit (memory:
the LLM orchestrates, no hard-coded source list). Real prompt, typed, 3 calls
each, 7 cases: Qwen4 18/21 -> 21/21, qwen3.6 21/21 -> 21/21.
"""
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.backend]

AGENT_YAML = Path(__file__).resolve().parents[2] / "src" / "backend" / "prompts" / "agent.yaml"


@pytest.fixture(scope="module")
def prompts():
    return yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))


@pytest.mark.parametrize(("lang", "words"), [
    ("de", ["Grundregel zur Suche in den eigenen Unterlagen", "JEDES Werkzeug"]),
    ("en", ["searching the household's own papers", "EVERY tool"]),
])
def test_the_preselect_offers_every_own_source(prompts, lang, words):
    template = prompts[lang]["tool_preselect_prompt"]
    for word in words:
        assert word in template
    # the rule stands before the tool list, as measured
    assert template.index(words[0]) < template.index("{tool_list}")


@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_rule_names_no_tool(prompts, lang):
    template = prompts[lang]["tool_preselect_prompt"]
    rule = next(line for line in template.splitlines() if ("JEDES" in line or "EVERY" in line))
    assert "mcp." not in rule and "internal." not in rule
