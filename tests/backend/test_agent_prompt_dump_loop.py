"""The agent loop writes one payload dump per real LLM call (#1793).

Each file is compared with the kwargs the mocked client RECORDED -- not with
a rebuilt copy -- so a call site that dumps something other than what it
sends, or does not dump at all, fails here.
"""
import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from loguru import logger

from services import agent_service
from services.agent_service import AgentService
from services.agent_tools import AgentToolRegistry
from utils.config import settings

SID = "canary-1"
_client = MagicMock()
_client.supports_native_tools = False

_FINAL = '{"action": "final_answer", "answer": "Fertig.", "reason": "ok"}'
_TOOL = (
    '{"action": "mcp.homeassistant.get_state", '
    '"parameters": {"entity_id": "sensor.temp"}, "reason": "check"}'
)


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
        tool.input_schema = {
            "properties": {"entity_id": {"type": "string"}},
            "required": ["entity_id"],
        }
        tools.append(tool)
    mcp.get_all_tools.return_value = tools
    return AgentToolRegistry(mcp_manager=mcp, _init_only=True)


def _is_preselect(kwargs: dict) -> bool:
    messages = kwargs.get("messages") or []
    return bool(messages) and messages[0].get("role") == "user"


def _script(responses: list[str]) -> list[dict]:
    """Wire the client to answer agent calls from ``responses`` in order
    (the preselect gets an empty answer and consumes none). Returns the list
    the kwargs of every call are recorded into."""
    calls: list[dict] = []
    count = 0

    async def chat(**kwargs):
        nonlocal count
        calls.append(kwargs)
        resp = MagicMock()
        resp.message = MagicMock()
        if _is_preselect(kwargs):
            resp.message.content = ""
            return resp
        resp.message.content = responses[min(count, len(responses) - 1)]
        count += 1
        return resp

    _client.chat = chat
    return calls


def _executor():
    executor = AsyncMock()
    executor.execute = AsyncMock(return_value={"success": True, "message": "22°C", "action_taken": True})
    return executor


async def _run(max_steps=5, session_id=SID):
    ollama = MagicMock()
    ollama.default_lang = "de"
    agent = AgentService(_registry(), max_steps=max_steps)
    steps = []
    async for step in agent.run(
        message="Wie warm ist es?", ollama=ollama, executor=_executor(),
        lang="de", session_id=session_id,
    ):
        steps.append(step)
    return steps


def _enable(monkeypatch, directory, prefix="canary-"):
    monkeypatch.setattr(settings, "agent_prompt_dump_dir", str(directory))
    monkeypatch.setattr(settings, "agent_prompt_dump_session_prefix", prefix)


def _names(calls: list[dict], agent_names: list[str], sid: str = SID) -> list[str]:
    pre = [f"{sid}-step0-preselect.json"] if calls and _is_preselect(calls[0]) else []
    return pre + [f"{sid}-{n}.json" for n in agent_names]


def _check(directory, calls: list[dict], names: list[str]) -> None:
    """One file per recorded call, in call order, each equal to the kwargs
    the client received (JSON-normalised the way the dump writes them)."""
    assert len(calls) == len(names)
    assert sorted(os.listdir(directory)) == sorted(names)
    for name, call in zip(names, calls, strict=True):
        written = json.loads((directory / name).read_text())
        assert written == json.loads(json.dumps(call, default=str)), name


@pytest.mark.unit
async def test_matching_prefix_one_file_per_call_equal_to_the_payload(tmp_path, monkeypatch):
    _enable(monkeypatch, tmp_path)
    calls = _script([_FINAL])
    steps = await _run()
    assert steps[-1].step_type == "final_answer"
    _check(tmp_path, calls, _names(calls, ["step1-step"]))
    step_file = json.loads((tmp_path / f"{SID}-step1-step.json").read_text())
    assert {"model", "messages", "options"} <= set(step_file)


