"""Tests for the Paperless refile RE-ENQUEUER (light backend path).

After the OOM fix, the backend no longer runs Docling / the Paperless leg. It only
re-enqueues stragglers (docs that stayed paperless_state='pending' after completing)
as 'paperless_refile' worker tasks — the worker does the heavy filing. These verify
the enqueue behaviour + the grace window + the per-doc refile lease + owner
threading, with the DB + queue + redis mocked at their seams.
"""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

import services.paperless_reconciler as pr


def _fake_session(rows):
    """``rows`` is a list of ``(doc_id, owner_user_id)`` tuples — the reconciler
    now selects the owner via an atoms left-join, so the result is ``.all()``
    rows, not ``.scalars().all()``."""
    session = MagicMock()
    result = MagicMock()
    result.all.return_value = rows
    session.execute = AsyncMock(return_value=result)

    @asynccontextmanager
    async def _cm():
        yield session

    return _cm, session


def _fake_redis(acquired=True):
    """Redis mock whose lease ``set(... nx=True)`` returns True (acquired) or
    None (already leased → skip)."""
    r = MagicMock()
    r.set = AsyncMock(return_value=(True if acquired else None))
    return r


@pytest.mark.unit
@pytest.mark.asyncio
async def test_no_stragglers_is_noop(monkeypatch):
    cm, _ = _fake_session([])
    monkeypatch.setattr(pr, "AsyncSessionLocal", cm)
    q = MagicMock()
    q.enqueue = AsyncMock()
    monkeypatch.setattr(pr, "DocumentTaskQueue", MagicMock(return_value=q))
    monkeypatch.setattr(pr, "get_redis", MagicMock(return_value=_fake_redis()))
    await pr.reenqueue_pending_paperless()
    q.enqueue.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_reenqueues_pending_stragglers_with_owner(monkeypatch):
    cm, _ = _fake_session([(5, 100), (9, 200)])
    monkeypatch.setattr(pr, "AsyncSessionLocal", cm)
    q = MagicMock()
    q.enqueue = AsyncMock()
    monkeypatch.setattr(pr, "DocumentTaskQueue", MagicMock(return_value=q))
    monkeypatch.setattr(pr, "get_redis", MagicMock(return_value=_fake_redis()))
    await pr.reenqueue_pending_paperless()
    assert q.enqueue.await_count == 2
    payloads = [c.args[0] for c in q.enqueue.await_args_list]
    assert {p["document_id"] for p in payloads} == {5, 9}
    assert all(p["trigger"] == "paperless_refile" for p in payloads)
    # Owner is threaded so the worker refile files with owner-scoped metadata.
    by_id = {p["document_id"]: p["user_id"] for p in payloads}
    assert by_id == {5: 100, 9: 200}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_lease_skips_already_enqueued(monkeypatch):
    # A doc whose refile is still in flight (lease held) must NOT be re-enqueued.
    cm, _ = _fake_session([(5, 100)])
    monkeypatch.setattr(pr, "AsyncSessionLocal", cm)
    q = MagicMock()
    q.enqueue = AsyncMock()
    monkeypatch.setattr(pr, "DocumentTaskQueue", MagicMock(return_value=q))
    monkeypatch.setattr(pr, "get_redis", MagicMock(return_value=_fake_redis(acquired=False)))
    await pr.reenqueue_pending_paperless()
    q.enqueue.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_null_owner_threads_none(monkeypatch):
    # atoms left-join miss (dev/SQLite doc with atom_id NULL) → user_id None,
    # still enqueued (owner is a metadata-quality refinement, not required).
    cm, _ = _fake_session([(7, None)])
    monkeypatch.setattr(pr, "AsyncSessionLocal", cm)
    q = MagicMock()
    q.enqueue = AsyncMock()
    monkeypatch.setattr(pr, "DocumentTaskQueue", MagicMock(return_value=q))
    monkeypatch.setattr(pr, "get_redis", MagicMock(return_value=_fake_redis()))
    await pr.reenqueue_pending_paperless()
    assert q.enqueue.await_args.args[0] == {
        "document_id": 7,
        "trigger": "paperless_refile",
        "user_id": None,
    }


