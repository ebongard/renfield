"""PDF ingest completeness: #1825, #1826, #1827, #1831 and the log part of #1835.

Real Postgres (the harness's test database). Docling and the embedding host
are stubbed; everything between them and the database is the real code.

* #1825 — a failed chunk embedding fails the document; it never reaches
  ``completed`` with chunks missing, and nothing the run flushed is committed.
* #1826 — the post-ingest chain fires for a document with field text and only
  table chunks; the KG hook skips the empty chunk list itself.
* #1827 — the chain is bounded (semaphore), traced (``post_ingest_completed_at``),
  drained on shutdown, and caught up by the worker sweep.
* #1831 — reindex swaps the chunks in one transaction; a failure keeps the old
  ones and leaves the document ``completed``.
* #1835 — no chunk text in the OCR-quality drop logs.

Negative control (run 2026-12-20 against origin/main with this file): 29 of 34
fail. The five that pass there are the two migration tests, the successful
reindex swap (old code also ended with only new chunks) and the reindex of a
chunkless document ending ``failed`` -- regression guards, not the defects.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from loguru import logger
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

import services.database as _db
import workers.document_processor_worker as worker
from models.database import (
    DOC_STATUS_COMPLETED,
    DOC_STATUS_FAILED,
    EMBEDDING_DIMENSION,
    Document,
    DocumentChunk,
    DocumentProcessingHistory,
)
from services import post_ingest_chain
from services.rag_service import EmbeddingFailedError, RAGService
from utils.config import settings

pytestmark = [pytest.mark.database, pytest.mark.postgres]

_VEC = [0.01] * EMBEDDING_DIMENSION
_SECRET = "Kontonummer DE00 1234 geheim"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _chunk(i: int, text_: str, chunk_type: str = "paragraph") -> dict:
    return {"text": text_, "chunk_index": i, "metadata": {"chunk_type": chunk_type}}


def _result(chunks: list[dict], field_text: str = "") -> dict:
    return {
        "status": "completed",
        "metadata": {"title": "t", "author": None, "file_type": "pdf", "file_size": 1, "page_count": 1},
        "chunks": chunks,
        "field_text": field_text,
        "field_pages": None,
    }


async def _doc(db, **kw) -> Document:
    doc = Document(filename="t.pdf", file_path="/tmp/t.pdf", status=kw.pop("status", "pending"), **kw)
    db.add(doc)
    await db.commit()
    await db.refresh(doc)
    return doc


def _rag(db, result: dict, embed=None) -> RAGService:
    rag = RAGService(db)
    rag.processor.process_document = AsyncMock(return_value=result)
    rag._contextualize_chunks = AsyncMock(side_effect=lambda chunks, _s: chunks)
    rag.get_embedding = embed or AsyncMock(return_value=_VEC)
    return rag


async def _chunk_ids(db, doc_id: int) -> set[int]:
    rows = await db.execute(select(DocumentChunk.id).where(DocumentChunk.document_id == doc_id))
    return set(rows.scalars().all())


async def _status(db, doc_id: int) -> str:
    return (await db.execute(select(Document.status).where(Document.id == doc_id))).scalar_one()


@pytest.fixture(autouse=True)
def _fresh_worker_state(monkeypatch):
    """The breaker and the sweep's failure map are process-wide."""
    monkeypatch.setattr(worker, "_breaker", worker._EmbeddingBreaker())
    monkeypatch.setattr(worker, "_sweep_failures", {})


@pytest.fixture
def no_chain(monkeypatch):
    """Record chain starts instead of running the hooks."""
    calls: list[dict] = []

    def _schedule(document_id, processed_at, **kw):
        calls.append({"document_id": document_id, "processed_at": processed_at, **kw})

    monkeypatch.setattr(post_ingest_chain, "schedule", _schedule)
    return calls


@pytest.fixture
def fail_on(monkeypatch):
    """An embedding stub that fails for chunk texts containing 'BOOM'."""
    def _make(exc: BaseException):
        async def _embed(text_: str):
            if "BOOM" in text_:
                raise exc
            return _VEC
        return _embed
    return _make


# ---------------------------------------------------------------------------
# #1825 — embedding failures
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("parent_child", [False, True])
async def test_a_failed_embedding_fails_the_document(
    db_session, own_session_to_test_db, no_chain, fail_on, monkeypatch, parent_child,
):
    monkeypatch.setattr(settings, "rag_parent_child_enabled", parent_child)
    doc = await _doc(db_session)
    chunks = [_chunk(0, "erster Absatz mit Text"), _chunk(1, "BOOM zweiter Absatz"), _chunk(2, "dritter Absatz")]
    rag = _rag(db_session, _result(chunks, "feld"), embed=fail_on(TimeoutError()))

    with pytest.raises(EmbeddingFailedError) as raised:
        await rag.process_existing_document(doc.id)
    assert isinstance(raised.value.__cause__, TimeoutError)

    assert await _status(db_session, doc.id) == DOC_STATUS_FAILED
    # Nothing of the run is committed — not even the parents flushed early.
    assert await _chunk_ids(db_session, doc.id) == set()
    history = (await db_session.execute(
        select(DocumentProcessingHistory.status).where(DocumentProcessingHistory.document_id == doc.id)
    )).scalars().all()
    assert history == ["failed"]
    assert no_chain == []


async def test_the_worker_retries_an_embedding_timeout_and_a_later_success_completes(
    db_session, own_session_to_test_db, no_chain, monkeypatch,
):
    """The re-raised timeout is classified retryable by the EXISTING list; on
    redelivery the completed-ingest guard no longer blocks (history = failed)."""
    monkeypatch.setattr(settings, "rag_parent_child_enabled", False)
    assert worker._is_transient_error(TimeoutError())
    doc = await _doc(db_session)
    chunks = [_chunk(0, "erster Absatz"), _chunk(1, "zweiter Absatz")]
    calls = {"n": 0}

    async def _flaky(text_: str):
        calls["n"] += 1
        if calls["n"] == 2:
            raise TimeoutError()
        return _VEC

    rag = _rag(db_session, _result(chunks, "feld"), embed=_flaky)
    with pytest.raises(EmbeddingFailedError):
        await rag.process_existing_document(doc.id)
    from services.document_processing_history import DocumentProcessingHistoryService
    assert await DocumentProcessingHistoryService(db_session).initial_ingest_status(doc.id) == "failed"

    await rag.process_existing_document(doc.id)
    assert await _status(db_session, doc.id) == DOC_STATUS_COMPLETED
    assert len(await _chunk_ids(db_session, doc.id)) == 2


