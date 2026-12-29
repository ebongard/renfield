"""The agent step bound to a JSON schema (D14).

The occasion (2026-12-23, conversation bench): the documents agent answered
with two parallel searches one closing brace short, twice in a row. The loop
suppressed the malformed JSON and the user got "konnte die Anfrage nicht
vollständig bearbeiten" without a single search. Across 11 211 bench turns
205 agent steps were unparsable and 26 of them gave up. llama-server enforces
a `json_schema`, so the free form, not the model, was the cause.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import jsonschema
import pytest

from services.agent_service import AgentService, _build_agent_step_schema
from services.agent_tools import AgentToolRegistry
from utils.config import settings

pytestmark = pytest.mark.unit

NAMES = ["mcp.paperless.search_documents", "internal.knowledge_search"]


def _valid(schema: dict, answer: dict) -> bool:
    try:
        jsonschema.validate(answer, schema)
        return True
    except jsonschema.ValidationError:
        return False


class TestSchema:
    def test_the_three_shapes_the_prompt_teaches_are_allowed(self):
        s = _build_agent_step_schema(NAMES, 5)
        assert _valid(s, {"action": NAMES[0], "parameters": {"query": "x"}, "reason": "r"})
        assert _valid(s, {"actions": [
            {"action": NAMES[0], "parameters": {}}, {"action": NAMES[1], "parameters": {"query": "x"}},
        ], "reason": "beide Quellen"})
        assert _valid(s, {"action": "final_answer"})

    def test_a_name_the_step_does_not_offer_cannot_come_back(self):
        s = _build_agent_step_schema(NAMES, 5)
        assert not _valid(s, {"action": "mcp.paperless.delete_document", "parameters": {}})
        assert not _valid(s, {"actions": [{"action": "web_search", "parameters": {}}]})

    def test_the_final_shape_is_the_decision_alone(self):
        """The answer is written afterwards as plain text (D20)."""
        s = _build_agent_step_schema(NAMES, 5)
        assert not _valid(s, {"action": "final_answer", "answer": "x"})
        assert not _valid(s, {"action": "final_answer", "reason": "ok"})

    def test_the_parallel_list_is_bounded_by_the_loop_limit(self):
        """An unbounded array only moves the failure: the model repeats a valid
        item until `num_predict` runs out and the JSON is truncated again."""
        s = _build_agent_step_schema(NAMES, 3)
        par = s["anyOf"][1]["properties"]["actions"]
        assert par["maxItems"] == 3 and par["minItems"] == 1

    def test_with_no_tool_on_offer_only_the_final_answer_remains(self):
        s = _build_agent_step_schema([], 5)
        assert _valid(s, {"action": "final_answer"})
        assert not _valid(s, {"action": "anything", "parameters": {}})


def test_the_reason_is_bounded_so_the_step_cannot_run_into_num_predict():
    """Unbounded, the model reasoned on inside `reason` after it had chosen the
    action and ran out of tokens: 3 of 6 answers truncated (2026-12-24)."""
    s = _build_agent_step_schema(NAMES, 5)
    for shape in s["anyOf"][:2]:
        assert shape["properties"]["reason"]["maxLength"] <= 400
    assert not _valid(s, {"action": NAMES[0], "parameters": {}, "reason": "x" * 1000})


# --- the loop sends the schema, built from the names the prompt shows ---

_client = MagicMock()
_client.supports_native_tools = False
_FINAL = '{"action": "final_answer", "answer": "Fertig.", "reason": "ok"}'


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


async def _run_once() -> list[dict]:
    calls: list[dict] = []

    async def chat(**kwargs):
        calls.append(kwargs)
        resp = MagicMock()
        resp.message = MagicMock()
        resp.message.content = _FINAL
        return resp

    _client.chat = chat
    agent = AgentService(_registry(), max_steps=2)
    ollama = MagicMock()
    ollama.default_lang = "de"
    executor = AsyncMock()
    async for _ in agent.run(message="Wie warm ist es?", ollama=ollama, executor=executor,
                             lang="de", session_id="s"):
        pass
    return [c for c in calls if (c.get("messages") or [{}])[0].get("role") == "system"]


async def test_every_step_is_bound_to_the_offered_names():
    steps = await _run_once()
    assert steps
    schema = steps[0]["format"]
    # <= 6 tools: no preselection, so the prompt shows every registered tool
    assert schema == _build_agent_step_schema(
        _registry().get_tool_names(), settings.agent_max_parallel_calls,
    )
    assert "mcp.homeassistant.turn_on" in schema["anyOf"][0]["properties"]["action"]["enum"]


async def test_the_retry_is_bound_to_the_same_schema():
    """Unbound, the retry was the one step call free to return broken JSON."""
    calls: list[dict] = []
    replies = iter(["", _FINAL])

    async def chat(**kwargs):
        calls.append(kwargs)
        resp = MagicMock()
        resp.message = MagicMock()
        # Only a step call (system message first) draws from the script; the
        # preselect call before it must not eat the empty reply.
        is_step = (kwargs.get("messages") or [{}])[0].get("role") == "system"
        resp.message.content = next(replies, _FINAL) if is_step else _FINAL
        resp.message.thinking = None
        return resp

    _client.chat = chat
    agent = AgentService(_registry(), max_steps=2)
    ollama = MagicMock()
    ollama.default_lang = "de"
    async for _ in agent.run(message="Wie warm ist es?", ollama=ollama, executor=AsyncMock(),
                             lang="de", session_id="s"):
        pass
    steps = [c for c in calls if (c.get("messages") or [{}])[0].get("role") == "system"]
    assert len(steps) >= 2
    assert "Du MUSST jetzt" in steps[1]["messages"][1]["content"]
    assert steps[1]["format"] == steps[0]["format"]
