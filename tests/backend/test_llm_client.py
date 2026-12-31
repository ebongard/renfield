"""
Tests for utils/llm_client.py — LLM Client Protocol + Factory.

Tests:
- Protocol structural typing (positive + negative)
- Factory: client creation, URL-based caching, cache clearing
- Agent client: URL priority resolution (role → fallback → default)
"""
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Stub 'ollama' / 'openai' only if genuinely absent. create_llm_client()
# does `import ollama` and OpenAICompatibleClient instantiates
# openai.AsyncOpenAI — but in the real test container both ARE installed,
# and unconditionally stubbing them poisons every later test that imports
# them. Stub-if-missing keeps this file runnable standalone too.
if "ollama" not in sys.modules:
    try:
        import ollama  # noqa: F401
    except Exception:
        _ollama_stub = MagicMock()
        _ollama_stub.AsyncClient = MagicMock()
        sys.modules["ollama"] = _ollama_stub

if "openai" not in sys.modules:
    try:
        import openai  # noqa: F401
    except Exception:
        _openai_stub = MagicMock()
        _openai_stub.AsyncOpenAI = MagicMock()
        sys.modules["openai"] = _openai_stub

from utils.llm_client import (
    LLMClient,
    OpenAICompatibleClient,
    _CountingEmbedClient,
    clear_client_cache,
    create_llm_client,
    effective_agent_num_ctx,
    extract_response_content,
    get_agent_client,
    get_classification_chat_kwargs,
    get_default_client,
    get_embed_client,
    get_intent_client,
    get_openai_compat_client,
    get_openai_compat_embed_client,
    get_vision_client,
    is_thinking_model,
    use_openai_for_tier,
)


@pytest.fixture(autouse=True)
def _clean_cache():
    """Ensure a clean client cache for every test."""
    clear_client_cache()
    yield
    clear_client_cache()


# ============================================================================
# Protocol Tests
# ============================================================================

class TestLLMClientProtocol:
    """Tests for the LLMClient runtime-checkable protocol."""

    @pytest.mark.unit
    def test_mock_with_chat_and_embeddings_satisfies_protocol(self):
        """An object with chat() and embeddings() async methods satisfies LLMClient."""
        mock = MagicMock()
        mock.chat = AsyncMock()
        mock.embeddings = AsyncMock()
        assert isinstance(mock, LLMClient)

    @pytest.mark.unit
    def test_object_without_methods_does_not_satisfy_protocol(self):
        """A plain object without chat/embeddings does NOT satisfy LLMClient."""
        assert not isinstance(object(), LLMClient)

    @pytest.mark.unit
    def test_object_with_only_chat_does_not_satisfy_protocol(self):
        """An object with only chat() is not enough."""
        mock = MagicMock(spec=["chat"])
        mock.chat = AsyncMock()
        assert not isinstance(mock, LLMClient)


# ============================================================================
# Factory Tests
# ============================================================================

class TestCreateLLMClient:
    """Tests for create_llm_client() factory function."""

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    def test_creates_client_for_url(self, mock_cls):
        """create_llm_client creates an ollama.AsyncClient with the given host."""
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        result = create_llm_client("http://localhost:11434")

        # Client is created with host + explicit httpx.Timeout kwargs
        _args, kwargs = mock_cls.call_args
        assert kwargs.get("host") == "http://localhost:11434"
        assert "timeout" in kwargs
        assert result is sentinel

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    def test_caches_by_url(self, mock_cls):
        """Same URL returns the same client instance (cached)."""
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        first = create_llm_client("http://host:11434")
        second = create_llm_client("http://host:11434")

        assert first is second
        assert mock_cls.call_count == 1

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    def test_normalizes_trailing_slash(self, mock_cls):
        """URLs with/without trailing slash map to the same cache entry."""
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        first = create_llm_client("http://host:11434/")
        second = create_llm_client("http://host:11434")

        assert first is second
        assert mock_cls.call_count == 1

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    def test_different_urls_get_different_clients(self, mock_cls):
        """Different URLs create separate client instances."""
        mock_cls.side_effect = [MagicMock(), MagicMock()]

        a = create_llm_client("http://host-a:11434")
        b = create_llm_client("http://host-b:11434")

        assert a is not b
        assert mock_cls.call_count == 2


class TestClearClientCache:
    """Tests for clear_client_cache()."""

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    def test_clear_cache_forces_new_client(self, mock_cls):
        """After clearing the cache, the same URL creates a new client."""
        mock_cls.side_effect = [MagicMock(), MagicMock()]

        first = create_llm_client("http://host:11434")
        clear_client_cache()
        second = create_llm_client("http://host:11434")

        assert first is not second
        assert mock_cls.call_count == 2


# ============================================================================
# get_default_client Tests
# ============================================================================

class TestGetDefaultClient:
    """Tests for get_default_client()."""

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_uses_settings_ollama_url(self, mock_settings, mock_cls):
        """get_default_client() creates a client for settings.ollama_url."""
        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_url = "http://my-ollama:11434"
        mock_settings.ollama_fallback_url = ""  # no fallback
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        result = get_default_client()

        _args, kwargs = mock_cls.call_args
        assert kwargs.get("host") == "http://my-ollama:11434"
        assert result is sentinel

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_returns_fallback_wrapper_when_fallback_url_configured(self, mock_settings, mock_cls):
        """When OLLAMA_FALLBACK_URL is set, get_default_client returns a _FallbackLLMClient."""
        from utils.llm_client import _FallbackLLMClient

        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_url = "http://cuda.local:11434"
        mock_settings.ollama_fallback_url = "http://host.docker.internal:11434"
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        mock_cls.return_value = MagicMock()

        result = get_default_client()

        assert isinstance(result, _FallbackLLMClient)
        # Two clients created: primary + fallback
        assert mock_cls.call_count == 2
        hosts = [call.kwargs["host"] for call in mock_cls.call_args_list]
        assert "http://cuda.local:11434" in hosts
        assert "http://host.docker.internal:11434" in hosts

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_no_fallback_wrapper_when_same_url(self, mock_settings, mock_cls):
        """No _FallbackLLMClient when fallback URL equals primary URL."""
        from utils.llm_client import _FallbackLLMClient

        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_url = "http://cuda.local:11434"
        mock_settings.ollama_fallback_url = "http://cuda.local:11434"
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        mock_cls.return_value = MagicMock()

        result = get_default_client()

        assert not isinstance(result, _FallbackLLMClient)


# ============================================================================
# get_embed_client Tests
# ============================================================================

class TestGetEmbedClient:
    """Tests for get_embed_client() — separate embedding Ollama instance."""

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_uses_embed_url_when_configured(self, mock_settings, mock_cls):
        """get_embed_client() creates a client for settings.ollama_embed_url."""
        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_embed_url = "http://embed-host:11434"
        mock_settings.ollama_fallback_url = ""
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        result = get_embed_client()

        _args, kwargs = mock_cls.call_args
        assert kwargs.get("host") == "http://embed-host:11434"
        assert result.inner is sentinel

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_falls_back_to_default_when_no_embed_url(self, mock_settings, mock_cls):
        """get_embed_client() uses default client when ollama_embed_url is None."""
        mock_settings.ollama_embed_url = None
        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_url = "http://default:11434"
        mock_settings.ollama_fallback_url = ""
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        result = get_embed_client()

        _args, kwargs = mock_cls.call_args
        assert kwargs.get("host") == "http://default:11434"
        assert result.inner is sentinel

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_embed_client_gets_fallback_wrapper(self, mock_settings, mock_cls):
        """When OLLAMA_FALLBACK_URL is set, embed client also gets fallback wrapper."""
        from utils.llm_client import _FallbackLLMClient

        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_embed_url = "http://embed-host:11434"
        mock_settings.ollama_fallback_url = "http://fallback:11434"
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        mock_cls.return_value = MagicMock()

        result = get_embed_client()

        assert isinstance(result.inner, _FallbackLLMClient)

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_empty_string_embed_url_uses_default(self, mock_settings, mock_cls):
        """Empty string ollama_embed_url falls through to default."""
        mock_settings.ollama_embed_url = ""
        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_url = "http://default:11434"
        mock_settings.ollama_fallback_url = ""
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        _result = get_embed_client()

        _args, kwargs = mock_cls.call_args
        assert kwargs.get("host") == "http://default:11434"


# ============================================================================
# get_agent_client Tests
# ============================================================================

class TestGetAgentClient:
    """Tests for get_agent_client() URL resolution."""

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_role_url_has_highest_priority(self, mock_settings, mock_cls):
        """role_url wins over fallback_url and default."""
        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_url = "http://default:11434"
        mock_settings.ollama_fallback_url = ""  # no fallback
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        client, resolved = get_agent_client(
            role_url="http://role:11434",
            fallback_url="http://fallback:11434",
        )

        assert resolved == "http://role:11434"
        assert client is sentinel

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_fallback_url_used_when_no_role_url(self, mock_settings, mock_cls):
        """fallback_url is used when role_url is None."""
        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_url = "http://default:11434"
        mock_settings.ollama_fallback_url = ""  # no fallback
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        client, resolved = get_agent_client(
            role_url=None,
            fallback_url="http://fallback:11434",
        )

        assert resolved == "http://fallback:11434"
        assert client is sentinel

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_default_url_used_when_no_overrides(self, mock_settings, mock_cls):
        """settings.ollama_url is used when both role_url and fallback_url are None."""
        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_url = "http://default:11434"
        mock_settings.ollama_fallback_url = ""  # no fallback
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        client, resolved = get_agent_client(role_url=None, fallback_url=None)

        assert resolved == "http://default:11434"
        assert client is sentinel

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_empty_string_fallback_treated_as_falsy(self, mock_settings, mock_cls):
        """Empty string fallback_url falls through to default."""
        mock_settings.llm_openai_base_url = None
        mock_settings.llm_openai_embed_base_url = None
        mock_settings.ollama_url = "http://default:11434"
        mock_settings.ollama_fallback_url = ""  # no fallback
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        client, resolved = get_agent_client(role_url=None, fallback_url="")

        assert resolved == "http://default:11434"
        assert client is sentinel