# ---------------------------------------------------------------------------
# #1826 — table-only documents still get the chain
# ---------------------------------------------------------------------------

async def test_a_table_only_document_fires_the_chain_with_field_text(
    db_session, own_session_to_test_db, no_chain, monkeypatch,
):
    monkeypatch.setattr(settings, "rag_parent_child_enabled", False)
    doc = await _doc(db_session)
    field = "Rechnung Nr. 4711 Betrag 120,00 EUR fällig am 01.02.2027 " * 3
    rag = _rag(db_session, _result([_chunk(0, "Pos = 1. Betrag = 120.", "table")], field))

    await rag.process_existing_document(doc.id)

    assert len(no_chain) == 1
    call = no_chain[0]
    assert call["document_id"] == doc.id
    assert call["chunks"] == []  # the KG never sees the table
    assert call["field_text"] == field


async def test_the_kg_hook_skips_an_empty_chunk_list(monkeypatch):
    import services.knowledge_graph_service as kg

    opened: list[bool] = []

    def _session():
        opened.append(True)
        raise RuntimeError("no session in this test")

    # The hook swallows its own errors, so record the attempt instead.
    monkeypatch.setattr("services.database.AsyncSessionLocal", _session)
    assert await kg.kg_post_document_ingest_hook(chunks=[], document_id=1, user_id=1) is None
    assert opened == [], "the KG hook went to work on an empty chunk list"


async def test_a_document_without_any_text_is_marked_done_without_a_chain(
    db_session, own_session_to_test_db, no_chain,
):
    doc = await _doc(db_session)
    rag = _rag(db_session, _result([], ""))
    await rag.process_existing_document(doc.id)
    await db_session.refresh(doc)
    assert no_chain == []
    assert doc.post_ingest_completed_at is not None


# ---------------------------------------------------------------------------
# #1827 — marker, semaphore, drain, catch-up
# ---------------------------------------------------------------------------

async def test_the_marker_is_set_only_when_the_chain_finished(
    db_session, own_session_to_test_db, monkeypatch,
):
    release = asyncio.Event()
    seen: list[dict] = []

    async def _hooks(event, **kw):
        seen.append(kw)
        await release.wait()
        return []

    monkeypatch.setattr("utils.hooks.run_hooks", _hooks)
    doc = await _doc(db_session)
    rag = _rag(db_session, _result([_chunk(0, "ein Absatz mit Namen")], "ein Absatz mit Namen"))
    await rag.process_existing_document(doc.id)
    await asyncio.sleep(0)

    await db_session.refresh(doc)
    assert doc.status == DOC_STATUS_COMPLETED
    assert doc.post_ingest_completed_at is None  # chain still running
    assert doc.id in post_ingest_chain.in_flight_document_ids()

    release.set()
    assert await post_ingest_chain.drain(5) == 0
    await db_session.refresh(doc)
    assert doc.post_ingest_completed_at is not None
    assert seen and seen[0]["document_id"] == doc.id


async def test_a_chain_of_an_older_run_does_not_mark_a_newer_one(db_session, own_session_to_test_db):
    old = _now() - timedelta(hours=1)
    doc = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=_now())
    assert await post_ingest_chain.mark_done(doc.id, old) is False
    await db_session.refresh(doc)
    assert doc.post_ingest_completed_at is None


async def test_at_most_n_chains_run_at_once(monkeypatch, own_session_to_test_db):
    monkeypatch.setattr(settings, "post_ingest_max_concurrent", 2)
    monkeypatch.setattr(post_ingest_chain, "_semaphore", None)
    monkeypatch.setattr(post_ingest_chain, "mark_done", AsyncMock(return_value=True))
    running = 0
    peak = 0

    async def _hooks(event, **kw):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return []

    monkeypatch.setattr("utils.hooks.run_hooks", _hooks)
    for i in range(6):
        post_ingest_chain.schedule(1000 + i, None, chunks=[])
    assert await post_ingest_chain.drain(5) == 0
    assert peak == 2


async def test_drain_cancels_what_outlives_the_timeout(monkeypatch):
    monkeypatch.setattr(post_ingest_chain, "mark_done", AsyncMock(return_value=True))

    async def _forever(event, **kw):
        await asyncio.Event().wait()

    monkeypatch.setattr("utils.hooks.run_hooks", _forever)
    post_ingest_chain.schedule(2000, None, chunks=[])
    assert await post_ingest_chain.drain(0.05) == 1
    assert post_ingest_chain.in_flight_document_ids() == set()
    post_ingest_chain.mark_done.assert_not_awaited()


async def test_the_worker_drains_chains_on_shutdown(monkeypatch):
    """main() awaits a chain that is still running when its loop ends."""
    monkeypatch.setattr(post_ingest_chain, "mark_done", AsyncMock(return_value=True))
    monkeypatch.setattr("services.document_ingest_hooks.register_document_ingest_hooks", lambda: None)
    finished: list[int] = []

    async def _slow_hooks(event, document_id, **kw):
        await asyncio.sleep(0.2)
        finished.append(document_id)
        return []

    monkeypatch.setattr("utils.hooks.run_hooks", _slow_hooks)

    class _Redis:
        async def set(self, *a, **kw):
            return True

        async def delete(self, *a):
            return 1

        async def aclose(self):
            return None

    class _Queue:
        def __init__(self, *a, **kw):
            pass

        async def ensure_group(self):
            return None

        async def reclaim_stale(self):
            return []

        async def read_one(self, block_ms=0):
            # A document finished just before SIGTERM: its chain is running.
            post_ingest_chain.schedule(3000, None, chunks=["x"])
            raise _Stop()

        async def close(self):
            return None

    class _Stop(Exception):
        pass

    monkeypatch.setattr(worker.aioredis, "from_url", lambda *a, **kw: _Redis())
    monkeypatch.setattr(worker, "DocumentTaskQueue", _Queue)
    monkeypatch.setattr(settings, "worker_reclaim_interval_seconds", 0)
    with pytest.raises(_Stop):
        await worker.main()
    assert finished == [3000]


