"""A `pending` row whose worker enqueue was lost heals on the re-push (#1836).

``ingest_document`` commits the row, then enqueues. A failed enqueue left the row
``pending`` with no task, and every re-push answered RETRY forever. Now a re-push
that finds such a row older than ``INGEST_PENDING_REQUEUE_MINUTES`` re-enqueues
it — once per window, under an atomic claim, and never when the document worker
has already picked it up. It never raises (Redis down → RETRY as before), never
touches the caller's session, and never holds the row lock unboundedly.
Real Postgres; Redis is a fake whose ``SET NX`` is atomic the way Redis's is.
"""

import asyncio
import hashlib
import time
from datetime import timedelta

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import services.folder_ingest as fi
from models.database import (
    DOC_STATUS_COMPLETED,
    DOC_STATUS_PENDING,
    DOC_STATUS_PROCESSING,
    DOC_STATUS_SPLIT_PENDING,
    Document,
    _utcnow,
)
from services.folder_ingest import IngestMeta, IngestStatus, ingest_document

pytestmark = [pytest.mark.backend, pytest.mark.database]

PDF = b"%PDF-1.4 lost enqueue"
THRESHOLD_MIN = 30


class FakeRedis:
    """SET NX / compare-and-delete / XADD. The awaits before the atomic section
    let concurrent callers interleave right up to the claim, like real clients."""

    def __init__(self, *, fail_xadd=False, fail_set=False, hang_xadd=False, on_xadd=None):
        self.store: dict[str, str] = {}
        self.ttl: dict[str, int | None] = {}
        self.entries: list[dict] = []
        self.fail_xadd = fail_xadd
        self.fail_set = fail_set
        self.hang_xadd = hang_xadd
        self.on_xadd = on_xadd

    async def set(self, key, value, nx=False, ex=None):
        await asyncio.sleep(0)
        if self.fail_set:
            raise ConnectionError("redis down")
        if nx and key in self.store:
            return None
        self.store[key] = value
        self.ttl[key] = ex
        return True

    async def eval(self, script, numkeys, key, token):
        if self.store.get(key) == token:
            del self.store[key]
            return 1
        return 0

    async def xadd(self, stream, fields):
        await asyncio.sleep(0)
        if self.fail_xadd:
            raise ConnectionError("redis down")
        if self.hang_xadd:
            await asyncio.sleep(3600)
        if self.on_xadd is not None:
            await self.on_xadd()
        self.entries.append({"stream": stream, **fields})
        return f"{len(self.entries)}-0"


@pytest.fixture
def requeue(monkeypatch):
    from services import ingest_requeue

    monkeypatch.setattr(ingest_requeue.settings, "ingest_pending_requeue_minutes", THRESHOLD_MIN)
    return ingest_requeue


@pytest.fixture
def sessions(async_engine):
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


async def _doc(db, *, status=DOC_STATUS_PENDING, age_min=THRESHOLD_MIN + 5, content=PDF):
    doc = Document(
        filename="scan.pdf",
        file_path="/uploads/scan.pdf",
        file_hash=hashlib.sha256(content).hexdigest(),
        status=status,
        knowledge_base_id=None,
        created_at=_utcnow() - timedelta(minutes=age_min),
    )
    db.add(doc)
    await db.commit()
    await db.refresh(doc)
    return doc


async def _status(sessions, doc_id):
    async with sessions() as db:
        return (await db.execute(
            text("SELECT status FROM documents WHERE id = :id"), {"id": doc_id}
        )).scalar_one()


async def _run(requeue, doc, redis, sessions):
    return await requeue.requeue_stale_pending(
        doc, get_redis=lambda: redis, user_id=None, session_factory=sessions,
    )


async def _row_is_unlocked(sessions, doc_id):
    """True when another session can take the row lock at once."""
    async with sessions() as other:
        await other.execute(text("SET LOCAL lock_timeout = '200ms'"))
        try:
            await other.execute(
                text("SELECT id FROM documents WHERE id = :id FOR UPDATE"), {"id": doc_id}
            )
            return True
        except DBAPIError:
            return False
        finally:
            await other.rollback()


# --- the helper --------------------------------------------------------------

async def test_a_stale_pending_row_is_reenqueued_once(db_session, requeue, sessions):
    doc = await _doc(db_session)
    redis = FakeRedis()
    assert await _run(requeue, doc, redis, sessions) is True
    assert len(redis.entries) == 1
    assert redis.entries[0]["stream"] == "renfield:tasks:document"
    key = requeue.REQUEUE_CLAIM_KEY.format(doc_id=doc.id)
    assert redis.ttl[key] == THRESHOLD_MIN * 60  # the claim spans one window
    assert await _row_is_unlocked(sessions, doc.id)  # committed, lock gone

    # The next redelivery inside the window adds nothing.
    assert await _run(requeue, doc, redis, sessions) is False
    assert len(redis.entries) == 1


