"""
Tests for `services.knowledge_tool.knowledge_search`.

Moved from `test_internal_tools.py::TestKnowledgeSearch` in the
Phase 1 W4 internal-tools split. The RAG-based knowledge search tool
stays on the platform (pure DB + RAGService), while the rest of
`InternalToolService` (room resolution, HA media, DLNA, BLE presence,
radio) moved into `ha_glue/services/internal_tools.py`.
"""

import sys
from contextlib import asynccontextmanager
from datetime import date
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Imported so `patch("services.document_fact_retrieval.DocumentFactRetrieval")`
# can resolve the submodule (knowledge_tool imports it lazily inside the
# flag-gated fact path, so it isn't otherwise loaded at test-collection time).
import services.document_fact_retrieval  # noqa: F401
from services.knowledge_tool import knowledge_search

# ============================================================================
# Helpers
# ============================================================================


def _stub_db_and_rag_modules():
    """Guarantee `services.database` and `services.rag_service` are importable.

    The platform modules are real but depend on asyncpg + pgvector which
    aren't installed in the minimal test env. We stub them so `patch()`
    targeting `services.database.AsyncSessionLocal` and
    `services.rag_service.RAGService` works under `create=True`.
    """
    added: list[str] = []
    for mod_name in ("services.database", "services.rag_service"):
        if mod_name not in sys.modules:
            sys.modules[mod_name] = ModuleType(mod_name)
            added.append(mod_name)
    return added


def _teardown_stubs(added: list[str]) -> None:
    for mod_name in added:
        sys.modules.pop(mod_name, None)


# ============================================================================
# Tests
# ============================================================================


