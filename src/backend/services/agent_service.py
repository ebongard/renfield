"""
Agent Service — ReAct Agent Loop for multi-step tool chaining.

Implements a Reason + Act loop where the LLM iteratively:
1. Decides which tool to call (or produces a final answer)
2. Receives the tool result
3. Decides the next step

Uses structured JSON protocol for robustness with local models.
"""
import asyncio
import dataclasses
import hashlib
import json
import re
import time
from collections.abc import AsyncGenerator, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from loguru import logger

from services.agent_prompt_dump import maybe_dump as _maybe_dump_prompt
from services.agent_tools import AgentToolRegistry, unsanitize_tool_name
from services.conversation_thread import answer_of, last_exchange, role_of, rooms_of, tools_of, with_tool_data
from services.prompt_manager import prompt_manager
from services.room_default import offered_parameters, room_acted_in, same_room, with_room_default
from services.scanner_jobs import SCAN_START_TOOL
from utils.circuit_breaker import agent_circuit_breaker
from utils.config import settings
from utils.llm_client import (
    default_agent_model,
    effective_agent_num_ctx,
    extract_response_content,
    get_agent_client,
    get_classification_chat_kwargs,
    is_llm_unreachable,
    log_llm_unreachable,
    use_openai_for_tier,
)
from utils.log_safety import error_text_without_content, logged_content
from utils.metrics import observe_duration, record_llm_call
from utils.prompt_safety import neutralize_delimiters
from utils.token_counter import token_counter

if TYPE_CHECKING:
    from services.action_executor import ActionExecutor
    from services.agent_router import AgentRole
    from services.ollama_service import OllamaService


# --- Plugin-observable ContextVars ------------------------------------------
# Populated during AgentService.run(); consumed by plugins to read real
# per-request state after the agent loop completes. Reset to None at the start
# of each run so values never leak between requests.
#
# token_budget_info: {"utilization": float, "truncated": bool, "passes": list[str]}
#   utilization  — fraction of context window used on the most recent
#                  _enforce_token_budget call in the current run
#   truncated    — whether that most recent call triggered at least one
#                  reduction pass
#   passes       — names of reduction passes that ran during that most recent
#                  call (for debugging)
#
#   IMPORTANT — "last call wins" semantics: _enforce_token_budget runs once
#   per agent step, and each invocation overwrites this ContextVar. If step 1
#   truncated aggressively but step 3 stayed under threshold, plugins reading
#   after run() returns see truncated=False (the step-3 state). Plugins that
#   need cross-step aggregation must subscribe to the record_budget_reduction
#   counter instead, which accumulates across the entire run.
#   A future per-step list shape is tracked as tech debt upstream.
#
# token_usage_info: {"input_tokens": int, "output_tokens": int, "total_tokens": int}
#   Real per-request totals from AgentContext.get_token_usage(), aggregated
#   across all LLM calls in the run (budget enforcement, agent steps, summary).
#   Unlike token_budget_info, these counts are cumulative over the whole run.

token_budget_info: ContextVar[dict | None] = ContextVar("token_budget_info", default=None)
token_usage_info: ContextVar[dict | None] = ContextVar("token_usage_info", default=None)


# How many items of ONE tool result a past turn keeps in the history prompt.
_HISTORY_ITEMS_PER_RESULT = 3


def _compress_history_message(content: str) -> str:
    """Compress a conversation history message for the agent prompt.

    Action result blocks can be very large (full document lists, base64 data).
    This extracts the essential summary and truncates the natural-language
    response to ``agent_history_message_max_chars``.
    """
    max_chars = settings.agent_history_message_max_chars
    if not content:
        return ""

    # Split action result prefix from the natural-language response
    # Format: "[Aktionsergebnis — ...: \n<data>]\n\n<response>"
    action_prefix = ""
    response_text = content
    if content.startswith("[Aktionsergebnis"):
        # Find the closing bracket
        bracket_end = content.find("]\n\n")
        if bracket_end > 0:
            action_block = content[1:bracket_end]  # strip [ and ]
            response_text = content[bracket_end + 3:]

            # Extract intent and first few result items from the action block
            # Typical format: "Aktionsergebnis — ...: \nmcp.paperless.search_documents → 75 Ergebnisse:\n  - id=2299, title=..."
            lines = action_block.split("\n")
            # Keep header + up to 3 result items
            # per result section: a turn can carry several tools' results, and
            # a cap over the whole block left the second tool with no item.
            compressed_lines = []
            item_count = 0
            for line in lines:
                if line.strip().startswith("- "):
                    item_count += 1
                    if item_count <= _HISTORY_ITEMS_PER_RESULT:
                        compressed_lines.append(line)
                    elif item_count == _HISTORY_ITEMS_PER_RESULT + 1:
                        compressed_lines.append("  ... (weitere Ergebnisse gekürzt)")
                else:
                    item_count = 0
                    compressed_lines.append(line)
            action_prefix = "[" + "\n".join(compressed_lines) + "] "

    # Truncate the natural-language response
    remaining = max(100, max_chars - len(action_prefix))
    if len(response_text) > remaining:
        response_text = response_text[:remaining] + "..."

    return action_prefix + response_text


@dataclass
class AgentStep:
    """Represents one step in the Agent Loop."""
    step_number: int
    step_type: str  # "thinking" | "tool_call" | "tool_result" | "final_answer" | "error"
    content: str = ""
    tool: str | None = None
    parameters: dict | None = None
    reason: str | None = None
    success: bool | None = None
    data: dict | None = None
    #: Why the run was aborted, if it was aborted ("loop_detected" |
    #: "same_tool_threshold"). 🛑 A field of its own and NOT the content text:
    #: `content` comes from the prompt catalogue, is translated and freely
    #: editable -- matching on it checks prose instead of code.
    abort_reason: str | None = None


@dataclass
class AgentContext:
    """Accumulated context for the Agent Loop."""
    original_message: str
    steps: list[AgentStep] = field(default_factory=list)
    tool_results: list[dict] = field(default_factory=list)

    # Maximum number of steps to include in the prompt (sliding window) —
    # sized so a typical agent run keeps all its steps within the token budget
    # (effective_agent_num_ctx)
    MAX_HISTORY_STEPS: int = settings.agent_history_limit

    # Blob store for large binary data (base64) passed between tool steps.
    # Keys are "$blob:stepN_fieldname", values are the actual base64 strings.
    blob_store: dict[str, str] = field(default_factory=dict)

    # Metadata for blobs (filename, mime_type) keyed by step number.
    # E.g. {2: {"filename": "invoice.pdf", "mime_type": "application/pdf"}}
    blob_meta: dict[int, dict[str, str]] = field(default_factory=dict)

    # Track tools that return empty results (for empty-result loop detection)
    empty_results_per_tool: dict[str, int] = field(default_factory=dict)
    # Count of "unknown tool" attempts per requested name. detect_infinite_loop
    # only inspects executed tool_call steps, so an agent repeatedly asking for a
    # tool that isn't registered (e.g. one that pre-selection pruned, or a
    # hallucinated name) produces only `error` steps and never trips the loop
    # guard — it burns the whole step budget. Tracked here so the loop can abort
    # to a summary early.
    invalid_tool_attempts: dict[str, int] = field(default_factory=dict)

    # Extracted context variables from tool results (for follow-up queries).
    # run() binds this to the caller's `context_vars_out` dict, which the
    # caller persists after the turn (#1447).
    extracted_vars: dict[str, Any] = field(default_factory=dict)

    # How the loop ended, for renfield_agent_outcome_total. Set by the exit
    # paths that are NOT a plain final_answer (summary triggers, LLM-error
    # fallback, unparsable final step); run() records it once per turn.
    outcome: str | None = None

    # The turn's session id, for the opt-in payload dump (#1793) only.
    session_id: str | None = None

    # Adaptive tool result budget (set by _enforce_token_budget, 0=unlimited)
    tool_result_budget_chars: int = 0

    # Self-learning Phase 1: IDs of procedural skills that were injected
    # into THIS turn's prompt. The post-turn task (see AgentService.run's
    # finally block) calls SkillService.record_outcome(skill_id, success)
    # for each, where success = "the turn ended with a final_answer and no
    # tool errors in the trace".
    injected_skill_ids: list[int] = field(default_factory=list)

    # Per-turn caches for the self-learning prompt blocks. _build_agent_prompt
    # runs once per ReAct iteration AND up to 5 times more during
    # _enforce_token_budget reduction passes, so naively recomputing the skill
    # find_similar + tool-health warnings inside it issues 8-15 Ollama
    # embedding round-trips + DB queries per turn for the SAME user message.
    # We cache the rendered block + the matched-skill-id list on first
    # compute and reuse it for the rest of the turn. The user message,
    # asker_id, and (post-preselect) candidate-tool set are invariant after
    # _run_impl enters the ReAct loop, so the cache is correct for the turn.
    # Sentinel meaning: None = not yet computed; "" = computed and produced
    # an empty block (no skills matched / no warnings). Both shapes are
    # checked via `is not None` so the empty-block case still hits the cache.
    _learned_skills_cache: str | None = None
    _tool_health_cache: str | None = None
    # Same reason: the lookup embeds the SAME message once per prompt build.
    _tool_corrections_cache: str | None = None

    # Token tracking
    total_input_tokens: int = 0
    total_output_tokens: int = 0

    def track_tokens(self, prompt: str, response: str = "") -> None:
        """Track token usage for monitoring and budget management."""
        self.total_input_tokens += token_counter.count(prompt)
        if response:
            self.total_output_tokens += token_counter.count(response)

    def get_token_usage(self) -> dict:
        """Get total token usage statistics."""
        return {
            "input_tokens": self.total_input_tokens,
            "output_tokens": self.total_output_tokens,
            "total_tokens": self.total_input_tokens + self.total_output_tokens,
        }

    def build_history_prompt(self, lang: str = "de") -> str:
        """
        Build prompt section from accumulated step history.

        Uses a sliding window to limit context size and prevent token overflow.
        Only the last MAX_HISTORY_STEPS steps are included in the prompt.

        Args:
            lang: Language for the history prompt (de/en)
        """
        if not self.steps:
            return ""

        # Sliding window: only include last N steps
        recent_steps = self.steps[-self.MAX_HISTORY_STEPS:]

        # Language-specific labels
        if lang == "en":
            header = "PREVIOUS STEPS:"
            step_label = "Step"
            tool_called = "Tool '{tool}' called"
            result_label = "Result:"
            error_label = "Error:"
            no_result = "No result"
        else:
            header = "BISHERIGE SCHRITTE:"
            step_label = "Schritt"
            tool_called = "Tool '{tool}' aufgerufen"
            result_label = "Ergebnis:"
            error_label = "Fehler:"
            no_result = "Kein Ergebnis"

        lines = [header]
        # Hoisted: loop-invariant caps. The token-budget reduction (Pass 0)
        # must bite TEXT results too, not only structured step.data — else a
        # text-dominated overrun is irreducible and falls through to the
        # harsher history/memory passes.
        budget = self.tool_result_budget_chars
        text_cap = settings.agent_tool_result_text_max_chars
        if budget:
            text_cap = min(text_cap, budget)
        for step in recent_steps:
            if step.step_type == "tool_call":
                tool_text = tool_called.format(tool=step.tool)
                # #686: tool-call args can carry attacker-influenced strings the
                # agent lifted from untrusted content; json.dumps does NOT escape
                # < / [, so neutralize the serialized params before the prompt.
                params_json = neutralize_delimiters(
                    json.dumps(step.parameters, ensure_ascii=False)
                )
                lines.append(
                    f"  {step_label} {step.step_number}: {tool_text}"
                    f" mit {params_json}"
                )
            elif step.step_type == "tool_result":
                if step.data is not None:
                    content = _serialize_for_prompt(step.data, budget_chars=budget)
                else:
                    content = step.content[:text_cap] if step.content else no_result
                tool_name = step.tool or "unknown"
                # #686: neutralize structural delimiters in untrusted tool output
                # (and the tool name) so a crafted MCP/tool result can't forge or
                # close the <tool_result> boundary and inject instructions.
                safe_content = neutralize_delimiters(content)
                safe_tool = neutralize_delimiters(tool_name)
                lines.append(f"  <tool_result tool=\"{safe_tool}\">")
                lines.append(f"  {result_label} {safe_content}")
                lines.append("  </tool_result>")
            elif step.step_type == "error":
                # #686: error text can echo attacker-influenced provider/exception
                # strings into the same unframed scratchpad — neutralize it too.
                lines.append(f"  {error_label} {neutralize_delimiters(step.content[:1500])}")

        return "\n".join(lines)

    def truncate_history_results(self, max_chars: int = 500) -> None:
        """Truncate tool result content in history steps to save tokens."""
        for step in self.steps:
            if step.step_type == "tool_result" and step.content and len(step.content) > max_chars:
                step.content = step.content[:max_chars] + "...[truncated]"

    def record_empty_result(self, tool: str) -> None:
        """Record that a tool returned an empty result."""
        self.empty_results_per_tool[tool] = self.empty_results_per_tool.get(tool, 0) + 1

    def has_repeated_empty(self, tool: str, threshold: int = 2) -> bool:
        """Check if a tool has returned empty results repeatedly."""
        return self.empty_results_per_tool.get(tool, 0) >= threshold

    def record_invalid_tool(self, tool: str) -> int:
        """Record an attempt to call an unregistered/unknown tool. Returns the
        running total of invalid attempts across the turn."""
        self.invalid_tool_attempts[tool] = self.invalid_tool_attempts.get(tool, 0) + 1
        return sum(self.invalid_tool_attempts.values())

    def looping_tool(self, min_repetitions: int = 3) -> str | None:
        """The tool of a call the agent made in EACH of its last N steps --
        same tool, same parameters --, or None.

        One guard for the single and the parallel path, and so for a turn
        that alternates between them: compared are the steps, and a call
        repeats when every one of them contains it. Three times `[A, B]` ends
        on the calls `B, A, B`; `A`, `[A, B]`, `A` is no step repeated. Both
        are the same call made three times running."""
        per_step: dict[int, set[tuple[str, str]]] = {}
        for s in self.steps:
            if s.step_type == "tool_call":
                per_step.setdefault(s.step_number, set()).add(
                    (s.tool or "", json.dumps(s.parameters or {}, sort_keys=True, default=str)))
        recent = list(per_step.values())[-min_repetitions:]
        if len(recent) < min_repetitions:
            return None
        repeated = set.intersection(*recent)
        return min(repeated)[0] if repeated else None

    def detect_infinite_loop(self, min_repetitions: int = 3) -> bool:
        """Whether the agent repeats a call step after step (see `looping_tool`)."""
        return self.looping_tool(min_repetitions) is not None

    def count_tool_steps(self, tool: str) -> int:
        """In how many STEPS ``tool`` was called this turn. A parallel step
        that looks five things up with one tool is one step, not five retries
        (see _SAME_TOOL_ABORT_THRESHOLD)."""
        return len({s.step_number for s in self.steps
                    if s.step_type == "tool_call" and s.tool == tool})

    def job_already_started(self, tool: str) -> bool:
        """Whether ``tool`` already succeeded this turn (see _STARTS_BACKGROUND_JOB)."""
        return any(
            s.step_type == "tool_result" and s.tool == tool and s.success
            for s in self.steps
        )


def _is_empty_result(result: dict) -> bool:
    """Detect if a tool result is effectively empty (0 results).

    Checks the result message for common empty-list patterns from
    Jellyfin, Paperless, and other search APIs.
    """
    msg = result.get("message", "")
    if not msg or msg in ("Kein Ergebnis", "No result"):
        return True
    # Check for common empty-list patterns in JSON responses
    for pattern in (
        '"TotalRecordCount":0', '"TotalRecordCount": 0',
        '"total":0', '"total": 0',
        '"items":[]', '"items": []',
        '"Items":[]', '"Items": []',
    ):
        if pattern in msg:
            return True
    return False


def _truncate(text: str, max_length: int = settings.agent_response_truncation) -> str:
    """Truncate text to max_length with ellipsis."""
    if len(text) <= max_length:
        return text
    return text[:max_length] + "..."


def _serialize_for_prompt(data: any, budget_chars: int = 0) -> str:
    """Serialize structured tool result data for the LLM prompt.

    Handles format normalization (MCP wrapper, local tool dicts, plain text),
    array item limiting, and always produces valid JSON or text.

    Args:
        data: The structured data from step.data (dict, list, or MCP wrapper).
        budget_chars: Maximum chars for the serialized output (0 = unlimited).

    Returns:
        A valid JSON string or plain text — never broken mid-field.
    """
    if data is None:
        return ""

    # Unwrap MCP format: [{"type": "text", "text": "{...json...}"}]
    if isinstance(data, list) and data and isinstance(data[0], dict):
        first = data[0]
        if first.get("type") == "text" and "text" in first:
            text_val = first["text"]
            try:
                data = json.loads(text_val)
            except (json.JSONDecodeError, TypeError):
                # Plain text MCP result
                if not budget_chars or len(text_val) <= budget_chars:
                    return text_val
                return text_val[:budget_chars] + "\n...[truncated text]"

    # Serialize to JSON
    serialized = json.dumps(data, ensure_ascii=False)

    # If within budget (or no budget), return as-is
    if not budget_chars or len(serialized) <= budget_chars:
        return serialized

    # Over budget: reduce structurally
    if isinstance(data, list) and len(data) > 1:
        # Binary search for max items that fit
        original_len = len(data)
        lo, hi = 1, len(data)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            candidate = json.dumps(data[:mid], ensure_ascii=False)
            if len(candidate) <= budget_chars - 60:
                lo = mid
            else:
                hi = mid - 1
        result = json.dumps(data[:lo], ensure_ascii=False)
        return result + f"\n(showing {lo} of {original_len} items)"

    if isinstance(data, dict):
        # Remove largest fields until it fits (work on a copy)
        reduced = dict(data)
        by_size = sorted(
            reduced.keys(),
            key=lambda k: len(json.dumps(reduced[k], ensure_ascii=False)),
            reverse=True,
        )
        removed = []
        for key in by_size:
            if not removed and len(json.dumps(reduced, ensure_ascii=False)) <= budget_chars:
                break
            removed.append(key)
            del reduced[key]
            if len(json.dumps(reduced, ensure_ascii=False)) <= budget_chars - 80:
                break
        return json.dumps(reduced, ensure_ascii=False) + f"\n(fields omitted: {', '.join(removed)})"

    # Scalar or other — return as-is (already over budget but can't reduce structurally)
    return serialized


# Abort the ReAct loop after this many total "unknown tool" attempts in a turn.
# The regular infinite-loop guard only inspects executed tool_call steps, so
# repeated requests for an unregistered tool (pruned by pre-selection, or
# hallucinated) never trip it. 3 mirrors detect_infinite_loop's min_repetitions:
# give the LLM a couple of chances to self-correct off the error, then summarize.
_INVALID_TOOL_ABORT_THRESHOLD = 3

# Abort the ReAct loop after this many STEPS that call the SAME tool in a turn,
# REGARDLESS of parameters. detect_infinite_loop only catches identical
# (tool + params) calls, so an agent that keeps re-calling one tool with
# slightly-varied args — e.g. a jira sub-agent retrying jira_search with
# tweaked JQL because it deems the (valid) results unsatisfactory — loops
# right past it. Higher than detect_infinite_loop's 3 (varied args is a
# weaker loop signal than identical), and the abort summarizes what was
# already gathered, so the domain survives instead of returning nothing.
_SAME_TOOL_ABORT_THRESHOLD = 5

# Tools whose successful call STARTS a background job that reports back on its
# own. One success per turn is the whole action: a second call only meets the
# running job ("busy"), and since the turn's verdict is a tool's LAST attempt,
# that refusal turned a scan that ran into a failed turn (2026-11-08, #1508).
# Neither the prompt hint nor loop detection (needs 3 identical calls) stopped
# the double call, so the loop does not execute it.
_STARTS_BACKGROUND_JOB = frozenset({SCAN_START_TOOL})

# Blob keys of a parallel step: step * base + position in the list (1-based).
# The single path uses the bare step number, so the two cannot meet.
_PARALLEL_BLOB_KEY_BASE = 1000


# LLM option defaults — used as fallback if prompts/agent.yaml lacks the key.
# YAML always wins when present (keys defined at the bottom of agent.yaml).
# Centralizing the defaults here so they aren't duplicated as inline literals
# at each call site, where they previously read like the source of truth.
# The num_ctx=32768 here is DELIBERATE even when the agent routes to the
# large-context llama-server: the OpenAI-compat path drops num_ctx anyway
# (server --ctx-size governs), while on the in-cluster Ollama fallback it
# protects the fallback model from an oversized KV-cache allocation. The
# backend token budget scales via effective_agent_num_ctx() instead.
# Ollama-PRIMARY gap CLOSED (#1104): _llm_options_or_default raises num_ctx
# to settings.ollama_num_ctx for the budgeted option sets when the agent tier
# runs on Ollama, so budget and request window stay in step.
_DEFAULT_LLM_OPTIONS = {
    "temperature": 0.1, "top_p": 0.2, "num_predict": 2048, "num_ctx": 32768,
}
_DEFAULT_LLM_OPTIONS_RETRY = {
    "temperature": 0.3, "top_p": 0.4, "num_predict": 2048, "num_ctx": 32768,
}
_DEFAULT_LLM_OPTIONS_SUMMARY = {
    "temperature": 0.3, "num_predict": 1500, "num_ctx": 32768,
}
_DEFAULT_LLM_OPTIONS_TOOL_PRESELECT = {
    # 512, not 120: reasoning models spend completion budget on hidden
    # reasoning tokens BEFORE the visible JSON. At 120 the entire budget was
    # consumed by reasoning and the content came back empty, so pre-selection
    # failed to parse on every turn (wasting the call and stuffing ALL tools
    # into the agent prompt). 512 survives moderate reasoning while keeping
    # the call cheap; non-reasoning models are unaffected (they stop early).
    "temperature": 0, "num_predict": 512, "num_ctx": 4096,
}

# Hard workflow prerequisites: a tool the pre-selection LLM may pick cannot
# function without its companion(s), so they are re-added even when the LLM
# prunes them. STRUCTURAL dependencies, not preferences: internal.play_radio
# plays a TuneIn station_id that ONLY mcp.radio.search_stations can resolve —
# drop the search tool and the agent guesses an id and loops.
_AGENT_STEP_REASON_MAX_CHARS = 300