async def test_a_young_pending_row_is_left_to_the_queue(db_session, requeue, sessions):
    doc = await _doc(db_session, age_min=THRESHOLD_MIN - 5)
    redis = FakeRedis()
    assert await _run(requeue, doc, redis, sessions) is False
    assert redis.entries == [] and redis.store == {}


@pytest.mark.parametrize(
    "status", [DOC_STATUS_PROCESSING, DOC_STATUS_COMPLETED, DOC_STATUS_SPLIT_PENDING]
)
async def test_only_pending_is_ever_requeued(db_session, requeue, sessions, status):
    doc = await _doc(db_session, status=status)
    redis = FakeRedis()
    assert await _run(requeue, doc, redis, sessions) is False
    assert redis.entries == []


async def test_threshold_zero_never_requeues(db_session, requeue, sessions, monkeypatch):
    monkeypatch.setattr(requeue.settings, "ingest_pending_requeue_minutes", 0)
    doc = await _doc(db_session, age_min=10_000)
    redis = FakeRedis()
    assert await _run(requeue, doc, redis, sessions) is False
    assert redis.entries == []


async def test_a_failed_enqueue_releases_the_claim(db_session, requeue, sessions):
    doc = await _doc(db_session)
    redis = FakeRedis(fail_xadd=True)
    assert await _run(requeue, doc, redis, sessions) is False
    assert redis.store == {}, "a lost enqueue must not block the next redelivery"
    assert await _status(sessions, doc.id) == DOC_STATUS_PENDING
    assert await _row_is_unlocked(sessions, doc.id)

    redis.fail_xadd = False
    assert await _run(requeue, doc, redis, sessions) is True
    assert len(redis.entries) == 1


async def test_a_claim_release_failure_is_only_logged(db_session, requeue, sessions):
    """The TTL frees the claim anyway: a Redis error while releasing it never
    turns the RETRY answer into a 5xx."""

    class _BrokenEval(FakeRedis):
        async def eval(self, *args):
            raise ConnectionError("redis gone")

    doc = await _doc(db_session)
    redis = _BrokenEval(fail_xadd=True)
    assert await _run(requeue, doc, redis, sessions) is False
    assert redis.entries == []


# --- review #1: Redis down never raises ------------------------------------------

async def test_redis_down_at_the_claim_returns_false(db_session, requeue, sessions):
    doc = await _doc(db_session)
    assert await _run(requeue, doc, FakeRedis(fail_set=True), sessions) is False


async def test_a_redis_client_that_cannot_be_built_returns_false(db_session, requeue, sessions):
    doc = await _doc(db_session)

    def broken():
        raise ValueError("bad REDIS_URL")

    assert await requeue.requeue_stale_pending(
        doc, get_redis=broken, user_id=None, session_factory=sessions,
    ) is False


async def test_redis_down_keeps_the_old_retry_answer_through_the_bridge(
    db_session, monkeypatch, own_session_to_test_db,
):
    monkeypatch.setattr(fi.settings, "ingest_pending_requeue_minutes", THRESHOLD_MIN)
    monkeypatch.setattr(fi, "get_redis", lambda: FakeRedis(fail_set=True))
    doc_id = (await _doc(db_session)).id

    out = await ingest_document(PDF, IngestMeta(filename="scan.pdf"), db=db_session, kb_id=None)
    assert (out.status, out.document_id, out.detail) == (IngestStatus.RETRY, doc_id, "in_progress")


# --- review #4: the row lock is bounded -------------------------------------------

async def test_a_hung_redis_cannot_keep_the_row_lock(db_session, requeue, sessions, monkeypatch):
    monkeypatch.setattr(requeue, "ENQUEUE_TIMEOUT_S", 0.2)
    doc = await _doc(db_session)
    redis = FakeRedis(hang_xadd=True)
    started = time.monotonic()
    assert await _run(requeue, doc, redis, sessions) is False
    assert time.monotonic() - started < 5
    assert await _row_is_unlocked(sessions, doc.id)
    assert redis.store == {}  # claim released: the next re-push may try again


async def test_a_lock_held_elsewhere_cannot_hang_the_push(
    db_session, requeue, sessions, monkeypatch,
):
    monkeypatch.setattr(requeue, "LOCK_TIMEOUT_MS", 200)
    doc = await _doc(db_session)
    redis = FakeRedis()
    async with sessions() as holder:
        await holder.execute(
            text("SELECT id FROM documents WHERE id = :id FOR UPDATE"), {"id": doc.id}
        )
        started = time.monotonic()
        assert await _run(requeue, doc, redis, sessions) is False
        assert time.monotonic() - started < 5
        await holder.rollback()
    assert redis.entries == [] and redis.store == {}