async def test_the_sweep_reruns_a_lost_chain_and_nothing_else(
    db_session, own_session_to_test_db, monkeypatch,
):
    long_ago = _now() - timedelta(hours=2)
    lost = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=long_ago)
    done = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=long_ago,
                      post_ingest_completed_at=long_ago)
    fresh = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=_now())
    failed = await _doc(db_session, status=DOC_STATUS_FAILED, processed_at=long_ago)
    db_session.add_all([
        DocumentChunk(document_id=lost.id, content="Absatz mit Namen", chunk_index=0,
                      chunk_type="paragraph", circle_tier=0, embedding=_VEC),
        DocumentChunk(document_id=lost.id, content="Tabelle = 1", chunk_index=1,
                      chunk_type="table", circle_tier=0, embedding=_VEC),
    ])
    await db_session.commit()

    async def _parse(path, force_ocr=False):
        return _result([], "Feldtext der Rechnung " * 5)

    monkeypatch.setattr("services.document_processor.DocumentProcessor.process_document",
                        lambda self, path, force_ocr=False: _parse(path, force_ocr))
    seen: list[dict] = []

    async def _hooks(event, **kw):
        seen.append(kw)
        return []

    monkeypatch.setattr("utils.hooks.run_hooks", _hooks)

    assert await worker._post_ingest_catchup() == 1
    await post_ingest_chain.drain(5)

    assert [s["document_id"] for s in seen] == [lost.id]
    assert seen[0]["chunks"] == ["Absatz mit Namen"]
    assert seen[0]["field_text"].startswith("Feldtext")
    for d in (lost, done, fresh, failed):
        await db_session.refresh(d)
    assert lost.post_ingest_completed_at is not None
    assert fresh.post_ingest_completed_at is None and failed.post_ingest_completed_at is None
    # Nothing left: a second sweep starts nothing.
    assert await worker._post_ingest_catchup() == 0


async def test_the_sweep_is_rate_limited(db_session, own_session_to_test_db, monkeypatch):
    long_ago = _now() - timedelta(hours=2)
    for _ in range(5):
        await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=long_ago)
    rerun = AsyncMock(return_value=True)
    monkeypatch.setattr(RAGService, "rerun_post_ingest", rerun)
    assert await worker._post_ingest_catchup() == worker.POST_INGEST_SWEEP_BATCH
    assert rerun.await_count == worker.POST_INGEST_SWEEP_BATCH


async def test_a_reprocessed_document_resets_the_marker(db_session, own_session_to_test_db, no_chain):
    doc = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=_now() - timedelta(days=1),
                     post_ingest_completed_at=_now() - timedelta(days=1))
    rag = _rag(db_session, _result([_chunk(0, "neuer Absatz")], "neuer Absatz"))
    await rag.reindex_document(doc.id)
    await db_session.refresh(doc)
    assert doc.post_ingest_completed_at is None
    assert no_chain and no_chain[0]["processed_at"] == doc.processed_at


# ---------------------------------------------------------------------------
# #1831 — reindex swaps, a failure keeps the old chunks
# ---------------------------------------------------------------------------

async def _indexed_doc(db) -> tuple[Document, set[int]]:
    doc = await _doc(db, status=DOC_STATUS_COMPLETED, processed_at=_now())
    db.add_all([
        DocumentChunk(document_id=doc.id, content=f"alter Absatz {i}", chunk_index=i,
                      chunk_type="paragraph", circle_tier=0, embedding=_VEC)
        for i in range(3)
    ])
    await db.commit()
    return doc, await _chunk_ids(db, doc.id)


@pytest.mark.parametrize("parent_child", [False, True])
async def test_a_failed_reindex_keeps_the_old_chunks(
    db_session, own_session_to_test_db, no_chain, fail_on, monkeypatch, parent_child,
):
    monkeypatch.setattr(settings, "rag_parent_child_enabled", parent_child)
    doc, old = await _indexed_doc(db_session)
    rag = _rag(db_session, _result([_chunk(0, "neu"), _chunk(1, "BOOM neu")], "neu"),
               embed=fail_on(RuntimeError("embedding host said no")))

    with pytest.raises(EmbeddingFailedError):
        await rag.reindex_document(doc.id)

    assert await _chunk_ids(db_session, doc.id) == old
    assert await _status(db_session, doc.id) == DOC_STATUS_COMPLETED


async def test_a_reindex_whose_file_is_gone_keeps_the_old_chunks(
    db_session, own_session_to_test_db, no_chain,
):
    doc, old = await _indexed_doc(db_session)
    rag = _rag(db_session, {"status": "failed", "error": "file not found"})
    await rag.reindex_document(doc.id)
    assert await _chunk_ids(db_session, doc.id) == old
    assert await _status(db_session, doc.id) == DOC_STATUS_COMPLETED


@pytest.mark.parametrize("parent_child", [False, True])
async def test_a_successful_reindex_swaps_the_chunks(
    db_session, own_session_to_test_db, no_chain, monkeypatch, parent_child,
):
    monkeypatch.setattr(settings, "rag_parent_child_enabled", parent_child)
    doc, old = await _indexed_doc(db_session)
    rag = _rag(db_session, _result([_chunk(0, "neuer Absatz eins"), _chunk(1, "neuer Absatz zwei")], "neu"))
    await rag.reindex_document(doc.id)

    new = await _chunk_ids(db_session, doc.id)
    assert new and not (new & old)
    contents = (await db_session.execute(
        select(DocumentChunk.content).where(DocumentChunk.document_id == doc.id)
    )).scalars().all()
    assert not any(c.startswith("alter") for c in contents)
    assert await _status(db_session, doc.id) == DOC_STATUS_COMPLETED


async def test_the_old_chunks_stay_visible_while_the_reindex_runs(
    db_session, own_session_to_test_db, no_chain, async_engine, monkeypatch,
):
    """A second connection sees the old chunks until the swap commits."""
    monkeypatch.setattr(settings, "rag_parent_child_enabled", False)
    doc, _old = await _indexed_doc(db_session)
    seen_mid_run: list[int] = []

    async def _embed(text_: str):
        async with async_engine.connect() as other:
            n = (await other.execute(
                select(func.count()).select_from(DocumentChunk).where(DocumentChunk.document_id == doc.id)
            )).scalar()
        seen_mid_run.append(n)
        return _VEC

    rag = _rag(db_session, _result([_chunk(0, "neu eins")], "neu"), embed=_embed)
    await rag.reindex_document(doc.id)
    assert seen_mid_run == [3]
    assert len(await _chunk_ids(db_session, doc.id)) == 1