@pytest.mark.unit
@pytest.mark.asyncio
async def test_query_filters_pending_completed_and_null_processed_at(monkeypatch):
    # The scan must filter on paperless_state=pending, status=completed, and
    # (processed_at < cutoff OR processed_at IS NULL) — the last so an anomalous
    # NULL-processed_at completed row isn't dropped forever by SQL NULL semantics.
    cm, session = _fake_session([])
    monkeypatch.setattr(pr, "AsyncSessionLocal", cm)
    monkeypatch.setattr(pr, "DocumentTaskQueue", MagicMock())
    monkeypatch.setattr(pr, "get_redis", MagicMock(return_value=_fake_redis()))
    await pr.reenqueue_pending_paperless()
    assert session.execute.await_count == 1
    compiled = str(session.execute.await_args.args[0])
    assert "processed_at" in compiled
    assert "paperless_state" in compiled
    assert "status" in compiled
    assert "IS NULL" in compiled


# ---------------------------------------------------------------------------
# Id heal: `done` rows without a Paperless id (real Postgres)
# ---------------------------------------------------------------------------
#
# Before the MD5 fix the id lookup hashed SHA-256, so filings that settled
# `done` without a `related_document` never got their Paperless id. The heal
# pass in the same reconciler tick resolves them by the stored file's MD5.

_HEAL_PATH = "/data/heal/doc-{n}.pdf"


class _FakeRedis:
    """In-memory SET NX EX — the "checked recently" claim without a Redis."""

    def __init__(self):
        self.keys: set[str] = set()

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return True


