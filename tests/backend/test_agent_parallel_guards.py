"""The parallel shape `{"actions": [...]}` in the agent loop (#1722).

The agent prompts teach it, the loop discarded it (no top-level ``action``)
and paid a retry call. Opening it switches the parallel branch on for real,
so the branch needs what the single path has: the background-job guard, blob
resolution and the loop guards. Every test here drives the real loop with a
scripted model.
"""
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.agent_service import AgentContext, AgentService, AgentStep
from services.agent_tools import AgentToolRegistry
from services.prompt_manager import prompt_manager
from utils.config import settings

pytestmark = pytest.mark.unit

SCAN = "mcp.scanner.scan_document"
LIGHT = "mcp.homeassistant.turn_on"
SEARCH = "mcp.paperless.search_documents"
MAIL = "mcp.email.send_email"
ANSWER = json.dumps({"action": "final_answer", "answer": "Fertig.", "reason": "r"})
OK = {"success": True, "message": "erledigt", "action_taken": True}


def _registry(*names: str) -> AgentToolRegistry:
    mcp = MagicMock()
    tools = []
    for name in names:
        tool = MagicMock()
        tool.namespaced_name = name
        tool.description = f"{name} tool"
        tool.input_schema = {"properties": {"query": {"type": "string"}}, "required": []}
        tools.append(tool)
    mcp.get_all_tools.return_value = tools
    return AgentToolRegistry(mcp_manager=mcp, _init_only=True)


class _ScriptedLLM:
    """Agent-step answers in order; counts the calls the loop paid for."""

    def __init__(self, responses: list[str]):
        self.responses, self.calls = responses, 0

    async def chat(self, **kwargs):
        messages = kwargs.get("messages") or []
        resp = MagicMock()
        if messages and messages[0].get("role") == "user":  # tool pre-selection
            resp.message.content = ""
            return resp
        resp.message.content = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return resp


def _parallel(*entries, **extra) -> str:
    return json.dumps({"actions": list(entries), "reason": "beides", **extra})


def _call(tool: str, **parameters) -> dict:
    return {"action": tool, "parameters": parameters}


@pytest.fixture
def run(monkeypatch):
    """`await run(responses, tools, results)` -> (steps, executed intents, llm)."""
    monkeypatch.setattr(settings, "agent_parallel_tools", True)

    async def _run(responses, tools, results=None, max_steps=8):
        llm = _ScriptedLLM(responses)
        client = MagicMock()
        client.supports_native_tools = False
        client.chat = llm.chat
        monkeypatch.setattr(
            "services.agent_service.get_agent_client", lambda *a, **kw: (client, "http://mock"))
        ollama = MagicMock()
        ollama.client = client
        executed: list[dict] = []

        async def _execute(intent_data, **_kw):
            executed.append(intent_data)
            outcome = (results or {}).get(intent_data["intent"], OK)
            if isinstance(outcome, Exception):
                raise outcome
            return dict(outcome)

        executor = AsyncMock()
        executor.execute = _execute
        agent = AgentService(_registry(*tools), max_steps=max_steps)
        steps = [s async for s in agent.run(message="x", ollama=ollama, executor=executor)]
        return steps, executed, llm

    return _run


def _results(steps: list[AgentStep]) -> list[tuple[str, bool]]:
    return [(s.tool, s.success) for s in steps if s.step_type == "tool_result"]


class TestTheShapeIsAccepted:
    async def test_a_parallel_call_costs_no_retry(self, run):
        steps, executed, llm = await run(
            [_parallel(_call(LIGHT), _call(SEARCH, query="a")), ANSWER], [LIGHT, SEARCH])
        assert sorted(i["intent"] for i in executed) == sorted([LIGHT, SEARCH])
        assert steps[-1].content == "Fertig."
        # The parallel step and the answer. The old guard discarded the first
        # reply and asked again: three calls for the same turn.
        assert llm.calls == 2

    async def test_NEGATIVE_switched_off_the_shape_is_still_malformed(self, run, monkeypatch):
        monkeypatch.setattr(settings, "agent_parallel_tools", False)
        _steps, executed, llm = await run(
            [_parallel(_call(LIGHT), _call(SEARCH)), ANSWER], [LIGHT, SEARCH])
        assert executed == []
        assert llm.calls == 2  # the discarded reply, then the retry (which answers)

    async def test_NEGATIVE_an_empty_list_is_no_parallel_call(self, run):
        _steps, executed, _llm = await run([json.dumps({"actions": [], "reason": "r"}), ANSWER], [LIGHT])
        assert executed == []

    async def test_one_entry_runs_as_a_single_call(self, run):
        steps, executed, _llm = await run([_parallel(_call(LIGHT)), ANSWER], [LIGHT])
        assert [i["intent"] for i in executed] == [LIGHT]
        assert _results(steps) == [(LIGHT, True)]


