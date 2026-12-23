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
PREVIEW = {"success": True, "message": "Vorschau: Titel A / Titel B", "action_taken": False,
           "data": {"action_required": "paperless_confirm", "confirm": {"fields": []}}}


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
        self.prompts: list[str] = []

    async def chat(self, **kwargs):
        messages = kwargs.get("messages") or []
        resp = MagicMock()
        if messages and messages[0].get("role") == "user":  # tool pre-selection
            resp.message.content = ""
            return resp
        self.prompts.append(str(messages[-1].get("content", "")) if messages else "")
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
    contexts: list[AgentContext] = []

    class _RecordedContext(AgentContext):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            contexts.append(self)

    monkeypatch.setattr("services.agent_service.AgentContext", _RecordedContext)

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
            if isinstance(outcome, list):  # one outcome per call, the last one stays
                outcome = outcome.pop(0) if len(outcome) > 1 else outcome[0]
            if isinstance(outcome, Exception):
                raise outcome
            return dict(outcome)

        executor = AsyncMock()
        executor.execute = _execute
        agent = AgentService(_registry(*tools), max_steps=max_steps)
        steps = [s async for s in agent.run(message="x", ollama=ollama, executor=executor)]
        llm.context = contexts[-1] if contexts else None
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
        # The old guard discarded the reply and asked again with the nudge.
        nudge = prompt_manager.get("agent", "retry_nudge", lang="de")
        assert not any(nudge in prompt for prompt in llm.prompts)

    async def test_a_parallel_reply_to_the_retry_nudge_runs(self, run):
        steps, executed, _llm = await run(["", _parallel(_call(LIGHT), _call(SEARCH)), ANSWER], [LIGHT, SEARCH])
        assert sorted(i["intent"] for i in executed) == sorted([LIGHT, SEARCH])
        assert steps[-1].content == "Fertig."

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

    async def test_steps_are_kept_as_call_and_result_pairs(self, run):
        """Tool health pairs a call with the step after it: "call, call,
        result, result" read as one call that never came back."""
        _steps, _executed, llm = await run(
            [_parallel(_call(LIGHT), _call(SEARCH)), ANSWER], [LIGHT, SEARCH], {SEARCH: ConnectionError("down")})
        kept = [(s.step_type, s.tool) for s in llm.context.steps if s.step_type.startswith("tool_")]
        assert kept == [("tool_call", LIGHT), ("tool_result", LIGHT), ("tool_call", SEARCH), ("tool_result", SEARCH)]

        from services.tool_outcome_service import ToolOutcomeService

        recorded: list[tuple[str, bool]] = []
        service = ToolOutcomeService(db=None)

        async def _record(*, user_id, tool_name, success, failure_summary):
            recorded.append((tool_name, success))

        service._safe_record = _record
        await service.record_from_steps(user_id=1, steps=llm.context.steps)
        assert recorded == [(LIGHT, True), (SEARCH, False)]


class TestOneReplyCannotFanOut:
    async def test_a_list_over_the_limit_runs_nothing_and_says_so(self, run):
        too_many = _parallel(*[_call(LIGHT, query=str(n)) for n in range(settings.agent_max_parallel_calls + 1)])
        steps, executed, _llm = await run([too_many, ANSWER], [LIGHT])
        assert executed == []
        limit = prompt_manager.get("agent", "error_too_many_parallel", lang="de",
                                   limit=settings.agent_max_parallel_calls)
        assert [s.content for s in steps if s.step_type == "error"] == [limit]
        assert steps[-1].content == "Fertig."

    async def test_the_same_call_twice_in_one_list_runs_once(self, run):
        mail = _call(MAIL, to="a@example.org", subject="x")
        _steps, executed, _llm = await run([_parallel(mail, mail, _call(LIGHT)), ANSWER], [MAIL, LIGHT])
        assert sorted(i["intent"] for i in executed) == sorted([MAIL, LIGHT])

    async def test_NEGATIVE_the_limit_itself_runs(self, run):
        at_limit = _parallel(*[_call(LIGHT, query=str(n)) for n in range(settings.agent_max_parallel_calls)])
        _steps, executed, _llm = await run([at_limit, ANSWER], [LIGHT])
        assert len(executed) == settings.agent_max_parallel_calls


