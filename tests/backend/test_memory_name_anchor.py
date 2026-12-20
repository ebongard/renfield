"""The memory section names the user from the ACCOUNT, never from a memory.

2026-11-30: a fact about the recipient of a dunning letter
(``- [FACT · <name>] Name ist <name>``) sat in the memory section under the
header "memory about this user"; the agent addressed the user by that name. Measured
on the live agent model, 10 runs per cell: old header 25/30 replies used the other name,
new wording + account-name anchor 0/30. The wording alone is not enough
("Wie heiße ich?" stayed 10/10) — the anchor carries the fix.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

OTHER = {"id": 1, "category": "fact", "content": "Name ist Carlos Ruiz", "subject_name": "Carlos Ruiz"}


class TestPromptCatalog:
    @pytest.mark.unit
    @pytest.mark.parametrize("lang,anchor,rule", [
        ("de", "Der Benutzer heisst Max.", "betrifft DIESE Person, nicht den Benutzer"),
        ("en", "The user's name is Max.", "is about THAT person, not the user"),
    ])
    def test_section_carries_anchor_and_subject_rule(self, lang, anchor, rule):
        from services.prompt_manager import prompt_manager

        line = prompt_manager.get("chat", "memory_speaker_line", lang=lang, name="Max").strip()
        assert line == anchor
        section = prompt_manager.get(
            "chat", "memory_context_section", lang=lang, memories="- [FACT] x", speaker_line=line,
        )
        assert anchor in section
        assert rule in section
        assert "{" not in section


def _anchor_precedes_memories(section: str, anchor: str, memory_line: str) -> bool:
    return anchor in section and memory_line in section and section.index(anchor) < section.index(memory_line)


class TestSectionOrder:
    """#1801: after the memory lines the anchor lost — qwen3.6 answered "Wie heiße ich?" with the
    name of a "[FACT · <name>] Name ist <name>" line in 10/10 runs with tools listed, 4/10
    without. Anchor first: 0/10 and 0/10. "personalisierter" brought "Hallo <Vorname>," into
    every answer (10/10 on a small ticket list); "wo sie zur Frage passen": 0/10."""

    @pytest.mark.unit
    @pytest.mark.parametrize("lang,anchor,clause,use", [
        ("de", "Der Benutzer heisst Max.", 'auch wenn dort "Name ist ..." steht', "wo sie zur Frage passen"),
        ("en", "The user's name is Max.", 'even when it says "Name is ..."', "where they fit the question"),
    ])
    def test_anchor_before_the_memory_lines(self, lang, anchor, clause, use):
        from services.prompt_manager import prompt_manager

        line = prompt_manager.get("chat", "memory_speaker_line", lang=lang, name="Max").strip()
        memory = "- [FACT · Carlos Ruiz] Name ist Carlos Ruiz"
        section = prompt_manager.get(
            "chat", "memory_context_section", lang=lang, memories=memory, speaker_line=line,
        )
        assert _anchor_precedes_memories(section, anchor, memory)
        assert clause in section
        assert use in section
        assert "personali" not in section

    @pytest.mark.unit
    def test_negative_control_the_pre_1801_order_fails_the_check(self):
        memory = "- [FACT · Carlos Ruiz] Name ist Carlos Ruiz"
        old = f"ERINNERUNGEN (Langzeit-Gedaechtnis dieses Benutzers):\n{memory}\nDer Benutzer heisst Max.\n"
        assert not _anchor_precedes_memories(old, "Der Benutzer heisst Max.", memory)


def _session_with_user(user):
    db = MagicMock()
    db.get = AsyncMock(return_value=user)

    @asynccontextmanager
    async def factory():
        yield db

    return factory


async def _render(user, user_id, lang="de", memories=None, message="Hallo"):
    from api.websocket import chat_handler

    svc = MagicMock()
    svc.retrieve_essential = AsyncMock(return_value=[OTHER] if memories is None else memories)
    svc.retrieve = AsyncMock(return_value=[])
    with patch.object(chat_handler, "AsyncSessionLocal", _session_with_user(user)), \
         patch("services.conversation_memory_service.ConversationMemoryService", return_value=svc), \
         patch.object(chat_handler.settings, "memory_enabled", True), \
         patch("utils.hooks.run_hooks", AsyncMock(return_value=[])):
        return await chat_handler._retrieve_memory_context(message, user_id, lang)


class TestRetrieveMemoryContext:
    pytestmark = pytest.mark.asyncio

    async def test_name_without_any_memory(self):
        # xidra, 2026-12-01: no memories -> no section -> "Wie heiße ich?" had no answer.
        user = SimpleNamespace(first_name="Max", last_name="Mustermann", username="maxm")
        out = await _render(user, 2, memories=[], message="Wie heiße ich?")
        assert "Der Benutzer heisst Max Mustermann." in out
        assert "ERINNERUNGEN" not in out

    @pytest.mark.parametrize("lang,question,heading,anchor", [
        ("de", "Wie heiße ich?", "BENUTZER (aus dem Benutzerkonto):", "Der Benutzer heisst Max Mustermann."),
        ("en", "What is my name?", "USER (from the user account):", "The user's name is Max Mustermann."),
    ])
    async def test_name_without_memory_is_never_bare(self, lang, question, heading, anchor):
        # reva#379 / #1799: a BARE name line after the last tool result turned short agent
        # summaries into long numbered lists. The anchor stays, under its own heading.
        user = SimpleNamespace(first_name="Max", last_name="Mustermann", username="maxm")
        out = await _render(user, 2, lang=lang, memories=[], message=question)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        assert lines == [heading, anchor], lines
        # negative control: the shape #1707 shipped, the bare line, is what this refuses
        assert out.strip() != anchor

    async def test_nothing_without_memories_and_without_a_user(self):
        assert (await _render(None, None, memories=[], message="Wie heiße ich?")).strip() == ""

    @pytest.mark.parametrize("message", [
        "Welche Tickets sind im Projekt NORDLICHT noch offen?",
        "Hallo, wie geht's?",
        "Show me my invoices from this year",
    ])
    async def test_no_name_without_memories_when_the_turn_does_not_ask_for_it(self, message):
        # #1801: without memories the name changed answers it had no part in — "Hallo <Vorname>,"
        # on every turn and the length of a tool-result answer. Such a turn gets no name at all.
        user = SimpleNamespace(first_name="Max", last_name="Mustermann", username="maxm")
        assert await _render(user, 2, memories=[], message=message) == ""

    async def test_negative_control_the_same_account_gets_the_name_when_asked(self):
        # Same account, same empty memory: only the question differs, and the name is back.
        user = SimpleNamespace(first_name="Max", last_name="Mustermann", username="maxm")
        out = await _render(user, 2, memories=[], message="Weißt du, wie ich heiße?")
        assert "Der Benutzer heisst Max Mustermann." in out

    async def test_with_memories_the_name_goes_in_whatever_the_question(self):
        # #1692: the anchor is what keeps a named line from becoming the user's name. It does not
        # depend on the wording of the turn.
        user = SimpleNamespace(first_name="Max", last_name="Mustermann", username="maxm")
        out = await _render(user, 2, message="Welche Tickets sind im Projekt NORDLICHT noch offen?")
        assert "Der Benutzer heisst Max Mustermann." in out

    async def test_with_memories_the_section_is_unchanged(self):
        # Only the no-memory path changed in #1799: with memories the block is exactly the
        # catalogue section, with the anchor inside it and no second heading.
        from services.prompt_manager import prompt_manager

        user = SimpleNamespace(first_name="Max", last_name="Mustermann", username="maxm")
        out = await _render(user, 2)
        expected = prompt_manager.get(
            "chat", "memory_context_section", lang="de",
            memories="- [FACT · Carlos Ruiz] Name ist Carlos Ruiz",
            speaker_line="Der Benutzer heisst Max Mustermann.",
        )
        assert out == expected
        assert "BENUTZER (aus dem Benutzerkonto)" not in out
        assert out.count("Der Benutzer heisst Max Mustermann.") == 1

    async def test_account_name_anchors_the_section(self):
        user = SimpleNamespace(first_name="Max", last_name="Mustermann", username="maxm")
        out = await _render(user, 2)
        assert "Der Benutzer heisst Max Mustermann." in out
        # the other person's fact is still there, tagged — only its reading changes
        assert "[FACT · Carlos Ruiz] Name ist Carlos Ruiz" in out

    async def test_username_when_no_real_name(self):
        user = SimpleNamespace(first_name=None, last_name=None, username="maxm")
        out = await _render(user, 2, lang="en")
        assert "The user's name is maxm." in out

    async def test_profile_name_is_sanitised(self):
        user = SimpleNamespace(first_name='Mx\n{memories}"', last_name="", username="maxm")
        out = await _render(user, 2)
        assert "{memories}" not in out
        assert "Der Benutzer heisst Mx memories." in out

    @pytest.mark.parametrize("user,user_id", [(None, 2), (None, None)])
    async def test_no_account_no_anchor_and_no_placeholder(self, user, user_id):
        out = await _render(user, user_id)
        assert "heisst" not in out
        assert "{speaker_line}" not in out
        assert "[FACT · Carlos Ruiz]" in out


async def _render_with(user, *, essential, semantic, hooks, retrieve_error=None, hook_error=None,
                       message="Hallo"):
    from api.websocket import chat_handler

    svc = MagicMock()
    svc.retrieve_essential = AsyncMock(return_value=essential, side_effect=retrieve_error)
    svc.retrieve = AsyncMock(return_value=semantic)
    with patch.object(chat_handler, "AsyncSessionLocal", _session_with_user(user)), \
         patch("services.conversation_memory_service.ConversationMemoryService", return_value=svc), \
         patch.object(chat_handler.settings, "memory_enabled", True), \
         patch("utils.hooks.run_hooks", AsyncMock(return_value=hooks, side_effect=hook_error)):
        return await chat_handler._retrieve_memory_context(message, 2, "de")


class TestRetrieveMemoryContextAssembly:
    pytestmark = pytest.mark.asyncio

    async def test_semantic_hits_are_deduplicated_against_essential(self):
        user = SimpleNamespace(first_name="Max", last_name="", username="maxm")
        mine = {"id": 7, "category": "preference", "content": "trinkt Tee", "subject_name": None}
        out = await _render_with(user, essential=[OTHER], semantic=[OTHER, mine], hooks=[])
        assert out.count("Name ist Carlos Ruiz") == 1
        assert "- [PREFERENCE] trinkt Tee" in out

    async def test_hook_context_follows_the_headed_name_block(self):
        user = SimpleNamespace(first_name="Max", last_name="", username="maxm")
        out = await _render_with(user, essential=[], semantic=[], hooks=["WISSENSGRAPH:\n- a", "  ", None],
                                 message="Wie heiße ich?")
        blocks = [b.strip() for b in out.split("\n\n") if b.strip()]
        assert blocks == [
            "BENUTZER (aus dem Benutzerkonto):\nDer Benutzer heisst Max.",
            "WISSENSGRAPH:\n- a",
        ]

    async def test_failures_degrade_to_an_empty_context(self):
        user = SimpleNamespace(first_name="Max", last_name="", username="maxm")
        out = await _render_with(user, essential=[], semantic=[], hooks=[],
                                 retrieve_error=RuntimeError("db down"), hook_error=RuntimeError("hook"))
        assert out == ""


class TestAsksForOwnName:
    """#1801: the one decision that puts the name in without memories. Biased towards a hit."""

    @pytest.mark.unit
    @pytest.mark.parametrize("message", [
        "Wie heiße ich?", "wie heisse ich", "Wer bin ich?", "Wie ist mein Name?", "Weißt du, wie ich heiße?",
        "Kennst du meinen Namen?", "Unterschreibe die Mail mit meinem Namen", "What's my name?", "Who am I?",
        "What am I called?", "Come mi chiamo?", "Qual è il mio nome?", "Comment je m'appelle ?",
        "Quel est mon nom ?", "Qui suis-je ?",
    ])
    def test_own_name_questions(self, message):
        from api.websocket.chat_handler import _asks_for_own_name

        assert _asks_for_own_name(message)

    @pytest.mark.unit
    @pytest.mark.parametrize("message", [
        # negative control: first person without naming, naming without first person, neither
        "Welche Rechnungen habe ich dieses Jahr bekommen?", "Zeig mir meine offenen Tickets",
        "Erinnere mich morgen an den Müll", "Show me my calendar",
        "Wie heißt die Hauptstadt von Frankreich?", "Wer ist Carlos Ruiz?", "Rename the file",
        "Hallo", "Wie wird das Wetter morgen?", "",
    ])
    def test_other_turns(self, message):
        from api.websocket.chat_handler import _asks_for_own_name

        assert not _asks_for_own_name(message)