def _build_agent_step_schema(tool_names: list[str], max_parallel: int) -> dict:
    """The agent step's answer as a JSON schema: exactly the three shapes the
    agent prompts teach, nothing else.

    🛑 Why: without it the step is free text that must parse as JSON. On
    qwen3.6 that failed in 205 of 11 211 bench turns (2026-12-23), 26 of them
    gave up after the retry -- e.g. a two-action answer one closing brace
    short, twice, so the documents agent answered "konnte die Anfrage nicht
    bearbeiten" without searching. llama-server enforces `json_schema`
    (`json_object` is NOT enforced; see `_build_preselect_schema`).

    The prompt stays byte-identical: the shapes ARE the ones it already
    shows. Measured on six recorded decision points before building (single
    tool, parallel tools, final answer, a state answer): same decision with
    and without the schema.

    `enum` holds the names the prompt shows this step, so a name the model
    was never offered cannot come back. With no tool on offer only the
    final-answer shape remains. `maxItems` bounds the parallel list at the
    limit the loop enforces anyway (`agent_max_parallel_calls`); see
    `_build_preselect_schema` for why an unbounded array only moves the
    failure.
    """
    # `reason` comes AFTER the action and is bounded: unbounded, the model kept
    # reasoning inside it after it had committed to the action and ran into
    # `num_predict` -- 3 of 6 answers truncated, 8.6 s median, on a correction
    # prompt (2026-12-24). 300 characters: same decisions, none truncated.
    reason = {"type": "string", "maxLength": _AGENT_STEP_REASON_MAX_CHARS}
    # The step only DECIDES that it is done; the answer is written afterwards
    # as plain text (`_write_final_answer`). Inside a JSON string an unescaped
    # ASCII `"` ends the answer: Qwen4 closes German quotes that way and lost
    # the rest of 30 of 42 such answers (bench 2026-12-24). No `reason`
    # either: it cost Qwen4 a second per final step and nothing reads it
    # (probe 2026-12-24: 1.2 s -> 0.2 s).
    final = {
        "type": "object",
        "properties": {"action": {"type": "string", "enum": ["final_answer"]}},
        "required": ["action"],
        "additionalProperties": False,
    }
    if not tool_names:
        return final
    names = list(tool_names)
    single = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": names},
            "parameters": {"type": "object"},
            "reason": reason,
        },
        "required": ["action", "parameters"],
    }
    parallel = {
        "type": "object",
        "properties": {
            "actions": {
                "type": "array",
                "minItems": 1,
                "maxItems": max_parallel,
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": names},
                        "parameters": {"type": "object"},
                    },
                    "required": ["action", "parameters"],
                },
            },
            "reason": reason,
        },
        "required": ["actions"],
    }
    return {"anyOf": [single, parallel, final]}


def _build_area_schema(names: list[str]) -> dict[str, Any]:
    """The answer to the area question: one or two of the offered names."""
    return {
        "type": "array",
        "items": {"type": "string", "enum": names},
        "minItems": 1, "maxItems": 2,
    }


def _build_preselect_schema(tool_names: list[str]) -> dict:
    """A root-level JSON array of tool names, constrained to the names on offer.

    🛑 Why a ROOT ARRAY and not an object: the prompt already asks for an array
    and the parser already expects one, so binding the array shape leaves the
    prompt BYTE-IDENTICAL. Bound and unbound then differed in exactly one
    variable, which made the harness comparison a comparison. An object
    (`{"tools": [...]}`) would have forced a prompt edit and measured two
    changes at once.

    🛑 Verified against the live endpoint before building (cuda.local:8081,
    qwen3.6): llama-server accepts a root-array `json_schema` and enforces it.
    `json_object` is NOT enforced on this build, `json_schema` IS — same finding
    as the typed planner in `orchestrator.py`.

    `enum` is the second half and the stronger one: the model cannot invent a
    tool name, so the registry filter downstream stops being the only thing
    between a hallucinated name and a silent drop. 🛑 Feed it the names that
    are actually IN the prompt, not `get_tool_names()` — those differ when a
    registry entry is `None`, and the gap would let the grammar allow a name
    the model was never shown.

    🛑 `maxItems` is NOT decoration — without it the binding only MOVES the
    failure. Measured against the live endpoint: `uniqueItems` is accepted but
    NOT enforced, so a model nudged toward a different shape emits the same
    valid name over and over until `num_predict` runs out, and the JSON comes
    back TRUNCATED — unparseable again, just for a new reason. Two of three
    adversarial prompts did exactly that. With `maxItems` the grammar bounds the
    array and all three came back parseable and valid. 8 leaves headroom over
    the 3-5 the prompt asks for and over `_with_required_companions`.

    Duplicates inside the bound stay possible (that is what `uniqueItems` not
    being enforced means); they collapse harmlessly, because the caller builds
    a dict keyed by name.
    """
    return {
        "type": "array",
        "maxItems": 8,
        # Assumed, but NOT enforced -- see the docstring. It stays as a
        # statement of intent, but carries no guarantee.
        "uniqueItems": True,
        "items": {"type": "string", "enum": list(tool_names)},
    }


_REQUIRED_TOOL_COMPANIONS: dict[str, tuple[str, ...]] = {
    "internal.play_radio": ("mcp.radio.search_stations",),
}


def _with_required_companions(selected_names: list[str]) -> list[str]:
    """Expand a selected-tool-name list with the structural prerequisites of any
    selected tool (see ``_REQUIRED_TOOL_COMPANIONS``). Pure, order-stable, and
    dedup-safe — unknown tools are untouched. Filtering to actually-available
    tools happens at the call site, so naming a companion that the current role
    lacks is harmless.
    """
    out = list(selected_names)
    seen = set(out)
    for name in selected_names:
        for companion in _REQUIRED_TOOL_COMPANIONS.get(name, ()):
            if companion not in seen:
                out.append(companion)
                seen.add(companion)
    return out


# Option sets whose completion the token budget reserves room for, and which
# therefore must not carry an output cap below that reservation.
#
# `llm_options_summary` belongs here: `_build_summary_answer` is not a short
# recap but the USER'S ANSWER whenever the loop ends without a clean
# final_answer (max steps, loop/same-tool guards, timeouts, a final_answer
# that failed to parse — nine call sites). Its prompt asks for concrete
# numbers, names and links. Excluding it (as #1106 did, on the assumption it
# was meant to be brief) capped exactly the long list answers at 1500 tokens,
# and downstream plugins had to patch the loaded YAML to get around it.
_BUDGETED_OPTION_KEYS = frozenset({"llm_options", "llm_options_retry", "llm_options_summary"})

# Minimum per-result char budget for the ADVISORY soft-target pass to be worth
# applying — below this the agent can't meaningfully read its own tool results
# and the pass is skipped (the hard budget's 200-char emergency floor stays).
_SOFT_TARGET_MIN_RESULT_CHARS = 1000


def _warn_if_truncated(raw_response: Any, model: str, call_type: str, step_num: int | None = None) -> bool:
    """Log + count a completion the model had to cut at the output-token cap.

    A capped completion reaches the user as an ordinary answer that just stops
    mid-sentence — or, on the ReAct path, as unparseable JSON that looks like a
    model failure. Neither left any trace before this, so the only way to notice
    was for someone to read the answer. Returns whether it was truncated so a
    caller can react beyond logging.
    """
    from utils.llm_client import response_was_truncated

    if not response_was_truncated(raw_response):
        return False
    where = f" at step {step_num}" if step_num is not None else ""
    logger.warning(
        f"✂️ LLM output hit the token cap{where} ({call_type}, model={model}) — "
        f"the response is cut off. Raise AGENT_DEFAULT_NUM_PREDICT if this recurs."
    )
    try:
        from utils.metrics import record_llm_response_truncated

        record_llm_response_truncated(model, call_type)
    except Exception as e:
        # WARNING, not debug: this except is the reason the counter's own
        # registration bug went unnoticed while the line above logged happily.
        # A dead metric is invisible precisely because nothing depends on it.
        logger.warning(f"could not record llm truncation metric: {e!r}")
    return True