class TestKnowledgeSearch:
    """Test `services.knowledge_tool.knowledge_search`."""

    @pytest.mark.unit
    async def test_returns_results(self):
        """Successful RAG search returns formatted context."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[
            {
                "chunk": {"content": "Rechnung Am Birkenhain 20 vom 15.03.2022"},
                "document": {"filename": "rechnung_2022_03.pdf"},
                "similarity": 0.85,
            },
            {
                "chunk": {"content": "Nebenkostenabrechnung 2022"},
                "document": {"filename": "nebenkosten_2022.pdf"},
                "similarity": 0.78,
            },
        ])

        mock_db = AsyncMock()

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                result = await knowledge_search({"query": "Rechnungen 2022 Am Birkenhain"})
        finally:
            _teardown_stubs(stubs)

        assert result["success"] is True
        assert result["data"]["results_count"] == 2
        assert "rechnung_2022_03.pdf" in result["data"]["context"]
        assert "nebenkosten_2022.pdf" in result["data"]["context"]
        mock_rag.search.assert_called_once_with(
            query="Rechnungen 2022 Am Birkenhain", top_k=None, user_id=None,
            knowledge_base_id=None,
        )

    @pytest.mark.unit
    async def test_chunk_cap_follows_setting(self, monkeypatch):
        """The per-chunk char cap in the context block is configurable
        (knowledge_context_chunk_chars) so a large-context deployment can pass
        retrieved chunks to the agent uncut."""
        long_content = "A" * 900
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[
            {
                "chunk": {"content": long_content},
                "document": {"filename": "doc.pdf"},
                "similarity": 0.9,
            },
        ])

        mock_db = AsyncMock()

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        monkeypatch.setattr(
            "services.knowledge_tool.settings.knowledge_context_chunk_chars", 100
        )
        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                result = await knowledge_search({"query": "test"})
        finally:
            _teardown_stubs(stubs)

        context = result["data"]["context"]
        assert "A" * 100 in context
        assert "A" * 101 not in context

    @pytest.mark.unit
    async def test_returns_structured_sources(self):
        """Results carry a deduped, document-keyed `sources` list for the chat
        provenance-chips UI (filename, title, tier)."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[
            {
                "chunk": {"content": "chunk A1"},
                "document": {"id": 7, "filename": "rechnung.pdf", "title": "Rechnung März", "circle_tier": 2},
            },
            {  # second chunk of the SAME document → must dedupe to one source
                "chunk": {"content": "chunk A2"},
                "document": {"id": 7, "filename": "rechnung.pdf", "title": "Rechnung März", "circle_tier": 2},
            },
            {
                "chunk": {"content": "chunk B1"},
                "document": {"id": 9, "filename": "vertrag.pdf", "title": "Vertrag", "circle_tier": 0},
            },
        ])

        mock_db = AsyncMock()

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                result = await knowledge_search({"query": "x"})
        finally:
            _teardown_stubs(stubs)

        sources = result["data"]["sources"]
        assert [s["document_id"] for s in sources] == [7, 9]  # deduped, order-preserved
        assert sources[0] == {
            "document_id": 7, "filename": "rechnung.pdf", "title": "Rechnung März", "tier": 2,
        }
        assert sources[1]["tier"] == 0

    @pytest.mark.unit
    async def test_no_results_has_no_sources(self):
        """Empty search → no `sources` key (UI renders nothing)."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[])
        mock_db = AsyncMock()

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                result = await knowledge_search({"query": "nope"})
        finally:
            _teardown_stubs(stubs)

        assert "sources" not in result["data"]

    @pytest.mark.unit
    async def test_custom_top_k(self):
        """Custom top_k is forwarded to RAG search."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[
            {
                "chunk": {"content": "Test content"},
                "document": {"filename": "test.pdf"},
                "similarity": 0.9,
            },
        ])

        mock_db = AsyncMock()

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                result = await knowledge_search({"query": "test", "top_k": "30"})
        finally:
            _teardown_stubs(stubs)

        assert result["success"] is True
        mock_rag.search.assert_called_once_with(query="test", top_k=30, user_id=None, knowledge_base_id=None)

    @pytest.mark.unit
    async def test_no_results(self):
        """Empty RAG results return empty_result flag."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[])

        mock_db = AsyncMock()

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                result = await knowledge_search({"query": "nonexistent document"})
        finally:
            _teardown_stubs(stubs)

        assert result["success"] is True
        assert result.get("empty_result") is True
        assert result["data"]["results_count"] == 0

    @pytest.mark.unit
    async def test_missing_query(self):
        """Missing query returns error."""
        result = await knowledge_search({})
        assert result["success"] is False
        assert "required" in result["message"]

    @pytest.mark.unit
    async def test_empty_query(self):
        """Empty/whitespace-only query returns error."""
        result = await knowledge_search({"query": "  "})
        assert result["success"] is False
        assert "required" in result["message"]

    @pytest.mark.unit
    async def test_exception(self):
        """RAG service exception returns clean error."""
        mock_db = AsyncMock()

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(side_effect=RuntimeError("DB connection failed"))

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                result = await knowledge_search({"query": "test"})
        finally:
            _teardown_stubs(stubs)

        assert result["success"] is False
        assert "error" in result["message"].lower()


# ============================================================================
# Schicht A fact wiring (internal.knowledge_search folds document_facts in)
# ============================================================================


def _doc_title_row(id, generated_title, title, filename, circle_tier):
    return SimpleNamespace(
        id=id,
        generated_title=generated_title,
        title=title,
        filename=filename,
        circle_tier=circle_tier,
        # The row shape of `_visible_document_meta`'s SELECT.
        paperless_document_id=None,
        document_date=None,
        page_count=None,
    )


def _mock_db_with_title_rows(rows):
    """A mock DB whose ``execute(...).all()`` returns fact-source title rows.

    The RAG search is mocked separately (``mock_rag.search``); the only
    ``db.execute`` call in ``knowledge_search`` is the fact source-title lookup.
    """
    mock_db = AsyncMock()
    result_obj = MagicMock()
    result_obj.all.return_value = rows
    mock_db.execute = AsyncMock(return_value=result_obj)
    return mock_db


class TestKnowledgeSearchFacts:
    """`internal.knowledge_search` folds circle-filtered Schicht A facts into the
    context + provenance chips when `schicht_a_extraction_enabled` is on."""

    @pytest.mark.unit
    async def test_facts_injected_and_fact_only_doc_gets_chip(self):
        """A fact from a document with NO chunk hit is injected into the FAKTEN
        block AND gets its own source chip."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[
            {"chunk": {"content": "chunk of doc 7"},
             "document": {"id": 7, "filename": "vertrag.pdf", "title": "Vertrag", "circle_tier": 0}},
        ])
        facts = [
            {"document_id": 42, "category": "identifier", "kind": "steuernummer",
             "value": "114/5876/5293", "normalized_value": "11458765293",
             "obligation_date": None, "amount_value": None, "amount_currency": None},
        ]
        mock_fact_retrieval = MagicMock()
        mock_fact_retrieval.search = AsyncMock(return_value=facts)

        mock_db = _mock_db_with_title_rows([
            _doc_title_row(42, "Steuerbescheid 2023", None, "bescheid.pdf", 0),
        ])

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True), \
                 patch("services.knowledge_tool.settings.schicht_a_extraction_enabled", True), \
                 patch("services.document_fact_retrieval.DocumentFactRetrieval",
                       return_value=mock_fact_retrieval, create=True):
                result = await knowledge_search({"query": "steuernummer"})
        finally:
            _teardown_stubs(stubs)

        assert result["success"] is True
        data = result["data"]
        assert data["facts_count"] == 1
        assert data["results_count"] == 1
        assert "FAKTEN" in data["context"]
        assert "steuernummer: 114/5876/5293" in data["context"]
        assert "Steuerbescheid 2023" in data["context"]  # fact source title
        assert "PASSAGEN" in data["context"]  # chunk passages still present
        # Both the chunk source (7) and the fact-only source (42) get a chip.
        assert [s["document_id"] for s in data["sources"]] == [7, 42]
        assert data["sources"][1]["title"] == "Steuerbescheid 2023"
        assert data["facts"][0]["kind"] == "steuernummer"
        mock_fact_retrieval.search.assert_called_once()

    @pytest.mark.unit
    async def test_facts_without_any_chunks_still_succeed(self):
        """Facts present but zero chunk hits → success (not empty_result)."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[])
        facts = [
            {"document_id": 5, "category": "obligation", "kind": "zahlungsfrist",
             "value": "Stromabschlag", "normalized_value": None,
             "obligation_date": "2026-03-15", "amount_value": 89.5, "amount_currency": "EUR"},
        ]
        mock_fact_retrieval = MagicMock()
        mock_fact_retrieval.search = AsyncMock(return_value=facts)

        mock_db = _mock_db_with_title_rows([
            _doc_title_row(5, None, "Stadtwerke Rechnung", "sw.pdf", 2),
        ])

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True), \
                 patch("services.knowledge_tool.settings.schicht_a_extraction_enabled", True), \
                 patch("services.document_fact_retrieval.DocumentFactRetrieval",
                       return_value=mock_fact_retrieval, create=True):
                result = await knowledge_search({"query": "wann muss ich zahlen"})
        finally:
            _teardown_stubs(stubs)

        assert result["success"] is True
        assert result.get("empty_result") is not True
        data = result["data"]
        assert data["results_count"] == 0
        assert data["facts_count"] == 1
        assert data["context"].startswith("FAKTEN")
        assert "PASSAGEN" not in data["context"]
        assert "Frist 2026-03-15" in data["context"]
        assert "Betrag 89.5 EUR" in data["context"]
        assert [s["document_id"] for s in data["sources"]] == [5]

    @pytest.mark.unit
    async def test_fact_doc_overlapping_chunk_is_not_double_chipped(self):
        """A fact whose document already produced a chunk chip does not add a
        second chip (deduped by document_id)."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[
            {"chunk": {"content": "chunk of doc 7"},
             "document": {"id": 7, "filename": "bescheid.pdf", "title": "Bescheid", "circle_tier": 0}},
        ])
        facts = [
            {"document_id": 7, "category": "identifier", "kind": "iban",
             "value": "DE12...", "normalized_value": "DE12",
             "obligation_date": None, "amount_value": None, "amount_currency": None},
        ]
        mock_fact_retrieval = MagicMock()
        mock_fact_retrieval.search = AsyncMock(return_value=facts)
        mock_db = _mock_db_with_title_rows([
            _doc_title_row(7, None, "Bescheid", "bescheid.pdf", 0),
        ])

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True), \
                 patch("services.knowledge_tool.settings.schicht_a_extraction_enabled", True), \
                 patch("services.document_fact_retrieval.DocumentFactRetrieval",
                       return_value=mock_fact_retrieval, create=True):
                result = await knowledge_search({"query": "iban"})
        finally:
            _teardown_stubs(stubs)

        data = result["data"]
        assert [s["document_id"] for s in data["sources"]] == [7]  # not [7, 7]
        assert "iban: DE12..." in data["context"]

    @pytest.mark.unit
    async def test_fact_from_nonvisible_document_leaks_no_title_or_chip(self):
        """A tier-overridden fact whose PARENT document the asker can't see (the
        document is circle-filtered out of the title lookup) must NOT leak the
        document's title/filename: generic 'Dokument {id}' Quelle, and NO chip."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[
            {"chunk": {"content": "chunk of doc 7"},
             "document": {"id": 7, "filename": "vertrag.pdf", "title": "Vertrag", "circle_tier": 0}},
        ])
        facts = [
            # visible doc 7 (also a chunk hit)
            {"document_id": 7, "category": "identifier", "kind": "iban",
             "value": "DE12", "normalized_value": "DE12",
             "obligation_date": None, "amount_value": None, "amount_currency": None},
            # public-override fact on PRIVATE doc 99 — asker sees the fact, not the doc
            {"document_id": 99, "category": "universal", "kind": "issuer",
             "value": "Finanzamt", "normalized_value": None,
             "obligation_date": None, "amount_value": None, "amount_currency": None},
        ]
        mock_fact_retrieval = MagicMock()
        mock_fact_retrieval.search = AsyncMock(return_value=facts)
        # The circle-filtered doc query returns ONLY doc 7 — doc 99 (private) is
        # excluded, so its title/filename never enters doc_meta.
        mock_db = _mock_db_with_title_rows([
            _doc_title_row(7, None, "Vertrag", "vertrag.pdf", 0),
        ])

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True), \
                 patch("services.knowledge_tool.settings.schicht_a_extraction_enabled", True), \
                 patch("services.document_fact_retrieval.DocumentFactRetrieval",
                       return_value=mock_fact_retrieval, create=True):
                result = await knowledge_search({"query": "issuer"}, user_id=500)
        finally:
            _teardown_stubs(stubs)

        data = result["data"]
        # The private document's title/filename must NOT appear anywhere.
        assert "geheim" not in data["context"].lower()
        assert all("geheim" not in (s.get("title") or "").lower() for s in data["sources"])
        # The fact itself IS surfaced (it's circle-visible), under a generic Quelle.
        assert "issuer: Finanzamt" in data["context"]
        assert "Dokument 99" in data["context"]
        # Only the visible doc (7) gets a chip; the private doc (99) does not.
        assert [s["document_id"] for s in data["sources"]] == [7]

    @pytest.mark.unit
    async def test_fact_retrieval_failure_is_swallowed(self):
        """A fact-retrieval exception never fails the chunk-based answer."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[
            {"chunk": {"content": "chunk"}, "document": {"id": 1, "filename": "a.pdf"}},
        ])
        mock_fact_retrieval = MagicMock()
        mock_fact_retrieval.search = AsyncMock(side_effect=RuntimeError("fts blew up"))
        mock_db = AsyncMock()

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True), \
                 patch("services.knowledge_tool.settings.schicht_a_extraction_enabled", True), \
                 patch("services.document_fact_retrieval.DocumentFactRetrieval",
                       return_value=mock_fact_retrieval, create=True):
                result = await knowledge_search({"query": "x"})
        finally:
            _teardown_stubs(stubs)

        assert result["success"] is True
        assert result["data"]["facts_count"] == 0
        assert result["data"]["results_count"] == 1