@pytest.fixture
def heal_sessions(monkeypatch, db_session):
    """Bind the reconciler's own sessions to the test database and count the
    ones currently open, so a test can assert none is held across the resolve."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    smk = async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False)
    state = {"open": 0}

    @asynccontextmanager
    async def _counting():
        state["open"] += 1
        try:
            async with smk() as s:
                yield s
        finally:
            state["open"] -= 1

    monkeypatch.setattr(pr, "AsyncSessionLocal", _counting)
    redis = _FakeRedis()
    monkeypatch.setattr(pr, "get_redis", MagicMock(return_value=redis))
    return smk, state, redis


async def _mk_doc(smk, n: int, **kw) -> int:
    from models.database import Document

    fields = dict(
        filename=f"doc-{n}.pdf",
        file_path=_HEAL_PATH.format(n=n),
        file_hash=f"{n:064d}",
        status="completed",
        paperless_state="done",
        paperless_document_id=None,
    )
    fields.update(kw)
    async with smk() as db:
        doc = Document(**fields)
        db.add(doc)
        await db.commit()
        return doc.id


async def _pid(smk, doc_id: int):
    from models.database import Document

    async with smk() as db:
        return (await db.get(Document, doc_id)).paperless_document_id


def _resolver(mapping: dict, calls: list, hook=None):
    async def _resolve(file_path):
        calls.append(file_path)
        if hook is not None:
            await hook(file_path)
        return mapping.get(file_path)

    return _resolve


@pytest.mark.database
class TestHealUnlinkedPaperlessIds:
    async def test_links_a_resolvable_done_row(self, monkeypatch, heal_sessions):
        smk, _, _ = heal_sessions
        doc_id = await _mk_doc(smk, 1)
        calls: list[str] = []
        monkeypatch.setattr(
            pr, "_resolve_paperless_id_by_file",
            _resolver({_HEAL_PATH.format(n=1): 4711}, calls),
        )

        linked = await pr.heal_unlinked_paperless_ids()

        assert linked == 1
        assert await _pid(smk, doc_id) == 4711

    async def test_skips_split_archived_and_rows_outside_the_filter(
        self, monkeypatch, heal_sessions
    ):
        smk, _, _ = heal_sessions
        archived = await _mk_doc(smk, 1, status="split_archived")
        pending = await _mk_doc(smk, 2, paperless_state="pending")
        linked_already = await _mk_doc(smk, 3, paperless_document_id=99)
        target = await _mk_doc(smk, 4)
        calls: list[str] = []
        monkeypatch.setattr(
            pr, "_resolve_paperless_id_by_file",
            _resolver({_HEAL_PATH.format(n=n): 1000 + n for n in range(1, 5)}, calls),
        )

        await pr.heal_unlinked_paperless_ids()

        assert calls == [_HEAL_PATH.format(n=4)]
        assert await _pid(smk, archived) is None
        assert await _pid(smk, pending) is None
        assert await _pid(smk, linked_already) == 99
        assert await _pid(smk, target) == 1004

    async def test_no_match_stays_unlinked_and_is_not_requeried_within_ttl(
        self, monkeypatch, heal_sessions
    ):
        smk, _, redis = heal_sessions
        doc_id = await _mk_doc(smk, 1)
        calls: list[str] = []
        monkeypatch.setattr(pr, "_resolve_paperless_id_by_file", _resolver({}, calls))

        assert await pr.heal_unlinked_paperless_ids() == 0
        assert await pr.heal_unlinked_paperless_ids() == 0

        assert calls == [_HEAL_PATH.format(n=1)]  # asked once, not every tick
        assert await _pid(smk, doc_id) is None
        assert pr._HEAL_CHECKED_KEY.format(doc_id=doc_id) in redis.keys

    async def test_checked_rows_do_not_starve_the_rows_behind_them(
        self, monkeypatch, heal_sessions
    ):
        smk, _, _ = heal_sessions
        monkeypatch.setattr(pr.settings, "paperless_reconciler_batch", 2)
        ids = [await _mk_doc(smk, n) for n in range(1, 6)]
        calls: list[str] = []
        monkeypatch.setattr(pr, "_resolve_paperless_id_by_file", _resolver({}, calls))

        for _ in range(3):
            await pr.heal_unlinked_paperless_ids()

        # Batch of 2 per tick, in id order, each row asked exactly once.
        assert calls == [_HEAL_PATH.format(n=n) for n in range(1, 6)]
        for i in ids:
            assert await _pid(smk, i) is None

    async def test_never_overwrites_an_id_set_meanwhile(self, monkeypatch, heal_sessions):
        from sqlalchemy import update

        from models.database import Document

        smk, _, _ = heal_sessions
        doc_id = await _mk_doc(smk, 1)

        async def _concurrent_filing(_path):
            async with smk() as db:
                await db.execute(
                    update(Document)
                    .where(Document.id == doc_id)
                    .values(paperless_document_id=555)
                )
                await db.commit()

        calls: list[str] = []
        monkeypatch.setattr(
            pr, "_resolve_paperless_id_by_file",
            _resolver({_HEAL_PATH.format(n=1): 4711}, calls, hook=_concurrent_filing),
        )

        linked = await pr.heal_unlinked_paperless_ids()

        assert linked == 0
        assert await _pid(smk, doc_id) == 555

    async def test_no_session_is_open_during_the_paperless_lookup(
        self, monkeypatch, heal_sessions
    ):
        smk, state, _ = heal_sessions
        await _mk_doc(smk, 1)
        await _mk_doc(smk, 2)
        open_during_resolve: list[int] = []

        async def _record(_path):
            open_during_resolve.append(state["open"])

        monkeypatch.setattr(
            pr, "_resolve_paperless_id_by_file",
            _resolver({_HEAL_PATH.format(n=1): 1}, [], hook=_record),
        )

        await pr.heal_unlinked_paperless_ids()

        assert open_during_resolve == [0, 0]

    async def test_logs_counts_never_file_names(self, monkeypatch, heal_sessions):
        smk, _, _ = heal_sessions
        await _mk_doc(smk, 1)
        messages: list[str] = []
        monkeypatch.setattr(pr.logger, "info", lambda m, *a, **k: messages.append(m))
        monkeypatch.setattr(
            pr, "_resolve_paperless_id_by_file",
            _resolver({_HEAL_PATH.format(n=1): 7}, []),
        )

        await pr.heal_unlinked_paperless_ids()

        assert messages and all("doc-1" not in m for m in messages)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_scheduled_builtin_runs_the_heal_after_the_reenqueue(monkeypatch):
    from services.scheduled_tasks import builtins

    order: list[str] = []

    async def _reenqueue(*a, **k):
        order.append("reenqueue")

    async def _heal(*a, **k):
        order.append("heal")
        return 0

    monkeypatch.setattr(builtins.settings, "folder_ingest_to_paperless", True)
    monkeypatch.setattr(pr, "reenqueue_pending_paperless", _reenqueue)
    monkeypatch.setattr(pr, "heal_unlinked_paperless_ids", _heal, raising=False)

    assert await builtins._paperless_reconciler_handler(MagicMock(), {}) is None
    assert order == ["reenqueue", "heal"]
