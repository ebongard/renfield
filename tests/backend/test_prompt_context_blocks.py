"""A context block enters a prompt as a BLOCK: on its own line, under a heading (#1799).

reva#379, measured on the agent model: with no memories the account-name anchor (#1707) was
emitted as one bare line. In the agent step prompt it landed straight after
``</tool_result>``, and the list_my_memories rule substituted the whole memory block into
the middle of a sentence as well. An A/B replay that differed only in that line flipped
short summaries (20/20) into numbered lists about 20x longer (18/20); removing only the
standalone occurrence restored 10/10 summaries.

Three things are held here:
- every block-valued placeholder of every prompt catalogue stands alone on its line;
- the rule in agent.yaml names the memory block in words and the block appears once;
- "Wie heiße ich?" without memories still carries the name into the agent prompt, under a
  heading, and nothing bare follows the tool result.
"""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "src" / "backend" / "prompts"

# Placeholders whose VALUE is a multi-line block (a section, a list, a rendered history).
# Substituted into running text, the whole block lands inside a sentence.
BLOCK_PLACEHOLDERS = frozenset({
    "memory_context", "document_context", "conv_context", "time_context",
    "personality_context", "room_context", "tools_prompt", "history_prompt",
    "self_learning_blocks", "step_directive", "history_context", "entity_context",
    "examples", "correction_examples", "role_descriptions", "speaker_line", "memories",
    "history_lines", "documents", "document_text", "personality_instructions",
    "existing_memories", "learned_examples", "sub_results", "results",
    "intent_types", "text", "pages", "facts", "transcript", "content", "tool_list",
})

_PLACEHOLDER = re.compile(r"(?<!\{)\{([a-z_]+)\}(?!\})")


def _inline_block_placeholders(text: str) -> list[str]:
    """Lines in which a block placeholder shares its line with other text."""
    bad = []
    for line in text.splitlines():
        for name in _PLACEHOLDER.findall(line):
            if name in BLOCK_PLACEHOLDERS and line.strip() != "{" + name + "}":
                bad.append(line.strip())
    return bad


def _strings(node, path=""):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings(v, f"{path}[{i}]")


class TestBlockPlaceholdersStandAlone:
    @pytest.mark.unit
    def test_the_guard_catches_the_shape_of_reva_379(self):
        # Negative control: the de rule as #1707 shipped it. If the guard did not flag
        # this line, the catalogue test below would prove nothing.
        old_rule = ("- Bei BREITEN Fragen ... rufe IMMER internal.list_my_memories auf — der "
                    "automatisch eingeblendete {memory_context} enthält nur wenige ...")
        assert _inline_block_placeholders(old_rule) == [old_rule]
        assert _inline_block_placeholders("ERGEBNIS: {results}") == ["ERGEBNIS: {results}"]
        # a placeholder on its own line, an escaped brace pair and a scalar are fine
        assert _inline_block_placeholders("KOPF:\n    {memory_context}\n") == []
        assert _inline_block_placeholders('{{"action": "x"}} {message}') == []

    @pytest.mark.unit
    def test_every_catalogue_keeps_blocks_on_their_own_line(self):
        files = sorted(PROMPTS_DIR.glob("*.yaml"))
        assert len(files) >= 10, files  # the glob really found the catalogues
        offenders = []
        for f in files:
            for path, text in _strings(yaml.safe_load(f.read_text(encoding="utf-8"))):
                offenders += [f"{f.name}:{path}: {line}" for line in _inline_block_placeholders(text)]
        assert not offenders, "\n".join(offenders)


def _agent():
    from services.agent_service import AgentService
    from services.agent_tools import AgentToolRegistry

    registry = MagicMock(spec=AgentToolRegistry)
    registry._tools = {}
    registry.get_tool_names.return_value = []
    registry.build_tools_prompt.return_value = "VERFÜGBARE TOOLS:\n- mcp.tracker.search_issues: Suche"
    role = MagicMock()
    role.max_steps = 5
    role.prompt_key = "agent_prompt"
    role.model = None
    role.ollama_url = None
    role.name = "general"
    return AgentService(registry, role=role)