async def test_the_worker_settles_a_failed_reindex_instead_of_failing_it(
    db_session, own_session_to_test_db, monkeypatch,
):
    """A terminal reindex error must not overwrite 'completed' with 'failed'
    while the old chunks are still there; pending → completed is restored."""
    doc, _old = await _indexed_doc(db_session)
    doc.status = "pending"  # what the reindex route sets before enqueuing
    await db_session.commit()

    class _Queue:
        def __init__(self):
            self.acked: list[str] = []

        async def ack(self, entry_id):
            self.acked.append(entry_id)

    class _Redis:
        async def get(self, *_a):
            return None

        async def delete(self, *_a):
            return 1

    async def _boom(self, *a, **kw):
        raise ValueError("terminal reindex failure")

    import types

    entry = types.SimpleNamespace(
        entry_id="9-0", params={"document_id": doc.id, "trigger": "user_reindex"}, delivery_count=1,
    )
    monkeypatch.setattr(RAGService, "reindex_document", _boom)
    q = _Queue()
    await worker._process_entry(_Redis(), q, entry)
    assert q.acked == ["9-0"]
    assert await _status(db_session, doc.id) == DOC_STATUS_COMPLETED


# ---------------------------------------------------------------------------
# #1835 — no chunk text in the drop logs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("parent_child", [False, True])
async def test_the_quality_drop_log_carries_no_chunk_text(
    db_session, own_session_to_test_db, monkeypatch, parent_child,
):
    """Flat path, and the parent/child per-child defence (the phase-1 filter
    passes the chunk, the second look drops it)."""
    monkeypatch.setattr(settings, "log_content", False, raising=False)
    looks: dict[str, int] = {}

    def _low_quality(t: str) -> bool:
        looks[t] = looks.get(t, 0) + 1
        return _SECRET in t and (not parent_child or looks[t] > 1)

    monkeypatch.setattr("utils.content_quality.is_low_quality_text", _low_quality)
    doc = await _doc(db_session)
    rag = RAGService(db_session)
    rag.get_embedding = AsyncMock(return_value=_VEC)
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    try:
        chunks = [_chunk(0, _SECRET), _chunk(1, "ein guter Absatz")]
        if parent_child:
            await rag._ingest_parent_child(doc.id, chunks, asyncio.Semaphore(1))
        else:
            await rag._ingest_flat(doc.id, chunks, asyncio.Semaphore(1))
    finally:
        logger.remove(sink)
        await db_session.rollback()
    drop_lines = [ln for ln in lines if "OCR-quality drop" in ln]
    assert drop_lines, "the drop was not logged at all"
    assert not any("geheim" in ln for ln in drop_lines), drop_lines


# ---------------------------------------------------------------------------
# Migration pc20261220_post_ingest_marker — real upgrade on real Postgres
# ---------------------------------------------------------------------------

_REVISION = "pc20261220_post_ingest_marker"
_BACKEND = Path(_db.__file__).resolve().parents[1]


def _script():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(_BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(_BACKEND / "alembic"))
    return ScriptDirectory.from_config(cfg)


@pytest.mark.unit
def test_the_migration_is_on_the_single_head_chain():
    # A later revision (pc20261220b, #1850) builds on it: the chain must stay
    # ONE head and this revision must be part of it.
    script = _script()
    heads = script.get_heads()
    assert len(heads) == 1, heads
    assert _REVISION in {r.revision for r in script.iterate_revisions(heads[0], "base")}


@pytest.fixture
async def schema_conn(pg_url):
    engine = create_async_engine(pg_url, poolclass=NullPool, future=True)
    schema = f"pim_{uuid.uuid4().hex[:12]}"
    conn = await engine.connect()
    try:
        await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        await conn.exec_driver_sql(f'SET search_path TO "{schema}"')
        await conn.commit()
        await conn.run_sync(lambda c: setattr(c.dialect, "default_schema_name", schema))
        yield conn, schema
    finally:
        try:
            await conn.rollback()
        except Exception:
            pass
        await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await conn.commit()
        await conn.close()
        await engine.dispose()


async def _migrate(conn, schema, direction: str) -> None:
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    rev = _script().get_revision(_REVISION)

    def _apply(sync_conn):
        ctx = MigrationContext.configure(
            connection=sync_conn.execution_options(schema_translate_map={None: schema}),
            opts={"transaction_per_migration": True},
        )
        with ctx.begin_transaction(_per_migration=True):
            with Operations.context(ctx):
                getattr(rev.module, direction)()

    await conn.commit()
    await conn.run_sync(_apply)
    await conn.commit()


async def _rows(conn) -> dict[int, tuple]:
    rows = await conn.execute(text("SELECT id, status, post_ingest_completed_at FROM documents ORDER BY id"))
    return {r.id: (r.status, r.post_ingest_completed_at) for r in rows}


async def test_the_migration_backfills_processed_documents_and_round_trips(schema_conn):
    conn, schema = schema_conn
    # The pre-migration shape of the columns the migration touches.
    await conn.execute(text(
        "CREATE TABLE documents (id serial PRIMARY KEY, status varchar(50), "
        "processed_at timestamp, created_at timestamp)"
    ))
    p = datetime(2026, 12, 1, 10, 0)
    c = datetime(2026, 11, 30, 9, 0)
    await conn.execute(text(
        "INSERT INTO documents (status, processed_at, created_at) VALUES "
        "('completed', :p, :c), ('completed', NULL, :c), ('failed', :p, :c), ('pending', NULL, :c)"
    ), {"p": p, "c": c})
    await conn.commit()

    await _migrate(conn, schema, "upgrade")
    rows = await _rows(conn)
    assert rows[1] == ("completed", p)
    assert rows[2] == ("completed", c)
    assert rows[3][1] is None and rows[4][1] is None
    assert len(rows) == 4

    await _migrate(conn, schema, "downgrade")
    cols = (await conn.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = :s AND table_name = 'documents'"
    ), {"s": schema})).scalars().all()
    assert "post_ingest_completed_at" not in cols
    assert (await conn.execute(text("SELECT count(*) FROM documents"))).scalar() == 4

    await _migrate(conn, schema, "upgrade")
    assert (await _rows(conn))[1] == ("completed", p)
    # Running it again on the upgraded table is a no-op (fresh-install guard).
    await conn.execute(text("UPDATE documents SET post_ingest_completed_at = NULL WHERE id = 1"))
    await conn.commit()
    await _migrate(conn, schema, "upgrade")
    assert (await _rows(conn))[1] == ("completed", None)