# --- the races -----------------------------------------------------------------

async def test_concurrent_redeliveries_enqueue_exactly_once(db_session, requeue, sessions):
    """Several pods / a watcher retry racing the next poll: one task, not N."""
    doc = await _doc(db_session)
    redis = FakeRedis()

    results = await asyncio.gather(*(_run(requeue, doc, redis, sessions) for _ in range(5)))
    assert sorted(results) == [False] * 4 + [True]
    assert len(redis.entries) == 1


async def test_a_row_the_worker_already_took_is_not_requeued(db_session, requeue, sessions):
    """The classify read saw `pending`; the worker flipped it to `processing` since."""
    doc = await _doc(db_session)  # stale ORM state: pending
    async with sessions() as worker:
        await worker.execute(
            text("UPDATE documents SET status = 'processing' WHERE id = :id"), {"id": doc.id}
        )
        await worker.commit()
    redis = FakeRedis()
    assert await _run(requeue, doc, redis, sessions) is False
    assert redis.entries == []
    assert redis.store == {}  # claim released — nothing was orphaned


async def test_the_worker_flip_waits_until_the_entry_is_in_the_stream(
    db_session, requeue, sessions,
):
    """The row lock spans the enqueue: the worker's pending→processing UPDATE
    cannot slip in between the re-check and the XADD."""
    doc = await _doc(db_session)
    blocked = {}

    async def worker_tries_to_flip():
        async with sessions() as worker:
            await worker.execute(text("SET lock_timeout = '300ms'"))
            try:
                await worker.execute(
                    text("UPDATE documents SET status = 'processing' WHERE id = :id"),
                    {"id": doc.id},
                )
                blocked["flipped"] = True
            except DBAPIError as exc:
                blocked["lock_timeout"] = "lock timeout" in str(exc).lower()
            await worker.rollback()

    redis = FakeRedis(on_xadd=worker_tries_to_flip)
    assert await _run(requeue, doc, redis, sessions) is True
    assert blocked == {"lock_timeout": True}, blocked
    assert len(redis.entries) == 1


# --- through the bridge --------------------------------------------------------

async def test_a_repush_of_an_orphaned_row_requeues_it_through_the_bridge(
    db_session, monkeypatch, sessions, own_session_to_test_db,
):
    """Negative control for the old code: it answered RETRY/in_progress forever
    and never added a task."""
    monkeypatch.setattr(fi.settings, "ingest_pending_requeue_minutes", THRESHOLD_MIN)
    redis = FakeRedis()
    monkeypatch.setattr(fi, "get_redis", lambda: redis)
    doc_id = (await _doc(db_session)).id

    first = await ingest_document(PDF, IngestMeta(filename="scan.pdf"), db=db_session, kb_id=None)
    assert (first.status, first.document_id, first.detail) == (
        IngestStatus.RETRY, doc_id, "requeued")
    assert len(redis.entries) == 1

    async with sessions() as db:
        second = await ingest_document(PDF, IngestMeta(filename="scan.pdf"), db=db, kb_id=None)
    assert (second.status, second.detail) == (IngestStatus.RETRY, "in_progress")
    assert len(redis.entries) == 1
    assert await _status(sessions, doc_id) == DOC_STATUS_PENDING


# --- review #2: the caller's session is never rolled back ------------------------

async def test_splitter_path_keeps_the_callers_objects_usable(
    db_session, monkeypatch, own_session_to_test_db,
):
    """The PDF splitter re-enters ``ingest_document`` with the WORKER's session.
    A child found stale-pending whose re-enqueue fails must leave that session's
    instances loaded — a rollback there expires them, and the next attribute
    access lazy-loads outside a greenlet (``MissingGreenlet``)."""
    monkeypatch.setattr(fi.settings, "ingest_pending_requeue_minutes", THRESHOLD_MIN)
    monkeypatch.setattr(fi, "get_redis", lambda: FakeRedis(fail_xadd=True))
    parent = await _doc(db_session, status=DOC_STATUS_PROCESSING, content=b"%PDF parent")
    child_bytes = b"%PDF-1.4 child 1"
    child = await _doc(db_session, content=child_bytes)

    out = await ingest_document(
        child_bytes, IngestMeta(filename="child-1.pdf"), db=db_session, kb_id=None,
        owner_user_id=None,
    )

    assert (out.status, out.document_id, out.detail) == (IngestStatus.RETRY, child.id, "in_progress")
    # Column attributes still loaded (a rollback would expire every one of them).
    assert {"id", "filename", "status"}.isdisjoint(inspect(parent).unloaded), (
        "the caller's session was rolled back")
    assert parent.filename == "scan.pdf" and parent.status == DOC_STATUS_PROCESSING
    # The worker's session goes on working.
    assert (await db_session.execute(text("SELECT 1"))).scalar_one() == 1
