"""Fixed length caps must not cut content that fits the model's context."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from utils import llm_client

pytestmark = pytest.mark.unit


@pytest.fixture
def small_context(monkeypatch):
    """A context that holds 1,500 characters of input."""
    monkeypatch.setattr(llm_client, "effective_num_ctx", lambda tier: 1000)


@pytest.fixture
def big_context(monkeypatch):
    monkeypatch.setattr(llm_client, "effective_num_ctx", lambda tier: 262144)


def _answer(text, done_reason="stop"):
    return SimpleNamespace(message=SimpleNamespace(content=text), done_reason=done_reason)


def test_fit_to_context_keeps_what_fits_and_logs_a_cut(small_context):
    assert llm_client.fit_to_context("x" * 1500, what="t") == "x" * 1500
    with patch.object(llm_client.logger, "warning") as warning:
        assert len(llm_client.fit_to_context("x" * 1501, what="t")) == 1500
    warning.assert_called_once()


@pytest.mark.parametrize("routed, expected", [(True, 262144), (False, 32768)])
def test_context_follows_the_server_that_answers(monkeypatch, routed, expected):
    monkeypatch.setattr(llm_client.settings, "llm_openai_num_ctx", 262144)
    monkeypatch.setattr(llm_client.settings, "ollama_num_ctx", 32768)
    monkeypatch.setattr(llm_client, "use_openai_for_tier", lambda tier: routed)
    assert llm_client.effective_num_ctx("chat") == expected
    assert llm_client.effective_agent_num_ctx() == expected


async def test_minutes_cover_the_end_of_a_long_meeting(big_context):
    from services.meeting_minutes import MinutesExtractor

    client = MagicMock()
    client.chat = AsyncMock(return_value=_answer('{"summary": "s", "decisions": [], "action_items": []}'))
    segments = [{"speaker": "A", "text": "wort " * 20} for _ in range(1000)]
    segments.append({"speaker": "B", "text": "BESCHLUSS AM ENDE"})
    await MinutesExtractor(client).extract(segments)
    assert "BESCHLUSS AM ENDE" in client.chat.call_args.kwargs["messages"][1]["content"]


def test_long_chat_message_keeps_its_end():
    from services.input_guard import sanitize_user_input

    assert sanitize_user_input("a" * 20_000 + " FRAGE").endswith("FRAGE")


async def test_extracted_text_is_complete_by_default(tmp_path):
    from services.document_processor import DocumentProcessor

    path = tmp_path / "lang.txt"
    path.write_text("a" * 120_000)
    processor = DocumentProcessor()
    assert len(await processor.extract_text_only(str(path))) == 120_000
    assert len(await processor.extract_text_only(str(path), max_chars=10)) == 10


async def test_paperless_gets_the_whole_text():
    from services.paperless_metadata_extractor import PaperlessMetadataExtractor

    processor = MagicMock()
    processor.extract_text_only = AsyncMock(return_value="t" * 50_000)
    extractor = PaperlessMetadataExtractor.__new__(PaperlessMetadataExtractor)
    extractor._document_processor = processor
    assert len(await extractor._extract_text("/x.pdf")) == 50_000
    assert processor.extract_text_only.call_args.kwargs.get("max_chars") is None


def test_attachments_share_the_context():
    from api.websocket.chat_handler import _share_context_chars

    assert _share_context_chars(["a" * 10, "b" * 80], 100) == ["a" * 10, "b" * 80]
    short, long = _share_context_chars(["a" * 10, "b" * 500], 100)
    assert short == "a" * 10
    assert long == "b" * 90 + "\n[... 90/500]"
    assert _share_context_chars([], 100) == []


@pytest.mark.parametrize("setting, ctx, expected", [
    (0, 262144, 8192), (0, 32768, 2048), (3000, 262144, 3000),
])
def test_agent_answer_cap_grows_with_the_context(monkeypatch, setting, ctx, expected):
    from services import agent_service

    monkeypatch.setattr(agent_service.settings, "agent_default_num_predict", setting)
    monkeypatch.setattr(agent_service, "effective_agent_num_ctx", lambda: ctx)
    assert agent_service.agent_answer_tokens() == expected
    assert agent_service._llm_options_or_default("llm_options_summary", {})["num_predict"] >= expected


def test_cut_memory_answer_keeps_complete_facts():
    from services.conversation_memory_service import ConversationMemoryService as Service

    raw = json.dumps([{"content": f"Fakt {i}", "category": "fact"} for i in range(5)])
    kept = Service._parse_extraction_response(raw[:raw.index("Fakt 4")])
    assert [k["content"] for k in kept] == [f"Fakt {i}" for i in range(4)]
    assert Service._parse_extraction_response("kein JSON") == []


def test_live_history_keeps_the_configured_number(monkeypatch):
    from api.websocket import shared

    monkeypatch.setattr(shared.settings, "agent_conv_context_messages", 30)
    state = shared.ConversationSessionState()
    for i in range(40):
        state.add_to_history("user", str(i))
    assert [m["content"] for m in state.conversation_history] == [str(i) for i in range(10, 40)]


@pytest.mark.parametrize("done_reason, expected", [("stop", "zusammen"), ("length", "eins\n\nzwei")])
async def test_cut_synthesis_falls_back_to_the_single_answers(monkeypatch, done_reason, expected):
    from services import orchestrator as module

    client = MagicMock()
    client.chat = AsyncMock(return_value=_answer("zusammen", done_reason))
    monkeypatch.setattr(module, "get_agent_client", lambda **kw: (client, None))
    monkeypatch.setattr(module, "run_hooks", AsyncMock(return_value=[]), raising=False)
    monkeypatch.setattr(module.settings, "agent_ollama_url", "http://model.invalid")
    router = MagicMock(roles={})
    orchestrator = module.QueryOrchestrator.__new__(module.QueryOrchestrator)
    orchestrator.router = router
    sub_results = [{"role": "a", "query": "q", "answer": "eins"}, {"role": "b", "query": "q", "answer": "zwei"}]
    result = await orchestrator._synthesize("frage", sub_results, MagicMock(client=client), "de")
    assert result == expected