# ---------------------------------------------------------------------------
# Edges of the worker and the chain
# ---------------------------------------------------------------------------

async def test_settling_a_reindex_reports_false_when_the_database_is_gone(monkeypatch):
    def _broken():
        raise ConnectionError("db down")

    monkeypatch.setattr(worker, "AsyncSessionLocal", _broken)
    assert await worker._settle_failed_reindex(1, ValueError("x")) is False


async def test_settle_leaves_a_settled_row_alone(db_session, own_session_to_test_db):
    from services.rag_service import settle_failed_reindex

    doc = await _doc(db_session, status=DOC_STATUS_FAILED)
    await settle_failed_reindex(db_session, doc.id, "late")
    await db_session.refresh(doc)
    assert doc.status == DOC_STATUS_FAILED and doc.error_message is None
    await settle_failed_reindex(db_session, 999_999, "gone")  # missing row: no error


async def test_a_reindex_of_a_document_without_chunks_ends_failed(
    db_session, own_session_to_test_db, no_chain,
):
    doc = await _doc(db_session, status=DOC_STATUS_COMPLETED)
    rag = _rag(db_session, {"status": "failed", "error": "file not found"})
    await rag.reindex_document(doc.id)
    assert await _status(db_session, doc.id) == DOC_STATUS_FAILED


async def test_the_sweep_holds_back_while_chains_are_queued(monkeypatch, own_session_to_test_db):
    monkeypatch.setattr(settings, "post_ingest_max_concurrent", 2)
    monkeypatch.setattr(post_ingest_chain, "in_flight_document_ids", lambda: {1, 2})
    rerun = AsyncMock(return_value=True)
    monkeypatch.setattr(RAGService, "rerun_post_ingest", rerun)
    assert await worker._post_ingest_catchup() == 0
    rerun.assert_not_awaited()


async def test_the_sweep_skips_in_flight_documents_and_survives_a_failing_one(
    db_session, own_session_to_test_db, monkeypatch,
):
    monkeypatch.setattr(settings, "post_ingest_max_concurrent", 4)
    long_ago = _now() - timedelta(hours=2)
    busy = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=long_ago)
    bad = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=long_ago)
    good = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=long_ago)
    monkeypatch.setattr(post_ingest_chain, "in_flight_document_ids", lambda: {busy.id})
    seen: list[int] = []

    async def _rerun(self, doc_id):
        seen.append(doc_id)
        if doc_id == bad.id:
            raise RuntimeError("parse exploded")
        return True

    monkeypatch.setattr(RAGService, "rerun_post_ingest", _rerun)
    assert await worker._post_ingest_catchup() == 1
    assert seen == [bad.id, good.id]


async def test_the_rerun_marks_an_unparsable_file_done(db_session, own_session_to_test_db, no_chain):
    doc = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=_now())
    rag = _rag(db_session, {"status": "failed", "error": "file not found"})
    assert await rag.rerun_post_ingest(doc.id) is True
    await db_session.refresh(doc)
    assert doc.post_ingest_completed_at is not None
    assert no_chain == []
    other = await _doc(db_session, status=DOC_STATUS_FAILED)
    assert await rag.rerun_post_ingest(other.id) is False


async def test_a_marker_write_failure_does_not_crash_the_chain(monkeypatch):
    async def _hooks(event, **kw):
        return []

    monkeypatch.setattr("utils.hooks.run_hooks", _hooks)
    monkeypatch.setattr(post_ingest_chain, "mark_done", AsyncMock(side_effect=ConnectionError("db down")))
    post_ingest_chain.schedule(4000, None, chunks=["x"])
    assert await post_ingest_chain.drain(5) == 0


async def test_a_quarantined_reindex_entry_is_settled_not_failed(monkeypatch):
    import types

    settle = AsyncMock(return_value=True)
    mark = AsyncMock(return_value=True)
    monkeypatch.setattr(worker, "_settle_failed_reindex", settle)
    monkeypatch.setattr(worker, "_mark_document_failed", mark)
    monkeypatch.setattr(settings, "worker_max_deliveries", 3)

    class _Redis:
        async def get(self, *_a):
            return "0"

        async def delete(self, *_a):
            return 1

    queue = types.SimpleNamespace(ack=AsyncMock())
    entry = types.SimpleNamespace(
        entry_id="7-0", params={"document_id": 7, "trigger": "user_reindex"}, delivery_count=9,
    )
    await worker._process_entry(_Redis(), queue, entry)
    settle.assert_awaited_once()
    mark.assert_not_awaited()
    queue.ack.assert_awaited_once_with("7-0")


async def test_the_worker_loop_runs_the_sweep_and_survives_its_errors(monkeypatch):
    monkeypatch.setattr("services.document_ingest_hooks.register_document_ingest_hooks", lambda: None)
    monkeypatch.setattr(settings, "worker_reclaim_interval_seconds", 0)
    monkeypatch.setattr(settings, "worker_post_ingest_sweep_interval_seconds", 1e-9)
    sweeps: list[bool] = []

    async def _sweep():
        sweeps.append(True)
        raise RuntimeError("sweep broke")

    monkeypatch.setattr(worker, "_post_ingest_catchup", _sweep)
    monkeypatch.setattr(post_ingest_chain, "drain", AsyncMock(side_effect=RuntimeError("drain broke")))

    class _Stop(Exception):
        pass

    class _Redis:
        async def set(self, *a, **kw):
            return True

        async def delete(self, *a):
            return 1

        async def aclose(self):
            return None

    class _Queue:
        def __init__(self, *a, **kw):
            self.reads = 0

        async def ensure_group(self):
            return None

        async def reclaim_stale(self):
            return []

        async def read_one(self, block_ms=0):
            self.reads += 1
            if self.reads > 1:
                raise _Stop()
            return None

        async def close(self):
            return None

    monkeypatch.setattr(worker.aioredis, "from_url", lambda *a, **kw: _Redis())
    monkeypatch.setattr(worker, "DocumentTaskQueue", _Queue)
    with pytest.raises(_Stop):
        await worker.main()
    assert len(sweeps) == 2


