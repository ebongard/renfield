"""Re-extraction of selected documents' facts — the plugin seam (#1849).

``services.fact_reextraction.request_fact_reextraction(db, user_id, ids)``
enqueues the existing ``user_reindex`` worker task for the documents the person
may WRITE, refuses every other id exactly like a nonexistent one, never enqueues
a document twice (also not under two concurrent calls), and handles every id —
no cap, the input is batched.

Real Postgres: the write rule reads atoms, KBs and shares, and the dedupe relies
on ``SELECT ... FOR UPDATE``. Only the Redis stream is replaced by a recorder.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import services.fact_reextraction as fr
from models.database import Document, KnowledgeBase, Role, User
from services import kb_shares_service as ks
from services.rag_service import RAGService
from utils.config import settings

pytestmark = [pytest.mark.backend, pytest.mark.database]


class _Recorder:
    """Stands in for the Redis stream: records each enqueued payload."""

    def __init__(self, fail_for: set[int] | None = None, delay: float = 0.0):
        self.payloads: list[dict] = []
        self.fail_for = fail_for or set()
        self.delay = delay

    def __call__(self, *args, **kwargs):  # DocumentTaskQueue(redis_client=...)
        return self

    async def enqueue(self, params: dict) -> str:
        if self.delay:
            await asyncio.sleep(self.delay)
        if params["document_id"] in self.fail_for:
            raise ConnectionError("redis down")
        self.payloads.append(params)
        return f"{len(self.payloads)}-0"

    @property
    def ids(self) -> list[int]:
        return [p["document_id"] for p in self.payloads]


@pytest.fixture
def queue(monkeypatch) -> _Recorder:
    rec = _Recorder()
    monkeypatch.setattr(fr, "DocumentTaskQueue", rec)
    monkeypatch.setattr("services.redis_client.get_redis", lambda: object())

    async def _alive() -> bool:
        return True

    monkeypatch.setattr(fr, "document_worker_is_alive", _alive)
    return rec


async def _user(db: AsyncSession, name: str, permissions: list[str]) -> User:
    role = Role(name=f"role-{name}", permissions=permissions, is_system=False)
    db.add(role)
    await db.flush()
    user = User(username=name, password_hash="x", role_id=role.id)
    db.add(user)
    await db.commit()
    return user


@pytest.fixture
async def people(db_session: AsyncSession, monkeypatch):
    """Two ordinary KB users with invented names; no circle memberships."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    mira = await _user(db_session, "mira", ["kb.own", "kb.shared"])
    tobin = await _user(db_session, "tobin", ["kb.own", "kb.shared"])
    return mira, tobin


async def _kb(db: AsyncSession, owner_id: int | None, name: str) -> int:
    kb = KnowledgeBase(name=name, is_active=True, owner_id=owner_id, default_circle_tier=0)
    db.add(kb)
    await db.commit()
    return kb.id


async def _doc(db: AsyncSession, kb_id: int, label: str, status: str = "completed") -> int:
    """The real create path (atom owner = KB owner), then the worker's end state."""
    doc = await RAGService(db).create_document_record(
        file_path=f"/tmp/{label}.pdf",
        knowledge_base_id=kb_id,
        filename=f"{label}.pdf",
        file_hash=f"h-{label}",
    )
    doc.status = status
    await db.commit()
    return doc.id


async def _status(db: AsyncSession, doc_id: int) -> str:
    return (await db.execute(select(Document.status).where(Document.id == doc_id))).scalar_one()


async def test_owner_enqueues_own_documents(db_session, people, queue):
    mira, _ = people
    kb = await _kb(db_session, mira.id, "Mira privat")
    a = await _doc(db_session, kb, "lease-a")
    b = await _doc(db_session, kb, "lease-b", status="failed")

    res = await fr.request_fact_reextraction(db_session, mira.id, [a, b])

    assert res.enqueued == [a, b]
    assert res.refused == res.already_queued == res.failed == res.not_reindexable == []
    assert queue.payloads == [
        {"document_id": a, "force_ocr": False, "user_id": mira.id, "trigger": "user_reindex"},
        {"document_id": b, "force_ocr": False, "user_id": mira.id, "trigger": "user_reindex"},
    ]
    assert await _status(db_session, a) == "pending"
    assert await _status(db_session, b) == "pending"


