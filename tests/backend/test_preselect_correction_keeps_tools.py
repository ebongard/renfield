"""D11: a correction keeps the tools of the turn it corrects (2026-12-23).

"Schalte die Lampe in der Küche aus." -> "Sorry, ich meinte im Esszimmer.":
the pre-selection offered only HassTurnOn, and the agent switched the dining
room light ON, 5 of 5 times in one window. The thread hint said the previous
turn's tools "usually" belong to a continuation; on qwen3.6 the deciding
token sat 0.16-0.66 nats from leaving HassTurnOff out. Saying that a
correction repeats the previous action and ALWAYS keeps its tools moved it
to 1.06-1.8 nats (8 calls each under load, 2026-12-23).
"""
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.backend]

AGENT_YAML = Path(__file__).resolve().parents[2] / "src" / "backend" / "prompts" / "agent.yaml"


@pytest.fixture(scope="module")
def prompts():
    return yaml.safe_load(AGENT_YAML.read_text())


@pytest.mark.parametrize(("lang", "words"), [
    ("de", ["KORREKTUR", "IMMER dazu"]),
    ("en", ["CORRECTION", "ALWAYS belong"]),
])
def test_the_thread_hint_keeps_the_tools_of_a_corrected_turn(prompts, lang, words):
    hint = prompts[lang]["tool_preselect_thread"]
    for word in words:
        assert word in hint
    assert "{previous_tools}" in hint


@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_hint_still_renders(prompts, lang):
    hint = prompts[lang]["tool_preselect_thread"]
    text = hint.format(previous_message="a", previous_answer="b", previous_tools="mcp.x.y")
    assert "mcp.x.y" in text


# D19 (2026-12-24): "Mach die Rollläden runter" -> "Doch nur halb.". When the
# first turn had closed the shutters with HassTurnOff, the pre-selection kept
# ONLY that tool for the follow-up (the D11 sentence above, read as "the
# previous tools and nothing else"), and the agent could not set a position:
# 5 of 5 in the bench. Measured on the real prompt (measure-preselect, typed,
# 8 calls each): HassSetPosition offered 0/8 before, 8/8 with this sentence.
@pytest.mark.parametrize(("lang", "words"), [
    ("de", ["nicht nur das vorher genutzte Tool", "geaenderte Vorgang"]),
    ("en", ["not pick only the previously used tool", "changed action"]),
])
def test_a_continuation_is_not_narrowed_to_the_previous_tool(prompts, lang, words):
    hint = prompts[lang]["tool_preselect_thread"]
    for word in words:
        assert word in hint
