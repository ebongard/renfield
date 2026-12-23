"""D6: a correction of a device command is a NEW command (2026-12-23).

On "Mach die Rollläden im Schlafzimmer runter." -> "Doch nur halb." the agent
answered "ich habe sie nur zur Hälfte heruntergefahren" WITHOUT calling a
tool, 5 of 5 times in one measurement window and 0 of 5 in another: a near
tie (0.05 nats at the deciding token under concurrent load). The general
"call a tool first" rule did not hold it; a rule that names the correction
case, placed next to the closing rules, moved the margin to about 5 nats.

These tests hold the rule in place: in the smart-home prompt in both
languages, among the closing rules (where it was measured), and not in the
other agent prompts it was not measured for.
"""
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.backend]

AGENT_YAML = Path(__file__).resolve().parents[2] / "src" / "backend" / "prompts" / "agent.yaml"
MARKER = {"de": "Eine KORREKTUR oder NACHBESSERUNG eines vorigen Befehls",
          "en": "A CORRECTION or ADJUSTMENT of a previous command"}
CLOSING = {"de": "Die finale Antwort muss natuerlich", "en": "The final answer must be natural"}


@pytest.fixture(scope="module")
def prompts():
    return yaml.safe_load(AGENT_YAML.read_text())


@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_smart_home_prompt_names_the_correction_case(prompts, lang):
    text = prompts[lang]["agent_prompt_smart_home"]
    assert MARKER[lang] in text
    assert "NEVER report" in text or "Melde NIE" in text


@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_rule_sits_among_the_closing_rules(prompts, lang):
    """At most one rule between it and the closing line (D7 added one)."""
    lines = prompts[lang]["agent_prompt_smart_home"].splitlines()
    rule = next(i for i, line in enumerate(lines) if MARKER[lang] in line)
    assert any(CLOSING[lang] in line for line in lines[rule + 1:rule + 3])


@pytest.mark.parametrize("lang", ["de", "en"])
@pytest.mark.parametrize("key", ["agent_prompt", "agent_prompt_research"])
def test_not_in_prompts_it_was_not_measured_for(prompts, lang, key):
    assert MARKER[lang] not in prompts[lang][key]
