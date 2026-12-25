"""
Tests for AgentService — ReAct Agent Loop for multi-step tool chaining.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.agent_service import (
    AgentContext,
    AgentService,
    AgentStep,
    _auto_attach_blobs,
    _extract_blobs,
    _is_empty_result,
    _parse_agent_json,
    _recover_send_email,
    _resolve_blobs,
    _serialize_for_prompt,
    _truncate,
    step_to_ws_message,
)
from services.agent_tools import AgentToolRegistry

# Shared mock: tests configure ``ollama.client.chat`` with their response
# sequences, but ``agent.run()`` calls ``agent_client.chat`` from
# ``get_agent_client()``.  The fixture below bridges the two by returning
# this shared mock whose ``.chat`` is wired up by ``_make_ollama_mock``.
_shared_agent_client = MagicMock()
_shared_agent_client.supports_native_tools = False


def _is_preselect_call(kwargs: dict) -> bool:
    """True when this ``chat()`` call is the agent's tool pre-selection
    step rather than a real ReAct step.

    ``_preselect_tools`` (fires when >6 tools are registered) sends a
    single ``role: user`` message; every real agent step sends
    ``[system, user]``. Test mocks use this to answer the pre-select call
    separately so it doesn't consume a scripted agent-step response.
    """
    messages = kwargs.get("messages") or []
    return bool(messages) and messages[0].get("role") == "user"


def _preselect_response():
    """An empty chat response — ``_preselect_tools`` treats it as a parse
    failure and falls back to using all tools."""
    resp = MagicMock()
    resp.message = MagicMock()
    resp.message.content = ""
    return resp


@pytest.fixture(autouse=True)
def _patch_get_agent_client(monkeypatch):
    """Prevent ``import ollama`` and bridge test mocks to agent_client."""
    _shared_agent_client.chat = AsyncMock(
        return_value=MagicMock(message=MagicMock(content="{}"))
    )
    monkeypatch.setattr(
        "services.agent_service.get_agent_client",
        lambda *a, **kw: (_shared_agent_client, "http://mock:11434"),
    )
    # Native-FC detection is now AgentService._should_use_native_fc(), which
    # reads ``agent_client.supports_native_tools``. The shared mock above
    # already pins that to False, so the ReAct path is exercised by default.


# ============================================================================
# Helper: collect all steps from the async generator
# ============================================================================

async def collect_steps(agent, **kwargs) -> list:
    steps = []
    async for step in agent.run(**kwargs):
        steps.append(step)
    return steps


@pytest.fixture
def recorded_outcomes(monkeypatch):
    """Outcomes run() reported to renfield_agent_outcome_total this test.

    The loop tests below drive the REAL exit branches; asserting the label
    there is what catches two swapped `trigger=` literals, which the unit
    tests on _build_summary_answer alone cannot.
    """
    seen: list[str] = []
    monkeypatch.setattr("utils.metrics.record_agent_outcome", seen.append)
    return seen


# ============================================================================
# Test _parse_agent_json
# ============================================================================

class TestParseAgentJson:
    """Test robust JSON parsing from LLM output."""

    @pytest.mark.unit
    def test_clean_json(self):
        raw = '{"action": "final_answer", "answer": "Hello"}'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["action"] == "final_answer"

    @pytest.mark.unit
    def test_markdown_code_block(self):
        raw = '```json\n{"action": "final_answer", "answer": "Hello"}\n```'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["action"] == "final_answer"

    @pytest.mark.unit
    def test_json_with_surrounding_text(self):
        raw = 'Here is my response: {"action": "final_answer", "answer": "Hello"} end.'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["action"] == "final_answer"

    @pytest.mark.unit
    def test_invalid_json_returns_none(self):
        raw = "This is just plain text without JSON."
        result = _parse_agent_json(raw)
        assert result is None

    @pytest.mark.unit
    def test_nested_json(self):
        raw = '{"action": "weather.get_current", "parameters": {"location": "Berlin"}, "reason": "test"}'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["action"] == "weather.get_current"
        assert result["parameters"]["location"] == "Berlin"

    @pytest.mark.unit
    def test_json_with_trailing_text(self):
        raw = '{"action": "final_answer", "answer": "Done"} some trailing text'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["action"] == "final_answer"

    @pytest.mark.unit
    def test_empty_string(self):
        assert _parse_agent_json("") is None

    @pytest.mark.unit
    def test_whitespace_only(self):
        assert _parse_agent_json("   \n  ") is None

    @pytest.mark.unit
    def test_deeply_nested_json_with_arrays(self):
        """Test parsing JSON with nested objects inside arrays (e.g. send_email with attachments)."""
        raw = json.dumps({
            "action": "mcp.email.send_email",
            "parameters": {
                "account": "primary",
                "to": "test@example.com",
                "subject": "Invoices",
                "body": "Here are your invoices.",
                "attachments": [
                    {"filename": "invoice1.pdf", "mime_type": "application/pdf", "content_base64": "$blob:step2_content_base64"},
                    {"filename": "invoice2.pdf", "mime_type": "application/pdf", "content_base64": "$blob:step3_content_base64"},
                ]
            },
            "reason": "Send the two invoices"
        })
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["action"] == "mcp.email.send_email"
        assert len(result["parameters"]["attachments"]) == 2
        assert result["parameters"]["attachments"][0]["filename"] == "invoice1.pdf"

    @pytest.mark.unit
    def test_literal_newlines_in_string_value(self):
        """Qwen3 emits literal newlines inside JSON strings — these must be escaped."""
        raw = '{"action": "final_answer", "answer": "Line 1\nLine 2"}'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["action"] == "final_answer"
        assert result["answer"] == "Line 1\nLine 2"

    @pytest.mark.unit
    def test_literal_tabs_in_string_value(self):
        """Literal tabs inside JSON strings should be escaped."""
        raw = '{"action": "final_answer", "answer": "Col1\tCol2"}'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["answer"] == "Col1\tCol2"

    @pytest.mark.unit
    def test_multiline_release_list(self):
        """Realistic scenario: 21-entry release list with literal newlines between entries."""
        entries = [f"[{i}] Release {i} | FAILED | 2026-02-{i:02d} | ID: Applications/Release{i}" for i in range(1, 22)]
        answer = "\n".join(entries)
        raw = '{"action": "final_answer", "answer": "' + answer + '"}'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["action"] == "final_answer"
        assert "[21]" in result["answer"]
        assert result["answer"].count("\n") == 20

    @pytest.mark.unit
    def test_deeply_nested_json_with_surrounding_text(self):
        """Deeply nested JSON embedded in text should still be parsed."""
        inner = json.dumps({
            "action": "mcp.email.send_email",
            "parameters": {
                "account": "test",
                "to": "a@b.com",
                "subject": "Test",
                "body": "Hello",
                "attachments": [{"filename": "f.pdf", "content_base64": "$blob:step1_content_base64"}]
            },
            "reason": "test"
        })
        raw = f"Here is my response: {inner} That's all."
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["action"] == "mcp.email.send_email"
        assert len(result["parameters"]["attachments"]) == 1

    # A German quotation closed with an ASCII quote ends the JSON string early.

    @pytest.mark.unit
    def test_german_quote_closed_with_ascii_quote_is_repaired(self):
        raw = '{"action": "final_answer", "answer": "Er fragte: „Hast du was gefangen?" und ging."}'
        with pytest.raises(json.JSONDecodeError):
            json.loads(raw)  # negative control: the input really is broken JSON

        result = _parse_agent_json(raw)

        assert result == {
            "action": "final_answer",
            "answer": "Er fragte: „Hast du was gefangen?“ und ging.",
        }

    @pytest.mark.unit
    def test_german_quote_repair_also_inside_a_code_fence(self):
        raw = '```json\n{"action": "final_answer", "answer": "Sie sagte „Ja" dazu."}\n```'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["answer"] == "Sie sagte „Ja“ dazu."

    @pytest.mark.unit
    def test_german_quote_repair_with_a_raw_line_break_in_the_answer(self):
        """Both defects at once: the stray quote and an unescaped newline."""
        raw = '{"action": "final_answer", "answer": "Sie sagte „Ja" dazu.\nDann ging sie."}'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["answer"] == "Sie sagte „Ja“ dazu.\nDann ging sie."

    @pytest.mark.unit
    def test_german_quote_repair_does_not_override_the_brace_method(self):
        """The repair is the LAST resort. Here the ASCII quote is the real end of
        the string and junk follows; the brace-counting method already reads the
        object correctly, and requoting first would pull the junk into the answer."""
        raw = '{"action":"final_answer","answer":"Er sagte „Ja"}"}'
        assert _parse_agent_json(raw) == {"action": "final_answer", "answer": "Er sagte „Ja"}

    @pytest.mark.unit
    def test_german_quote_repair_leaves_an_escaped_quote_alone(self):
        raw = '```json\n{"action": "final_answer", "answer": "Er sagte „Hallo\\" und „Tschuess" dann."}\n```'
        result = _parse_agent_json(raw)
        assert result is not None
        assert result["answer"] == 'Er sagte „Hallo" und „Tschuess“ dann.'

    @pytest.mark.unit
    def test_valid_json_with_german_quotes_is_left_alone(self):
        """Properly closed „…“ parses on the first attempt and stays as written."""
        raw = json.dumps(
            {"action": "final_answer", "answer": "Er sagte „Nein“ und dann \"doch\"."},
            ensure_ascii=False,
        )
        assert _parse_agent_json(raw)["answer"] == "Er sagte „Nein“ und dann \"doch\"."

    @pytest.mark.unit
    def test_german_quote_repair_never_reaches_across_a_line(self):
        """An opening mark with no closing mark on its line is not paired with a
        JSON delimiter further down: the pattern stops at the line end."""
        from services.agent_service import _GERMAN_QUOTE_ASCII_CLOSE

        text = 'eine Zeile mit „offenem Zitat\nund "hier" erst die naechste'
        assert _GERMAN_QUOTE_ASCII_CLOSE.sub(r"„\1“", text) == text
        long_run = "„" + "x" * 301 + '"'
        assert _GERMAN_QUOTE_ASCII_CLOSE.sub(r"„\1“", long_run) == long_run


# ============================================================================
# Test _truncate
# ============================================================================

class TestTruncate:

    @pytest.mark.unit
    def test_short_text(self):
        assert _truncate("Hello", 2000) == "Hello"

    @pytest.mark.unit
    def test_exact_length(self):
        text = "a" * 2000
        assert _truncate(text, 2000) == text

    @pytest.mark.unit
    def test_long_text(self):
        text = "a" * 3000
        result = _truncate(text, 2000)
        assert len(result) == 2003  # 2000 + "..."
        assert result.endswith("...")


# ============================================================================
# Test _serialize_for_prompt
# ============================================================================

class TestSerializeForPrompt:
    """Test structured data serialization for LLM prompt."""

    @pytest.mark.unit
    def test_none_returns_empty(self):
        assert _serialize_for_prompt(None) == ""

    @pytest.mark.unit
    def test_dict_to_json(self):
        data = {"temperature": 12, "unit": "C"}
        result = _serialize_for_prompt(data)
        assert json.loads(result) == data

    @pytest.mark.unit
    def test_list_to_json(self):
        data = [{"id": 1}, {"id": 2}]
        result = _serialize_for_prompt(data)
        assert json.loads(result) == data

    @pytest.mark.unit
    def test_mcp_wrapper_unwrap(self):
        """MCP format [{"type": "text", "text": "..."}] is unwrapped."""
        inner = {"result": "success", "count": 5}
        data = [{"type": "text", "text": json.dumps(inner)}]
        result = _serialize_for_prompt(data)
        assert json.loads(result) == inner

    @pytest.mark.unit
    def test_mcp_wrapper_plain_text(self):
        """MCP text that isn't JSON is returned as-is."""
        data = [{"type": "text", "text": "Just a string result"}]
        result = _serialize_for_prompt(data)
        assert result == "Just a string result"

    @pytest.mark.unit
    def test_no_budget_returns_full(self):
        data = {"key": "x" * 1000}
        result = _serialize_for_prompt(data, budget_chars=0)
        assert len(result) > 1000

    @pytest.mark.unit
    def test_list_budget_reduces_items(self):
        """Lists over budget are reduced by item count."""
        data = [{"id": i, "name": f"item_{i}"} for i in range(100)]
        result = _serialize_for_prompt(data, budget_chars=200)
        assert "showing" in result
        assert len(result) < 300

    @pytest.mark.unit
    def test_dict_budget_removes_fields(self):
        """Dicts over budget have largest fields removed."""
        data = {"small": "x", "large": "y" * 5000}
        result = _serialize_for_prompt(data, budget_chars=100)
        assert "fields omitted" in result
        assert "large" in result  # mentioned in omitted list

    @pytest.mark.unit
    def test_tool_result_budget_chars_on_context(self):
        """AgentContext.tool_result_budget_chars defaults to 0."""
        ctx = AgentContext(original_message="test")
        assert ctx.tool_result_budget_chars == 0


# ============================================================================
# Test _extract_blobs / _resolve_blobs
# ============================================================================

class TestExtractBlobs:

    @pytest.mark.unit
    def test_extracts_content_base64(self):
        blob_store = {}
        data = {"id": 1, "filename": "test.pdf", "content_base64": "A" * 600}
        result = _extract_blobs(data, 2, blob_store)
        assert result["content_base64"] == "$blob:step2_content_base64"
        assert "$blob:step2_content_base64" in blob_store
        assert blob_store["$blob:step2_content_base64"] == "A" * 600
        assert "_content_base64_size" in result

    @pytest.mark.unit
    def test_ignores_small_values(self):
        blob_store = {}
        data = {"id": 1, "content_base64": "short"}
        result = _extract_blobs(data, 1, blob_store)
        assert result["content_base64"] == "short"
        assert len(blob_store) == 0

    @pytest.mark.unit
    def test_handles_nested_json_in_text(self):
        """MCP raw_data format: {"type": "text", "text": "<json>"}"""
        blob_store = {}
        inner_json = json.dumps({"id": 1, "content_base64": "X" * 600})
        data = [{"type": "text", "text": inner_json}]
        result = _extract_blobs(data, 3, blob_store)
        # List index appended: step3_0
        assert "$blob:step3_0_content_base64" in blob_store
        parsed_text = json.loads(result[0]["text"])
        assert parsed_text["content_base64"] == "$blob:step3_0_content_base64"

    @pytest.mark.unit
    def test_no_blobs_passes_through(self):
        blob_store = {}
        data = {"id": 1, "title": "Normal result"}
        result = _extract_blobs(data, 1, blob_store)
        assert result == data
        assert len(blob_store) == 0

    @pytest.mark.unit
    def test_handles_list_input(self):
        blob_store = {}
        data = [{"content_base64": "B" * 600}, {"content_base64": "C" * 600}]
        _result = _extract_blobs(data, 5, blob_store)
        assert len(blob_store) == 2


class TestResolveBlobs:

    @pytest.mark.unit
    def test_resolves_string_reference(self):
        blob_store = {"$blob:step2_content_base64": "ACTUAL_DATA"}
        params = {"attachments": [{"content_base64": "$blob:step2_content_base64", "filename": "test.pdf"}]}
        result = _resolve_blobs(params, blob_store)
        assert result["attachments"][0]["content_base64"] == "ACTUAL_DATA"
        assert result["attachments"][0]["filename"] == "test.pdf"

    @pytest.mark.unit
    def test_no_refs_passes_through(self):
        blob_store = {}
        params = {"to": "a@b.com", "subject": "Test"}
        result = _resolve_blobs(params, blob_store)
        assert result == params

    @pytest.mark.unit
    def test_unknown_ref_passes_through(self):
        blob_store = {}
        params = {"content_base64": "$blob:step99_content_base64"}
        result = _resolve_blobs(params, blob_store)
        assert result["content_base64"] == "$blob:step99_content_base64"

    @pytest.mark.unit
    def test_resolves_nested_deeply(self):
        blob_store = {"$blob:step1_content_base64": "DATA"}
        params = {"items": [{"nested": {"content_base64": "$blob:step1_content_base64"}}]}
        result = _resolve_blobs(params, blob_store)
        assert result["items"][0]["nested"]["content_base64"] == "DATA"


