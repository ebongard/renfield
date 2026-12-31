"""
RAG Service - Retrieval Augmented Generation

Handles document ingestion, embedding generation, similarity search,
and context preparation for LLM queries.
"""
import asyncio
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from loguru import logger
from sqlalchemy import Select, delete, exists, func, nulls_last, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

# Chunk types the KG hook never sees: Docling flattens table cells into
# repetitive "field = value. field = value." text that confuses the LLM and
# produces hallucinated entities. Entity-rich information (names, addresses,
# organisations) is in text/paragraph chunks. Schicht A reads field_text instead,
# which still carries the tables.
_KG_SKIP_TYPES = frozenset({"table", "code", "formula"})

# Languages with dedicated extraction-prompt variants (Schicht A + KG hooks).
# A detected language outside this set falls back to settings.default_language
# so a hook never selects a prompt it doesn't have.
_SUPPORTED_EXTRACTION_LANGS = frozenset({"de", "en"})


def detect_document_language(field_text: str, default: str) -> str:
    """Best-effort detect the language of an ingested document's text.

    Renfield stores no per-document language, so the ``post_document_ingest``
    consumers (Schicht A field extraction, KG extraction) otherwise always run
    under ``settings.default_language`` — extracting a non-default-language doc
    under the wrong prompt. Detect from the field text and clamp to the
    languages that actually have prompt variants; fall back to ``default`` on
    short text or any detector error (langdetect is best-effort, never fatal).
    """
    text = (field_text or "").strip()
    if len(text) < 50:  # too little signal — detection would be noise
        return default
    try:
        from langdetect import DetectorFactory, detect
        from langdetect.lang_detect_exception import LangDetectException

        DetectorFactory.seed = 0  # deterministic output (langdetect is RNG-seeded)
        try:
            code = detect(text[:2000])
        except LangDetectException:
            return default
    except Exception:  # import failure / unexpected — never break ingestion
        return default
    return code if code in _SUPPORTED_EXTRACTION_LANGS else default


async def stored_kg_chunks(db: AsyncSession, document_id: int) -> list[str]:
    """The entity-rich chunks of a stored document, in order: what the KG hook
    reads (``_KG_SKIP_TYPES`` left out). Used where the chain is re-run without
    a fresh ingest (catch-up sweep, #1827; re-derivation after an addressee
    move, #1850)."""
    rows = await db.execute(
        select(DocumentChunk.content)
        .where(
            DocumentChunk.document_id == document_id,
            or_(
                DocumentChunk.chunk_type.is_(None),
                DocumentChunk.chunk_type.notin_(_KG_SKIP_TYPES),
            ),
        )
        .order_by(DocumentChunk.chunk_index, DocumentChunk.id)
    )
    return [c for (c,) in rows.all() if c]


async def probe_embedding_endpoint() -> bool:
    """One small embedding request; True when the endpoint answers. Silent on
    purpose — the worker's circuit breaker logs only its state changes."""
    try:
        client = get_embed_client()
        await asyncio.wait_for(
            client.embeddings(model=settings.ollama_embed_model, prompt="ping"),
            timeout=settings.rag_embedding_timeout,
        )
        return True
    except Exception:
        return False


async def settle_failed_reindex(
    db: AsyncSession, document_id: int, error_message: str,
) -> None:
    """Settle a document whose reindex failed (#1831): back to ``completed``
    when it still has (its old) chunks — it stays findable — else ``failed``.

    Only touches a row still in flight (``pending``/``processing``); a row the
    pipeline already settled is left alone. Shared by ``RAGService`` and the
    document worker, which settles a reindex that failed before or outside the
    pipeline (poison quarantine, a terminal error the pipeline could not
    record).
    """
    doc = await db.get(Document, document_id)
    if doc is None or doc.status not in (DOC_STATUS_PENDING, DOC_STATUS_PROCESSING):
        return
    has_chunks = (
        await db.execute(select(exists().where(DocumentChunk.document_id == document_id)))
    ).scalar()
    doc.status = DOC_STATUS_COMPLETED if has_chunks else DOC_STATUS_FAILED
    doc.error_message = error_message[:2000]
    await db.commit()


class EmbeddingFailedError(Exception):
    """A chunk embedding failed; ``__cause__`` is the original error.

    The document worker unwraps it to classify the cause (retryable vs
    terminal) and, for a retryable one, pauses consumption until the embedding
    endpoint answers again (circuit breaker) instead of re-OCRing in a loop.
    """


def _raise_embedding_failures(doc_id: int, results: list[Any]) -> None:
    """Fail the document when any chunk embedding failed (#1825).

    Until #1825 a failed embedding (timeouts included) became a dropped chunk,
    and the document went ``completed`` with chunks missing — and the worker's
    completed-ingest guard then blocked every retry. Now the FIRST error is
    raised as ``EmbeddingFailedError`` (cause = the original) so the worker
    decides: retryable → the entry stays in the PEL and the worker pauses until
    the endpoint is back; terminal → ``failed``. The gather ran with
    ``return_exceptions=True`` so every embedding finished before this runs —
    nothing keeps running against the embedding host behind the error.
    """
    errors = [r for r in results if isinstance(r, BaseException)]
    if not errors:
        return
    logger.warning(
        f"doc {doc_id}: {len(errors)} of {len(results)} chunk embeddings failed "
        f"(first: {type(errors[0]).__name__}: {error_text_without_content(errors[0])}) "
        f"— the document is not completed"
    )
    raise EmbeddingFailedError(
        f"{len(errors)} of {len(results)} chunk embeddings failed"
    ) from errors[0]


#: Phrases an embedding server uses when the input exceeds its context
#: (Ollama: "input length exceeds the context length"; llama-server: "input is
#: too large to process", "exceeds the available context size"; OpenAI-style:
#: "maximum context length"). Matched case-insensitively on the error text.
_CONTEXT_OVERFLOW_MARKERS = (
    "context length", "context size", "context window", "too large to process",
    "too many tokens", "input is too long", "exceeds the maximum",
)
#: Below this a part is not halved any further on an overflow error.
_MIN_EMBED_PART_CHARS = 200


def _is_context_overflow(exc: BaseException) -> bool:
    text_ = str(exc).lower()
    return any(marker in text_ for marker in _CONTEXT_OVERFLOW_MARKERS)


def split_for_embedding(text_: str, max_chars: int) -> list[str]:
    """Cut ``text_`` into parts of at most ``max_chars``, at whitespace where
    possible, losing nothing: ``"".join`` of the parts' content (whitespace at
    the cuts aside) is the input. A single word longer than ``max_chars`` is
    cut hard."""
    if len(text_) <= max_chars:
        return [text_]
    parts: list[str] = []
    rest = text_
    while len(rest) > max_chars:
        cut = rest.rfind("\n", 0, max_chars + 1)
        if cut < max_chars // 2:
            cut = rest.rfind(" ", 0, max_chars + 1)
        if cut < max_chars // 2:
            cut = max_chars
        parts.append(rest[:cut])
        rest = rest[cut:].lstrip()
    if rest:
        parts.append(rest)
    return parts


def mean_embedding(vectors: list[list[float]]) -> list[float]:
    """Mean of the part embeddings, L2-normalised (cosine is what retrieval
    compares, so a pooled vector keeps the scale of a single one)."""
    if len(vectors) == 1:
        return vectors[0]
    dim = len(vectors[0])
    mean = [sum(v[i] for v in vectors) / len(vectors) for i in range(dim)]
    norm = sum(x * x for x in mean) ** 0.5
    return [x / norm for x in mean] if norm else mean
from sqlalchemy.orm import selectinload

from models.database import (
    ATOM_TYPE_KB_DOCUMENT,
    DOC_STATUS_COMPLETED,
    DOC_STATUS_FAILED,
    DOC_STATUS_PENDING,
    DOC_STATUS_PROCESSING,
    DOC_STATUS_SPLIT_ARCHIVED,
    EMBEDDING_DIMENSION,
    Atom,
    Document,
    DocumentChunk,
    DocumentFact,
    KnowledgeBase,
)
from services.atom_owner import AtomOwnerResolverMixin
from services.document_processing_history import (
    DocumentProcessingHistoryService,
    ProcessingTrigger,
)
from services.document_processor import DocumentProcessor
from utils.config import settings
from utils.llm_client import get_embed_client
from utils.log_safety import error_text_without_content, logged_content

if TYPE_CHECKING:  # pragma: no cover - imports only needed for type hints
    from services.progress import DocumentProgress


class _ProcessorFailed(Exception):
    """Internal sentinel for the Docling soft-failure path. Re-raised inside
    ``process_existing_document``'s ``history.track()`` block so the history
    row closes as ``failed``, then swallowed at the outer return to preserve
    the legacy contract (handled processor failure → return None)."""