# ============================================================================
# Fallback Client Tests
# ============================================================================


class TestFallbackLLMClient:
    """Tests for _FallbackLLMClient transparent retry behavior."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_uses_primary_on_success(self):
        """chat() returns primary result when primary succeeds."""
        from utils.llm_client import _FallbackLLMClient

        primary = AsyncMock()
        fallback = AsyncMock()
        primary.chat.return_value = "primary_result"

        client = _FallbackLLMClient(primary, fallback, "http://fallback:11434")
        result = await client.chat(model="test", messages=[])

        assert result == "primary_result"
        fallback.chat.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_retries_fallback_on_connect_error(self):
        """chat() retries on fallback when primary raises ConnectError."""
        import httpx

        from utils.llm_client import _FallbackLLMClient

        primary = AsyncMock()
        fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "fallback_result"

        client = _FallbackLLMClient(primary, fallback, "http://fallback:11434")
        result = await client.chat(model="test", messages=[])

        assert result == "fallback_result"
        fallback.chat.assert_called_once()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_retries_fallback_on_connect_timeout(self):
        """chat() retries on fallback when primary raises ConnectTimeout."""
        import httpx

        from utils.llm_client import _FallbackLLMClient

        primary = AsyncMock()
        fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectTimeout("timed out")
        fallback.chat.return_value = "fallback_after_timeout"

        client = _FallbackLLMClient(primary, fallback, "http://fallback:11434")
        result = await client.chat(model="test", messages=[])

        assert result == "fallback_after_timeout"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_embeddings_also_falls_back(self):
        """embeddings() also uses fallback on connect error."""
        import httpx

        from utils.llm_client import _FallbackLLMClient

        primary = AsyncMock()
        fallback = AsyncMock()
        primary.embeddings.side_effect = httpx.ConnectError("refused")
        fallback.embeddings.return_value = "embed_result"

        client = _FallbackLLMClient(primary, fallback, "http://fallback:11434")
        result = await client.embeddings(model="test", prompt="hello")

        assert result == "embed_result"


# ============================================================================
# Thinking Model Detection Tests (Option C)
# ============================================================================

class TestIsThinkingModel:
    """Tests for is_thinking_model() detection."""

    @pytest.mark.unit
    def test_qwen3_base_is_thinking(self):
        """qwen3 without version tag is a thinking model."""
        assert is_thinking_model("qwen3") is True

    @pytest.mark.unit
    def test_qwen3_with_version_is_thinking(self):
        """qwen3:14b with version tag is a thinking model."""
        assert is_thinking_model("qwen3:14b") is True

    @pytest.mark.unit
    def test_qwen3_case_insensitive(self):
        """Detection is case-insensitive."""
        assert is_thinking_model("Qwen3:8b") is True
        assert is_thinking_model("QWEN3:latest") is True

    @pytest.mark.unit
    def test_qwq_is_thinking(self):
        """qwq model is a thinking model."""
        assert is_thinking_model("qwq:32b") is True

    @pytest.mark.unit
    def test_deepseek_r1_is_thinking(self):
        """deepseek-r1 is a thinking model."""
        assert is_thinking_model("deepseek-r1:latest") is True

    @pytest.mark.unit
    def test_deepseek_r1_distill_is_thinking(self):
        """deepseek-r1-distill variants are thinking models."""
        assert is_thinking_model("deepseek-r1-distill-qwen:14b") is True
        assert is_thinking_model("deepseek-r1-distill-llama:8b") is True

    @pytest.mark.unit
    def test_marco_o1_is_thinking(self):
        """marco-o1 is a thinking model."""
        assert is_thinking_model("marco-o1:7b") is True

    @pytest.mark.unit
    def test_llama_is_not_thinking(self):
        """llama models are not thinking models."""
        assert is_thinking_model("llama3.2:3b") is False
        assert is_thinking_model("llama3.1:8b") is False

    @pytest.mark.unit
    def test_mistral_is_not_thinking(self):
        """mistral is not a thinking model."""
        assert is_thinking_model("mistral:7b") is False

    @pytest.mark.unit
    def test_nomic_embed_is_not_thinking(self):
        """Embedding models are not thinking models."""
        assert is_thinking_model("nomic-embed-text") is False


# ============================================================================
# Classification Chat Kwargs Tests (Option A)
# ============================================================================

class TestGetClassificationChatKwargs:
    """Tests for get_classification_chat_kwargs() helper."""

    @pytest.mark.unit
    def test_thinking_model_gets_think_false(self):
        """Thinking models get think=False."""
        kwargs = get_classification_chat_kwargs("qwen3:14b")
        assert kwargs == {"think": False}

    @pytest.mark.unit
    def test_non_thinking_model_gets_empty_kwargs(self):
        """Non-thinking models get empty kwargs."""
        kwargs = get_classification_chat_kwargs("llama3.2:3b")
        assert kwargs == {}

    @pytest.mark.unit
    def test_deepseek_r1_gets_think_false(self):
        """DeepSeek R1 gets think=False."""
        kwargs = get_classification_chat_kwargs("deepseek-r1:70b")
        assert kwargs == {"think": False}


# ============================================================================
# Response Content Extraction Tests (Option B)
# ============================================================================

class TestExtractResponseContent:
    """Tests for extract_response_content() failsafe."""

    @pytest.mark.unit
    def test_extracts_normal_content(self):
        """Normal response content is extracted."""
        response = MagicMock()
        response.message.content = "Hello, world!"
        assert extract_response_content(response) == "Hello, world!"

    @pytest.mark.unit
    def test_handles_empty_content(self):
        """Empty content returns empty string."""
        response = MagicMock()
        response.message.content = ""
        response.message.thinking = None
        assert extract_response_content(response) == ""

    @pytest.mark.unit
    def test_handles_none_content(self):
        """None content returns empty string."""
        response = MagicMock()
        response.message.content = None
        response.message.thinking = None
        assert extract_response_content(response) == ""

    @pytest.mark.unit
    def test_logs_warning_for_empty_content_with_thinking(self):
        """Warning is logged when content is empty but thinking is present."""
        response = MagicMock()
        response.message.content = ""
        response.message.thinking = "I am reasoning about this..."

        # Should return empty string (not use thinking as content)
        result = extract_response_content(response)
        assert result == ""

    @pytest.mark.unit
    def test_does_not_use_thinking_as_content(self):
        """Thinking content is NOT used as the response."""
        response = MagicMock()
        response.message.content = ""
        response.message.thinking = "Secret reasoning"

        result = extract_response_content(response)
        assert result == ""
        assert "Secret reasoning" not in result


# ============================================================================
# OpenAICompatibleClient — adapter against an OpenAI-shaped REST endpoint
# (llama-server, vLLM, …) that surfaces Ollama-shaped response objects so
# call-sites that read `.message.content` / `.message.tool_calls` /
# `.message.thinking` keep working unchanged.
# ============================================================================


def _stub_openai_choice(content="", tool_calls=None, reasoning_content=None, finish_reason="stop"):
    """Build a non-stream openai.ChatCompletion-shaped fake."""
    msg = SimpleNamespace(
        content=content,
        tool_calls=tool_calls,
        reasoning_content=reasoning_content,
        role="assistant",
    )
    return SimpleNamespace(message=msg, finish_reason=finish_reason, index=0)


def _stub_openai_response(content="", tool_calls=None, reasoning_content=None, finish_reason="stop"):
    """Top-level non-stream openai response with a single choice."""
    choice = _stub_openai_choice(content, tool_calls, reasoning_content, finish_reason)
    return SimpleNamespace(choices=[choice], usage=None, model="qwen3.6")


async def _async_iter(items):
    """Helper: turn a list into an async iterator (mocks an openai stream)."""
    for item in items:
        yield item


def _make_openai_compat(monkeypatch, *, stub_factory=None) -> OpenAICompatibleClient:
    """Construct an OpenAICompatibleClient with `openai.AsyncOpenAI` patched
    to a controllable fake. Returns the adapter; the underlying fake is
    accessible via adapter._client."""
    fake_client = MagicMock()
    fake_client.chat = MagicMock()
    fake_client.chat.completions = MagicMock()
    fake_client.chat.completions.create = AsyncMock()
    fake_client.embeddings = MagicMock()
    fake_client.embeddings.create = AsyncMock()
    fake_client.models = MagicMock()
    fake_client.models.list = AsyncMock()

    if stub_factory:
        stub_factory(fake_client)

    fake_async_openai = MagicMock(return_value=fake_client)
    monkeypatch.setattr("openai.AsyncOpenAI", fake_async_openai)

    adapter = OpenAICompatibleClient(
        base_url="http://llama:8080/v1",
        api_key="test-key",
        default_model="qwen3.6",
    )
    return adapter


class TestOpenAICompatibleClientChat:
    """Non-streaming chat() call shape."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_returns_ollama_shaped_response(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response(
            content="Hi there"
        )

        response = await adapter.chat(
            model="qwen3.6",
            messages=[{"role": "user", "content": "hi"}],
        )

        assert response.message.content == "Hi there"
        assert response.message.role == "assistant"
        assert response.message.tool_calls is None
        assert response.message.thinking is None
        assert response.model == "qwen3.6"
        assert response.done is True

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_passes_through_tool_calls(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        tc = SimpleNamespace(
            function=SimpleNamespace(name="home_assistant_query", arguments='{"area":"wohnzimmer"}'),
            id="call_1",
            type="function",
        )
        adapter._client.chat.completions.create.return_value = _stub_openai_response(
            content="", tool_calls=[tc]
        )

        response = await adapter.chat(
            messages=[{"role": "user", "content": "Welche Lampen?"}],
        )

        assert response.message.content == ""
        assert response.message.tool_calls is not None
        assert response.message.tool_calls[0].function.name == "home_assistant_query"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_reasoning_content_surfaces_as_thinking(self, monkeypatch):
        """When llama-server returns reasoning_content (thinking models), the
        adapter exposes it as response.message.thinking — same field name as
        ollama-python uses, so extract_response_content() works unchanged."""
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response(
            content="", reasoning_content="Step 1, step 2…"
        )

        response = await adapter.chat(messages=[{"role": "user", "content": "?"}])
        assert response.message.thinking == "Step 1, step 2…"
        assert response.message.content == ""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_default_model_used_when_caller_omits(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response()

        await adapter.chat(messages=[{"role": "user", "content": "x"}])

        kwargs = adapter._client.chat.completions.create.call_args.kwargs
        assert kwargs["model"] == "qwen3.6"  # default_model from constructor

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_translates_images_on_user_message(self, monkeypatch):
        """SUPERSEDES `test_strips_images_from_user_message` (renfield#1206).

        The old expectation — strip `images` silently — was written when the
        agent llama-server was text-only. It is now multimodal (`--mmproj`) and
        serves the vision tier, so stripping would send "transcribe this image"
        with no image attached; the model can only refuse, and nothing upstream
        shows why. The adapter translates into typed OpenAI content parts
        instead. The Ollama-only `images` key must still not reach the request.
        """
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response()

        await adapter.chat(
            messages=[
                {"role": "user", "content": "describe", "images": ["iVBORw0KGgoAAAA"]},
            ],
        )

        sent = adapter._client.chat.completions.create.call_args.kwargs["messages"]
        assert "images" not in sent[0]
        assert sent[0]["role"] == "user"
        parts = sent[0]["content"]
        assert parts[0] == {"type": "text", "text": "describe"}
        assert parts[1]["type"] == "image_url"
        assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")


class TestOpenAICompatibleClientStreaming:
    """Streaming chat() returns Ollama-shaped chunks via async generator."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_stream_yields_ollama_shaped_chunks(self, monkeypatch):
        chunk1 = SimpleNamespace(
            choices=[SimpleNamespace(
                delta=SimpleNamespace(content="Hello", tool_calls=None),
                finish_reason=None,
                index=0,
            )]
        )
        chunk2 = SimpleNamespace(
            choices=[SimpleNamespace(
                delta=SimpleNamespace(content=" world", tool_calls=None),
                finish_reason="stop",
                index=0,
            )]
        )

        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _async_iter([chunk1, chunk2])

        # Mirrors the production call pattern used in services/ollama_service.py:
        # `async for chunk in await client.chat(stream=True)`.
        gen = await adapter.chat(messages=[{"role": "user", "content": "x"}], stream=True)
        chunks = []
        async for c in gen:
            chunks.append(c)

        assert [c.message.content for c in chunks] == ["Hello", " world"]
        assert all(c.message.role == "assistant" for c in chunks)

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_stream_skips_chunks_with_no_choices(self, monkeypatch):
        empty = SimpleNamespace(choices=[])
        good = SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content="ok", tool_calls=None),
            finish_reason="stop", index=0,
        )])
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _async_iter([empty, good])

        gen = await adapter.chat(messages=[{"role": "user", "content": "x"}], stream=True)
        chunks = [c async for c in gen]
        assert len(chunks) == 1
        assert chunks[0].message.content == "ok"


class TestOpenAICompatibleClientOptionsMapping:
    """Ollama `options` dict + kwargs are translated to OpenAI parameters."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_ollama_options_translate_to_openai(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response()

        await adapter.chat(
            messages=[{"role": "user", "content": "x"}],
            options={
                "temperature": 0.6,
                "top_p": 0.95,
                "num_predict": 64,
                "seed": 42,
                "stop": ["</done>"],
                "mirostat": 1,  # ollama-only — should be silently dropped
            },
        )

        kwargs = adapter._client.chat.completions.create.call_args.kwargs
        assert kwargs["temperature"] == 0.6
        assert kwargs["top_p"] == 0.95
        assert kwargs["max_tokens"] == 64
        assert kwargs["seed"] == 42
        assert kwargs["stop"] == ["</done>"]
        assert "mirostat" not in kwargs

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_format_json_translates_to_response_format(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response()

        await adapter.chat(
            messages=[{"role": "user", "content": "x"}],
            format="json",
        )

        kwargs = adapter._client.chat.completions.create.call_args.kwargs
        assert kwargs["response_format"] == {"type": "json_object"}

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_think_false_disables_thinking_via_chat_template_kwargs(self, monkeypatch):
        """`think=False` (the Ollama-side flag) translates to llama-server's
        chat-template extension. Without this, Qwen3 models leave content
        empty and put the JSON answer in reasoning_content — the silent
        memory-extraction bug from the migration."""
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response()

        await adapter.chat(
            messages=[{"role": "user", "content": "x"}],
            think=False,
        )

        kwargs = adapter._client.chat.completions.create.call_args.kwargs
        assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_think_omitted_does_not_send_extra_body(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response()

        await adapter.chat(messages=[{"role": "user", "content": "x"}])

        kwargs = adapter._client.chat.completions.create.call_args.kwargs
        # Either absent, or explicitly None — both are fine; what matters is
        # we don't pin enable_thinking to False when the caller didn't ask.
        assert kwargs.get("extra_body") is None

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_tools_pass_through(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response()
        tool_schema = {"type": "function", "function": {"name": "x", "parameters": {}}}

        await adapter.chat(
            messages=[{"role": "user", "content": "x"}],
            tools=[tool_schema],
            tool_choice="auto",
        )

        kwargs = adapter._client.chat.completions.create.call_args.kwargs
        assert kwargs["tools"] == [tool_schema]
        assert kwargs["tool_choice"] == "auto"


class TestResponseSchemaHasAnObjectRoot:
    """Not every OpenAI-compatible server takes a response schema with a union
    or an array at its root (Basalt 0.12.0 answers 400, measured 2026-12-30).
    For a server declared that way the client sends an object root and hands
    the caller the reply in the shape the caller's schema asked for."""

    _STEP = {"anyOf": [
        {"type": "object", "properties": {"action": {"const": "final_answer"}}, "required": ["action"]},
        {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]},
    ]}
    _AREAS = {"type": "array", "items": {"type": "string", "enum": ["smart_home", "media"]}, "maxItems": 2}

    @pytest.fixture(autouse=True)
    def _server_needs_an_object_root(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_schema_object_root", True)

    async def _sent_schema(self, monkeypatch, fmt, reply="{}"):
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response(content=reply)
        response = await adapter.chat(messages=[{"role": "user", "content": "x"}], format=fmt)
        sent = adapter._client.chat.completions.create.call_args.kwargs["response_format"]
        return sent["json_schema"]["schema"], response.message.content

    @pytest.mark.unit
    @pytest.mark.asyncio
    @pytest.mark.parametrize("fmt", [_STEP, _AREAS])
    async def test_without_the_setting_the_schema_goes_out_as_the_caller_built_it(self, monkeypatch, fmt):
        """llama-server takes any root, and the wrapped form is not neutral
        there: it moved a model's choice in the catalog."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_schema_object_root", False)

        sent, content = await self._sent_schema(monkeypatch, fmt, reply='["media"]')

        assert sent == fmt
        assert content == '["media"]'

    @pytest.mark.unit
    def test_the_setting_is_off_unless_an_operator_sets_it(self):
        from utils.config import Settings

        assert Settings.model_fields["llm_openai_schema_object_root"].default is False

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_an_object_schema_goes_out_and_comes_back_untouched(self, monkeypatch):
        fmt = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}

        sent, content = await self._sent_schema(monkeypatch, fmt, reply='{"value": "x"}')

        assert sent == fmt
        assert content == '{"value": "x"}'  # a caller's own key named like the wrapper stays

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_a_union_of_objects_only_gets_its_type_named(self, monkeypatch):
        sent, content = await self._sent_schema(monkeypatch, self._STEP, reply='{"action": "final_answer"}')

        assert sent == {"type": "object", **self._STEP}
        assert content == '{"action": "final_answer"}'

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_an_array_is_sent_inside_an_object_and_handed_back_as_the_array(self, monkeypatch):
        sent, content = await self._sent_schema(monkeypatch, self._AREAS, reply='{"value": ["media", "Küche"]}')

        assert sent["type"] == "object" and sent["required"] == ["value"]
        assert sent["properties"] == {"value": self._AREAS}
        assert sent["additionalProperties"] is False
        assert json.loads(content) == ["media", "Küche"] and "Küche" in content

    @pytest.mark.unit
    @pytest.mark.asyncio
    @pytest.mark.parametrize("reply", ['{"value": ["media"', "", '["media"]', '{"value": [], "more": 1}'])
    async def test_a_reply_that_is_not_the_wrapper_reaches_the_caller_as_it_came(self, monkeypatch, reply):
        """Cut short, empty, or from a server that ignored the schema: the
        caller's parser decides, nothing is guessed here."""
        _sent, content = await self._sent_schema(monkeypatch, self._AREAS, reply=reply)

        assert content == reply

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_a_wrapped_schema_cannot_be_streamed(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)

        with pytest.raises(ValueError, match="cannot be streamed"):
            await adapter.chat(messages=[{"role": "user", "content": "x"}], format=self._AREAS, stream=True)
        adapter._client.chat.completions.create.assert_not_called()

    @pytest.mark.unit
    def test_the_schemas_the_agent_sends_all_arrive_with_an_object_root(self):
        from services.agent_service import (
            _build_agent_step_schema,
            _build_area_schema,
            _build_preselect_schema,
        )
        from utils.llm_client import _object_rooted

        for schema in (
            _build_agent_step_schema(["a.b"], 3),
            _build_agent_step_schema([], 3),
            _build_preselect_schema(["a.b"]),
            _build_area_schema(["smart_home", "none"]),
        ):
            assert _object_rooted(schema)[0]["type"] == "object"

    @pytest.mark.unit
    @pytest.mark.parametrize("schema", [
        {"anyOf": [{"type": "object"}, {"type": "null"}]},
        {"type": "array", "anyOf": [{"minItems": 1}, {"maxItems": 0}]},
    ])
    def test_a_union_that_is_not_all_objects_is_wrapped_whole(self, schema):
        """Naming the type `object` on it would rule out the other branch, and
        a type it already names would keep the root the server refuses."""
        from utils.llm_client import _object_rooted

        sent, wrapped = _object_rooted(schema)

        assert wrapped is True
        assert sent["type"] == "object"
        assert sent["properties"]["value"] == schema

    @pytest.mark.unit
    def test_shared_definitions_stay_where_a_reference_finds_them(self):
        from utils.llm_client import _object_rooted

        schema = {"type": "array", "items": {"$ref": "#/$defs/name"}, "$defs": {"name": {"type": "string"}}}

        sent, wrapped = _object_rooted(schema)

        assert wrapped is True
        assert sent["$defs"] == {"name": {"type": "string"}}
        assert sent["properties"]["value"] == {"type": "array", "items": {"$ref": "#/$defs/name"}}


class TestOpenAICompatibleClientEmbeddings:
    """embeddings() returns Ollama-shaped {.embedding, .model}."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_returns_ollama_shaped_embedding(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.embeddings.create.return_value = SimpleNamespace(
            data=[SimpleNamespace(embedding=[0.1, 0.2, 0.3], index=0)],
            model="qwen3-embedding",
        )

        result = await adapter.embeddings(model="qwen3-embedding", prompt="hello")
        assert result.embedding == [0.1, 0.2, 0.3]
        assert result.model == "qwen3-embedding"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_empty_data_returns_empty_embedding(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.embeddings.create.return_value = SimpleNamespace(data=[])

        result = await adapter.embeddings(prompt="hello")
        assert result.embedding == []

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_uses_default_model_when_caller_omits(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.embeddings.create.return_value = SimpleNamespace(
            data=[SimpleNamespace(embedding=[0.0])],
        )

        await adapter.embeddings(prompt="hello")
        kwargs = adapter._client.embeddings.create.call_args.kwargs
        assert kwargs["model"] == "qwen3.6"


class TestOpenAICompatFactories:
    """Module-level factories for the OpenAI-compatible adapter."""

    @pytest.mark.unit
    def test_returns_none_when_unconfigured(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", None)
        assert get_openai_compat_client() is None
        assert get_openai_compat_embed_client() is None

    @pytest.mark.unit
    def test_chat_and_embed_clients_are_separately_cached(self, monkeypatch):
        """Chat and embed adapters point at different llama-server pods, so
        they must NOT share the same cache slot."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://chat:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_embed_base_url", "http://embed:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_model", "qwen3.6")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_embed_model", "qwen3-embedding")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_api_key", None)

        chat = get_openai_compat_client()
        embed = get_openai_compat_embed_client()
        assert chat is not None
        assert embed is not None
        assert chat is not embed
        assert chat._base_url == "http://chat:8080/v1"
        assert embed._base_url == "http://embed:8080/v1"

    @pytest.mark.unit
    def test_chat_client_is_cached_on_repeated_calls(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://chat:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_model", "qwen3.6")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_api_key", None)

        first = get_openai_compat_client()
        second = get_openai_compat_client()
        assert first is second


class TestUseOpenAIForTier:
    """Per-tier routing to the OpenAI-compatible endpoint."""

    @pytest.mark.unit
    def test_returns_false_when_endpoint_unset(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", None)
        for tier in ("agent", "chat", "embed", "intent", "kg", "memory"):
            assert use_openai_for_tier(tier) is False

    @pytest.mark.unit
    def test_default_routes_all_tiers_when_endpoint_set(self, monkeypatch):
        """If no per-tier override is present and the endpoint is configured,
        every tier defaults to using the llama-server. This is what makes
        `OLLAMA_VISION_MODEL=""` enough to disable vision without a flag."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://llama:8080/v1")
        for attr in ("llm_openai_for_agent", "llm_openai_for_chat",
                     "llm_openai_for_rag", "llm_openai_for_intent",
                     "llm_openai_for_kg", "llm_openai_for_memory"):
            monkeypatch.setattr(f"utils.llm_client.settings.{attr}", None)

        for tier in ("agent", "chat", "rag", "intent", "kg", "memory"):
            assert use_openai_for_tier(tier) is True

    @pytest.mark.unit
    def test_per_tier_override_keeps_one_tier_on_ollama(self, monkeypatch):
        """Setting LLM_OPENAI_FOR_INTENT=false routes only intent back to Ollama."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://llama:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_agent", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_intent", False)

        assert use_openai_for_tier("agent") is True
        assert use_openai_for_tier("intent") is False

    @pytest.mark.unit
    def test_explicit_agent_false_disables_default_for_unspecified_tiers(self, monkeypatch):
        """When agent is explicitly off and a tier has no own override, it
        follows the agent setting (off)."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://llama:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_agent", False)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_chat", None)

        assert use_openai_for_tier("agent") is False
        assert use_openai_for_tier("chat") is False


class TestEffectiveAgentNumCtx:
    """The token budget's context window must follow the serving backend."""

    @pytest.mark.unit
    def test_openai_ctx_when_agent_routed_and_declared(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://llama:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_agent", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_num_ctx", 262144, raising=False)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 32768)
        assert effective_agent_num_ctx() == 262144

    @pytest.mark.unit
    def test_ollama_ctx_when_setting_unset(self, monkeypatch):
        """llm_openai_num_ctx=None (default) → legacy budget, even when the
        agent tier routes to the OpenAI-compat server."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://llama:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_agent", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_num_ctx", None, raising=False)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 32768)
        assert effective_agent_num_ctx() == 32768

    @pytest.mark.unit
    def test_ollama_ctx_when_agent_tier_on_ollama(self, monkeypatch):
        """A declared llm_openai_num_ctx must NOT widen the budget when the
        agent tier is routed to Ollama (per-tier override off)."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://llama:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_agent", False)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_num_ctx", 262144, raising=False)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 32768)
        assert effective_agent_num_ctx() == 32768

    @pytest.mark.unit
    def test_ollama_ctx_when_no_openai_endpoint(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_num_ctx", 262144, raising=False)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 32768)
        assert effective_agent_num_ctx() == 32768


class TestGetDefaultClientRoutesToOpenAI:
    """get_default_client() / get_agent_client() prefer OpenAI when configured."""

    @pytest.mark.unit
    def test_default_client_returns_openai_adapter_when_configured(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://llama:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_model", "qwen3.6")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_chat", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_agent", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_api_key", None)

        client = get_default_client()
        assert isinstance(client, OpenAICompatibleClient)

    @pytest.mark.unit
    def test_default_client_falls_through_to_ollama_when_disabled(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", None)
        monkeypatch.setattr("utils.llm_client.settings.ollama_url", "http://ollama:11434")
        monkeypatch.setattr("utils.llm_client.settings.ollama_fallback_url", "")

        client = get_default_client()
        assert not isinstance(client, OpenAICompatibleClient)

    @pytest.mark.unit
    def test_embed_client_uses_openai_embed_endpoint_not_chat(self, monkeypatch):
        """Critical post-migration invariant: the embed factory points at the
        embed pod, NOT at get_default_client which may have been swapped to
        the chat-only llama-server. Mixing the two routed chat traffic to
        the CPU-only embed pod and added 2+ minutes per turn (#527)."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://chat:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_embed_base_url", "http://embed:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_model", "qwen3.6")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_embed_model", "qwen3-embedding")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_api_key", None)

        # The factory now returns a _CountingEmbedClient wrapper (#1201 —
        # embedding failures are counted at this single chokepoint). Unwrap it:
        # the invariant under test is WHICH ENDPOINT the client points at, not
        # the wrapper type. Asserting through `.inner` keeps the #527 guard
        # exact instead of loosening it to "some object".
        embed = get_embed_client()
        assert isinstance(embed, _CountingEmbedClient), (
            "embed factory must route through the failure-counting wrapper"
        )
        inner = embed.inner
        assert isinstance(inner, OpenAICompatibleClient)
        assert inner._base_url == "http://embed:8080/v1"
        assert inner._default_model == "qwen3-embedding"


# ============================================================================
# Reasoning-effort control + dedicated client (OpenRouter latency fixes)
# ============================================================================

class TestReasoningEffortExtraBody:
    """llm_openai_reasoning_effort must reach the request extra_body — and
    ONLY when explicitly configured (local llama-server deployments stay
    byte-identical with the default None)."""

    def _client_with_mock_create(self):
        client = OpenAICompatibleClient.__new__(OpenAICompatibleClient)
        client._default_model = "m"
        inner = MagicMock()
        inner.chat.completions.create = AsyncMock(return_value=MagicMock(choices=[]))
        client._client = inner
        return client, inner

    def _run_chat(self, client, **chat_kwargs):
        import asyncio

        with patch.object(OpenAICompatibleClient, "_wrap_response", return_value=MagicMock()):
            asyncio.run(client.chat(model="m", messages=[{"role": "user", "content": "hi"}], **chat_kwargs))

    @pytest.mark.unit
    @patch("utils.llm_client.settings")
    def test_reasoning_effort_emitted_when_set(self, mock_settings):
        mock_settings.llm_openai_reasoning_effort = "low"
        client, inner = self._client_with_mock_create()
        self._run_chat(client)
        _, kwargs = inner.chat.completions.create.call_args
        assert kwargs["extra_body"] == {"reasoning_effort": "low"}

    @pytest.mark.unit
    @patch("utils.llm_client.settings")
    def test_no_extra_body_when_unset(self, mock_settings):
        mock_settings.llm_openai_reasoning_effort = None
        client, inner = self._client_with_mock_create()
        self._run_chat(client)
        _, kwargs = inner.chat.completions.create.call_args
        assert kwargs["extra_body"] is None

    @pytest.mark.unit
    @patch("utils.llm_client.settings")
    def test_reasoning_effort_composes_with_think_flag(self, mock_settings):
        mock_settings.llm_openai_reasoning_effort = "low"
        client, inner = self._client_with_mock_create()
        self._run_chat(client, think=False)
        _, kwargs = inner.chat.completions.create.call_args
        assert kwargs["extra_body"]["reasoning_effort"] == "low"
        assert kwargs["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}


class TestGetDedicatedClient:
    """get_dedicated_client() builds a client for exactly the given URL — it
    has no OpenAI-tier branch by construction (the seam that decides is in
    AgentRouter.classify, covered by test_agent_router.py's
    test_router_uses_dedicated_url / _falls_back_to_agent_ollama_url)."""

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_binds_explicit_url(self, mock_settings, mock_cls):
        from utils.llm_client import get_dedicated_client

        mock_settings.ollama_fallback_url = ""
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        sentinel = MagicMock()
        mock_cls.return_value = sentinel

        result = get_dedicated_client("http://router-ollama:11434")

        _args, kwargs = mock_cls.call_args
        assert kwargs.get("host") == "http://router-ollama:11434"
        assert result is sentinel

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_fallback_wrapping_applies(self, mock_settings, mock_cls):
        """A configured OLLAMA_FALLBACK_URL wraps the dedicated client, same
        as every other _make_client_with_fallback consumer."""
        from utils.llm_client import _FallbackLLMClient, get_dedicated_client

        mock_settings.ollama_fallback_url = "http://backup:11434"
        mock_settings.ollama_connect_timeout = 10.0
        mock_settings.ollama_read_timeout = 300.0
        mock_cls.return_value = MagicMock()

        result = get_dedicated_client("http://router-ollama:11434")

        assert isinstance(result, _FallbackLLMClient)

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    @patch("utils.llm_client.settings")
    def test_v1_url_gets_the_openai_adapter(self, mock_settings, mock_cls):
        """#1635: a llama-server URL in AGENT_ROUTER_URL must get the
        OpenAI-compat adapter. Before, it got an Ollama client, whose
        POST /api/chat llama-server answers with 404 on every classification."""
        from utils.llm_client import OpenAICompatibleClient, get_dedicated_client

        mock_settings.llm_openai_api_key = None
        mock_settings.ollama_fallback_url = ""

        result = get_dedicated_client("http://v100.local:8081/v1", "qwen3.6")

        assert isinstance(result, OpenAICompatibleClient)
        mock_cls.assert_not_called()

    @pytest.mark.unit
    @patch("utils.llm_client.settings")
    def test_router_and_vision_share_the_protocol_choice(self, mock_settings):
        """One decision for both tiers: the same /v1 URL yields the same
        adapter whether the router or the vision tier asks for it."""
        from utils.llm_client import get_dedicated_client, get_vision_client

        mock_settings.llm_openai_api_key = None
        mock_settings.ollama_fallback_url = ""
        mock_settings.ollama_vision_url = "http://cuda.local:8081/v1"
        mock_settings.ollama_vision_model = "qwen3.6"

        vision_client, _model = get_vision_client()

        assert get_dedicated_client("http://cuda.local:8081/v1", "qwen3.6") is vision_client


async def _agen(*chunks):
    """Async generator yielding the given chunks (for streaming tests)."""
    for c in chunks:
        yield c


async def _agen_raises(exc):
    """Async generator that raises *exc* on the first __anext__ (models a
    connection failure at stream open, before any chunk is produced)."""
    raise exc
    yield  # pragma: no cover — makes this an async generator


class TestOpenAICompatFallbackClient:
    """Tests for _OpenAICompatFallbackClient — OpenAI-compat primary → in-cluster
    Ollama fallback (resilience for a downed external llama-server)."""

    def _wrapper(self, monkeypatch, primary, fallback, *, openai_model="qwen3.6",
                 ollama_model="qwen3:14b", fallback_model=""):
        from utils import llm_client
        monkeypatch.setattr(llm_client.settings, "llm_openai_model", openai_model, raising=False)
        monkeypatch.setattr(llm_client.settings, "ollama_model", ollama_model, raising=False)
        monkeypatch.setattr(llm_client.settings, "llm_openai_fallback_model", fallback_model, raising=False)
        return llm_client._OpenAICompatFallbackClient(primary, fallback)

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_primary_success_no_fallback(self, monkeypatch):
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.return_value = "primary"
        w = self._wrapper(monkeypatch, primary, fallback)
        assert await w.chat(model="qwen3.6", messages=[]) == "primary"
        fallback.chat.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_connect_error_falls_back_and_remaps_alias_model(self, monkeypatch):
        """Primary alias model (qwen3.6) is remapped to ollama_model on fallback."""
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "fallback"
        w = self._wrapper(monkeypatch, primary, fallback)
        result = await w.chat(model="qwen3.6", messages=[])
        assert result == "fallback"
        assert fallback.chat.call_args.kwargs["model"] == "qwen3:14b"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_oversized_prompt_is_middle_cut_for_fallback(self, monkeypatch):
        """#1104: a prompt wider than the fallback's num_ctx is MIDDLE-CUT
        before the fallback call — head (framing) and tail (question) survive,
        and the degradation is visible in the log."""
        import httpx
        primary = AsyncMock()
        fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 1000)
        content = "HEAD-" + ("x" * 8000) + "-TAIL"
        big_messages = [{"role": "user", "content": content}]

        with patch("utils.llm_client.logger") as log:
            assert await w.chat(model="qwen3.6", messages=big_messages) == "ok"
        warnings = [str(c.args[0]) for c in log.warning.call_args_list]
        assert any("middle-cut" in m for m in warnings)
        sent = fallback.chat.call_args.kwargs["messages"][0]["content"]
        assert len(sent) < len(content)
        assert "[Mitte wegen Fallback-Kontextfenster gekürzt]" in sent
        assert sent.startswith("HEAD-")
        assert sent.endswith("-TAIL")
        # The original message dict must not be mutated (caller may retry primary)
        assert big_messages[0]["content"] == content

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_shrink_keys_on_forwarded_num_ctx(self, monkeypatch):
        """The fallback actually runs at the options.num_ctx forwarded in the
        call kwargs, not at settings.ollama_num_ctx — a raised OLLAMA_NUM_CTX
        must not mask real overflow at the smaller forwarded window."""
        import httpx
        primary = AsyncMock()
        fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 65536)
        big_messages = [{"role": "user", "content": "x" * 20000}]  # ~5k tokens

        with patch("utils.llm_client.logger") as log:
            assert await w.chat(
                model="qwen3.6", messages=big_messages,
                options={"num_ctx": 1000},
            ) == "ok"
        warnings = [str(c.args[0]) for c in log.warning.call_args_list]
        assert any("num_ctx=1000" in m for m in warnings)
        sent = fallback.chat.call_args.kwargs["messages"][0]["content"]
        assert len(sent) < 20000

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_small_prompt_passes_unshrunk(self, monkeypatch):
        import httpx
        primary = AsyncMock()
        fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 1000)
        small_messages = [{"role": "user", "content": "hi"}]

        with patch("utils.llm_client.logger") as log:
            assert await w.chat(model="qwen3.6", messages=small_messages) == "ok"
        warnings = [str(c.args[0]) for c in log.warning.call_args_list]
        assert not any("fallback context" in m for m in warnings)
        assert fallback.chat.call_args.kwargs["messages"] is small_messages

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_shrink_preserves_system_message(self, monkeypatch):
        """Only the LARGEST message (the monolithic agent prompt) is cut —
        the system message carries the JSON contract and stays whole."""
        import httpx
        primary = AsyncMock()
        fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 1000)
        system = "Antworte NUR mit JSON."
        msgs = [
            {"role": "system", "content": system},
            {"role": "user", "content": "y" * 9000},
        ]

        with patch("utils.llm_client.logger"):
            assert await w.chat(model="qwen3.6", messages=msgs) == "ok"
        sent = fallback.chat.call_args.kwargs["messages"]
        assert sent[0]["content"] == system
        assert len(sent[1]["content"]) < 9000

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_opt_in_refuses_an_oversized_prompt_instead_of_cutting_it(self, monkeypatch):
        """A caller that opted in (fallback_answer_tokens) gets
        FallbackContextTooSmall with the fallback's context and splits its input
        itself; nothing is sent to the fallback, nothing is middle-cut."""
        import httpx

        from utils.llm_client import FallbackContextTooSmall
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        w = self._wrapper(monkeypatch, primary, fallback)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 4_000)
        with pytest.raises(FallbackContextTooSmall) as caught:
            await w.chat(model="qwen3.6", messages=[{"role": "user", "content": "x" * 20_000}],
                         fallback_answer_tokens=1_000)
        assert caught.value.context_tokens == 4_000
        fallback.chat.assert_not_called()
        assert "fallback_answer_tokens" not in primary.chat.call_args.kwargs   # never forwarded

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_opt_in_refusal_on_a_stream_raises_on_the_first_chunk(self, monkeypatch):
        import httpx

        from utils.llm_client import FallbackContextTooSmall
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        w = self._wrapper(monkeypatch, primary, fallback)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 4_000)
        stream = await w.chat(model="qwen3.6", messages=[{"role": "user", "content": "x" * 20_000}],
                              stream=True, fallback_answer_tokens=1_000)
        with pytest.raises(FallbackContextTooSmall):
            await stream.__anext__()
        fallback.chat.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_opt_in_with_a_fitting_prompt_is_sent_unchanged(self, monkeypatch):
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 32_768)
        msgs = [{"role": "user", "content": "x" * 2_000}]
        assert await w.chat(model="qwen3.6", messages=msgs, fallback_answer_tokens=1_000) == "ok"
        assert fallback.chat.call_args.kwargs["messages"] is msgs
        assert "fallback_answer_tokens" not in fallback.chat.call_args.kwargs

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_without_the_opt_in_an_oversized_prompt_is_still_middle_cut(self, monkeypatch):
        """Negative control: every other caller behaves exactly as before."""
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        monkeypatch.setattr("utils.llm_client.settings.ollama_num_ctx", 4_000)
        with patch("utils.llm_client.logger"):
            assert await w.chat(model="qwen3.6", messages=[{"role": "user", "content": "x" * 20_000}]) == "ok"
        assert len(fallback.chat.call_args.kwargs["messages"][0]["content"]) < 20_000

    @pytest.mark.unit
    def test_only_the_failover_client_announces_the_opt_in(self):
        from utils import llm_client
        assert llm_client._OpenAICompatFallbackClient.supports_fallback_context_check is True
        assert getattr(llm_client.OpenAICompatibleClient, "supports_fallback_context_check", False) is False

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_empty_model_remapped_to_ollama_model(self, monkeypatch):
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        await w.chat(model="", messages=[])
        assert fallback.chat.call_args.kwargs["model"] == "qwen3:14b"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_always_maps_to_configured_model(self, monkeypatch):
        """Fail-over ALWAYS uses the configured in-cluster model — even a name
        Ollama might not have is NOT passed through (would 404 during the outage)."""
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        await w.chat(model="some-external-only-name", messages=[])
        assert fallback.chat.call_args.kwargs["model"] == "qwen3:14b"

    @staticmethod
    def _status_error(code: int):
        import httpx
        import openai
        resp = httpx.Response(code, request=httpx.Request("POST", "http://cuda.local:8081/v1/chat/completions"))
        return openai.APIStatusError("err", response=resp, body=None)

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_5xx_cold_model_falls_back(self, monkeypatch):
        """A 5xx (cold-model 503 / server error) → primary can't serve → fall over."""
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = self._status_error(503)
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        assert await w.chat(model="qwen3.6", messages=[]) == "ok"
        assert fallback.chat.call_args.kwargs["model"] == "qwen3:14b"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_4xx_reraised_not_fallback(self, monkeypatch):
        """A 4xx (our bad request) must surface, NOT be masked by fallback."""
        import openai
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = self._status_error(400)
        w = self._wrapper(monkeypatch, primary, fallback)
        with pytest.raises(openai.APIStatusError):
            await w.chat(model="qwen3.6", messages=[])
        fallback.chat.assert_not_called()

    @staticmethod
    def _apitimeout(cause=None):
        """Build an openai.APITimeoutError the way the SDK does — wrapping (via
        __cause__) the underlying httpx timeout (connect vs read/pool)."""
        import httpx
        import openai
        exc = openai.APITimeoutError(request=httpx.Request("POST", "http://cuda.local:8081/v1"))
        if cause is not None:
            exc.__cause__ = cause
        return exc

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_apitimeout_connect_cause_falls_over(self, monkeypatch):
        """Host-down surfaces as APITimeoutError wrapping ConnectTimeout → MUST fall over
        (the real-world outage shape the first fix wrongly excluded)."""
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = self._apitimeout(httpx.ConnectTimeout("connect timed out"))
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        assert await w.chat(model="qwen3.6", messages=[]) == "ok"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_apitimeout_read_cause_reraised(self, monkeypatch):
        """Slow-but-healthy primary (APITimeoutError wrapping ReadTimeout) → do NOT degrade."""
        import httpx
        import openai
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = self._apitimeout(httpx.ReadTimeout("slow"))
        w = self._wrapper(monkeypatch, primary, fallback)
        with pytest.raises(openai.APITimeoutError):
            await w.chat(model="qwen3.6", messages=[])
        fallback.chat.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_apitimeout_bare_falls_over(self, monkeypatch):
        """A bare APITimeoutError (no chained cause) errs toward falling over — host-down priority."""
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = self._apitimeout(None)
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        assert await w.chat(model="qwen3.6", messages=[]) == "ok"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_fallback_forces_think_false_for_thinking_model(self, monkeypatch):
        """Fallover to a thinking model (qwen3:14b) without an explicit think= must
        set think=False (else the ollama-python empty-content trap)."""
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("down")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)  # ollama_model=qwen3:14b
        await w.chat(model="qwen3.6", messages=[])
        assert fallback.chat.call_args.kwargs.get("think") is False

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_fallback_respects_explicit_think(self, monkeypatch):
        """An explicit caller think= is not overridden on fallover."""
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("down")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        await w.chat(model="qwen3.6", messages=[], think=True)
        assert fallback.chat.call_args.kwargs.get("think") is True

    @pytest.mark.unit
    def test_getattr_delegates_capability_flag_to_primary(self, monkeypatch):
        """Unknown attrs (e.g. supports_native_tools) pass through to the primary,
        so wrapping doesn't silently hide capability flags."""
        from utils import llm_client
        primary = MagicMock(); primary.supports_native_tools = True
        fallback = MagicMock()
        w = llm_client._OpenAICompatFallbackClient(primary, fallback)
        assert w.supports_native_tools is True

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_read_timeout_reraised_not_fallback(self, monkeypatch):
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ReadTimeout("slow")
        w = self._wrapper(monkeypatch, primary, fallback)
        with pytest.raises(httpx.ReadTimeout):
            await w.chat(model="qwen3.6", messages=[])
        fallback.chat.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_list_delegates_to_primary_no_fallback(self, monkeypatch):
        """list() is a health probe → reflect the PRIMARY, never mask with Ollama."""
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.list.side_effect = httpx.ConnectError("down")
        w = self._wrapper(monkeypatch, primary, fallback)
        with pytest.raises(httpx.ConnectError):
            await w.list()
        fallback.list.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_embeddings_delegates_to_primary_no_fallback(self, monkeypatch):
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.embeddings.side_effect = httpx.ConnectError("down")
        w = self._wrapper(monkeypatch, primary, fallback)
        with pytest.raises(httpx.ConnectError):
            await w.embeddings(model="x", prompt="y")
        fallback.embeddings.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_fallback_model_setting_wins(self, monkeypatch):
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback, fallback_model="qwen3:32b")
        await w.chat(model="qwen3.6", messages=[])
        assert fallback.chat.call_args.kwargs["model"] == "qwen3:32b"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_openai_apiconnectionerror_caught(self, monkeypatch):
        import httpx
        import openai
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = openai.APIConnectionError(request=httpx.Request("POST", "http://cuda.local:8081/v1"))
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        assert await w.chat(model="qwen3.6", messages=[]) == "ok"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_stream_primary_success_no_fallback(self, monkeypatch):
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.return_value = _agen("a", "b", "c")
        w = self._wrapper(monkeypatch, primary, fallback)
        out = [c async for c in await w.chat(model="qwen3.6", messages=[], stream=True)]
        assert out == ["a", "b", "c"]
        fallback.chat.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_stream_first_chunk_connect_error_falls_back(self, monkeypatch):
        """Connection failure at stream open → fail over to the Ollama stream."""
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.return_value = _agen_raises(httpx.ConnectError("refused"))
        fallback.chat.return_value = _agen("x", "y")
        w = self._wrapper(monkeypatch, primary, fallback)
        out = [c async for c in await w.chat(model="qwen3.6", messages=[], stream=True)]
        assert out == ["x", "y"]
        assert fallback.chat.call_args.kwargs["model"] == "qwen3:14b"

    @pytest.mark.unit
    def test_maybe_wrap_respects_flag(self, monkeypatch):
        from utils import llm_client
        sentinel = MagicMock()
        monkeypatch.setattr(llm_client.settings, "llm_openai_fallback_enabled", False, raising=False)
        assert llm_client._maybe_wrap_openai_fallback(sentinel) is sentinel

    @pytest.mark.unit
    @patch("ollama.AsyncClient")
    def test_maybe_wrap_wraps_when_enabled(self, mock_cls, monkeypatch):
        from utils import llm_client
        llm_client.clear_client_cache()
        monkeypatch.setattr(llm_client.settings, "llm_openai_fallback_enabled", True, raising=False)
        monkeypatch.setattr(llm_client.settings, "ollama_url", "http://ollama:11434", raising=False)
        monkeypatch.setattr(llm_client.settings, "ollama_connect_timeout", 10.0, raising=False)
        monkeypatch.setattr(llm_client.settings, "ollama_read_timeout", 300.0, raising=False)
        mock_cls.return_value = MagicMock()
        wrapped = llm_client._maybe_wrap_openai_fallback(MagicMock())
        assert isinstance(wrapped, llm_client._OpenAICompatFallbackClient)


# ============================================================================
# Output-cap visibility: a completion cut at max_tokens must be recognisable.
# Before this, `finish_reason` was dropped by the adapter, so an answer that
# stopped mid-sentence was indistinguishable from a complete one.
# ============================================================================


class TestResponseWasTruncated:
    """response_was_truncated() over both back-ends' vocabulary."""

    @pytest.mark.unit
    def test_length_finish_reason_is_truncation(self):
        from utils.llm_client import response_was_truncated

        assert response_was_truncated(SimpleNamespace(done_reason="length")) is True

    @pytest.mark.unit
    def test_stop_is_not_truncation(self):
        from utils.llm_client import response_was_truncated

        assert response_was_truncated(SimpleNamespace(done_reason="stop")) is False

    @pytest.mark.unit
    def test_case_and_whitespace_tolerant(self):
        from utils.llm_client import response_was_truncated

        assert response_was_truncated(SimpleNamespace(done_reason=" Length ")) is True

    @pytest.mark.unit
    def test_missing_reason_is_not_truncation(self):
        """Never claim truncation we cannot observe (ollama pre-done_reason)."""
        from utils.llm_client import response_was_truncated

        assert response_was_truncated(SimpleNamespace()) is False
        assert response_was_truncated(SimpleNamespace(done_reason=None)) is False


class TestFinishReasonSurvivesTheAdapter:
    """The OpenAI-compat wrapper must carry finish_reason through as done_reason."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_truncated_completion_is_flagged(self, monkeypatch):
        from utils.llm_client import response_was_truncated

        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response(
            content="Die Freeze-Fenster für 2027 sind: Januar", finish_reason="length"
        )

        response = await adapter.chat(messages=[{"role": "user", "content": "freeze?"}])

        assert response.done_reason == "length"
        assert response_was_truncated(response) is True

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_complete_completion_is_not_flagged(self, monkeypatch):
        from utils.llm_client import response_was_truncated

        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response(
            content="Fertig.", finish_reason="stop"
        )

        response = await adapter.chat(messages=[{"role": "user", "content": "hi"}])

        assert response.done_reason == "stop"
        assert response_was_truncated(response) is False

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_streaming_chunks_carry_the_reason(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        chunk = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="…", tool_calls=None),
                    finish_reason="length",
                )
            ]
        )
        adapter._client.chat.completions.create.return_value = _async_iter([chunk])

        seen = [c async for c in await adapter.chat(
            messages=[{"role": "user", "content": "hi"}], stream=True
        )]

        assert seen[-1].done_reason == "length"


# ============================================================================
# Intent tier (get_intent_client)
# ============================================================================

class TestGetIntentClient:
    """`llm_openai_for_intent` was dead config until 2026-09: only the chat and
    agent tiers were ever passed to `use_openai_for_tier`, so the flag could be
    set to anything and the intent consumers still ran on the main model."""

    @pytest.mark.unit
    def test_defaults_to_the_main_model(self, monkeypatch):
        """Flag unset -> follows the agent tier -> llama-server. Byte-identical
        to the pre-2026-09 behaviour, so this change is inert until flipped."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://chat:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_model", "qwen3.6")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_api_key", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_intent", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_agent", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_fallback_enabled", False)

        client = get_intent_client()
        assert isinstance(client, OpenAICompatibleClient)
        assert client._base_url == "http://chat:8080/v1"

    @pytest.mark.unit
    def test_flag_false_routes_to_ollama(self, monkeypatch):
        """The whole point: intent work lands on the small/fast endpoint, NOT
        on the main model whose slots and prefix cache we want to protect."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://chat:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_model", "qwen3.6")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_api_key", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_intent", False)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_agent", None)
        monkeypatch.setattr("utils.llm_client.settings.ollama_url", "http://ollama:11434")

        client = get_intent_client()
        assert not isinstance(client, OpenAICompatibleClient), (
            "intent tier must not resolve to the OpenAI-compat main model when "
            "llm_openai_for_intent is False"
        )

    @pytest.mark.unit
    def test_flag_true_routes_to_openai_even_if_agent_is_false(self, monkeypatch):
        """An explicit per-tier True must win over the agent-tier default."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://chat:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_model", "qwen3.6")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_api_key", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_intent", True)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_agent", False)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_fallback_enabled", False)

        assert isinstance(get_intent_client(), OpenAICompatibleClient)

    @pytest.mark.unit
    def test_no_openai_endpoint_configured_uses_ollama(self, monkeypatch):
        """No llama-server at all -> Ollama, regardless of the flag."""
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_intent", True)
        monkeypatch.setattr("utils.llm_client.settings.ollama_url", "http://ollama:11434")

        assert not isinstance(get_intent_client(), OpenAICompatibleClient)
# Vision tier — image translation + endpoint protocol (renfield#1206)
# ============================================================================

class TestVisionImageTranslation:
    """`_convert_messages` used to DROP Ollama-style `images`. On the
    OpenAI-compat path that silently produced an image-less prompt — the model
    can only refuse, and nothing upstream shows why."""

    @pytest.mark.unit
    def test_images_become_typed_content_parts(self):
        out = OpenAICompatibleClient._convert_messages(
            [{"role": "user", "content": "transcribe this", "images": ["iVBORw0KGgoAAAA"]}]
        )
        assert len(out) == 1
        parts = out[0]["content"]
        assert isinstance(parts, list), "images must be translated, not dropped"
        assert parts[0] == {"type": "text", "text": "transcribe this"}
        assert parts[1]["type"] == "image_url"
        assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,iVBORw0KGgo")
        assert "images" not in out[0], "the Ollama-only key must not leak into the request"

    @pytest.mark.unit
    def test_mime_is_sniffed_not_assumed(self):
        """The satellite camera path forwards whatever the device sent."""
        cases = [
            ("iVBORw0KGgoAAAA", "image/png"),
            ("/9j/4AAQSkZJRg", "image/jpeg"),
            ("R0lGODlhAQAB", "image/gif"),
            ("UklGRiQAAABX", "image/webp"),
            ("Zm9vYmFy", "image/png"),  # unknown -> PNG, what Renfield renders
        ]
        for b64, expected in cases:
            url = OpenAICompatibleClient._image_data_url(b64)
            assert url.startswith(f"data:{expected};base64,"), f"{b64} -> {url}"

    @pytest.mark.unit
    def test_existing_data_url_and_http_pass_through(self):
        for raw in ("data:image/png;base64,AAAA", "https://example.invalid/a.png"):
            assert OpenAICompatibleClient._image_data_url(raw) == raw

    @pytest.mark.unit
    def test_messages_without_images_are_untouched(self):
        """Every non-vision call must stay byte-identical."""
        msgs = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        ]
        assert OpenAICompatibleClient._convert_messages(msgs) == msgs

    @pytest.mark.unit
    def test_multiple_images_all_appended(self):
        out = OpenAICompatibleClient._convert_messages(
            [{"role": "user", "content": "t", "images": ["iVBORw0KGgo1", "iVBORw0KGgo2"]}]
        )
        parts = out[0]["content"]
        assert [p["type"] for p in parts] == ["text", "image_url", "image_url"]