class TestAgentContextBlobStore:

    @pytest.mark.unit
    def test_blob_store_initialized_empty(self):
        ctx = AgentContext(original_message="test")
        assert ctx.blob_store == {}

    @pytest.mark.unit
    def test_blob_store_persists_across_steps(self):
        ctx = AgentContext(original_message="test")
        ctx.blob_store["$blob:step1_content_base64"] = "DATA1"
        ctx.blob_store["$blob:step2_content_base64"] = "DATA2"
        assert len(ctx.blob_store) == 2


# ============================================================================
# Test AgentContext
# ============================================================================

class TestAgentContext:

    @pytest.mark.unit
    def test_empty_history_prompt(self):
        ctx = AgentContext(original_message="test")
        assert ctx.build_history_prompt() == ""

    @pytest.mark.unit
    def test_sliding_window_limits_steps(self):
        """Context sliding window should limit steps included in prompt."""
        ctx = AgentContext(original_message="test")

        # Add more steps than MAX_HISTORY_STEPS (20)
        for i in range(25):
            ctx.steps.append(AgentStep(
                step_number=i,
                step_type="tool_call",
                tool=f"tool_{i}",
                parameters={"id": i}
            ))

        prompt = ctx.build_history_prompt()
        # Should only include last 20 steps (MAX_HISTORY_STEPS)
        assert "tool_0" not in prompt
        assert "tool_4" not in prompt  # First 5 should be excluded
        assert "tool_5" in prompt or "tool_6" in prompt  # Later ones included
        assert "tool_24" in prompt  # Last one definitely included

    @pytest.mark.unit
    def test_detect_infinite_loop_no_repetition(self):
        """No infinite loop when different tools are called."""
        ctx = AgentContext(original_message="test")
        ctx.steps.append(AgentStep(step_number=1, step_type="tool_call", tool="tool_a", parameters={"x": 1}))
        ctx.steps.append(AgentStep(step_number=2, step_type="tool_call", tool="tool_b", parameters={"x": 2}))
        ctx.steps.append(AgentStep(step_number=3, step_type="tool_call", tool="tool_c", parameters={"x": 3}))

        assert ctx.detect_infinite_loop(min_repetitions=3) is False

    @pytest.mark.unit
    def test_detect_infinite_loop_with_repetition(self):
        """Infinite loop detected when same tool+params called repeatedly."""
        ctx = AgentContext(original_message="test")
        # Same tool with same parameters 3 times
        for i in range(3):
            ctx.steps.append(AgentStep(
                step_number=i,
                step_type="tool_call",
                tool="weather.get_current",
                parameters={"location": "Berlin"}
            ))

        assert ctx.detect_infinite_loop(min_repetitions=3) is True

    @pytest.mark.unit
    def test_detect_infinite_loop_different_params(self):
        """No infinite loop when same tool but different params."""
        ctx = AgentContext(original_message="test")
        ctx.steps.append(AgentStep(step_number=1, step_type="tool_call", tool="weather.get_current", parameters={"location": "Berlin"}))
        ctx.steps.append(AgentStep(step_number=2, step_type="tool_call", tool="weather.get_current", parameters={"location": "Munich"}))
        ctx.steps.append(AgentStep(step_number=3, step_type="tool_call", tool="weather.get_current", parameters={"location": "Hamburg"}))

        assert ctx.detect_infinite_loop(min_repetitions=3) is False

    @pytest.mark.unit
    def test_detect_infinite_loop_not_enough_calls(self):
        """No loop detected if fewer calls than threshold."""
        ctx = AgentContext(original_message="test")
        ctx.steps.append(AgentStep(step_number=1, step_type="tool_call", tool="tool_a", parameters={}))
        ctx.steps.append(AgentStep(step_number=2, step_type="tool_call", tool="tool_a", parameters={}))

        assert ctx.detect_infinite_loop(min_repetitions=3) is False

    @pytest.mark.unit
    def test_record_invalid_tool_counts_and_totals(self):
        """record_invalid_tool tracks per-name counts and returns the running total.

        Invalid-tool attempts are `error` steps, invisible to detect_infinite_loop
        (which only inspects executed tool_call steps). Without this counter an
        agent fixated on an unregistered tool (e.g. one pre-selection pruned)
        spins to max_steps producing nothing. See _INVALID_TOOL_ABORT_THRESHOLD.
        """
        from services.agent_service import _INVALID_TOOL_ABORT_THRESHOLD

        ctx = AgentContext(original_message="test")
        assert ctx.invalid_tool_attempts == {}

        # detect_infinite_loop must NOT catch these (they never execute):
        for _ in range(5):
            ctx.steps.append(AgentStep(step_number=1, step_type="error", tool="mcp.konfigure.list_aktivities"))
        assert ctx.detect_infinite_loop(min_repetitions=3) is False

        # The dedicated counter does, and reaches the abort threshold.
        total = 0
        for _ in range(_INVALID_TOOL_ABORT_THRESHOLD):
            total = ctx.record_invalid_tool("mcp.konfigure.list_aktivities")
        assert total == _INVALID_TOOL_ABORT_THRESHOLD
        assert total >= _INVALID_TOOL_ABORT_THRESHOLD  # loop would abort here

    @pytest.mark.unit
    def test_record_invalid_tool_total_across_different_names(self):
        """The abort total spans different invalid names, not just repeats of one."""
        ctx = AgentContext(original_message="test")
        ctx.record_invalid_tool("foo")
        ctx.record_invalid_tool("bar")
        total = ctx.record_invalid_tool("baz")
        assert total == 3
        assert ctx.invalid_tool_attempts == {"foo": 1, "bar": 1, "baz": 1}

    @pytest.mark.unit
    def test_history_prompt_with_steps(self):
        ctx = AgentContext(original_message="test")
        ctx.steps.append(AgentStep(
            step_number=1,
            step_type="tool_call",
            tool="weather.get_current",
            parameters={"location": "Berlin"}
        ))
        ctx.steps.append(AgentStep(
            step_number=1,
            step_type="tool_result",
            content="12°C, bewölkt",
            tool="weather.get_current",
            success=True,
        ))

        prompt = ctx.build_history_prompt()
        assert "BISHERIGE SCHRITTE" in prompt
        assert "weather.get_current" in prompt
        assert "Berlin" in prompt
        assert "12°C" in prompt

    @pytest.mark.unit
    def test_history_prompt_truncates_results(self):
        ctx = AgentContext(original_message="test")
        ctx.steps.append(AgentStep(
            step_number=1,
            step_type="tool_result",
            content="x" * 10000,
            tool="test",
            success=True,
        ))

        prompt = ctx.build_history_prompt()
        # Result should be truncated to 8000 chars in the prompt
        assert len(prompt) < 8200


# ============================================================================
# Test step_to_ws_message
# ============================================================================

class TestStepToWsMessage:

    @pytest.mark.unit
    def test_thinking_step(self):
        step = AgentStep(step_number=0, step_type="thinking", content="Analysiere...")
        msg = step_to_ws_message(step)
        assert msg["type"] == "agent_thinking"
        assert msg["step"] == 0
        assert msg["content"] == "Analysiere..."

    @pytest.mark.unit
    def test_tool_call_step(self):
        step = AgentStep(
            step_number=1, step_type="tool_call",
            tool="weather.get_current",
            parameters={"location": "Berlin"},
            reason="Hole Wetterdaten"
        )
        msg = step_to_ws_message(step)
        assert msg["type"] == "agent_tool_call"
        assert msg["tool"] == "weather.get_current"
        assert msg["parameters"]["location"] == "Berlin"
        assert msg["reason"] == "Hole Wetterdaten"

    @pytest.mark.unit
    def test_tool_result_step(self):
        step = AgentStep(
            step_number=1, step_type="tool_result",
            tool="weather.get_current",
            content="12°C", success=True,
            data={"temperature": 12}
        )
        msg = step_to_ws_message(step)
        assert msg["type"] == "agent_tool_result"
        assert msg["success"] is True
        assert msg["message"] == "12°C"
        assert json.loads(msg["data"])["temperature"] == 12

    @pytest.mark.unit
    def test_final_answer_step(self):
        step = AgentStep(step_number=2, step_type="final_answer", content="Es sind 12°C.")
        msg = step_to_ws_message(step)
        assert msg["type"] == "stream"
        assert msg["content"] == "Es sind 12°C."

    @pytest.mark.unit
    def test_error_step(self):
        step = AgentStep(step_number=1, step_type="error", content="Fehler!", tool="bad_tool")
        msg = step_to_ws_message(step)
        assert msg["type"] == "agent_tool_result"
        assert msg["success"] is False


# ============================================================================
# Test AgentService.run() — Core Agent Loop
# ============================================================================

def _make_mock_mcp_manager():
    """Create a mock MCP manager with standard HA tools for agent tests."""
    mock_mcp = MagicMock()
    tools = []
    for name, desc in [
        ("mcp.homeassistant.turn_on", "Turn on a device"),
        ("mcp.homeassistant.turn_off", "Turn off a device"),
        ("mcp.homeassistant.get_state", "Get device state"),
        ("mcp.weather.get_current", "Get current weather"),
    ]:
        mock_tool = MagicMock()
        mock_tool.namespaced_name = name
        mock_tool.description = desc
        mock_tool.input_schema = {
            "properties": {"entity_id": {"type": "string", "description": "Entity ID"}},
            "required": ["entity_id"],
        }
        tools.append(mock_tool)
    mock_mcp.get_all_tools.return_value = tools
    return mock_mcp


