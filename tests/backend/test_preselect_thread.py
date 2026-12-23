"""The tool preselect sees the previous exchange (pass D2).

Without it a follow-up reached the preselect as a sentence without an object:
"Sorry, ich meinte im Esszimmer" after switching a kitchen lamp off, "Doch nur
halb" after closing the shutters, "Was hat sie geschrieben?" after a web
search -- and the tool the turn needed was not offered (conversation bench
2026-12-22, 0 of 5 each). Measured in docs/design/agent-optimization-loop.md.
"""
import pytest

from services.agent_service import _preselect_thread
from services.conversation_thread import last_exchange, tools_of
from services.prompt_manager import prompt_manager

pytestmark = [pytest.mark.unit, pytest.mark.backend]

HISTORY = [
    {"role": "user", "content": "Schalte die Lampe in der Küche aus."},
    {"role": "assistant", "content": "Die Lampe in der Küche ist aus.",
     "metadata": {"agent_role": "smart_home",
                  "tools_used": ["mcp.homeassistant.HassTurnOff"]}},
]


def _prompt(lang: str, history) -> str:
    return prompt_manager.get(
        "agent", "tool_preselect_prompt", lang=lang,
        message="Sorry, ich meinte im Esszimmer.", tool_list="- a: b",
        thread=_preselect_thread(history, lang),
    )


class TestLastExchange:
    def test_the_last_answered_exchange(self):
        user, answer = last_exchange(HISTORY)
        assert user == "Schalte die Lampe in der Küche aus."
        assert tools_of(answer) == ["mcp.homeassistant.HassTurnOff"]

    def test_a_trailing_current_message_does_not_hide_it(self):
        user, _answer = last_exchange([*HISTORY, {"role": "user", "content": "Und jetzt?"}])
        assert user == "Schalte die Lampe in der Küche aus."

    @pytest.mark.parametrize("history", [None, [], [{"role": "user", "content": "Hallo"}]])
    def test_none_without_an_answered_exchange(self, history):
        assert last_exchange(history) is None


class TestThePreselectPrompt:
    @pytest.mark.parametrize("lang", ["de", "en"])
    def test_it_carries_the_previous_exchange_and_its_tools(self, lang):
        prompt = _prompt(lang, HISTORY)
        assert "Schalte die Lampe in der Küche aus." in prompt
        assert "Die Lampe in der Küche ist aus." in prompt
        assert "mcp.homeassistant.HassTurnOff" in prompt
        assert "{" not in prompt.replace("{}", ""), "no placeholder left unfilled"

    @pytest.mark.parametrize("lang", ["de", "en"])
    def test_without_a_previous_exchange_the_prompt_is_the_old_one(self, lang):
        """Byte for byte: a first turn sees exactly what it always saw."""
        old = prompt_manager.get(
            "agent", "tool_preselect_prompt", lang=lang,
            message="Sorry, ich meinte im Esszimmer.", tool_list="- a: b",
        ).replace("{thread}", "")
        assert _prompt(lang, None) == old

    def test_another_members_refused_turn_shows_no_tools(self):
        """The history load strips `tools_used` of a turn the caller did not
        ask (#1568); the preselect then names none."""
        refused = [HISTORY[0], {"role": "assistant", "content": "Erledigt.", "metadata": {}}]
        assert "HassTurnOff" not in _prompt("de", refused)

    def test_a_long_answer_is_cut(self):
        long = [HISTORY[0], {**HISTORY[1], "content": "x" * 5000}]
        assert "x" * 301 not in _prompt("de", long)