class TestBackgroundJobGuard:
    """One scan start per turn (#1508) -- the parallel branch did not check."""

    async def test_two_starts_in_one_list_start_one_job(self, run):
        steps, executed, _llm = await run(
            [_parallel(_call(SCAN), _call(SCAN, target="b")), ANSWER], [SCAN, LIGHT])
        assert [i["intent"] for i in executed] == [SCAN]
        assert _results(steps) == [(SCAN, True), (SCAN, True)]
        second = [s for s in steps if s.step_type == "tool_result"][1]
        assert second.content == prompt_manager.get("agent", "background_job_already_started", lang="de")

    async def test_a_parallel_step_after_a_single_start_does_not_start_again(self, run):
        _steps, executed, _llm = await run(
            [json.dumps({**_call(SCAN), "reason": "r"}), _parallel(_call(SCAN), _call(LIGHT)), ANSWER],
            [SCAN, LIGHT])
        assert [i["intent"] for i in executed] == [SCAN, LIGHT]

    async def test_a_failed_start_is_not_reported_as_started(self, run):
        """The sibling shares the outcome of the first start. Told "already
        started" up front, it made the turn a success and blocked every
        later start -- for a scan that never ran."""
        steps, executed, _llm = await run(
            [_parallel(_call(SCAN), _call(SCAN, target="b")), json.dumps({**_call(SCAN), "reason": "r"}), ANSWER],
            [SCAN, LIGHT], {SCAN: ConnectionError("scanner offline")})
        assert [ok for tool, ok in _results(steps) if tool == SCAN] == [False, False, False]
        # One start in the list, and the single call afterwards is NOT refused.
        assert [i["intent"] for i in executed] == [SCAN, SCAN]

    async def test_NEGATIVE_any_other_tool_runs_twice_in_one_list(self, run):
        _steps, executed, _llm = await run(
            [_parallel(_call(LIGHT, query="a"), _call(LIGHT, query="b")), ANSWER], [LIGHT])
        assert len(executed) == 2