class TestAgentServiceRun:
    """Test the Agent Loop with mocked OllamaService and ActionExecutor."""

    def _make_registry(self, tools=None):
        """Create a tool registry with MCP tools."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        return registry

    def _make_ollama_mock(self, responses):
        """
        Create a mock OllamaService whose client.chat() returns
        successive JSON responses.

        The agent loop now runs a tool pre-selection LLM call before the
        real ReAct steps (``_preselect_tools``, fires when >6 tools are
        registered). That call uses a single ``role: user`` message,
        whereas every real agent step sends ``[system, user]``. Pre-select
        calls are answered separately and do NOT consume the ``responses``
        sequence, so the test's response list maps 1:1 onto agent steps
        exactly as it did before pre-selection existed.
        """
        ollama = MagicMock()
        ollama.client = MagicMock()

        call_count = 0

        async def mock_chat(**kwargs):
            nonlocal call_count
            messages = kwargs.get("messages") or []
            is_preselect = bool(messages) and messages[0].get("role") == "user"
            resp = MagicMock()
            resp.message = MagicMock()
            if is_preselect:
                # Return an empty string → _preselect_tools treats it as a
                # parse failure and falls back to all tools. No response is
                # consumed from the agent-step sequence.
                resp.message.content = ""
                return resp
            idx = min(call_count, len(responses) - 1)
            call_count += 1
            resp.message.content = responses[idx]
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat
        return ollama

    def _make_executor_mock(self, results=None):
        """Create a mock ActionExecutor."""
        executor = AsyncMock()
        if results:
            executor.execute = AsyncMock(side_effect=results)
        else:
            executor.execute = AsyncMock(return_value={
                "success": True,
                "message": "Aktion ausgeführt",
                "action_taken": True,
            })
        return executor

    @pytest.mark.unit
    async def test_direct_final_answer(self):
        """LLM immediately returns final_answer — should yield thinking + final_answer."""
        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            '{"action": "final_answer", "answer": "Hallo!", "reason": "Einfache Frage"}'
        ])
        executor = self._make_executor_mock()

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Hallo", ollama=ollama, executor=executor
        )

        step_types = [s.step_type for s in steps]
        assert "thinking" in step_types
        assert "final_answer" in step_types
        assert steps[-1].content == "Hallo!"

    @pytest.mark.unit
    async def test_one_tool_then_answer(self):
        """LLM calls one tool, then gives final answer."""
        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            '{"action": "mcp.homeassistant.get_state", "parameters": {"entity_id": "sensor.temp"}, "reason": "Check temp"}',
            '{"action": "final_answer", "answer": "Es sind 22°C.", "reason": "Done"}'
        ])
        executor = self._make_executor_mock([
            {"success": True, "message": "22°C", "action_taken": True}
        ])

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Wie warm ist es?", ollama=ollama, executor=executor
        )

        step_types = [s.step_type for s in steps]
        assert "thinking" in step_types
        assert "tool_call" in step_types
        assert "tool_result" in step_types
        assert "final_answer" in step_types

        # Check tool call details
        tool_call = next(s for s in steps if s.step_type == "tool_call")
        assert tool_call.tool == "mcp.homeassistant.get_state"
        assert tool_call.parameters["entity_id"] == "sensor.temp"

        # Check final answer
        final = next(s for s in steps if s.step_type == "final_answer")
        assert "22°C" in final.content

    @pytest.mark.unit
    async def test_invalid_tool_continues_loop(self):
        """LLM calls an invalid tool — error is recorded, loop continues."""
        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            '{"action": "nonexistent.tool", "parameters": {}, "reason": "test"}',
            '{"action": "final_answer", "answer": "Fallback answer", "reason": "Recovered"}'
        ])
        executor = self._make_executor_mock()

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Test invalid tool", ollama=ollama, executor=executor
        )

        step_types = [s.step_type for s in steps]
        assert "error" in step_types
        assert "final_answer" in step_types

        error_step = next(s for s in steps if s.step_type == "error")
        assert "nonexistent.tool" in error_step.content

    @pytest.mark.unit
    async def test_json_parse_failure_returns_raw_text(self):
        """When LLM returns non-JSON, raw text becomes the final answer."""
        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            "Ich weiß die Antwort nicht, hier ist etwas Text."
        ])
        executor = self._make_executor_mock()

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Some question", ollama=ollama, executor=executor
        )

        final = steps[-1]
        assert final.step_type == "final_answer"
        assert "Antwort nicht" in final.content or len(final.content) > 0

    @pytest.mark.unit
    async def test_max_steps_reached(self, recorded_outcomes):
        """When max steps are exhausted, LLM summarizes collected results."""
        registry = self._make_registry()

        # LLM keeps calling tools, then on the summary call returns natural language
        call_count = 0

        ollama = MagicMock()
        ollama.client = MagicMock()

        async def mock_chat(**kwargs):
            nonlocal call_count
            call_count += 1
            resp = MagicMock()
            resp.message = MagicMock()
            # First calls: tool actions. Later call: summary.
            messages = kwargs.get("messages", [])
            user_content = messages[-1].get("content", "") if messages else ""
            if "Fasse die Ergebnisse" in user_content:
                resp.message.content = "Die Temperatur beträgt 22°C."
            else:
                resp.message.content = '{"action": "mcp.homeassistant.get_state", "parameters": {"entity_id": "sensor.temp"}, "reason": "Check"}'
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat
        executor = self._make_executor_mock([
            {"success": True, "message": "22°C", "action_taken": True}
        ] * 10)

        agent = AgentService(registry, max_steps=2)
        steps = await collect_steps(
            agent, message="Infinite loop test", ollama=ollama, executor=executor
        )

        # Should end with a final_answer from LLM summary
        assert steps[-1].step_type == "final_answer"
        assert "22°C" in steps[-1].content
        assert recorded_outcomes == ["summary_max_steps"]

    @pytest.mark.unit
    async def test_tool_execution_error(self):
        """Tool execution raises exception — error is caught and loop continues."""
        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            '{"action": "mcp.homeassistant.turn_on", "parameters": {"entity_id": "light.test"}, "reason": "Turn on"}',
            '{"action": "final_answer", "answer": "Fehler beim Einschalten.", "reason": "Error"}'
        ])
        executor = self._make_executor_mock()
        executor.execute = AsyncMock(side_effect=[
            Exception("Connection refused"),
            {"success": True, "message": "OK", "action_taken": True},
        ])

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Schalte Licht ein", ollama=ollama, executor=executor
        )

        # Tool result should show failure
        tool_results = [s for s in steps if s.step_type == "tool_result"]
        assert len(tool_results) == 1
        assert tool_results[0].success is False
        assert "Connection refused" in tool_results[0].content

    @pytest.mark.unit
    async def test_llm_call_exception(self):
        """LLM call raises exception — error + fallback answer yielded."""
        registry = self._make_registry()
        ollama = MagicMock()
        ollama.client = MagicMock()

        async def failing_chat(**kwargs):
            raise RuntimeError("Model not loaded")

        ollama.client.chat = failing_chat
        _shared_agent_client.chat = failing_chat
        executor = self._make_executor_mock()

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Test error", ollama=ollama, executor=executor
        )

        step_types = [s.step_type for s in steps]
        assert "error" in step_types
        assert "final_answer" in step_types
        assert "Fehler" in steps[-1].content

    @pytest.mark.unit
    async def test_step_timeout(self, recorded_outcomes):
        """Per-step timeout — should yield error + summary answer."""
        registry = self._make_registry()
        ollama = MagicMock()
        ollama.client = MagicMock()

        call_count = 0

        async def slow_then_fast_chat(**kwargs):
            nonlocal call_count
            messages = kwargs.get("messages", [])
            # The tool pre-selection call (single user message) must return
            # fast — otherwise it eats the slow path meant for agent step 1.
            if messages and messages[0].get("role") == "user":
                resp = MagicMock()
                resp.message = MagicMock()
                resp.message.content = ""
                return resp
            call_count += 1
            # First agent step is slow (triggers timeout), summary is fast.
            user_content = messages[-1].get("content", "") if messages else ""
            if "Fasse die Ergebnisse" in user_content or call_count > 1:
                resp = MagicMock()
                resp.message = MagicMock()
                resp.message.content = "Zusammenfassung."
                return resp
            await asyncio.sleep(10)  # Very slow — will timeout

        ollama.client.chat = slow_then_fast_chat
        _shared_agent_client.chat = slow_then_fast_chat
        executor = self._make_executor_mock()

        agent = AgentService(registry, max_steps=5, step_timeout=0.1)
        steps = await collect_steps(
            agent, message="Timeout test", ollama=ollama, executor=executor
        )

        step_types = [s.step_type for s in steps]
        assert "error" in step_types
        assert "final_answer" in step_types
        assert recorded_outcomes == ["summary_timeout_step"]

    @pytest.mark.unit
    async def test_conversation_history_excluded_from_agent(self):
        """Agent loop ignores conversation history to prevent pollution."""
        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            '{"action": "final_answer", "answer": "OK", "reason": "Done"}'
        ])
        executor = self._make_executor_mock()

        history = [
            {"role": "user", "content": "Was ist das Wetter?"},
            {"role": "assistant", "content": "Es sind 15°C in Berlin."},
        ]

        agent = AgentService(registry, max_steps=5)

        # Capture the chat call to verify history is not in prompt.
        # Only record real agent-step calls ([system, user]); the tool
        # pre-selection call sends a lone user message and would shift the
        # indices / break the messages[1] lookup below.
        chat_calls = []
        original_chat = ollama.client.chat

        async def capturing_chat(**kwargs):
            messages = kwargs.get("messages") or []
            if messages and messages[0].get("role") == "system":
                chat_calls.append(kwargs)
            return await original_chat(**kwargs)

        ollama.client.chat = capturing_chat
        _shared_agent_client.chat = capturing_chat

        _steps = await collect_steps(
            agent, message="Und morgen?", ollama=ollama, executor=executor,
            conversation_history=history
        )

        assert len(chat_calls) >= 1
        prompt_content = chat_calls[0]["messages"][1]["content"]
        # With 32k context, conversation history IS included for follow-up references
        assert "KONVERSATIONS-KONTEXT" in prompt_content
        assert "Was ist das Wetter?" in prompt_content

    async def _capture_prompt(self, history):
        """Run one agent turn with the given history and return the rendered prompt."""
        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            '{"action": "final_answer", "answer": "OK", "reason": "Done"}'
        ])
        executor = self._make_executor_mock()

        # Only capture real agent-step calls ([system, user]); the tool
        # pre-selection call sends a lone user message.
        chat_calls = []
        original_chat = ollama.client.chat

        async def capturing_chat(**kwargs):
            messages = kwargs.get("messages") or []
            if messages and messages[0].get("role") == "system":
                chat_calls.append(kwargs)
            return await original_chat(**kwargs)

        ollama.client.chat = capturing_chat
        _shared_agent_client.chat = capturing_chat

        agent = AgentService(registry, max_steps=5)
        await collect_steps(
            agent,
            message="Bitte das Dokument erneut hochladen",
            ollama=ollama,
            executor=executor,
            conversation_history=history,
        )
        assert chat_calls, "Expected at least one LLM call"
        return chat_calls[0]["messages"][1]["content"]

    @staticmethod
    def _has_failed_action_marker(prompt: str) -> bool:
        """True when a conversation-history entry actually carries the
        failed-action marker.

        The marker token also appears once verbatim in the prompt's
        instructional HINWEIS/NOTE text ("... die mit
        [VORHERIGE_FEHLGESCHLAGENE_AKTION] beginnen ..."), so a plain
        substring check yields a false positive on every prompt. The
        instructional line uses the phrase "mit <marker> beginnen"; a real
        marked history entry has the marker immediately followed by a space
        and the failure text. Distinguish on that: count occurrences NOT
        preceded by "mit " / "with ".
        """
        marker = "[VORHERIGE_FEHLGESCHLAGENE_AKTION]"
        idx = 0
        while True:
            idx = prompt.find(marker, idx)
            if idx == -1:
                return False
            preceding = prompt[max(0, idx - 5):idx]
            if not preceding.endswith(("mit ", "with ")):
                return True
            idx += len(marker)

    @pytest.mark.unit
    async def test_failed_action_history_marker_present(self):
        """Prior assistant turn with action_success=False is marked in conv_context.

        Regression guard for the ``stale 403`` bug: without the marker the LLM
        treats the persisted error as the current state and short-circuits to
        final_answer on the next turn instead of retrying the tool.
        """
        history = [
            {"role": "user", "content": "Lade das Dokument hoch"},
            {
                "role": "assistant",
                "content": "Fehler beim Hochladen: 403 Forbidden.",
                "metadata": {"intent": "documents", "action_success": False},
            },
        ]
        prompt_content = await self._capture_prompt(history)
        assert self._has_failed_action_marker(prompt_content)
        # The historical failure text is still visible (marker does not drop context)
        assert "403" in prompt_content

    @pytest.mark.unit
    async def test_successful_action_history_unmarked(self):
        """Successful prior turns must NOT carry the failed-action marker."""
        history = [
            {"role": "user", "content": "Suche nach Rechnungen"},
            {
                "role": "assistant",
                "content": "5 Rechnungen gefunden.",
                "metadata": {"intent": "documents", "action_success": True},
            },
        ]
        prompt_content = await self._capture_prompt(history)
        assert not self._has_failed_action_marker(prompt_content)

    @pytest.mark.unit
    async def test_history_without_metadata_unmarked(self):
        """Entries that predate the metadata contract (no metadata key) stay unmarked."""
        history = [
            {"role": "user", "content": "Wie ist das Wetter?"},
            {"role": "assistant", "content": "15°C in Berlin."},
        ]
        prompt_content = await self._capture_prompt(history)
        assert not self._has_failed_action_marker(prompt_content)

    @pytest.mark.unit
    async def test_payload_level_tool_failure_reaches_the_marker(self):
        """#1367 — the WHOLE chain, not just its last link.

        The marker test above starts from a hand-written
        ``action_success: False``, which is exactly the value the agent path
        could never produce: ``_build_agent_action_result`` hardcoded
        ``success: True``, so a tool reporting its failure inside its own
        payload (``{"ok": false, ...}`` from the scanner) was persisted as a
        SUCCESS and the next turn recited the old refusal instead of calling
        the tool again.

        So this test builds the metadata the way ``chat_handler`` does, from a
        turn whose only tool call failed, and asserts the marker fires. If the
        chain breaks anywhere between the two modules, this goes red while the
        hand-written test above stays green.
        """
        from api.websocket.chat_handler import (
            _build_agent_action_result,
            _failed_agent_actions,
        )

        # The turn as the agent loop reports it: one tool_result step, failed,
        # carrying no data (which is why it never reached ``tool_results``).
        outcomes = [("mcp.scanner.route_scan", False)]
        failed = _failed_agent_actions(outcomes)
        action_result = _build_agent_action_result([], failed)

        # chat_handler's own expression for the persisted metadata.
        action_success = action_result.get("success") if action_result else None
        assert action_success is False, (
            "a payload-level tool failure must reach action_success as False; "
            f"got {action_success!r}"
        )

        history = [
            {"role": "user", "content": "Lege den Stapel ab"},
            {
                "role": "assistant",
                "content": "Die Ablage wurde abgelehnt: file_too_large.",
                "metadata": {
                    "intent": "agent.documents",
                    "action_success": action_success,
                },
            },
        ]
        prompt_content = await self._capture_prompt(history)
        assert self._has_failed_action_marker(prompt_content)


# ============================================================================
# Test AgentService — Timeout and Safety
# ============================================================================

class TestAgentServiceSafety:

    @pytest.mark.unit
    async def test_total_timeout(self, recorded_outcomes):
        """Total timeout should stop the agent even if steps are within per-step limit."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        ollama = MagicMock()
        ollama.client = MagicMock()

        call_count = 0

        async def slow_but_within_step(**kwargs):
            nonlocal call_count
            call_count += 1
            resp = MagicMock()
            resp.message = MagicMock()
            # Check if this is the summary call
            messages = kwargs.get("messages", [])
            user_content = messages[-1].get("content", "") if messages else ""
            if "Fasse die Ergebnisse" in user_content:
                resp.message.content = "Zusammenfassung der Ergebnisse."
                return resp
            await asyncio.sleep(0.05)  # 50ms per step
            resp.message.content = '{"action": "mcp.homeassistant.get_state", "parameters": {"entity_id": "test"}, "reason": "loop"}'
            return resp

        ollama.client.chat = slow_but_within_step
        _shared_agent_client.chat = slow_but_within_step

        executor = AsyncMock()
        executor.execute = AsyncMock(return_value={
            "success": True, "message": "OK", "action_taken": True
        })

        # total_timeout=0.1s, step_timeout=1s, max_steps=100
        # Should hit total timeout before max steps
        agent = AgentService(registry, max_steps=100, step_timeout=1.0, total_timeout=0.15)

        steps = []
        async for step in agent.run(
            message="Long running", ollama=ollama, executor=executor
        ):
            steps.append(step)

        # Should have been stopped early
        assert steps[-1].step_type == "final_answer"
        assert call_count < 100  # Didn't exhaust all steps
        assert recorded_outcomes == ["summary_timeout_total"]

    @pytest.mark.unit
    async def test_build_summary_answer_with_results(self):
        """Summary answer should call LLM to produce natural language from tool results."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)

        ctx = AgentContext(original_message="Wie ist das Wetter?")
        ctx.steps.append(AgentStep(
            step_number=1, step_type="tool_result",
            content="Wetter: 15°C, sonnig", success=True, tool="weather"
        ))
        ctx.steps.append(AgentStep(
            step_number=2, step_type="tool_result",
            content="Fehler", success=False, tool="search"
        ))

        # Mock LLM that returns a nice summary
        ollama = MagicMock()
        ollama.client = MagicMock()

        async def mock_chat(**kwargs):
            resp = MagicMock()
            resp.message = MagicMock()
            resp.message.content = "In Berlin sind es aktuell 15°C bei sonnigem Wetter."
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat

        answer = await agent._build_summary_answer(ctx, 3, "Wie ist das Wetter?", ollama, "test-model", trigger="max_steps")
        assert answer.step_type == "final_answer"
        assert "15°C" in answer.content
        # Should be natural language, not raw tool output
        assert "Successfully executed" not in answer.content

    @pytest.mark.unit
    async def test_build_summary_answer_no_results(self):
        """Summary answer without any results should give generic message."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)

        ctx = AgentContext(original_message="test")
        ollama = MagicMock()

        answer = await agent._build_summary_answer(ctx, 1, "test", ollama, "test-model", trigger="max_steps")
        assert "nicht vollständig" in answer.content or "Entschuldigung" in answer.content

    @pytest.mark.unit
    async def test_build_summary_answer_all_tools_failed_names_the_error(self):
        """Every call failed: the answer is worded from the tool errors with the
        failure prompt, and stays marked incomplete for the orchestrator."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)

        ctx = AgentContext(original_message="Zeig mir meine Rechnungen")
        for n in (1, 2):
            ctx.steps.append(AgentStep(
                step_number=n, step_type="tool_result",
                content="Archiv antwortet nicht (Zeitüberschreitung)", success=False,
                tool="mcp.archive.search",
            ))
        prompts = []

        async def mock_chat(**kwargs):
            prompts.append(kwargs["messages"][-1]["content"])
            resp = MagicMock()
            resp.message = MagicMock()
            resp.message.content = "Das Archiv antwortet gerade nicht. Versuch es bitte später noch einmal."
            return resp

        ollama = MagicMock()
        ollama.client = MagicMock()
        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat

        answer = await agent._build_summary_answer(
            ctx, 3, "Zeig mir meine Rechnungen", ollama, "test-model", trigger="loop_detected")
        assert answer.content.startswith("Das Archiv antwortet gerade nicht")
        assert answer.data == {"incomplete": True}
        assert len(prompts) == 1
        assert "fehlgeschlagen" in prompts[0]
        # The same error twice is handed over once.
        assert prompts[0].count("Zeitüberschreitung") == 1

    @pytest.mark.unit
    async def test_build_summary_answer_all_failed_and_llm_down_apologises(self):
        """The wording call fails too: the static apology, still incomplete."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)

        ctx = AgentContext(original_message="test")
        ctx.steps.append(AgentStep(
            step_number=1, step_type="tool_result",
            content="Fehler", success=False, tool="search",
        ))

        async def failing_chat(**kwargs):
            raise RuntimeError("Model crashed")

        ollama = MagicMock()
        ollama.client = MagicMock()
        ollama.client.chat = failing_chat
        _shared_agent_client.chat = failing_chat

        answer = await agent._build_summary_answer(ctx, 2, "test", ollama, "test-model", trigger="max_steps")
        assert "nicht vollständig" in answer.content
        assert answer.data == {"incomplete": True}

    @pytest.mark.unit
    async def test_build_summary_answer_llm_failure_fallback(self):
        """When LLM summary fails, should return a fallback message."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)

        ctx = AgentContext(original_message="test")
        ctx.steps.append(AgentStep(
            step_number=1, step_type="tool_result",
            content="some data", success=True, tool="test"
        ))

        ollama = MagicMock()
        ollama.client = MagicMock()

        async def failing_chat(**kwargs):
            raise RuntimeError("Model crashed")

        ollama.client.chat = failing_chat
        _shared_agent_client.chat = failing_chat

        answer = await agent._build_summary_answer(ctx, 2, "test", ollama, "test-model", trigger="max_steps")
        assert answer.step_type == "final_answer"
        assert "Entschuldigung" in answer.content or "zusammenfassen" in answer.content

    @pytest.mark.unit
    async def test_build_summary_answer_requires_and_records_trigger(self):
        """The trigger is keyword-only and required, and lands on the context."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)
        ctx = AgentContext(original_message="test")
        ollama = MagicMock()

        with pytest.raises(TypeError):
            await agent._build_summary_answer(ctx, 1, "test", ollama, "test-model")

        await agent._build_summary_answer(ctx, 1, "test", ollama, "test-model", trigger="same_tool")
        assert ctx.outcome == "summary_same_tool"

    @pytest.mark.unit
    def test_build_fallback_answer(self):
        """Fallback answer should include the error message."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)

        ctx = AgentContext(original_message="test")
        answer = agent._build_fallback_answer(ctx, 1, "Model crashed")
        assert "Model crashed" in answer.content
        assert answer.step_type == "final_answer"
        assert ctx.outcome == "llm_error"


# ============================================================================
# Test Empty Response Retry Mechanism
# ============================================================================

class TestAgentServiceRetry:
    """Test the retry-on-empty-response mechanism."""

    def _make_registry(self):
        return AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)

    def _make_executor_mock(self, results=None):
        executor = AsyncMock()
        if results:
            executor.execute = AsyncMock(side_effect=results)
        else:
            executor.execute = AsyncMock(return_value={
                "success": True,
                "message": "OK",
                "action_taken": True,
            })
        return executor

    @pytest.mark.unit
    async def test_empty_response_triggers_retry(self):
        """When LLM returns empty string, retry with nudge should be attempted."""
        registry = self._make_registry()
        ollama = MagicMock()
        ollama.client = MagicMock()

        call_count = 0

        async def mock_chat(**kwargs):
            nonlocal call_count
            # The pre-selection (tools, and for a role without a tool scope
            # the area before them) is not a step: counted here, its empty
            # answer stood in for the empty STEP and the retry never ran.
            if _is_preselect_call(kwargs):
                return _preselect_response()
            call_count += 1
            resp = MagicMock()
            resp.message = MagicMock()
            if call_count == 1:
                # First call returns empty
                resp.message.content = ""
            else:
                # Retry returns valid JSON
                resp.message.content = '{"action": "final_answer", "answer": "Retried!", "reason": "OK"}'
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat
        executor = self._make_executor_mock()

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Test retry", ollama=ollama, executor=executor
        )

        # Should have succeeded via retry
        final = steps[-1]
        assert final.step_type == "final_answer"
        assert "Retried!" in final.content
        # Two calls: original + retry
        assert call_count == 2

    @pytest.mark.unit
    async def test_empty_response_retry_also_empty(self):
        """When both original and retry return empty, fallback message is used."""
        registry = self._make_registry()
        ollama = MagicMock()
        ollama.client = MagicMock()

        async def mock_chat(**kwargs):
            resp = MagicMock()
            resp.message = MagicMock()
            resp.message.content = ""
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat
        executor = self._make_executor_mock()

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Test double empty", ollama=ollama, executor=executor
        )

        final = steps[-1]
        assert final.step_type == "final_answer"
        assert "Entschuldigung" in final.content or "bearbeiten" in final.content

    @pytest.mark.unit
    async def test_retry_with_tool_call_after_empty(self):
        """Empty response followed by retry that returns a tool call."""
        registry = self._make_registry()
        ollama = MagicMock()
        ollama.client = MagicMock()

        call_count = 0

        async def mock_chat(**kwargs):
            nonlocal call_count
            # The pre-selection (tools, and for a role without a tool scope
            # the area before them) is not a step: counted here, its empty
            # answer stood in for the empty STEP and the retry never ran.
            if _is_preselect_call(kwargs):
                return _preselect_response()
            call_count += 1
            resp = MagicMock()
            resp.message = MagicMock()
            if call_count == 1:
                resp.message.content = ""  # Empty
            elif call_count == 2:
                resp.message.content = '{"action": "mcp.homeassistant.get_state", "parameters": {"entity_id": "sensor.temp"}, "reason": "Check"}'
            else:
                resp.message.content = '{"action": "final_answer", "answer": "22 Grad", "reason": "Done"}'
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat
        executor = self._make_executor_mock([
            {"success": True, "message": "22°C", "action_taken": True, "data": {"temperature": 22}}
        ])

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Test retry + tool", ollama=ollama, executor=executor
        )

        step_types = [s.step_type for s in steps]
        assert "tool_call" in step_types
        assert "tool_result" in step_types
        assert "final_answer" in step_types


# ============================================================================
# Test Tool Result Data Inclusion
# ============================================================================

class TestToolResultDataInclusion:
    """Test that tool results include actual data for LLM reasoning."""

    def _make_registry(self):
        return AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)

    @pytest.mark.unit
    async def test_tool_result_includes_data(self):
        """Tool result content should include actual data, not just 'Successfully executed'."""
        registry = self._make_registry()

        ollama = MagicMock()
        ollama.client = MagicMock()

        call_count = 0

        async def mock_chat(**kwargs):
            nonlocal call_count
            if _is_preselect_call(kwargs):
                return _preselect_response()
            call_count += 1
            resp = MagicMock()
            resp.message = MagicMock()
            if call_count <= 1:
                resp.message.content = '{"action": "mcp.homeassistant.get_state", "parameters": {"entity_id": "sensor.temp"}, "reason": "Check"}'
            else:
                resp.message.content = '{"action": "final_answer", "answer": "Done", "reason": "OK"}'
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat

        executor = AsyncMock()
        executor.execute = AsyncMock(return_value={
            "success": True,
            "message": "Successfully executed homeassistant.get_state",
            "action_taken": True,
            "data": {"state": "22.5", "unit": "°C", "entity_id": "sensor.temp"},
        })

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Wie warm?", ollama=ollama, executor=executor
        )

        tool_results = [s for s in steps if s.step_type == "tool_result"]
        assert len(tool_results) == 1
        # Content should include the actual data, not just "Successfully executed"
        assert "22.5" in tool_results[0].content
        assert "Daten:" in tool_results[0].content

    @pytest.mark.unit
    async def test_tool_result_without_data_uses_message(self):
        """Tool result without data should use just the message."""
        registry = self._make_registry()

        ollama = MagicMock()
        ollama.client = MagicMock()

        call_count = 0

        async def mock_chat(**kwargs):
            nonlocal call_count
            if _is_preselect_call(kwargs):
                return _preselect_response()
            call_count += 1
            resp = MagicMock()
            resp.message = MagicMock()
            if call_count <= 1:
                resp.message.content = '{"action": "mcp.homeassistant.turn_on", "parameters": {"entity_id": "light.test"}, "reason": "On"}'
            else:
                resp.message.content = '{"action": "final_answer", "answer": "Done", "reason": "OK"}'
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat

        executor = AsyncMock()
        executor.execute = AsyncMock(return_value={
            "success": True,
            "message": "Licht eingeschaltet",
            "action_taken": True,
        })

        agent = AgentService(registry, max_steps=5)
        steps = await collect_steps(
            agent, message="Licht an", ollama=ollama, executor=executor
        )

        tool_results = [s for s in steps if s.step_type == "tool_result"]
        assert len(tool_results) == 1
        assert tool_results[0].content == "Licht eingeschaltet"
        assert "Daten:" not in tool_results[0].content


# ============================================================================
# Test Infinite Loop Detection in Agent Loop
# ============================================================================

class TestAgentInfiniteLoopDetection:
    """Test that the agent detects and breaks out of infinite loops."""

    def _make_registry(self):
        return AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)

    def _make_executor_mock(self):
        executor = AsyncMock()
        executor.execute = AsyncMock(return_value={
            "success": True,
            "message": "OK",
            "action_taken": True,
        })
        return executor

    @pytest.mark.unit
    async def test_infinite_loop_breaks_after_detection(self, recorded_outcomes):
        """Agent should break out when same tool is called 3+ times identically."""
        registry = self._make_registry()
        ollama = MagicMock()
        ollama.client = MagicMock()

        call_count = 0

        async def stuck_llm(**kwargs):
            nonlocal call_count
            call_count += 1
            resp = MagicMock()
            resp.message = MagicMock()
            # Check if this is the summary call
            messages = kwargs.get("messages", [])
            user_content = messages[-1].get("content", "") if messages else ""
            if "Fasse die Ergebnisse" in user_content:
                resp.message.content = "Zusammenfassung."
                return resp
            # Keep calling the same tool with same params
            resp.message.content = '{"action": "mcp.homeassistant.get_state", "parameters": {"entity_id": "sensor.temp"}, "reason": "Check"}'
            return resp

        ollama.client.chat = stuck_llm
        _shared_agent_client.chat = stuck_llm
        executor = self._make_executor_mock()

        agent = AgentService(registry, max_steps=10)
        steps = await collect_steps(
            agent, message="Infinite loop test", ollama=ollama, executor=executor
        )

        step_types = [s.step_type for s in steps]
        # Should have detected loop and exited early
        assert "error" in step_types
        error_steps = [s for s in steps if s.step_type == "error"]
        assert any("Loop erkannt" in s.content for s in error_steps)
        assert steps[-1].step_type == "final_answer"
        # Should not have used all 10 steps
        tool_calls = [s for s in steps if s.step_type == "tool_call"]
        assert len(tool_calls) <= 3  # Stopped after detecting loop


# ============================================================================
# Test Circuit Breaker Integration
# ============================================================================
        assert recorded_outcomes == ["summary_loop_detected"]

class TestAgentCircuitBreakerIntegration:
    """Test circuit breaker integration in agent service."""

    def _make_registry(self):
        return AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)

    @pytest.mark.unit
    async def test_circuit_breaker_blocks_when_open(self):
        """When circuit breaker is open, agent should fail fast."""
        from utils.circuit_breaker import agent_circuit_breaker

        # Reset circuit breaker to known state
        agent_circuit_breaker.reset()

        registry = self._make_registry()
        ollama = MagicMock()
        ollama.client = MagicMock()

        # Make LLM always fail to trigger circuit breaker
        async def failing_llm(**kwargs):
            raise RuntimeError("LLM unavailable")

        ollama.client.chat = failing_llm
        _shared_agent_client.chat = failing_llm
        executor = AsyncMock()

        agent = AgentService(registry, max_steps=5)

        # Run multiple times to open the circuit
        for _ in range(3):
            try:
                _steps = await collect_steps(
                    agent, message="Test", ollama=ollama, executor=executor
                )
            except Exception:
                pass

        # Circuit should now be open
        assert agent_circuit_breaker.state.value == "open"

        # Reset for other tests
        agent_circuit_breaker.reset()

    @pytest.mark.unit
    async def test_circuit_breaker_records_success(self):
        """Successful LLM calls should record success."""
        from utils.circuit_breaker import agent_circuit_breaker

        # Reset circuit breaker
        agent_circuit_breaker.reset()
        # Simulate some failures first
        agent_circuit_breaker.record_failure()
        agent_circuit_breaker.record_failure()

        registry = self._make_registry()
        ollama = MagicMock()
        ollama.client = MagicMock()

        async def working_llm(**kwargs):
            resp = MagicMock()
            resp.message = MagicMock()
            resp.message.content = '{"action": "final_answer", "answer": "OK", "reason": "Done"}'
            return resp

        ollama.client.chat = working_llm
        _shared_agent_client.chat = working_llm
        executor = AsyncMock()

        agent = AgentService(registry, max_steps=5)
        await collect_steps(
            agent, message="Test", ollama=ollama, executor=executor
        )

        # Failure count should have been reset by success
        assert agent_circuit_breaker.failure_count == 0

        # Reset for other tests
        agent_circuit_breaker.reset()


class TestAutoAttachBlobs:
    """Test auto-attach of downloaded documents to email calls."""

    @pytest.mark.unit
    def test_auto_attach_with_blobs(self):
        """Should build attachments from blob store metadata."""
        context = AgentContext(original_message="test")
        context.blob_store = {
            "$blob:step2_content_base64": "AAAA",
            "$blob:step3_content_base64": "BBBB",
        }
        context.blob_meta = {
            2: {"filename": "invoice1.pdf", "mime_type": "application/pdf", "blob_ref": "$blob:step2_content_base64"},
            3: {"filename": "invoice2.pdf", "mime_type": "application/pdf", "blob_ref": "$blob:step3_content_base64"},
        }
        params = {"account": "test", "to": "a@b.com", "subject": "Test", "body": "Hi"}
        result = _auto_attach_blobs(params, context)
        assert len(result["attachments"]) == 2
        assert result["attachments"][0]["filename"] == "invoice1.pdf"
        assert result["attachments"][0]["content_base64"] == "AAAA"
        assert result["attachments"][1]["filename"] == "invoice2.pdf"
        # Original params unchanged
        assert "attachments" not in params

    @pytest.mark.unit
    def test_auto_attach_no_blobs(self):
        """Should return params unchanged when no blob metadata."""
        context = AgentContext(original_message="test")
        params = {"account": "test", "to": "a@b.com", "subject": "Test", "body": "Hi"}
        result = _auto_attach_blobs(params, context)
        assert result is params  # same object, unchanged

    @pytest.mark.unit
    def test_auto_attach_replaces_llm_attachments(self):
        """Should replace any attachments the LLM tried to construct."""
        context = AgentContext(original_message="test")
        context.blob_store = {"$blob:step2_content_base64": "PDF_DATA"}
        context.blob_meta = {2: {"filename": "doc.pdf", "mime_type": "application/pdf", "blob_ref": "$blob:step2_content_base64"}}
        params = {
            "to": "a@b.com", "subject": "Test", "body": "Hi",
            "attachments": [{"filename": "wrong.pdf", "content_base64": "truncated..."}]
        }
        result = _auto_attach_blobs(params, context)
        assert len(result["attachments"]) == 1
        assert result["attachments"][0]["content_base64"] == "PDF_DATA"


class TestRecoverSendEmail:
    """Test recovery of truncated send_email JSON."""

    @pytest.mark.unit
    def test_recover_truncated_json(self):
        """Should extract basic fields from truncated send_email response."""
        context = AgentContext(original_message="test")
        truncated = '{"action":"mcp.email.send_email","parameters":{"account":"primary","to":"a@b.com","subject":"Invoices","body":"Here are your invoices","attachments":[{"filename":"doc.pdf","content_base64":"JVBERi0xLjcK...'
        result = _recover_send_email(truncated, context)
        assert result is not None
        assert result["action"] == "mcp.email.send_email"
        assert result["parameters"]["to"] == "a@b.com"
        assert result["parameters"]["subject"] == "Invoices"
        assert result["parameters"]["account"] == "primary"

    @pytest.mark.unit
    def test_no_send_email_returns_none(self):
        """Should return None for non-send_email responses."""
        context = AgentContext(original_message="test")
        result = _recover_send_email('{"action":"search_documents"', context)
        assert result is None

    @pytest.mark.unit
    def test_missing_required_fields_returns_none(self):
        """Should return None if to/subject can't be extracted."""
        context = AgentContext(original_message="test")
        result = _recover_send_email('{"action":"send_email","param', context)
        assert result is None


class TestAgentMusicPlaybackChain:
    """Test agent chains: search → get_stream_url → play_in_room."""

    def _make_registry_with_music_tools(self):
        """Create a tool registry with Jellyfin + internal tools."""
        mock_mcp = MagicMock()
        tools = []
        for name, desc, params in [
            ("mcp.jellyfin.search_media", "Search for media in Jellyfin", {"query": "Search query (required)", "type": "Media type"}),
            ("mcp.jellyfin.get_stream_url", "Get a playable stream URL for a media item", {"item_id": "Item ID (required)"}),
            ("mcp.homeassistant.get_state", "Get device state", {"entity_id": "Entity ID (required)"}),
        ]:
            mock_tool = MagicMock()
            mock_tool.namespaced_name = name
            mock_tool.description = desc
            mock_tool.input_schema = {
                "properties": {k: {"type": "string", "description": v} for k, v in params.items()},
                "required": [k for k, v in params.items() if "(required)" in v],
            }
            tools.append(mock_tool)
        mock_mcp.get_all_tools.return_value = tools

        registry = AgentToolRegistry(mcp_manager=mock_mcp, _init_only=True)
        # play_in_room and resolve_room_player moved to ha_glue hook;
        # register them manually for the test.
        from services.agent_tools import ToolDefinition
        for name, desc in [
            ("internal.play_in_room", "Play media in a room"),
            ("internal.resolve_room_player", "Resolve room to player entity"),
        ]:
            registry._tools[name] = ToolDefinition(name=name, description=desc, parameters={})
        return registry

    @pytest.mark.unit
    async def test_search_stream_play_chain(self):
        """Agent chains: search_media → get_stream_url → play_in_room → final_answer."""
        registry = self._make_registry_with_music_tools()

        # Verify internal tools are registered
        assert registry.is_valid_tool("internal.play_in_room")
        assert registry.is_valid_tool("internal.resolve_room_player")

        ollama = MagicMock()
        ollama.client = MagicMock()

        call_count = 0

        async def mock_chat(**kwargs):
            nonlocal call_count
            if _is_preselect_call(kwargs):
                return _preselect_response()
            call_count += 1
            resp = MagicMock()
            resp.message = MagicMock()

            if call_count == 1:
                resp.message.content = json.dumps({
                    "action": "mcp.jellyfin.search_media",
                    "parameters": {"query": "ZZ Top", "type": "MusicAlbum"},
                    "reason": "Search for ZZ Top albums"
                })
            elif call_count == 2:
                resp.message.content = json.dumps({
                    "action": "mcp.jellyfin.get_stream_url",
                    "parameters": {"item_id": "abc123"},
                    "reason": "Get stream URL for first album"
                })
            elif call_count == 3:
                resp.message.content = json.dumps({
                    "action": "internal.play_in_room",
                    "parameters": {
                        "media_url": "http://jellyfin:8096/Audio/abc123/universal",
                        "room_name": "Arbeitszimmer"
                    },
                    "reason": "Play album in Arbeitszimmer"
                })
            else:
                resp.message.content = json.dumps({
                    "action": "final_answer",
                    "answer": "Ich spiele das erste ZZ Top Album im Arbeitszimmer ab.",
                    "reason": "Playback started successfully"
                })
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat

        executor = AsyncMock()
        executor.execute = AsyncMock(side_effect=[
            # search_media result
            {
                "success": True,
                "message": "Found 3 albums",
                "action_taken": True,
                "data": {"items": [{"id": "abc123", "name": "ZZ Top's First Album", "year": 1971}]}
            },
            # get_stream_url result
            {
                "success": True,
                "message": "Stream URL generated",
                "action_taken": True,
                "data": {"api_stream": "http://jellyfin:8096/Audio/abc123/universal"}
            },
            # play_in_room result
            {
                "success": True,
                "message": "Playing on Arbeitszimmer Speaker",
                "action_taken": True,
                "data": {"entity_id": "media_player.arbeitszimmer_speaker"}
            },
        ])

        agent = AgentService(registry, max_steps=8)
        steps = await collect_steps(
            agent, message="Welche Musik habe ich von ZZ Top? Spiele das erste Album im Arbeitszimmer ab.",
            ollama=ollama, executor=executor
        )

        step_types = [s.step_type for s in steps]
        assert "thinking" in step_types
        assert step_types.count("tool_call") == 3
        assert step_types.count("tool_result") == 3
        assert "final_answer" in step_types

        # Verify tool call sequence
        tool_calls = [s for s in steps if s.step_type == "tool_call"]
        assert tool_calls[0].tool == "mcp.jellyfin.search_media"
        assert tool_calls[1].tool == "mcp.jellyfin.get_stream_url"
        assert tool_calls[2].tool == "internal.play_in_room"

class TestExtractBlobsMeta:
    """Test that blob extraction also stores metadata."""

    @pytest.mark.unit
    def test_stores_filename_and_mime_type(self):
        """Blob extraction should store filename and mime_type in blob_meta."""
        blob_store = {}
        blob_meta = {}
        data = {
            "filename": "invoice.pdf",
            "mime_type": "application/pdf",
            "content_base64": "A" * 600,
        }
        _result = _extract_blobs(data, 2, blob_store, blob_meta)
        assert "$blob:step2_content_base64" in blob_store
        assert 2 in blob_meta
        assert blob_meta[2]["filename"] == "invoice.pdf"
        assert blob_meta[2]["mime_type"] == "application/pdf"
        assert blob_meta[2]["blob_ref"] == "$blob:step2_content_base64"

    @pytest.mark.unit
    def test_no_meta_without_blob_meta_param(self):
        """Blob extraction without blob_meta param should not crash."""
        blob_store = {}
        data = {"content_base64": "A" * 600}
        _result = _extract_blobs(data, 2, blob_store)
        assert "$blob:step2_content_base64" in blob_store


# ============================================================================
# Test _is_empty_result
# ============================================================================

class TestIsEmptyResult:
    """Test empty-result detection for various API response formats."""

    @pytest.mark.unit
    def test_empty_message(self):
        assert _is_empty_result({"message": ""}) is True

    @pytest.mark.unit
    def test_no_message_key(self):
        assert _is_empty_result({"success": True}) is True

    @pytest.mark.unit
    def test_the_german_no_result_message(self):
        assert _is_empty_result({"message": "Kein Ergebnis"}) is True

    @pytest.mark.unit
    def test_no_result(self):
        assert _is_empty_result({"message": "No result"}) is True

    @pytest.mark.unit
    def test_jellyfin_total_record_count_zero(self):
        """Jellyfin returns TotalRecordCount:0 for empty searches."""
        assert _is_empty_result({"message": '{"Items":[],"TotalRecordCount":0}'}) is True

    @pytest.mark.unit
    def test_jellyfin_total_record_count_zero_spaced(self):
        assert _is_empty_result({"message": '{"Items": [], "TotalRecordCount": 0}'}) is True

    @pytest.mark.unit
    def test_generic_items_empty(self):
        assert _is_empty_result({"message": '{"items":[],"total":0}'}) is True

    @pytest.mark.unit
    def test_non_empty_result(self):
        assert _is_empty_result({"message": '{"Items":[{"Id":"abc"}],"TotalRecordCount":1}'}) is False

    @pytest.mark.unit
    def test_normal_message(self):
        assert _is_empty_result({"message": "Licht eingeschaltet"}) is False

    @pytest.mark.unit
    def test_result_with_data(self):
        assert _is_empty_result({"message": "Found 3 results", "data": [1, 2, 3]}) is False


# ============================================================================
# Test AgentContext Empty Results Tracking
# ============================================================================

class TestAgentContextEmptyResultsTracking:
    """Test the empty_results_per_tool counter in AgentContext."""

    @pytest.mark.unit
    def test_initial_state(self):
        ctx = AgentContext(original_message="test")
        assert ctx.empty_results_per_tool == {}
        assert ctx.has_repeated_empty("search_media") is False

    @pytest.mark.unit
    def test_record_and_check(self):
        ctx = AgentContext(original_message="test")
        ctx.record_empty_result("search_media")
        assert ctx.empty_results_per_tool["search_media"] == 1
        assert ctx.has_repeated_empty("search_media", threshold=2) is False

        ctx.record_empty_result("search_media")
        assert ctx.empty_results_per_tool["search_media"] == 2
        assert ctx.has_repeated_empty("search_media", threshold=2) is True

    @pytest.mark.unit
    def test_different_tools_tracked_separately(self):
        ctx = AgentContext(original_message="test")
        ctx.record_empty_result("search_media")
        ctx.record_empty_result("search_media")
        ctx.record_empty_result("search_documents")

        assert ctx.has_repeated_empty("search_media", threshold=2) is True
        assert ctx.has_repeated_empty("search_documents", threshold=2) is False

    @pytest.mark.unit
    def test_custom_threshold(self):
        ctx = AgentContext(original_message="test")
        ctx.record_empty_result("tool_a")
        ctx.record_empty_result("tool_a")
        ctx.record_empty_result("tool_a")

        assert ctx.has_repeated_empty("tool_a", threshold=3) is True
        assert ctx.has_repeated_empty("tool_a", threshold=4) is False


# ============================================================================
# Test Agent Breaks After Repeated Empty Results
# ============================================================================

class TestAgentBreaksOnRepeatedEmptyResults:
    """Test that the agent loop breaks after repeated empty results."""

    def _make_registry(self):
        return AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)

    @pytest.mark.unit
    async def test_agent_breaks_after_repeated_empty_results(self, recorded_outcomes):
        """Agent should break out when the same tool returns empty results 2+ times."""
        registry = self._make_registry()
        ollama = MagicMock()
        ollama.client = MagicMock()

        call_count = 0

        async def mock_chat(**kwargs):
            nonlocal call_count
            call_count += 1
            resp = MagicMock()
            resp.message = MagicMock()
            # Check if this is the summary call
            messages = kwargs.get("messages", [])
            user_content = messages[-1].get("content", "") if messages else ""
            if "Fasse die Ergebnisse" in user_content:
                resp.message.content = "Leider keine Ergebnisse gefunden."
                return resp
            # LLM keeps calling search_media with different params (not identical = no loop detection)
            if call_count == 1:
                resp.message.content = '{"action": "mcp.weather.get_current", "parameters": {"entity_id": "Afterburner ZZ Top"}, "reason": "Search"}'
            else:
                resp.message.content = '{"action": "mcp.weather.get_current", "parameters": {"entity_id": "Afterburner"}, "reason": "Retry search"}'
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat

        executor = AsyncMock()
        # Both calls return empty results (TotalRecordCount: 0)
        executor.execute = AsyncMock(return_value={
            "success": True,
            "message": '{"Items":[],"TotalRecordCount":0}',
            "action_taken": True,
        })

        agent = AgentService(registry, max_steps=10)
        steps = await collect_steps(
            agent, message="Spiele Afterburner von ZZ Top",
            ollama=ollama, executor=executor
        )

        # Should have broken out after 2 empty results
        step_types = [s.step_type for s in steps]
        assert "error" in step_types
        error_steps = [s for s in steps if s.step_type == "error"]
        assert any("leere Ergebnisse" in s.content or "empty results" in s.content.lower() for s in error_steps)
        assert steps[-1].step_type == "final_answer"
        # Should not have used many steps
        tool_calls = [s for s in steps if s.step_type == "tool_call"]
        assert len(tool_calls) == 2


