"""Tests for OllamaService streaming methods.

Tests chat_stream() and chat_stream_with_rag() with mocked ollama client.
"""
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import services.daypart_service as daypart
from services.ollama_service import OllamaService

# ============================================================================
# Helpers
# ============================================================================

def _make_chunk(content: str):
    """Create a mock ollama chat chunk with Pydantic-style attributes."""
    chunk = MagicMock()
    chunk.message = MagicMock()
    chunk.message.content = content
    return chunk


def _make_empty_chunk():
    """Create a chunk with no content (e.g. final chunk)."""
    chunk = MagicMock()
    chunk.message = MagicMock()
    chunk.message.content = ""
    return chunk


def _make_none_message_chunk():
    """Create a chunk with message=None."""
    chunk = MagicMock()
    chunk.message = None
    return chunk


async def _async_iter(items):
    """Helper to create an async iterable from a list."""
    for item in items:
        yield item


# ============================================================================
# chat_stream Tests
# ============================================================================

@pytest.mark.backend
class TestChatStream:
    """Tests for OllamaService.chat_stream()."""

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    @patch("services.ollama_service.llm_circuit_breaker", new_callable=AsyncMock)
    async def test_basic_streaming(self, mock_cb, mock_settings, mock_get_client):
        mock_cb.allow_request.return_value = True
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "test-model"
        mock_settings.ollama_rag_model = "test-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        chunks = [_make_chunk("Hello "), _make_chunk("world")]
        client.chat.return_value = _async_iter(chunks)
        mock_get_client.return_value = client

        service = OllamaService()
        collected = []
        async for chunk in service.chat_stream("Test message"):
            collected.append(chunk)

        assert collected == ["Hello ", "world"]
        mock_cb.record_success.assert_called_once()

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    @patch("services.ollama_service.llm_circuit_breaker", new_callable=AsyncMock)
    async def test_streaming_skips_empty_chunks(self, mock_cb, mock_settings, mock_get_client):
        mock_cb.allow_request.return_value = True
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "test-model"
        mock_settings.ollama_rag_model = "test-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        chunks = [_make_chunk("data"), _make_empty_chunk(), _make_none_message_chunk()]
        client.chat.return_value = _async_iter(chunks)
        mock_get_client.return_value = client

        service = OllamaService()
        collected = []
        async for chunk in service.chat_stream("msg"):
            collected.append(chunk)

        assert collected == ["data"]

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    @patch("services.ollama_service.llm_circuit_breaker", new_callable=AsyncMock)
    async def test_streaming_with_history(self, mock_cb, mock_settings, mock_get_client):
        mock_cb.allow_request.return_value = True
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "test-model"
        mock_settings.ollama_rag_model = "test-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        chunks = [_make_chunk("response")]
        client.chat.return_value = _async_iter(chunks)
        mock_get_client.return_value = client

        service = OllamaService()
        history = [
            {"role": "user", "content": "prev msg"},
            {"role": "assistant", "content": "prev response"},
        ]
        collected = []
        async for chunk in service.chat_stream("new msg", history=history):
            collected.append(chunk)

        assert collected == ["response"]
        # Verify messages passed to client include history
        call_kwargs = client.chat.call_args
        messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
        # system + 2 history + user = 4
        assert len(messages) == 4

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    @patch("services.ollama_service.llm_circuit_breaker", new_callable=AsyncMock)
    async def test_circuit_breaker_open(self, mock_cb, mock_settings, mock_get_client):
        mock_cb.allow_request.return_value = False
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "test-model"
        mock_settings.ollama_rag_model = "test-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"
        mock_get_client.return_value = AsyncMock()

        service = OllamaService()
        collected = []
        async for chunk in service.chat_stream("msg"):
            collected.append(chunk)

        # Should yield a single error message
        assert len(collected) == 1
        assert collected[0]  # Non-empty fallback

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    @patch("services.ollama_service.llm_circuit_breaker", new_callable=AsyncMock)
    async def test_streaming_error_handling(self, mock_cb, mock_settings, mock_get_client):
        mock_cb.allow_request.return_value = True
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "test-model"
        mock_settings.ollama_rag_model = "test-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        client.chat.side_effect = Exception("Connection failed")
        mock_get_client.return_value = client

        service = OllamaService()
        collected = []
        async for chunk in service.chat_stream("msg"):
            collected.append(chunk)

        assert len(collected) == 1
        mock_cb.record_failure.assert_called_once()

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    @patch("services.ollama_service.llm_circuit_breaker", new_callable=AsyncMock)
    async def test_streaming_with_memory_context(self, mock_cb, mock_settings, mock_get_client):
        mock_cb.allow_request.return_value = True
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "test-model"
        mock_settings.ollama_rag_model = "test-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        chunks = [_make_chunk("ok")]
        client.chat.return_value = _async_iter(chunks)
        mock_get_client.return_value = client

        service = OllamaService()
        collected = []
        async for chunk in service.chat_stream("msg", memory_context="User likes coffee"):
            collected.append(chunk)

        assert collected == ["ok"]
        # System prompt should include memory context
        call_kwargs = client.chat.call_args
        messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
        system_content = messages[0]["content"]
        assert "User likes coffee" in system_content