# ============================================================================
# A document without title and filename: no invented title for the CLIENT
# ============================================================================


class TestUntitledDocumentSources:
    """The chip label of a nameless document is the frontend's to build (i18n).
    The source therefore carries an EMPTY title -- never a German "Dokument N"
    made up by the backend. The text the MODEL reads keeps its German label."""

    @pytest.mark.unit
    async def test_a_chunk_hit_without_title_and_filename_has_an_empty_title(self):
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[
            {"chunk": {"content": "chunk"},
             "document": {"id": 7, "filename": "", "title": None, "circle_tier": 2}},
        ])

        @asynccontextmanager
        async def mock_session():
            yield AsyncMock()

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                result = await knowledge_search({"query": "x"})
        finally:
            _teardown_stubs(stubs)

        assert result["data"]["sources"] == [
            {"document_id": 7, "filename": "", "title": "", "tier": 2},
        ]

    @pytest.mark.unit
    async def test_a_fact_only_document_without_a_name_has_an_empty_title(self):
        """... while the FAKTEN line the model reads still names its source."""
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[])
        facts = [
            {"document_id": 42, "category": "identifier", "kind": "steuernummer",
             "value": "114/5876/5293", "normalized_value": "11458765293",
             "obligation_date": None, "amount_value": None, "amount_currency": None},
        ]
        mock_fact_retrieval = MagicMock()
        mock_fact_retrieval.search = AsyncMock(return_value=facts)
        mock_db = _mock_db_with_title_rows([_doc_title_row(42, None, None, "", 0)])

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True), \
                 patch("services.knowledge_tool.settings.schicht_a_extraction_enabled", True), \
                 patch("services.document_fact_retrieval.DocumentFactRetrieval",
                       return_value=mock_fact_retrieval, create=True):
                result = await knowledge_search({"query": "steuernummer"})
        finally:
            _teardown_stubs(stubs)

        data = result["data"]
        assert data["sources"] == [{"document_id": 42, "filename": "", "title": "", "tier": 0}]
        # Model-facing text: German by rule, and it must still say WHICH document.
        assert "Dokument 42" in data["context"]