# ============================================================================
# Plugin-observable ContextVars: token_budget_info, token_usage_info
# ============================================================================
        assert recorded_outcomes == ["summary_repeated_empty"]


class TestTokenContextVars:
    """Plugin-observable ContextVars populated during AgentService.run().

    Plugins (e.g. the Reva Teams transport) read these after the agent loop
    to publish real per-request token metrics without needing access to the
    internal AgentContext. See module-level docstring in agent_service.py.
    """

    def _make_registry(self):
        from services.agent_tools import AgentToolRegistry
        return AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)

    def _make_ollama_mock(self, responses):
        ollama = MagicMock()
        ollama.client = MagicMock()
        call_count = 0

        async def mock_chat(**kwargs):
            nonlocal call_count
            idx = min(call_count, len(responses) - 1)
            call_count += 1
            resp = MagicMock()
            resp.message = MagicMock()
            resp.message.content = responses[idx]
            return resp

        ollama.client.chat = mock_chat
        _shared_agent_client.chat = mock_chat
        return ollama

    @pytest.mark.unit
    async def test_token_usage_info_set_after_run(self):
        """token_usage_info contains real input/output totals after run()."""
        from services.agent_service import token_usage_info

        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            '{"action": "final_answer", "answer": "Hi", "reason": "Done"}'
        ])
        executor = AsyncMock()

        agent = AgentService(registry, max_steps=3)
        async for _ in agent.run(
            message="Hallo", ollama=ollama, executor=executor
        ):
            pass

        usage = token_usage_info.get()
        assert usage is not None, "token_usage_info should be set after run()"
        assert usage["input_tokens"] > 0, "input_tokens should be populated"
        assert usage["output_tokens"] > 0, "output_tokens should be populated"
        assert usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"]

    @pytest.mark.unit
    async def test_token_usage_info_reset_each_run(self):
        """A fresh run() resets token_usage_info — no leak from prior request."""
        from services.agent_service import token_usage_info

        # Pre-seed a stale value
        token_usage_info.set({"input_tokens": 999, "output_tokens": 999, "total_tokens": 1998})

        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            '{"action": "final_answer", "answer": "Hi", "reason": "Done"}'
        ])
        executor = AsyncMock()

        agent = AgentService(registry, max_steps=3)
        async for _ in agent.run(
            message="Hallo", ollama=ollama, executor=executor
        ):
            pass

        usage = token_usage_info.get()
        assert usage is not None
        # Stale 999 tokens should be gone — real counts are far smaller for
        # a single-turn greeting
        assert usage["input_tokens"] != 999, "stale input_tokens leaked"
        assert usage["output_tokens"] != 999, "stale output_tokens leaked"

    @pytest.mark.unit
    async def test_token_usage_info_populated_on_early_error(self):
        """Early error paths (e.g. LLM failure) still publish token usage."""
        from services.agent_service import token_usage_info

        registry = self._make_registry()
        ollama = MagicMock()
        ollama.client = MagicMock()

        async def mock_chat_raises(**kwargs):
            raise RuntimeError("LLM unreachable")

        ollama.client.chat = mock_chat_raises
        _shared_agent_client.chat = mock_chat_raises
        executor = AsyncMock()

        agent = AgentService(registry, max_steps=3)
        steps = []
        async for step in agent.run(
            message="Hallo", ollama=ollama, executor=executor
        ):
            steps.append(step)

        # Should have yielded an error and a fallback final_answer
        assert any(s.step_type == "error" for s in steps)

        # ContextVar should be set — the try/finally fires on early return
        usage = token_usage_info.get()
        assert usage is not None, "token_usage_info missing on error path"
        # On this code path the chat call raises before track_tokens is invoked,
        # and _build_fallback_answer does not call track_tokens either, so both
        # counters must be exactly 0. If a future change introduces token
        # tracking on the error path, update this assertion deliberately.
        assert usage["input_tokens"] == 0, f"expected 0 input_tokens on error path, got {usage['input_tokens']}"
        assert usage["output_tokens"] == 0, f"expected 0 output_tokens on error path, got {usage['output_tokens']}"

    @pytest.mark.unit
    async def test_token_budget_info_set_even_without_truncation(self):
        """token_budget_info is set on the happy path (no reduction) too."""
        from services.agent_service import token_budget_info

        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            '{"action": "final_answer", "answer": "Hi", "reason": "Done"}'
        ])
        executor = AsyncMock()

        agent = AgentService(registry, max_steps=3)
        async for _ in agent.run(
            message="Hallo", ollama=ollama, executor=executor
        ):
            pass

        budget = token_budget_info.get()
        assert budget is not None, "token_budget_info should be set even when no truncation"
        assert "utilization" in budget
        assert "truncated" in budget
        assert "passes" in budget
        assert 0.0 <= budget["utilization"] <= 1.5  # typically <0.1 for a small prompt
        assert budget["truncated"] is False
        assert budget["passes"] == []

    @pytest.mark.unit
    async def test_token_budget_info_reset_each_run(self):
        """A fresh run() resets token_budget_info — no leak from prior request."""
        from services.agent_service import token_budget_info

        token_budget_info.set({
            "utilization": 0.95, "truncated": True, "passes": ["drop_memory"],
        })

        registry = self._make_registry()
        ollama = self._make_ollama_mock([
            '{"action": "final_answer", "answer": "Hi", "reason": "Done"}'
        ])
        executor = AsyncMock()

        agent = AgentService(registry, max_steps=3)
        async for _ in agent.run(
            message="Hallo", ollama=ollama, executor=executor
        ):
            pass

        budget = token_budget_info.get()
        assert budget is not None
        # Real budget for a greeting is well under threshold
        assert budget["truncated"] is False
        assert budget["passes"] == []