# ============================================================================
# chat_stream_with_rag Tests
# ============================================================================

@pytest.mark.backend
class TestChatStreamWithRag:
    """Tests for OllamaService.chat_stream_with_rag()."""

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    async def test_rag_streaming(self, mock_settings, mock_get_client):
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "chat-model"
        mock_settings.ollama_rag_model = "rag-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        chunks = [_make_chunk("Based on "), _make_chunk("the docs")]
        client.chat.return_value = _async_iter(chunks)
        mock_get_client.return_value = client

        service = OllamaService()
        collected = []
        async for chunk in service.chat_stream_with_rag("What is X?", rag_context="X is a thing"):
            collected.append(chunk)

        assert collected == ["Based on ", "the docs"]
        # Should use rag_model when context is provided
        call_kwargs = client.chat.call_args
        model_used = call_kwargs.kwargs.get("model") or call_kwargs[1].get("model")
        assert model_used == "rag-model"

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    async def test_rag_streaming_no_context_uses_chat_model(self, mock_settings, mock_get_client):
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "chat-model"
        mock_settings.ollama_rag_model = "rag-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        chunks = [_make_chunk("plain")]
        client.chat.return_value = _async_iter(chunks)
        mock_get_client.return_value = client

        service = OllamaService()
        collected = []
        async for chunk in service.chat_stream_with_rag("What?", rag_context=None):
            collected.append(chunk)

        assert collected == ["plain"]
        call_kwargs = client.chat.call_args
        model_used = call_kwargs.kwargs.get("model") or call_kwargs[1].get("model")
        assert model_used == "chat-model"

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    async def test_rag_streaming_includes_context_in_prompt(self, mock_settings, mock_get_client):
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "chat-model"
        mock_settings.ollama_rag_model = "rag-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        chunks = [_make_chunk("answer")]
        client.chat.return_value = _async_iter(chunks)
        mock_get_client.return_value = client

        service = OllamaService()
        async for _ in service.chat_stream_with_rag("Q?", rag_context="The document says XYZ"):
            pass

        call_kwargs = client.chat.call_args
        messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
        system_content = messages[0]["content"]
        assert "The document says XYZ" in system_content

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    async def test_rag_streaming_with_history(self, mock_settings, mock_get_client):
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "chat-model"
        mock_settings.ollama_rag_model = "rag-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        chunks = [_make_chunk("ok")]
        client.chat.return_value = _async_iter(chunks)
        mock_get_client.return_value = client

        service = OllamaService()
        history = [{"role": "user", "content": "prev"}]
        async for _ in service.chat_stream_with_rag("Q?", rag_context="ctx", history=history):
            pass

        call_kwargs = client.chat.call_args
        messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
        # system + 1 history + user = 3
        assert len(messages) == 3

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    async def test_rag_streaming_error_yields_fallback(self, mock_settings, mock_get_client):
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "chat-model"
        mock_settings.ollama_rag_model = "rag-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        client.chat.side_effect = Exception("LLM down")
        mock_get_client.return_value = client

        service = OllamaService()
        collected = []
        async for chunk in service.chat_stream_with_rag("Q?", rag_context="ctx"):
            collected.append(chunk)

        assert len(collected) == 1
        # Should contain error info

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    async def test_rag_streaming_with_memory_context(self, mock_settings, mock_get_client):
        mock_settings.ollama_model = "test-model"
        mock_settings.ollama_chat_model = "chat-model"
        mock_settings.ollama_rag_model = "rag-model"
        mock_settings.ollama_embed_model = "test-embed"
        mock_settings.ollama_intent_model = "test-model"
        mock_settings.ollama_num_ctx = 4096
        mock_settings.default_language = "de"

        client = AsyncMock()
        chunks = [_make_chunk("ok")]
        client.chat.return_value = _async_iter(chunks)
        mock_get_client.return_value = client

        service = OllamaService()
        async for _ in service.chat_stream_with_rag(
            "Q?", rag_context="doc ctx", memory_context="User prefers German"
        ):
            pass

        call_kwargs = client.chat.call_args
        messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
        system_content = messages[0]["content"]
        assert "User prefers German" in system_content
        assert "doc ctx" in system_content


# ============================================================================
# The current date/time on the plain reply paths (2026-12-21)
# ============================================================================
#
# A reopened conversation answered "Wie spät ist es?" with yesterday's answer
# from its own history, word for word. The time line stood at the TOP of the
# system prompt, and the replayed history between it and the question won.
# It now rides on the current user turn, behind the history (the agent prompt
# puts {time_context} after {conv_context} for the same reason).