class TestGetVisionClient:
    """The vision endpoint's PROTOCOL is a property of its URL: llama-server has
    no /api/chat, so sending it the Ollama schema is a 404."""

    @pytest.mark.unit
    def test_v1_url_selects_the_openai_adapter(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.ollama_vision_url", "http://cuda.local:8081/v1")
        monkeypatch.setattr("utils.llm_client.settings.ollama_vision_model", "qwen3.6")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_api_key", None)
        client, model = get_vision_client()
        assert isinstance(client, OpenAICompatibleClient)
        assert client._base_url == "http://cuda.local:8081/v1"
        assert model == "qwen3.6"

    @pytest.mark.unit
    def test_plain_host_keeps_the_ollama_client(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.ollama_vision_url", "http://ollama:11434")
        monkeypatch.setattr("utils.llm_client.settings.ollama_vision_model", "qwen3-vl:8b")
        client, model = get_vision_client()
        assert not isinstance(client, OpenAICompatibleClient)
        assert model == "qwen3-vl:8b"

    @pytest.mark.unit
    def test_none_when_vision_disabled(self, monkeypatch):
        monkeypatch.setattr("utils.llm_client.settings.ollama_vision_url", "http://cuda.local:8081/v1")
        monkeypatch.setattr("utils.llm_client.settings.ollama_vision_model", "")
        assert get_vision_client() is None
        monkeypatch.setattr("utils.llm_client.settings.ollama_vision_model", "qwen3.6")
        monkeypatch.setattr("utils.llm_client.settings.ollama_vision_url", "")
        assert get_vision_client() is None


# ============================================================================
# _CountingEmbedClient Tests
# ============================================================================

class TestCountingEmbedClient:
    """The embed chokepoint counts raising embeddings() calls and re-raises."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_embedding_error_is_counted_and_reraised(self):
        from utils.llm_client import _CountingEmbedClient

        inner = MagicMock()
        inner.embeddings = AsyncMock(side_effect=RuntimeError("model requires more system memory"))
        client = _CountingEmbedClient(inner)

        with patch("utils.metrics.record_embedding_error") as rec:
            with pytest.raises(RuntimeError):
                await client.embeddings(model="qwen3-embedding:4b", prompt="x")
        rec.assert_called_once_with("qwen3-embedding:4b")

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_successful_embedding_is_not_counted(self):
        from utils.llm_client import _CountingEmbedClient

        inner = MagicMock()
        inner.embeddings = AsyncMock(return_value={"embedding": [0.1]})
        client = _CountingEmbedClient(inner)

        with patch("utils.metrics.record_embedding_error") as rec:
            result = await client.embeddings(model="m", prompt="x")
        assert result == {"embedding": [0.1]}
        rec.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_positional_model_is_labelled(self):
        """``model`` is the first POSITIONAL parameter of the protocol.

        Every call site today passes it as a keyword, but a positional caller
        must not silently produce an empty label — a counter that cannot be
        grouped by model defeats the purpose of the metric.
        """
        from utils.llm_client import _CountingEmbedClient

        inner = MagicMock()
        inner.embeddings = AsyncMock(side_effect=RuntimeError("down"))
        client = _CountingEmbedClient(inner)

        with patch("utils.metrics.record_embedding_error") as rec:
            with pytest.raises(RuntimeError):
                await client.embeddings("qwen3-embedding:4b", "some text")
        rec.assert_called_once_with("qwen3-embedding:4b")

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_missing_model_labels_empty_string(self):
        """No model anywhere → empty label, never a TypeError or ``None``."""
        from utils.llm_client import _CountingEmbedClient

        inner = MagicMock()
        inner.embeddings = AsyncMock(side_effect=RuntimeError("down"))
        client = _CountingEmbedClient(inner)

        with patch("utils.metrics.record_embedding_error") as rec:
            with pytest.raises(RuntimeError):
                await client.embeddings(prompt="x")
        rec.assert_called_once_with("")

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_other_methods_delegate(self):
        from utils.llm_client import _CountingEmbedClient

        inner = MagicMock()
        inner.chat = AsyncMock(return_value="c")
        inner.list = AsyncMock(return_value="l")
        client = _CountingEmbedClient(inner)
        assert await client.chat(model="m") == "c"
        assert await client.list() == "l"
        assert client.inner is inner


class TestNoGenerateOnAnyClient:
    """The OpenAI-compatible client (production default) has no ``generate``.
    The Ollama-side wrappers must not offer one either, or a caller works on
    an Ollama dev setup and fails on every production call (contextual
    retrieval was silently off that way). One-shot prompts use ``chat``."""

    @pytest.mark.unit
    def test_no_client_class_exposes_generate(self):
        from utils.llm_client import _FallbackLLMClient, _OpenAICompatFallbackClient

        for cls in (OpenAICompatibleClient, _FallbackLLMClient, _OpenAICompatFallbackClient, _CountingEmbedClient):
            assert not hasattr(cls, "generate"), cls.__name__


class TestDefaultChatModel:
    """The model a one-shot chat-tier call names: the OpenAI-compatible
    endpoint's model when the chat tier rides it, else the Ollama model."""

    @pytest.mark.unit
    def test_openai_chat_tier_names_the_endpoint_model(self, monkeypatch):
        from utils.llm_client import default_chat_model

        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://llama:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_model", "qwen3.6")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_chat", None)
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_agent", None)
        assert default_chat_model("qwen3:14b") == "qwen3.6"

    @pytest.mark.unit
    def test_chat_tier_opted_out_keeps_the_ollama_model(self, monkeypatch):
        from utils.llm_client import default_chat_model

        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "http://llama:8080/v1")
        monkeypatch.setattr("utils.llm_client.settings.llm_openai_for_chat", False)
        assert default_chat_model("qwen3:14b") == "qwen3:14b"

    @pytest.mark.unit
    def test_no_openai_endpoint_keeps_the_ollama_model(self, monkeypatch):
        from utils.llm_client import default_chat_model

        monkeypatch.setattr("utils.llm_client.settings.llm_openai_base_url", "")
        assert default_chat_model("qwen3:14b") == "qwen3:14b"


class TestRequestOptionsOptIn:
    """Per-call request options (the Schicht-A progress watch: no read timeout,
    no SDK retries) reach ONLY the call that passes them, and only the primary."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_without_request_options_the_shared_client_is_used(self, monkeypatch):
        """Negative control: every other caller keeps the SDK defaults."""
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = _stub_openai_response(content="ok")
        await adapter.chat(model="qwen3.6", messages=[{"role": "user", "content": "hi"}])
        adapter._client.with_options.assert_not_called()
        adapter._client.chat.completions.create.assert_awaited_once()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_request_options_apply_to_that_call_only(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        scoped = MagicMock()
        scoped.chat.completions.create = AsyncMock(return_value=_stub_openai_response(content="ok"))
        adapter._client.with_options = MagicMock(return_value=scoped)
        opts = {"timeout": object(), "max_retries": 0}
        await adapter.chat(model="qwen3.6", messages=[{"role": "user", "content": "hi"}], request_options=opts)
        adapter._client.with_options.assert_called_once_with(**opts)
        scoped.chat.completions.create.assert_awaited_once()
        adapter._client.chat.completions.create.assert_not_called()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_request_options_apply_to_a_stream(self, monkeypatch):
        adapter = _make_openai_compat(monkeypatch)
        scoped = MagicMock()
        scoped.chat.completions.create = AsyncMock(return_value=_async_iter([]))
        adapter._client.with_options = MagicMock(return_value=scoped)
        stream = await adapter.chat(model="qwen3.6", messages=[], stream=True, request_options={"max_retries": 0})
        assert [chunk async for chunk in stream] == []
        scoped.chat.completions.create.assert_awaited_once()

    def _wrapper(self, monkeypatch, primary, fallback):
        from utils import llm_client
        monkeypatch.setattr(llm_client.settings, "llm_openai_model", "qwen3.6", raising=False)
        monkeypatch.setattr(llm_client.settings, "ollama_model", "qwen3:14b", raising=False)
        monkeypatch.setattr(llm_client.settings, "llm_openai_fallback_model", "", raising=False)
        return llm_client._OpenAICompatFallbackClient(primary, fallback)

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_the_fallback_never_receives_request_options(self, monkeypatch):
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = "ok"
        w = self._wrapper(monkeypatch, primary, fallback)
        assert w.supports_request_options is True
        assert await w.chat(model="qwen3.6", messages=[], request_options={"max_retries": 0}) == "ok"
        assert primary.chat.call_args.kwargs["request_options"] == {"max_retries": 0}
        assert "request_options" not in fallback.chat.call_args.kwargs

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_the_fallback_stream_never_receives_request_options(self, monkeypatch):
        import httpx
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.side_effect = httpx.ConnectError("refused")
        fallback.chat.return_value = _async_iter(["a"])
        w = self._wrapper(monkeypatch, primary, fallback)
        stream = await w.chat(model="qwen3.6", messages=[], stream=True, request_options={"max_retries": 0})
        assert [chunk async for chunk in stream] == ["a"]
        assert primary.chat.call_args.kwargs["request_options"] == {"max_retries": 0}
        assert "request_options" not in fallback.chat.call_args.kwargs

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_without_request_options_the_primary_gets_none(self, monkeypatch):
        """Negative control: the wrapper adds nothing for other callers."""
        primary = AsyncMock(); fallback = AsyncMock()
        primary.chat.return_value = "primary"
        w = self._wrapper(monkeypatch, primary, fallback)
        await w.chat(model="qwen3.6", messages=[])
        assert "request_options" not in primary.chat.call_args.kwargs


class _FakeAsyncStream:
    """Stands in for openai's AsyncStream: iterates chunks, has ``async close()``."""

    def __init__(self, n: int):
        from types import SimpleNamespace

        self._chunks = [
            SimpleNamespace(choices=[SimpleNamespace(
                delta=SimpleNamespace(content=f"t{i}", tool_calls=None),
                finish_reason=None,
            )])
            for i in range(n)
        ]
        self.closed = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)

    async def close(self):
        self.closed += 1