async def test_foreign_document_refused_like_a_missing_one(db_session, people, queue):
    mira, tobin = people
    own = await _doc(db_session, await _kb(db_session, mira.id, "Mira"), "own")
    foreign = await _doc(db_session, await _kb(db_session, tobin.id, "Tobin"), "foreign")
    missing = foreign + 1000

    res = await fr.request_fact_reextraction(db_session, mira.id, [foreign, missing, own])

    assert res.refused == [foreign, missing]
    assert res.enqueued == [own]
    assert queue.ids == [own]
    assert await _status(db_session, foreign) == "completed"
    # The two refusals are indistinguishable: same list, nothing else differs.
    only_foreign = await fr.request_fact_reextraction(db_session, mira.id, [foreign])
    only_missing = await fr.request_fact_reextraction(db_session, mira.id, [missing])
    assert (only_foreign.refused, only_missing.refused) == ([foreign], [missing])
    assert only_foreign.enqueued == only_missing.enqueued == []
    assert queue.ids == [own]


async def test_foreign_in_flight_or_split_document_still_refused(db_session, people, queue):
    """Refusal comes before every status branch: a foreign document that is
    pending or split-owned must not answer differently from a missing id."""
    mira, tobin = people
    kb = await _kb(db_session, tobin.id, "Tobin")
    pending = await _doc(db_session, kb, "t-pending", status="pending")
    split = await _doc(db_session, kb, "t-split", status="split_archived")

    res = await fr.request_fact_reextraction(db_session, mira.id, [pending, split])

    assert res.refused == [pending, split]
    assert res.already_queued == res.not_reindexable == []


async def test_kb_share_write_enqueues_read_refuses(db_session, people, queue):
    mira, tobin = people
    kb_w = await _kb(db_session, tobin.id, "Tobin geteilt schreibend")
    kb_r = await _kb(db_session, tobin.id, "Tobin geteilt lesend")
    await ks.share_kb(db_session, kb_w, mira.id, "write", granted_by=tobin.id)
    await ks.share_kb(db_session, kb_r, mira.id, "read", granted_by=tobin.id)
    await db_session.commit()
    w = await _doc(db_session, kb_w, "shared-w")
    r = await _doc(db_session, kb_r, "shared-r")

    res = await fr.request_fact_reextraction(db_session, mira.id, [w, r])

    assert res.enqueued == [w]
    assert res.refused == [r]


async def test_enqueue_is_idempotent(db_session, people, queue):
    mira, _ = people
    kb = await _kb(db_session, mira.id, "Mira")
    a = await _doc(db_session, kb, "a")
    queued = await _doc(db_session, kb, "queued", status="pending")
    running = await _doc(db_session, kb, "running", status="processing")

    first = await fr.request_fact_reextraction(db_session, mira.id, [a, a, queued, running])
    second = await fr.request_fact_reextraction(db_session, mira.id, [a])

    assert first.enqueued == [a]
    assert first.already_queued == [queued, running]
    assert second.enqueued == []
    assert second.already_queued == [a]
    assert queue.ids == [a]


async def test_concurrent_calls_enqueue_once(db_session, async_engine, people, queue):
    """Two callers at the same time (e.g. two owners pressing the button): the
    row lock serialises them, the second sees ``pending``."""
    mira, _ = people
    kb = await _kb(db_session, mira.id, "Mira")
    ids = [await _doc(db_session, kb, f"c{i}") for i in range(3)]
    queue.delay = 0.05  # widen the window between check and flip
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    async def _call():
        async with maker() as s:
            return await fr.request_fact_reextraction(s, mira.id, ids)

    r1, r2 = await asyncio.gather(_call(), _call())

    assert sorted(r1.enqueued + r2.enqueued) == ids
    assert sorted(r1.already_queued + r2.already_queued) == ids
    assert sorted(queue.ids) == ids


async def test_split_owned_document_not_reindexable(db_session, people, queue):
    mira, _ = people
    kb = await _kb(db_session, mira.id, "Mira")
    split = await _doc(db_session, kb, "combined", status="split_archived")

    res = await fr.request_fact_reextraction(db_session, mira.id, [split])

    assert res.not_reindexable == [split]
    assert queue.ids == []
    assert await _status(db_session, split) == "split_archived"


async def test_failed_enqueue_leaves_document_untouched(db_session, people, queue):
    mira, _ = people
    kb = await _kb(db_session, mira.id, "Mira")
    a = await _doc(db_session, kb, "a")
    b = await _doc(db_session, kb, "b")
    queue.fail_for = {a}

    res = await fr.request_fact_reextraction(db_session, mira.id, [a, b])

    assert res.failed == [a]
    assert res.enqueued == [b]
    assert await _status(db_session, a) == "completed"
    assert await _status(db_session, b) == "pending"