_STALE_HISTORY = [
    {"role": "user", "content": "Wie spät ist es?"},
    {"role": "assistant", "content": "Es ist Samstag, der 20. Dezember, 11:01 Uhr."},
]


def _clock(hour: int, minute: int, tz: str = "Europe/Berlin") -> str:
    """The real time line for a frozen UTC instant on 2026-12-21."""
    with patch.object(daypart.settings, "daypart_timezone", tz):
        return daypart.build_time_context("de", _now=datetime(2026, 12, 21, hour, minute, tzinfo=UTC))


def _service(mock_settings, mock_get_client):
    mock_settings.ollama_model = "test-model"
    mock_settings.ollama_chat_model = "chat-model"
    mock_settings.ollama_rag_model = "rag-model"
    mock_settings.ollama_embed_model = "test-embed"
    mock_settings.ollama_intent_model = "test-model"
    mock_settings.ollama_num_ctx = 4096
    mock_settings.default_language = "de"
    client = AsyncMock()
    client.chat.side_effect = lambda **_kw: _async_iter([_make_chunk("ok")])
    mock_get_client.return_value = client
    return OllamaService(), client


def _sent(client, call: int = -1) -> list[dict]:
    return client.chat.call_args_list[call].kwargs["messages"]


@pytest.mark.backend
class TestCurrentTimeOnReplyPaths:

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    @patch("services.ollama_service.llm_circuit_breaker", new_callable=AsyncMock)
    async def test_conversation_turn_carries_the_clock_behind_the_history(
        self, mock_cb, mock_settings, mock_get_client,
    ):
        mock_cb.allow_request.return_value = True
        service, client = _service(mock_settings, mock_get_client)
        history = [dict(m) for m in _STALE_HISTORY]

        async for _ in service.chat_stream(
            "Wie spät ist es?", history=history, time_context=_clock(19, 48),
        ):
            pass

        messages = _sent(client)
        current = messages[-1]
        assert current["role"] == "user"
        assert current["content"].startswith("Wie spät ist es?")
        # 19:48 UTC is 20:48 in Europe/Berlin.
        assert "2026-12-21" in current["content"] and "20:48" in current["content"]
        assert "veraltet" in current["content"], "the line declares earlier times stale"
        # Behind the history, nowhere before it.
        assert all("ZEITKONTEXT" not in m["content"] for m in messages[:-1])
        assert history == _STALE_HISTORY, "the caller's history is never touched"

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    @patch("services.ollama_service.llm_circuit_breaker", new_callable=AsyncMock)
    async def test_each_turn_sends_its_own_clock(self, mock_cb, mock_settings, mock_get_client):
        mock_cb.allow_request.return_value = True
        service, client = _service(mock_settings, mock_get_client)
        history: list[dict] = []

        async for _ in service.chat_stream("Wie spät ist es?", history=history, time_context=_clock(10, 1)):
            pass
        # What the handler appends to the history is the BARE message.
        history += [{"role": "user", "content": "Wie spät ist es?"},
                    {"role": "assistant", "content": "Es ist 11:01 Uhr."}]
        async for _ in service.chat_stream("Wie spät ist es?", history=history, time_context=_clock(19, 48)):
            pass

        first, second = _sent(client, 0), _sent(client, 1)
        assert "11:01" in first[-1]["content"]
        assert "20:48" in second[-1]["content"]
        assert "11:01" not in second[-1]["content"], "no clock carried over from turn 1"
        assert sum("ZEITKONTEXT" in m["content"] for m in second) == 1

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    async def test_rag_turn_carries_the_clock_behind_the_history(self, mock_settings, mock_get_client):
        service, client = _service(mock_settings, mock_get_client)

        async for _ in service.chat_stream_with_rag(
            "Wie spät ist es?", rag_context="doc ctx",
            history=[dict(m) for m in _STALE_HISTORY], time_context=_clock(19, 48),
        ):
            pass

        messages = _sent(client)
        assert "20:48" in messages[-1]["content"]
        assert "doc ctx" in messages[0]["content"]
        assert all("ZEITKONTEXT" not in m["content"] for m in messages[:-1])

    @patch("services.ollama_service.get_default_client")
    @patch("services.ollama_service.settings")
    @patch("services.ollama_service.llm_circuit_breaker", new_callable=AsyncMock)
    async def test_without_a_clock_the_message_goes_out_bare(self, mock_cb, mock_settings, mock_get_client):
        mock_cb.allow_request.return_value = True
        service, client = _service(mock_settings, mock_get_client)
        async for _ in service.chat_stream("Hallo", time_context=""):
            pass
        assert _sent(client)[-1] == {"role": "user", "content": "Hallo"}