async def _agent_prompt(message: str, memory_context: str, lang: str = "de") -> str:
    """Step-2 agent prompt: one tool call, one list-type tool result, then the context."""
    from services.agent_service import AgentContext, AgentStep

    ctx = AgentContext(original_message=message)
    ctx.steps.append(AgentStep(step_number=1, step_type="tool_call", tool="mcp.tracker.search_issues",
                               parameters={"query": "offen"}))
    ctx.steps.append(AgentStep(step_number=1, step_type="tool_result", tool="mcp.tracker.search_issues",
                               success=True, data={"total": 284, "issues": [{"key": "NORD-1"}]}))
    with patch("services.agent_service.settings.tool_health_tracking_enabled", False), \
         patch("services.agent_service.settings.skills_enabled", False):
        return await _agent()._build_agent_prompt(message, ctx, [], lang=lang,
                                                  memory_context=memory_context)


def _first_line_after_tool_result(prompt: str) -> str:
    tail = prompt[prompt.rindex("</tool_result>") + len("</tool_result>"):]
    return next(ln.strip() for ln in tail.splitlines() if ln.strip())


class TestAgentRuleNamesTheBlockInWords:
    pytestmark = pytest.mark.asyncio

    async def test_memory_block_appears_once_and_not_inside_the_rule(self):
        block = "ERINNERUNGEN (Test):\n- [FACT] SENTINEL-7f3a"
        prompt = await _agent_prompt("Was weißt du über mich?", block)
        assert prompt.count("SENTINEL-7f3a") == 1
        rule = next(ln for ln in prompt.splitlines() if "internal.list_my_memories" in ln)
        assert "SENTINEL-7f3a" not in rule
        assert "Erinnerungsblock" in rule
        assert "{memory_context}" not in rule


def _session_with_user(user):
    db = MagicMock()
    db.get = AsyncMock(return_value=user)

    @asynccontextmanager
    async def factory():
        yield db

    return factory


async def _memory_context(message: str, lang: str) -> str:
    from api.websocket import chat_handler

    user = SimpleNamespace(first_name="Lena", last_name="Brandt", username="lbrandt")
    svc = MagicMock()
    svc.retrieve_essential = AsyncMock(return_value=[])
    svc.retrieve = AsyncMock(return_value=[])
    with patch.object(chat_handler, "AsyncSessionLocal", _session_with_user(user)), \
         patch("services.conversation_memory_service.ConversationMemoryService", return_value=svc), \
         patch.object(chat_handler.settings, "memory_enabled", True), \
         patch("utils.hooks.run_hooks", AsyncMock(return_value=[])):
        return await chat_handler._retrieve_memory_context(message, 2, lang)


class TestWhatIsMyNameWithoutMemories:
    pytestmark = pytest.mark.asyncio

    @pytest.mark.parametrize("lang,question,heading,anchor", [
        ("de", "Wie heiße ich?", "BENUTZER (aus dem Benutzerkonto):", "Der Benutzer heisst Lena Brandt."),
        ("en", "What is my name?", "USER (from the user account):", "The user's name is Lena Brandt."),
    ])
    async def test_name_reaches_the_agent_prompt_under_a_heading(self, lang, question, heading, anchor):
        prompt = await _agent_prompt(question, await _memory_context(question, lang), lang=lang)
        lines = [ln.strip() for ln in prompt.splitlines()]
        assert anchor in lines, "#1692/#1707: the account name must reach the prompt"
        assert lines[lines.index(anchor) - 1] == heading
        # what follows the tool result is the heading, never the bare name
        assert _first_line_after_tool_result(prompt) == heading

    async def test_negative_control_the_bare_line_is_what_follows_the_tool_result(self):
        # The #1707 shape: memory_context IS the bare line. The detector must see it.
        prompt = await _agent_prompt("Wie heiße ich?", "Der Benutzer heisst Lena Brandt.")
        assert _first_line_after_tool_result(prompt) == "Der Benutzer heisst Lena Brandt."