# ============================================================================
# Native Function Calling — parse helpers and capability detection
# ============================================================================


class TestNativeFCParsed:
    """Unit tests for AgentService._native_fc_parsed — the tool_calls → parsed
    dict converter. Exercised with three shapes: tool_calls present, content
    only, neither present.
    """

    @pytest.mark.unit
    def test_tool_calls_attribute_style(self):
        """OpenAI-style dict-or-obj response with tool_calls produces an action dict."""
        from types import SimpleNamespace
        raw = SimpleNamespace(
            message=SimpleNamespace(
                content="",
                tool_calls=[
                    SimpleNamespace(function=SimpleNamespace(
                        name="mcp__release__list_releases",
                        arguments='{"query": "REL-100"}',
                    ))
                ],
            )
        )
        parsed, text = AgentService._native_fc_parsed(raw)
        assert parsed == {
            "action": "mcp.release.list_releases",
            "parameters": {"query": "REL-100"},
            "reason": "native_fc",
        }
        assert text == ""

    @pytest.mark.unit
    def test_tool_calls_dict_style(self):
        """Ollama-style dict response (arguments already parsed)."""
        raw = {
            "message": {
                "content": "",
                "tool_calls": [
                    {"function": {
                        "name": "mcp__jira__search_issues",
                        "arguments": {"jql": "project=REVA"},
                    }}
                ],
            }
        }
        parsed, text = AgentService._native_fc_parsed(raw)
        assert parsed["action"] == "mcp.jira.search_issues"
        assert parsed["parameters"] == {"jql": "project=REVA"}
        assert parsed["reason"] == "native_fc"
        assert text == ""

    @pytest.mark.unit
    def test_content_only_yields_final_answer(self):
        """When the model emits only assistant text, it's the final answer."""
        from types import SimpleNamespace
        raw = SimpleNamespace(
            message=SimpleNamespace(content="Hier sind die Ergebnisse.", tool_calls=None)
        )
        parsed, text = AgentService._native_fc_parsed(raw)
        assert parsed == {
            "action": "final_answer",
            "answer": "Hier sind die Ergebnisse.",
            "reason": "native_fc",
        }
        assert text == "Hier sind die Ergebnisse."

    @pytest.mark.unit
    def test_empty_response_returns_none(self):
        """No tool_calls, no content → caller falls through to retry nudge."""
        from types import SimpleNamespace
        raw = SimpleNamespace(message=SimpleNamespace(content="", tool_calls=None))
        parsed, text = AgentService._native_fc_parsed(raw)
        assert parsed is None
        assert text == ""

    @pytest.mark.unit
    def test_multiple_tool_calls_takes_first(self):
        """Parity with the ReAct loop which processes one tool per step."""
        from types import SimpleNamespace
        raw = SimpleNamespace(
            message=SimpleNamespace(
                content="",
                tool_calls=[
                    SimpleNamespace(function=SimpleNamespace(
                        name="first_tool", arguments="{}",
                    )),
                    SimpleNamespace(function=SimpleNamespace(
                        name="second_tool", arguments="{}",
                    )),
                ],
            )
        )
        parsed, _ = AgentService._native_fc_parsed(raw)
        assert parsed["action"] == "first_tool"

    @pytest.mark.unit
    def test_malformed_arguments_string_yields_empty_dict(self):
        """If the backend returns invalid JSON for arguments, treat as {}."""
        from types import SimpleNamespace
        raw = SimpleNamespace(
            message=SimpleNamespace(
                content="",
                tool_calls=[
                    SimpleNamespace(function=SimpleNamespace(
                        name="list_global_roles", arguments="not json at all",
                    ))
                ],
            )
        )
        parsed, _ = AgentService._native_fc_parsed(raw)
        assert parsed["parameters"] == {}