# ---------------------------------------------------------------------------
# PR review (#1846): circuit breaker, oversized chunks, visibility, sweep
# starvation, no transaction across a re-parse
# ---------------------------------------------------------------------------

class _FakeRedis:
    async def get(self, *_a):
        return None

    async def set(self, *_a, **_kw):
        return True

    async def delete(self, *_a):
        return 1

    async def incr(self, *_a):
        return 1

    async def expire(self, *_a):
        return True


class _AckQueue:
    def __init__(self):
        self.acked: list[str] = []

    async def ack(self, entry_id):
        self.acked.append(entry_id)


async def test_an_embedding_outage_pauses_the_queue_and_fails_no_document(
    db_session, own_session_to_test_db, no_chain, monkeypatch,
):
    import types

    monkeypatch.setattr(settings, "rag_parent_child_enabled", False)
    doc = await _doc(db_session)

    async def _down(self, text_):
        raise TimeoutError()

    monkeypatch.setattr(RAGService, "get_embedding", _down)
    monkeypatch.setattr(RAGService, "_contextualize_chunks", lambda self, c, s: _identity(c))
    monkeypatch.setattr(
        "services.document_processor.DocumentProcessor.process_document",
        lambda self, path, force_ocr=False: _identity(_result([_chunk(0, "ein Absatz")], "Feld")),
    )
    q = _AckQueue()
    entry = types.SimpleNamespace(entry_id="5-0", params={"document_id": doc.id}, delivery_count=1)
    await worker._process_entry(_FakeRedis(), q, entry)

    assert q.acked == []  # stays in the PEL
    assert worker._breaker.paused is True
    assert await _status(db_session, doc.id) == "pending"  # queued again, not failed


async def _identity(value):
    return value


async def test_a_db_blip_does_not_trip_the_embedding_breaker():
    from sqlalchemy.exc import OperationalError

    assert worker._is_embedding_outage(EmbeddingFailedError("x").with_traceback(None)) is False
    wrapped = EmbeddingFailedError("x")
    wrapped.__cause__ = TimeoutError()
    assert worker._is_embedding_outage(wrapped) is True
    terminal = EmbeddingFailedError("x")
    terminal.__cause__ = ValueError("bad request")
    assert worker._is_transient_error(terminal) is False
    assert worker._is_embedding_outage(OperationalError("s", {}, Exception("down"))) is False


async def test_the_breaker_probes_with_backoff_and_logs_only_state_changes(monkeypatch):
    monkeypatch.setattr(worker, "BREAKER_INITIAL_BACKOFF_S", 0.01)
    monkeypatch.setattr(worker, "BREAKER_MAX_BACKOFF_S", 0.04)
    answers = iter([False, False, False, True])
    probes: list[float] = []
    breaker = worker._EmbeddingBreaker()

    async def _probe():
        probes.append(breaker.backoff)
        return next(answers)

    monkeypatch.setattr(worker, "probe_embedding_endpoint", _probe)
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    try:
        breaker.trip(1)
        breaker.trip(2)  # already paused: no second log line
        assert await breaker.wait_until_healthy(asyncio.Event()) is True
    finally:
        logger.remove(sink)
    assert probes == [0.01, 0.02, 0.04, 0.04]  # doubling, capped
    assert breaker.paused is False and breaker.backoff == 0.01
    state_lines = [ln for ln in lines if "embedding endpoint" in ln]
    assert len(state_lines) == 2, state_lines  # paused + resumed, no probe chatter


async def test_the_breaker_gives_way_to_shutdown(monkeypatch):
    breaker = worker._EmbeddingBreaker()
    breaker.trip(1)
    stop = asyncio.Event()
    stop.set()
    assert await breaker.wait_until_healthy(stop) is False
    assert breaker.paused is True


async def test_the_paused_worker_reads_nothing_and_retakes_the_pel_on_resume(monkeypatch):
    monkeypatch.setattr("services.document_ingest_hooks.register_document_ingest_hooks", lambda: None)
    monkeypatch.setattr(settings, "worker_reclaim_interval_seconds", 0)
    monkeypatch.setattr(settings, "worker_post_ingest_sweep_interval_seconds", 0)
    monkeypatch.setattr(worker, "BREAKER_INITIAL_BACKOFF_S", 0.01)
    worker._breaker.trip(1)
    worker._breaker.backoff = 0.01
    monkeypatch.setattr(worker, "probe_embedding_endpoint", AsyncMock(return_value=True))
    events: list[str] = []

    class _Stop(Exception):
        pass

    class _Redis:
        async def set(self, *a, **kw):
            return True

        async def delete(self, *a):
            return 1

        async def aclose(self):
            return None

    class _Queue:
        def __init__(self, *a, **kw):
            pass

        async def ensure_group(self):
            return None

        async def reclaim_stale(self, min_idle_ms=None):
            events.append(f"reclaim:{min_idle_ms}")
            return []

        async def read_one(self, block_ms=0):
            events.append("read")
            raise _Stop()

        async def close(self):
            return None

    monkeypatch.setattr(worker.aioredis, "from_url", lambda *a, **kw: _Redis())
    monkeypatch.setattr(worker, "DocumentTaskQueue", _Queue)
    with pytest.raises(_Stop):
        await worker.main()
    # startup reclaim, then (paused) no read until the probe succeeded and the
    # PEL was re-taken at once.
    assert events == ["reclaim:None", "reclaim:0", "read"]


async def test_probe_embedding_endpoint(monkeypatch):
    import services.rag_service as rs

    class _Ok:
        async def embeddings(self, **kw):
            return types_ns(embedding=[0.1])

    class _Down:
        async def embeddings(self, **kw):
            raise ConnectionError("down")

    monkeypatch.setattr(rs, "get_embed_client", lambda: _Ok())
    assert await rs.probe_embedding_endpoint() is True
    monkeypatch.setattr(rs, "get_embed_client", lambda: _Down())
    assert await rs.probe_embedding_endpoint() is False


def types_ns(**kw):
    import types

    return types.SimpleNamespace(**kw)


class _ContextLimitedEmbedder:
    """Rejects input over ``limit`` chars the way Ollama does."""

    def __init__(self, limit: int):
        self.limit = limit
        self.sizes: list[int] = []
        self.accepted: list[int] = []

    async def __call__(self, text_: str):
        self.sizes.append(len(text_))
        if len(text_) > self.limit:
            raise RuntimeError("input length exceeds the context length (status code: 500)")
        self.accepted.append(len(text_))
        return _VEC