class TestBackgroundJobGuard:
    """One scan start per turn (#1508) -- the parallel branch did not check."""

    async def test_two_starts_in_one_list_start_one_job(self, run):
        steps, executed, _llm = await run(
            [_parallel(_call(SCAN), _call(SCAN)), ANSWER], [SCAN, LIGHT])
        assert [i["intent"] for i in executed] == [SCAN]
        assert _results(steps) == [(SCAN, True), (SCAN, True)]
        second = [s for s in steps if s.step_type == "tool_result"][1]
        assert second.content == prompt_manager.get("agent", "background_job_already_started", lang="de")

    async def test_a_parallel_step_after_a_single_start_does_not_start_again(self, run):
        _steps, executed, _llm = await run(
            [json.dumps({**_call(SCAN), "reason": "r"}), _parallel(_call(SCAN), _call(LIGHT)), ANSWER],
            [SCAN, LIGHT])
        assert [i["intent"] for i in executed] == [SCAN, LIGHT]

    async def test_NEGATIVE_any_other_tool_runs_twice_in_one_list(self, run):
        _steps, executed, _llm = await run(
            [_parallel(_call(LIGHT, query="a"), _call(LIGHT, query="b")), ANSWER], [LIGHT])
        assert len(executed) == 2


class TestBlobReferences:
    def test_a_reference_is_resolved_for_the_call_and_hidden_in_the_display(self):
        from services.agent_service import _prepare_tool_call

        context = AgentContext(original_message="x")
        context.blob_store["$blob:step1_content_base64"] = "A" * 600
        resolved, display = _prepare_tool_call(
            "mcp.files.write", {"content": "$blob:step1_content_base64", "name": "a.pdf"}, context)
        assert resolved == {"content": "A" * 600, "name": "a.pdf"}
        assert display == {"content": "$blob:step1_content_base64", "name": "a.pdf"}

    async def test_a_parallel_mail_goes_out_with_the_downloaded_attachment(self, run):
        download = {"success": True, "message": "ok", "action_taken": True,
                    "data": {"filename": "rechnung.pdf", "mime_type": "application/pdf",
                             "content_base64": "QUJD" * 200}}
        steps, executed, _llm = await run(
            [json.dumps({**_call(SEARCH, query="a"), "reason": "r"}),
             _parallel(_call(MAIL, to="a@example.org"), _call(LIGHT)), ANSWER],
            [SEARCH, MAIL, LIGHT], {SEARCH: download})
        mail = next(i for i in executed if i["intent"] == MAIL)
        assert mail["parameters"]["attachments"] == [
            {"filename": "rechnung.pdf", "mime_type": "application/pdf", "content_base64": "QUJD" * 200}]
        # What is shown of the call carries no file content.
        shown = next(s for s in steps if s.step_type == "tool_call" and s.tool == MAIL)
        assert "QUJD" not in json.dumps(shown.parameters)