@pytest.mark.unit
@pytest.mark.parametrize("prefix", ["", "other-"])
async def test_empty_or_non_matching_prefix_writes_nothing(tmp_path, monkeypatch, prefix):
    _enable(monkeypatch, tmp_path, prefix)
    _script([_FINAL])
    await _run()
    assert os.listdir(tmp_path) == []


@pytest.mark.unit
async def test_empty_directory_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "agent_prompt_dump_dir", "")
    monkeypatch.setattr(settings, "agent_prompt_dump_session_prefix", "canary-")
    monkeypatch.chdir(tmp_path)
    _script([_FINAL])
    await _run()
    assert os.listdir(tmp_path) == []


@pytest.mark.unit
async def test_retry_gets_its_own_file(tmp_path, monkeypatch):
    _enable(monkeypatch, tmp_path)
    calls = _script(["", _FINAL])
    steps = await _run()
    assert steps[-1].step_type == "final_answer"
    _check(tmp_path, calls, _names(calls, ["step1-step", "step1-retry"]))


@pytest.mark.unit
async def test_summary_gets_its_own_file(tmp_path, monkeypatch):
    _enable(monkeypatch, tmp_path)
    calls = _script([_TOOL])
    steps = await _run(max_steps=1)
    assert steps[-1].step_type == "final_answer"
    _check(tmp_path, calls, _names(calls, ["step1-step", "step1-summary"]))


@pytest.mark.unit
async def test_write_failure_warns_and_the_turn_completes(tmp_path, monkeypatch):
    not_a_dir = tmp_path / "file"
    not_a_dir.write_text("")
    _enable(monkeypatch, not_a_dir)
    _script([_FINAL])
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="WARNING")
    try:
        steps = await _run()
    finally:
        logger.remove(sink)
    assert steps[-1].step_type == "final_answer"
    assert steps[-1].content == "Fertig."
    dump_warnings = [line for line in lines if "prompt dump failed" in line]
    assert dump_warnings and all("NotADirectoryError" in line for line in dump_warnings)


@pytest.mark.unit
async def test_traversal_session_stays_inside_the_directory(tmp_path, monkeypatch):
    inner = tmp_path / "dump"
    inner.mkdir()
    _enable(monkeypatch, inner)
    calls = _script([_FINAL])
    await _run(session_id="canary-../../escape")
    assert sorted(os.listdir(tmp_path)) == ["dump"]
    _check(inner, calls, _names(calls, ["step1-step"], sid="canary-.._.._escape"))


@pytest.mark.unit
async def test_negative_control_a_missing_call_site_dump_fails_the_check(tmp_path, monkeypatch):
    """Drop the dump at ONE call site (retry) and the check above must fail
    -- otherwise it would pass for a call site that never dumps."""
    real = agent_service._maybe_dump_prompt

    async def without_retry(settings_obj, session_id, step, call_type, payload):
        if call_type != "retry":
            await real(settings_obj, session_id, step, call_type, payload)

    monkeypatch.setattr(agent_service, "_maybe_dump_prompt", without_retry)
    _enable(monkeypatch, tmp_path)
    calls = _script(["", _FINAL])
    await _run()
    with pytest.raises(AssertionError):
        _check(tmp_path, calls, _names(calls, ["step1-step", "step1-retry"]))


@pytest.mark.unit
async def test_negative_control_a_drifted_payload_fails_the_check(tmp_path, monkeypatch):
    """A call site that dumps a DIFFERENT object than it sends must fail."""
    real = agent_service._maybe_dump_prompt

    async def drifted(settings_obj, session_id, step, call_type, payload):
        await real(settings_obj, session_id, step, call_type, {**payload, "model": "other"})

    monkeypatch.setattr(agent_service, "_maybe_dump_prompt", drifted)
    _enable(monkeypatch, tmp_path)
    calls = _script([_FINAL])
    await _run()
    with pytest.raises(AssertionError):
        _check(tmp_path, calls, _names(calls, ["step1-step"]))