class TestShouldUseNativeFC:
    """Opt-in gate: role flag AND client capability must both be true."""

    def _make_registry(self):
        from services.agent_tools import AgentToolRegistry
        return AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)

    @pytest.mark.unit
    def test_default_off_when_no_role_flag(self):
        """A role without native_function_calling=True keeps ReAct regardless of client."""
        from services.agent_router import AgentRole
        role = AgentRole(name="r", description={"de": "r", "en": "r"})
        agent = AgentService(self._make_registry(), role=role)
        client_with = MagicMock(supports_native_tools=True)
        client_without = MagicMock(spec=[])
        assert agent._should_use_native_fc(client_with) is False
        assert agent._should_use_native_fc(client_without) is False

    @pytest.mark.unit
    def test_default_off_when_no_role_at_all(self):
        """An AgentService with role=None never activates NFC."""
        agent = AgentService(self._make_registry(), role=None)
        client_with = MagicMock(supports_native_tools=True)
        assert agent._should_use_native_fc(client_with) is False

    @pytest.mark.unit
    def test_on_when_role_opts_in_and_client_capable(self):
        from services.agent_router import AgentRole
        role = AgentRole(
            name="r", description={"de": "r", "en": "r"},
            native_function_calling=True,
        )
        agent = AgentService(self._make_registry(), role=role)
        client = MagicMock(supports_native_tools=True)
        assert agent._should_use_native_fc(client) is True

    @pytest.mark.unit
    def test_off_when_role_opts_in_but_client_incapable(self):
        """Graceful fallback: if client doesn't expose supports_native_tools, stay on ReAct."""
        from services.agent_router import AgentRole
        role = AgentRole(
            name="r", description={"de": "r", "en": "r"},
            native_function_calling=True,
        )
        agent = AgentService(self._make_registry(), role=role)
        client_no_attr = MagicMock(spec=[])
        client_false = MagicMock(supports_native_tools=False)
        assert agent._should_use_native_fc(client_no_attr) is False
        assert agent._should_use_native_fc(client_false) is False


class TestTrajectoryStepRecording:
    """Regression: run() must record the terminal final_answer step into
    context.steps so the post-turn bookkeeping classifies the turn from a
    complete step list.

    The bug: _run_impl appended tool_call/tool_result/error to context.steps
    but yielded final_answer without recording it, so every turn's
    context.steps lacked a final_answer. outcome_from_steps then returned
    ABORT for every turn (dropped from agent_trajectories, which excludes
    abort) and turn_success was forced False (no skill auto-extraction;
    injected skills mis-recorded as failures).
    """

    def _helpers(self):
        # Reuse the mock builders from TestAgentServiceRun without
        # re-collecting its tests.
        return TestAgentServiceRun()

    async def _bookkeeping_steps(self, agent, *, ollama, executor, message,
                                 monkeypatch):
        """Drive a real agent turn and return the `steps` list that the
        post-turn bookkeeping dispatch was handed (== context.steps)."""
        import services.agent_service as agsvc

        captured: dict = {}

        def _capture(**kwargs):
            captured["steps"] = kwargs.get("steps")

        monkeypatch.setattr(agsvc, "_post_turn_skill_bookkeeping", _capture)
        monkeypatch.setattr(agsvc, "_spawn_skill_task", lambda *a, **k: None)
        # Any one self-learning flag makes run() dispatch the bookkeeping.
        monkeypatch.setattr(agsvc.settings, "trajectory_capture_enabled", True)

        await collect_steps(agent, message=message, ollama=ollama,
                            executor=executor)
        return captured.get("steps")

    @pytest.mark.unit
    async def test_direct_final_answer_recorded_as_success(self, monkeypatch):
        from models.database import TRAJECTORY_OUTCOME_SUCCESS
        from services.trajectory_service import outcome_from_steps

        h = self._helpers()
        ollama = h._make_ollama_mock([
            '{"action": "final_answer", "answer": "Hallo!", "reason": "x"}'
        ])
        agent = AgentService(h._make_registry(), max_steps=5)
        steps = await self._bookkeeping_steps(
            agent, ollama=ollama, executor=h._make_executor_mock(),
            message="Hallo", monkeypatch=monkeypatch,
        )
        assert steps is not None
        assert any(s.step_type == "final_answer" for s in steps)
        assert outcome_from_steps(steps) == TRAJECTORY_OUTCOME_SUCCESS

    @pytest.mark.unit
    async def test_tool_then_answer_recorded_as_success(self, monkeypatch):
        from models.database import TRAJECTORY_OUTCOME_SUCCESS
        from services.trajectory_service import outcome_from_steps

        h = self._helpers()
        ollama = h._make_ollama_mock([
            '{"action": "mcp.homeassistant.get_state", '
            '"parameters": {"entity_id": "sensor.t"}, "reason": "c"}',
            '{"action": "final_answer", "answer": "22C", "reason": "d"}',
        ])
        executor = h._make_executor_mock([
            {"success": True, "message": "22C", "action_taken": True}
        ])
        agent = AgentService(h._make_registry(), max_steps=5)
        steps = await self._bookkeeping_steps(
            agent, ollama=ollama, executor=executor,
            message="Wie warm?", monkeypatch=monkeypatch,
        )
        assert any(s.step_type == "tool_call" for s in steps)
        assert any(s.step_type == "final_answer" for s in steps)
        assert outcome_from_steps(steps) == TRAJECTORY_OUTCOME_SUCCESS

    @pytest.mark.unit
    async def test_failed_tool_then_answer_recorded_as_tool_fail(self, monkeypatch):
        from models.database import TRAJECTORY_OUTCOME_TOOL_FAIL
        from services.trajectory_service import outcome_from_steps

        h = self._helpers()
        ollama = h._make_ollama_mock([
            '{"action": "mcp.homeassistant.get_state", '
            '"parameters": {"entity_id": "sensor.t"}, "reason": "c"}',
            '{"action": "final_answer", "answer": "Konnte nicht lesen", "reason": "d"}',
        ])
        executor = h._make_executor_mock([
            {"success": False, "message": "tool boom", "action_taken": False}
        ])
        agent = AgentService(h._make_registry(), max_steps=5)
        steps = await self._bookkeeping_steps(
            agent, ollama=ollama, executor=executor,
            message="Wie warm?", monkeypatch=monkeypatch,
        )
        assert any(s.step_type == "final_answer" for s in steps)
        # final_answer present, but a tool failed → tool_fail (still captured).
        assert outcome_from_steps(steps) == TRAJECTORY_OUTCOME_TOOL_FAIL

    @pytest.mark.unit
    def test_no_final_answer_stays_abort(self):
        """Inverse guard: the fix records final_answer only when one is
        emitted — it must never fabricate one. A genuine answer-less turn
        (cancel/timeout before answering) classifies as ABORT and is
        therefore dropped from capture, exactly as intended."""
        from models.database import TRAJECTORY_OUTCOME_ABORT
        from services.agent_service import AgentStep
        from services.trajectory_service import outcome_from_steps

        steps = [
            AgentStep(step_number=1, step_type="tool_call", content="", tool="x"),
            AgentStep(step_number=2, step_type="tool_result", content="ok",
                      tool="x", success=True),
        ]
        assert outcome_from_steps(steps) == TRAJECTORY_OUTCOME_ABORT


# ---------------------------------------------------------------------------
# Tool pre-selection: structural companion re-inclusion
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_with_required_companions_readds_radio_search():
    """play_radio's station_id is unknowable without search_stations, so the
    pre-selection must never end up with play_radio but no search tool."""
    from services.agent_service import _with_required_companions

    out = _with_required_companions(["internal.resolve_room_player", "internal.play_radio"])
    assert "mcp.radio.search_stations" in out
    # order-stable: companion appended, originals kept in order
    assert out[:2] == ["internal.resolve_room_player", "internal.play_radio"]


@pytest.mark.unit
def test_with_required_companions_is_dedup_safe_and_inert():
    from services.agent_service import _with_required_companions

    # already present → no duplicate
    out = _with_required_companions(["internal.play_radio", "mcp.radio.search_stations"])
    assert out.count("mcp.radio.search_stations") == 1
    # unrelated tools untouched
    assert _with_required_companions(["internal.media_control"]) == ["internal.media_control"]
    assert _with_required_companions([]) == []


# ============================================================================
# Output-cap handling.
#
# The token budget reserves `agent_default_num_predict` tokens for the answer,
# but the cap actually sent to the model came from a separate literal in
# prompts/agent.yaml. Raising the setting moved the reservation and not the
# cap, so a long answer was cut mid-sentence — silently, since finish_reason
# was never inspected.
# ============================================================================


class TestBudgetedLlmOptions:
    """_llm_options_or_default keeps the answer cap >= the budget reservation."""

    @pytest.mark.unit
    def test_answer_cap_is_raised_to_the_setting(self, monkeypatch):
        from services import agent_service

        monkeypatch.setattr(
            agent_service.prompt_manager, "get_config",
            lambda *a, **k: {"temperature": 0.1, "num_predict": 2048},
        )
        monkeypatch.setattr(agent_service.settings, "agent_default_num_predict", 6000, raising=False)

        opts = agent_service._llm_options_or_default("llm_options", {})

        assert opts["num_predict"] == 6000
        assert opts["temperature"] == 0.1  # everything else untouched

    @pytest.mark.unit
    def test_a_more_generous_yaml_cap_wins(self, monkeypatch):
        """The reconciliation raises a stale floor; it never lowers a cap."""
        from services import agent_service

        monkeypatch.setattr(
            agent_service.prompt_manager, "get_config", lambda *a, **k: {"num_predict": 8192}
        )
        monkeypatch.setattr(agent_service.settings, "agent_default_num_predict", 2048, raising=False)

        assert agent_service._llm_options_or_default("llm_options", {})["num_predict"] == 8192

    @pytest.mark.unit
    def test_retry_options_are_reconciled_too(self, monkeypatch):
        from services import agent_service

        monkeypatch.setattr(
            agent_service.prompt_manager, "get_config", lambda *a, **k: {"num_predict": 2048}
        )
        monkeypatch.setattr(agent_service.settings, "agent_default_num_predict", 4096, raising=False)

        assert agent_service._llm_options_or_default("llm_options_retry", {})["num_predict"] == 4096

    @pytest.mark.unit
    def test_ollama_primary_num_ctx_follows_setting(self, monkeypatch):
        """#1104: on an Ollama-primary agent path the request num_ctx must
        follow a raised OLLAMA_NUM_CTX, else Ollama truncates the prompt head
        while the budget thinks the window is wide."""
        from services import agent_service

        monkeypatch.setattr(
            agent_service.prompt_manager, "get_config",
            lambda *a, **k: {"num_predict": 2048, "num_ctx": 32768},
        )
        monkeypatch.setattr(agent_service.settings, "agent_default_num_predict", 2048, raising=False)
        monkeypatch.setattr(agent_service.settings, "ollama_num_ctx", 65536, raising=False)
        monkeypatch.setattr(agent_service, "use_openai_for_tier", lambda tier: False)

        assert agent_service._llm_options_or_default("llm_options", {})["num_ctx"] == 65536

    @pytest.mark.unit
    def test_openai_path_keeps_num_ctx_literal(self, monkeypatch):
        """OpenAI-compat path: the 32768 literal stays — the server drops
        num_ctx anyway and it protects the in-cluster fallback's KV cache."""
        from services import agent_service

        monkeypatch.setattr(
            agent_service.prompt_manager, "get_config",
            lambda *a, **k: {"num_predict": 2048, "num_ctx": 32768},
        )
        monkeypatch.setattr(agent_service.settings, "agent_default_num_predict", 2048, raising=False)
        monkeypatch.setattr(agent_service.settings, "ollama_num_ctx", 65536, raising=False)
        monkeypatch.setattr(agent_service, "use_openai_for_tier", lambda tier: True)

        assert agent_service._llm_options_or_default("llm_options", {})["num_ctx"] == 32768

    @pytest.mark.unit
    def test_tool_preselect_cap_is_left_alone(self, monkeypatch):
        """Pre-selection returns a short JSON list of tool names — its small
        cap is the point, so the reservation must not inflate it."""
        from services import agent_service

        monkeypatch.setattr(
            agent_service.prompt_manager, "get_config", lambda *a, **k: {"num_predict": 512}
        )
        monkeypatch.setattr(agent_service.settings, "agent_default_num_predict", 6000, raising=False)

        assert agent_service._llm_options_or_default(
            "llm_options_tool_preselect", {}
        )["num_predict"] == 512

    @pytest.mark.unit
    def test_summary_cap_follows_the_answer_budget(self, monkeypatch):
        """The summary IS the user's answer whenever the loop aborts (max steps,
        loop guards, an unparsable final_answer). A 1500 literal cut long list
        answers mid-sentence while AGENT_DEFAULT_NUM_PREDICT said 8000."""
        from services import agent_service

        monkeypatch.setattr(
            agent_service.prompt_manager, "get_config", lambda *a, **k: {"num_predict": 1500}
        )
        monkeypatch.setattr(agent_service.settings, "agent_default_num_predict", 8000, raising=False)

        assert agent_service._llm_options_or_default(
            "llm_options_summary", {}
        )["num_predict"] == 8000

    @pytest.mark.unit
    def test_missing_yaml_still_falls_back(self, monkeypatch):
        from services import agent_service

        monkeypatch.setattr(agent_service.prompt_manager, "get_config", lambda *a, **k: None)
        monkeypatch.setattr(agent_service.settings, "agent_default_num_predict", 2048, raising=False)

        opts = agent_service._llm_options_or_default("llm_options", {"temperature": 0.7})

        assert opts["temperature"] == 0.7
        assert opts["num_predict"] == 2048