class TestBlobReferences:
    def test_a_reference_is_resolved_for_the_call_and_hidden_in_the_display(self):
        from services.agent_service import _prepare_tool_call

        context = AgentContext(original_message="x")
        context.blob_store["$blob:step1_content_base64"] = "A" * 600
        _hooks, resolved, display = _prepare_tool_call(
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


    async def test_a_download_in_a_parallel_step_reaches_the_mail(self, run):
        def _doc(name):
            return {"success": True, "message": "ok", "action_taken": True,
                    "data": {"filename": name, "mime_type": "application/pdf",
                             "content_base64": name.encode().hex() * 60}}

        results = {SEARCH: _doc("a.pdf"), LIGHT: _doc("b.pdf")}
        steps, executed, _llm = await run(
            [_parallel(_call(SEARCH, query="a"), _call(LIGHT, query="b")),
             json.dumps({**_call(MAIL, to="a@example.org"), "reason": "r"}), ANSWER],
            [SEARCH, LIGHT, MAIL], results)
        mail = next(i for i in executed if i["intent"] == MAIL)
        # Both files, each with its own name: one key per call.
        assert sorted(a["filename"] for a in mail["parameters"]["attachments"]) == ["a.pdf", "b.pdf"]
        shown = [s.content for s in steps if s.step_type == "tool_result" and s.tool in (SEARCH, LIGHT)]
        assert all("content_base64" not in text and "pdf" in text for text in shown)

    async def test_one_entry_with_a_download_goes_the_single_path(self, run):
        download = {"success": True, "message": "ok", "action_taken": True,
                    "data": {"filename": "rechnung.pdf", "mime_type": "application/pdf",
                             "content_base64": "QUJD" * 200}}
        _steps, executed, llm = await run(
            [_parallel(_call(SEARCH, query="a")), json.dumps({**_call(MAIL, to="a@example.org"), "reason": "r"}),
             ANSWER], [SEARCH, MAIL], {SEARCH: download})
        mail = next(i for i in executed if i["intent"] == MAIL)
        assert mail["parameters"]["attachments"][0]["filename"] == "rechnung.pdf"
        assert list(llm.context.blob_meta) == [1]  # the bare step number: the single path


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

    async def test_NEGATIVE_two_empty_lookups_in_one_list_are_one_empty_step(self, run):
        empty = {"success": True, "message": '{"total": 0, "items": []}', "action_taken": False}
        steps, executed, _llm = await run(
            [_parallel(_call(SEARCH, query="a"), _call(SEARCH, query="b")), ANSWER], [SEARCH], {SEARCH: empty})
        assert len(executed) == 2 and steps[-1].content == "Fertig."

    async def test_NEGATIVE_a_tool_that_raised_is_not_an_empty_result(self, run):
        lists = [_parallel(_call(SEARCH, query=str(n)), _call(LIGHT)) for n in range(2)]
        steps, _executed, _llm = await run([*lists, ANSWER], [SEARCH, LIGHT], {SEARCH: TimeoutError()})
        assert steps[-1].content == "Fertig."
        assert not [s for s in steps if s.step_type == "error"]

    async def test_a_single_call_after_a_wide_list_is_the_second_step_not_the_sixth(self, run):
        wide = _parallel(*[_call(SEARCH, query=str(n)) for n in range(5)])
        single = json.dumps({**_call(SEARCH, query="x"), "reason": "r"})
        steps, executed, _llm = await run([wide, single, ANSWER], [SEARCH])
        assert len(executed) == 6
        assert not [s for s in steps if s.step_type == "error"]
        assert steps[-1].content == "Fertig."

    async def test_five_single_calls_with_varied_arguments_still_abort(self, run):
        calls = [json.dumps({**_call(SEARCH, query=str(n)), "reason": "r"}) for n in range(9)]
        steps, executed, _llm = await run(calls, [SEARCH], max_steps=9)
        assert len(executed) == 5
        assert [s.abort_reason for s in steps if s.step_type == "error"] == ["same_tool_threshold"]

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

    def test_the_repeat_guard_compares_steps_and_ignores_the_order_inside_a_list(self):
        context = AgentContext(original_message="x")
        for number, tools in enumerate([[LIGHT, SEARCH], [SEARCH, LIGHT], [LIGHT, SEARCH]], start=1):
            for tool in tools:
                context.steps.append(AgentStep(step_number=number, step_type="tool_call", tool=tool, parameters={}))
        # The calls end on SEARCH, LIGHT, SEARCH: no call three times running.
        assert context.looping_tool(3) == LIGHT and context.detect_infinite_loop(3)
        assert context.count_tool_steps(LIGHT) == 3

    async def test_a_call_repeated_across_single_and_parallel_steps_is_stopped(self, run):
        """Alternating between the two shapes used to slip past both guards
        and ran on to the five-step limit."""
        single = json.dumps({**_call(SEARCH, query="a"), "reason": "r"})
        steps, executed, _llm = await run(
            [single, _parallel(_call(SEARCH, query="a"), _call(LIGHT)), single, ANSWER], [SEARCH, LIGHT])
        assert len(executed) == 4
        assert [(s.tool, s.abort_reason) for s in steps if s.step_type == "error"] == [(SEARCH, "loop_detected")]

    async def test_a_call_repeated_next_to_changing_siblings_is_stopped_and_named(self, run):
        lists = [_parallel(_call(LIGHT), _call(SEARCH, query=str(n))) for n in range(6)]
        steps, executed, _llm = await run(lists, [SEARCH, LIGHT])
        assert len(executed) == 6
        assert [(s.tool, s.abort_reason) for s in steps if s.step_type == "error"] == [(LIGHT, "loop_detected")]

    async def test_NEGATIVE_the_same_tool_with_other_arguments_in_between_is_no_loop(self, run):
        single = json.dumps({**_call(SEARCH, query="a"), "reason": "r"})
        steps, executed, _llm = await run(
            [single, _parallel(_call(SEARCH, query="b"), _call(LIGHT)), single, ANSWER], [SEARCH, LIGHT])
        assert len(executed) == 4 and steps[-1].content == "Fertig."
        assert not [s for s in steps if s.step_type == "error"]


class TestTheVerdictOnTheTurn:
    """`chat_handler` reads the loop's own abort off the steps (#1426)."""

    @staticmethod
    def _verdict(steps):
        from api.websocket.chat_handler import _failed_agent_actions, _note_agent_step

        outcomes, aborted, results = [], set(), []
        for step in steps:
            _note_agent_step(step, outcomes, aborted, results)
        return _failed_agent_actions(outcomes, aborted), aborted

    async def test_a_tool_that_worked_before_the_loop_abort_is_not_a_failed_action(self, run):
        """The abort reason sits on the `error` step. Read only from
        `tool_result` steps, it was never seen."""
        failed = {"success": False, "message": "kaputt", "action_taken": False}
        single = json.dumps({**_call(LIGHT), "reason": "r"})
        steps, executed, _llm = await run([single], [LIGHT], {LIGHT: [OK, failed]})
        assert len(executed) == 3 and _results(steps) == [(LIGHT, True), (LIGHT, False), (LIGHT, False)]
        assert self._verdict(steps) == ([], {LIGHT})

    async def test_NEGATIVE_a_tool_that_failed_without_an_abort_is_a_failed_action(self, run):
        failed = {"success": False, "message": "kaputt", "action_taken": False}
        steps, _executed, _llm = await run(
            [json.dumps({**_call(LIGHT), "reason": "r"}), ANSWER], [LIGHT], {LIGHT: failed})
        assert self._verdict(steps) == ([LIGHT], set())


class TestWhatTheListMayHold:
    async def test_unknown_tools_are_reported_by_name(self, run):
        steps, executed, _llm = await run(
            [_parallel(_call("nope.one"), _call("nope.two")), ANSWER], [LIGHT])
        assert executed == []
        errors = [s.content for s in steps if s.step_type == "error"]
        assert errors == ["Unbekanntes Tool: nope.one", "Unbekanntes Tool: nope.two"]
        assert steps[-1].content == "Fertig."

    async def test_a_model_fixed_on_unknown_tools_is_stopped(self, run):
        steps, executed, _llm = await run([_parallel(_call("nope.one"), _call("nope.two"))], [LIGHT])
        assert executed == []
        # One invalid attempt per step, three attempts, then the summary --
        # as on the single path, not "three wrong names in the first reply".
        assert len({s.step_number for s in steps if s.step_type == "error"}) == 3
        assert steps[-1].step_type == "final_answer"

    async def test_an_unknown_tool_next_to_valid_entries_is_named_and_they_run(self, run):
        for valid in ([_call(LIGHT)], [_call(LIGHT), _call(SEARCH)]):
            steps, executed, _llm = await run([_parallel(_call("nope.one"), *valid), ANSWER], [LIGHT, SEARCH])
            assert len(executed) == len(valid)
            assert [s.content for s in steps if s.step_type == "error"] == ["Unbekanntes Tool: nope.one"]
            assert steps[-1].content == "Fertig."

    async def test_a_malformed_entry_is_reported_by_shape_never_by_content(self, run):
        secret = "sehr private Nachricht"
        steps, _executed, _llm = await run(
            [_parallel({"tool": "relay", "parameters": {"message": secret}}, {"action": "x" * 500}), ANSWER], [LIGHT])
        errors = [s.content for s in steps if s.step_type == "error"]
        assert errors[0] == "Unbekanntes Tool: {parameters, tool}"
        assert not any(secret in e for e in errors) and all(len(e) < 120 for e in errors)

    @pytest.mark.parametrize("calls", [[_call(LIGHT)], [_call(LIGHT), _call(SEARCH)]])
    async def test_a_wrapped_final_answer_next_to_tool_calls_waits_for_their_results(self, run, calls):
        steps, executed, _llm = await run(
            [_parallel(*calls, {"action": "final_answer", "answer": "zu früh"}), ANSWER], [LIGHT, SEARCH])
        assert len(executed) == len(calls)
        assert [s.content for s in steps if s.step_type == "final_answer"] == ["Fertig."]

    async def test_a_top_level_action_next_to_a_runnable_list_does_not_stop_the_list(self, run):
        for extra in ({"action": "parallel"}, {"action": "final_answer", "answer": "zu früh"}):
            steps, executed, _llm = await run(
                [_parallel(_call(LIGHT), _call(SEARCH), **extra), ANSWER], [LIGHT, SEARCH])
            assert sorted(i["intent"] for i in executed) == sorted([LIGHT, SEARCH])
            assert steps[-1].content == "Fertig."

    async def test_a_top_level_answer_with_a_stray_list_is_still_the_answer(self, run):
        reply = json.dumps({"action": "final_answer", "answer": "Es ist 12 Uhr.", "actions": [{"tool": "x"}]})
        steps, executed, llm = await run([reply, ANSWER], [LIGHT])
        assert executed == [] and llm.calls == 1
        assert steps[-1].content == "Es ist 12 Uhr."

    async def test_a_top_level_call_with_a_stray_list_still_runs(self, run):
        reply = json.dumps({"action": LIGHT, "parameters": {}, "actions": [{"action": "nope"}]})
        _steps, executed, _llm = await run([reply, ANSWER], [LIGHT])
        assert [i["intent"] for i in executed] == [LIGHT]

    async def test_a_wrapped_final_answer_may_keep_its_text_at_the_top(self, run):
        reply = json.dumps({"actions": [{"action": "final_answer"}], "answer": "Es ist 12 Uhr."})
        steps, _executed, _llm = await run([reply], [LIGHT])
        assert steps[-1].content == "Es ist 12 Uhr."

    @pytest.mark.parametrize("bad", ["oops", ["a"], 7])
    async def test_parameters_that_are_no_object_do_not_run_the_tool_on_its_defaults(self, run, bad):
        single = json.dumps({"action": SCAN, "parameters": bad, "reason": "r"})
        steps, executed, _llm = await run([single, _parallel(_call(LIGHT), {"action": SCAN, "parameters": bad},
                                                              _call(SEARCH)), ANSWER], [SCAN, LIGHT, SEARCH])
        assert SCAN not in [i["intent"] for i in executed]
        assert sum(1 for s in steps if s.step_type == "error") == 2
        assert steps[-1].content == "Fertig."

    async def test_NEGATIVE_missing_parameters_are_no_parameters(self, run):
        _steps, executed, _llm = await run(
            [json.dumps({"action": LIGHT, "parameters": None, "reason": "r"}), ANSWER], [LIGHT])
        assert [i["parameters"] for i in executed] == [{}]

    async def test_a_top_level_action_that_is_no_string_does_not_end_the_turn(self, run):
        steps, executed, _llm = await run([json.dumps({"action": ["x"], "parameters": {}}), ANSWER], [LIGHT])
        assert executed == [] and steps[-1].content == "Fertig."

    async def test_a_preview_in_a_parallel_step_is_relayed_verbatim_and_ends_the_turn(self, run):
        steps, executed, llm = await run(
            [_parallel(_call(SEARCH), _call(LIGHT)), ANSWER], [SEARCH, LIGHT],
            {SEARCH: PREVIEW, LIGHT: ConnectionError("down")})
        # Nothing a sibling found: no call beyond the step itself.
        assert len(executed) == 2 and llm.calls == 1
        assert [s.step_type for s in steps][-2:] == ["final_answer", "paperless_confirm"]
        assert steps[-2].content == PREVIEW["message"]

    async def test_what_the_siblings_of_a_preview_found_is_told_before_it(self, run):
        """The turn ends on the preview, and a sibling is a request of its
        own: its result used to be dropped without a word."""
        found = {"success": True, "message": "3 Termine morgen", "action_taken": False}
        steps, _executed, llm = await run(
            [_parallel(_call(SEARCH), _call(LIGHT)), "Morgen stehen drei Termine an."], [SEARCH, LIGHT],
            {SEARCH: PREVIEW, LIGHT: found})
        assert llm.calls == 2
        assert steps[-2].content == "Morgen stehen drei Termine an.\n\n" + PREVIEW["message"]
        assert steps[-1].step_type == "paperless_confirm"
        # The model words the sibling; the preview itself never passes through it.
        assert "3 Termine morgen" in llm.prompts[-1] and PREVIEW["message"] not in llm.prompts[-1]
        assert prompt_manager.get("agent", "summary_preview_follows", lang="de") in llm.prompts[-1]

    async def test_a_preview_stands_alone_when_wording_the_siblings_fails(self, run):
        steps, _executed, _llm = await run(
            [_parallel(_call(SEARCH), _call(LIGHT)), ""], [SEARCH, LIGHT], {SEARCH: PREVIEW})
        assert steps[-2].content == PREVIEW["message"]

    async def test_every_preview_of_a_step_is_shown(self, run):
        other = {**PREVIEW, "message": "Vorschau: Titel C"}
        steps, _executed, llm = await run(
            [_parallel(_call(SEARCH), _call(LIGHT)), ANSWER], [SEARCH, LIGHT], {SEARCH: PREVIEW, LIGHT: other})
        assert llm.calls == 1
        assert steps[-2].content == PREVIEW["message"] + "\n\nVorschau: Titel C"
        assert [s.step_type for s in steps].count("paperless_confirm") == 1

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
            [{"action": "a.b"}, {"action": "a.b", "parameters": {}}, {"action": "a.b", "parameters": "oops"},
             {"action": "x"}, {"action": ["y"]}, 7, {"action": "final_answer", "answer": "hi"}], known.get)
        assert calls == [{"action": "mcp.a.b", "parameters": {}}]
        assert unknown == ["mcp.a.b (parameters: str)", "x", "{action}", "int"]
        assert final == {"action": "final_answer", "answer": "hi"}

    async def test_one_tool_failing_does_not_cost_the_other(self, run):
        steps, _executed, _llm = await run(
            [_parallel(_call(LIGHT), _call(SEARCH)), ANSWER], [LIGHT, SEARCH],
            {SEARCH: ConnectionError("down")})
        assert sorted(_results(steps)) == sorted([(LIGHT, True), (SEARCH, False)])