async def test_an_oversized_chunk_is_embedded_in_parts_and_kept_whole(
    db_session, own_session_to_test_db, no_chain, monkeypatch,
):
    monkeypatch.setattr(settings, "rag_parent_child_enabled", False)
    monkeypatch.setattr(settings, "rag_embed_max_chars", 4000)
    doc = await _doc(db_session)
    big = " ".join(f"Zeile{i} Betrag {i},00 EUR" for i in range(600))  # ~14k chars
    embedder = _ContextLimitedEmbedder(limit=4000)
    rag = _rag(db_session, _result([_chunk(0, big, "table")], big), embed=embedder)

    await rag.process_existing_document(doc.id)

    assert await _status(db_session, doc.id) == DOC_STATUS_COMPLETED
    stored = (await db_session.execute(
        select(DocumentChunk.content).where(DocumentChunk.document_id == doc.id)
    )).scalars().all()
    assert stored == [big]  # nothing dropped
    assert len(embedder.sizes) >= 4 and max(embedder.sizes) <= 4000


async def test_a_part_the_server_still_rejects_is_halved(db_session, own_session_to_test_db, monkeypatch):
    monkeypatch.setattr(settings, "rag_embed_max_chars", 100_000)
    rag = RAGService(db_session)
    embedder = _ContextLimitedEmbedder(limit=1500)
    rag.get_embedding = embedder
    vec = await rag.embed_chunk_text("wort " * 1200)  # 6000 chars
    assert len(vec) == EMBEDDING_DIMENSION
    assert embedder.sizes[0] == 6000  # tried whole first, then halved
    assert max(embedder.accepted) <= 1500
    assert sum(embedder.accepted) >= 5990  # every part embedded (cut whitespace aside)

    async def _other(text_):
        raise RuntimeError("model not found")

    rag.get_embedding = _other
    with pytest.raises(RuntimeError, match="model not found"):
        await rag.embed_chunk_text("wort " * 1200)


def test_split_for_embedding_loses_nothing():
    from services.rag_service import mean_embedding, split_for_embedding

    text_ = ("Absatz eins mit Worten.\n" * 300) + "X" * 5000
    parts = split_for_embedding(text_, 1000)
    assert all(len(p) <= 1000 for p in parts)
    assert "".join(parts).replace(" ", "").replace("\n", "") == text_.replace(" ", "").replace("\n", "")
    assert split_for_embedding("kurz", 1000) == ["kurz"]
    pooled = mean_embedding([[1.0, 0.0], [0.0, 1.0]])
    assert abs(sum(x * x for x in pooled) - 1.0) < 1e-9
    assert mean_embedding([[0.0, 0.0], [0.0, 0.0]]) == [0.0, 0.0]


class _StreamRedis:
    """xinfo/xpending/xrange over a fixed set of stream entries."""

    def __init__(self, entries: dict[str, int], pending: list[str], last_delivered: str):
        self.entries = entries
        self.pending = pending
        self.last_delivered = last_delivered

    async def xinfo_groups(self, stream):
        return [{"name": "docworker", "last-delivered-id": self.last_delivered}]

    async def xpending_range(self, stream, group, min, max, count):
        return [{"message_id": e} for e in self.pending if int(e.split("-")[0]) <= int(max)]

    async def xrange(self, stream, min, max):
        import json as _json

        def _ms(eid):
            return int(eid.split("-")[0])

        lo_excl = min.startswith("(")
        lo = min.lstrip("(")
        out = []
        for eid, doc_id in sorted(self.entries.items(), key=lambda kv: _ms(kv[0])):
            if lo_excl and _ms(eid) <= _ms(lo):
                continue
            if not lo_excl and lo not in ("-",) and _ms(eid) < _ms(lo):
                continue
            if _ms(eid) > (_ms(max) if "-" in max else int(max)):
                continue
            out.append((eid, {"payload": _json.dumps({"document_id": doc_id})}))
        return out


async def test_unfinished_documents_are_reported_by_id_and_never_failed(
    db_session, own_session_to_test_db, monkeypatch,
):
    import time as _time

    from services import ingest_health
    from services.scheduled_tasks import builtins

    old = _now() - timedelta(hours=30)
    stuck = await _doc(db_session, status="pending", created_at=old)
    chainless = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=old, created_at=old)
    fine = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=old, created_at=old,
                      post_ingest_completed_at=old)
    young = await _doc(db_session, status="pending")
    queued = await _doc(db_session, status="pending", processed_at=old, created_at=old)  # a reindex in the PEL
    backlog = await _doc(db_session, status="pending", processed_at=old, created_at=old)
    old_ms = int((_time.time() - 30 * 3600) * 1000)
    redis = _StreamRedis(
        entries={f"{old_ms}-0": queued.id, f"{old_ms + 1}-0": backlog.id, f"{old_ms - 5}-0": fine.id},
        pending=[f"{old_ms}-0"],
        last_delivered=f"{old_ms}-0",
    )
    monkeypatch.setattr("services.redis_client.get_redis", lambda: redis)
    monkeypatch.setattr(settings, "document_stuck_after_hours", 24)

    with pytest.raises(RuntimeError) as raised:
        await builtins._document_ingest_health_handler(None, {})
    msg = str(raised.value)
    for d in (stuck, chainless, queued, backlog):
        assert str(d.id) in msg
    assert "t.pdf" not in msg
    found = await ingest_health.find_unfinished_documents(24, redis=redis)
    assert found == {"queued": sorted([queued.id, backlog.id]), "stuck": [stuck.id], "chain_missing": [chainless.id]}
    assert young.id not in [i for ids in found.values() for i in ids]
    for d in (stuck, queued, backlog):
        assert await _status(db_session, d.id) == "pending"  # reported, not failed

    monkeypatch.setattr(settings, "document_stuck_after_hours", 0)
    assert (await ingest_health.check_document_ingest_health()).startswith("skipped")