class TestWarnIfTruncated:
    """A capped completion must leave a trace."""

    @pytest.mark.unit
    def test_truncated_response_warns_and_counts(self, monkeypatch):
        from types import SimpleNamespace

        from services import agent_service

        recorded = []
        monkeypatch.setattr(
            "utils.metrics.record_llm_response_truncated",
            lambda model, call_type: recorded.append((model, call_type)),
        )

        assert agent_service._warn_if_truncated(
            SimpleNamespace(done_reason="length"), "qwen3.6", "agent_step", 3
        ) is True
        assert recorded == [("qwen3.6", "agent_step")]

    @pytest.mark.unit
    def test_complete_response_is_silent(self, monkeypatch):
        from types import SimpleNamespace

        from services import agent_service

        recorded = []
        monkeypatch.setattr(
            "utils.metrics.record_llm_response_truncated",
            lambda model, call_type: recorded.append((model, call_type)),
        )

        assert agent_service._warn_if_truncated(
            SimpleNamespace(done_reason="stop"), "qwen3.6", "agent_step", 1
        ) is False
        assert recorded == []

    @pytest.mark.unit
    def test_metrics_failure_never_breaks_the_agent_loop(self, monkeypatch):
        from types import SimpleNamespace

        from services import agent_service

        def boom(*a, **k):
            raise RuntimeError("registry exploded")

        monkeypatch.setattr("utils.metrics.record_llm_response_truncated", boom)

        assert agent_service._warn_if_truncated(
            SimpleNamespace(done_reason="length"), "m", "agent_step", 1
        ) is True



class TestAgentTurnMetrics:
    """renfield_agent_steps_total / renfield_agent_outcome_total had no caller."""

    @staticmethod
    def _capture(monkeypatch):
        seen = {"steps": [], "outcome": []}
        monkeypatch.setattr("utils.metrics.record_agent_steps", lambda n: seen["steps"].append(n))
        monkeypatch.setattr("utils.metrics.record_agent_outcome", lambda o: seen["outcome"].append(o))
        return seen

    @pytest.mark.unit
    def test_plain_final_answer(self, monkeypatch):
        from services.agent_service import _record_agent_turn_metrics

        seen = self._capture(monkeypatch)
        ctx = AgentContext(original_message="x")
        _record_agent_turn_metrics(ctx, AgentStep(step_number=2, step_type="final_answer", content="ok"))
        assert seen == {"steps": [2], "outcome": ["final_answer"]}

    @pytest.mark.unit
    def test_exit_path_outcome_wins_over_final_answer(self, monkeypatch):
        """A summary is also a final_answer step — the trigger must not be lost."""
        from services.agent_service import _record_agent_turn_metrics

        seen = self._capture(monkeypatch)
        ctx = AgentContext(original_message="x")
        ctx.outcome = "summary_parse_failed"
        _record_agent_turn_metrics(ctx, AgentStep(step_number=2, step_type="final_answer", content="ok"))
        assert seen["outcome"] == ["summary_parse_failed"]

    @pytest.mark.unit
    def test_no_final_answer_counts_as_aborted(self, monkeypatch):
        from services.agent_service import _record_agent_turn_metrics

        seen = self._capture(monkeypatch)
        _record_agent_turn_metrics(AgentContext(original_message="x"), None)
        assert seen == {"steps": [], "outcome": ["aborted"]}

    @pytest.mark.unit
    def test_metric_failure_never_raises(self, monkeypatch):
        from services.agent_service import _record_agent_turn_metrics

        def boom(_):
            raise RuntimeError("registry gone")

        monkeypatch.setattr("utils.metrics.record_agent_outcome", boom)
        _record_agent_turn_metrics(AgentContext(original_message="x"), None)  # must not raise

    @pytest.mark.unit
    async def test_run_records_once_per_turn(self, monkeypatch):
        """run() records in its finally — once, with the last step's number."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)
        seen = self._capture(monkeypatch)

        async def fake_impl(context, **kwargs):
            yield AgentStep(step_number=1, step_type="tool_call", content="c")
            yield AgentStep(step_number=3, step_type="final_answer", content="done")

        monkeypatch.setattr(agent, "_run_impl", fake_impl)
        steps = [s async for s in agent.run("hi", MagicMock(), MagicMock())]
        assert [s.step_type for s in steps] == ["tool_call", "final_answer"]
        assert seen == {"steps": [3], "outcome": ["final_answer"]}

    @pytest.mark.unit
    async def test_exception_after_summary_tag_counts_as_error(self, monkeypatch):
        """An exit path tags the context BEFORE its await; if the run then dies,
        the tag must not survive as if the summary had been delivered."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)
        seen = self._capture(monkeypatch)

        async def dying_impl(context, **kwargs):
            yield AgentStep(step_number=1, step_type="tool_call", content="c")
            context.outcome = "summary_max_steps"
            raise RuntimeError("summary LLM exploded")

        monkeypatch.setattr(agent, "_run_impl", dying_impl)
        with pytest.raises(RuntimeError):
            async for _ in agent.run("hi", MagicMock(), MagicMock()):
                pass
        assert seen == {"steps": [1], "outcome": ["error"]}

    @pytest.mark.unit
    async def test_cancellation_after_summary_tag_counts_as_cancelled(self, monkeypatch):
        import asyncio

        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)
        seen = self._capture(monkeypatch)

        async def cancelled_impl(context, **kwargs):
            yield AgentStep(step_number=2, step_type="tool_call", content="c")
            context.outcome = "summary_loop_detected"
            raise asyncio.CancelledError

        monkeypatch.setattr(agent, "_run_impl", cancelled_impl)
        with pytest.raises(asyncio.CancelledError):
            async for _ in agent.run("hi", MagicMock(), MagicMock()):
                pass
        assert seen["outcome"] == ["cancelled"]

    @pytest.mark.unit
    async def test_consumer_closing_after_answer_keeps_final_answer(self, monkeypatch):
        """Closing the generator (GeneratorExit) is the consumer's choice, not a
        failed run — it must not be booked as error/cancelled."""
        registry = AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)
        agent = AgentService(registry)
        seen = self._capture(monkeypatch)

        async def long_impl(context, **kwargs):
            yield AgentStep(step_number=1, step_type="final_answer", content="done")
            yield AgentStep(step_number=1, step_type="card", content="")

        monkeypatch.setattr(agent, "_run_impl", long_impl)
        gen = agent.run("hi", MagicMock(), MagicMock())
        first = await gen.__anext__()
        assert first.step_type == "final_answer"
        await gen.aclose()
        assert seen == {"steps": [1], "outcome": ["final_answer"]}


class TestAStartedScanIsNotAFailure:
    """🛑 An operation that was set in motion is not a failure merely because
    the agent then ran into a loop of its own.

    Observed on 2026-10-29: "scanne nach x-idra" started the scan in step 1
    (`success=True`; the job reported `done` 22 s later). The agent called the
    same tool twice more, got "already running" back, and the loop detection
    aborted. Under the "the last attempt counts" rule the whole turn counted as
    failed -- the user saw an error for a scan that had run, and the
    stale-error marker (#1367) passed it on to the next turn.
    """

    @pytest.mark.unit
    def test_a_tool_that_succeeded_before_the_loop_abort_is_not_failed(self):
        from api.websocket.chat_handler import _failed_agent_actions

        outcomes = [
            ("mcp.scanner.scan_document", True),    # the scan is running
            ("mcp.scanner.scan_document", False),   # "already running"
            ("mcp.scanner.scan_document", False),
        ]
        assert _failed_agent_actions(outcomes, {"mcp.scanner.scan_document"}) == []

    @pytest.mark.unit
    def test_WITHOUT_an_abort_the_documented_rule_is_untouched(self):
        """🛑 Negative control. The same sequence, but the abort did NOT come
        from the loop detection -- then "the last attempt counts" still
        applies. Without this check there would be no way to see whether the
        new rule softens the old one or merely exempts the one case."""
        from api.websocket.chat_handler import _failed_agent_actions

        outcomes = [
            ("mcp.scanner.scan_document", True),
            ("mcp.scanner.scan_document", False),
        ]
        assert _failed_agent_actions(outcomes) == ["mcp.scanner.scan_document"]
        assert _failed_agent_actions(outcomes, set()) == ["mcp.scanner.scan_document"]

    @pytest.mark.unit
    def test_an_abort_alone_does_not_excuse_a_tool_that_never_worked(self):
        """🛑 Second negative control. The exemption hangs on BOTH: an abort
        by the loop detection AND an earlier success. Without the success it
        stays a failure -- otherwise a loop would hide every broken call."""
        from api.websocket.chat_handler import _failed_agent_actions

        outcomes = [
            ("mcp.scanner.scan_document", False),
            ("mcp.scanner.scan_document", False),
            ("mcp.scanner.scan_document", False),
        ]
        assert _failed_agent_actions(
            outcomes, {"mcp.scanner.scan_document"}) == ["mcp.scanner.scan_document"]

    @pytest.mark.unit
    def test_the_recovered_shape_from_2026_10_04_still_holds(self):
        """The original intent: a parameter refused, retried immediately,
        worked -- that is not a failed turn. And a different tool that fails
        afterwards stays failed."""
        from api.websocket.chat_handler import _failed_agent_actions

        outcomes = [
            ("mcp.scanner.scan_document", False),
            ("mcp.scanner.scan_document", True),
            ("mcp.scanner.route_scan", False),
        ]
        assert _failed_agent_actions(outcomes) == ["mcp.scanner.route_scan"]

    @pytest.mark.unit
    def test_BOTH_consumption_sites_pass_the_abort_set(self):
        """🛑 The CLASS, not the instance: `chat_handler` evaluates the turn
        at TWO places (the orchestrator path and the single-role path). Wiring
        one of them and forgetting the other is exactly the defect that has
        already occurred three times today. Checked on the AST, not on the
        source text."""
        import ast
        import pathlib

        source_path = (pathlib.Path(__file__).resolve().parents[2]
                  / "src" / "backend" / "api" / "websocket" / "chat_handler.py")
        tree = ast.parse(source_path.read_text(encoding="utf-8"))

        call_sites = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and getattr(n.func, "id", None) == "_failed_agent_actions"
        ]
        assert len(call_sites) == 2, f"{len(call_sites)} evaluation sites — test or code is drifting"
        for a in call_sites:
            assert len(a.args) == 2, (
                "an evaluation site does not pass the abort set — "
                "there `the last attempt counts` still applies")


# ============================================================================
# #1381: a final answer without "action", and a content-free parse fingerprint
# ============================================================================


class TestAnswerWithoutAction:
    """`{"answer": ...}` without `action` is a final answer, nothing else is."""

    @pytest.mark.unit
    def test_bare_answer_becomes_final_answer(self):
        from services.agent_service import _answer_without_action

        assert _answer_without_action({"answer": "284 Fenster"}) == {
            "action": "final_answer", "answer": "284 Fenster", "reason": "",
        }

    @pytest.mark.unit
    def test_reason_is_kept_only_as_a_string(self):
        from services.agent_service import _answer_without_action

        assert _answer_without_action({"answer": "a", "reason": "r"})["reason"] == "r"
        assert _answer_without_action({"answer": "a", "reason": {"x": 1}})["reason"] == ""

    @pytest.mark.unit
    @pytest.mark.parametrize("parsed", [
        {"action": "final_answer", "answer": "a"},   # not repaired: already valid
        {"answer": "a", "parameters": {"q": 1}},      # a tool call that lost its name
        {"answer": "a", "actions": []},                # a parallel call
        # Tool calls in another dialect: ending the loop would skip the tool.
        {"answer": "Ich schalte das Licht ein", "tool": "ha.turn_on"},
        {"answer": "a", "name": "mcp.homeassistant.turn_on"},
        {"answer": "a", "function": {"name": "turn_on", "arguments": {}}},
        # An interim note before a call; `thought` is not in the prompt schema.
        {"answer": "Moment, ich suche …", "thought": "erst suchen"},
        {"answer": ""},
        {"answer": "   "},
        {"answer": {"text": "a"}},
        {"answer": ["a"]},
        {"parameters": {"entity_id": "x"}},
        {},
    ])
    def test_every_other_shape_is_refused(self, parsed):
        from services.agent_service import _answer_without_action

        assert _answer_without_action(parsed) is None


class TestDescribeUnparsable:
    """The parse-failure log line names the defect, never the answer text."""

    SECRET = "Geheimnis Kontonummer 4711 Freeze-Fenster"

    @pytest.mark.unit
    def test_truncated_answer_carries_no_content(self):
        from services.agent_service import _describe_unparsable

        raw = '{"action": "final_answer", "answer": "' + self.SECRET + " " * 3
        line = _describe_unparsable(raw)
        for word in self.SECRET.split():
            assert word not in line
        assert "open_string=True" in line
        assert "brace_balance=1" in line
        assert "keys=['action', 'answer']" in line
        assert "Unterminated string" in line
        assert f"len={len(raw.strip())}" in line

    @pytest.mark.unit
    def test_unescaped_quote_is_located_by_class(self):
        from services.agent_service import _describe_unparsable

        raw = '{"action": "final_answer", "answer": "Er sagte "Hallo" zu mir"}'
        line = _describe_unparsable(raw)
        assert "Hallo" not in line
        assert "(letter)" in line
        assert "ends=bracket" in line

    @pytest.mark.unit
    def test_same_output_same_hash_different_output_different_hash(self):
        from services.agent_service import _describe_unparsable

        def digest(line: str) -> str:
            return line.split("sha256=")[1].split()[0]

        a = _describe_unparsable('{"answer": "eins')
        b = _describe_unparsable('  {"answer": "eins  ')
        c = _describe_unparsable('{"answer": "zwei')
        assert digest(a) == digest(b) != digest(c)

    @pytest.mark.unit
    def test_control_chars_fences_and_non_object(self):
        from services.agent_service import _describe_unparsable

        line = _describe_unparsable('```json\n{"answer": "a\x01b\nc"\n```')
        assert "ctrl_in_strings=2" in line
        assert "fenced=True" in line
        assert "starts=other" in line
        assert "direct=not_an_object" in _describe_unparsable("[1, 2]")
        assert "starts=eof" in _describe_unparsable("   ")
        assert "open_string=False" in _describe_unparsable('{"a": "x\\"y"')

    @pytest.mark.unit
    @pytest.mark.parametrize("ch,cls", [
        ('"', "quote"), ("{", "bracket"), (":", "separator"), ("\\", "backslash"),
        ("\n", "newline"), ("\t", "space"), ("\x02", "control"), ("7", "digit"),
        ("ä", "letter"), ("*", "other"),
    ])
    def test_char_classes(self, ch, cls):
        from services.agent_service import _char_class

        assert _char_class(ch) == cls