class DuplicateDocumentError(Exception):
    """A document with the same ``(file_hash, knowledge_base_id)`` already
    exists — surfaced as a ``uq_documents_file_hash_kb`` IntegrityError from a
    concurrent insert. Carries the winning row (may be ``None`` if it could
    not be re-fetched). Raised by :meth:`RAGService.create_document_record_safe`
    so every caller (the upload route and the folder-ingest bridge) handles the
    race in exactly one place (D3)."""

    def __init__(self, winner: "Document | None"):
        self.winner = winner
        super().__init__("duplicate document")


def _remove_file(path: str | None, document_id: int) -> None:
    """Removal of a document's file once its rows are committed.

    The rows are gone at this point, so a file that cannot be removed is an
    orphan on the volume that nothing references any more: ERROR, with the
    document id and the path, so it can be found and removed by hand."""
    try:
        if path and os.path.exists(path):
            os.remove(path)
            logger.info(f"File deleted: {path}")
    except Exception as e:
        logger.error(
            f"Could not delete the file of deleted document {document_id}: {path} ({e})"
        )


class DocumentBusyError(ValueError):
    """A document that is still being processed (or is part of a PDF split) cannot
    be moved: the worker writes its chunks and facts at the tier and owner it read
    at the start, so a move in between would be overwritten or half-applied."""


# A document may be moved only in a terminal state: completed, failed, or the
# archived combined original of an executed PDF split.
MOVABLE_STATUSES = frozenset(
    {DOC_STATUS_COMPLETED, DOC_STATUS_FAILED, DOC_STATUS_SPLIT_ARCHIVED}
)


def move_changes_owner(owners: frozenset[int], target_kb_owner: int | None) -> bool:
    """Whether filing a document with these ``owners`` into a KB owned by
    ``target_kb_owner`` changes who reads it as owner.

    ``owners`` = every user with a claim to own the document (the atom owner
    AND the KB owner; only the KB owner reads it as owner since #1469, see
    :meth:`RAGService.document_owners`). After the move exactly the target KB's
    owner is owner, so anything else is a change. An ownerless target KB counts as
    a change as well: nobody reads it as KB owner afterwards, and the content
    leaves the KB owner's hands. The move route's gate (#1462) and
    ``RAGService.move_documents`` (#1460) both decide by this.
    """
    return target_kb_owner is None or owners != frozenset({target_kb_owner})