class TestStreamCloseReachesTheServer:
    """A caller that stops reading closes its generator; that close has to reach
    the openai stream through the REAL wrapper chain (fail-over wrapper ->
    OpenAICompatibleClient), or llama-server keeps generating for nobody (#1742)."""

    def _chain(self, monkeypatch, fake_stream):
        from utils import llm_client

        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = fake_stream
        monkeypatch.setattr(llm_client.settings, "llm_openai_model", "qwen3.6", raising=False)
        monkeypatch.setattr(llm_client.settings, "ollama_model", "qwen3:14b", raising=False)
        monkeypatch.setattr(llm_client.settings, "llm_openai_fallback_model", "", raising=False)
        return llm_client._OpenAICompatFallbackClient(adapter, AsyncMock())

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_early_exit_closes_the_openai_stream(self, monkeypatch):
        fake = _FakeAsyncStream(5)
        w = self._chain(monkeypatch, fake)
        stream = await w.chat(model="qwen3.6", messages=[], stream=True)
        first = await stream.__anext__()
        assert first.message.content == "t0"
        await stream.aclose()
        assert fake.closed == 1

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_early_exit_on_the_adapter_alone_closes_the_stream(self, monkeypatch):
        fake = _FakeAsyncStream(5)
        adapter = _make_openai_compat(monkeypatch)
        adapter._client.chat.completions.create.return_value = fake
        stream = await adapter.chat(model="qwen3.6", messages=[], stream=True)
        await stream.__anext__()
        await stream.aclose()
        assert fake.closed == 1

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_a_stream_read_to_its_end_yields_every_chunk(self, monkeypatch):
        """Normal completion: the same chunks as before, in order."""
        fake = _FakeAsyncStream(3)
        w = self._chain(monkeypatch, fake)
        stream = await w.chat(model="qwen3.6", messages=[], stream=True)
        assert [c.message.content async for c in stream] == ["t0", "t1", "t2"]