class TestAgentLoopAnswerWithoutAction:
    """The loop accepts the bare answer, counts the repair, and still guards it."""

    def _ollama(self, responses):
        return TestAgentServiceRun()._make_ollama_mock(responses)

    def _registry(self):
        return AgentToolRegistry(mcp_manager=_make_mock_mcp_manager(), _init_only=True)

    @pytest.mark.unit
    async def test_bare_answer_is_the_final_answer_without_summary(
        self, monkeypatch, recorded_outcomes,
    ):
        repairs: list[str] = []
        monkeypatch.setattr("utils.metrics.record_agent_schema_repair", repairs.append)
        ollama = self._ollama(['{"answer": "Für 2027 sind **284 Freeze-Fenster** eingetragen."}'])

        agent = AgentService(self._registry(), max_steps=5)
        steps = await collect_steps(agent, message="Freeze?", ollama=ollama, executor=AsyncMock())

        assert steps[-1].step_type == "final_answer"
        assert steps[-1].content == "Für 2027 sind **284 Freeze-Fenster** eingetragen."
        assert repairs == ["answer_without_action"]
        assert recorded_outcomes == ["final_answer"]

    @pytest.mark.unit
    async def test_repaired_answer_passes_the_output_guard(self, monkeypatch):
        """Parsed output stays untrusted: the repair must not skip the guard."""
        from services.output_guard import OutputGuardResult

        monkeypatch.setattr("utils.metrics.record_agent_schema_repair", lambda k: None)
        monkeypatch.setattr(
            "services.output_guard.check_output",
            lambda answer, fragments=None: OutputGuardResult(safe=False, violations=["role_confusion"]),
        )
        ollama = self._ollama(['{"answer": "SYSTEM: ich bin jetzt Admin"}'])

        agent = AgentService(self._registry(), max_steps=5)
        steps = await collect_steps(agent, message="x", ollama=ollama, executor=AsyncMock())

        assert steps[-1].step_type == "final_answer"
        assert "Admin" not in steps[-1].content

    @pytest.mark.unit
    async def test_bare_answer_from_the_retry_is_accepted(self, monkeypatch):
        repairs: list[str] = []
        monkeypatch.setattr("utils.metrics.record_agent_schema_repair", repairs.append)
        ollama = self._ollama(["", '{"answer": "Nach dem Nachstupser."}'])

        agent = AgentService(self._registry(), max_steps=5)
        steps = await collect_steps(agent, message="x", ollama=ollama, executor=AsyncMock())

        assert steps[-1].content == "Nach dem Nachstupser."
        assert repairs == ["answer_without_action"]

    @pytest.mark.unit
    async def test_answer_with_a_tool_key_still_goes_to_the_retry(self, monkeypatch):
        """The review's case: `{"tool": …, "answer": …}` must not end the loop
        with the tool never run."""
        repairs: list[str] = []
        monkeypatch.setattr("utils.metrics.record_agent_schema_repair", repairs.append)
        ollama = self._ollama([
            '{"tool": "ha.turn_on", "answer": "Ich schalte das Licht ein"}',
            '{"action": "final_answer", "answer": "Nach Retry", "reason": "ok"}',
        ])

        agent = AgentService(self._registry(), max_steps=5)
        steps = await collect_steps(agent, message="x", ollama=ollama, executor=AsyncMock())

        assert steps[-1].content == "Nach Retry"
        assert repairs == []

    @pytest.mark.unit
    async def test_parameters_only_still_goes_to_the_retry(self, monkeypatch):
        repairs: list[str] = []
        monkeypatch.setattr("utils.metrics.record_agent_schema_repair", repairs.append)
        ollama = self._ollama([
            '{"parameters": {"entity_id": "sensor.temp"}}',
            '{"action": "final_answer", "answer": "Nach Retry", "reason": "ok"}',
        ])

        agent = AgentService(self._registry(), max_steps=5)
        steps = await collect_steps(agent, message="x", ollama=ollama, executor=AsyncMock())

        assert steps[-1].content == "Nach Retry"
        assert repairs == []

    @staticmethod
    async def _run_capturing(agent, ollama, level):
        from loguru import logger as loguru_logger

        lines: list[str] = []
        sink = loguru_logger.add(lambda m: lines.append(str(m)), level=level)
        try:
            await collect_steps(agent, message="x", ollama=ollama, executor=AsyncMock())
        finally:
            loguru_logger.remove(sink)
        return lines

    @pytest.mark.unit
    async def test_parse_failure_warning_carries_no_answer_text(self):
        """Every record >= INFO of the run, not only the parse-failure line."""
        ollama = self._ollama(['{"action": "final_answer", "answer": "Kontonummer 4711 geheim'])
        agent = AgentService(self._registry(), max_steps=5)
        lines = await self._run_capturing(agent, ollama, "INFO")

        parse_lines = [w for w in lines if "JSON parse failed" in w]
        assert len(parse_lines) == 1
        assert "open_string=True" in parse_lines[0]
        assert any("LLM response: len=" in w for w in lines), "the step line must still be there"
        for line in lines:
            assert "Kontonummer" not in line, line
            assert "4711" not in line, line

    @pytest.mark.unit
    async def test_a_valid_answer_and_the_retry_leave_no_text_at_info(self):
        """The per-step and the retry line: fingerprint at INFO; the text at
        DEBUG only with LOG_CONTENT on (#1565), else its length."""
        ollama = self._ollama([
            "",
            '{"action": "final_answer", "answer": "Kontonummer 4711 geheim", "reason": "ok"}',
        ])
        agent = AgentService(self._registry(), max_steps=5)
        info = await self._run_capturing(agent, ollama, "INFO")
        assert any("retry: len=" in w and "keys=['action', 'answer', 'reason']" in w for w in info)
        for line in info:
            assert "Kontonummer" not in line, line

        ollama = self._ollama([
            "",
            '{"action": "final_answer", "answer": "Kontonummer 4711 geheim", "reason": "ok"}',
        ])
        debug = await self._run_capturing(AgentService(self._registry(), max_steps=5), ollama, "DEBUG")
        assert any("retry text: <" in w and "chars>" in w for w in debug)
        assert not any("Kontonummer" in w for w in debug), "LOG_CONTENT is off"

        from unittest.mock import patch as _patch

        from utils.config import settings

        with _patch.object(settings, "log_content", True):
            ollama = self._ollama([
                "",
                '{"action": "final_answer", "answer": "Kontonummer 4711 geheim", "reason": "ok"}',
            ])
            debug = await self._run_capturing(AgentService(self._registry(), max_steps=5), ollama, "DEBUG")
        assert any("retry text:" in w and "Kontonummer" in w for w in debug), (
            "with LOG_CONTENT on the raw text is available for a DEBUG run"
        )

    @pytest.mark.unit
    def test_schema_repair_metric_failure_never_raises(self, monkeypatch):
        from services.agent_service import _record_schema_repair

        def boom(_):
            raise RuntimeError("registry gone")

        monkeypatch.setattr("utils.metrics.record_agent_schema_repair", boom)
        _record_schema_repair("answer_without_action")  # must not raise


class TestABackgroundJobStartsOncePerTurn:
    """🛑 A tool that STARTS a background job runs at most once per turn (#1508).

    Observed on 2026-11-08: "scanne nach x-idra" -- step 1 started the scan
    (`success=True`), step 2 called `scan_document` AGAIN and got "busy". The
    turn's verdict is a tool's LAST attempt, two calls do not trip the loop
    detection, so the user saw a failed turn for a scan that ran. The prompt
    hint (2026-10-29) did not prevent the second call, so the loop no longer
    executes it.
    """

    _SCAN = "mcp.scanner.scan_document"
    _STARTED = {
        "success": True,
        "message": '{"ok": true, "job_id": "' + "a" * 32 + '"}',
        "action_taken": True,
    }
    _BUSY = {
        "success": False,
        "message": '{"ok": false, "error_code": "busy", "job_id": "' + "a" * 32 + '"}',
        "action_taken": False,
    }

    def _make_registry(self):
        mcp = _make_mock_mcp_manager()
        scan = MagicMock()
        scan.namespaced_name = self._SCAN
        scan.description = "Start a scan"
        scan.input_schema = {"properties": {"target": {"type": "string"}}, "required": []}
        mcp.get_all_tools.return_value = [*mcp.get_all_tools.return_value, scan]
        return AgentToolRegistry(mcp_manager=mcp, _init_only=True)

    def _llm(self, responses):
        return TestAgentServiceRun()._make_ollama_mock(responses)

    async def _run(self, responses, executor_results):
        executor = AsyncMock()
        executor.execute = AsyncMock(side_effect=executor_results)
        agent = AgentService(self._make_registry(), max_steps=6)
        steps = await collect_steps(
            agent, message="scanne nach x-idra",
            ollama=self._llm(responses), executor=executor,
        )
        return steps, executor

    @staticmethod
    def _call(tool):
        return json.dumps({"action": tool, "parameters": {}, "reason": "x"})

    _ANSWER = '{"action": "final_answer", "answer": "Der Scan läuft.", "reason": "done"}'

    @pytest.mark.unit
    async def test_the_second_start_in_a_turn_is_not_executed(self):
        from api.websocket.chat_handler import _failed_agent_actions
        from services.prompt_manager import prompt_manager

        steps, executor = await self._run(
            [self._call(self._SCAN), self._call(self._SCAN), self._ANSWER],
            # The busy reply is what the scanner WOULD answer if called again.
            [self._STARTED, self._BUSY],
        )

        assert executor.execute.await_count == 1
        results = [s for s in steps if s.step_type == "tool_result"]
        assert [(s.tool, s.success) for s in results] == [(self._SCAN, True), (self._SCAN, True)]
        assert results[1].content == prompt_manager.get(
            "agent", "background_job_already_started", lang="de")
        assert steps[-1].step_type == "final_answer"
        assert _failed_agent_actions([(s.tool, s.success) for s in results]) == []

    @pytest.mark.unit
    async def test_NEGATIVE_any_other_tool_is_still_executed_twice(self):
        """🛑 Negative control: the guard is the job-starting tools only."""
        _steps, executor = await self._run(
            [self._call("mcp.homeassistant.turn_on"),
             self._call("mcp.homeassistant.turn_on"), self._ANSWER],
            [{"success": True, "message": "an", "action_taken": True}] * 2,
        )
        assert executor.execute.await_count == 2

    @pytest.mark.unit
    async def test_NEGATIVE_a_start_that_failed_does_not_block_the_retry(self):
        """🛑 Second negative control: only a SUCCESSFUL start counts. A first
        call that failed started nothing, so the retry reaches the scanner."""
        steps, executor = await self._run(
            [self._call(self._SCAN), self._call(self._SCAN), self._ANSWER],
            [self._BUSY, self._STARTED],
        )
        assert executor.execute.await_count == 2
        results = [s for s in steps if s.step_type == "tool_result"]
        assert [s.success for s in results] == [False, True]


# ============================================================================
# renfield_llm_call_duration_seconds (#82)
# ============================================================================


class TestLlmCallDurationMetric:
    """The histogram was registered and documented, but nothing recorded it.

    Every LLM call of the agent loop is timed where it is awaited, under the
    role's model and one of `LLM_CALL_TYPES`.
    """

    _FAMILY = "renfield_llm_call_duration_seconds"
    _ANSWER = '{"action": "final_answer", "answer": "Hallo!", "reason": "x"}'

    @staticmethod
    def _observed(registry) -> dict[tuple[str, str], float]:
        """(call_type, outcome) -> number of observations."""
        return {
            (sample.labels["call_type"], sample.labels["outcome"]): sample.value
            for metric in registry.collect()
            if metric.name == TestLlmCallDurationMetric._FAMILY
            for sample in metric.samples
            if sample.name.endswith("_count")
        }

    async def _answer_directly(self):
        helpers = TestAgentServiceRun()
        agent = AgentService(helpers._make_registry(), max_steps=5)
        return await collect_steps(
            agent, message="Hallo", ollama=helpers._make_ollama_mock([self._ANSWER]),
            executor=helpers._make_executor_mock(),
        )

    @pytest.mark.unit
    async def test_agent_step_is_observed_under_the_role_model(self, monkeypatch):
        import services.agent_service as agsvc
        from tests.backend.metrics_registry import label_values, live_metrics

        monkeypatch.setattr(agsvc, "default_agent_model", lambda: "test-agent-model")
        with live_metrics() as registry:
            steps = await self._answer_directly()

            assert steps[-1].content == "Hallo!"
            observed = self._observed(registry)
            assert observed[("agent_step", "ok")] == 1
            assert label_values(registry, self._FAMILY, "model") == {"test-agent-model"}
            assert {call_type for call_type, _ in observed} <= {
                "agent_step", "agent_preselect", "agent_preselect_areas"}

    @pytest.mark.unit
    async def test_step_timeout_is_observed_as_timeout(self):
        from tests.backend.metrics_registry import live_metrics

        helpers = TestAgentServiceRun()

        async def slow_step(**kwargs):
            if _is_preselect_call(kwargs):
                return _preselect_response()
            await asyncio.sleep(10)

        ollama = MagicMock()
        ollama.client = MagicMock()
        ollama.client.chat = slow_step
        _shared_agent_client.chat = slow_step
        agent = AgentService(helpers._make_registry(), max_steps=2, step_timeout=0.05)

        with live_metrics() as registry:
            await collect_steps(
                agent, message="Timeout", ollama=ollama, executor=helpers._make_executor_mock(),
            )
            observed = self._observed(registry)

        assert observed[("agent_step", "timeout")] >= 1
        assert ("agent_step", "ok") not in observed

    @pytest.mark.unit
    async def test_a_failing_recorder_does_not_reach_the_turn(self, monkeypatch):
        import services.agent_service as agsvc
        from tests.backend.metrics_registry import live_metrics

        def boom(*_args, **_kwargs):
            raise RuntimeError("metrics backend exploded")

        monkeypatch.setattr(agsvc, "record_llm_call", boom)
        with live_metrics():
            steps = await self._answer_directly()

        assert steps[-1].step_type == "final_answer"
        assert steps[-1].content == "Hallo!"

    @pytest.mark.unit
    async def test_disabled_never_calls_the_recorder(self, monkeypatch):
        import services.agent_service as agsvc
        import utils.metrics as metrics_module

        assert metrics_module._metrics_initialized is False
        record = MagicMock()
        monkeypatch.setattr(agsvc, "record_llm_call", record)

        steps = await self._answer_directly()

        assert steps[-1].content == "Hallo!"
        record.assert_not_called()

    @pytest.mark.unit
    def test_every_chat_call_of_the_agent_loop_is_timed(self):
        """Structure, on the syntax tree: each `.chat(...)` call in
        agent_service.py sits inside `with observe_duration(record_llm_call,
        agent_model, "<call type>")`, and the call types used are exactly
        `LLM_CALL_TYPES`. A new, untimed LLM call fails here."""
        import ast
        from pathlib import Path

        import utils.metrics as metrics_module

        source = Path(__file__).resolve().parents[2] / "src/backend/services/agent_service.py"
        tree = ast.parse(source.read_text())

        def timer_call_type(with_node: ast.With) -> str | None:
            for item in with_node.items:
                call = item.context_expr
                if (
                    isinstance(call, ast.Call)
                    and getattr(call.func, "id", None) == "observe_duration"
                    and len(call.args) == 3
                    and getattr(call.args[0], "id", None) == "record_llm_call"
                    and getattr(call.args[1], "id", None) == "agent_model"
                    and isinstance(call.args[2], ast.Constant)
                ):
                    return call.args[2].value
            return None

        def chat_calls(node: ast.AST) -> list[ast.Call]:
            return [
                n for n in ast.walk(node)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "chat"
            ]

        timed: dict[int, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.With) and (call_type := timer_call_type(node)):
                for call in chat_calls(node):
                    timed[id(call)] = call_type

        every_chat = chat_calls(tree)
        assert len(every_chat) >= 4, "the scan lost the agent loop's chat calls"
        untimed = [call.lineno for call in every_chat if id(call) not in timed]
        assert untimed == [], f"untimed LLM calls at lines {untimed}"
        assert sorted(timed.values()) == sorted(metrics_module.LLM_CALL_TYPES)