def agent_answer_tokens() -> int:
    """Answer cap of the agent's calls: the setting, or (0) 1/32 of the model's
    context -- 8192 tokens at 262k, never below the former 2048. A cap remains
    because the calls are not streamed: a looping answer would otherwise run
    into agent_step_timeout and take the whole step with it."""
    return settings.agent_default_num_predict or max(2048, effective_agent_num_ctx() // 32)


def _llm_options_or_default(prompt_key: str, fallback: dict) -> dict:
    """Resolve LLM options from prompts/agent.yaml, falling back to a default.

    Uses explicit `is None` rather than truthiness so an empty/falsy YAML
    value (`{}`, `None` from a missing key, etc.) is distinguished — an
    explicit `{}` from YAML is honoured (no inherited options),
    while a missing key falls through to the in-code fallback.
    """
    cfg = prompt_manager.get_config("agent", prompt_key)
    opts = dict(cfg if cfg is not None else fallback)

    # The token budget RESERVES `agent_default_num_predict` tokens for the
    # answer (see _enforce_token_budget), but the cap actually sent to the
    # model came from a separate literal in the YAML. Raising the setting
    # therefore changed the reservation and NOT the cap, and an answer longer
    # than the YAML value was silently cut mid-sentence. Keep the two in step
    # for the answer-producing calls so one knob governs both.
    #
    # max(): a YAML value ABOVE the setting still wins — this raises a stale
    # floor, it never lowers a deliberately generous cap. Tool pre-selection
    # stays excluded on purpose: it returns a short JSON list of tool names,
    # and its small cap is the point.
    if prompt_key in _BUDGETED_OPTION_KEYS:
        opts["num_predict"] = max(
            int(opts.get("num_predict") or 0), agent_answer_tokens()
        )
        # #1104 follow-up: on an OLLAMA-PRIMARY agent path the request's
        # options.num_ctx governs the actual window, while the token budget
        # follows settings.ollama_num_ctx — a raised OLLAMA_NUM_CTX with the
        # stale 32768 literal meant Ollama silently truncated the prompt HEAD.
        # Keep them in step (max(): a deliberately larger YAML value wins).
        # OpenAI-compat path: untouched — the server drops num_ctx anyway and
        # the 32768 literal deliberately protects the in-cluster FALLBACK
        # model from an oversized KV-cache allocation.
        if not use_openai_for_tier("agent"):
            opts["num_ctx"] = max(
                int(opts.get("num_ctx") or 0), settings.ollama_num_ctx
            )
    return opts


async def _apply_agent_system_prompt_hook(
    json_system_message: str, role: Any, lang: str | None
) -> str:
    """Let a plugin prepend a role-specific system prompt to the agent's system message.

    Fires the ``agent_system_prompt`` hook (``role``, ``lang``). The first
    handler returning a non-empty string has it PREPENDED to ``json_system_message``
    (which carries the "respond only with JSON" format directive); the full ReAct
    format + tools live in the user-message ``agent_prompt``, so prepending adds
    role identity without disturbing the format contract.

    Fail-open by contract: with 0 handlers (e.g. standalone Renfield) the input is
    returned unchanged — byte-identical — and any handler error is swallowed so a
    misbehaving plugin can never break the agent loop.
    """
    try:
        from utils.hooks import run_hooks

        results = await run_hooks("agent_system_prompt", role=role, lang=lang)
        role_sys = next(
            (r for r in (results or []) if isinstance(r, str) and r.strip()), None
        )
        if role_sys:
            return role_sys + "\n\n" + json_system_message
    except Exception as e:  # pragma: no cover - defensive
        logger.debug(f"agent_system_prompt hook skipped: {e}")
    return json_system_message


# Fields that contain large binary data (base64-encoded)
_BLOB_FIELDS = {"content_base64"}


def _extract_blobs(data: any, step_num, blob_store: dict[str, str], blob_meta: dict[int, dict[str, str]] | None = None) -> any:
    """
    Extract large binary fields from tool result data, store them in the
    blob store, and replace with $blob:stepN_field references.

    Handles nested JSON strings from MCP tool results (e.g.
    [{"type": "text", "text": '{"content_base64": "..."}'}]).

    Returns a modified copy of the data with blobs replaced by references.
    """
    if isinstance(data, dict):
        result = {}
        for key, value in data.items():
            if key in _BLOB_FIELDS and isinstance(value, str) and len(value) > 500:
                ref = f"$blob:step{step_num}_{key}"
                blob_store[ref] = value
                size_kb = len(value) * 3 // 4 // 1024  # approx decoded size
                result[key] = ref
                result[f"_{key}_size"] = f"{size_kb}KB"
                logger.debug(f"🗄️ Stored blob {ref} ({size_kb}KB)")
                # Store metadata (filename, mime_type) for auto-attach
                if blob_meta is not None:
                    # Extract integer step from "2" or "2_0" (list index suffix)
                    if isinstance(step_num, int):
                        step_key = step_num
                    else:
                        base = str(step_num).split("_")[0]
                        step_key = int(base) if base.isdigit() else None
                    if step_key is not None:
                        meta = blob_meta.setdefault(step_key, {})
                        if "filename" in data:
                            meta["filename"] = data["filename"]
                        if "mime_type" in data:
                            meta["mime_type"] = data["mime_type"]
                        meta["blob_ref"] = ref
            elif key == "text" and isinstance(value, str) and "content_base64" in value:
                # MCP raw_data format: {"type": "text", "text": "<json_string>"}
                # Parse the nested JSON, extract blobs, re-serialize
                try:
                    parsed = json.loads(value)
                    cleaned = _extract_blobs(parsed, step_num, blob_store, blob_meta)
                    result[key] = json.dumps(cleaned, ensure_ascii=False)
                except (json.JSONDecodeError, TypeError):
                    result[key] = value
            elif isinstance(value, (dict, list)):
                result[key] = _extract_blobs(value, step_num, blob_store, blob_meta)
            else:
                result[key] = value
        return result
    elif isinstance(data, list):
        return [_extract_blobs(item, f"{step_num}_{i}", blob_store, blob_meta) for i, item in enumerate(data)]
    return data


def _resolve_blobs(params: any, blob_store: dict[str, str]) -> any:
    """
    Resolve $blob:stepN_field references in tool call parameters back to
    actual data from the blob store.
    """
    if isinstance(params, dict):
        return {k: _resolve_blobs(v, blob_store) for k, v in params.items()}
    elif isinstance(params, list):
        return [_resolve_blobs(item, blob_store) for item in params]
    elif isinstance(params, str) and params.startswith("$blob:") and params in blob_store:
        logger.debug(f"🗄️ Resolved blob reference {params}")
        return blob_store[params]
    return params


def _parse_agent_json(raw: str) -> dict | None:
    """Read one agent step: a JSON object, or None.

    The step is bound to a schema (`_build_agent_step_schema`, first call and
    retry alike), so the reply is the object itself. The repair stages that
    once stood here (control characters, code fence, brace counting, trim,
    German quotation marks) read no reply in 2376 agent calls of the
    conversation catalog on either model (2026-12-27) and were removed. A
    reply that is not an object goes to the retry of the loop, which asks
    again under the same schema.
    """
    try:
        result = json.loads(raw.strip())
    except json.JSONDecodeError:
        return None
    return result if isinstance(result, dict) else None


#: Top-level keys of the agent's JSON schema. The parse-failure fingerprint
#: reports which of THESE appear — a fixed vocabulary, so the log line can
#: never carry a word of the answer itself.
_AGENT_SCHEMA_KEYS = ("action", "actions", "answer", "parameters", "reason", "thought")

#: The only keys a final answer without ``action`` may carry (#1381).
_BARE_ANSWER_KEYS = frozenset({"answer", "reason"})


def _is_parallel_shape(parsed: dict) -> bool:
    """`{"actions": [...]}` -- the shape the agent prompts teach for several
    independent tools at once. It has no top-level ``action`` by design, so
    the missing-action retry must not discard it (#1722)."""
    actions = parsed.get("actions")
    return settings.agent_parallel_tools and isinstance(actions, list) and bool(actions)


def _entry_shape(entry: Any) -> str:
    """What a malformed entry looks like -- its keys or its type, never its
    content: the parameters of a call are the user's text, and this goes to
    the log, to the client and back into the prompt."""
    if isinstance(entry, dict):
        return "{" + ", ".join(sorted(str(k)[:20] for k in entry)[:6]) + "}"
    return type(entry).__name__


_TOOL_NAME_SHOWN = 80  # an unknown name is echoed; cap what a model can make us echo


def _split_parallel_actions(
    actions: list, resolve: Callable[[str], str | None],
) -> tuple[list[dict], list[str], dict | None]:
    """Sort the entries of an ``actions`` list (#1722).

    Returns ``(calls, unknown, final)``: the entries naming a registered tool
    (name resolved, parameters a dict), what cannot be called -- for an error
    the model can read, not an empty name --, and the first entry that is a
    final answer wrapped into the list.

    An entry that is no object, whose ``action`` is not a string or whose
    ``parameters`` are not an object is reported by its SHAPE: `resolve`
    hashes the name (a list there raises), and a call with parameters the
    loop had to throw away must not run on the tool's defaults. The same
    call twice in one list is one call: the single path would have shown the
    model the first result before it could ask again.
    """
    calls: list[dict] = []
    unknown: list[str] = []
    final: dict | None = None
    seen: set[tuple[str, str]] = set()
    for entry in actions:
        name = entry.get("action") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name.strip():
            unknown.append(_entry_shape(entry))
            continue
        if name == "final_answer":
            final = final or entry
            continue
        resolved = resolve(name)
        parameters = entry.get("parameters")
        if parameters is None:
            parameters = {}
        if not resolved or not isinstance(parameters, dict):
            unknown.append(name[:_TOOL_NAME_SHOWN] if not resolved
                           else f"{resolved} (parameters: {type(parameters).__name__})")
            continue
        key = (resolved, json.dumps(parameters, sort_keys=True, default=str))
        if key in seen:
            continue
        seen.add(key)
        calls.append({"action": resolved, "parameters": parameters})
    return calls, unknown, final


def _prepare_tool_call(action: str, parameters: dict, context: "AgentContext") -> tuple[dict, dict, dict]:
    """A tool call as the plugin hooks see it, as it is executed, and as it
    is shown: e-mail attachments attached, then ``$blob:`` references
    resolved, and for the display everything long replaced by its length.
    One helper for the single and the parallel path -- the parallel one used
    to send the references unresolved (#1722)."""
    if "send_email" in action and context.blob_store:
        parameters = _auto_attach_blobs(parameters, context)
    resolved = _resolve_blobs(parameters, context.blob_store)

    display = {
        k: (f"[{len(v)} chars]" if isinstance(v, str) and len(v) > 200 else v)
        for k, v in parameters.items()
    } if parameters else parameters
    if "attachments" in (display or {}):
        attachments = display.get("attachments")
        display["attachments"] = [
            {k: (f"[{len(v)} chars]" if k == "content_base64" and isinstance(v, str) else v)
             for k, v in att.items()}
            for att in (attachments if isinstance(attachments, list) else [])
            if isinstance(att, dict)
        ]
    return parameters, resolved, display


def _summarize_tool_result(result: dict, blob_key: int, context: "AgentContext", lang: str) -> str:
    """The text of a tool result for the history, with its files moved out.

    Large binary fields go to the blob store (from the data and from a JSON
    message) and the model sees a note instead -- a later e-mail picks them
    up by itself. One helper for both paths: a download in a parallel step
    used to leave the store empty, and the mail went out without the file.

    ``blob_key``: the key the files are stored under. The step number on the
    single path; one key per call in a parallel step, or two downloads of one
    step would overwrite each other.
    """
    blobs_before = len(context.blob_store)
    data = result.get("data")
    data_for_llm = _extract_blobs(data, blob_key, context.blob_store, context.blob_meta) if data else data

    message = result.get("message", "")
    if "content_base64" in message:
        try:
            cleaned = _extract_blobs(json.loads(message), blob_key, context.blob_store, context.blob_meta)
            message = json.dumps(cleaned, ensure_ascii=False)
        except (json.JSONDecodeError, TypeError):
            pass
    message = message or ("No result" if lang == "en" else "Kein Ergebnis")

    if len(context.blob_store) > blobs_before:
        # The model does not need the blob mechanics -- auto-attach handles it.
        meta = context.blob_meta.get(blob_key, {})
        note = "Will be auto-attached to email." if lang == "en" else "Wird automatisch an E-Mail angehängt."
        summary = (f"Document downloaded: {meta.get('filename', 'document.pdf')} "
                   f"({meta.get('mime_type', 'unknown')}). {note}")
        logger.info(f"📎 Stored {len(context.blob_store) - blobs_before} blob(s) under key {blob_key}")
        return summary
    if data_for_llm:
        label = "Data" if lang == "en" else "Daten"
        return _truncate(f"{message} | {label}: {json.dumps(data_for_llm, ensure_ascii=False)}",
                         max_length=settings.agent_response_truncation)
    return _truncate(message, max_length=settings.agent_response_truncation)


def _tool_error_result(error: BaseException, lang: str) -> dict:
    """What a tool that raised came to -- the same on both paths."""
    return {"success": False, "action_taken": False,
            "message": f"Tool error: {error!s}" if lang == "en" else f"Tool-Fehler: {error!s}"}


def _answer_without_action(parsed: dict) -> dict | None:
    """Turn ``{"answer": "<text>"}`` without ``action`` into a final answer (#1381).

    The model sometimes drops the ``action`` key from an otherwise valid final
    answer. The intent is unambiguous, yet the loop discarded a usable answer
    and paid an extra summary LLM call for it. Accepted only when the object
    carries NOTHING but ``answer`` (a non-empty string) and optionally
    ``reason``. Any further key can mean a tool call in another dialect
    (``tool``, ``name``, ``function``) or an interim note before a call
    (``thought`` + "Moment, ich suche …"); ending the loop there would skip
    the tool, so those shapes keep the retry nudge. ``thought`` is not part
    of the agent prompts' schema (`prompts/agent.yaml`), so it gets no
    exception.

    The result goes through the ordinary ``final_answer`` branch and therefore
    through the same output guard as every other answer — the text stays
    untrusted.
    """
    if not set(parsed) <= _BARE_ANSWER_KEYS:
        return None
    answer = parsed.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        return None
    reason = parsed.get("reason")
    return {
        "action": "final_answer",
        "answer": answer,
        "reason": reason if isinstance(reason, str) else "",
    }


def _char_class(ch: str) -> str:
    """A content-free name for one character of a raw LLM response."""
    if ch == '"':
        return "quote"
    if ch in "{}[]":
        return "bracket"
    if ch in ",:":
        return "separator"
    if ch == "\\":
        return "backslash"
    if ch in "\n\r":
        return "newline"
    if ch.isspace():
        return "space"
    if ord(ch) < 0x20:
        return "control"
    if ch.isdigit():
        return "digit"
    if ch.isalpha():
        return "letter"
    return "other"


def _response_fingerprint(raw: str) -> str:
    """Length and a short hash of an LLM response — never its text.

    What INFO and above may say about a raw model response: it carries the
    answer to the user. The text itself goes to DEBUG only.
    """
    text = raw.strip()
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"len={len(text)} sha256={digest}"


def _response_keys(raw: str) -> list[str]:
    """Which agent schema keys occur in a raw response (fixed vocabulary)."""
    return [k for k in _AGENT_SCHEMA_KEYS if re.search(rf'"{k}"\s*:', raw)]


#: How much of one tool error the honest-failure answer is worded from.
_FAILURE_LINE_CAP = 300


#: How much of the previous answer the preselect sees: enough to know what
#: "die", "sie" or "doch nur halb" points at, not the whole reply.
_PRESELECT_THREAD_ANSWER_CHARS = 300


def _preselect_thread(conversation_history: list[dict] | None, lang: str) -> str:
    """The previous exchange for the tool preselect (pass D2): the user's
    message, the answer, and the tools that answer used. Without it a
    follow-up ("Sorry, ich meinte im Esszimmer", "Doch nur halb") reached the
    preselect as a sentence without an object, and the tool it needed was not
    offered (conversation bench 2026-12-22). Empty without a previous
    exchange -- the prompt is then the one it always was."""
    exchange = last_exchange(conversation_history)
    if exchange is None:
        return ""
    user_text, answer_entry = exchange
    return prompt_manager.get(
        "agent", "tool_preselect_thread", lang=lang,
        previous_message=user_text[:_PRESELECT_THREAD_ANSWER_CHARS],
        previous_answer=answer_of(answer_entry)[:_PRESELECT_THREAD_ANSWER_CHARS],
        previous_tools=", ".join(tools_of(answer_entry)) or "-",
    )


def _area_thread(conversation_history: list[dict] | None, lang: str) -> str:
    """The previous exchange for the AREA question: message, answer, the
    tools the answer used and the areas those tools belong to.

    The area question used to carry the tool stage's block, whose rule speaks
    of tools; nothing told it which AREA the previous turn ran in. A follow-up
    ("Was hat sie geschrieben?") was then placed by the wording of the
    previous answer alone, and the tool the continuation needed was outside
    the offer (conversation bench 2026-12-28). Empty without a previous
    exchange."""
    from services.tool_areas import areas

    exchange = last_exchange(conversation_history)
    if exchange is None:
        return ""
    user_text, answer_entry = exchange
    used = tools_of(answer_entry)
    # The area the turn RAN in, when it recorded one. Deriving it from the
    # tools names every area that lists them: a light switched in
    # `smart_home` read "smart_home, routine", the rule below then kept both,
    # and two areas are no area (conversation bench 2026-12-29).
    ran_in = role_of(answer_entry)
    previous_areas = (
        [ran_in] if any(a.name == ran_in for a in areas())
        else [a.name for a in areas() if any(a.lists(t) for t in used)]
    )
    return prompt_manager.get(
        "agent", "tool_area_thread", lang=lang,
        previous_message=user_text[:_PRESELECT_THREAD_ANSWER_CHARS],
        previous_answer=answer_of(answer_entry)[:_PRESELECT_THREAD_ANSWER_CHARS],
        previous_tools=", ".join(used) or "-",
        previous_areas=", ".join(previous_areas) or "-",
    )


def _looks_like_json(text: str) -> bool:
    """Whether an unparsable reply was MEANT as the JSON protocol (a missing
    brace, trailing prose after an object) rather than a plain-prose answer."""
    head = text.lstrip()
    return head.startswith(("{", "[", "```")) or '"action"' in text


def _describe_unparsable(raw: str) -> str:
    """Fingerprint an unparsable agent response WITHOUT its content (#1381).

    The response carries the answer to the user, i.e. user content, so its text
    is never logged. A parse failure is diagnosed from its structure: where the
    direct ``json.loads`` gave up and why (decoder message, position, the
    character class there), whether a string was still open at the end
    (truncation or an unescaped quote), the brace balance outside strings,
    which schema keys occur, and a short hash that recognises the same output
    across log lines.
    """
    text = raw.strip()
    parts = [_response_fingerprint(text)]
    try:
        json.loads(text)
        parts.append("direct=not_an_object")
    except json.JSONDecodeError as e:
        at = _char_class(text[e.pos]) if e.pos < len(text) else "eof"
        parts.append(f"direct={e.msg!r}@{e.pos}({at})")
    depth = 0
    in_string = False
    escape = False
    control_in_string = 0
    for ch in text:
        if escape:
            escape = False
        elif in_string and ch == "\\":
            escape = True
        elif ch == '"':
            in_string = not in_string
        elif in_string:
            if ord(ch) < 0x20:
                control_in_string += 1
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
    keys = _response_keys(text)
    parts += [
        f"starts={_char_class(text[0]) if text else 'eof'}",
        f"ends={_char_class(text[-1]) if text else 'eof'}",
        f"open_string={in_string}",
        f"brace_balance={depth}",
        f"ctrl_in_strings={control_in_string}",
        f"fenced={'```' in text}",
        f"keys={keys}",
    ]
    return " ".join(parts)


def _record_schema_repair(kind: str) -> None:
    """Count an agent response accepted after repairing its shape. Never raises."""
    try:
        from utils.metrics import record_agent_schema_repair

        record_agent_schema_repair(kind)
    except Exception as e:
        logger.warning(f"⚠️ Could not record agent schema repair: {e!r}")


def _record_agent_turn_metrics(context: AgentContext, last_step: AgentStep | None) -> None:
    """Export how many steps an agent run took and how it ended.

    Once per `AgentService.run()` — an orchestrated turn therefore counts once
    PER SUB-AGENT, not once per user message.

    `record_agent_steps` / `record_agent_outcome` existed with their metrics
    registered but had no caller, so renfield_agent_steps_total and
    renfield_agent_outcome_total stayed at 0 forever — and how often a turn
    ended in the summary fallback (the path whose answers were being capped)
    was not measurable at all.

    Outcome: whatever an exit path set on the context (run() overrides it with
    `cancelled` / `error` when the run did not finish), else `final_answer`
    when the run produced one, else `aborted` (the consumer closed the
    generator before any answer).
    """
    try:
        from utils.metrics import record_agent_outcome, record_agent_steps

        if last_step is not None:
            record_agent_steps(last_step.step_number)
        if context.outcome:
            outcome = context.outcome
        elif last_step is not None and last_step.step_type == "final_answer":
            outcome = "final_answer"
        else:
            outcome = "aborted"
        record_agent_outcome(outcome)
    except Exception as e:
        # Metrics must never break the agent loop.
        logger.warning(f"⚠️ Could not record agent turn metrics: {e!r}")


#: How much of the GENERIC tool description the preselect sees.
#:
#: 🛑 The 80 came from #312 and were never justified there -- only the word
#: "compact" stood next to them. What they cost is measured: on "scanne nach
#: xidra" `scan_document` dropped out of the selection and the agent searched
#: Paperless, because the steering text lay beyond the cap.
#:
#: 480 is DERIVED, not chosen. The decisive guards in the `internal.*`
#: descriptions -- the sentences that prevent a wrong pick, e.g. "Use it ONLY
#: for an explicit announcement to everybody" -- start at characters 56, 121,
#: 284, 385 and 472 (measured 2026-10-26). 480 covers all of them.
#:
#: The cost, measured with the real counter: at 106 tools (the worst case
#: observed) 3063 tokens at cap 80 and 6829 at 480 -- i.e. 1.2 % against 2.6 %
#: of a 262,144-token window. The increase is 1.4 percentage points for one
#: classification call.
#:
#: 🛑 The cap does NOT apply to the `tool_hints` entry at all: that is the
#: operator's deliberate steering text and goes along untruncated. Internal
#: tools and federation tools carry no such entry -- their instructions live in
#: the description, which is why the cap had to be enough.
_PRESELECT_DESC_CHARS = 480

#: Tools that get MORE than the default -- per tool, not globally.
#:
#: 🛑 Measured on 2026-10-29 against the REAL prompt (signature `aa62fdb7`), two
#: case sets, 3 repetitions each:
#:
#:     everything at 480        peer 92 %   scanner 91 %
#:     these four in full (+589) peer 92 %   scanner 95 %   <- both
#:     all nine in full (+2640) peer 85 %   scanner 95 %
#:
#: Lifting the cap entirely broke the negative control "suche nach Rechnungen"
#: (3/3 -> 0/3): an ordinary LOCAL search turned into a federated request, so
#: the free text would have left the instance. Hence no global increase.
#:
#: 🛑 And no higher GLOBAL number either: to cover these four completely it would
#: have to go to 706 -- that adds 1719 characters instead of 589 and still cuts
#: five of the nine mid-sentence. A per-tool cap is not just finer here, it is
#: the only shape that gets the content complete and keeps the length small.
#:
#: The numbers are the FULL length of the respective description. If a text
#: grows, its budget cuts it again -- `test_preselect_budget.py` catches that,
#: and the overall ceiling there makes any increase a visible decision instead
#: of a silent one.
#:
#: Deliberately NOT here: `reindex_documents` (+672),
#: `list_unfiled_documents` (+399), `forward_attachment_to_paperless` (+385),
#: `paperless_dedupe` (+355), `ingest_status` (+240). Their endings carry
#: weight too, but the measurement shows no gain (+829 instead of +589 brought
#: 0 points). They want editorial shortening, not a budget.
_PRESELECT_DESC_BUDGET: dict[str, int] = {
    "internal.system_health": 562,
    "internal.list_chunkless_documents": 614,
    "internal.refile_to_paperless": 627,
    "internal.find_duplicate_documents": 706,
}


async def choose_areas(
    message: str,
    agent_client,
    agent_model: str,
    lang: str,
    conversation_history: list[dict] | None,
    known_context: str = "",
    session_id: str | None = None,
) -> list[str] | None:
    """Ask the model which one or two areas a turn belongs to.

    The one classification of a chat turn (stage 5): the chat path asks it
    before it builds the agent, and a turn with exactly one area then runs
    that area's role. `[]` means none of the areas, None means the question
    could not be answered (no areas, missing prompt, timeout, unusable
    reply) -- the two are different and the caller must not mix them.
    """
    from services.tool_areas import areas

    known = areas()
    if not known:
        return None
    none_name = prompt_manager.get("agent", "tool_area_none_name", lang=lang) or "none"
    none_line = prompt_manager.get("agent", "tool_area_none", lang=lang) or ""
    area_list = "\n".join(
        f"- {a.name}: {a.description.get(lang) or a.description.get('de') or ''}" for a in known
    ) + f"\n- {none_name}: {none_line}"
    prompt = prompt_manager.get(
        "agent", "tool_area_prompt", lang=lang, message=message,
        thread=_area_thread(conversation_history, lang) + (
            # What the turn already knows about the user (memories, graph,
            # plugin facts) stands before the choice.
            prompt_manager.get("agent", "tool_area_known", lang=lang, known=known_context.strip())
            if known_context.strip() else ""
        ) + prompt_manager.supplement("agent", "tool_area", agent_model, lang),
        area_list=area_list,
    )
    if not prompt:
        return None
    kwargs = get_classification_chat_kwargs(agent_model)
    kwargs["format"] = _build_area_schema([a.name for a in known] + [none_name])
    options = _llm_options_or_default(
        "llm_options_tool_preselect", _DEFAULT_LLM_OPTIONS_TOOL_PRESELECT,
    )
    call = {
        "model": agent_model,
        "messages": [{"role": "user", "content": prompt}],
        "options": options, **kwargs,
    }
    try:
        await _maybe_dump_prompt(settings, session_id, 0, "areas", call)
        with observe_duration(record_llm_call, agent_model, "agent_preselect_areas"):
            raw = await asyncio.wait_for(
                agent_client.chat(**call), timeout=settings.agent_preselect_timeout,
            )
        chosen = json.loads(extract_response_content(raw) or "")
    except Exception as e:
        logger.warning("Area question failed ({})", type(e).__name__)
        return None
    if not isinstance(chosen, list) or not chosen:
        logger.warning("Area question: unusable response")
        return None
    names = {a.name for a in known}
    picked = list(dict.fromkeys(c for c in chosen if c in names))
    if not picked and none_name not in chosen:
        logger.warning("Area question: no known area in the response")
        return None
    logger.info("Area question: {}", picked or "no area")
    return picked


# An area with at most this many tools of its own is offered whole; the same
# bound below which a role's registry gets no pre-selection at all.
_SMALL_AREA_TOOLS = 6
#: The tool the knowledge-base switch of the chat input pins into the offer.
KNOWLEDGE_SEARCH_TOOL = "internal.knowledge_search"


def internal_filter_for_turn(role, knowledge_requested: bool) -> list[str] | None:
    """The internal tools of *role* for one turn.

    With the knowledge-base switch on, the search tool joins a scoped role's
    list, so the turn still runs as the role its area settled (tool scope,
    sub-intent, plugin tool filter, output gate) and can search all the same.
    None stays None: the unscoped role already holds every tool.
    """
    tools = role.internal_tools
    if not knowledge_requested or tools is None or KNOWLEDGE_SEARCH_TOOL in tools:
        return tools
    return [*tools, KNOWLEDGE_SEARCH_TOOL]


async def tools_a_stored_correction_names(
    corrections: list[dict], role, open_role, mcp_manager, message: str,
) -> dict:
    """The tools the nearest stored correction names, taken from the unscoped
    role's registry: `{name: definition}`, empty when it names no tool.

    A turn runs in the area the area question chose, and the tools a
    correction names may sit outside it -- that the turn landed elsewhere is
    what the user corrected. The area question is not told: measured
    2026-12-29, one model followed such a hint and the other kept its area in
    10 of 10. The tools are handed to the agent instead, whatever the area.
    The registry passes the plugin filter of the TURN's role like every other
    registry of the turn; permissions are checked at execution as always.
    """
    if not corrections or open_role is None:
        return {}
    from utils.hooks import run_hooks

    registry = await AgentToolRegistry.create(
        mcp_manager=mcp_manager,
        server_filter=open_role.mcp_servers,
        federation=open_role.federation,
        internal_filter=open_role.internal_tools,
    )
    await run_hooks("filter_agent_tools", registry=registry, role=role, message=message)
    names = _tools_pinned_by_correction(corrections[0].get("corrected_value"), registry._tools)
    return {name: registry._tools[name] for name in names}


def _tools_pinned_by_correction(
    corrected_intent: str | None, registry: dict,
) -> list[str]:
    """Which tools a user correction pins down against the preselect.

    🛑 The "correct & re-answer" menu groups the MCP tools BY SERVER: the label
    is the server name ("Scanner") and the submitted value is the FIRST tool of
    that server, standing in
    (`IntentCorrectionButton.tsx:57-67`). So whoever picks "Scanner" means the
    server -- not the stand-in that happens to sit first. Forcing exactly that
    one would mean reinterpreting a correction as a different tool.

    - `mcp.<server>.<tool>` -> ALL tools of that server
    - `internal.<x>`        -> exactly this tool (no server behind it)
    - anything else (`knowledge.ask`, `general.conversation`, unknown values)
      -> nothing; the role keeps deciding there

    Reported on 2026-10-26: "wenn ich über falsch erkannt den scanner
    auswähle, sollte das eine Auswirkung haben."
    """
    if not corrected_intent:
        return []
    parts = corrected_intent.split(".")
    if parts[0] == "mcp" and len(parts) >= 3:
        prefix = f"mcp.{parts[1]}."
        return sorted(n for n in registry if n.startswith(prefix))
    if corrected_intent in registry:
        return [corrected_intent]
    return []


def preselect_input_signature(preselect_prompt: str) -> str:
    """A short fingerprint of the FINISHED preselect prompt.

    🛑 Why, measured on 2026-10-26. On the same message ("scanne nach xidra") the
    preselect produced two different results across nine runs: seven times the
    scanner tools, twice the document search. The log said "3/33" both times --
    so there was NO way to tell whether the input had changed or the model was
    wavering. Three misdiagnoses came out of that gap; the third would have
    shipped a regression had it not been measured first.

    With the fingerprint the question is settled at a glance: same signature
    and a different result means the input was identical; a different signature
    means the list changed (order, or a tool arriving or dropping out).

    🛑 What is hashed is the COMPOSED prompt, nothing selected out of it. Two
    earlier versions were too narrow, and each time the claim "same signature
    means identical input" was false because of it:

    - Version 1 took only `tool_names`. A changed hint text -- through a
      ConfigMap patch, as happened on 2026-10-26 -- reshaped the prompt and
      left the signature untouched.
    - Version 2 took `lang` + `tool_list`. The MESSAGE was missing, and the log
      line only shows `message[:60]`: two queries agreeing in the first 60
      characters and diverging after would have shown an identical message
      AND an identical signature across two different prompts. On top of that
      `lang` is the REQUESTED code, not the resolved template -- for a
      language without an entry of its own `prompt_manager` falls back to the
      default, and the signature would have claimed a change where the prompt
      was byte-for-byte the same.

    The finished prompt carries all four inputs: resolved template, language,
    message and tool list -- and it cannot go stale when a fifth one is added.
    The list's order is included because it is in the text.

    Both found in the review of #1413, before it was merged.
    """
    return hashlib.sha1(
        preselect_prompt.encode("utf-8"), usedforsecurity=False,
    ).hexdigest()[:8]


def preselect_tool_line(name: str, tool) -> str:
    """One line of the tool list for the preselect.

    🛑 ONE pure function, so test and production use the same one. The first
    version of the tests rebuilt the line themselves -- and was therefore
    tautological: both negative controls stayed green although the production
    path was cut apart. A test that checks its own copy proves nothing.

    The operator's `tool_hints` entry goes along UNTRUNCATED; only the
    vendor's generic description is cut to `_PRESELECT_DESC_CHARS`. The hint
    also sits at the END of `description` (see
    `mcp_client._tool_info_from_mcp`) and is subtracted there, otherwise it
    would appear twice in the line.
    """
    # 🛑 `str()` is not decoration: the registry guarantees no types, and the
    # predecessor got away with it because `desc[:80]` works on anything. My
    # first version called `.endswith()` and thereby broke
    # `test_max_steps_reached` (a mock as the description) -- a regression the
    # test caught immediately. The function stays total.
    desc = str(getattr(tool, "description", "") or "")
    hint = str(getattr(tool, "hint", "") or "")
    if hint and desc.endswith(hint):
        desc = desc[: len(desc) - len(hint)].rstrip()
    limit = _PRESELECT_DESC_BUDGET.get(name, _PRESELECT_DESC_CHARS)
    desc_line = f"- {name}: {desc[:limit]}"
    return f"{desc_line} {hint}" if hint else desc_line



def _record_context_vars(context: AgentContext, tool: str, result: dict) -> None:
    """Collect the context variables of one (compacted) tool result into the turn.

    The one place both tool paths (sequential and parallel) extract — the
    parallel path once skipped it. A failing extractor must not cost the turn.
    """
    from services.context_extractor import extract_context_vars

    try:
        extracted = extract_context_vars(tool, result)
    except Exception as e:
        logger.warning(f"Context var extraction failed for {tool}: {error_text_without_content(e)}")
        return
    if extracted:
        context.extracted_vars.update(extracted)

class AgentService:
    """
    ReAct Agent Loop — iteratively calls tools until a final answer is produced.

    Usage:
        async for step in agent.run(message, ollama, executor, ...):
            # step is an AgentStep with step_type and content
            await websocket.send_json(step_to_ws_message(step))
    """

    #: `(user_id,)` when the prompt's personal lookups run for another
    #: identity than the tools do; None = the same one (`set_prompt_asker`).
    #: Class-level like the next one: tests build the service without
    #: `__init__`.
    _prompt_asker: tuple[int | None] | None = None
    #: The user switched the knowledge base on for this turn
    #: (`request_knowledge_base`).
    _knowledge_requested: bool = False
    #: The answer is read aloud, not displayed (`answer_is_spoken`).
    _spoken_answer: bool = False

    def __init__(
        self,
        tool_registry: AgentToolRegistry,
        max_steps: int | None = None,
        step_timeout: float | None = None,
        total_timeout: float | None = None,
        role: Optional["AgentRole"] = None,
        chosen_areas: list[str] | None = None,
    ):
        self.tool_registry = tool_registry
        self.role = role
        # Role overrides take priority, then explicit params, then settings
        self.max_steps = max_steps or (role.max_steps if role else None) or settings.agent_max_steps
        self.step_timeout = step_timeout or settings.agent_step_timeout
        self.total_timeout = total_timeout or settings.agent_total_timeout
        self._prompt_key = (role.prompt_key if role else None) or "agent_prompt"
        # The one area the open loop chose for this turn (None: a scoped
        # role, no area, or two areas). Read by the caller after the run.
        self.chosen_area: str | None = None
        # The areas the caller already asked for (None: ask here).
        self._given_areas: list[str] | None = chosen_areas
        self._role = role  # exposed to the agent_system_prompt hook (plugin role prompts)
        self._preselected_tools: dict | None = None

    def _resolve_offered(self, name: str) -> str | None:
        """Resolve a tool name the model emitted -- inside this turn's offer only.

        The offer (the pre-selection) is what the prompt and the step schema
        show. It is also the boundary of what a step may run: a name the
        registry knows but the turn did not offer is refused like an unknown
        one. The schema keeps a model on the offer; this holds where no schema
        does (native function calling, a recovered send, text a tool result
        smuggled into the step). No pre-selection means the whole registry
        was offered.
        """
        resolved = self.tool_registry.resolve_tool_name(name)
        if resolved is None or self._preselected_tools is None:
            return resolved
        return resolved if resolved in self._preselected_tools else None

    def _should_use_native_fc(self, agent_client) -> bool:
        """Whether this step should use native function calling.

        Requires both the role to opt in (``native_function_calling: true``
        in ``config/agent_roles.yaml``) AND the agent client to advertise
        ``supports_native_tools = True``. Default is False so the ReAct
        path stays unchanged for every role that hasn't explicitly opted in.

        Benchmarks show Native FC regresses tool-selection accuracy on both
        qwen3.5:27b and qwen3.6:35b. They are not in this repository: the
        one of 2026-04-16 lives in the Reva repository under `docs/`, the
        one of 2026-04-21 only on its branch `eval/qwen3.6`. Keep
        the flag off unless a specific role + model pairing benchmarks
        clean in your own data.
        """
        role_enabled = bool(getattr(self.role, "native_function_calling", False))
        client_capable = bool(getattr(agent_client, "supports_native_tools", False))
        return role_enabled and client_capable

    @staticmethod
    def _native_fc_parsed(raw_response) -> tuple[dict | None, str]:
        """Extract an agent-loop `parsed` dict from a native-FC response.

        Returns ``(parsed, response_text)`` where ``response_text`` is the
        assistant content used for token tracking + logging, and ``parsed``
        is one of:

        - ``{"action": "<tool>", "parameters": {...}, "reason": "native_fc"}``
          when the model emitted tool_calls (first call used; additional
          calls are logged and ignored for parity with the ReAct loop).
        - ``{"action": "final_answer", "answer": "<text>", "reason": "native_fc"}``
          when the model emitted assistant content and no tool_calls.
        - ``None`` when neither tool_calls nor content is present — caller
          handles via the existing retry-nudge branch.

        Handles both attribute-style (``raw_response.message.tool_calls``)
        and dict-style (``raw_response["message"]["tool_calls"]``) responses
        because different LLM client adapters (OpenAI vs Ollama vs Anthropic)
        return slightly different shapes.
        """
        # Normalise the response envelope.
        msg = getattr(raw_response, "message", None)
        if msg is None and isinstance(raw_response, dict):
            msg = raw_response.get("message") or {}
        if msg is None:
            return None, ""

        def _field(obj, key, default=None):
            if hasattr(obj, key):
                return getattr(obj, key, default)
            if isinstance(obj, dict):
                return obj.get(key, default)
            return default

        content = _field(msg, "content", "") or ""
        tool_calls = _field(msg, "tool_calls", None)

        if tool_calls:
            # Take the first call; the existing agent loop processes one tool per step.
            tc = tool_calls[0]
            fn = _field(tc, "function", {}) or {}
            name = _field(fn, "name", "") or ""
            args = _field(fn, "arguments", {})
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args else {}
                except json.JSONDecodeError:
                    args = {}
            if not isinstance(args, dict):
                args = {}
            if len(tool_calls) > 1:
                logger.debug(
                    f"Native FC: {len(tool_calls)} tool_calls in one response, "
                    f"using the first ({name}); ignoring the rest"
                )
            parsed = {
                "action": unsanitize_tool_name(name),
                "parameters": args,
                "reason": "native_fc",
            }
            return parsed, content

        if content:
            return {
                "action": "final_answer",
                "answer": content,
                "reason": "native_fc",
            }, content

        return None, ""

    def _is_unscoped_role(self) -> bool:
        """A role that sees every tool (`general`, or no role at all)."""
        role = self.role
        return role is None or (role.mcp_servers is None and role.internal_tools is None)

    async def _preselect_areas(
        self,
        message: str,
        agent_client,
        agent_model: str,
        lang: str,
        conversation_history: list[dict] | None,
        offered: list[str],
        known_context: str = "",
        session_id: str | None = None,
    ) -> list[str] | None:
        """Stage 1 of the two-stage pre-selection: the tools of the chosen
        areas plus the cross-cutting ones (order kept).

        The caller of the service may have asked the area question already
        (`chosen_areas`); otherwise it is asked here. None on any failure: the
        caller then chooses from all tools, the one-stage path. Why two
        stages: services/tool_areas.py.
        """
        from services.tool_areas import areas, tools_of

        picked = self._given_areas
        if picked is None:
            picked = await choose_areas(
                message, agent_client, agent_model, lang, conversation_history, known_context,
                session_id=session_id,
            )
        if picked is None:
            logger.warning("Tool area pre-selection failed — choosing from all {} tools", len(offered))
            return None
        if not picked:
            # No area means no area's tools: only the cross-cutting ones stay
            # on offer, not the whole registry.
            narrowed = tools_of([], offered)
            logger.info(
                "Tool area pre-selection: no area -> {}/{} cross-cutting tools",
                len(narrowed), len(offered),
            )
            return narrowed or None
        narrowed = tools_of(picked, offered)
        logger.info(
            "Tool area pre-selection: {} -> {}/{} tools", picked, len(narrowed), len(offered),
        )
        # An area brings its instructions. One area chosen: the turn runs
        # with that area's prompt and step budget.
        if len(picked) == 1:
            bundle = next((a for a in areas() if a.name == picked[0]), None)
            if bundle is not None:
                self.chosen_area = bundle.name
                self._prompt_key = bundle.prompt_key
                self.max_steps = max(self.max_steps, bundle.max_steps)
        return narrowed

    def _pin_correction(
        self, filtered: dict, corrected_intent: str | None, input_signature: str,
    ) -> None:
        """Add to *filtered* the tools an explicit user correction names.

        Every path that settles the offer runs through here, also the one
        that offers a small area whole: a correction may name a tool outside
        the chosen area.
        """
        if not corrected_intent:
            return
        pinned = _tools_pinned_by_correction(
            corrected_intent, self.tool_registry._tools,
        )
        newly_added = [n for n in pinned if n not in filtered]
        for name in newly_added:
            filtered[name] = self.tool_registry._tools[name]
        # 🛑 ONE line, always -- even when nothing was pinned down.
        # Without it five different cases look identical, namely
        # SILENCE: `knowledge.ask` (no tool behind it), an unknown
        # server, a server the chosen role does not own (palette role
        # hint), a preselect that aborted earlier, and a tool the model
        # had already picked. The next report "my correction did
        # nothing" would then be just as hard to answer as the one that
        # produced this branch.
        logger.info(
            "Tool pre-selection: correction {!r} pinned {} tool(s), "
            "{} newly added{} (in={})",
            corrected_intent, len(pinned), len(newly_added),
            f" {sorted(newly_added)}" if newly_added else "",
            input_signature,
        )

    # Class-level defaults: a service built without __init__ (tests) reads them.
    chosen_area: str | None = None
    _given_areas: list[str] | None = None
    _area_offer: dict | None = None

    async def _preselect_tools(
        self,
        message: str,
        agent_client,
        agent_model: str,
        lang: str = "de",
        corrected_intent: str | None = None,
        session_id: str | None = None,
        conversation_history: list[dict] | None = None,
        known_context: str = "",
    ) -> dict | None:
        """The turn's offer: a dict of tools, or None for the whole registry.

        Once an area is chosen, a tool stage that fails does NOT fall back to
        the whole registry: the offer stays the area's tools. An unscoped
        turn would otherwise get every tool of the instance on a timeout or
        an unusable reply.
        """
        self._area_offer = None
        chosen = await self._choose_tools(
            message, agent_client, agent_model, lang,
            corrected_intent=corrected_intent, session_id=session_id,
            conversation_history=conversation_history, known_context=known_context,
        )
        if chosen is None and self._area_offer is not None:
            whole = dict(self._area_offer)
            self._pin_correction(whole, corrected_intent, "area-fallback")
            logger.warning(
                "Tool pre-selection failed inside a chosen area — offering the area's {} tools",
                len(whole),
            )
            return self._pin_knowledge_search(whole)
        return self._pin_knowledge_search(chosen)

    async def _choose_tools(
        self,
        message: str,
        agent_client,
        agent_model: str,
        lang: str = "de",
        corrected_intent: str | None = None,
        session_id: str | None = None,
        conversation_history: list[dict] | None = None,
        known_context: str = "",
    ) -> dict | None:
        """Pre-select relevant tools via LLM when there are many available.

        Returns filtered tools dict or None (the stage did not decide).
        """
        tool_names = self.tool_registry.get_tool_names()
        if len(tool_names) <= _SMALL_AREA_TOOLS:
            return None

        # Build compact tool list (name + description only, no parameters)
        #
        # 🛑 `_PRESELECT_DESC_CHARS` cuts the vendor's GENERIC description. The
        # operator's `tool_hints` entry goes along UNTRUNCATED, and that is the
        # point: it is written deliberately for exactly this
        # decision.
        #
        # What happens without it, measured 2026-10-26: on "scanne nach
        # xidra" `scan_document` dropped out of the preselect (3 of 33 tools)
        # and the agent reached for `mcp.paperless.search_documents` -- it
        # SEARCHED instead of scanning. The hint NAMED "scanne die Seiten nach
        # <Ziel>" verbatim back then (today that phrasing only survives in the
        # NOT clause of `route_scan`), but it sat behind an English
        # description over 500 characters long and therefore beyond the 80
        # characters this layer saw. The agent itself sees the full text -- it just never got
        # the tool offered.
        # 🛑 ONE list for both. `tool_names` can carry names whose tool is
        # `None`; those drop out here and are then NOT in the prompt. If the
        # schema binding's `enum` were still built from `tool_names`, the
        # grammar would permit a name the model never saw -- and `filtered`
        # below only checks `name in _tools`, not the value, so it would let a
        # `None` tool through. Offer and permitted answer must be the same
        # set.
        offered = [
            name for name in tool_names
            if self.tool_registry._tools.get(name) is not None
        ]
        if self._is_unscoped_role():
            narrowed = await self._preselect_areas(
                message, agent_client, agent_model, lang, conversation_history, offered,
                known_context=known_context,
            )
            if narrowed:
                # A small area is offered whole, the way a scoped role with
                # at most six tools always was (no tool stage, one model call
                # less). Measured 2026-12-26: narrowed to one tool, the
                # follow-up of a reminder lost its subject -- the sibling
                # contracts are part of what the step reads.
                from services.tool_areas import cross_cutting

                shared = cross_cutting(offered)
                own = [n for n in narrowed if n not in shared]
                if 0 < len(own) <= _SMALL_AREA_TOOLS:
                    whole = {n: self.tool_registry._tools[n] for n in own}
                    self._pin_correction(whole, corrected_intent, "small-area")
                    logger.info(
                        "Tool pre-selection: small area, all {} tools offered: {}",
                        len(own), sorted(whole),
                    )
                    return whole
                offered = narrowed
                self._area_offer = {n: self.tool_registry._tools[n] for n in narrowed}
        tool_lines = [
            preselect_tool_line(name, self.tool_registry._tools[name])
            for name in offered
        ]

        tool_list = "\n".join(tool_lines)
        preselect_prompt = prompt_manager.get(
            "agent", "tool_preselect_prompt", lang=lang,
            message=message, tool_list=tool_list,
            thread=_preselect_thread(conversation_history, lang)
            + prompt_manager.supplement("agent", "tool_preselect", agent_model, lang),
        )
        if not preselect_prompt:
            # 🛑 This too is a silent fallback to ALL tools: a missing or
            # renamed prompt key turns the preselect off without leaving a
            # trace. The absence of the line is then indistinguishable from
            # "fewer than 7 tools" to
            # unterscheiden.
            logger.warning(
                "Tool pre-selection disabled: no `tool_preselect_prompt` "
                "for lang={} — using all {} tools", lang, len(tool_names),
            )
            return None

        # Compute once and pass to every log line: loguru evaluates its
        # arguments eagerly, even when a line is never
        # erscheint.
        input_signature = preselect_input_signature(preselect_prompt)

        # 🛑 The whole prompt, behind a switch of its OWN -- not behind DEBUG.
        # The sink in `main.py` is global and single-level; a DEBUG run would
        # also write stored messages and memory excerpts from other modules.
        # This switch opens exactly this line. It is dark because the prompt
        # carries the user's message UNTRUNCATED.
        if settings.agent_preselect_prompt_dump:
            # 🛑 `{!r}` and not `{}`: the prompt carries the user's message
            # VERBATIM, and a newline in it could otherwise forge arbitrary
            # log lines. The same reasoning as with the correction value and
            # `chat_handler.py:1733`. Side
            # effect: the excerpt stays ONE line and is therefore greppable.
            logger.info(
                "Tool pre-selection PROMPT (in={}): {!r}",
                input_signature, preselect_prompt,
            )

        try:
            classification_kwargs = get_classification_chat_kwargs(agent_model)
            preselect_options = _llm_options_or_default(
                "llm_options_tool_preselect", _DEFAULT_LLM_OPTIONS_TOOL_PRESELECT,
            )
            # 🛑 Without the binding an unparseable answer is possible BY
            # DESIGN, and it costs not the preselect but its entire effect:
            # the `except` branch below returns `None`, and then ALL tools end
            # up in the agent prompt. Observed live on 2026-10-28 -- the model
            # answered "scanne nach x-idra" with the shape of a tool CALL
            # (`"query": "xidra"` plus `"reason"`, without closing braces)
            # instead of with the list. The same input scored 5/5 in the probe
            # run; the miss was not in the prompt but in the free form of the
            # answer.
            # Bound on every call, no switch: Qwen 4 wrapped the free answer in
            # a code fence in 30 of 50 turns where the binding was off
            # (2027-01-01), qwen3.6 in none -- the same cases passed equally
            # often bound and unbound on qwen3.6.
            classification_kwargs["format"] = _build_preselect_schema(offered)
            # One dict for the dump AND the call (#1793): the file cannot
            # drift from what the client receives.
            call_kwargs: dict = dict(
                model=agent_model,
                messages=[{"role": "user", "content": preselect_prompt}],
                options=preselect_options,
                **classification_kwargs,
            )
            await _maybe_dump_prompt(settings, session_id, 0, "preselect", call_kwargs)
            with observe_duration(record_llm_call, agent_model, "agent_preselect"):
                raw_response = await asyncio.wait_for(
                    agent_client.chat(**call_kwargs),
                    timeout=settings.agent_preselect_timeout,
                )
            response_text = extract_response_content(raw_response) or ""

            # Parse JSON array from response
            selected = json.loads(response_text)
            # 🛑 An EMPTY list is an answer, not a failure: the task needs no
            # tool (#1599). Behind its switch it offers none -- and still runs
            # through the correction pinning below, because a user correction
            # is the way out of a wrong `[]`. Only a parsed list that is empty
            # counts; everything else stays on the fallback to ALL tools.
            no_tool_needed = (
                settings.agent_preselect_empty_means_none
                and isinstance(selected, list) and not selected
            )
            if no_tool_needed:
                logger.info(
                    # The MODEL's verdict; a correction may still pin tools
                    # below, and says so in its own line.
                    "Tool pre-selection: the task needs no tool (in={}) "
                    "— the model chose none of {}", input_signature, len(tool_names),
                )
            elif not isinstance(selected, list) or not selected:
                # 🛑 The most common case is an EMPTY list (the task needs no
                # tool), and empty is falsy -- hence the same branch. `in=`
                # belongs here too: this path falls back to ALL tools, and
                # that is exactly the incident the signature is meant to
                # clear up.
                logger.warning(
                    "Tool pre-selection unusable response (in={}): {} {} "
                    "— using all {} tools",
                    input_signature, type(selected).__name__,
                    _response_fingerprint(response_text), len(tool_names),
                )
                logger.debug("Tool pre-selection unusable response text: {}", logged_content(response_text))
                return None

            # Re-add any structural prerequisites the LLM pruned (e.g. it picked
            # internal.play_radio but dropped mcp.radio.search_stations, which it
            # needs to resolve the station_id). Filtered against the registry below.
            selected = _with_required_companions(selected)

            # Filter to valid tool names
            filtered = {
                name: self.tool_registry._tools[name]
                for name in selected
                if name in self.tool_registry._tools
            }

            # 🛑 An explicit user correction overrides the preselect. Until
            # 2026-10-26 the `chat_handler` only derived the ROLE from it and
            # threw the rest away -- and in every reported miss the role was
            # already the right one. So the correction had no effect, because
            # the layer BELOW removed the tool again. Someone who says "that
            # was a scan" has settled the question; a preselect model must not
            # reopen it.
            #
            # 🛑 And the whole SERVER at that, not the named tool: the menu
            # groups MCP tools by server, shows the server name ("Scanner")
            # and submits the FIRST tool of that server as a stand-in
            # (`IntentCorrectionButton.tsx:57-67`). Forcing exactly that
            # stand-in would be wrong -- the user means "this is a scanner
            # matter", not "call `list_scanners`". An `internal.<x>`, by
            # contrast, IS one tool and stays one.
            self._pin_correction(filtered, corrected_intent, input_signature)

            if no_tool_needed:
                # `{}` and NOT `None`: `None` means "no preselect, use all".
                # Every consumer tells the two apart with `is not None` /
                # `isinstance(..., dict)`, never by truthiness.
                return filtered

            if not filtered:
                logger.warning(
                    "Tool pre-selection matched 0 valid tools (in={}) "
                    "— using all {}", input_signature, len(tool_names),
                )
                return None

            # 🛑 The NAMES belong in the line, not just the count. "3/33 tools
            # selected" does not say whether the ONE right tool was among them
            # -- and that was exactly the question on 2026-10-26: on "scanne
            # nach xidra" the agent reached for the Paperless search three
            # times, and the log could not settle whether `scan_document` was
            # never offered or merely not chosen. A count without names is
            # nearly worthless for diagnosis; the list is short and the space
            # costs nothing.
            # 🛑 `in=` is the fingerprint of the OFFERED list including its
            # order. Without it, on 2026-10-26 there was no way to tell whether
            # a changing result came from a changed input or from the model --
            # see `preselect_input_signature`.
            logger.info(
                "Tool pre-selection: {}/{} tools selected for: {} (in={}) -> {}",
                len(filtered), len(tool_names), logged_content(message, 60),
                input_signature, sorted(filtered),
            )
            # 🛑 At DEBUG, one digest of ITS line per tool, in list order.
            # Writing the full lines here would be unusable (they carry the
            # hint texts, orders of magnitude more), but the bare NAMES would
            # be too: a changed `in=` would then only say THAT something
            # changed, never WHAT. With the per-line digest the tool that
            # moved can be named.
            logger.debug(
                "Tool pre-selection input (in={}): {}",
                input_signature,
                [f"{name}:{preselect_input_signature(desc_line)[:4]}"
                 for name, desc_line in zip(tool_names, tool_lines, strict=False)],
            )
            return filtered

        except (TimeoutError, json.JSONDecodeError, Exception) as e:
            logger.warning(
                "Tool pre-selection failed (in={}, using all {} tools): {}: {}",
                input_signature, len(tool_names), type(e).__name__, e,
            )
            return None

    async def _apply_adaptive_tool_budget(
        self,
        message: str,
        context: AgentContext,
        conversation_history: list[dict] | None,
        memory_context: str,
        document_context: str,
        lang: str,
        build_kwargs: dict,
        *,
        budget_tokens: int,
        reserved: int,
    ) -> tuple[str, int, int, int] | None:
        """Shared adaptive tool-result pass (Pass 0 of the budget ladder, also
        the soft-target pass): measure the prompt skeleton, distribute the
        remaining headroom over the tool results via
        ``context.tool_result_budget_chars``, rebuild.

        Returns ``(prompt, prompt_tokens, per_result_chars, n_results)``, or
        ``None`` when there are no tool results to shrink. Leaves
        ``tool_result_budget_chars`` at the applied value (the returned prompt
        was built with it).
        """
        from utils.token_counter import token_counter

        tool_result_steps = [
            s for s in context.steps
            if s.step_type == "tool_result" and (s.data is not None or s.content)
        ]
        if not tool_result_steps:
            return None
        context.tool_result_budget_chars = 1  # minimal — just get the skeleton
        prompt = await self._build_agent_prompt(
            message, context, conversation_history,
            memory_context=memory_context, document_context=document_context,
            lang=lang, **build_kwargs,
        )
        skeleton_tokens = token_counter.count(prompt)
        token_headroom = max(0, budget_tokens - reserved - skeleton_tokens)
        total_chars_budget = int(token_headroom * 3.5)
        n_results = len(tool_result_steps)
        per_result_chars = max(200, total_chars_budget // max(1, n_results))
        context.tool_result_budget_chars = per_result_chars
        prompt = await self._build_agent_prompt(
            message, context, conversation_history,
            memory_context=memory_context, document_context=document_context,
            lang=lang, **build_kwargs,
        )
        return prompt, token_counter.count(prompt), per_result_chars, n_results

    async def _enforce_token_budget(
        self,
        prompt: str,
        context: AgentContext,
        message: str,
        conversation_history: list[dict] | None,
        memory_context: str,
        document_context: str,
        lang: str,
        **build_kwargs,
    ) -> tuple[str, str, str, list[dict] | None]:
        """Enforce token budget via progressive prompt reduction.

        Returns (prompt, memory_context, document_context, conversation_history)
        — possibly reduced to fit within budget.
        """
        from utils.token_counter import token_counter

        # Backend-aware: the OpenAI-compat llama-server ignores client num_ctx
        # (its --ctx-size governs), so when the agent tier routes there the
        # budget may fill the declared llm_openai_num_ctx instead of the
        # Ollama window.
        max_tokens = effective_agent_num_ctx()
        reserved = agent_answer_tokens()
        threshold = settings.agent_budget_threshold

        prompt_tokens = token_counter.count(prompt)
        utilization = (prompt_tokens + reserved) / max_tokens
        passes_run: list[str] = []

        # Canonical entry-log line. Stable format consumed by Reva's
        # `test_token_budget_logged` E2E assertion and any future grafana
        # log-based dashboard. Subsequent "Budget pass N (...)" lines remain
        # for per-reduction observability. `:.1%` retains one decimal so a
        # 0.8% load doesn't truncate to a misleading `(0%)`.
        logger.info(
            f"Token budget: {prompt_tokens + reserved}/{max_tokens} ({utilization:.1%})"
        )

        try:
            if utilization <= threshold:
                # Soft prompt target (#1104): the hard budget only protects the
                # context WINDOW; on a 256k server a legally huge prompt still
                # costs painful prefill latency. Above the (optional) target,
                # run ONLY the adaptive tool-result pass against the target —
                # history/memory/documents stay untouched.
                target = settings.agent_prompt_target_tokens
                if target and prompt_tokens + reserved > target:
                    from utils.metrics import record_budget_reduction

                    soft_budget = min(target, int(max_tokens * threshold))
                    soft = await self._apply_adaptive_tool_budget(
                        message, context, conversation_history,
                        memory_context, document_context, lang, build_kwargs,
                        budget_tokens=soft_budget, reserved=reserved,
                    )
                    # The soft target is ADVISORY (latency control), never an
                    # emergency: if the target is so tight relative to the
                    # prompt skeleton that tool results would be crushed to
                    # near the 200-char floor (agent can't read its own
                    # results any more), revert and let the prompt pass — the
                    # hard budget still protects the window.
                    if soft is not None and soft[2] >= _SOFT_TARGET_MIN_RESULT_CHARS:
                        prompt, prompt_tokens, per_result_chars, n_results = soft
                        utilization = (prompt_tokens + reserved) / max_tokens
                        record_budget_reduction("soft_target_tool_budget")
                        passes_run.append("soft_target_tool_budget")
                        logger.info(
                            f"Budget soft-target pass: {prompt_tokens + reserved}"
                            f"/{target} target ({per_result_chars} chars/result "
                            f"x {n_results} results)"
                        )
                    elif soft is not None:
                        context.tool_result_budget_chars = 0
                        logger.warning(
                            f"Soft prompt target {target} leaves <"
                            f"{_SOFT_TARGET_MIN_RESULT_CHARS} chars/result "
                            f"(skeleton too large) — soft pass skipped; raise "
                            f"AGENT_PROMPT_TARGET_TOKENS"
                        )
                return prompt, memory_context, document_context, conversation_history

            logger.warning(
                f"Token budget over threshold: {utilization:.0%} "
                f"({prompt_tokens} tokens + {reserved} reserved / {max_tokens} max)"
            )
            from utils.metrics import record_budget_reduction

            # Pass 0: Adaptive tool result budgeting via _serialize_for_prompt.
            # With a soft target set, Pass 0 sizes toward min(target, hard) —
            # otherwise a prompt just OVER the hard threshold would come out
            # ~3x LARGER than one just under it (the soft pass squeezed the
            # latter to the target, while Pass 0 refilled the former to 85%
            # of the window — a non-monotonic latency inversion).
            pass0_budget = int(max_tokens * threshold)
            if settings.agent_prompt_target_tokens:
                pass0_budget = min(settings.agent_prompt_target_tokens, pass0_budget)
            pass0 = await self._apply_adaptive_tool_budget(
                message, context, conversation_history,
                memory_context, document_context, lang, build_kwargs,
                budget_tokens=pass0_budget, reserved=reserved,
            )
            if pass0 is not None:
                prompt, prompt_tokens, per_result_chars, n_results = pass0
                utilization = (prompt_tokens + reserved) / max_tokens
                record_budget_reduction("adaptive_tool_budget")
                passes_run.append("adaptive_tool_budget")
                logger.info(
                    f"Budget pass 0 (adaptive tool budget): {utilization:.0%} "
                    f"({per_result_chars} chars/result x {n_results} results)"
                )
                if utilization <= threshold:
                    return prompt, memory_context, document_context, conversation_history
            context.tool_result_budget_chars = 0  # reset for fallback passes

            # Pass 1: Halve conversation history
            if conversation_history and len(conversation_history) > 3:
                conversation_history = conversation_history[-3:]
                prompt = await self._build_agent_prompt(
                    message, context, conversation_history,
                    memory_context=memory_context,
                    document_context=document_context,
                    lang=lang, **build_kwargs,
                )
                prompt_tokens = token_counter.count(prompt)
                utilization = (prompt_tokens + reserved) / max_tokens
                record_budget_reduction("halve_history")
                passes_run.append("halve_history")
                logger.info(f"Budget pass 1 (halve history): {utilization:.0%}")
                if utilization <= threshold:
                    return prompt, memory_context, document_context, conversation_history

            # Pass 2: Drop memory context
            if memory_context:
                prompt = await self._build_agent_prompt(
                    message, context, conversation_history,
                    memory_context="",
                    document_context=document_context,
                    lang=lang, **build_kwargs,
                )
                prompt_tokens = token_counter.count(prompt)
                utilization = (prompt_tokens + reserved) / max_tokens
                record_budget_reduction("drop_memory")
                passes_run.append("drop_memory")
                logger.info(f"Budget pass 2 (drop memory): {utilization:.0%}")
                if utilization <= threshold:
                    return prompt, "", document_context, conversation_history

            # Pass 3: Drop document context
            if document_context:
                prompt = await self._build_agent_prompt(
                    message, context, conversation_history,
                    memory_context="",
                    document_context="",
                    lang=lang, **build_kwargs,
                )
                prompt_tokens = token_counter.count(prompt)
                utilization = (prompt_tokens + reserved) / max_tokens
                record_budget_reduction("drop_documents")
                passes_run.append("drop_documents")
                logger.info(f"Budget pass 3 (drop documents): {utilization:.0%}")
                if utilization <= threshold:
                    return prompt, "", "", conversation_history

            # Pass 4: Truncate history results. The 500-char floor is the
            # DELIBERATE last-resort emergency crush — it only fires when the
            # prompt is still over budget after every gentler pass, where
            # fitting the window beats honoring the operator's configured
            # tool-result caps. Note it mutates step.content in place, so it
            # sticks for the remaining steps of this turn.
            context.truncate_history_results(max_chars=500)
            prompt = await self._build_agent_prompt(
                message, context, conversation_history,
                memory_context="",
                document_context="",
                lang=lang, **build_kwargs,
            )
            prompt_tokens = token_counter.count(prompt)
            utilization = (prompt_tokens + reserved) / max_tokens
            record_budget_reduction("truncate_results")
            passes_run.append("truncate_results")
            logger.info(f"Budget pass 4 (truncate results): {utilization:.0%}")
            return prompt, "", "", conversation_history
        finally:
            # Expose final budget state to plugins via ContextVar.
            # Fires even on early return (happy path, no reduction needed) so
            # callers always see a value after _enforce_token_budget ran.
            token_budget_info.set({
                "utilization": round(utilization, 4),
                "truncated": bool(passes_run),
                "passes": list(passes_run),
            })

    def request_knowledge_base(self) -> None:
        """The user switched the knowledge base on for this turn.

        A request to the loop, not another path: the search tool is on offer
        whatever the pre-selection chose, and the prompt says that a question
        of knowledge is looked up there first. Every other tool stays
        reachable -- a command given with the switch on is still carried out,
        and a search that finds nothing is said to have found nothing.
        """
        self._knowledge_requested = True

    def answer_is_spoken(self) -> None:
        """This turn's answer is read aloud. Said by the caller that speaks
        it (the voice seam), not inferred from the room context: a satellite
        the manager has lost on a reconnect brings none."""
        self._spoken_answer = True

    def _knowledge_search_on_hand(self) -> bool:
        return self._knowledge_requested and KNOWLEDGE_SEARCH_TOOL in self.tool_registry._tools

    def _pin_knowledge_search(self, offer: dict | None) -> dict | None:
        """Add the knowledge-base search to *offer* when the switch is on.
        None is the whole registry and already holds it."""
        if not self._knowledge_requested or offer is None:
            return offer
        tool = self.tool_registry._tools.get(KNOWLEDGE_SEARCH_TOOL)
        if tool is None:
            logger.warning("Knowledge base requested, but the registry holds no search tool")
            return offer
        if KNOWLEDGE_SEARCH_TOOL not in offer:
            offer = {**offer, KNOWLEDGE_SEARCH_TOOL: tool}
            logger.info("Tool pre-selection: knowledge base requested, search tool pinned")
        return offer

    #: The asker's stored corrections for this turn's message, looked up by
    #: the handler before the area question; None = not looked up, the prompt
    #: builder asks itself.
    #: The room the turn's device stands in, for `with_room_default`.
    _room_name: str | None = None
    #: The rooms this turn's calls were aimed at, in first-call order; the
    #: handler stores them with the turn. Replaced as a whole, never mutated.
    rooms_acted: list[str] = []
    _known_corrections: list[dict] | None = None
    #: The tools the nearest of them names (`tools_a_stored_correction_names`).
    _corrected_tools: dict = {}  # replaced as a whole, never mutated

    def _room_filled_at_execution(self) -> bool:
        """Whether this turn's prompt follows the room-default contract
        (services/room_default.py): the room is not named in the prompt, the
        offered tools say what a call without a room means, and a room
        parameter left open is filled when the call is executed. Not under
        native function calling, which offers the tools by their own schema."""
        if getattr(self.role, "native_function_calling", False):
            return False
        return self._prompt_key in (prompt_manager.get_config("agent", "room_default_prompts") or ())

    def _offered_under_the_room_contract(self, tools: dict | None, lang: str) -> dict:
        """The turn's tools as the prompt lists them under the contract."""
        note = prompt_manager.get("agent", "room_default_note", lang=lang).strip()
        whole_house = prompt_manager.get("agent", "room_default_whole_house_note", lang=lang).strip()
        return {
            name: dataclasses.replace(
                tool, parameters=offered_parameters(name, tool.parameters, note, whole_house),
            )
            for name, tool in (tools if tools is not None else self.tool_registry._tools).items()
        }

    def _answer_instruction(self, lang: str) -> str:
        """The instruction the final answer is written under. On a turn whose
        prompt withholds the room, this is where the model learns it: a
        question about "here" is answered from a result that covers every
        room, and the answer step can no longer choose a call."""
        instruction = prompt_manager.get("agent", "final_answer_write", lang=lang)
        if self._room_name and self._room_filled_at_execution():
            instruction += prompt_manager.get(
                "agent", "final_answer_room", lang=lang, room_name=self._room_name,
            )
        return instruction

    def _as_executed(self, tool: str, parameters: dict | None) -> dict:
        """A tool call's parameters with the room default applied, on a turn
        whose prompt follows that contract; otherwise unchanged. The room the
        call is aimed at is noted for the turn's record (`rooms_acted`) --
        before it runs, so also for a call that then fails or is refused:
        the record says where the turn was aimed, and a failed turn carries
        its own marker in the history."""
        definition = self.tool_registry._tools.get(tool)
        declared = definition.parameters if definition else None
        if self._room_filled_at_execution():
            executed = with_room_default(tool, parameters, declared, self._room_name)
        else:
            executed = parameters if parameters is not None else {}
        room = room_acted_in(tool, executed, declared)
        if room and room not in self.rooms_acted:
            self.rooms_acted = [*self.rooms_acted, room]
        return executed

    def _previous_turn_elsewhere(self, conversation_history: list[dict] | None, lang: str) -> str:
        """One line of fact for a turn from a room device whose prompt
        withholds the room: the previous turn acted in a room that is not the
        device's. Empty in every other case.

        Without it a follow-up that asks for the same "here" was answered as
        done, with no call: the model had no way to know that "here" is not
        where the previous turn acted (both models, 10 of 10). The device's
        room stays unnamed -- its name in the prompt draws calls
        (services/room_default.py)."""
        if not self._room_name or not self._room_filled_at_execution():
            return ""
        exchange = last_exchange(conversation_history)
        rooms = rooms_of(exchange[1]) if exchange else []
        if not rooms or any(same_room(room, self._room_name) for room in rooms):
            return ""
        return prompt_manager.get("agent", "previous_turn_other_room", lang=lang)

    def knows_corrections(self, corrections: list[dict], tools: dict | None = None) -> None:
        """Hand over the stored corrections the handler found for this turn.

        The agent prompt names them, and the nearest one puts its *tools* on
        offer the way an explicit correction of this very message does --
        also when they sit outside the turn's area, and unless the message
        carries a correction of its own. Which tool the turn uses stays the
        agent's decision.
        """
        self._known_corrections = list(corrections)
        self._corrected_tools = dict(tools or {})

    def _correction_for_turn(self, explicit: str | None) -> str | None:
        """The correction the tool stage pins: the explicit one of this
        message, else the nearest stored one -- whose tools join the turn's
        registry first, so the offer can carry them in any area."""
        if explicit is not None or not self._known_corrections:
            return explicit
        stored = self._known_corrections[0].get("corrected_value")
        beyond = [n for n in self._corrected_tools if n not in self.tool_registry._tools]
        for name in beyond:
            self.tool_registry._tools[name] = self._corrected_tools[name]
        # One line, always: without it "my correction did nothing" has no
        # trace to start from (see `_pin_correction`).
        logger.info(
            "Stored correction applies: {!r}, {} tool(s) from outside the area",
            stored, len(beyond),
        )
        return stored

    def set_prompt_asker(self, user_id: int | None) -> None:
        """Whose personal context the PROMPT may draw on (corrections, tool
        health, learned skills) -- when that differs from who runs the tools.

        A spoken turn executes with the account the voice resolved to, but
        that match can sit below the identity floor, and for an unrecognised
        voice it is the device account. What is personal to somebody enters
        a prompt -- and from there a spoken answer -- only for a person the
        handler vouches for; `None` means nobody's.
        """
        self._prompt_asker = (user_id,)

    async def _build_agent_prompt(
        self,
        message: str,
        context: AgentContext,
        conversation_history: list[dict] | None = None,
        room_context: dict | None = None,
        lang: str = "de",
        memory_context: str = "",
        document_context: str = "",
        personality_context: str = "",
        time_context: str = "",
        context_vars_text: str = "",
        summary_text: str = "",
        user_id: int | None = None,
    ) -> str:
        """Build the prompt for the Agent LLM call."""
        if self._prompt_asker is not None:
            # Whose corrections, tool warnings and learned skills the prompt
            # may carry is a narrower question than who executes the tools.
            user_id = self._prompt_asker[0]
        room_name = (room_context or {}).get("room_name")
        room_withheld = bool(room_name) and self._room_filled_at_execution()
        tools_prompt = self.tool_registry.build_tools_prompt(
            tools=(
                self._offered_under_the_room_contract(self._preselected_tools, lang)
                if room_withheld else self._preselected_tools
            )
        )
        history_prompt = context.build_history_prompt(lang=lang)

        # Build room context string for the prompt
        room_context_str = ""
        if room_name and not room_withheld:
            room_context_str = prompt_manager.get(
                "agent", "room_context_template", lang=lang, room_name=room_name,
            )

        # Conversation context prefix: context vars + summary before raw history.
        # #686: both are DERIVED from earlier (possibly-injected) tool/document
        # content — context vars are harvested from tool results, the summary is
        # LLM-generated over prior turns — and re-enter the prompt here on later
        # turns, so neutralize their delimiters at this re-injection chokepoint.
        # #1447: the vars carry values straight from tool results (an email's
        # subject and sender, a document title) and come back on EVERY later
        # turn, so they sit inside the <context_variables> fence the SECURITY
        # NOTE declares as DATA; neutralize_delimiters keeps a value from
        # closing it.
        conv_prefix = ""
        if context_vars_text:
            conv_prefix += (
                "## Conversation Context\n<context_variables>\n"
                f"{neutralize_delimiters(context_vars_text)}\n"
                "</context_variables>\n\n"
            )
        if summary_text:
            conv_prefix += f"## Earlier in this conversation\n{neutralize_delimiters(summary_text)}\n\n"

        # Include conversation history for follow-up references like "Schick
        # die gleiche Rechnung nochmal" or "Und wie ist es morgen?" — depth via
        # agent_conv_context_messages, per-message size via
        # agent_history_message_max_chars (both budget-guarded downstream)
        conv_context = ""
        if conversation_history:
            n = settings.agent_conv_context_messages
            recent = conversation_history[-n:]
            # Never split tool call / tool result pairs — if the first message
            # is a tool result, include the preceding tool call too.
            if (recent
                    and recent[0].get("role") == "tool"
                    and len(conversation_history) > n):
                recent = conversation_history[-(n + 1):]
            history_lines = []
            for msg in recent:
                role = "User" if msg.get("role") == "user" else "Assistant"
                # #686: prior-turn content can echo injected document/tool text
                # (the exact structural-breakout the fix targets) and re-enters
                # the prompt here via the multi-turn history — neutralize it.
                content = neutralize_delimiters(
                    _compress_history_message(with_tool_data(msg))
                )
                # Mark assistant turns where the tool action failed. Without
                # this marker the LLM has no way to tell a transient past
                # failure (config bug, network blip) from the current state
                # and tends to short-circuit to final_answer on retry. The
                # marker is explicit so the conv_context_template hint can
                # instruct the LLM to disregard it as current evidence.
                if (msg.get("role") == "assistant"
                        and (msg.get("metadata") or {}).get("action_success") is False):
                    content = f"[VORHERIGE_FEHLGESCHLAGENE_AKTION] {content}"
                history_lines.append(f"  {role}: {content}")
            elsewhere = self._previous_turn_elsewhere(conversation_history, lang)
            if elsewhere:
                history_lines.append(elsewhere)
            conv_context = prompt_manager.get(
                "agent", "conv_context_template", lang=lang,
                history_lines="\n".join(history_lines)
            )

        # Prepend context vars and summary before raw history
        if conv_prefix:
            conv_context = conv_prefix + conv_context

        # Determine step directive based on whether we have history
        if context.steps:
            step_directive = prompt_manager.get("agent", "step_directive_next", lang=lang)
        else:
            step_directive = prompt_manager.get("agent", "step_directive_first", lang=lang)

        # Load tool corrections from semantic feedback
        # Looked up once per turn: the message does not change between the
        # steps of a turn, and with a stored correction every build embedded
        # it again (review 2026-12-24, finding 8). A failed lookup is not
        # kept, so a later step of the turn asks again.
        if context._tool_corrections_cache is not None:
            tool_corrections = context._tool_corrections_cache
        elif self._known_corrections is not None:
            from services.intent_feedback_service import IntentFeedbackService
            tool_corrections = IntentFeedbackService(None).format_agent_corrections(
                self._known_corrections, lang=lang,
            )
            context._tool_corrections_cache = tool_corrections
        else:
            tool_corrections = ""
            try:
                from services.database import AsyncSessionLocal
                from services.intent_feedback_service import (
                    TOOL_CORRECTION_TYPES,
                    IntentFeedbackService,
                )
                async with AsyncSessionLocal() as feedback_db:
                    service = IntentFeedbackService(feedback_db)
                    similar = await service.find_similar_corrections(
                        message, feedback_type=TOOL_CORRECTION_TYPES, user_id=user_id,
                    )
                    if similar:
                        tool_corrections = service.format_agent_corrections(similar, lang=lang)
                        logger.info(f"📝 {len(similar)} tool correction(s) injected into agent prompt")
                context._tool_corrections_cache = tool_corrections
            except Exception as e:
                logger.warning(f"⚠️ Agent tool correction lookup failed: {error_text_without_content(e)}")

        # Load tool-health warnings (self-learning Phase 3). Per-user
        # rolling outcome counters; warns the LLM about tools currently
        # failing for this asker. Cheap: a single indexed SELECT — but
        # cached on AgentContext for the turn because _build_agent_prompt
        # is called once per ReAct iteration AND up to 5 times more in
        # _enforce_token_budget reduction passes; without the cache the
        # same DB query runs 8-15x per user message.
        if context._tool_health_cache is not None:
            tool_health_warnings = context._tool_health_cache
        else:
            tool_health_warnings = ""
            # user_id None is fine: the service answers from the system bucket
            # of anonymous turns (BL-0233) — on an auth-off instance that is
            # every typed chat turn, plus browser voice without a matched
            # speaker. Bucket warnings carry counts only, never failure text.
            if (settings.tool_health_tracking_enabled
                    and settings.tool_health_warn_enabled):
                try:
                    from services.database import AsyncSessionLocal
                    from services.tool_outcome_service import ToolOutcomeService
                    # _preselected_tools is a {name: tool_obj} dict (possibly
                    # empty when preselection ran but matched zero candidates)
                    # or None (no preselection). Distinguish:
                    #   - dict, non-empty → filter to those names
                    #   - dict, empty     → filter to [] (no warnings at all;
                    #                        warning about a non-candidate is
                    #                        pure prompt-token noise)
                    #   - None            → no filter (warn across all stats)
                    if isinstance(self._preselected_tools, dict):
                        candidate_arg: list[str] | None = list(
                            self._preselected_tools.keys()
                        )
                    else:
                        candidate_arg = None
                    async with AsyncSessionLocal() as th_db:
                        th_svc = ToolOutcomeService(th_db)
                        th_warnings = await th_svc.get_health_warnings(
                            user_id=user_id, candidate_tools=candidate_arg,
                        )
                        if th_warnings:
                            tool_health_warnings = th_svc.format_for_prompt(
                                th_warnings, lang=lang,
                            )
                            logger.info(
                                f"🔧 {len(th_warnings)} tool-health warning(s) "
                                f"injected into agent prompt"
                            )
                except Exception as e:
                    logger.warning(f"⚠️ Tool-health warning lookup failed: {error_text_without_content(e)}")
            context._tool_health_cache = tool_health_warnings

        # Load procedural skills (self-learning Phase 1). Cached on
        # AgentContext for the turn — see _tool_health_cache rationale.
        # find_similar issues an Ollama embedding call (50-200ms) plus a
        # pgvector cosine SELECT; without the cache that fires 8-15x for
        # the SAME invariant (message, user_id) across budget-reduction
        # passes and ReAct iterations.
        if context._learned_skills_cache is not None:
            learned_skills = context._learned_skills_cache
        else:
            learned_skills = ""
            if settings.skills_enabled and settings.skill_inject_enabled:
                try:
                    from services.database import AsyncSessionLocal
                    from services.skill_service import SkillService
                    async with AsyncSessionLocal() as skill_db:
                        skill_svc = SkillService(skill_db)
                        matches = await skill_svc.find_similar(
                            message, asker_id=user_id
                        )
                        if matches:
                            learned_skills = skill_svc.format_for_prompt(matches, lang=lang)
                            # Stash IDs on the context so the post-turn task
                            # can bump success/failure counts. extend-dedupe
                            # against any prior turn-state (defensive — the
                            # cache means we only land here once now, but a
                            # caller bypassing the cache stays correct).
                            new_ids = [m["id"] for m in matches]
                            seen = set(context.injected_skill_ids)
                            for sid in new_ids:
                                if sid not in seen:
                                    context.injected_skill_ids.append(sid)
                                    seen.add(sid)
                            logger.info(
                                f"🧠 {len(matches)} procedural skill(s) injected "
                                f"into agent prompt"
                            )
                except Exception as e:
                    logger.warning(f"⚠️ Skill injection lookup failed: {error_text_without_content(e)}")
            context._learned_skills_cache = learned_skills

        # Pre-render the three self-learning blocks into one placeholder
        # — the YAML templates used to repeat the {tool_corrections} +
        # {tool_health_warnings} + {learned_skills} triplet in every
        # variant (14 sites). Joining only the non-empty blocks keeps
        # empty sub-features from leaving stray blank lines in the
        # rendered prompt.
        self_learning_blocks = "\n\n".join(
            b for b in (tool_corrections, tool_health_warnings, learned_skills) if b
        )
        if self._knowledge_search_on_hand():
            # Only with the tool in this turn's registry: a prompt that names
            # a tool the step schema forbids makes the model report a search
            # that never ran. In the one slot EVERY prompt variant carries. `{room_context}`
            # exists in three of the eight only (smart_home, media, routine):
            # a hint placed there never reached a documents or general turn.
            hint = prompt_manager.get("agent", "knowledge_switch_hint", lang=lang).strip()
            self_learning_blocks = "\n\n".join(b for b in (self_learning_blocks, hint) if b)
        if self._spoken_answer:
            # The answer is read aloud: the chat form (bold, lists, line
            # breaks) is spoken as symbols or swallowed. Said in the prompt,
            # in the slot every variant carries, not repaired on the text.
            spoken = prompt_manager.get("agent", "spoken_channel_hint", lang=lang).strip()
            self_learning_blocks = "\n\n".join(b for b in (self_learning_blocks, spoken) if b)

        # Build prompt from externalized template (role-specific or default).
        # #686: the user message fills the <user_message> DATA frame; neutralize
        # it so a crafted message can't close </user_message> and forge a
        # <tool_result> the model would treat as prior tool output (a real
        # escalation vector when a low-privilege household voice is the author).
        safe_message = neutralize_delimiters(message)
        if history_prompt.strip():
            # What the tools just returned stands next to the question it
            # answers ("Was ist der nächste Schritt?"), not in the middle of
            # the prompt, 6 000 characters before it. There, qwen3.6 opened a
            # document it had just read again (4 of 4 on two recorded decision
            # points; at the end 4 of 4 "final"; a tool called 3+ times in 33
            # -> 10 of 210 bench turns, 2026-12-25). The templates keep the
            # `{history_prompt}` slot; it is filled with nothing.
            step_directive = f"{history_prompt.strip()}\n\n{step_directive}"
            history_prompt = ""
        prompt = prompt_manager.get(
            "agent", self._prompt_key, lang=lang,
            message=safe_message,
            room_context=room_context_str,
            conv_context=conv_context,
            memory_context=memory_context,
            document_context=document_context,
            personality_context=personality_context,
            time_context=time_context,
            tools_prompt=tools_prompt,
            self_learning_blocks=self_learning_blocks,
            history_prompt=history_prompt,
            step_directive=step_directive
        )

        # If role-specific prompt not found, fall back to default agent_prompt
        if not prompt and self._prompt_key != "agent_prompt":
            logger.debug(f"Prompt key '{self._prompt_key}' not found, falling back to 'agent_prompt'")
            prompt = prompt_manager.get(
                "agent", "agent_prompt", lang=lang,
                message=safe_message,
                room_context=room_context_str,
                conv_context=conv_context,
                memory_context=memory_context,
                document_context=document_context,
                personality_context=personality_context,
                time_context=time_context,
                tools_prompt=tools_prompt,
                self_learning_blocks=self_learning_blocks,
                history_prompt=history_prompt,
                step_directive=step_directive
            )

        return prompt

    async def run(
        self,
        message: str,
        ollama: "OllamaService",
        executor: "ActionExecutor",
        conversation_history: list[dict] | None = None,
        room_context: dict | None = None,
        lang: str | None = None,
        memory_context: str = "",
        document_context: str = "",
        personality_context: str = "",
        time_context: str = "",
        user_permissions: list[str] | None = None,
        user_id: int | None = None,
        context_vars_text: str = "",
        summary_text: str = "",
        progress_sink=None,
        session_id: str | None = None,
        corrected_intent: str | None = None,
        context_vars_out: dict[str, Any] | None = None,
        learn_from_turn: bool = True,
    ) -> AsyncGenerator[AgentStep, None]:
        """Thin wrapper around _run_impl.

        ``learn_from_turn=False``: no post-turn bookkeeping (skill extraction,
        trajectory capture, tool outcomes). For a turn with no identified
        person behind it -- a voice running as the device account -- whose
        words must not be stored or learned from under that account.

        ``context_vars_out``: when given, the turn's extracted context
        variables (``context_extractor.extract_context_vars`` over each tool
        result) are collected INTO this dict as the tools run. The caller
        persists them after the turn was saved
        (``ConversationService.save_turn_context_vars``) — the agent itself
        never writes conversation state.

        Resets plugin-observable ContextVars at the start of each request and
        publishes the final per-request token usage via `token_usage_info`
        after the loop finishes — whether by normal completion, early return,
        or error. See module-level docstring on the ContextVars for the
        expected payload shape.

        Why the split into run() + _run_impl()?
        The agent loop has many early-return paths (timeouts, circuit-breaker
        trips, infinite-loop aborts, LLM failures). Publishing token_usage_info
        on all of them requires a try/finally that sees the AgentContext. The
        wrapper owns context creation so the `finally` can read
        context.get_token_usage() regardless of where _run_impl returns.
        Do not merge these back into a single method — it would require
        wrapping ~500 lines of loop body in try/finally indentation.
        """
        # Reset per-request state so values never leak between requests.
        token_budget_info.set(None)
        token_usage_info.set(None)

        context = AgentContext(original_message=message, session_id=session_id)
        if context_vars_out is not None:
            context.extracted_vars = context_vars_out
        last_step: AgentStep | None = None
        try:
            async for step in self._run_impl(
                context,
                message=message,
                ollama=ollama,
                executor=executor,
                conversation_history=conversation_history,
                room_context=room_context,
                lang=lang,
                memory_context=memory_context,
                document_context=document_context,
                personality_context=personality_context,
                time_context=time_context,
                user_permissions=user_permissions,
                user_id=user_id,
                context_vars_text=context_vars_text,
                summary_text=summary_text,
                progress_sink=progress_sink,
                corrected_intent=corrected_intent,
            ):
                # _run_impl records tool_call/tool_result/error into
                # context.steps but yields the terminal final_answer WITHOUT
                # recording it (it `return`s straight after the yield). The
                # post-turn bookkeeping classifies the turn from context.steps,
                # so a missing final_answer makes EVERY turn read as ABORT:
                # the trajectory is dropped (default capture-set excludes
                # abort) and turn_success is forced False (no skill auto-
                # extraction; injected skills mis-recorded as failures).
                # Record the terminal step here, at the single point every
                # final_answer streams through, rather than at each of the
                # ~10 yield sites inside _run_impl.
                if step.step_type == "final_answer":
                    context.steps.append(step)
                last_step = step
                yield step
        except GeneratorExit:
            # The CONSUMER closed the generator (e.g. it stopped reading after
            # the answer) — not a failure of the turn; keep its outcome.
            raise
        except asyncio.CancelledError:
            # Cancelled mid-turn (client disconnect cancels orchestrator
            # sub-agents). Overrides an outcome an exit path set BEFORE its
            # own await — _build_summary_answer tags the context first and then
            # calls the LLM, so without this a cancelled summary counted as a
            # completed one.
            context.outcome = "cancelled"
            raise
        except Exception:
            context.outcome = "error"
            raise
        finally:
            _record_agent_turn_metrics(context, last_step)

            # Publish real token counts from the AgentContext — fires on every
            # exit path including timeouts, circuit-breaker trips, and
            # infinite-loop aborts.
            token_usage_info.set(context.get_token_usage())

            # Self-learning post-turn bookkeeping. Scheduled as a
            # fire-and-forget background task so the response path returns
            # without waiting for the LLM extract call. The task is added
            # to _skill_background_tasks to keep a strong reference —
            # bare create_task() returns a Task that the event loop only
            # weak-refs, which CPython is free to GC before the
            # multi-second SkillExtractor LLM call completes. The
            # add_done_callback discards the ref once the task finishes.
            #
            # Spawn whenever ANY of the self-learning sub-features is on
            # (skills, trajectory, tool-health). The helper itself gates
            # the four sub-branches independently — without this, an
            # operator who enables only TRAJECTORY_CAPTURE_ENABLED but
            # leaves SKILLS_ENABLED=false would silently produce zero
            # writes (the post-turn task never ran).
            #
            # When user_id is None (anonymous/single-user-no-id path) we
            # STILL spawn the task for any seed skills that were injected
            # — only the per-user write branches (tool-outcome, skill
            # auto-extraction) require a real owner; the helper gates
            # those internally.
            should_dispatch = learn_from_turn and (
                settings.skills_enabled
                or settings.trajectory_capture_enabled
                or settings.tool_health_tracking_enabled
            )
            if should_dispatch:
                # Snapshot the candidate tool list so the trajectory row
                # captures what the agent actually had access to this turn.
                # Falls back to the full registry when no preselection ran.
                tools_available_snapshot: list[str] = []
                try:
                    if isinstance(self._preselected_tools, dict):
                        tools_available_snapshot = list(self._preselected_tools.keys())
                    else:
                        tools_available_snapshot = list(
                            self.tool_registry.get_tool_names()
                        )
                except Exception:
                    tools_available_snapshot = []
                try:
                    _spawn_skill_task(_post_turn_skill_bookkeeping(
                        steps=list(context.steps),
                        injected_skill_ids=list(context.injected_skill_ids),
                        user_id=user_id,
                        user_message=message,
                        lang=lang or "de",
                        tools_available=tools_available_snapshot,
                        session_id=session_id,
                    ))
                except Exception as e:
                    logger.warning(f"⚠️ Failed to schedule post-turn skill task: {error_text_without_content(e)}")

    async def _run_impl(
        self,
        context: AgentContext,
        *,
        message: str,
        ollama: "OllamaService",
        executor: "ActionExecutor",
        conversation_history: list[dict] | None = None,
        room_context: dict | None = None,
        lang: str | None = None,
        memory_context: str = "",
        document_context: str = "",
        personality_context: str = "",
        time_context: str = "",
        user_permissions: list[str] | None = None,
        user_id: int | None = None,
        context_vars_text: str = "",
        summary_text: str = "",
        progress_sink=None,
        corrected_intent: str | None = None,
    ) -> AsyncGenerator[AgentStep, None]:
        """
        Run the Agent Loop. Yields AgentStep objects for real-time feedback.

        Args:
            context: AgentContext created by the outer `run()` wrapper so the
                wrapper can read final token usage even on early returns.
            message: The user's original message
            ollama: OllamaService instance for LLM calls
            executor: ActionExecutor for executing tool calls
            conversation_history: Optional conversation history
            room_context: Optional room context for HA entity resolution
            lang: Language for prompts and responses (de/en). None = default_lang
            memory_context: Formatted memory section for the agent prompt
            document_context: Formatted document section for the agent prompt
            personality_context: Formatted personality section for the agent prompt
            time_context: Formatted time-of-day section for the agent prompt
            user_permissions: User's permission strings for MCP access control.
                None means no auth / allow all (backwards-compatible).
            user_id: Authenticated user ID for per-user tool filtering.
        """
        # Use ollama's default language if not specified
        lang = lang or ollama.default_lang

        start_time = time.monotonic()

        # Per-role model/URL override > global agent settings > default
        # (endpoint-aware, see default_agent_model).
        role_model = self.role.model if self.role else None
        role_url = self.role.ollama_url if self.role else None
        agent_model = role_model or default_agent_model()

        # Use separate Ollama instance for agent if configured
        agent_client, resolved_url = get_agent_client(role_url, settings.agent_ollama_url)
        role_label = self.role.name if self.role else "default"
        logger.info(f"🤖 Agent [{role_label}] using Ollama: {resolved_url} / {agent_model}")

        self._room_name = (room_context or {}).get("room_name") or None
        self.rooms_acted = []
        corrected_intent = self._correction_for_turn(corrected_intent)

        # Pre-select tools if many available (>6), otherwise use all
        total_tools = len(self.tool_registry.get_tool_names())
        if total_tools > 6:
            self._preselected_tools = await self._preselect_tools(
                message, agent_client, agent_model, lang,
                corrected_intent=corrected_intent,
                session_id=context.session_id,
                conversation_history=conversation_history,
                known_context=memory_context,
            )
            # `is not None`: an empty selection (#1599) is 0 tools, not all.
            if self._preselected_tools is not None:
                total_tools = len(self._preselected_tools)

        # Step 0: Thinking
        yield AgentStep(
            step_number=0,
            step_type="thinking",
            content=prompt_manager.get("agent", "thinking_message", lang=lang),
        )

        # Get LLM options from config (YAML wins; module-level constants are
        # the fallback if a key is missing from prompts/agent.yaml).
        llm_options = _llm_options_or_default("llm_options", _DEFAULT_LLM_OPTIONS)
        llm_options_retry = _llm_options_or_default("llm_options_retry", _DEFAULT_LLM_OPTIONS_RETRY)
        json_system_message = prompt_manager.get("agent", "json_system_message", lang=lang)
        # Let a plugin (e.g. an edition's role-specific prompts) prepend a role
        # system prompt. Computed once — reused at every LLM call site below.
        json_system_message = await _apply_agent_system_prompt_hook(
            json_system_message, getattr(self, "_role", None), lang
        )

        # Native function calling — opt-in per role AND requires the agent client
        # to advertise `supports_native_tools`. Default path stays on ReAct.
        use_native_fc = self._should_use_native_fc(agent_client)
        native_fc_tools: list[dict] | None = None
        if use_native_fc:
            native_fc_tools = self.tool_registry.build_tools_schema(
                self._preselected_tools
            )
            logger.info(
                f"🔧 Native function calling ON for role '{getattr(self.role, 'name', '?')}' "
                f"({len(native_fc_tools)} tools in schema)"
            )

        for step_num in range(1, self.max_steps + 1):
            # Check total timeout
            elapsed = time.monotonic() - start_time
            if elapsed > self.total_timeout:
                logger.warning(f"⏰ Agent total timeout after {elapsed:.1f}s at step {step_num}")
                summary_step = await self._build_summary_answer(context, step_num, message, ollama, agent_model, lang=lang, agent_client=agent_client, trigger="timeout_total")
                yield summary_step
                return

            # Build prompt and enforce token budget. user_id threads through
            # to _build_agent_prompt for the self-learning prompt blocks
            # (tool-health warnings, procedural skill injection) and to
            # _enforce_token_budget which re-invokes _build_agent_prompt up
            # to 5 times during reduction passes.
            prompt = await self._build_agent_prompt(message, context, conversation_history, room_context=room_context, lang=lang, memory_context=memory_context, document_context=document_context, personality_context=personality_context, time_context=time_context, context_vars_text=context_vars_text, summary_text=summary_text, user_id=user_id)
            prompt, memory_context, document_context, conversation_history = await self._enforce_token_budget(
                prompt, context, message, conversation_history,
                memory_context=memory_context, document_context=document_context, lang=lang,
                room_context=room_context, personality_context=personality_context,
                time_context=time_context,
                context_vars_text=context_vars_text, summary_text=summary_text,
                user_id=user_id,
            )
            logger.info(f"🤖 Agent step {step_num} prompt ({len(prompt)} chars, {total_tools} tools)")

            # Check circuit breaker before LLM call
            if not await agent_circuit_breaker.allow_request():
                logger.warning(f"🔴 Agent circuit breaker OPEN — skipping LLM call at step {step_num}")
                yield AgentStep(
                    step_number=step_num,
                    step_type="error",
                    content=prompt_manager.get("agent", "error_circuit_open", lang=lang),
                )
                summary_step = await self._build_summary_answer(context, step_num, message, ollama, agent_model, lang=lang, agent_client=agent_client, trigger="circuit_open")
                yield summary_step
                return

            # Call LLM with per-step timeout
            try:
                classification_kwargs = get_classification_chat_kwargs(agent_model)
                chat_kwargs: dict = dict(classification_kwargs)
                if use_native_fc and native_fc_tools:
                    chat_kwargs["tools"] = native_fc_tools
                else:
                    # The names the prompt shows THIS step (#1599: an empty
                    # selection is 0 tools, not all).
                    offered = (
                        self._preselected_tools
                        if self._preselected_tools is not None
                        else self.tool_registry.get_tool_names()
                    )
                    chat_kwargs["format"] = _build_agent_step_schema(
                        list(offered), settings.agent_max_parallel_calls,
                    )
                # One dict for the dump AND the call (#1793).
                step_call: dict = dict(
                    model=agent_model,
                    messages=[
                        {"role": "system", "content": json_system_message},
                        {"role": "user", "content": prompt},
                    ],
                    options=llm_options,
                    **chat_kwargs,
                )
                await _maybe_dump_prompt(settings, context.session_id, step_num, "step", step_call)
                with observe_duration(record_llm_call, agent_model, "agent_step"):
                    raw_response = await asyncio.wait_for(
                        agent_client.chat(**step_call),
                        timeout=self.step_timeout,
                    )
                if use_native_fc:
                    # Response carries tool_calls or content; parse to the
                    # same {action, parameters, reason} shape the rest of
                    # the loop consumes.
                    _fc_parsed, response_text = self._native_fc_parsed(raw_response)
                else:
                    _fc_parsed = None
                    response_text = extract_response_content(raw_response) or ""
                await agent_circuit_breaker.record_success()
                _warn_if_truncated(raw_response, agent_model, "agent_step", step_num)

                # Track token usage
                context.track_tokens(prompt, response_text)
                # INFO says what came back, never the text: the response is
                # the answer to the user. The text is for DEBUG runs only.
                logger.info(
                    f"🤖 Agent step {step_num} LLM response: "
                    f"{_response_fingerprint(response_text)} keys={_response_keys(response_text)}"
                )
                logger.debug(f"🤖 Agent step {step_num} LLM response text: {logged_content(response_text, 500)}")
            except TimeoutError:
                await agent_circuit_breaker.record_failure()
                logger.warning(f"⏰ Agent step {step_num} timed out after {self.step_timeout}s")
                yield AgentStep(
                    step_number=step_num,
                    step_type="error",
                    content=prompt_manager.get("agent", "error_timeout", lang=lang, step=step_num),
                )
                summary_step = await self._build_summary_answer(context, step_num, message, ollama, agent_model, lang=lang, agent_client=agent_client, trigger="timeout_step")
                yield summary_step
                return
            except Exception as e:
                await agent_circuit_breaker.record_failure()
                if is_llm_unreachable(e):
                    # #121: name the URL and how to check it in the LOG; the
                    # user gets a plain sentence, not "[Errno 111] Connection
                    # refused" behind "LLM error:".
                    log_llm_unreachable(e, where=f"agent step {step_num}", configured_url=resolved_url)
                    unreachable = prompt_manager.get("chat", "error_llm_unreachable", lang=lang)
                    yield AgentStep(step_number=step_num, step_type="error", content=unreachable)
                    yield self._build_fallback_answer(context, step_num, str(e), lang=lang, content=unreachable)
                    return
                logger.error(f"❌ Agent LLM call failed at step {step_num}: {e}")
                yield AgentStep(
                    step_number=step_num,
                    step_type="error",
                    content=prompt_manager.get("agent", "error_llm_failed", lang=lang, error=str(e)),
                )
                yield self._build_fallback_answer(context, step_num, str(e), lang=lang)
                return

            # Parse the response. Native FC path returns `parsed` directly
            # from structured tool_calls; ReAct path extracts JSON from the
            # text content.
            if use_native_fc:
                parsed = _fc_parsed
            else:
                parsed = _parse_agent_json(response_text)

            # JSON without "action": a bare final answer is accepted as one
            # (#1381); any other shape (typically just the parameters) is
            # malformed and goes to the retry below.
            if parsed and "action" not in parsed and not _is_parallel_shape(parsed):
                repaired = _answer_without_action(parsed)
                if repaired is not None:
                    logger.info(
                        f"🩹 Agent step {step_num}: answer without 'action' accepted as final_answer"
                    )
                    _record_schema_repair("answer_without_action")
                    parsed = repaired
                else:
                    logger.info(
                        f"🔄 Agent step {step_num}: JSON missing 'action' field "
                        f"(keys={[k for k in _AGENT_SCHEMA_KEYS if k in parsed]}), "
                        "treating as empty for retry"
                    )
                    parsed = None
                    response_text = ""

            # A truncated send_email call is recovered from THIS reply, before
            # a retry could replace it.
            if not parsed and "send_email" in response_text and context.blob_store:
                parsed = _recover_send_email(response_text, context)

            # Retry once, with a nudge, on an empty response AND on BROKEN JSON:
            # without the second case a single missing brace on step 1 ended
            # the turn in "konnte die Anfrage nicht vollständig bearbeiten"
            # without a tool call (conversation bench, 2026-12-22, 5 of 5
            # repetitions). Plain prose is no broken JSON -- it stays the answer,
            # as before, without a second call. The nudge says which case it is.
            first_text = response_text
            if not parsed and (not response_text.strip() or _looks_like_json(response_text)):
                unparsable = bool(response_text.strip())
                logger.info(
                    f"🔄 Agent step {step_num}: "
                    f"{'Unparsable' if unparsable else 'Empty'} LLM response, retrying with nudge..."
                )
                retry_nudge = prompt_manager.get(
                    "agent", "retry_nudge_invalid_json" if unparsable else "retry_nudge", lang=lang)
                nudge = prompt + retry_nudge
                try:
                    retry_kwargs: dict = dict(classification_kwargs)
                    if use_native_fc and native_fc_tools:
                        retry_kwargs["tools"] = native_fc_tools
                    elif "format" in chat_kwargs:
                        # The retry asks for the same step, so it is bound to
                        # the same schema: unbound, the one call that follows
                        # a broken answer was the only one free to break again.
                        retry_kwargs["format"] = chat_kwargs["format"]
                    retry_call: dict = dict(
                        model=agent_model,
                        messages=[
                            {"role": "system", "content": json_system_message},
                            {"role": "user", "content": nudge},
                        ],
                        options=llm_options_retry,
                        **retry_kwargs,
                    )
                    await _maybe_dump_prompt(settings, context.session_id, step_num, "retry", retry_call)
                    with observe_duration(record_llm_call, agent_model, "agent_retry"):
                        retry_response = await asyncio.wait_for(
                            agent_client.chat(**retry_call),
                            timeout=self.step_timeout,
                        )
                    _warn_if_truncated(retry_response, agent_model, "agent_retry", step_num)
                    if use_native_fc:
                        parsed, response_text = self._native_fc_parsed(retry_response)
                    else:
                        response_text = extract_response_content(retry_response) or ""
                        parsed = _parse_agent_json(response_text)
                    repaired = (
                        _answer_without_action(parsed)
                        if parsed and "action" not in parsed else None
                    )
                    if repaired is not None:
                        # Same rule as the first attempt. Any other action-less
                        # shape keeps its old path (an invalid-tool step).
                        _record_schema_repair("answer_without_action")
                        parsed = repaired
                    context.track_tokens(nudge, response_text)
                    logger.info(
                        f"🔄 Agent step {step_num} retry: "
                        f"{_response_fingerprint(response_text)} keys={_response_keys(response_text)}"
                    )
                    logger.debug(f"🔄 Agent step {step_num} retry text: {logged_content(response_text, 200)}")
                except Exception as e:
                    logger.warning(f"🔄 Agent step {step_num} retry failed: {e}")
                if not parsed and not response_text.strip():
                    # A retry that brought nothing does not erase what the
                    # first attempt said (its broken JSON still meets the
                    # leak guard below).
                    response_text = first_text

            # Try to recover truncated send_email calls (LLM pasted base64 content)
            if not parsed and "send_email" in response_text and context.blob_store:
                parsed = _recover_send_email(response_text, context)

            if not parsed:
                # A structural fingerprint, never the text: the response is the
                # answer to the user. The defect (an unescaped quote, a missing
                # closing brace, trailing prose) sits where the decoder gave
                # up, and the fingerprint names that spot by position and
                # character class.
                logger.warning(
                    f"⚠️ Agent step {step_num}: JSON parse failed: "
                    f"{_describe_unparsable(response_text)}"
                )
                # If we have collected tool results, summarize them via LLM
                has_results = any(s.step_type == "tool_result" and s.success for s in context.steps)
                if has_results:
                    logger.info(f"📝 Agent step {step_num}: Summarizing collected results via LLM...")
                    summary_step = await self._build_summary_answer(context, step_num, message, ollama, agent_model, lang=lang, agent_client=agent_client, trigger="parse_failed")
                    yield summary_step
                elif response_text.strip():
                    context.outcome = "parse_failed_no_results"
                    # No tool results but LLM gave some text — use it as answer
                    # Guard: don't leak truncated/malformed JSON as user-facing text
                    raw = response_text.strip()
                    # A fenced or prefixed protocol object leaked verbatim once
                    # the parser stopped repairing; a fence alone is not
                    # protocol (an answer may open with a code block).
                    if raw.startswith(("{", "[")) or '"action"' in raw:
                        logger.warning(f"⚠️ Agent step {step_num}: Suppressing malformed JSON from response")
                        yield AgentStep(
                            step_number=step_num,
                            step_type="final_answer",
                            content=prompt_manager.get("agent", "error_incomplete", lang=lang),
                            reason="Malformed JSON suppressed",
                        )
                    else:
                        reason_text = "JSON parsing failed, using raw response" if lang == "en" else "JSON-Parsing fehlgeschlagen, Rohantwort verwendet"
                        yield AgentStep(
                            step_number=step_num,
                            step_type="final_answer",
                            content=raw,
                            reason=reason_text,
                        )
                else:
                    context.outcome = "empty_response"
                    reason_text = "Empty LLM response" if lang == "en" else "Leere LLM-Antwort"
                    yield AgentStep(
                        step_number=step_num,
                        step_type="final_answer",
                        content=prompt_manager.get("agent", "error_incomplete", lang=lang),
                        reason=reason_text,
                    )
                return

            # ==================================================================
            # PARALLEL TOOL EXECUTION (multi-action in single step)
            # ==================================================================
            valid_actions: list[dict] = []
            if _is_parallel_shape(parsed):
                parallel_reason = parsed.get("reason", "")
                if not isinstance(parallel_reason, str):
                    parallel_reason = ""
                valid_actions, unknown_tools, wrapped_final = _split_parallel_actions(
                    parsed["actions"], self._resolve_offered)

                too_many = len(valid_actions) > settings.agent_max_parallel_calls
                if too_many:
                    # Nothing of an oversized list runs: which part of it the
                    # model meant first is not for the loop to guess, and one
                    # reply must not fan out into dozens of state changes.
                    logger.warning(
                        f"⚠️ Agent step {step_num}: {len(valid_actions)} parallel calls, "
                        f"limit {settings.agent_max_parallel_calls} — none executed"
                    )
                    valid_actions = []
                    limit_step = AgentStep(
                        step_number=step_num,
                        step_type="error",
                        content=prompt_manager.get(
                            "agent", "error_too_many_parallel", lang=lang,
                            limit=settings.agent_max_parallel_calls),
                    )
                    context.steps.append(limit_step)
                    yield limit_step

                # What cannot be called is told to the model -- also when the
                # other entries run. One invalid ATTEMPT per step, as on the
                # single path, however many entries of the list are wrong.
                total_invalid = 0
                for name in unknown_tools[:settings.agent_max_parallel_calls]:
                    logger.warning(f"⚠️ Agent step {step_num}: Invalid parallel tool '{name}'")
                    error_step = AgentStep(
                        step_number=step_num,
                        step_type="error",
                        content=f"Unknown tool: {name}" if lang == "en" else f"Unbekanntes Tool: {name}",
                        tool=name,
                    )
                    context.steps.append(error_step)
                    yield error_step
                if unknown_tools:
                    total_invalid = context.record_invalid_tool(unknown_tools[0])

                top_level = parsed.get("action")
                if valid_actions and len(valid_actions) > 1:
                    pass  # the parallel step below
                elif len(valid_actions) == 1:
                    # One call is the single path, with everything it does.
                    parsed = {**valid_actions[0], "reason": parallel_reason}
                    valid_actions = []
                elif too_many:
                    continue  # the model sees the limit in the history
                elif isinstance(top_level, str) and top_level.strip():
                    # Nothing in the list can run and the reply ALSO carries a
                    # top-level action: that one is the reply (a final answer
                    # with a stray list used to work, and still does).
                    parsed = {k: v for k, v in parsed.items() if k != "actions"}
                elif wrapped_final is not None:
                    # A final answer wrapped into the list: answer it. (Next
                    # to tool calls it is dropped -- the model answers once it
                    # has seen their results.)
                    answer = wrapped_final.get("answer") or parsed.get("answer")
                    if not isinstance(answer, str) or not answer.strip():
                        answer = prompt_manager.get("agent", "error_incomplete", lang=lang)
                    parsed = {"action": "final_answer", "answer": answer,
                              "reason": wrapped_final.get("reason") or parallel_reason}
                else:
                    # The abort is looked at only here, where nothing ran.
                    if total_invalid >= _INVALID_TOOL_ABORT_THRESHOLD:
                        logger.warning(
                            f"🔄 Agent gave up: {total_invalid} invalid-tool attempts at step {step_num}"
                        )
                        yield await self._build_summary_answer(
                            context, step_num, message, ollama, agent_model,
                            lang=lang, agent_client=agent_client, trigger="invalid_tools",
                        )
                        return
                    continue  # the model sees the errors in the history

            if valid_actions:
                logger.info(f"⚡ Agent step {step_num}: Parallel execution of {len(valid_actions)} tools: {[a['action'] for a in valid_actions]}")

                # A tool that starts a background job runs once per turn
                # (#1508) -- also against its own siblings in this list. A
                # sibling does not run; what it is told depends on how the
                # first one ended, so it waits for it (`leader`).
                job_leader: dict[str, int] = {}
                call_steps: list[AgentStep] = []
                for index, act in enumerate(valid_actions):
                    tool = act["action"]
                    act["skip"], act["leader"] = False, None
                    if tool in _STARTS_BACKGROUND_JOB:
                        if context.job_already_started(tool):
                            act["skip"] = True
                        elif tool in job_leader:
                            act["skip"], act["leader"] = True, job_leader[tool]
                        else:
                            job_leader[tool] = index
                    if act["skip"]:
                        logger.info(f"🤖 Agent step {step_num}: '{tool}' is started once per turn — not executed again")
                    act["hook_parameters"], act["resolved"], act["display"] = _prepare_tool_call(
                        tool, self._as_executed(tool, act["parameters"]), context)
                    call_step = AgentStep(
                        step_number=step_num,
                        step_type="tool_call",
                        tool=tool,
                        parameters=act["display"],
                        reason=parallel_reason,
                    )
                    call_steps.append(call_step)
                    yield call_step

                already_started = {
                    "success": True,
                    "message": prompt_manager.get("agent", "background_job_already_started", lang=lang),
                    "action_taken": False,
                }
                exec_results = await asyncio.gather(
                    *[
                        executor.execute(
                            {"intent": a["action"], "parameters": a["resolved"], "confidence": 1.0},
                            user_permissions=user_permissions,
                            user_id=user_id,
                            progress_sink=progress_sink,
                        )
                        for a in valid_actions if not a["skip"]
                    ],
                    return_exceptions=True,
                )
                ran = iter(exec_results)
                exec_results = [None if a["skip"] else next(ran) for a in valid_actions]
                for res in exec_results:
                    if isinstance(res, asyncio.CancelledError):
                        raise res  # a cancelled child is the turn being cancelled
                for index, act in enumerate(valid_actions):
                    if not act["skip"]:
                        continue
                    first = exec_results[act["leader"]] if act["leader"] is not None else already_started
                    if isinstance(first, BaseException):
                        first = _tool_error_result(first, lang)
                    # Only a start that WORKED makes the second one "already
                    # started"; after a failed one it shares the failure, and
                    # the tool stays startable for the rest of the turn.
                    exec_results[index] = dict(already_started) if first.get("success") else {
                        "success": False, "message": first.get("message", ""), "action_taken": False}

                empty_calls: dict[str, list[bool]] = {}
                # An action_required tool (e.g. paperless confirm) returns a
                # preview the user MUST see verbatim. The single-tool
                # short-circuit below never runs in the parallel path, so
                # capture it here and relay it instead of letting the LLM
                # summarise (which drops the per-field choices).
                previews: list[tuple[str, dict]] = []
                told_nowhere: list[str] = []  # what the siblings of a preview found
                for index, (act, res) in enumerate(zip(valid_actions, exec_results, strict=True)):
                    if isinstance(res, BaseException):
                        logger.error(f"❌ Parallel tool '{act['action']}' failed: {error_text_without_content(res)}")
                        res = _tool_error_result(res, lang)

                    from services.mcp_compact import compact_mcp_result as _compact
                    res = _compact(act["action"], res)

                    # Run plugin hooks (same as sequential path)
                    from utils.hooks import run_hooks as _run_hooks_p
                    _hook_res = await _run_hooks_p(
                        "compact_mcp_result", tool=act["action"], result=res,
                        parameters=act["hook_parameters"], executor=executor,
                    )
                    if _hook_res:
                        res = _hook_res[0]
                    empty_calls.setdefault(act["action"], []).append(_is_empty_result(res))

                    # Context variables, as in the sequential path — a
                    # parallel step used to skip this, so a lookup run
                    # alongside another tool was never remembered.
                    _record_context_vars(context, act["action"], res)

                    result_step = AgentStep(
                        step_number=step_num,
                        step_type="tool_result",
                        # One blob key per call: see _summarize_tool_result.
                        content=_summarize_tool_result(
                            res, step_num * _PARALLEL_BLOB_KEY_BASE + index + 1, context, lang),
                        tool=act["action"],
                        success=res.get("success", False),
                        data=res.get("data"),
                    )
                    # Call and result side by side: whoever pairs a call with
                    # the step after it (tool health, the history) would read
                    # "call, call, result, result" as a call that never came back.
                    context.steps.extend([call_steps[index], result_step])
                    context.tool_results.append(res)
                    yield result_step

                    _rd = res.get("data")
                    if isinstance(_rd, dict) and _rd.get("action_required") and res.get("message"):
                        previews.append((res["message"], _rd))
                    elif result_step.success:
                        told_nowhere.append(result_step.content)

                # Relay an action_required preview verbatim + stop the loop
                # (mirrors the single-tool short-circuit below). EVERY preview
                # of the step: each one left a pending request behind.
                if previews:
                    answer = "\n\n".join(text for text, _ in previews)
                    if told_nowhere:
                        # The siblings are requests of their own -- nothing in
                        # one list can be a means to another entry -- and the
                        # turn ends here: without this the user never hears
                        # what they came to. (On the single path the steps
                        # before a preview led up to it.)
                        told = await self._summarize_results(
                            [*told_nowhere, prompt_manager.get("agent", "summary_preview_follows", lang=lang)],
                            context, message, ollama, agent_model, lang, agent_client,
                            step_num=step_num)
                        if told:
                            answer = f"{told}\n\n{answer}"
                    yield AgentStep(
                        step_number=step_num,
                        step_type="final_answer",
                        content=answer,
                        reason=(
                            "Relaying tool preview verbatim — "
                            f"action_required={previews[0][1]['action_required']}"
                        ),
                    )
                    # Interactive confirm card (see single-tool path). The
                    # client attaches ONE card to the answer.
                    confirm_data = next(
                        (d for _, d in previews
                         if d.get("action_required") == "paperless_confirm" and d.get("confirm")), None)
                    if confirm_data is not None:
                        yield AgentStep(
                            step_number=step_num,
                            step_type="paperless_confirm",
                            data=confirm_data,
                        )
                    return

                # The loop guards of the single path, per step: a model
                # that repeats its list would otherwise re-run every
                # state-changing tool in it until max_steps.
                stop: tuple[str, str, str, str | None] | None = None
                for tool, empties in empty_calls.items():
                    # Per step, like the other guards: a tool came back empty
                    # in this step when ALL its calls here did.
                    came_back_empty = all(empties)
                    if came_back_empty:
                        context.record_empty_result(tool)
                    if came_back_empty and context.has_repeated_empty(tool, threshold=2):
                        stop = (tool, "error_empty_results", "repeated_empty", None)
                    elif context.count_tool_steps(tool) >= _SAME_TOOL_ABORT_THRESHOLD:
                        stop = (tool, "error_loop_detected", "same_tool", "same_tool_threshold")
                    if stop:
                        break
                looping = context.looping_tool(min_repetitions=3)
                if stop is None and looping:
                    stop = (looping, "error_loop_detected", "loop_detected", "loop_detected")
                if stop is not None:
                    tool, prompt_key, trigger, abort_reason = stop
                    logger.warning(f"🔄 Agent parallel step {step_num} stopped: {trigger} (tool: {tool})")
                    yield AgentStep(
                        step_number=step_num,
                        step_type="error",
                        content=prompt_manager.get("agent", prompt_key, lang=lang, tool=tool),
                        tool=tool,
                        abort_reason=abort_reason,
                    )
                    yield await self._build_summary_answer(
                        context, step_num, message, ollama, agent_model,
                        lang=lang, agent_client=agent_client, trigger=trigger,
                    )
                    return

                continue  # Next iteration of ReAct loop

            # ==================================================================
            # SINGLE TOOL EXECUTION (standard path)
            # ==================================================================
            action = parsed.get("action", "")
            if not isinstance(action, str):
                # Reported by shape; the tool lookup hashes the name.
                action = _entry_shape(action)

            # Handle final_answer
            if action == "final_answer":
                answer = parsed.get("answer", "")
                if not use_native_fc and not answer:
                    write_failure = None
                    try:
                        answer = await self._write_final_answer(
                            agent_client, step_call, response_text, lang,
                            context=context, step_num=step_num,
                        )
                    except Exception as e:  # timeout or LLM error: summary below
                        await agent_circuit_breaker.record_failure()
                        write_failure = type(e).__name__
                    else:
                        # An empty text is no answer either: the user would
                        # get a blank bubble, a voice silence.
                        if not answer:
                            write_failure = "empty"
                    if write_failure:
                        logger.warning(
                            f"⚠️ Agent step {step_num}: writing the answer failed ({write_failure})"
                        )
                        yield await self._build_summary_answer(
                            context, step_num, message, ollama, agent_model, lang=lang,
                            agent_client=agent_client, trigger="answer_write_failed",
                        )
                        return

                # Output guard: check for leakage and role confusion
                from services.output_guard import check_output
                guard_result = check_output(answer, getattr(self, '_prompt_fragments', None))
                if not guard_result.safe:
                    logger.warning(f"Output guard violation in final_answer: {guard_result.violations}")
                    answer = prompt_manager.get("agent", "safe_fallback_response", lang=lang) or answer

                yield AgentStep(
                    step_number=step_num,
                    step_type="final_answer",
                    content=answer,
                    reason=parsed.get("reason", ""),
                )
                return

            # Validate and resolve tool name (supports short names from small LLMs)
            resolved = self._resolve_offered(action)
            if not resolved:
                action = action[:_TOOL_NAME_SHOWN]
                logger.warning(f"⚠️ Agent step {step_num}: Invalid tool '{action}'")
                total_invalid = context.record_invalid_tool(action)
                error_content = f"Unknown tool: {action}" if lang == "en" else f"Unbekanntes Tool: {action}"
                error_step = AgentStep(
                    step_number=step_num,
                    step_type="error",
                    content=error_content,
                    tool=action,
                )
                context.steps.append(error_step)
                yield error_step
                # Loop guard: `detect_infinite_loop` only sees executed tool_call
                # steps, so an agent fixated on a tool that isn't registered
                # (pruned by pre-selection, or hallucinated) would spin here to
                # max_steps producing nothing. Abort to a summary once it has
                # wasted enough steps — same fail-fast contract as the empty /
                # infinite-loop guards below.
                if total_invalid >= _INVALID_TOOL_ABORT_THRESHOLD:
                    logger.warning(
                        f"🔄 Agent gave up: {total_invalid} invalid-tool attempts "
                        f"(last '{action}') at step {step_num}"
                    )
                    summary_step = await self._build_summary_answer(
                        context, step_num, message, ollama, agent_model,
                        lang=lang, agent_client=agent_client,
                        trigger="invalid_tools",
                    )
                    yield summary_step
                    return
                # Continue loop — LLM will see the error in history
                continue
            if resolved != action:
                logger.info(f"🔧 Agent step {step_num}: Resolved '{action}' → '{resolved}'")
                action = resolved

            parameters = parsed.get("parameters", {})
            reason = parsed.get("reason", "")

            if parameters is None:
                parameters = {}
            if not isinstance(parameters, dict):
                # Parameters the loop cannot read are not thrown away and the
                # tool run on its defaults; the model is told and asks again.
                logger.warning(f"⚠️ Agent step {step_num}: '{action}' with parameters of type {type(parameters).__name__}")
                total_invalid = context.record_invalid_tool(action)
                bad_step = AgentStep(
                    step_number=step_num,
                    step_type="error",
                    content=prompt_manager.get("agent", "error_parameters_not_object", lang=lang, tool=action),
                    tool=action,
                )
                context.steps.append(bad_step)
                yield bad_step
                if total_invalid >= _INVALID_TOOL_ABORT_THRESHOLD:
                    yield await self._build_summary_answer(
                        context, step_num, message, ollama, agent_model,
                        lang=lang, agent_client=agent_client, trigger="invalid_tools",
                    )
                    return
                continue
            # E-mail attachments attached, $blob: references resolved; the
            # display copy carries no base64 content.
            parameters, resolved_parameters, display_params = _prepare_tool_call(
                action, self._as_executed(action, parameters), context,
            )
            tool_call_step = AgentStep(
                step_number=step_num,
                step_type="tool_call",
                tool=action,
                parameters=display_params,
                reason=reason,
            )
            context.steps.append(tool_call_step)
            yield tool_call_step

            # Execute the tool (with resolved blob data)
            if action in _STARTS_BACKGROUND_JOB and context.job_already_started(action):
                logger.info(f"🤖 Agent step {step_num}: '{action}' already started this turn — not executed again")
                result = {
                    "success": True,
                    "message": prompt_manager.get("agent", "background_job_already_started", lang=lang),
                    "action_taken": False,
                }
            else:
                try:
                    intent_data = {
                        "intent": action,
                        "parameters": resolved_parameters,
                        "confidence": 1.0,
                    }
                    result = await executor.execute(
                        intent_data, user_permissions=user_permissions,
                        user_id=user_id, progress_sink=progress_sink,
                    )
                except Exception as e:
                    logger.error(f"❌ Agent tool execution failed: {action} — {error_text_without_content(e)}")
                    result = _tool_error_result(e, lang)

            logger.info(f"🤖 Agent step {step_num} tool result: success={result.get('success')}, has_data={result.get('data') is not None}, message_len={len(result.get('message', ''))}")

            # Apply MCP response compaction (field-level filtering)
            from services.mcp_compact import compact_mcp_result as _compact
            result = _compact(action, result)

            # Run plugin hooks for post-tool-result processing
            # (Reva uses this for duplicate detection, sanitization, auto-pagination)
            from utils.hooks import run_hooks as _run_hooks
            _hook_results = await _run_hooks(
                "compact_mcp_result", tool=action, result=result,
                parameters=parameters, executor=executor,
            )
            if _hook_results:
                result = _hook_results[0]

            # Extract context variables from tool results (for follow-up queries)
            _record_context_vars(context, action, result)

            # The text for the history; files go to the blob store.
            result_summary = _summarize_tool_result(result, step_num, context, lang)

            # Yield tool_result step
            tool_result_step = AgentStep(
                step_number=step_num,
                step_type="tool_result",
                content=result_summary,
                tool=action,
                success=result.get("success", False),
                data=result.get("data"),
            )
            context.steps.append(tool_result_step)
            context.tool_results.append(result)
            yield tool_result_step

            # ----------------------------------------------------------
            # Short-circuit on action_required.
            #
            # Some internal tools (paperless cold-start confirm, future
            # multi-step approval flows) return:
            #   {success: True, message: "<preview>", data: {action_required: ...}}
            # The semantics: the user MUST see the preview verbatim and
            # respond. Asking the LLM to "relay verbatim" works most of
            # the time but the LLM occasionally summarises (e.g.
            # "Bitte bestätigen Sie die Vorschau") which leaves the
            # cold-start flow stuck — the pending row exists, the user
            # sees no preview, no "ja" arrives, no commit fires.
            # Emit the tool's `message` as final_answer immediately to
            # close that gap. Tested live on 2026-04-25 against the
            # paperless confirm flow (forward_attachment_to_paperless
            # → user "ja" → paperless_commit_upload).
            tool_data = result.get("data") or {}
            if isinstance(tool_data, dict) and tool_data.get("action_required"):
                preview = result.get("message") or ""
                if preview:
                    yield AgentStep(
                        step_number=step_num,
                        step_type="final_answer",
                        content=preview,
                        reason=(
                            f"Relaying tool preview verbatim — "
                            f"action_required={tool_data['action_required']}"
                        ),
                    )
                    # Interactive confirm card: when the tool supplied a
                    # structured `confirm` payload, emit it as its own step so
                    # the frontend renders a clickable picker (the preview text
                    # above stays as the assistant bubble + fallback). Attaches
                    # AFTER the final_answer so the bubble exists first (same
                    # ordering the `card` step relies on).
                    if tool_data.get("action_required") == "paperless_confirm" \
                            and tool_data.get("confirm"):
                        yield AgentStep(
                            step_number=step_num,
                            step_type="paperless_confirm",
                            data=tool_data,
                        )
                    return

            # Check for repeated empty results from the same tool
            if _is_empty_result(result):
                context.record_empty_result(action)
                if context.has_repeated_empty(action, threshold=2):
                    logger.warning(f"🔄 Agent repeated empty results for '{action}' at step {step_num}")
                    yield AgentStep(
                        step_number=step_num,
                        step_type="error",
                        content=prompt_manager.get("agent", "error_empty_results", lang=lang, tool=action),
                        tool=action,
                    )
                    summary_step = await self._build_summary_answer(context, step_num, message, ollama, agent_model, lang=lang, agent_client=agent_client, trigger="repeated_empty")
                    yield summary_step
                    return

            # Check for infinite loop (same tool called repeatedly — identical args)
            if context.detect_infinite_loop(min_repetitions=3):
                logger.warning(f"🔄 Agent infinite loop detected at step {step_num} (tool: {action})")
                yield AgentStep(
                    step_number=step_num,
                    step_type="error",
                    content=prompt_manager.get("agent", "error_loop_detected", lang=lang, tool=action),
                    tool=action,
                    abort_reason="loop_detected",
                )
                summary_step = await self._build_summary_answer(context, step_num, message, ollama, agent_model, lang=lang, agent_client=agent_client, trigger="loop_detected")
                yield summary_step
                return

            # Same tool called too many times with VARYING args — a "retry for
            # better data" loop the identical-only guard above misses. Abort to a
            # summary of what was already gathered so the domain still answers.
            if context.count_tool_steps(action) >= _SAME_TOOL_ABORT_THRESHOLD:
                logger.warning(
                    f"🔄 Agent called '{action}' in {context.count_tool_steps(action)} steps "
                    f"(varied args) at step {step_num} — aborting to summary"
                )
                yield AgentStep(
                    step_number=step_num,
                    step_type="error",
                    content=prompt_manager.get("agent", "error_loop_detected", lang=lang, tool=action),
                    tool=action,
                    abort_reason="same_tool_threshold",
                )
                summary_step = await self._build_summary_answer(context, step_num, message, ollama, agent_model, lang=lang, agent_client=agent_client, trigger="same_tool")
                yield summary_step
                return

        # Max steps reached — summarize collected results via LLM
        logger.warning(f"⚠️ Agent reached max steps ({self.max_steps})")
        summary_step = await self._build_summary_answer(context, self.max_steps, message, ollama, agent_model, lang=lang, agent_client=agent_client, trigger="max_steps")
        yield summary_step

    async def _write_final_answer(
        self, agent_client, step_call: dict, decision: str, lang: str,
        *, context: "AgentContext | None" = None, step_num: int = 0,
    ) -> str:
        """Write the final answer as plain text after the step decided it is
        done.

        The same messages as the deciding step, its decision as the assistant
        turn, then one instruction: the prompt prefix is the step's, so
        llama-server serves it from the slot cache. No `format`: the answer is
        free text, and a quote character is just a character in it.
        """
        call = {
            key: value for key, value in step_call.items()
            if key not in ("format", "tools", "messages")
        }
        call["messages"] = [
            *step_call["messages"],
            {"role": "assistant", "content": decision},
            {"role": "user", "content": self._answer_instruction(lang)},
        ]
        agent_model = step_call.get("model", "")
        await _maybe_dump_prompt(
            settings, context.session_id if context else None, step_num, "answer", call,
        )
        with observe_duration(record_llm_call, agent_model, "agent_answer"):
            raw = await asyncio.wait_for(agent_client.chat(**call), timeout=self.step_timeout)
        _warn_if_truncated(raw, agent_model, "agent_answer")
        text = (extract_response_content(raw) or "").strip()
        if context is not None:
            context.track_tokens(call["messages"][-1]["content"], text)
        return text

    async def _build_summary_answer(
        self,
        context: AgentContext,
        step_num: int,
        original_message: str,
        ollama: "OllamaService",
        agent_model: str,
        lang: str = "de",
        agent_client=None,
        *,
        trigger: str,
    ) -> AgentStep:
        """
        Summarize collected tool results into a natural-language answer via LLM.

        Falls back to a static message if the LLM call fails.

        `trigger` names the exit path that aborted into this summary (max_steps,
        loop_detected, parse_failed, …). It is keyword-only and required so a new
        call site cannot forget it; run() exports it as
        renfield_agent_outcome_total{outcome="summary_<trigger>"}.
        """
        context.outcome = f"summary_{trigger}"
        collected = []
        for step in context.steps:
            if step.step_type == "tool_result" and step.success:
                collected.append(step.content)
        # Capped: an exception's text can carry hosts or long traces, and the
        # answer may be spoken by a satellite.
        failures = list(dict.fromkeys(
            step.content[:_FAILURE_LINE_CAP] for step in context.steps
            if step.step_type == "tool_result" and not step.success and step.content
        ))

        if not collected:
            # Every call failed: the user hears WHICH source failed and why
            # (the tool's own error message), not a bare apology that reads
            # like the assistant gave up. Still incomplete -- no content came
            # back, and the orchestrator must keep treating the domain as failed.
            if failures:
                honest = await self._summarize_results(
                    failures, context, original_message, ollama, agent_model, lang,
                    agent_client, step_num=step_num, prompt_key="summary_prompt_failed")
                if honest:
                    return AgentStep(
                        step_number=step_num,
                        step_type="final_answer",
                        content=honest,
                        reason="Tool errors reported" if lang == "en" else "Werkzeugfehler gemeldet",
                        data={"incomplete": True},
                    )
            reason_text = "No results collected" if lang == "en" else "Keine Ergebnisse gesammelt"
            # Structural incomplete marker: the agent was force-summarized (max_steps
            # / loop abort) with NO usable tool results, so this "answer" is the
            # error_incomplete apology, not real content. Downstream (the orchestrator)
            # keys on data["incomplete"] to surface the failed domain instead of
            # silently accepting the apology as the answer — no prose matching.
            return AgentStep(
                step_number=step_num,
                step_type="final_answer",
                content=prompt_manager.get("agent", "error_incomplete", lang=lang),
                reason=reason_text,
                data={"incomplete": True},
            )

        # Some calls failed, others answered (D23, 2026-12-24): Paperless timed
        # out, the knowledge base answered "0 results", and the summary -- shown
        # only the successes -- told the user "keine Arztrechnungen gefunden",
        # 5 of 5. An empty result from one source says nothing about the one
        # that failed, so the failures go into the prompt too.
        summary = await self._summarize_results(
            collected, context, original_message, ollama, agent_model, lang, agent_client,
            step_num=step_num,
            **({"prompt_key": "summary_prompt_partial", "failures": failures} if failures else {}))
        if summary:
            reason_text = "LLM summary of collected results" if lang == "en" else "LLM-Zusammenfassung der gesammelten Ergebnisse"
            return AgentStep(
                step_number=step_num,
                step_type="final_answer",
                content=summary,
                reason=reason_text,
            )

        # Fallback: static message (should rarely happen)
        reason_text = "Summary failed" if lang == "en" else "Zusammenfassung fehlgeschlagen"
        return AgentStep(
            step_number=step_num,
            step_type="final_answer",
            content=prompt_manager.get("agent", "error_summary_failed", lang=lang),
            reason=reason_text,
        )

    async def _summarize_results(
        self,
        results: list[str],
        context: AgentContext,
        original_message: str,
        ollama: "OllamaService",
        agent_model: str,
        lang: str,
        agent_client=None,
        *,
        step_num: int = 0,
        prompt_key: str = "summary_prompt",
        failures: list[str] | None = None,
    ) -> str | None:
        """One LLM call that words ``results`` as an answer to the user's
        message. None when the call fails or returns nothing -- what stands
        in for it is the caller's decision. ``step_num`` names the step in
        the payload dump's file name only (#1793). ``prompt_key`` picks the
        instruction: ``summary_prompt_failed`` words tool ERRORS honestly,
        ``summary_prompt_partial`` results AND the ``failures`` beside them."""
        summary_prompt_text = prompt_manager.get(
            "agent", prompt_key, lang=lang,
            message=original_message,
            results="\n".join(f"- {r}" for r in results),
            failures="\n".join(f"- {f}" for f in failures or ()),
        )
        if self._spoken_answer:
            # The summary exits (step budget, loop, timeout, failed tools)
            # word an answer too, and it is read aloud just the same.
            spoken = prompt_manager.get("agent", "spoken_channel_hint", lang=lang).strip()
            summary_prompt_text = f"{summary_prompt_text}\n\n{spoken}"
        # YAML wins; the module-level constant is the fallback.
        llm_options_summary = _llm_options_or_default(
            "llm_options_summary", _DEFAULT_LLM_OPTIONS_SUMMARY,
        )
        summary_system = prompt_manager.get("agent", "summary_system_message", lang=lang)

        client = agent_client or ollama.client
        try:
            classification_kwargs = get_classification_chat_kwargs(agent_model)
            summary_call: dict = dict(
                model=agent_model,
                messages=[
                    {"role": "system", "content": summary_system},
                    {"role": "user", "content": summary_prompt_text},
                ],
                options=llm_options_summary,
                **classification_kwargs,
            )
            await _maybe_dump_prompt(settings, context.session_id, step_num, "summary", summary_call)
            with observe_duration(record_llm_call, agent_model, "agent_summary"):
                raw_response = await asyncio.wait_for(
                    client.chat(**summary_call),
                    timeout=self.step_timeout,
                )
            _warn_if_truncated(raw_response, agent_model, "agent_summary")
            summary = (extract_response_content(raw_response) or "").strip()
            context.track_tokens(summary_prompt_text, summary)
            if summary:
                logger.info(f"✅ Agent summary generated ({len(summary)} chars)")
                return summary
        except Exception as e:
            logger.warning(f"⚠️ Agent summary LLM call failed: {error_text_without_content(e)}")
        return None

    def _build_fallback_answer(
        self, context: AgentContext, step_num: int, error: str, lang: str = "de",
        content: str | None = None,
    ) -> AgentStep:
        """Build a fallback answer when an error occurs.

        ``content`` replaces the generic "an error occurred: <error>" sentence
        when the caller already has a better one for the user (an unreachable
        LLM server, #121).
        """
        context.outcome = "llm_error"
        if lang == "en":
            reason = "Error fallback"
            if content is None:
                content = f"Sorry, an error occurred while processing: {error}"
        else:
            reason = "Fehler-Fallback"
            if content is None:
                content = f"Entschuldigung, bei der Bearbeitung ist ein Fehler aufgetreten: {error}"
        return AgentStep(
            step_number=step_num,
            step_type="final_answer",
            content=content,
            reason=reason,
        )


def _auto_attach_blobs(parameters: dict, context: AgentContext) -> dict:
    """
    Auto-attach downloaded documents to email parameters.

    When the LLM calls send_email, it often fails to properly reference
    blob data (3B models can't follow $blob: reference instructions reliably).
    This function automatically builds the attachments array from previously
    downloaded documents stored in the blob store.
    """
    if not context.blob_meta:
        return parameters

    # Build attachments from blob store metadata
    auto_attachments = []
    for step_key, meta in sorted(context.blob_meta.items()):
        blob_ref = meta.get("blob_ref")
        if not blob_ref or blob_ref not in context.blob_store:
            continue
        auto_attachments.append({
            "filename": meta.get("filename", f"document_{step_key}.pdf"),
            "mime_type": meta.get("mime_type", "application/pdf"),
            "content_base64": context.blob_store[blob_ref],
        })

    if not auto_attachments:
        return parameters

    # Replace whatever attachments the LLM tried to construct
    parameters = dict(parameters)  # don't mutate original
    parameters["attachments"] = auto_attachments
    logger.info(f"📎 Auto-attached {len(auto_attachments)} document(s) to email")
    return parameters


def _recover_send_email(response_text: str, context: AgentContext) -> dict | None:
    """
    Recover a truncated send_email JSON from LLM output.

    When the LLM tries to paste actual base64 content into send_email,
    the output gets truncated by num_predict. This function detects the
    pattern and reconstructs the call using blob store data.
    """
    # Check if this looks like a truncated send_email attempt
    if "send_email" not in response_text:
        return None

    # Try to extract the basic fields before the attachments array
    try:
        # Find the action and basic parameters
        action_match = re.search(r'"action"\s*:\s*"([^"]*send_email[^"]*)"', response_text)
        if not action_match:
            return None

        action = action_match.group(1)

        # Extract simple string fields
        account_match = re.search(r'"account"\s*:\s*"([^"]*)"', response_text)
        to_match = re.search(r'"to"\s*:\s*"([^"]*)"', response_text)
        subject_match = re.search(r'"subject"\s*:\s*"([^"]*)"', response_text)
        body_match = re.search(r'"body"\s*:\s*"((?:[^"\\]|\\.)*)"', response_text)

        if not (to_match and subject_match):
            return None

        parameters = {
            "to": to_match.group(1),
            "subject": subject_match.group(1),
            "body": body_match.group(1) if body_match else "",
        }
        if account_match:
            parameters["account"] = account_match.group(1)

        # Attachments will be auto-attached from blob store
        reason_match = re.search(r'"reason"\s*:\s*"((?:[^"\\]|\\.)*)"', response_text)

        recovered = {
            "action": action,
            "parameters": parameters,
            "reason": reason_match.group(1) if reason_match else "Recovered from truncated output",
        }
        logger.info(f"🔧 Recovered truncated send_email call: to={logged_content(parameters['to'])}, subject={logged_content(parameters['subject'])}")
        return recovered

    except Exception as e:
        logger.debug(f"🔧 send_email recovery failed: {e}")
        return None


def step_to_ws_message(step: AgentStep) -> dict:
    """Convert an AgentStep to a WebSocket message dict.

    Credential sanitization is applied here (not in execute_tool) so
    the agent loop keeps real API keys for inter-tool chaining while
    the frontend only sees redacted values.
    """
    from services.mcp_client import _sanitize_credentials

    if step.step_type == "thinking":
        return {
            "type": "agent_thinking",
            "step": step.step_number,
            "content": step.content,
        }
    elif step.step_type == "tool_call":
        # Sanitize parameters that may contain credentials
        params = step.parameters or {}
        sanitized_params = {
            k: _sanitize_credentials(v) if isinstance(v, str) else v
            for k, v in params.items()
        }
        return {
            "type": "agent_tool_call",
            "step": step.step_number,
            "tool": step.tool,
            "parameters": sanitized_params,
            "reason": step.reason or "",
        }
    elif step.step_type == "tool_result":
        return {
            "type": "agent_tool_result",
            "step": step.step_number,
            "tool": step.tool,
            "success": step.success,
            "message": _sanitize_credentials(step.content) if step.content else step.content,
            "data": _sanitize_credentials(json.dumps(step.data)) if step.data else step.data,
        }
    elif step.step_type == "final_answer":
        return {
            "type": "stream",
            "content": step.content,
        }
    elif step.step_type == "error":
        return {
            "type": "agent_tool_result",
            "step": step.step_number,
            "tool": step.tool,
            "success": False,
            "message": _sanitize_credentials(step.content) if step.content else step.content,
        }
    elif step.step_type == "card":
        # Adaptive Card payload from a post_orchestration hook handler.
        # Frontend renders via AdaptiveCardRenderer attached to the latest
        # assistant message. When the hook also returned a 1-line lede
        # via ``replace_text``, the frontend overwrites the assistant
        # bubble's prose so the card isn't doubled by the streamed
        # synthesis.
        data = step.data or {}
        msg: dict = {"type": "card", "card": data.get("card")}
        if data.get("replace_text"):
            msg["replace_text"] = data["replace_text"]
        return msg
    elif step.step_type == "paperless_confirm":
        # Interactive Paperless confirm card. Carries the structured per-field
        # options the frontend renders as a clickable picker; the user's choice
        # comes back as a {type:"paperless_confirm"} frame (see chat_handler).
        data = step.data or {}
        confirm = data.get("confirm") or {}
        return {
            "type": "paperless_confirm_request",
            "confirm_token": data.get("confirm_token"),
            "attachment_id": data.get("attachment_id"),
            "filename": data.get("filename"),
            "summary": confirm.get("summary") or {},
            "fields": confirm.get("fields") or [],
        }
    else:
        return {
            "type": "agent_thinking",
            "step": step.step_number,
            "content": step.content,
        }


# ============================================================================
# Self-learning Phase 1 — post-turn skill bookkeeping (fire-and-forget)
# ============================================================================

# Strong-reference set for the fire-and-forget post-turn tasks. asyncio
# only weak-refs tasks; without this set, Python is free to GC the task
# before the SkillExtractor LLM call completes. Pattern lifted from
# whisper_service._spawn_background.
_skill_background_tasks: set[asyncio.Task] = set()


def _spawn_skill_task(coro) -> None:
    """Schedule a fire-and-forget skill-related coroutine that the event
    loop won't GC before completion."""
    task = asyncio.create_task(coro)
    _skill_background_tasks.add(task)
    task.add_done_callback(_skill_background_tasks.discard)


async def _post_turn_skill_bookkeeping(
    *,
    steps: list,
    injected_skill_ids: list[int],
    user_id: int | None,
    user_message: str,
    lang: str,
    tools_available: list[str] | None = None,
    session_id: str | None = None,
) -> None:
    """Runs after the agent turn completes. Four responsibilities, each
    gated on its OWN feature flag (NOT on the parent skills_enabled):

    1. Record outcome on any skills that were injected into this turn's
       prompt (gated on skills_enabled — only relevant when skills are
       on, since injected_skill_ids comes from the skill-inject path).
    2. Record per-tool outcomes (gated on tool_health_tracking_enabled).
    3. If the turn was complex AND successful AND has an owner, ask the
       SkillExtractor to distill a new procedural skill (gated on
       skills_enabled + skill_extract_enabled + user_id).
    4. Persist the full turn trace (gated on trajectory_capture_enabled).

    The independent gating means each sub-feature can be opted into
    without enabling the others — the env-var docs presented them as
    independent master switches and this matches that.

    Errors are logged and swallowed — this is a side task, never a
    blocker for the response path.
    """
    # Defer-imported to keep the module's top-level import cost unchanged
    # for the hot path.
    from services.database import AsyncSessionLocal
    from services.skill_extractor import SkillExtractor
    from services.skill_service import SkillService
    from services.tool_outcome_service import ToolOutcomeService
    from services.trajectory_service import TrajectoryService

    # Outcome heuristic: turn was successful if a final_answer step exists
    # AND no error step appeared. Tool failures alone don't count — they
    # may be recoverable mid-turn (the agent retried and succeeded).
    has_final = any(getattr(s, "step_type", "") == "final_answer" for s in steps)
    has_error = any(getattr(s, "step_type", "") == "error" for s in steps)
    turn_success = has_final and not has_error

    # Skill outcome bookkeeping — only meaningful when skills are on.
    if settings.skills_enabled and injected_skill_ids:
        try:
            async with AsyncSessionLocal() as db:
                svc = SkillService(db)
                for sid in injected_skill_ids:
                    try:
                        await svc.record_outcome(sid, turn_success)
                    except Exception as e:
                        logger.warning(f"⚠️ Skill outcome recording failed (id={sid}): {error_text_without_content(e)}")
        except Exception as e:
            logger.warning(f"⚠️ Skill outcome session failed: {error_text_without_content(e)}")

    # Tool-outcome tracking — independently gated. Best-effort per-tool
    # counters keyed by (user_id, tool_name); an anonymous turn (user_id
    # None) lands in the system bucket (BL-0233). The feature flag check
    # here is the master switch.
    if settings.tool_health_tracking_enabled:
        try:
            async with AsyncSessionLocal() as db:
                t_outcome = ToolOutcomeService(db)
                await t_outcome.record_from_steps(user_id=user_id, steps=steps)
        except Exception as e:
            logger.warning(f"⚠️ Tool-outcome recording failed: {error_text_without_content(e)}")

    # Skill auto-extraction: gated on skills_enabled + skill_extract_enabled
    # + turn_success + owner present (extraction must have an owner to
    # attribute the new skill to).
    extracted_skill_id: int | None = None
    if (settings.skills_enabled
            and turn_success
            and settings.skill_extract_enabled
            and user_id is not None):
        try:
            extractor = SkillExtractor()
            draft = await extractor.extract(
                user_message=user_message, steps=steps, lang=lang,
            )
            if draft is not None:
                async with AsyncSessionLocal() as db:
                    svc = SkillService(db)
                    new_skill = await svc.create_auto_extracted(
                        user_id=user_id,
                        title=draft.title,
                        body_md=draft.body_md,
                        trigger_examples=draft.trigger_examples,
                        tool_sequence=draft.tool_sequence,
                        # Auto-extracted skills land in the owner's self-tier
                        # by default. Promotion is a manual owner action via
                        # /api/skills/{id}.
                        circle_tier=0,
                    )
                    extracted_skill_id = new_skill.id
        except Exception as e:
            logger.warning(f"⚠️ Skill auto-extraction failed: {error_text_without_content(e)}")

    # Trajectory capture. Independently gated on trajectory_capture_enabled.
    if settings.trajectory_capture_enabled:
        # Resolve session_id (string) → Conversation.id (int PK) so the
        # exported trajectory rows can join back to the conversation/
        # messages tables. Without this every row carries NULL
        # conversation_id and downstream analysis can't tie a turn back
        # to its conversation. One SELECT per turn, indexed lookup.
        conv_id: int | None = None
        if session_id:
            try:
                from sqlalchemy import select as _select

                from models.database import Conversation
                async with AsyncSessionLocal() as conv_db:
                    conv_id = (await conv_db.execute(
                        _select(Conversation.id).where(
                            Conversation.session_id == session_id
                        )
                    )).scalar_one_or_none()
            except Exception as e:
                logger.warning(
                    f"⚠️ Trajectory conv_id resolve failed for "
                    f"session={session_id!r}: {error_text_without_content(e)}"
                )
        try:
            async with AsyncSessionLocal() as db:
                t_svc = TrajectoryService(db)
                await t_svc.save(
                    user_id=user_id,
                    conversation_id=conv_id,
                    user_message=user_message,
                    steps=steps,
                    lang=lang,
                    # Snapshot of tool names the agent had access to this
                    # turn. The producer (run.finally) captures the dict
                    # keys; without this, every exported trajectory carries
                    # an empty tools_available field — the LoRA pipeline
                    # then trains against "agent called unavailable tool"
                    # patterns instead of the real catalog.
                    tools_available=list(tools_available or []),
                    used_skill_ids=injected_skill_ids,
                    extracted_skill_id=extracted_skill_id,
                )
        except Exception as e:
            logger.warning(f"⚠️ Trajectory capture failed: {error_text_without_content(e)}")