class RAGService(AtomOwnerResolverMixin):
    """
    RAG service for document-based queries.

    Provides:
    - document ingestion (upload, parsing, chunking, embedding)
    - similarity search (vector-based)
    - context generation for LLM queries
    - document and knowledge-base management
    """

    def __init__(self, db: AsyncSession):
        """
        Initializes the RAG service.

        Args:
            db: AsyncSession for database operations
        """
        self.db = db
        self.processor = DocumentProcessor()
        self.history = DocumentProcessingHistoryService(db)
        self._ollama_client = None

    def _atom_service(self):
        """Lazy AtomService bound to the same DB session."""
        from services.atom_service import AtomService
        return AtomService(self.db)

    async def _get_ollama_client(self):
        """Lazy initialization of the Ollama client"""
        if self._ollama_client is None:
            self._ollama_client = get_embed_client()
        return self._ollama_client

    # ==========================================================================
    # Embedding Generation
    # ==========================================================================

    async def embed_chunk_text(self, text: str) -> list[float]:
        """Embedding for a chunk of ANY length (#1825 review): a text longer than
        ``RAG_EMBED_MAX_CHARS`` is embedded in parts and the vectors pooled
        (``mean_embedding``), and a part the server still rejects as too long
        for its context is halved and retried. The stored chunk keeps its full
        text — nothing is dropped; an oversized chunk can no longer fail a
        document deterministically, nor be truncated by the server unseen.
        """
        parts = split_for_embedding(text, settings.rag_embed_max_chars)
        vectors = [await self._embed_part(part) for part in parts]
        return mean_embedding(vectors)

    async def _embed_part(self, text: str) -> list[float]:
        try:
            return await self.get_embedding(text)
        except Exception as e:
            if not _is_context_overflow(e) or len(text) < 2 * _MIN_EMBED_PART_CHARS:
                raise
            halves = split_for_embedding(text, (len(text) + 1) // 2)
            logger.info(
                f"embedding input over the server's context ({len(text)} chars) — "
                f"embedding it in {len(halves)} parts"
            )
            return mean_embedding([await self._embed_part(h) for h in halves])

    async def get_embedding(self, text: str) -> list[float]:
        """
        Generates an embedding for the text with Ollama.

        Args:
            text: Text to embed

        Returns:
            A list of floats (dimensions depend on the embedding model)

        Raises:
            asyncio.TimeoutError: when Ollama does not answer within rag_embedding_timeout
            Exception: on connection problems with Ollama
        """
        try:
            client = await self._get_ollama_client()
            response = await asyncio.wait_for(
                client.embeddings(
                    model=settings.ollama_embed_model,
                    prompt=text
                ),
                timeout=settings.rag_embedding_timeout,
            )
            # ollama>=0.4.0 uses Pydantic models with .embedding attribute
            return response.embedding
        except TimeoutError:
            logger.error(f"Embedding timeout after {settings.rag_embedding_timeout}s")
            raise
        except Exception as e:
            logger.error(f"Error generating the embedding: {type(e).__name__}: {error_text_without_content(e)}")
            raise

    # ==========================================================================
    # Contextual Retrieval (LLM-generated context prefix per chunk)
    # ==========================================================================

    async def _generate_context_prefix(self, chunk_text: str, doc_summary: str) -> str | None:
        """Generate a 1-2 sentence context prefix for a chunk using LLM.

        The prefix describes what the chunk is about and where it comes from,
        so the embedding captures document-level context (Anthropic's Contextual
        Retrieval approach, ~49% fewer retrieval failures).
        """
        if not settings.rag_contextual_retrieval:
            return None

        prompt = (
            "Beschreibe in 1-2 kurzen Sätzen, worum es in diesem Textabschnitt geht "
            "und aus welchem Dokument er stammt. Nur die Beschreibung, keine Einleitung.\n\n"
            f"Dokument: {doc_summary[:500]}\n\n"
            f"Textabschnitt:\n{chunk_text[:800]}\n\n"
            "Kontext:"
        )
        try:
            # ``chat`` — not ``generate``: the OpenAI-compatible default
            # client (production) has no ``generate``, and the broad except
            # below turned that into a per-chunk warning with contextual
            # retrieval silently off. The model follows the chat tier the
            # default client routes to.
            from utils.llm_client import (
                default_chat_model,
                extract_response_content,
                get_classification_chat_kwargs,
                get_default_client,
            )
            client = get_default_client()
            model = settings.rag_contextual_model or default_chat_model(settings.ollama_chat_model)
            response = await asyncio.wait_for(
                client.chat(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    options={"temperature": 0.1, "num_predict": 80},
                    **get_classification_chat_kwargs(model),
                ),
                timeout=settings.rag_embedding_timeout,
            )
            prefix = extract_response_content(response).strip()
            return prefix if prefix else None
        except Exception as e:
            logger.warning(f"Context prefix generation failed: {type(e).__name__}: {error_text_without_content(e)}")
            return None

    async def _contextualize_chunks(self, chunks: list[dict], doc_summary: str) -> list[dict]:
        """Add contextual prefixes to chunks for better embedding quality."""
        if not settings.rag_contextual_retrieval:
            return chunks

        sem = asyncio.Semaphore(3)  # Limit concurrent LLM calls

        async def _add_prefix(chunk_data):
            text = chunk_data.get("text", "")
            if not text or not text.strip():
                return chunk_data
            async with sem:
                prefix = await self._generate_context_prefix(text, doc_summary)
            if prefix:
                chunk_data.setdefault("metadata", {})["context_prefix"] = prefix
                chunk_data["text_for_embedding"] = f"{prefix}\n---\n{text}"
            else:
                chunk_data["text_for_embedding"] = text
            return chunk_data

        return await asyncio.gather(*[_add_prefix(cd) for cd in chunks])

    # ==========================================================================
    # Document Ingestion
    # ==========================================================================

    async def create_document_record(
        self,
        file_path: str,
        knowledge_base_id: int | None = None,
        filename: str | None = None,
        file_hash: str | None = None,
        owner_user_id_override: int | None = None,
        circle_tier_override: int | None = None,
        source: str | None = None,
    ) -> Document:
        """Insert a ``Document`` row with status=pending and return it.

        Used by the upload route to commit the row inside the HTTP request
        so the client immediately has an id to poll. The actual Docling +
        embedding work runs asynchronously in the document-worker via
        ``process_existing_document`` (#388). The ``ingest_document``
        wrapper still exists for callers that need synchronous ingestion
        (currently chat upload, reindex) — those run Docling in-process.

        Circles v2 (atoms-per-document): the atoms registry row is created
        here, at the same time as the Document, so every document that
        exists in the DB is access-controlled from the first commit. Chunks
        created later inherit ``circle_tier`` from the document.

        ``owner_user_id_override`` / ``circle_tier_override`` (D4): when set,
        they replace the KB-derived owner / default tier for the atoms row +
        the document's ``circle_tier``. The folder-ingest bridge passes the
        configured ``folder_ingest_target_user`` + ``folder_ingest_default_tier``
        so auto-filed documents are owned by the configured user at the
        configured tier regardless of the target KB. None preserves the legacy
        KB-derived behaviour (the upload route passes neither).
        """
        actual_filename = filename or os.path.basename(file_path)

        # Resolve KB owner + default tier for the atoms registration.
        kb_owner_id: int | None = None
        kb_default_tier = 0
        if knowledge_base_id is not None:
            kb_info = (await self.db.execute(
                select(KnowledgeBase.owner_id, KnowledgeBase.default_circle_tier)
                .where(KnowledgeBase.id == knowledge_base_id)
            )).first()
            if kb_info is not None:
                kb_owner_id = kb_info.owner_id
                kb_default_tier = int(kb_info.default_circle_tier or 0)

        # D4 overrides win over the KB-derived values when provided.
        if circle_tier_override is not None:
            kb_default_tier = int(circle_tier_override)
        if owner_user_id_override is not None:
            atom_owner: int | None = owner_user_id_override
        else:
            atom_owner = await self._resolve_owner_user_id(kb_owner_id)

        # Pre-create the atoms row so the Document.atom_id FK has a valid
        # target when the document INSERT fires. Skipped only in empty-users
        # dev setups (pre-bootstrap), which leaves doc.atom_id NULL on
        # SQLite test DBs — prod always has the bootstrap admin.
        atom_id: str | None = None
        atom_svc = self._atom_service()
        if atom_owner is not None:
            atom_id = await atom_svc.create_with_source(
                atom_type=ATOM_TYPE_KB_DOCUMENT,
                owner_user_id=atom_owner,
                tier=kb_default_tier,
            )

        doc = Document(
            file_path=file_path,
            filename=actual_filename,
            knowledge_base_id=knowledge_base_id,
            file_hash=file_hash,
            status=DOC_STATUS_PENDING,
            atom_id=atom_id,
            circle_tier=kb_default_tier,
            source=source,
        )
        self.db.add(doc)
        await self.db.commit()
        await self.db.refresh(doc)
        if atom_id is not None:
            await atom_svc.finalize_source_id(atom_id, doc.id)
            await self.db.commit()
        logger.info(
            f"Document created: ID={doc.id}, file={actual_filename}, "
            f"status=pending, atom_id={atom_id}, tier={kb_default_tier}"
        )
        return doc

    async def create_document_record_safe(
        self,
        *,
        file_path: str,
        knowledge_base_id: int | None = None,
        filename: str | None = None,
        file_hash: str | None = None,
        owner_user_id_override: int | None = None,
        circle_tier_override: int | None = None,
        source: str | None = None,
    ) -> Document:
        """:meth:`create_document_record` plus concurrent-hash-race handling.

        Shared by the upload route and the folder-ingest bridge so the
        ``uq_documents_file_hash_kb`` race lives in exactly one place (D3).
        On a concurrent insert of the same ``(file_hash, knowledge_base_id)``
        pair, rolls back and raises :class:`DuplicateDocumentError` carrying the
        winning row. Any other ``IntegrityError`` (FK / NOT NULL) is rolled back
        and re-raised so the caller can surface a genuine 500 rather than
        papering over it with a misleading duplicate.

        ``owner_user_id_override`` / ``circle_tier_override`` are forwarded to
        :meth:`create_document_record` (D4 owner/tier for folder-ingest).
        """
        try:
            return await self.create_document_record(
                file_path=file_path,
                knowledge_base_id=knowledge_base_id,
                filename=filename,
                file_hash=file_hash,
                owner_user_id_override=owner_user_id_override,
                circle_tier_override=circle_tier_override,
                source=source,
            )
        except IntegrityError as ie:
            orig_err = str(ie.orig) if ie.orig else str(ie)
            await self.db.rollback()
            if "uq_documents_file_hash_kb" not in orig_err:
                logger.error(f"Unexpected IntegrityError on Document insert: {error_text_without_content(ie)}")
                raise
            winner = (
                await self.db.execute(
                    select(Document).where(
                        Document.file_hash == file_hash,
                        Document.knowledge_base_id == knowledge_base_id,
                    )
                )
            ).scalar_one_or_none()
            logger.warning(
                f"Concurrent duplicate insert for hash "
                f"{(file_hash or '')[:16]}... (kb={knowledge_base_id}); "
                f"winner id={winner.id if winner else 'unknown'}"
            )
            raise DuplicateDocumentError(winner) from ie

    async def process_existing_document(
        self,
        document_id: int,
        force_ocr: bool = False,
        user_id: int | None = None,
        progress: "DocumentProgress | None" = None,
        trigger: ProcessingTrigger = ProcessingTrigger.INITIAL_INGEST,
        replace_chunks: bool = False,
    ) -> None:
        """Run the ingestion pipeline on an already-persisted Document.

        Transitions the row through pending → processing → completed/failed
        and publishes optional live progress (stage + page counters) to
        Redis via ``DocumentProgress`` for the frontend poll. Returns ``None``
        on both success and a handled Docling failure (row is updated in
        either case); re-raises for unexpected Python exceptions after
        marking the row failed, so the caller can log and the task queue
        can leave the entry un-ACKed for reclaim.

        A failed chunk embedding is such an exception (#1825): the document
        never reaches ``completed`` with chunks missing their vectors. The
        worker classifies the error (retryable → the entry stays in the PEL;
        terminal → ``failed``).

        ``replace_chunks`` (reindex, #1831): the document's existing chunks
        stay untouched until the new ones are written; the old ones are
        deleted in the SAME transaction that inserts the new ones and flips
        the row to ``completed``. On any failure that transaction is rolled
        back, the old chunks are intact, and the row goes back to
        ``completed`` (``failed`` only when there were no chunks to keep).

        Every call writes a ``document_processing_history`` row via
        ``self.history.track()``. ``trigger`` distinguishes initial ingest
        from user reindex from script purge — the operator script reads
        this column to scope its scan.
        """
        doc = await self.db.get(Document, document_id)
        if doc is None:
            raise ValueError(f"Document {document_id} not found")

        doc.status = DOC_STATUS_PROCESSING
        await self.db.commit()

        try:
            async with self.history.track(document_id, force_ocr, trigger) as hrow:
                try:
                    # Stage 1: parsing — Docling reads the file, OCRs if needed,
                    # produces chunks and metadata.
                    if progress is not None:
                        await progress.set_stage("parsing")
                    result = await self.processor.process_document(
                        doc.file_path, force_ocr=force_ocr
                    )

                    if result["status"] == "failed":
                        error_message = result.get("error") or "Unbekannter Fehler"
                        await self._record_processing_failure(
                            document_id, error_message, replace_chunks=replace_chunks,
                        )
                        logger.error(
                            f"Document processing failed: doc={document_id} "
                            f"error={logged_content(error_message)}"
                        )
                        # Docling soft-failure: trip the context manager into
                        # close_failure so the history row is marked failed too,
                        # then unwind to the outer return-None path that preserves
                        # the legacy "soft fail returns None" contract.
                        raise _ProcessorFailed(error_message)

                    # Metadata from the parsed doc.
                    metadata = result["metadata"]
                    doc.title = metadata.get("title")
                    doc.author = metadata.get("author")
                    doc.file_type = metadata.get("file_type")
                    doc.file_size = metadata.get("file_size")
                    doc.page_count = metadata.get("page_count")

                    # Stage 2: chunking + contextual-retrieval prefix generation.
                    if progress is not None:
                        await progress.set_stage("chunking")
                    chunks = result["chunks"]
                    field_text = result.get("field_text", "")
                    # field_text page by page (None when the processor cannot
                    # tell the pages): one extraction window per page.
                    field_pages = result.get("field_pages")
                    doc_summary = f"{doc.title or doc.filename}"
                    if chunks:
                        doc_summary += (
                            f" — {chunks[0]['text'][:300]}"
                            if chunks[0].get("text")
                            else ""
                        )
                    chunks = await self._contextualize_chunks(chunks, doc_summary)

                    # Stage 3: embedding generation + DB inserts.
                    if progress is not None:
                        await progress.set_stage("embedding")
                    sem = asyncio.Semaphore(5)
                    if settings.rag_parent_child_enabled:
                        chunk_objects = await self._ingest_parent_child(
                            doc.id, chunks, sem
                        )
                    else:
                        chunk_objects = await self._ingest_flat(doc.id, chunks, sem)

                    # Post-atoms-per-document (#pc20260423): chunks no longer carry
                    # their own atom_id. They inherit circle_tier from the parent
                    # Document — set here so retrieval's hot-path SQL filter (which
                    # reads document_chunks.circle_tier without a JOIN) stays valid
                    # even between document-level tier changes and the subsequent
                    # AtomService.update_tier cascade.
                    for chunk in chunk_objects:
                        chunk.circle_tier = int(doc.circle_tier or 0)

                    chunk_count = len(chunk_objects)
                    if chunk_objects:
                        self.db.add_all(chunk_objects)

                    if replace_chunks:
                        # Swap (#1831): flush the new rows to learn their ids,
                        # then delete every OTHER chunk of the document. Both
                        # statements commit together below — a reader sees the
                        # old set or the new one, never none. Old children go
                        # with their old parents (ON DELETE CASCADE) or by id.
                        await self.db.flush()
                        new_ids = [c.id for c in chunk_objects]
                        stale = delete(DocumentChunk).where(
                            DocumentChunk.document_id == doc.id
                        )
                        if new_ids:
                            stale = stale.where(DocumentChunk.id.notin_(new_ids))
                        await self.db.execute(stale)

                    doc.chunk_count = chunk_count

                    # Doc-level content embedding = mean of the chunk embeddings
                    # that have one (children in parent/child mode; all in flat).
                    # Backs the KB near-duplicate TEXT-similarity signal (#1170 P3);
                    # best-effort, Postgres-only (the column is a real vector there),
                    # np.mean like the speaker-centroid precedent.
                    try:
                        if self.db.bind is not None and self.db.bind.dialect.name == "postgresql":
                            embs = [
                                c.embedding for c in chunk_objects
                                if getattr(c, "embedding", None) is not None
                            ]
                            if embs:
                                import numpy as np
                                doc.content_embedding = np.mean(
                                    np.array(embs, dtype=float), axis=0
                                ).tolist()
                    except Exception as e:
                        logger.warning(f"content_embedding mean failed for doc {doc.id}: {error_text_without_content(e)}")

                    doc.status = DOC_STATUS_COMPLETED
                    doc.processed_at = datetime.now(UTC).replace(tzinfo=None)
                    # The chain for THIS run has not run yet (#1827); it sets
                    # the marker when it finishes.
                    doc.post_ingest_completed_at = None
                    await self.db.commit()

                    # Push a content-free "documents_changed" so the owner's open
                    # KB tabs refetch without polling/reload. Runs in the worker →
                    # publishes to Redis; the API pods' subscribers fan it out.
                    try:
                        from services.redis_client import get_redis
                        from services.user_events import (
                            emit_documents_changed,
                            resolve_document_owner,
                        )

                        # Prefer the document's ATOM owner (correct when an admin
                        # reindexes another user's doc); fall back to the
                        # triggering user for atom-less docs.
                        _owner = await resolve_document_owner(self.db, doc)
                        await emit_documents_changed(
                            get_redis(), reason="ingested",
                            owner_user_id=_owner if _owner is not None else user_id,
                            db=self.db, document=doc,
                        )
                    except Exception:
                        pass

                    # Record metrics on the history handle. The track() context
                    # manager UPDATEs the row to ``completed`` on clean exit.
                    hrow.chunks_produced = chunk_count
                    hrow.chunks_dropped = result.get("chunks_dropped_low_quality")
                    hrow.ocr_engine = result.get("ocr_engine")

                    # search_vector is a GENERATED STORED column (pc20260529) — the
                    # 6-way to_tsvector union over FTS_LANGUAGES is computed server-
                    # side on every INSERT/UPDATE of `content`. No app-side populate
                    # call needed; UPDATEs to a GENERATED column raise
                    # `ERROR: column "search_vector" can only be updated to DEFAULT`.
                    await self.db.refresh(doc)

                    kg_chunks = [
                        co.content
                        for co in chunk_objects
                        if co.content and co.chunk_type not in _KG_SKIP_TYPES
                    ]
                    await self._fire_post_ingest(
                        doc,
                        kg_chunks=kg_chunks,
                        field_text=field_text,
                        field_pages=field_pages,
                        user_id=user_id,
                        structured_facts=result.get("structured_facts"),
                        embedded_facts=result.get("embedded_facts"),
                    )

                    logger.info(
                        f"Document indexed: ID={doc.id}, chunks={chunk_count}"
                    )

                except _ProcessorFailed:
                    # Propagate to track() so history row is closed as failed,
                    # then the outer except catches and returns None.
                    raise
                except Exception as e:
                    logger.error(f"Error while indexing: {type(e).__name__}: {error_text_without_content(e)}")
                    try:
                        await self._record_processing_failure(
                            document_id, str(e), replace_chunks=replace_chunks,
                        )
                    except Exception as record_error:
                        # Keep the ORIGINAL error: the worker classifies it
                        # (retryable vs terminal) and records the state itself.
                        logger.error(
                            f"doc {document_id}: could not record the failure: "
                            f"{type(record_error).__name__}: {error_text_without_content(record_error)}"
                        )
                    raise
        except _ProcessorFailed:
            # Legacy contract preserved: handled Docling failure → return None.
            return

    async def _record_processing_failure(
        self, document_id: int, error_message: str, *, replace_chunks: bool,
    ) -> None:
        """Persist a failed processing run.

        Rolls back first: whatever the run had flushed (the parents of the
        parent/child layout, a half-built new chunk set) must not be committed
        along with the failed status. Without ``replace_chunks`` the row becomes
        ``failed``. With it (reindex, #1831) the old chunks are still there, so
        the row goes back to ``completed`` and stays findable; ``failed`` only
        when the document had no chunks to keep. ``error_message`` records the
        failed attempt either way.
        """
        await self.db.rollback()
        if replace_chunks:
            await settle_failed_reindex(self.db, document_id, error_message)
            return
        doc = await self.db.get(Document, document_id)
        if doc is None:
            return
        doc.status = DOC_STATUS_FAILED
        doc.error_message = error_message[:2000]
        await self.db.commit()

    async def _fire_post_ingest(
        self,
        doc: Document,
        *,
        kg_chunks: list[str],
        field_text: str,
        field_pages: list[str] | None,
        user_id: int | None,
        structured_facts: list | None = None,
        embedded_facts: list | None = None,
    ) -> None:
        """Start the ``post_document_ingest`` chain for a completed document.

        Fires whenever there is ANY text (#1826): a table-only invoice has no
        KG chunks but its field_text is exactly what Schicht A needs for facts,
        title and date. The KG hook skips an empty chunk list itself.
        Bounded, traced and drained by ``services.post_ingest_chain`` (#1827).
        """
        from services import post_ingest_chain

        if not kg_chunks and not (field_text or "").strip():
            # Nothing for any hook to read: the chain is trivially done.
            await self._mark_post_ingest_done(doc)
            return

        # Resolve the document's language from its text so the extraction
        # hooks pick the right prompt variant instead of always falling back
        # to settings.default_language.
        doc_lang = detect_document_language(field_text, settings.default_language)
        post_ingest_chain.schedule(
            doc.id,
            doc.processed_at,
            chunks=kg_chunks,
            # The ACTOR (uploader / whoever reindexes), not the owner. The KG
            # hook resolves the document's owner itself (#1752: KB owner, else
            # atom owner). Schicht A uses the atom owner where the document has
            # an atom and falls back to this actor; contact points use the atom
            # owner.
            user_id=user_id,
            # field_text = Docling/OCR ∪ raw text-layer union, for field
            # extractors (Schicht A). KG hook ignores it via **kwargs; it reads
            # entity-rich chunks, not fields.
            field_text=field_text,
            field_pages=field_pages,
            lang=doc_lang,
            # Ingest provenance (§2 D14): lets the Schicht-A hook skip meeting
            # transcripts. KG hook ignores it via **kwargs.
            source=doc.source,
            # Facts the processor read itself (an e-invoice's XML): Schicht A
            # stores them instead of asking the model. Absent otherwise.
            **({} if structured_facts is None else {"structured_facts": structured_facts}),
            # The same from an XML inside a PDF: they lead, the text adds the rest.
            **({} if embedded_facts is None else {"embedded_facts": embedded_facts}),
        )

    async def _mark_post_ingest_done(self, doc: Document) -> None:
        """Set the marker in THIS session — only the background chain, which
        outlives the session, writes it through its own
        (``post_ingest_chain.mark_done``)."""
        doc.post_ingest_completed_at = datetime.now(UTC).replace(tzinfo=None)
        await self.db.commit()

    async def rerun_post_ingest(self, document_id: int) -> bool:
        """Catch-up (#1827): re-run the chain of a completed document whose
        marker is NULL — its chain was lost to a rollout or a crash.

        field_text is not stored, so the file is parsed again (no chunks are
        written; the stored ones stay). The KG chunks come from the stored
        chunks. Returns True when the chain was started or found trivially
        done. A file that cannot be parsed any more is marked done with a
        warning: it can never yield field text, and leaving it NULL would put
        it at the head of every sweep.

        🛑 No transaction is held across the parse (minutes of Docling): the
        row is read and the transaction committed BEFORE it, then re-read. An
        idle-in-transaction session blocks DDL and every ``CONCURRENTLY``.
        A run that replaced this one meanwhile (``processed_at`` moved) owns
        its own chain — nothing is started then.
        """
        doc = await self.db.get(Document, document_id)
        if doc is None or doc.status != DOC_STATUS_COMPLETED:
            return False
        file_path, processed_at = doc.file_path, doc.processed_at
        await self.db.commit()  # end the read transaction before the long parse

        result = await self.processor.process_document(file_path, force_ocr=False)

        await self.db.refresh(doc)
        if doc.status != DOC_STATUS_COMPLETED or doc.processed_at != processed_at:
            await self.db.commit()
            return False
        if result.get("status") == "failed":
            logger.warning(
                f"post-ingest catch-up: doc {document_id} could not be parsed again "
                f"({logged_content(result.get('error'))}) — marked done, chain skipped"
            )
            doc.post_ingest_failures = (doc.post_ingest_failures or 0) + 1
            await self._mark_post_ingest_done(doc)
            return True
        kg_chunks = await stored_kg_chunks(self.db, document_id)
        await self.db.commit()
        await self._fire_post_ingest(
            doc,
            kg_chunks=kg_chunks,
            field_text=result.get("field_text", ""),
            field_pages=result.get("field_pages"),
            user_id=None,
            structured_facts=result.get("structured_facts"),
            embedded_facts=result.get("embedded_facts"),
        )
        return True

    async def ingest_document(
        self,
        file_path: str,
        knowledge_base_id: int | None = None,
        filename: str | None = None,
        file_hash: str | None = None,
        user_id: int | None = None,
        force_ocr: bool = False,
        trigger: ProcessingTrigger = ProcessingTrigger.INITIAL_INGEST,
    ) -> Document:
        """Synchronous wrapper: create the Document row + process inline.

        Used by the chat-upload routes and ``reindex_document``. The
        main knowledge-base upload path (``/api/knowledge/upload``) is
        async now (#388) — it calls ``create_document_record`` and
        enqueues, and the worker pod calls ``process_existing_document``.

        **Lifecycle note.** The returned Document is identical in shape
        and final state to what the pre-split implementation produced.
        Internally, however, the row now passes through two commits
        (``pending`` → ``processing`` → ``completed``/``failed``)
        instead of one (``processing`` → ``completed``/``failed``).
        External observers polling mid-ingest may briefly see
        ``status=pending`` where they previously would have seen
        ``processing``. This is intentional: the same three-state
        lifecycle serves both inline and worker paths.
        """
        doc = await self.create_document_record(
            file_path=file_path,
            knowledge_base_id=knowledge_base_id,
            filename=filename,
            file_hash=file_hash,
        )
        await self.process_existing_document(
            document_id=doc.id,
            force_ocr=force_ocr,
            user_id=user_id,
            trigger=trigger,
        )
        await self.db.refresh(doc)
        return doc

    # --------------------------------------------------------------------------
    # Ingestion Strategies
    # --------------------------------------------------------------------------

    async def _ingest_flat(self, doc_id: int, chunks: list[dict], sem: asyncio.Semaphore) -> list[DocumentChunk]:
        """Original flat chunking: each chunk gets an embedding."""
        from utils.content_quality import is_low_quality_text

        async def _embed_chunk(chunk_data):
            text_content = chunk_data["text"]
            if not text_content or not text_content.strip():
                return None
            # Belt-and-suspenders filter (the primary gate is in
            # DocumentProcessor._create_chunks). Catches a chunk that
            # bypasses the processor — programmatic test harness, future
            # caller, or a chunker code path that doesn't go through
            # _create_chunks. Drops the chunk before paying the embed
            # round-trip.
            if is_low_quality_text(text_content):
                logger.warning(
                    f"🗑️ OCR-quality drop at ingest (flat): doc={doc_id} "
                    f"chunk_idx={chunk_data.get('chunk_index')} "
                    f"preview={logged_content(text_content.strip())}"
                )
                return None
            # Use contextualized text for embedding if available
            embed_text = chunk_data.get("text_for_embedding", text_content)
            # No try/except: a failed embedding fails the document (#1825),
            # see _raise_embedding_failures.
            async with sem:
                embedding = await self.embed_chunk_text(embed_text)
            return DocumentChunk(
                document_id=doc_id,
                content=text_content,  # Store original text for display
                embedding=embedding,
                chunk_index=chunk_data["chunk_index"],
                page_number=chunk_data["metadata"].get("page_number"),
                section_title=", ".join(chunk_data["metadata"].get("headings", [])) or None,
                chunk_type=chunk_data["metadata"].get("chunk_type", "paragraph"),
                chunk_metadata=chunk_data["metadata"],
            )

        results = await asyncio.gather(
            *[_embed_chunk(cd) for cd in chunks], return_exceptions=True,
        )
        _raise_embedding_failures(doc_id, results)
        return [r for r in results if r is not None]

    async def _ingest_parent_child(self, doc_id: int, chunks: list[dict], sem: asyncio.Semaphore) -> list[DocumentChunk]:
        """Parent-child chunking: small embedded children reference larger context parents.

        Two-phase batched flow (W3 fix):
          1. Build all parents up-front (no embedding), `add_all` them, single
             `flush()` to assign every parent.id in one DB round trip.
          2. Embed every child concurrently in one `asyncio.gather()`, using
             the now-populated parent.id values.

        Replaces the previous per-group `db.add(parent)` + `db.flush()` loop
        which made N+1 DB round trips for N parent groups AND serialized child
        embedding (group N's embeddings couldn't start until group N-1's
        flush completed). The caller's outer `add_all(chunk_objects)`
        idempotently re-adds parents — already in the session, so no double
        INSERT.
        """
        # Group consecutive child chunks into parents
        children_per_parent = max(1, settings.rag_parent_chunk_size // max(settings.rag_child_chunk_size, 1))

        # Phase 1: build all parents (no embedding). Filter blank-text
        # children once up front so `child_count` metadata, parent_text
        # construction, and the child-embedding gather all see the same
        # set — eliminates the metadata overcount that the per-group loop
        # carried (where child_count = raw len(group) but blanks dropped
        # out at embedding time, so the live row count was lower).
        parent_groups: list[tuple[DocumentChunk, list[dict]]] = []
        for group_start in range(0, len(chunks), children_per_parent):
            raw_group = chunks[group_start:group_start + children_per_parent]
            if not raw_group:
                continue

            from utils.content_quality import is_low_quality_text

            blanks_dropped = sum(
                1 for c in raw_group
                if not (c.get("text") and c["text"].strip())
            )
            non_blank = [c for c in raw_group if c.get("text") and c["text"].strip()]
            # Belt-and-suspenders filter (primary gate in
            # DocumentProcessor._create_chunks). A child that survives
            # here would still be dropped at the per-child _embed_child
            # call below; doing it here means we don't even build the
            # parent group from garbage, which keeps the parent-text
            # concatenation clean and the child_count metadata honest.
            quality_dropped = 0
            group: list[dict] = []
            for c in non_blank:
                if is_low_quality_text(c["text"]):
                    quality_dropped += 1
                    logger.warning(
                        f"🗑️ OCR-quality drop at ingest (parent-child): "
                        f"doc={doc_id} chunk_idx={c.get('chunk_index')} "
                        f"preview={logged_content(c['text'])}"
                    )
                else:
                    group.append(c)
            if not group:
                continue  # whole group was blank or low-quality — skip entirely

            if blanks_dropped or quality_dropped:
                logger.debug(
                    f"Parent group at chunk_index={group_start} dropped "
                    f"{blanks_dropped} blank + {quality_dropped} low-quality children "
                    f"({len(group)} retained out of {len(raw_group)})"
                )

            parent_text = "\n\n".join(c["text"] for c in group)
            first_meta = group[0]["metadata"]
            parent = DocumentChunk(
                document_id=doc_id,
                content=parent_text,
                embedding=None,  # Parents are not embedded
                chunk_index=group_start,
                page_number=first_meta.get("page_number"),
                section_title=", ".join(first_meta.get("headings", [])) or None,
                chunk_type="parent",
                # child_count now reflects what actually ends up in the DB,
                # not the pre-filter raw input size.
                chunk_metadata={"child_count": len(group)},
            )
            parent_groups.append((parent, group))

        if not parent_groups:
            return []

        # Phase 2: single batched insert for all parents — 1 round trip,
        # populates parent.id for every parent in the list.
        parents = [p for p, _ in parent_groups]
        self.db.add_all(parents)
        await self.db.flush()

        # Phase 3: embed every child concurrently, capturing the now-set parent.id.
        # `group` is already non-blank AND non-low-quality filtered in phase 1
        # (the group-building loop drops both). The per-child filter below is
        # belt-and-suspenders symmetry with _ingest_flat's _embed_chunk —
        # protects against a future refactor that bypasses the phase-1 loop
        # (e.g., callers that hand-construct parent_groups without the
        # filter). Mirrors the flat-path placement so both branches reject
        # garbage at the same call site.
        async def _embed_child(chunk_data: dict, parent_id: int) -> DocumentChunk | None:
            text_content = chunk_data["text"]
            if is_low_quality_text(text_content):
                logger.warning(
                    f"🗑️ OCR-quality drop at _embed_child (defense-in-depth): "
                    f"doc={doc_id} chunk_idx={chunk_data.get('chunk_index')} "
                    f"preview={logged_content(text_content.strip())}"
                )
                return None
            embed_text = chunk_data.get("text_for_embedding", text_content)
            # No try/except: a failed embedding fails the document (#1825).
            async with sem:
                embedding = await self.embed_chunk_text(embed_text)
            return DocumentChunk(
                document_id=doc_id,
                content=text_content,
                embedding=embedding,
                parent_chunk_id=parent_id,
                chunk_index=chunk_data["chunk_index"],
                page_number=chunk_data["metadata"].get("page_number"),
                section_title=", ".join(chunk_data["metadata"].get("headings", [])) or None,
                chunk_type=chunk_data["metadata"].get("chunk_type", "paragraph"),
                chunk_metadata=chunk_data["metadata"],
            )

        child_tasks = [
            _embed_child(cd, parent.id)
            for parent, group in parent_groups
            for cd in group
        ]
        child_results = await asyncio.gather(*child_tasks, return_exceptions=True)
        _raise_embedding_failures(doc_id, child_results)

        # Reassemble [parent, ...its children, parent, ...its children, ...] —
        # gather's order matches input order, so child_results[i:i+len(group)]
        # are this parent's children. Drop None results (low-quality drops).
        all_objects: list[DocumentChunk] = []
        cursor = 0
        for parent, group in parent_groups:
            all_objects.append(parent)
            group_children = child_results[cursor:cursor + len(group)]
            all_objects.extend(c for c in group_children if c is not None)
            cursor += len(group)
        return all_objects


    # ==========================================================================
    # Similarity Search
    # ==========================================================================

    async def search(
        self,
        query: str,
        top_k: int | None = None,
        knowledge_base_id: int | None = None,
        similarity_threshold: float | None = None,
        user_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        Searches for the chunks relevant to a query.

        Lane C: always delegates to the extracted RAGRetrieval module which
        applies the circle-tier WHERE filter (`circle_sql.document_chunks_circles_filter`).
        The legacy inline path was retired with circles v1 — the legacy SQL
        had no permission filter and would leak chunks across circle boundaries.

        Args:
            query: Search query
            top_k: Number of results (default: settings.rag_top_k)
            knowledge_base_id: Optional knowledge base filter
            similarity_threshold: Minimum similarity (default: settings.rag_similarity_threshold)
            user_id: Authenticated asker — required for circle filtering. None
                     reduces results to public-tier only.
        """
        from services.rag_retrieval import RAGRetrieval
        return await RAGRetrieval(self.db).search(
            query, top_k=top_k, knowledge_base_id=knowledge_base_id,
            similarity_threshold=similarity_threshold, user_id=user_id,
        )

    async def get_context(
        self,
        query: str,
        top_k: int | None = None,
        knowledge_base_id: int | None = None,
        user_id: int | None = None,
    ) -> str:
        """
        Builds a formatted context string for the LLM.

        Lane C: always delegates to RAGRetrieval (circle-aware). See search()
        for the rationale.
        """
        from services.rag_retrieval import RAGRetrieval
        return await RAGRetrieval(self.db).get_context(
            query, top_k=top_k, knowledge_base_id=knowledge_base_id, user_id=user_id,
        )

    def format_context_from_results(self, results: list[dict]) -> str:
        """Format pre-fetched search results into a context string.

        Delegates to the single circle-aware implementation (RAGRetrieval) so the
        formatting — including the #686 delimiter-neutralization of untrusted doc
        fields — lives in ONE place. Previously this was a byte-for-byte copy, a
        footgun where a field added to one copy would silently miss the other.
        """
        from services.rag_retrieval import RAGRetrieval
        return RAGRetrieval(self.db).format_context_from_results(results)

    # ==========================================================================
    # Document Management
    # ==========================================================================

    async def list_documents(
        self,
        knowledge_base_id: int | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
        sort_by: str | None = None,
        order: str = "desc",
        *,
        asker_id: int | None,
        enforce_circles: bool,
    ) -> list[Document]:
        """List documents.

        ``sort_by`` ∈ {name, imported, document_date} orders the FULL result set
        before paginating (so the sort is correct across pages, not just the page).
        Default (None) = recency (created_at desc). NULL document_date sorts last.

        ``enforce_circles`` keeps only the documents ``asker_id`` may reach (the
        same document filter as the ``q`` search gate), in SQL and before the
        LIMIT/OFFSET. Both have NO default on purpose: a listing that forgets the
        switch must fail, not silently return every user's documents.
        """
        # Hide superseded documents (a KB near-dup loser resolved as 'supersede',
        # #1170) — recoverable soft-delete, excluded from the list.
        stmt = select(Document).where(Document.superseded_by_document_id.is_(None))

        if enforce_circles:
            from services.document_search import visible_document_ids

            stmt = stmt.where(Document.id.in_(visible_document_ids(asker_id)))

        if knowledge_base_id:
            stmt = stmt.where(Document.knowledge_base_id == knowledge_base_id)
        if status:
            stmt = stmt.where(Document.status == status)

        asc = (order or "desc").lower() == "asc"
        if sort_by == "name":
            col = func.lower(func.coalesce(Document.generated_title, Document.title, Document.filename))
            stmt = stmt.order_by(col.asc() if asc else col.desc())
        elif sort_by == "imported":
            stmt = stmt.order_by(Document.created_at.asc() if asc else Document.created_at.desc())
        elif sort_by == "document_date":
            col = Document.document_date
            # NULLs last in both directions (a doc with no date shouldn't lead).
            stmt = stmt.order_by(
                nulls_last(col.asc()) if asc else nulls_last(col.desc())
            )
        else:
            stmt = stmt.order_by(Document.created_at.desc())

        # Stable tiebreaker: every sort column above is non-unique (esp. the large
        # NULL document_date tie-group), and OFFSET pagination executes each page
        # separately — without a unique secondary key a tied row could repeat or
        # vanish across pages. id.desc() makes the order total + deterministic.
        stmt = stmt.order_by(Document.id.desc())

        stmt = stmt.limit(limit).offset(offset)

        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def get_document(self, document_id: int) -> Document | None:
        """Fetch a document by id"""
        stmt = select(Document).where(Document.id == document_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def _delete_document_rows(self, doc: Document) -> bool:
        """Delete one document with everything hanging off it — NO commit.

        The caller commits, so a document and its atoms go in one transaction
        (single delete, and every document of a deleted KB). Returns whether the
        document row was deleted.

        Atoms are the access-control unit and do not cascade from their source
        rows (the FK runs atom → source), so each is purged explicitly through
        ``AtomPurgeService`` (the sanctioned path, ``test_no_direct_atom_delete``):
        the facts' atoms first (that cascades the fact rows), the document's own
        ``kb_document`` atom LAST — its purge would otherwise cascade the document
        row away before the delete below can count it. Purging the document atom
        also removes its ``atom_explicit_grants`` (FK CASCADE); left behind, they
        were a dangling ``source_id`` row plus grants (#1461).
        """
        from services.atom_purge_service import AtomPurgeService

        # Unlink the chat uploads that point at the document.
        await self.db.execute(
            text("UPDATE chat_uploads SET document_id = NULL WHERE document_id = :doc_id"),
            {"doc_id": doc.id}
        )
        fact_atom_ids = (await self.db.execute(
            select(DocumentFact.atom_id).where(DocumentFact.document_id == doc.id)
        )).scalars().all()
        for aid in fact_atom_ids:
            if aid:
                await AtomPurgeService.purge(
                    self.db, atom_id=aid, reason="document_deleted", commit=False,
                )

        # Delete the chunks first (explicitly, in case CASCADE does not apply)
        await self.db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == doc.id))
        result = await self.db.execute(delete(Document).where(Document.id == doc.id))

        if doc.atom_id:
            await AtomPurgeService.purge(
                self.db, atom_id=doc.atom_id, reason="document_deleted", commit=False,
            )
            from services.circle_resolver import CircleResolver

            CircleResolver.invalidate_for_atom(doc.atom_id)
        return result.rowcount > 0

    async def delete_document(self, document_id: int) -> bool:
        """Delete a document and all chunks belonging to it"""
        # Check whether the document exists
        doc = await self.get_document(document_id)
        if not doc:
            return False

        # Capture the owner NOW, before the cascade removes the atom — used to
        # push a content-free "documents_changed" after a successful delete so
        # other tabs/devices of the owner drop the row without a reload.
        try:
            from services.user_events import resolve_document_owner

            _deleted_owner = await resolve_document_owner(self.db, doc)
        except Exception:
            _deleted_owner = None

        file_path = doc.file_path
        deleted = await self._delete_document_rows(doc)
        await self.db.commit()
        # The file only after the commit: a failed transaction must not leave a
        # row that points at a file already gone.
        _remove_file(file_path, document_id)

        logger.info(f"Document deleted: ID={document_id}")
        if deleted:
            try:
                from services.redis_client import get_redis
                from services.user_events import emit_documents_changed

                await emit_documents_changed(
                    get_redis(), reason="deleted", owner_user_id=_deleted_owner,
                )
            except Exception:
                pass
        return deleted

    # ==========================================================================
    # Knowledge Base Management
    # ==========================================================================

    async def create_knowledge_base(
        self,
        name: str,
        description: str | None = None,
        *,
        owner_id: int | None = None,
        is_public: bool = False,
    ) -> KnowledgeBase:
        """Create a new knowledge base.

        The owner is part of the ONE insert: names are unique per owner
        (``uq_knowledge_bases_name_owner``), so a row committed ownerless first
        and given its owner afterwards would collide with the shared ownerless
        KB of that name, or survive as an ownerless orphan when the owner
        update then hits the owner's own KB of that name."""
        kb = KnowledgeBase(
            name=name, description=description, owner_id=owner_id, is_public=is_public
        )
        self.db.add(kb)
        await self.db.commit()
        await self.db.refresh(kb)
        logger.info(f"Knowledge base created: ID={kb.id}, name={logged_content(name)}")
        return kb

    @staticmethod
    def _kb_document_count(
        kb_id: Any, *, asker_id: int | None, enforce_circles: bool
    ) -> Select:
        """``SELECT count(*)`` of the documents in KB ``kb_id`` (a column for a
        correlated subquery, or a literal id). ``enforce_circles`` counts only
        the documents ``asker_id`` may reach -- the document filter of the list
        and the search gate -- so a readable KB of another user does not reveal
        how many documents its owner keeps there out of the caller's reach."""
        stmt = select(func.count(Document.id)).where(Document.knowledge_base_id == kb_id)
        if enforce_circles:
            from services.document_search import visible_document_ids

            stmt = stmt.where(Document.id.in_(visible_document_ids(asker_id)))
        return stmt

    async def count_kb_documents(
        self, kb_id: int, *, asker_id: int | None, enforce_circles: bool
    ) -> int:
        """Document count of one KB, per caller under ``enforce_circles``."""
        stmt = self._kb_document_count(
            kb_id, asker_id=asker_id, enforce_circles=enforce_circles
        )
        return int(await self.db.scalar(stmt) or 0)

    async def list_knowledge_bases(
        self, *, asker_id: int | None, enforce_circles: bool
    ) -> list[KnowledgeBase]:
        """List all knowledge bases (without eager-loading documents).

        Every KB is returned; filtering KBs is the caller's job. ``asker_id`` +
        ``enforce_circles`` (no defaults) scope only each KB's
        ``_document_count`` (see ``_kb_document_count``)."""
        # Use a count subquery instead of selectinload to avoid loading all documents
        doc_count_subq = (
            self._kb_document_count(
                KnowledgeBase.id, asker_id=asker_id, enforce_circles=enforce_circles
            )
            .correlate(KnowledgeBase)
            .scalar_subquery()
            .label("document_count")
        )
        stmt = (
            select(KnowledgeBase, doc_count_subq)
            .order_by(KnowledgeBase.created_at.desc())
        )
        result = await self.db.execute(stmt)
        rows = result.all()

        # Attach document_count as a transient attribute
        kbs = []
        for kb, doc_count in rows:
            kb._document_count = doc_count
            kbs.append(kb)
        return kbs

    async def get_knowledge_base(
        self, kb_id: int, *, with_documents: bool = False
    ) -> KnowledgeBase | None:
        """Fetch a knowledge base by id. ``with_documents`` eager-loads its
        documents -- only the KB delete needs them (it removes their files);
        every other caller reads KB columns only, and a document count goes
        through ``count_kb_documents`` (per caller), never ``len(kb.documents)``."""
        stmt = select(KnowledgeBase).where(KnowledgeBase.id == kb_id)
        if with_documents:
            stmt = stmt.options(selectinload(KnowledgeBase.documents))
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def document_owners(self, docs: list[Document]) -> dict[int, frozenset[int]]:
        """Everyone the document filters treat as OWNER of each document: the
        owner of its ``kb_document`` atom and the owner of its KB.

        Normally the two are one person. A document moved across owners before
        #1460 has two; since #1469 ``circle_sql``'s owner branch lets only the KB
        owner read it as owner (the atom owner counts only where the KB names no
        owner). The move gate still names BOTH on purpose: which of them is the
        rightful owner is undecided, so a move that settles it is a change of
        owner. This returns the set and decides nothing about ownership. Do not
        re-widen the filter to match it. Empty = nobody (atom-less in an
        ownerless KB, or KB-less without an atom)."""
        if not docs:
            return {}
        rows = (await self.db.execute(
            select(Document.id, Atom.owner_user_id, KnowledgeBase.owner_id)
            .outerjoin(Atom, Atom.atom_id == Document.atom_id)
            .outerjoin(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
            .where(Document.id.in_([d.id for d in docs]))
        )).all()
        return {
            doc_id: frozenset(o for o in (atom_owner, kb_owner) if o is not None)
            for doc_id, atom_owner, kb_owner in rows
        }

    async def move_documents(
        self,
        document_ids: list[int],
        target_kb_id: int
    ) -> int:
        """
        Moves documents into another knowledge base.

        Args:
            document_ids: List of document ids
            target_kb_id: Id of the target knowledge base

        Returns:
            The number of documents actually moved

        Raises:
            ValueError: when the target knowledge base does not exist or is inactive
            DocumentBusyError: when a document to move is not completed or failed
        """
        # Validate the target knowledge base
        target_kb = await self.get_knowledge_base(target_kb_id)
        if not target_kb:
            raise ValueError(f"Knowledge Base {target_kb_id} nicht gefunden")
        if not target_kb.is_active:
            raise ValueError(f"Knowledge Base '{target_kb.name}' ist nicht aktiv")

        # Load all documents
        stmt = select(Document).where(Document.id.in_(document_ids))
        result = await self.db.execute(stmt)
        docs = list(result.scalars().all())

        if not docs:
            raise ValueError("Keine der angegebenen Dokumente gefunden")

        # Move only documents that are not already in the target knowledge base
        to_move = [doc for doc in docs if doc.knowledge_base_id != target_kb_id]
        busy = sorted(doc.id for doc in to_move if doc.status not in MOVABLE_STATUSES)
        if busy:
            raise DocumentBusyError(
                "Dokument(e) werden noch verarbeitet und können erst danach "
                f"verschoben werden: {', '.join(map(str, busy))}"
            )
        owners = await self.document_owners(to_move)
        target_owner = target_kb.owner_id
        target_tier = int(target_kb.default_circle_tier or 0)
        atom_svc = self._atom_service()
        moved = 0
        moved_atom_ids: list[str] = []
        stale_atom_ids: list[str] = []
        for doc in to_move:
            doc_owners = owners.get(doc.id, frozenset())
            doc.knowledge_base_id = target_kb_id
            moved += 1
            if doc.atom_id:
                moved_atom_ids.append(doc.atom_id)
            if target_owner is not None and move_changes_owner(doc_owners, target_owner):
                # Filing into another owner's KB hands the document to that owner
                # (the filters read kb.owner_id); the atom follows (#1460), at the
                # tier a fresh filing there would get. An atom-less legacy row
                # still takes the tier. Same owner: the tier stays the owner's
                # choice. An ownerless target has nobody to hand it to: the atom
                # owner stays (atom-owner fallback).
                stale_atom_ids += await atom_svc.rehome_document(
                    doc.id, atom_id=doc.atom_id, owner_user_id=target_owner,
                    tier=target_tier,
                )
                doc.circle_tier = target_tier

        if moved_atom_ids:
            # Access through a KB share follows the document's CURRENT KB at query
            # time (kb_shares). Per-document grants are residue of the older share
            # code and would travel with the atom — a document moved OUT of a
            # shared KB would stay readable by that KB's grantees. Drop them --
            # except a co-addressee grant (origin='addressee', #1850): it belongs
            # to the document, not to its KB, and is spared here and in
            # revoke_kb_share.
            await self.db.execute(
                text(
                    "DELETE FROM atom_explicit_grants "
                    "WHERE atom_id = ANY(:ids) AND origin IS NULL"
                ),
                {"ids": moved_atom_ids},
            )

        if moved > 0:
            await self.db.commit()
            if moved_atom_ids or stale_atom_ids:
                from services.circle_resolver import CircleResolver
                for atom_id in {*moved_atom_ids, *stale_atom_ids}:
                    CircleResolver.invalidate_for_atom(atom_id)
            logger.info(
                f"📦 {moved} document(s) moved to KB '{logged_content(target_kb.name)}' (ID={target_kb_id})"
            )

        return moved

    async def delete_knowledge_base(self, kb_id: int) -> bool:
        """Delete a knowledge base with all of its documents"""
        kb = await self.get_knowledge_base(kb_id, with_documents=True)
        if not kb:
            return False

        docs = list(kb.documents)
        file_paths = [(doc.id, doc.file_path) for doc in docs]

        # Each document through the document delete path: the DB foreign key on
        # documents.knowledge_base_id has no ON DELETE action, and the atoms of the
        # documents (and their grants) do not cascade from the documents (#1461).
        for doc in docs:
            await self._delete_document_rows(doc)
        # chat_uploads.knowledge_base_id has no ON DELETE action either: an upload
        # indexed into this KB would block the delete. The upload stays (it belongs
        # to its conversation), it just no longer names a KB.
        await self.db.execute(
            text("UPDATE chat_uploads SET knowledge_base_id = NULL WHERE knowledge_base_id = :kb"),
            {"kb": kb_id},
        )
        stmt = delete(KnowledgeBase).where(KnowledgeBase.id == kb_id)
        result = await self.db.execute(stmt)
        await self.db.commit()

        # Files only after the commit: a failed transaction must not leave rows
        # that point at files already gone.
        for doc_id, path in file_paths:
            _remove_file(path, doc_id)

        logger.info(f"Knowledge base deleted: ID={kb_id}")
        return result.rowcount > 0

    # ==========================================================================
    # Statistics
    # ==========================================================================

    async def get_stats(
        self,
        *,
        asker_id: int | None,
        enforce_circles: bool,
        knowledge_base_ids: set[int] | None,
    ) -> dict[str, Any]:
        """Return statistics about the RAG database.

        ``enforce_circles`` counts only the documents ``asker_id`` may reach (the
        document filter of the list and the search gate) and their chunks;
        ``knowledge_base_ids`` (the caller's readable KBs) then replaces the KB
        count. No defaults on purpose: a caller that forgets the switch must
        fail, not silently count every user's data. The chunk count is the
        chunks of the visible documents, not the retrievable chunks (retrieval
        filters on ``dc.circle_tier``, a mirror of the document tier)."""
        doc_stmt = select(func.count(Document.id))
        chunk_stmt = select(func.count(DocumentChunk.id))
        if enforce_circles:
            from services.document_search import visible_document_ids

            if knowledge_base_ids is None:
                raise ValueError("enforce_circles needs the caller's knowledge_base_ids")
            visible = visible_document_ids(asker_id)
            doc_stmt = doc_stmt.where(Document.id.in_(visible))
            chunk_stmt = chunk_stmt.where(DocumentChunk.document_id.in_(visible))
        doc_count = await self.db.scalar(doc_stmt)
        completed_docs = await self.db.scalar(
            doc_stmt.where(Document.status == DOC_STATUS_COMPLETED)
        )
        chunk_count = await self.db.scalar(chunk_stmt)
        if knowledge_base_ids is not None:
            kb_count = len(knowledge_base_ids)
        else:
            kb_count = await self.db.scalar(select(func.count(KnowledgeBase.id)))

        return {
            "document_count": doc_count or 0,
            "completed_documents": completed_docs or 0,
            "chunk_count": chunk_count or 0,
            "knowledge_base_count": kb_count or 0,
            "embedding_model": settings.ollama_embed_model,
            "embedding_dimension": EMBEDDING_DIMENSION,
        }

    # ==========================================================================
    # Utility Methods
    # ==========================================================================

    async def reindex_fts(self) -> dict[str, Any]:
        """Rebuild the GIN index over ``document_chunks.search_vector``.

        Post-pc20260529, the column itself is a GENERATED STORED tsvector
        and always reflects the current ``content`` — no app-side row
        repopulation is needed or possible (UPDATEs to GENERATED columns
        raise). This endpoint exists so operators retain a way to rebuild
        the GIN index if it ever becomes bloated after a large delete /
        update cycle, or to recover an INVALID index from an interrupted
        prior CONCURRENTLY build.

        Uses ``REINDEX INDEX CONCURRENTLY`` so retrieval keeps working
        against the existing index during the rebuild — Postgres swaps
        the new index in atomically when ready.

        Returns:
            Dict with index name and reindex outcome.
        """
        import time

        from services.database import engine as _async_engine

        index_name = "idx_document_chunks_search_vector_gin"
        started = time.monotonic()
        # REINDEX CONCURRENTLY runs OUTSIDE any transaction (Postgres
        # rule). The request-scoped self.db AsyncSession is in an
        # autobegun txn, so we open a fresh connection from the shared
        # async engine and put it in AUTOCOMMIT isolation. This keeps
        # the operator's parallel queries served by the existing index
        # — Postgres atomically swaps the rebuilt index in when ready.
        #
        # IMPORTANT: AsyncConnection.execution_options() returns a NEW
        # proxy with the options applied — it does NOT mutate in place.
        # We MUST rebind `conn` to the returned proxy, otherwise the
        # subsequent execute() runs on the original connection in
        # default isolation, asyncpg autobegins a transaction, and
        # Postgres raises `REINDEX INDEX CONCURRENTLY cannot run inside
        # a transaction block`. Caught by /review (PR #627) before
        # first invocation in prod.
        async with _async_engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text(f"REINDEX INDEX CONCURRENTLY {index_name}"))
        duration_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            f"🔄 FTS reindex: REINDEX INDEX CONCURRENTLY {index_name} "
            f"completed in {duration_ms} ms"
        )
        return {
            "status": "ok",
            "index": index_name,
            "duration_ms": duration_ms,
        }

    async def reindex_document(
        self,
        document_id: int,
        force_ocr: bool = False,
        trigger: ProcessingTrigger = ProcessingTrigger.USER_REINDEX,
        user_id: int | None = None,
    ) -> Document:
        """Re-process an EXISTING Document in place.

        Runs the ingestion pipeline against the same Document row (no new
        row created — distinct from ``ingest_document``, which always inserts)
        and SWAPS the chunks (#1831): the new ones are written first, the old
        ones deleted in the same transaction. A failed run (OOM, file gone, an
        embedding error) leaves the old chunks and a ``completed`` row behind;
        until #1831 the chunks were deleted and committed up front, so a
        failure left a previously findable document with none.

        ``force_ocr`` flips Docling's full-page OCR on. The cleanup script
        (``bin/purge_low_quality_chunks.py``) passes ``trigger=SCRIPT_PURGE``
        and ``force_ocr=False`` by DEFAULT (gate-decides) — only ``--force-ocr``
        passes ``True``. Forcing OCR on a good text-layer PDF degrades it
        (Schicht A T-A0-2/T-A0-3); the history row records both engine + trigger.

        ``parent_chunk_id`` self-FK was promoted to ``ON DELETE CASCADE`` in
        pc20260530 — the swap's delete relies on that for the parent-child
        layout (old parents go, their old children cascade).
        """
        doc = await self.get_document(document_id)
        if not doc:
            raise ValueError(f"Dokument {document_id} nicht gefunden")

        await self.process_existing_document(
            document_id=document_id,
            force_ocr=force_ocr,
            user_id=user_id,
            trigger=trigger,
            replace_chunks=True,
        )
        await self.db.refresh(doc)
        return doc

    async def search_by_document(
        self,
        query: str,
        document_id: int,
        top_k: int = 5
    ) -> list[dict[str, Any]]:
        """
        Searches only inside one specific document.
        """
        query_embedding = await self.get_embedding(query)
        embedding_str = f"[{','.join(map(str, query_embedding))}]"

        sql = text("""
            SELECT
                dc.id,
                dc.content,
                dc.chunk_index,
                dc.page_number,
                dc.section_title,
                dc.chunk_type,
                1 - (dc.embedding <=> CAST(:embedding AS vector)) as similarity
            FROM document_chunks dc
            WHERE dc.document_id = :doc_id
            AND dc.embedding IS NOT NULL
            -- NO halfvec cast, and that is MEASURED, not assumed. The cast
            -- only pays off if the planner then also picks the HNSW index.
            -- Household 2026-09-25, 2 122 rows: with cast 101 ms (seq scan, the
            -- conversion costs per row), without cast 16 ms. Forced, the
            -- index scan was slower still. For comparison kg_entities at 4 813 rows:
            -- 4.6 ms WITH cast versus 34 ms without — there the planner picks the
            -- index and wins sevenfold. So the threshold lies in between.
            -- TRIGGER: the task `vector_index_threshold` asks the PLANNER daily
            -- whether it would take the index for the CAST form, and only reports
            -- then. NOT the row count: it does not predict it (xidra uses the
            -- index on kg_entities already at 1 953 rows, on document_chunks at
            -- 3 165 not). On the report, measure again, do not assume.
            ORDER BY dc.embedding <=> CAST(:embedding AS vector)
            LIMIT :limit
        """)

        result = await self.db.execute(
            sql,
            {
                "embedding": embedding_str,
                "doc_id": document_id,
                "limit": top_k
            }
        )
        rows = result.fetchall()

        return [
            {
                "chunk": {
                    "id": row.id,
                    "content": row.content,
                    "chunk_index": row.chunk_index,
                    "page_number": row.page_number,
                    "section_title": row.section_title,
                    "chunk_type": row.chunk_type,
                },
                "similarity": round(float(row.similarity), 4)
            }
            for row in rows
        ]
