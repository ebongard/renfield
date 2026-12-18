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


def _session_with_user(user):
    db = MagicMock()
    db.get = AsyncMock(return_value=user)

    @asynccontextmanager
    async def factory():
        yield db

    return factory


async def _render(user, user_id, lang="de", memories=None):
    from api.websocket import chat_handler

    svc = MagicMock()
    svc.retrieve_essential = AsyncMock(return_value=[OTHER] if memories is None else memories)
    svc.retrieve = AsyncMock(return_value=[])
    with patch.object(chat_handler, "AsyncSessionLocal", _session_with_user(user)), \
         patch("services.conversation_memory_service.ConversationMemoryService", return_value=svc), \
         patch.object(chat_handler.settings, "memory_enabled", True), \
         patch("utils.hooks.run_hooks", AsyncMock(return_value=[])):
        return await chat_handler._retrieve_memory_context("Hallo", user_id, lang)


class TestRetrieveMemoryContext:
    pytestmark = pytest.mark.asyncio

    async def test_name_without_any_memory(self):
        # xidra, 2026-12-01: no memories -> no section -> "Wie heiße ich?" had no answer.
        user = SimpleNamespace(first_name="Max", last_name="Mustermann", username="maxm")
        out = await _render(user, 2, memories=[])
        assert "Der Benutzer heisst Max Mustermann." in out
        assert "ERINNERUNGEN" not in out

    @pytest.mark.parametrize("lang,heading,anchor", [
        ("de", "BENUTZER (aus dem Benutzerkonto):", "Der Benutzer heisst Max Mustermann."),
        ("en", "USER (from the user account):", "The user's name is Max Mustermann."),
    ])
    async def test_name_without_memory_is_never_bare(self, lang, heading, anchor):
        # reva#379 / #1799: a BARE name line after the last tool result turned short agent
        # summaries into long numbered lists. The anchor stays, under its own heading.
        user = SimpleNamespace(first_name="Max", last_name="Mustermann", username="maxm")
        out = await _render(user, 2, lang=lang, memories=[])
        lines = [ln for ln in out.splitlines() if ln.strip()]
        assert lines == [heading, anchor], lines
        # negative control: the shape #1707 shipped, the bare line, is what this refuses
        assert out.strip() != anchor

    async def test_nothing_without_memories_and_without_a_user(self):
        assert (await _render(None, None, memories=[])).strip() == ""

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


async def _render_with(user, *, essential, semantic, hooks, retrieve_error=None, hook_error=None):
    from api.websocket import chat_handler

    svc = MagicMock()
    svc.retrieve_essential = AsyncMock(return_value=essential, side_effect=retrieve_error)
    svc.retrieve = AsyncMock(return_value=semantic)
    with patch.object(chat_handler, "AsyncSessionLocal", _session_with_user(user)), \
         patch("services.conversation_memory_service.ConversationMemoryService", return_value=svc), \
         patch.object(chat_handler.settings, "memory_enabled", True), \
         patch("utils.hooks.run_hooks", AsyncMock(return_value=hooks, side_effect=hook_error)):
        return await chat_handler._retrieve_memory_context("Hallo", 2, "de")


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
        out = await _render_with(user, essential=[], semantic=[], hooks=["WISSENSGRAPH:\n- a", "  ", None])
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