class TestAnUnparsableReplyGetsOneRetry:
    """A reply that does not parse costs one retry with its own nudge, like an
    empty one -- before, a single missing brace on step 1 ended the turn with
    the error text and no tool call (conversation bench 2026-12-22)."""

    BROKEN = '{"action": "' + SEARCH + '", "parameters": {"query": "a"}, "reason": "x"'

    async def test_the_retry_runs_the_tool(self, run):
        steps, executed, llm = await run([self.BROKEN, json.dumps(_call(SEARCH, query="a")), ANSWER], [SEARCH])
        assert [i["intent"] for i in executed] == [SEARCH]
        assert steps[-1].content == "Fertig."
        nudge = prompt_manager.get("agent", "retry_nudge_invalid_json", lang="de")
        assert nudge in llm.prompts[1]

    async def test_an_empty_reply_keeps_its_own_nudge(self, run):
        _steps, _executed, llm = await run(["", ANSWER], [SEARCH])
        assert prompt_manager.get("agent", "retry_nudge", lang="de") in llm.prompts[1]
        assert prompt_manager.get("agent", "retry_nudge_invalid_json", lang="de") not in llm.prompts[1]

    async def test_NEGATIVE_still_broken_after_the_retry_is_suppressed_not_shown(self, run):
        steps, executed, llm = await run([self.BROKEN, self.BROKEN], [SEARCH])
        assert executed == []
        assert llm.calls == 2  # one retry, not a loop
        assert steps[-1].content == prompt_manager.get("agent", "error_incomplete", lang="de")
        assert "{" not in steps[-1].content

    async def test_NEGATIVE_a_prose_reply_is_the_answer_without_a_retry(self, run):
        steps, executed, llm = await run(["Das Licht ist an."], [SEARCH])
        assert executed == []
        assert llm.calls == 1
        assert steps[-1].content == "Das Licht ist an."

    async def test_an_empty_retry_does_not_erase_the_first_reply(self, run):
        # Broken JSON, then nothing: the first reply still reaches the leak
        # guard (suppressed), it is not replaced by the empty retry.
        steps, _executed, llm = await run([self.BROKEN, ""], [SEARCH])
        assert llm.calls == 2
        assert steps[-1].reason == "Malformed JSON suppressed"

    def test_both_languages_carry_the_nudge(self):
        for lang in ("de", "en"):
            assert prompt_manager.get("agent", "retry_nudge_invalid_json", lang=lang).strip()
