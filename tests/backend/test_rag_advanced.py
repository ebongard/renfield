"""
Tests for advanced RAG features: BM25 fallback, contextual retrieval,
parent-child chunking, reranking, and evaluation pipeline.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.rag_retrieval import RAGRetrieval
from services.rag_service import RAGService
from utils.config import settings


@pytest.fixture
def mock_db():
    """Mock async database session."""
    db = AsyncMock()
    db.add = MagicMock()
    db.add_all = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.flush = AsyncMock()
    db.execute = AsyncMock()
    return db


@pytest.fixture
def rag_service(mock_db):
    return RAGService(mock_db)


@pytest.fixture
def rag_retrieval(mock_db):
    """Retrieval-side helper — search + BM25 + rerank + parent resolution
    are owned by RAGRetrieval after the circles v1 split."""
    return RAGRetrieval(mock_db)


# ===========================================================================
# 1. BM25 Fallback when embedding fails
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_search_falls_back_to_bm25_on_embedding_failure(rag_retrieval, mock_db):
    """When embedding model is unreachable, search should fall back to BM25-only."""
    rag_retrieval.get_embedding = AsyncMock(side_effect=ConnectionError("Ollama down"))
    rag_retrieval._search_bm25 = AsyncMock(return_value=[
        {"chunk": {"id": 1, "content": "test", "chunk_index": 0, "page_number": 1,
                   "section_title": None, "chunk_type": "paragraph", "parent_chunk_id": None},
         "document": {"id": 1, "filename": "test.pdf", "title": "Test"},
         "similarity": 0.5}
    ])
    rag_retrieval._resolve_parents = AsyncMock(side_effect=lambda x: x)

    results = await rag_retrieval.search("test query")

    assert len(results) == 1
    rag_retrieval._search_bm25.assert_called_once()


# ===========================================================================
# 2. Embedding timeout
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_embedding_timeout_raises(rag_service):
    """get_embedding should raise TimeoutError when Ollama is too slow."""
    async def slow_embed(*args, **kwargs):
        await asyncio.sleep(10)

    mock_client = AsyncMock()
    mock_client.embeddings = slow_embed
    rag_service._get_ollama_client = AsyncMock(return_value=mock_client)

    with patch.object(settings, "rag_embedding_timeout", 0.01):
        with pytest.raises(asyncio.TimeoutError):
            await rag_service.get_embedding("test")


# ===========================================================================
# 3. Contextual Retrieval prefix generation
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_contextualize_chunks_adds_prefix(rag_service):
    """_contextualize_chunks should prepend LLM-generated prefix to text_for_embedding."""
    rag_service._generate_context_prefix = AsyncMock(return_value="Aus einer DEVK-Rechnung, Kfz-Versicherung.")

    with patch.object(settings, "rag_contextual_retrieval", True):
        chunks = [{"text": "Der Beitrag betraegt 234,50 EUR.", "chunk_index": 0, "metadata": {}}]
        result = await rag_service._contextualize_chunks(chunks, "DEVK Rechnung")

        assert "text_for_embedding" in result[0]
        assert "DEVK" in result[0]["text_for_embedding"]
        assert result[0]["text"] == "Der Beitrag betraegt 234,50 EUR."  # Original unchanged


@pytest.mark.unit
@pytest.mark.asyncio
async def test_contextualize_disabled_returns_unchanged(rag_service):
    """When rag_contextual_retrieval is False, chunks pass through unchanged."""
    with patch.object(settings, "rag_contextual_retrieval", False):
        chunks = [{"text": "test", "chunk_index": 0, "metadata": {}}]
        result = await rag_service._contextualize_chunks(chunks, "summary")
        assert "text_for_embedding" not in result[0]


def _openai_compat_client(monkeypatch, answer: str):
    """A real ``OpenAICompatibleClient`` — the production default client when
    ``LLM_OPENAI_BASE_URL`` is set — over a fake ``openai.AsyncOpenAI``. It has
    ``chat``/``embeddings``/``list`` and no ``generate``."""
    from types import SimpleNamespace

    from utils.llm_client import OpenAICompatibleClient

    fake = MagicMock()
    fake.chat.completions.create = AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(content=answer, tool_calls=None, reasoning_content=None, role="assistant"),
            finish_reason="stop", index=0,
        )],
        usage=None, model="qwen3.6",
    ))
    monkeypatch.setattr("openai.AsyncOpenAI", MagicMock(return_value=fake))
    client = OpenAICompatibleClient(base_url="http://llama:8080/v1", api_key="k", default_model="qwen3.6")
    return client, fake.chat.completions.create


@pytest.fixture
def openai_chat_tier(monkeypatch):
    """The chat tier routed to the OpenAI-compatible endpoint, as in production."""
    monkeypatch.setattr(settings, "llm_openai_base_url", "http://llama:8080/v1")
    monkeypatch.setattr(settings, "llm_openai_model", "qwen3.6")
    monkeypatch.setattr(settings, "llm_openai_for_chat", None)
    monkeypatch.setattr(settings, "llm_openai_for_agent", None)
    monkeypatch.setattr(settings, "llm_openai_reasoning_effort", None)
    monkeypatch.setattr(settings, "ollama_chat_model", "qwen3:14b")
    monkeypatch.setattr(settings, "rag_contextual_model", None)
    monkeypatch.setattr(settings, "rag_contextual_retrieval", True)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_prefix_works_on_the_openai_compatible_client(rag_service, monkeypatch, openai_chat_tier):
    """Production regression: the OpenAI-compatible default client has no
    ``generate`` — the prefix must come through ``chat``, name the endpoint's
    model (not the Ollama ``qwen3:14b``), keep the short low-temperature
    budget and switch thinking off."""
    client, create = _openai_compat_client(monkeypatch, "  Aus einer Kfz-Rechnung.  ")
    assert not hasattr(client, "generate")

    with patch("utils.llm_client.get_default_client", return_value=client):
        prefix = await rag_service._generate_context_prefix("Der Beitrag betraegt 234,50 EUR.", "Rechnung")

    assert prefix == "Aus einer Kfz-Rechnung."
    kwargs = create.await_args.kwargs
    assert kwargs["model"] == "qwen3.6"
    assert kwargs["max_tokens"] == 80
    assert kwargs["temperature"] == 0.1
    assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert kwargs["messages"][-1]["role"] == "user"
    assert "Textabschnitt" in kwargs["messages"][-1]["content"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_prefix_explicit_model_wins(rag_service, monkeypatch, openai_chat_tier):
    """``RAG_CONTEXTUAL_MODEL`` set by the operator is what the call names."""
    monkeypatch.setattr(settings, "rag_contextual_model", "qwen3-small")
    client, create = _openai_compat_client(monkeypatch, "Kontext.")

    with patch("utils.llm_client.get_default_client", return_value=client):
        assert await rag_service._generate_context_prefix("x", "y") == "Kontext."
    assert create.await_args.kwargs["model"] == "qwen3-small"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_prefix_on_ollama_names_the_ollama_chat_model(rag_service, monkeypatch):
    """Without the OpenAI-compatible endpoint the Ollama chat model is used,
    through ``chat`` as well (thinking off for a qwen3 model)."""
    monkeypatch.setattr(settings, "llm_openai_base_url", "")
    monkeypatch.setattr(settings, "ollama_chat_model", "qwen3:14b")
    monkeypatch.setattr(settings, "rag_contextual_model", None)
    monkeypatch.setattr(settings, "rag_contextual_retrieval", True)
    response = MagicMock()
    response.message.content = "Aus einem Vertrag."
    client = MagicMock(spec=["chat"])
    client.chat = AsyncMock(return_value=response)

    with patch("utils.llm_client.get_default_client", return_value=client):
        assert await rag_service._generate_context_prefix("x", "y") == "Aus einem Vertrag."
    kwargs = client.chat.await_args.kwargs
    assert kwargs["model"] == "qwen3:14b"
    assert kwargs["options"] == {"temperature": 0.1, "num_predict": 80}
    assert kwargs["think"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_prefix_failure_and_empty_answer_return_none(rag_service, monkeypatch, openai_chat_tier):
    client = MagicMock(spec=["chat"])
    client.chat = AsyncMock(side_effect=RuntimeError("down"))
    with patch("utils.llm_client.get_default_client", return_value=client):
        assert await rag_service._generate_context_prefix("x", "y") is None

    empty, _ = _openai_compat_client(monkeypatch, "   ")
    with patch("utils.llm_client.get_default_client", return_value=empty):
        assert await rag_service._generate_context_prefix("x", "y") is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_prefix_flag_off_makes_no_call(rag_service, monkeypatch):
    monkeypatch.setattr(settings, "rag_contextual_retrieval", False)
    client = MagicMock(spec=["chat"])
    client.chat = AsyncMock()
    with patch("utils.llm_client.get_default_client", return_value=client):
        assert await rag_service._generate_context_prefix("x", "y") is None
    client.chat.assert_not_called()


# ===========================================================================
# 4. Parent-Child chunk creation
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_parent_child_creates_parent_and_children(rag_service, mock_db):
    """_ingest_parent_child should create parent chunks without embeddings and children with embeddings."""
    rag_service.get_embedding = AsyncMock(return_value=[0.1] * 768)

    # Simulate 4 child-sized chunks that form 1 parent
    chunks = [
        {"text": f"Child chunk {i}", "chunk_index": i, "metadata": {"headings": [], "page_number": 1, "chunk_type": "paragraph"}}
        for i in range(4)
    ]

    with patch.object(settings, "rag_parent_chunk_size", 1024), \
         patch.object(settings, "rag_child_chunk_size", 256):
        sem = asyncio.Semaphore(5)
        # Mock flush to set parent.id
        call_count = 0

        async def mock_flush():
            nonlocal call_count
            call_count += 1

        mock_db.flush = mock_flush

        result = await rag_service._ingest_parent_child(1, chunks, sem)

    # Should have 1 parent + 4 children = 5 objects
    parents = [r for r in result if r.chunk_type == "parent"]
    children = [r for r in result if r.chunk_type != "parent"]

    assert len(parents) == 1
    assert len(children) == 4
    assert parents[0].embedding is None  # Parent has no embedding
    assert all(c.embedding is not None for c in children)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_parent_child_batches_parent_inserts_w3(rag_service, mock_db):
    """W3 regression: _ingest_parent_child must batch all parent INSERTs into
    a single add_all + flush, not loop per-parent-group with add+flush.

    Pre-fix behaviour: N parent groups → N db.add(parent) calls + N flush()
    round trips. For a doc with 50 parent groups (≈500 children), that's 50
    extra round trips before children are even embedded, AND embedding for
    group N+1 cannot start until group N's flush completes.

    Post-fix invariant:
      - db.add_all called exactly once (with the full parents list).
      - db.flush called exactly once (single round trip to assign all ids).
      - db.add NEVER called for a parent (use add_all batched instead).
    """
    rag_service.get_embedding = AsyncMock(return_value=[0.1] * 768)

    # 12 child-sized chunks → with parent_size=4, that's 3 parent groups.
    chunks = [
        {
            "text": f"Child {i}",
            "chunk_index": i,
            "metadata": {"headings": [], "page_number": 1, "chunk_type": "paragraph"},
        }
        for i in range(12)
    ]

    flush_count = 0

    async def counting_flush():
        nonlocal flush_count
        flush_count += 1

    mock_db.flush = counting_flush
    # Reset the per-test counters on the MagicMock attributes
    mock_db.add.reset_mock()
    mock_db.add_all.reset_mock()

    with patch.object(settings, "rag_parent_chunk_size", 1024), \
         patch.object(settings, "rag_child_chunk_size", 256):
        sem = asyncio.Semaphore(5)
        result = await rag_service._ingest_parent_child(1, chunks, sem)

    parents = [r for r in result if r.chunk_type == "parent"]
    children = [r for r in result if r.chunk_type != "parent"]

    # Sanity — 3 parents, 12 children
    assert len(parents) == 3
    assert len(children) == 12

    # W3 invariants
    assert flush_count == 1, (
        f"Expected exactly 1 flush() call (batched), got {flush_count} — "
        "regression to per-parent-group flush loop"
    )
    assert mock_db.add_all.call_count == 1, (
        f"Expected exactly 1 add_all() call for parents batch, got "
        f"{mock_db.add_all.call_count}"
    )
    add_all_args = mock_db.add_all.call_args[0][0]
    assert len(add_all_args) == 3, (
        f"add_all should receive all 3 parents in a single call, got "
        f"{len(add_all_args)}"
    )
    assert mock_db.add.call_count == 0, (
        f"db.add() should NOT be used for parents in the batched path "
        f"(use add_all instead), got {mock_db.add.call_count} calls"
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_parent_child_count_matches_actual_children_after_blank_filter(rag_service, mock_db):
    """W3 follow-up: parent.chunk_metadata['child_count'] must reflect the
    number of children that ACTUALLY end up in the DB, not the raw input
    size before blank-text children get filtered out.

    Pre-fix bug (carried from the original per-group loop): child_count
    was set to `len(group)` at parent build time, BEFORE the blank-text
    guard inside _embed_child filtered out empty/whitespace-only chunks.
    So a group of 4 chunks where 1 was blank produced a parent claiming
    `child_count: 4` but only 3 actual child rows in the DB.

    Post-fix invariant: blanks are filtered ONCE up front (in phase 1),
    and child_count reflects the filtered count. The number of returned
    children of any parent always matches that parent's child_count.
    """
    rag_service.get_embedding = AsyncMock(return_value=[0.1] * 768)

    # 4 chunks, 1 blank — parent_size=4 → single parent group.
    chunks = [
        {"text": "Real first chunk", "chunk_index": 0, "metadata": {"headings": [], "page_number": 1, "chunk_type": "paragraph"}},
        {"text": "   ", "chunk_index": 1, "metadata": {"headings": [], "page_number": 1, "chunk_type": "paragraph"}},  # blank
        {"text": "Real third chunk", "chunk_index": 2, "metadata": {"headings": [], "page_number": 1, "chunk_type": "paragraph"}},
        {"text": "Real fourth chunk", "chunk_index": 3, "metadata": {"headings": [], "page_number": 1, "chunk_type": "paragraph"}},
    ]

    with patch.object(settings, "rag_parent_chunk_size", 1024), \
         patch.object(settings, "rag_child_chunk_size", 256):
        sem = asyncio.Semaphore(5)
        result = await rag_service._ingest_parent_child(1, chunks, sem)

    parents = [r for r in result if r.chunk_type == "parent"]
    children = [r for r in result if r.chunk_type != "parent"]

    assert len(parents) == 1
    # 4 raw inputs - 1 blank = 3 children expected, NOT 4
    assert len(children) == 3, (
        f"Expected 3 non-blank children, got {len(children)} — blank filtering regressed"
    )
    assert parents[0].chunk_metadata["child_count"] == 3, (
        f"child_count should match actual children (3), got "
        f"{parents[0].chunk_metadata['child_count']} — metadata still uses "
        "pre-filter raw len(group)"
    )


# ===========================================================================
# 5. Parent resolution in search
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_resolve_parents_replaces_child_content(rag_retrieval, mock_db):
    """_resolve_parents should replace child content with parent content and deduplicate."""
    # Two children from same parent
    results = [
        {"chunk": {"id": 10, "content": "child 1", "parent_chunk_id": 100,
                   "chunk_index": 0, "page_number": 1, "section_title": None, "chunk_type": "paragraph"},
         "document": {"id": 1, "filename": "test.pdf", "title": "Test"}, "similarity": 0.9},
        {"chunk": {"id": 11, "content": "child 2", "parent_chunk_id": 100,
                   "chunk_index": 1, "page_number": 1, "section_title": None, "chunk_type": "paragraph"},
         "document": {"id": 1, "filename": "test.pdf", "title": "Test"}, "similarity": 0.8},
    ]

    # Mock parent fetch
    mock_row = MagicMock()
    mock_row.id = 100
    mock_row.content = "Full parent context with both children"
    mock_row.page_number = 1
    mock_row.section_title = "Section A"
    mock_result = MagicMock()
    mock_result.fetchall.return_value = [mock_row]
    mock_db.execute = AsyncMock(return_value=mock_result)

    resolved = await rag_retrieval._resolve_parents(results)

    # Should deduplicate: only 1 result (highest scoring child's parent)
    assert len(resolved) == 1
    assert resolved[0]["chunk"]["content"] == "Full parent context with both children"
    assert resolved[0]["chunk"]["chunk_type"] == "parent"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_resolve_parents_passthrough_no_parents(rag_retrieval):
    """_resolve_parents returns results unchanged when no parent_chunk_id is set."""
    results = [
        {"chunk": {"id": 1, "content": "flat chunk", "parent_chunk_id": None,
                   "chunk_index": 0, "page_number": 1, "section_title": None, "chunk_type": "paragraph"},
         "document": {"id": 1, "filename": "test.pdf", "title": "Test"}, "similarity": 0.9},
    ]
    resolved = await rag_retrieval._resolve_parents(results)
    assert len(resolved) == 1
    assert resolved[0]["chunk"]["content"] == "flat chunk"


# ===========================================================================
# 6. Reranker happy path
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_rerank_reorders_and_reduces(rag_retrieval):
    """_rerank should reorder results by reranker score and reduce to rag_rerank_top_k."""
    mock_embeddings = {
        "query": [1.0, 0.0, 0.0],
        "good chunk": [0.9, 0.1, 0.0],  # High similarity to query
        "bad chunk": [0.0, 0.0, 1.0],   # Low similarity
        "ok chunk": [0.5, 0.5, 0.0],    # Medium similarity
    }

    async def mock_embeddings_fn(model, prompt):
        _key = prompt[:20].strip()
        for k, v in mock_embeddings.items():
            if k in prompt[:50]:
                resp = MagicMock()
                resp.embedding = v
                return resp
        resp = MagicMock()
        resp.embedding = [0.0, 0.0, 0.0]
        return resp

    mock_client = AsyncMock()
    mock_client.embeddings = mock_embeddings_fn
    rag_retrieval._get_ollama_client = AsyncMock(return_value=mock_client)

    results = [
        {"chunk": {"id": 1, "content": "bad chunk text"}, "document": {"id": 1}, "similarity": 0.9},
        {"chunk": {"id": 2, "content": "good chunk text"}, "document": {"id": 2}, "similarity": 0.5},
        {"chunk": {"id": 3, "content": "ok chunk text"}, "document": {"id": 3}, "similarity": 0.7},
    ]

    with patch.object(settings, "rag_rerank_enabled", True), \
         patch.object(settings, "rag_rerank_top_k", 2), \
         patch.object(settings, "rag_rerank_model", "test-reranker"):
        reranked = await rag_retrieval._rerank("query about things", results)

    assert len(reranked) == 2  # Reduced to top_k=2


# ===========================================================================
# 7. Reranker fallback on failure
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_rerank_fallback_on_error(rag_retrieval):
    """_rerank should return un-reranked results when reranker model fails."""
    mock_client = AsyncMock()
    mock_client.embeddings = AsyncMock(side_effect=ConnectionError("model not found"))
    rag_retrieval._get_ollama_client = AsyncMock(return_value=mock_client)

    results = [
        {"chunk": {"id": i, "content": f"chunk {i}"}, "document": {"id": i}, "similarity": 0.5}
        for i in range(10)
    ]

    with patch.object(settings, "rag_rerank_enabled", True), \
         patch.object(settings, "rag_rerank_top_k", 3):
        reranked = await rag_retrieval._rerank("query", results)

    assert len(reranked) == 3  # Falls back to simple truncation


# ===========================================================================
# 8. Config toggles (features can be disabled independently)
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_rerank_disabled_returns_truncated(rag_retrieval):
    """When rag_rerank_enabled is False, _rerank just truncates to top_k."""
    results = [{"chunk": {"id": i}, "similarity": 1.0 - i * 0.1} for i in range(10)]

    with patch.object(settings, "rag_rerank_enabled", False), \
         patch.object(settings, "rag_rerank_top_k", 3):
        reranked = await rag_retrieval._rerank("query", results)

    assert len(reranked) == 3
    assert reranked[0]["chunk"]["id"] == 0  # Original order preserved


@pytest.mark.unit
@pytest.mark.asyncio
async def test_parent_child_disabled_uses_flat(rag_service, mock_db):
    """When rag_parent_child_enabled is False, ingest uses flat chunking."""
    rag_service.get_embedding = AsyncMock(return_value=[0.1] * 768)

    chunks = [{"text": "test", "chunk_index": 0, "metadata": {"headings": [], "chunk_type": "paragraph"}}]

    with patch.object(settings, "rag_parent_child_enabled", False):
        result = await rag_service._ingest_flat(1, chunks, asyncio.Semaphore(5))

    assert len(result) == 1
    assert result[0].parent_chunk_id is None


# ===========================================================================
# 9. RAG Eval Service scoring
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_eval_score_parses_number():
    """RAGEvalService._score should extract a numeric score from LLM response."""
    from services.rag_eval_service import RAGEvalService

    mock_db = AsyncMock()
    svc = RAGEvalService(mock_db)

    mock_response = MagicMock()
    mock_response.message.content = "8"

    with patch("services.rag_eval_service.get_default_client") as mock_get:
        mock_client = MagicMock(spec=["chat"])
        mock_client.chat = AsyncMock(return_value=mock_response)
        mock_get.return_value = mock_client

        score = await svc._score("relevance", query="test", context="test context")

    assert score == 8.0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_eval_answer_and_score_work_on_the_openai_compatible_client(monkeypatch, openai_chat_tier):
    """The eval answers and judges through ``chat`` on the OpenAI-compatible
    default client (which has no ``generate``) and names its model."""
    from services.rag_eval_service import RAGEvalService

    svc = RAGEvalService(AsyncMock())
    answer_client, answer_create = _openai_compat_client(monkeypatch, " Die Antwort. ")
    with patch("services.rag_eval_service.get_default_client", return_value=answer_client):
        assert await svc._generate_answer("Frage?", "Kontext") == "Die Antwort."
    assert answer_create.await_args.kwargs["model"] == "qwen3.6"
    assert answer_create.await_args.kwargs["max_tokens"] == 500

    score_client, score_create = _openai_compat_client(monkeypatch, "7")
    with patch("services.rag_eval_service.get_default_client", return_value=score_client):
        assert await svc._score("relevance", query="q", context="c") == 7.0
    assert score_create.await_args.kwargs["model"] == "qwen3.6"
    assert score_create.await_args.kwargs["temperature"] == 0.0


# ===========================================================================
# 10. Eval test case loading
# ===========================================================================


@pytest.mark.unit
def test_eval_load_test_cases_from_yaml(tmp_path):
    """load_test_cases should parse YAML test cases file."""
    from services.rag_eval_service import RAGEvalService

    yaml_content = """
test_cases:
  - query: "What is X?"
    expected_source: "doc.pdf"
    expected_answer_contains: ["X"]
  - query: "Who is Y?"
    expected_source: null
    expected_answer_contains: []
"""
    p = tmp_path / "test_cases.yaml"
    p.write_text(yaml_content)

    cases = RAGEvalService.load_test_cases(str(p))
    assert len(cases) == 2
    assert cases[0]["query"] == "What is X?"
    assert cases[0]["expected_source"] == "doc.pdf"