async def test_no_worker_raises_before_anything(db_session, people, queue, monkeypatch):
    mira, _ = people
    a = await _doc(db_session, await _kb(db_session, mira.id, "Mira"), "a")

    async def _dead() -> bool:
        return False

    monkeypatch.setattr(fr, "document_worker_is_alive", _dead)
    with pytest.raises(fr.DocumentWorkerUnavailableError):
        await fr.request_fact_reextraction(db_session, mira.id, [a])
    assert queue.ids == []
    assert await _status(db_session, a) == "completed"


async def test_every_document_handled_in_batches(db_session, people, queue, monkeypatch):
    """No cap: more ids than one batch are all enqueued."""
    mira, _ = people
    monkeypatch.setattr(fr, "BATCH_SIZE", 2)
    kb = await _kb(db_session, mira.id, "Mira")
    ids = [await _doc(db_session, kb, f"n{i}") for i in range(5)]

    res = await fr.request_fact_reextraction(db_session, mira.id, ids)

    assert res.enqueued == ids
    assert queue.ids == ids


async def test_unknown_user_refused_everything(db_session, people, queue):
    mira, _ = people
    a = await _doc(db_session, await _kb(db_session, mira.id, "Mira"), "a")

    for uid in (999_999, None):
        res = await fr.request_fact_reextraction(db_session, uid, [a])
        assert res.refused == [a]
    assert queue.ids == []


async def test_auth_off_allows_without_identity(db_session, queue, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", False)
    solo = await _user(db_session, "solo", [])
    a = await _doc(db_session, await _kb(db_session, solo.id, "Einzelplatz"), "a")

    res = await fr.request_fact_reextraction(db_session, None, [a])

    assert res.enqueued == [a]
    assert queue.payloads[0]["user_id"] is None


async def test_empty_input_does_nothing(db_session, queue, monkeypatch):
    async def _boom() -> bool:
        raise AssertionError("no worker check for an empty list")

    monkeypatch.setattr(fr, "document_worker_is_alive", _boom)
    res = await fr.request_fact_reextraction(db_session, 1, [])
    assert res == fr.FactReextractionResult()


async def test_unexpected_error_rolls_back_the_batch(db_session, people, queue, monkeypatch):
    mira, _ = people
    a = await _doc(db_session, await _kb(db_session, mira.id, "Mira"), "a")

    async def _explode(*_a, **_k):
        raise RuntimeError("acl backend down")

    monkeypatch.setattr("api.routes.knowledge.check_document_access", _explode)
    with pytest.raises(RuntimeError):
        await fr.request_fact_reextraction(db_session, mira.id, [a])
    # The session is usable again and the row is unchanged.
    assert (await db_session.execute(text("SELECT 1"))).scalar() == 1
    assert await _status(db_session, a) == "completed"


async def test_an_error_in_a_later_batch_keeps_the_earlier_batches_result(db_session, people, queue, monkeypatch):
    """Batch 1 is committed, batch 2 fails on its second document: the error
    still surfaces, but it carries what was done -- every id in exactly one list,
    the earlier batch's enqueued ids are not lost."""
    mira, _ = people
    monkeypatch.setattr(fr, "BATCH_SIZE", 2)
    kb = await _kb(db_session, mira.id, "Mira")
    ids = [await _doc(db_session, kb, f"n{i}") for i in range(5)]
    from api.routes import knowledge

    real = knowledge.check_document_access

    async def _explode_on_the_fourth(doc, *args, **kwargs):
        if doc.id == ids[3]:
            raise RuntimeError("acl backend down")
        return await real(doc, *args, **kwargs)

    monkeypatch.setattr("api.routes.knowledge.check_document_access", _explode_on_the_fourth)
    with pytest.raises(fr.FactReextractionInterrupted) as caught:
        await fr.request_fact_reextraction(db_session, mira.id, ids)

    res = caught.value.result
    # The third id was queued before the error: the worker runs a queued task
    # whatever the row says, so it counts as enqueued, its status flip rolled back.
    assert res.enqueued == ids[:3] and res.failed == ids[3:]
    assert queue.ids == ids[:3]
    assert [await _status(db_session, i) for i in ids] == [
        "pending", "pending", "completed", "completed", "completed"]
    assert isinstance(caught.value, RuntimeError)
