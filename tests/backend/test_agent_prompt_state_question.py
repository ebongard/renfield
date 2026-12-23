"""D7: a state question is answered from the named device's state (2026-12-23).

"Ist die Haustür abgeschlossen?" with the front door `unlocked` and the
terrace door `locked` in the same result: in one window the agent answered
"Die Haustür ist aktuell abgeschlossen" 3 of 5 times, once followed by "Sie
ist entriegelt (unlocked)". The state was read; the question's own word won
at the token where "nicht" belonged (0.27 to 0.48 nats ahead). A rule that
says to start with the named device's state, and that the question's wording
is no hint, moved it to 1.2 to 1.6 nats.
"""
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.backend]

AGENT_YAML = Path(__file__).resolve().parents[2] / "src" / "backend" / "prompts" / "agent.yaml"
MARKER = {"de": "Bei einer ZUSTANDSFRAGE", "en": "For a STATE QUESTION"}
CLOSING = {"de": "Die finale Antwort muss natuerlich", "en": "The final answer must be natural"}


@pytest.fixture(scope="module")
def prompts():
    return yaml.safe_load(AGENT_YAML.read_text())


@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_smart_home_prompt_has_the_state_question_rule(prompts, lang):
    text = prompts[lang]["agent_prompt_smart_home"]
    assert MARKER[lang] in text
    assert ("unlocked = NICHT abgeschlossen" in text) or ("unlocked = NOT locked" in text)


@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_rule_sits_among_the_closing_rules(prompts, lang):
    lines = prompts[lang]["agent_prompt_smart_home"].splitlines()
    rule = next(i for i, line in enumerate(lines) if MARKER[lang] in line)
    assert CLOSING[lang] in lines[rule + 1]


@pytest.mark.parametrize("lang", ["de", "en"])
@pytest.mark.parametrize("key", ["agent_prompt", "agent_prompt_research"])
def test_not_in_prompts_it_was_not_measured_for(prompts, lang, key):
    assert MARKER[lang] not in prompts[lang][key]
