"""Decide, then write: the final answer as plain text (`AGENT_ANSWER_FREE_TEXT`, D20).

The occasion (2026-12-24, conversation bench on Qwen4): the answer lived in a
JSON string, and Qwen4 closes German quotes („…") with an ASCII `"`. For JSON
that ends the string; 30 of 42 answers with a „ lost everything after it, e.g.
"Laut deinem Stromliefervertrag … (Tarif „Talheim Strom Öko". With the flag the
bound step only decides that it is done, and a second, unbound call writes the
answer from the same prompt.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import jsonschema
import pytest

from services.agent_service import AgentService, _build_agent_step_schema
from services.agent_tools import AgentToolRegistry
from utils.config import Settings, settings

pytestmark = pytest.mark.unit

NAMES = ["mcp.paperless.search_documents", "internal.knowledge_search"]
_QUOTED = 'Laut Vertrag (Tarif „Strom Öko") zahlst du 31,2 ct/kWh.'


def _valid(schema: dict, answer: dict) -> bool:
    try:
        jsonschema.validate(answer, schema)
        return True
    except jsonschema.ValidationError:
        return False


def test_dark_by_default():
    assert Settings.model_fields["agent_answer_free_text"].default is False


class TestSchema:
    def test_the_decision_shape_carries_no_answer(self):
        s = _build_agent_step_schema(NAMES, 5, answer_in_json=False)
        assert _valid(s, {"action": "final_answer"})
        assert not _valid(s, {"action": "final_answer", "answer": "x"})
        assert not _valid(s, {"action": "final_answer", "reason": "x"})

    def test_the_tool_shapes_are_unchanged(self):
        a = _build_agent_step_schema(NAMES, 5, answer_in_json=False)
        b = _build_agent_step_schema(NAMES, 5)
        assert a["anyOf"][:2] == b["anyOf"][:2]

    def test_without_tools_only_the_decision_remains(self):
        s = _build_agent_step_schema([], 5, answer_in_json=False)
        assert _valid(s, {"action": "final_answer"})
        assert not _valid(s, {"action": "mcp.x", "parameters": {}})

    def test_default_keeps_the_answer_in_json(self):
        s = _build_agent_step_schema([], 5)
        assert s["required"] == ["action", "answer"]


# --- the loop: one deciding step, one writing call ---

_client = MagicMock()
_client.supports_native_tools = False


@pytest.fixture(autouse=True)
def _patch_client(monkeypatch):
    monkeypatch.setattr(
        "services.agent_service.get_agent_client",
        lambda *a, **kw: (_client, "http://mock:11434"),
    )


def _registry():
    mcp = MagicMock()
    tools = []
    for name in ("mcp.homeassistant.get_state", "mcp.homeassistant.turn_on"):
        tool = MagicMock()
        tool.namespaced_name = name
        tool.description = "test tool"
        tool.input_schema = {"properties": {"entity_id": {"type": "string"}}, "required": ["entity_id"]}
        tools.append(tool)
    mcp.get_all_tools.return_value = tools
    return AgentToolRegistry(mcp_manager=mcp, _init_only=True)


def _resp(text: str):
    resp = MagicMock()
    resp.message = MagicMock()
    resp.message.content = text
    return resp


async def _run(script, fail_write: bool = False):
    """Run one turn. `script` answers bound calls (with `format`); the
    unbound writing call gets `_QUOTED` (or raises)."""
    calls: list[dict] = []
    answers = list(script)

    async def chat(**kwargs):
        calls.append(kwargs)
        if "format" in kwargs:
            return _resp(answers.pop(0))
        if fail_write:
            raise TimeoutError
        return _resp(_QUOTED)

    _client.chat = chat
    agent = AgentService(_registry(), max_steps=3)
    ollama = MagicMock()
    ollama.default_lang = "de"
    steps = []
    async for step in agent.run(message="Was zahle ich?", ollama=ollama, executor=AsyncMock(),
                                lang="de", session_id="s"):
        steps.append(step)
    return steps, calls


async def test_flag_on_writes_the_answer_in_a_second_unbound_call(monkeypatch):
    monkeypatch.setattr(settings, "agent_step_typed", True)
    monkeypatch.setattr(settings, "agent_answer_free_text", True)
    steps, calls = await _run(['{"action": "final_answer"}'])
    final = [s for s in steps if s.step_type == "final_answer"]
    assert [s.content for s in final] == [_QUOTED]  # the quote did not cut it

    step_call, write_call = calls[-2], calls[-1]
    assert set(step_call["format"]["anyOf"][2]["properties"]) == {"action"}
    assert "format" not in write_call
    # same prompt prefix, then the decision, then the instruction
    assert write_call["messages"][:2] == step_call["messages"]
    assert write_call["messages"][2] == {"role": "assistant", "content": '{"action": "final_answer"}'}
    assert write_call["messages"][3]["role"] == "user"
    assert "normalen Text" in write_call["messages"][3]["content"]
    assert write_call["options"] == step_call["options"]


async def test_a_failed_write_ends_in_the_summary_not_in_an_empty_answer(monkeypatch):
    monkeypatch.setattr(settings, "agent_step_typed", True)
    monkeypatch.setattr(settings, "agent_answer_free_text", True)
    steps, _ = await _run(['{"action": "final_answer"}'], fail_write=True)
    final = [s for s in steps if s.step_type == "final_answer"]
    assert len(final) == 1 and final[0].content.strip()


async def test_flag_off_is_one_call_with_the_answer_in_json(monkeypatch):
    monkeypatch.setattr(settings, "agent_step_typed", True)
    monkeypatch.setattr(settings, "agent_answer_free_text", False)
    steps, calls = await _run(['{"action": "final_answer", "answer": "Fertig.", "reason": "ok"}'])
    assert [s.content for s in steps if s.step_type == "final_answer"] == ["Fertig."]
    assert all("format" in c for c in calls if c["messages"][0]["role"] == "system")


async def test_without_the_typed_step_the_flag_does_nothing(monkeypatch):
    """Untyped, the answer arrives in the step's free-form JSON as before."""
    monkeypatch.setattr(settings, "agent_step_typed", False)
    monkeypatch.setattr(settings, "agent_answer_free_text", True)
    out: list[dict] = []

    async def chat(**kwargs):
        out.append(kwargs)
        return _resp('{"action": "final_answer", "answer": "Fertig.", "reason": "ok"}')

    _client.chat = chat
    agent = AgentService(_registry(), max_steps=2)
    ollama = MagicMock()
    ollama.default_lang = "de"
    steps = [s async for s in agent.run(message="x", ollama=ollama, executor=AsyncMock(),
                                        lang="de", session_id="s")]
    assert [s.content for s in steps if s.step_type == "final_answer"] == ["Fertig."]
    assert len([c for c in out if c["messages"][0]["role"] == "system"]) == 1


@pytest.mark.parametrize(("lang", "words"), [
    ("de", ["Bleib bei der gestellten Frage", "keine ungefragten Zusatzangaben"]),
    ("en", ["Stay with the question asked", "no unrequested additions"]),
])
def test_the_write_instruction_answers_what_was_asked(lang, words):
    """D24: a price question gets the price, not a comparison (owner,
    2026-12-24). The WORDING is measured, on three recorded final steps and
    both models, 3 calls each: with "keinen Vergleich, nach dem nicht gefragt
    wurde" Qwen4 dropped the comparison but answered "tomorrow's weather" with
    the day after (0/3 right); this sentence keeps the right day (3/3) and
    drops the comparison (3/3). qwen3.6 is unchanged by it."""
    from services.prompt_manager import prompt_manager

    text = prompt_manager.get("agent", "final_answer_write", lang=lang)
    for word in words:
        assert word in text


def test_the_wording_that_measured_worse_is_not_back():
    from services.prompt_manager import prompt_manager

    assert "keinen Vergleich" not in prompt_manager.get("agent", "final_answer_write", lang="de")