async def test_the_health_check_is_quiet_without_a_stream_or_findings(
    db_session, own_session_to_test_db, monkeypatch,
):
    from redis.exceptions import ResponseError

    from services import ingest_health

    class _NoStream:
        async def xinfo_groups(self, stream):
            raise ResponseError("no such key")

    class _NoGroup:
        async def xinfo_groups(self, stream):
            return [{"name": "other"}]

    assert await ingest_health.queued_document_ids(_NoStream(), 10**13) == set()
    assert await ingest_health.queued_document_ids(_NoGroup(), 10**13) == set()
    monkeypatch.setattr("services.redis_client.get_redis", lambda: _NoStream())
    monkeypatch.setattr(settings, "document_stuck_after_hours", 24)
    assert "fertig" in await ingest_health.check_document_ingest_health()
    many = {f"{i}-0": i for i in range(1, 30)}
    text_ = ingest_health._describe({"queued": list(many.values()), "stuck": [], "chain_missing": []}, 24)
    assert "+9" in text_


async def test_a_document_whose_rerun_keeps_failing_is_excluded_and_stays_visible(
    db_session, own_session_to_test_db, monkeypatch,
):
    from services import ingest_health

    monkeypatch.setattr(settings, "post_ingest_max_concurrent", 4)
    long_ago = _now() - timedelta(hours=30)
    bad1 = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=long_ago)
    bad2 = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=long_ago + timedelta(seconds=1))
    good = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=long_ago + timedelta(seconds=2))
    seen: list[int] = []

    async def _rerun(self, doc_id):
        seen.append(doc_id)
        if doc_id in (bad1.id, bad2.id):
            raise RuntimeError("parse exploded")
        return True

    monkeypatch.setattr(RAGService, "rerun_post_ingest", _rerun)
    for _ in range(4):
        await worker._post_ingest_catchup()

    assert seen.count(bad1.id) == 3 and seen.count(bad2.id) == 3
    assert good.id in seen  # no longer starved behind the two
    for d in (bad1, bad2):
        await db_session.refresh(d)
        assert d.post_ingest_completed_at is None  # never marked done silently
    found = await ingest_health.find_unfinished_documents(24)
    assert bad1.id in found["chain_missing"] and bad2.id in found["chain_missing"]


async def test_no_transaction_is_held_across_the_reparse(
    db_session, own_session_to_test_db, async_engine, monkeypatch,
):
    long_ago = _now() - timedelta(hours=2)
    doc = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=long_ago)
    await db_session.rollback()  # the test's own session must not count
    idle_in_tx: list[int] = []

    async def _parse(self, path, force_ocr=False):
        async with async_engine.connect() as probe:
            n = (await probe.execute(text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'"
            ))).scalar()
        idle_in_tx.append(n)
        return _result([], "Feldtext " * 20)

    monkeypatch.setattr("services.document_processor.DocumentProcessor.process_document", _parse)
    monkeypatch.setattr("utils.hooks.run_hooks", AsyncMock(return_value=[]))
    assert await worker._post_ingest_catchup() == 1
    await post_ingest_chain.drain(5)
    assert idle_in_tx == [0]
    await db_session.refresh(doc)
    assert doc.post_ingest_completed_at is not None


async def test_a_rerun_yields_to_a_newer_run(db_session, own_session_to_test_db, monkeypatch, no_chain):
    doc = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=_now() - timedelta(hours=2))
    rag = RAGService(db_session)

    async def _parse(path, force_ocr=False):
        async with own_session_to_test_db() as other:
            await other.execute(text("UPDATE documents SET processed_at = now() WHERE id = :i"), {"i": doc.id})
            await other.commit()
        return _result([], "Feldtext " * 20)

    rag.processor.process_document = _parse
    assert await rag.rerun_post_ingest(doc.id) is False
    assert no_chain == []


# ---------------------------------------------------------------------------
# #1796 stays intact: Schicht A gets one window per page through the new chain
# ---------------------------------------------------------------------------

_PAGES = [
    "Seite eins: Rechnung Nr. 4711 vom 01.12.2026",
    "Seite zwei: Positionen und Beträge, Summe 120,00 EUR",
    "Seite drei: Zahlbar bis 31.12.2026, IBAN folgt",
]


@pytest.fixture
def recording_hook(monkeypatch):
    """A REAL post_document_ingest hook in the real registry (run_hooks is not
    stubbed); records the kwargs it receives."""
    from utils import hooks

    received: list[dict] = []

    async def _record(**kwargs):
        received.append(kwargs)

    monkeypatch.setitem(hooks._hooks, "post_document_ingest", [_record])
    return received


def _paged_result(chunks: list[dict]) -> dict:
    result = _result(chunks, "\n\n".join(_PAGES))
    result["field_pages"] = list(_PAGES)
    return result


def _assert_pages(received: list[dict], doc_id: int) -> None:
    assert len(received) == 1
    call = received[0]
    assert call["document_id"] == doc_id
    pages = call["field_pages"]
    assert pages is not None
    assert len(pages) == 3
    assert pages == _PAGES


async def test_field_pages_reach_the_hook_on_ingest(
    db_session, own_session_to_test_db, recording_hook, monkeypatch,
):
    monkeypatch.setattr(post_ingest_chain, "mark_done", AsyncMock(return_value=True))
    doc = await _doc(db_session)
    rag = _rag(db_session, _paged_result([_chunk(0, "Rechnung Nr. 4711")]))
    await rag.process_existing_document(doc.id)
    await post_ingest_chain.drain(5)
    _assert_pages(recording_hook, doc.id)


async def test_field_pages_reach_the_hook_on_reindex(
    db_session, own_session_to_test_db, recording_hook, monkeypatch,
):
    monkeypatch.setattr(post_ingest_chain, "mark_done", AsyncMock(return_value=True))
    doc, _old = await _indexed_doc(db_session)
    rag = _rag(db_session, _paged_result([_chunk(0, "neue Rechnung Nr. 4711")]))
    await rag.process_existing_document(doc.id, replace_chunks=True)
    await post_ingest_chain.drain(5)
    _assert_pages(recording_hook, doc.id)


async def test_field_pages_reach_the_hook_on_catch_up(
    db_session, own_session_to_test_db, recording_hook, monkeypatch,
):
    monkeypatch.setattr(post_ingest_chain, "mark_done", AsyncMock(return_value=True))
    doc = await _doc(db_session, status=DOC_STATUS_COMPLETED, processed_at=_now() - timedelta(hours=2))
    rag = _rag(db_session, _paged_result([]))
    assert await rag.rerun_post_ingest(doc.id) is True
    await post_ingest_chain.drain(5)
    _assert_pages(recording_hook, doc.id)
