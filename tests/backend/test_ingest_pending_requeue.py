"""A `pending` row whose worker enqueue was lost heals on the re-push (#1836).

``ingest_document`` commits the row, then enqueues. A failed enqueue left the row
``pending`` with no task, and every re-push answered RETRY forever. Now a re-push
that finds such a row older than ``INGEST_PENDING_REQUEUE_MINUTES`` re-enqueues
it — once per window, under an atomic claim, and never when the document worker
has already picked it up. Real Postgres; Redis is a fake whose ``SET NX`` is
atomic the way Redis's is.
"""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import text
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

    def __init__(self, *, fail_xadd: bool = False, on_xadd=None):
        self.store: dict[str, str] = {}
        self.ttl: dict[str, int | None] = {}
        self.entries: list[dict] = []
        self.fail_xadd = fail_xadd
        self.on_xadd = on_xadd

    async def set(self, key, value, nx=False, ex=None):
        await asyncio.sleep(0)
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


async def _doc(db, *, status=DOC_STATUS_PENDING, age_min=THRESHOLD_MIN + 5, file_hash=None):
    import hashlib

    doc = Document(
        filename="scan.pdf",
        file_path="/uploads/scan.pdf",
        file_hash=file_hash or hashlib.sha256(PDF).hexdigest(),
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


# --- the helper --------------------------------------------------------------

async def test_a_stale_pending_row_is_reenqueued_once(db_session, requeue):
    doc = await _doc(db_session)
    redis = FakeRedis()
    assert await requeue.requeue_stale_pending(db_session, doc, redis=redis, user_id=None) is True
    assert len(redis.entries) == 1
    assert redis.entries[0]["stream"] == "renfield:tasks:document"
    key = requeue.REQUEUE_CLAIM_KEY.format(doc_id=doc.id)
    assert redis.ttl[key] == THRESHOLD_MIN * 60  # the claim spans one window

    # The next redelivery inside the window adds nothing.
    assert await requeue.requeue_stale_pending(db_session, doc, redis=redis, user_id=None) is False
    assert len(redis.entries) == 1


async def test_a_young_pending_row_is_left_to_the_queue(db_session, requeue):
    doc = await _doc(db_session, age_min=THRESHOLD_MIN - 5)
    redis = FakeRedis()
    assert await requeue.requeue_stale_pending(db_session, doc, redis=redis, user_id=None) is False
    assert redis.entries == [] and redis.store == {}


@pytest.mark.parametrize(
    "status", [DOC_STATUS_PROCESSING, DOC_STATUS_COMPLETED, DOC_STATUS_SPLIT_PENDING]
)
async def test_only_pending_is_ever_requeued(db_session, requeue, status):
    doc = await _doc(db_session, status=status)
    redis = FakeRedis()
    assert await requeue.requeue_stale_pending(db_session, doc, redis=redis, user_id=None) is False
    assert redis.entries == []


async def test_threshold_zero_never_requeues(db_session, requeue, monkeypatch):
    monkeypatch.setattr(requeue.settings, "ingest_pending_requeue_minutes", 0)
    doc = await _doc(db_session, age_min=10_000)
    redis = FakeRedis()
    assert await requeue.requeue_stale_pending(db_session, doc, redis=redis, user_id=None) is False
    assert redis.entries == []


async def test_a_failed_enqueue_releases_the_claim(db_session, requeue, sessions):
    doc = await _doc(db_session)
    doc_id = doc.id
    redis = FakeRedis(fail_xadd=True)
    assert await requeue.requeue_stale_pending(db_session, doc, redis=redis, user_id=None) is False
    assert redis.store == {}, "a lost enqueue must not block the next redelivery"
    assert await _status(sessions, doc_id) == DOC_STATUS_PENDING

    redis.fail_xadd = False
    async with sessions() as db:
        fresh = await db.get(Document, doc_id)
        assert await requeue.requeue_stale_pending(db, fresh, redis=redis, user_id=None) is True
    assert len(redis.entries) == 1


# --- the races -----------------------------------------------------------------

async def test_concurrent_redeliveries_enqueue_exactly_once(db_session, requeue, sessions):
    """Several pods / a watcher retry racing the next poll: one task, not N."""
    doc_id = (await _doc(db_session)).id
    redis = FakeRedis()

    async def redeliver():
        async with sessions() as db:
            row = await db.get(Document, doc_id)
            return await requeue.requeue_stale_pending(db, row, redis=redis, user_id=None)

    results = await asyncio.gather(*(redeliver() for _ in range(5)))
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
    assert await requeue.requeue_stale_pending(db_session, doc, redis=redis, user_id=None) is False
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
    assert await requeue.requeue_stale_pending(db_session, doc, redis=redis, user_id=None) is True
    assert blocked == {"lock_timeout": True}, blocked
    assert len(redis.entries) == 1


# --- through the bridge --------------------------------------------------------

async def test_a_repush_of_an_orphaned_row_requeues_it_through_the_bridge(
    db_session, monkeypatch, sessions,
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


async def test_a_claim_release_failure_is_only_logged(db_session, requeue):
    """The TTL frees the claim anyway: a Redis error while releasing it never
    turns the RETRY answer into a 5xx."""

    class _BrokenEval(FakeRedis):
        async def eval(self, *args):
            raise ConnectionError("redis gone")

    doc = await _doc(db_session)
    redis = _BrokenEval(fail_xadd=True)
    assert await requeue.requeue_stale_pending(db_session, doc, redis=redis, user_id=None) is False
    assert redis.entries == []