class TestLoopGuards:
    async def test_a_repeated_list_is_stopped_after_three_steps(self, run):
        step = _parallel(_call(LIGHT, query="a"), _call(SEARCH, query="b"))
        steps, executed, _llm = await run([step], [LIGHT, SEARCH], max_steps=8)
        # Three steps of two calls, not eight.
        assert len(executed) == 6
        assert [s.abort_reason for s in steps if s.step_type == "error"] == ["loop_detected"]
        assert steps[-1].step_type == "final_answer"

    async def test_NEGATIVE_three_different_lists_are_no_loop(self, run):
        lists = [_parallel(_call(LIGHT, query=str(n)), _call(SEARCH, query=str(n))) for n in range(3)]
        steps, executed, _llm = await run([*lists, ANSWER], [LIGHT, SEARCH])
        assert len(executed) == 6
        assert steps[-1].content == "Fertig."

    async def test_repeated_empty_results_stop_the_step(self, run):
        empty = {"success": True, "message": '{"total": 0, "items": []}', "action_taken": False}
        lists = [_parallel(_call(SEARCH, query=str(n)), _call(LIGHT)) for n in range(5)]
        steps, executed, _llm = await run(lists, [SEARCH, LIGHT], {SEARCH: empty})
        assert sum(1 for i in executed if i["intent"] == SEARCH) == 2
        assert any(s.step_type == "error" and s.tool == SEARCH for s in steps)

    async def test_the_same_tool_with_varied_arguments_is_stopped_after_five_steps(self, run):
        lists = [_parallel(_call(LIGHT, query=str(n)), _call(SEARCH, query=str(n))) for n in range(9)]
        steps, executed, _llm = await run(lists, [LIGHT, SEARCH], max_steps=9)
        assert len(executed) == 10
        assert [s.abort_reason for s in steps if s.step_type == "error"] == ["same_tool_threshold"]

    async def test_NEGATIVE_five_lookups_in_one_list_are_one_step(self, run):
        step = _parallel(*[_call(SEARCH, query=str(n)) for n in range(5)])
        steps, executed, _llm = await run([step, ANSWER], [SEARCH])
        assert len(executed) == 5
        assert steps[-1].content == "Fertig."

    def test_step_signatures_ignore_the_order_inside_a_list(self):
        context = AgentContext(original_message="x")
        for number, tools in enumerate([[LIGHT, SEARCH], [SEARCH, LIGHT], [LIGHT, SEARCH]], start=1):
            for tool in tools:
                context.steps.append(AgentStep(step_number=number, step_type="tool_call", tool=tool, parameters={}))
        assert context.detect_repeated_step(3)
        assert not context.detect_infinite_loop(3)  # the call-wise guard never saw it
        assert context.count_tool_steps(LIGHT) == 3


class TestWhatTheListMayHold:
    async def test_unknown_tools_are_reported_by_name(self, run):
        steps, executed, _llm = await run(
            [_parallel(_call("nope.one"), _call("nope.two")), ANSWER], [LIGHT])
        assert executed == []
        errors = [s.content for s in steps if s.step_type == "error"]
        assert errors == ["Unbekanntes Tool: nope.one", "Unbekanntes Tool: nope.two"]
        assert steps[-1].content == "Fertig."

    async def test_a_model_fixed_on_unknown_tools_is_stopped(self, run):
        steps, executed, llm = await run([_parallel(_call("nope.one"), _call("nope.two"))], [LIGHT])
        assert executed == []
        assert llm.calls <= 3  # two steps reach the threshold of three, then the summary
        assert steps[-1].step_type == "final_answer"

    async def test_a_wrapped_final_answer_is_the_answer(self, run):
        steps, executed, _llm = await run(
            [_parallel({"action": "final_answer", "answer": "Es ist 12 Uhr."})], [LIGHT])
        assert executed == []
        assert steps[-1].step_type == "final_answer" and steps[-1].content == "Es ist 12 Uhr."

    async def test_a_wrapped_final_answer_without_text_is_not_an_empty_answer(self, run):
        steps, _executed, _llm = await run([_parallel({"action": "final_answer"})], [LIGHT])
        assert steps[-1].content == prompt_manager.get("agent", "error_incomplete", lang="de")

    async def test_an_action_that_is_no_string_does_not_end_the_turn(self, run):
        steps, executed, _llm = await run(
            [_parallel({"action": ["x"]}, "not an object", _call(LIGHT), _call(SEARCH)), ANSWER],
            [LIGHT, SEARCH])
        assert sorted(i["intent"] for i in executed) == sorted([LIGHT, SEARCH])
        assert steps[-1].content == "Fertig."

    def test_split_sorts_the_entries(self):
        from services.agent_service import _split_parallel_actions

        known = {"a.b": "mcp.a.b"}
        calls, unknown, final = _split_parallel_actions(
            [{"action": "a.b", "parameters": "oops"}, {"action": "x"}, {"action": ["y"]}, 7,
             {"action": "final_answer", "answer": "hi"}], known.get)
        assert calls == [{"action": "mcp.a.b", "parameters": {}}]
        assert unknown == ["x", '{"action": ["y"]}', "7"]
        assert final == {"action": "final_answer", "answer": "hi"}

    async def test_one_tool_failing_does_not_cost_the_other(self, run):
        steps, _executed, _llm = await run(
            [_parallel(_call(LIGHT), _call(SEARCH)), ANSWER], [LIGHT, SEARCH],
            {SEARCH: ConnectionError("down")})
        assert sorted(_results(steps)) == sorted([(LIGHT, True), (SEARCH, False)])