class TestKnowledgeSearchDateWindow:
    """A period is passed as date_from/date_to (document date) or added_* (upload)."""

    @pytest.mark.unit
    async def test_nothing_found_inside_a_window_names_the_window(self):
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[])
        mock_db = _mock_db_with_title_rows([])

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                inside = await knowledge_search({"query": "Versicherung", "date_from": "2025-01-01"})
                without = await knowledge_search({"query": "Versicherung"})
        finally:
            _teardown_stubs(stubs)
        assert inside.get("empty_result") is True
        assert inside["data"]["date_window"] == {"date_from": "2025-01-01"}
        assert "date_window" not in without["data"]

    @pytest.mark.unit
    async def test_invalid_date_is_reported_and_nothing_is_searched(self):
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[])
        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                result = await knowledge_search({"query": "Versicherung", "date_from": "2025"})
        finally:
            _teardown_stubs(stubs)
        assert result["success"] is False
        assert "date_from" in result["message"] and "YYYY-MM-DD" in result["message"]
        mock_rag.search.assert_not_called()

    @pytest.mark.unit
    async def test_window_is_passed_and_hits_carry_their_date(self, monkeypatch):
        from services.document_date_window import DocumentDateWindow
        from utils.config import settings

        monkeypatch.setattr(settings, "schicht_a_extraction_enabled", False)
        mock_rag = MagicMock()
        mock_rag.search = AsyncMock(return_value=[
            {"chunk": {"content": "Gebaeudeversicherung Beitrag"},
             "document": {"id": 11, "filename": "police.pdf"}, "similarity": 0.9},
            {"chunk": {"content": "Sturmschaden Meldung"},
             "document": {"id": 12, "filename": "scan.pdf"}, "similarity": 0.8},
        ])
        mock_db = _mock_db_with_title_rows([
            SimpleNamespace(id=11, generated_title=None, title=None, filename="police.pdf",
                            circle_tier=0, paperless_document_id=None,
                            document_date=date(2025, 3, 4), page_count=1),
            SimpleNamespace(id=12, generated_title=None, title=None, filename="scan.pdf",
                            circle_tier=0, paperless_document_id=None, document_date=None,
                            page_count=1),
        ])

        @asynccontextmanager
        async def mock_session():
            yield mock_db

        stubs = _stub_db_and_rag_modules()
        try:
            with patch("services.database.AsyncSessionLocal", mock_session, create=True), \
                 patch("services.rag_service.RAGService", return_value=mock_rag, create=True):
                result = await knowledge_search({
                    "query": "Versicherung Feuer Wasser Sturm",
                    "date_from": "2025-01-01", "date_to": "2025-12-31",
                })
        finally:
            _teardown_stubs(stubs)

        assert result["success"] is True
        window = mock_rag.search.call_args.kwargs["window"]
        assert window == DocumentDateWindow(
            date_from=date(2025, 1, 1),
            date_to=date(2025, 12, 31),
        )
        context = result["data"]["context"]
        assert "[police.pdf · Dokumentdatum 2025-03-04]" in context
        assert "[scan.pdf · Datum unbekannt]" in context
        assert result["data"]["date_window"] == {"date_from": "2025-01-01", "date_to": "2025-12-31"}


@pytest.mark.unit
async def test_a_picked_knowledge_base_scopes_the_passage_search():
    """The base picked next to the knowledge switch reaches the search as a
    keyword of the dispatcher; the same name inside the model's parameters is
    not read."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from services.knowledge_tool import knowledge_search

    rag = MagicMock()
    rag.search = AsyncMock(return_value=[])
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=MagicMock())
    session.__aexit__ = AsyncMock(return_value=False)
    with patch("services.database.AsyncSessionLocal", return_value=session), \
         patch("services.rag_service.RAGService", return_value=rag):
        await knowledge_search({"query": "x", "knowledge_base_id": 99}, user_id=3, knowledge_base_id=7)

    assert rag.search.await_args.kwargs["knowledge_base_id"] == 7

