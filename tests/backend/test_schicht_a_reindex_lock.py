"""Schicht A re-extraction concurrency guard.

Two overlapping re-extractions of ONE document each do write-new-then-purge-old
and would leave BOTH new fact sets behind (duplicate facts). The hook now takes a
per-document Postgres advisory lock (on a dedicated connection, so it spans the
mid-flight commit + post-commit purge); the loser skips.

- The `_resolve_lock_engine` / `_reindex_lock` no-op path is unit-tested (no PG).
- The hook behavior (writes unlocked, skips when locked, no duplicates under real
  concurrency) is tested against real Postgres — the hook opens its OWN
  AsyncSessionLocal and commits, so it needs a committed schema (pg_async_engine,
  which drop_all's on teardown), NOT the outer-txn `pg_db_session`.
"""
from __future__ import annotations

import asyncio
import datetime as dt
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from services.schicht_a_extractor import (
    _SCHICHT_A_REINDEX_LOCK_NS,
    ExtractedFact,
    SchichtAResult,
    _reindex_lock,
    _resolve_lock_engine,
    schicht_a_post_document_ingest_hook,
)

# ============================================================================
# Unit: the helper's non-Postgres no-op path (no DB)
# ============================================================================


class _FakeDialect:
    def __init__(self, name):
        self.name = name


class _FakeBind:
    def __init__(self, name):
        self.dialect = _FakeDialect(name)


@pytest.mark.unit
def test_resolve_lock_engine_unknown_bind_is_none():
    assert _resolve_lock_engine(object()) is None
    assert _resolve_lock_engine(None) is None


@pytest.mark.unit
async def test_reindex_lock_noop_on_sqlite():
    """Non-Postgres bind → always yields True (proceed unguarded), no SQL."""
    async with _reindex_lock(_FakeBind("sqlite"), 42) as got:
        assert got is True


@pytest.mark.unit
async def test_reindex_lock_noop_when_document_id_none():
    async with _reindex_lock(_FakeBind("postgresql"), None) as got:
        assert got is True


@pytest.mark.unit
async def test_reindex_lock_degrades_to_unlocked_on_connect_failure(monkeypatch):
    """Pool pressure / connect failure → degrade to UNLOCKED (yield True), never
    block or raise into the ingest path."""
    from services import schicht_a_extractor as mod

    class _BadEngine:
        def connect(self):
            async def _boom():
                raise RuntimeError("pool exhausted")
            return _boom()

    monkeypatch.setattr(mod, "_resolve_lock_engine", lambda bind: _BadEngine())
    async with mod._reindex_lock(_FakeBind("postgresql"), 7) as got:
        assert got is True


@pytest.mark.unit
async def test_reindex_lock_degrades_to_unlocked_on_connect_timeout(monkeypatch):
    """A hung lock-connection acquire times out and degrades to UNLOCKED."""
    from services import schicht_a_extractor as mod

    class _HangEngine:
        def connect(self):
            async def _hang():
                await asyncio.sleep(30)
            return _hang()

    monkeypatch.setattr(mod, "_resolve_lock_engine", lambda bind: _HangEngine())
    monkeypatch.setattr(mod, "_LOCK_CONN_ACQUIRE_TIMEOUT_S", 0.05)
    async with mod._reindex_lock(_FakeBind("postgresql"), 7) as got:
        assert got is True


# ============================================================================
# Real Postgres: the hook wires the lock in
# ============================================================================

pg = [pytest.mark.postgres, pytest.mark.asyncio]

_seq = 0


def _two_facts() -> SchichtAResult:
    return SchichtAResult(facts=[
        ExtractedFact(category="identifier", kind="steuernummer",
                      value="114/5876/5293", normalized_value="11458765293",
                      source="deterministic"),
        ExtractedFact(category="obligation", kind="zahlungsfrist", value="Rechnung",
                      obligation_date=dt.date(2026, 3, 15), source="llm"),
    ])


async def _seed_user_and_doc(engine, *, tier: int = 0) -> tuple[int, int]:
    """Create a committed user + document (no atom → hook owner = user_id)."""
    global _seq
    from models.database import Document, Role, User

    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        _seq += 1
        role = Role(name=f"reidx_role_{_seq}")
        s.add(role)
        await s.flush()
        user = User(username=f"reidx_u_{_seq}", email=f"reidx{_seq}@ex.test",
                    password_hash="x", role_id=role.id, is_active=True)
        s.add(user)
        await s.flush()
        doc = Document(filename="d.pdf", file_path="/x/d.pdf", status="completed",
                       circle_tier=tier)
        s.add(doc)
        await s.flush()
        uid, did = user.id, doc.id
        await s.commit()
    return uid, did


async def _count_facts(engine, doc_id: int) -> int:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        return int((await s.execute(
            text("SELECT count(*) FROM document_facts WHERE document_id = :d"),
            {"d": doc_id},
        )).scalar())


@pytest.fixture
def _patch_extractor(monkeypatch):
    """Enable the flag + stub the LLM extract/title so the hook writes a fixed set."""
    from services import schicht_a_extractor as mod

    monkeypatch.setattr(mod.settings, "schicht_a_extraction_enabled", True)
    monkeypatch.setattr(mod.SchichtAExtractor, "extract",
                        AsyncMock(return_value=_two_facts()))
    monkeypatch.setattr(mod, "generate_document_title", AsyncMock(return_value=None))


@pytest.fixture
def _wire_session(monkeypatch, pg_async_engine):
    """Point the hook's own AsyncSessionLocal at the test Postgres engine."""
    import services.database as db_mod

    monkeypatch.setattr(
        db_mod, "AsyncSessionLocal",
        async_sessionmaker(pg_async_engine, expire_on_commit=False),
    )


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_hook_writes_when_unlocked(pg_async_engine, _patch_extractor, _wire_session):
    uid, did = await _seed_user_and_doc(pg_async_engine)
    await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                              field_text="some field text")
    assert await _count_facts(pg_async_engine, did) == 2


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_hook_skips_when_document_lock_held(pg_async_engine, _patch_extractor, _wire_session):
    """A held per-document advisory lock makes the hook a no-op (writes nothing)."""
    uid, did = await _seed_user_and_doc(pg_async_engine)
    async with pg_async_engine.connect() as holder:
        got = (await holder.execute(
            text("SELECT pg_try_advisory_lock(:ns, :doc)"),
            {"ns": _SCHICHT_A_REINDEX_LOCK_NS, "doc": did},
        )).scalar()
        assert got is True
        try:
            await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                                      field_text="some field text")
            assert await _count_facts(pg_async_engine, did) == 0  # skipped
        finally:
            await holder.execute(
                text("SELECT pg_advisory_unlock(:ns, :doc)"),
                {"ns": _SCHICHT_A_REINDEX_LOCK_NS, "doc": did},
            )


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_concurrent_hooks_leave_exactly_one_fact_set(pg_async_engine, _patch_extractor, _wire_session):
    """Two concurrent re-extractions of the same document → exactly ONE fact set
    (no duplicates). Without the lock this leaves 4 (2 sets); with it, 2."""
    uid, did = await _seed_user_and_doc(pg_async_engine)
    await asyncio.gather(
        schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                            field_text="txt"),
        schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                            field_text="txt"),
    )
    assert await _count_facts(pg_async_engine, did) == 2


# ============================================================================
# A document that ends with NO facts says so (xidra doc 669, 2026-10-27)
# ============================================================================
# No facts means no generated title and no document date. That exit returned
# silently, and extract()'s own failure line named no document, so a factless
# document could not be traced back to its cause from the logs.


def _warnings(mock_logger) -> str:
    return " ".join(str(c.args[0]) for c in mock_logger.warning.call_args_list)


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_hook_names_the_document_when_extraction_yields_no_facts(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    from unittest.mock import patch

    from services import schicht_a_extractor as mod

    monkeypatch.setattr(mod.SchichtAExtractor, "extract", AsyncMock(
        return_value=SchichtAResult(facts=[], error="llm_extraction_failed")
    ))
    uid, did = await _seed_user_and_doc(pg_async_engine)

    with patch("services.schicht_a_extractor.logger") as mock_logger:
        await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                                  field_text="some field text")

    assert await _count_facts(pg_async_engine, did) == 0
    msg = _warnings(mock_logger)
    assert f"doc {did} produced no facts" in msg
    assert "llm_extraction_failed" in msg
    assert "some field text" not in msg  # counts only, never the content


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_hook_names_the_document_on_a_partial_extraction(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    """FIRST extraction: the LLM failed but the deterministic layer found facts.
    There is nothing to keep, so they are stored, and the failure is still
    attributed to the document."""
    from unittest.mock import patch

    from services import schicht_a_extractor as mod

    monkeypatch.setattr(mod.SchichtAExtractor, "extract",
                        AsyncMock(return_value=_partial()))
    uid, did = await _seed_user_and_doc(pg_async_engine)

    with patch("services.schicht_a_extractor.logger") as mock_logger:
        await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                                  field_text="some field text")

    assert await _fact_values(pg_async_engine, did) == ["114/5876/5293"]
    assert f"extraction for doc {did} failed (llm_extraction_failed)" in _warnings(mock_logger)


# ============================================================================
# A RE-extraction whose LLM step failed keeps the prior fact set
# ============================================================================
# On a reindex during an LLM outage the result holds only the deterministic
# subset. Write-new-then-purge-old replaced the full prior set with it, and the
# title and document date derived from the facts went with it, for good.


def _partial() -> SchichtAResult:
    """What extract() returns when the LLM fails: the deterministic facts only."""
    return SchichtAResult(
        facts=[f for f in _two_facts().facts if f.source == "deterministic"],
        error="llm_extraction_failed",
    )


async def _fact_values(engine, doc_id: int) -> list[str]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        return sorted(r[0] for r in (await s.execute(
            text("SELECT value FROM document_facts WHERE document_id = :d"),
            {"d": doc_id},
        )).all())


async def _doc_title_and_date(engine, doc_id: int):
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        return tuple((await s.execute(
            text("SELECT generated_title, document_date FROM documents WHERE id = :d"),
            {"d": doc_id},
        )).one())


async def _ingest_full_set(engine, monkeypatch) -> tuple[int, int]:
    """A document whose first extraction succeeded: two facts and a title."""
    from services import schicht_a_extractor as mod

    monkeypatch.setattr(mod, "generate_document_title",
                        AsyncMock(return_value="Rechnung Stadtwerke"))
    uid, did = await _seed_user_and_doc(engine)
    await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                              field_text="some field text")
    assert await _fact_values(engine, did) == ["114/5876/5293", "Rechnung"]
    return uid, did


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_reindex_with_llm_error_keeps_the_existing_facts(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    from unittest.mock import patch

    from services import schicht_a_extractor as mod

    uid, did = await _ingest_full_set(pg_async_engine, monkeypatch)
    before = await _doc_title_and_date(pg_async_engine, did)
    assert before[0] == "Rechnung Stadtwerke"

    monkeypatch.setattr(mod.SchichtAExtractor, "extract",
                        AsyncMock(return_value=_partial()))
    title = AsyncMock(return_value="Steuernummer")
    monkeypatch.setattr(mod, "generate_document_title", title)
    with patch("services.schicht_a_extractor.logger") as mock_logger:
        await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                                  field_text="some field text")

    assert await _fact_values(pg_async_engine, did) == ["114/5876/5293", "Rechnung"]
    assert await _doc_title_and_date(pg_async_engine, did) == before
    title.assert_not_awaited()
    msg = _warnings(mock_logger)
    assert (
        f"doc {did} re-extraction incomplete; kept 1 LLM fact(s), title and "
        f"document date; deterministic facts: 1 kept, 0 added, 0 removed"
    ) in msg
    assert "some field text" not in msg


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_reindex_without_error_replaces_the_facts(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    from services import schicht_a_extractor as mod

    uid, did = await _ingest_full_set(pg_async_engine, monkeypatch)

    fresh = SchichtAResult(facts=[
        ExtractedFact(category="identifier", kind="kundennummer", value="K-77",
                      normalized_value="k77", source="llm"),
    ])
    monkeypatch.setattr(mod.SchichtAExtractor, "extract", AsyncMock(return_value=fresh))
    monkeypatch.setattr(mod, "generate_document_title",
                        AsyncMock(return_value="Kundenkonto K-77"))
    await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                              field_text="some field text")

    assert await _fact_values(pg_async_engine, did) == ["K-77"]
    assert (await _doc_title_and_date(pg_async_engine, did))[0] == "Kundenkonto K-77"


# ============================================================================
# ... but refreshes the DETERMINISTIC facts from the new text
# ============================================================================
# A reindex after an audit re-OCR / VLM fallback exists to pick up cleaner text.
# Keeping the whole prior set on an LLM failure also kept the old regex
# identifiers (read from possibly garbled text) and threw the exact new ones
# away; a document whose LLM step always fails stayed frozen. Only the LLM facts,
# the title and the date are worth keeping; the deterministic facts are replaced.


async def _fact_rows(engine, doc_id: int) -> list[tuple]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        return [tuple(r) for r in (await s.execute(
            text(
                "SELECT id, atom_id, source, value, circle_tier, tier_overridden "
                "FROM document_facts WHERE document_id = :d ORDER BY value"
            ),
            {"d": doc_id},
        )).all()]


async def _atom_exists(engine, atom_id: str) -> bool:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        return bool((await s.execute(
            text("SELECT count(*) FROM atoms WHERE atom_id = :a"), {"a": atom_id}
        )).scalar())


async def _set_document_date(engine, doc_id: int, value: dt.date) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        await s.execute(
            text("UPDATE documents SET document_date = :v WHERE id = :d"),
            {"v": value, "d": doc_id},
        )
        await s.commit()


def _partial_with(value: str, normalized: str) -> SchichtAResult:
    return SchichtAResult(
        facts=[ExtractedFact(category="identifier", kind="steuernummer",
                             value=value, normalized_value=normalized,
                             source="deterministic")],
        error="llm_extraction_failed",
    )


async def _reindex_with(engine, monkeypatch, uid, did, result) -> AsyncMock:
    from services import schicht_a_extractor as mod

    monkeypatch.setattr(mod.SchichtAExtractor, "extract", AsyncMock(return_value=result))
    title = AsyncMock(return_value="Steuernummer")
    monkeypatch.setattr(mod, "generate_document_title", title)
    await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                              field_text="some field text")
    return title


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_reindex_with_llm_error_replaces_a_changed_deterministic_fact(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    uid, did = await _ingest_full_set(pg_async_engine, monkeypatch)
    await _set_document_date(pg_async_engine, did, dt.date(2026, 2, 1))
    before = await _doc_title_and_date(pg_async_engine, did)
    old_rows = {r[3]: r for r in await _fact_rows(pg_async_engine, did)}
    old_det, old_llm = old_rows["114/5876/5293"], old_rows["Rechnung"]

    # The cleaner text reads a different digit the old OCR had garbled.
    title = await _reindex_with(
        pg_async_engine, monkeypatch, uid, did,
        _partial_with("114/5876/5298", "11458765298"),
    )

    rows = {r[3]: r for r in await _fact_rows(pg_async_engine, did)}
    assert sorted(rows) == ["114/5876/5298", "Rechnung"]
    assert rows["Rechnung"] == old_llm                  # LLM fact untouched
    assert rows["114/5876/5298"][2] == "deterministic"
    assert not await _atom_exists(pg_async_engine, old_det[1])  # old atom purged
    assert await _atom_exists(pg_async_engine, rows["114/5876/5298"][1])
    assert await _doc_title_and_date(pg_async_engine, did) == before
    title.assert_not_awaited()


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_reindex_with_llm_error_keeps_an_unchanged_deterministic_row_and_its_override(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    uid, did = await _ingest_full_set(pg_async_engine, monkeypatch)
    maker = async_sessionmaker(pg_async_engine, expire_on_commit=False)
    async with maker() as s:
        await s.execute(
            text(
                "UPDATE document_facts SET circle_tier = 3, tier_overridden = true "
                "WHERE document_id = :d AND source = 'deterministic'"
            ),
            {"d": did},
        )
        await s.commit()
    before = await _fact_rows(pg_async_engine, did)

    # Same identity under different letter-spacing → the same fact.
    await _reindex_with(
        pg_async_engine, monkeypatch, uid, did,
        _partial_with("114 / 5876 / 5293", "11458765293"),
    )

    assert await _fact_rows(pg_async_engine, did) == before  # same ids, tier, flag


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_reindex_with_llm_error_and_no_identifiers_keeps_the_existing_facts(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    """The new text yields no deterministic facts at all: like a successful run
    with zero facts, an empty result keeps everything — the old identifiers, the
    LLM facts, the title and the date (rows unchanged). The non-empty case
    (``…replaces_a_changed_deterministic_fact``) is the negative control."""
    from unittest.mock import patch

    uid, did = await _ingest_full_set(pg_async_engine, monkeypatch)
    before = await _doc_title_and_date(pg_async_engine, did)
    rows_before = await _fact_rows(pg_async_engine, did)

    with patch("services.schicht_a_extractor.logger") as mock_logger:
        title = await _reindex_with(
            pg_async_engine, monkeypatch, uid, did,
            SchichtAResult(facts=[], error="llm_extraction_failed"),
        )

    assert await _fact_rows(pg_async_engine, did) == rows_before
    assert await _doc_title_and_date(pg_async_engine, did) == before
    title.assert_not_awaited()
    msg = _warnings(mock_logger)
    assert (
        f"doc {did} re-extraction incomplete and found no deterministic facts; "
        f"kept the existing 2 fact(s), title and document date"
    ) in msg
    assert "removed" not in msg
    assert "produced no facts" not in msg
    assert "some field text" not in msg


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_reindex_with_llm_error_heals_duplicates_left_by_a_crash_before_the_purge(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    """Write-new-then-purge-old: a failure between the commit and the purge
    leaves the old AND the new identifier behind. The next pass with an LLM
    error retires the stale one instead of keeping both for good."""
    from services.atom_purge_service import AtomPurgeService

    uid, did = await _ingest_full_set(pg_async_engine, monkeypatch)
    fresh = _partial_with("114/5876/5298", "11458765298")

    real_purge = AtomPurgeService.purge
    monkeypatch.setattr(
        AtomPurgeService, "purge", AsyncMock(side_effect=RuntimeError("crash"))
    )
    await _reindex_with(pg_async_engine, monkeypatch, uid, did, fresh)
    assert await _fact_values(pg_async_engine, did) == [
        "114/5876/5293", "114/5876/5298", "Rechnung",
    ]
    new_row = {r[3]: r for r in await _fact_rows(pg_async_engine, did)}["114/5876/5298"]

    monkeypatch.setattr(AtomPurgeService, "purge", real_purge)
    await _reindex_with(pg_async_engine, monkeypatch, uid, did, fresh)

    rows = {r[3]: r for r in await _fact_rows(pg_async_engine, did)}
    assert sorted(rows) == ["114/5876/5298", "Rechnung"]
    assert rows["114/5876/5298"] == new_row   # the surviving row is kept, not rewritten


# ============================================================================
# A long text read in windows, of which some FAILED (llm_extraction_partial)
# ============================================================================
# The result then holds real LLM facts — those of the windows that answered —
# but not all of them. A first extraction has nothing better and stores them; a
# re-extraction must not replace a complete prior set by an incomplete one. And
# the document that was not fully read is named in the log, counts only.


def _windowed_partial(*, with_identifier: bool = True) -> SchichtAResult:
    """extract() after 1 of 3 windows failed: the deterministic identifier (it
    runs over the whole text) plus the LLM fact of a window that answered."""
    facts = [ExtractedFact(category="identifier", kind="kundennummer", value="K-77",
                           normalized_value="K-77", source="llm")]
    if with_identifier:
        facts.insert(0, _two_facts().facts[0])
    return SchichtAResult(facts=facts, error="llm_extraction_partial",
                          windows=3, failed_windows=1, chars=30_000)


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_first_extraction_with_a_failed_window_stores_the_facts_in_hand(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    from unittest.mock import patch

    from services import schicht_a_extractor as mod

    monkeypatch.setattr(mod.SchichtAExtractor, "extract",
                        AsyncMock(return_value=_windowed_partial()))
    uid, did = await _seed_user_and_doc(pg_async_engine)

    with patch("services.schicht_a_extractor.logger") as mock_logger:
        await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                                  field_text="some field text")

    assert await _fact_values(pg_async_engine, did) == ["114/5876/5293", "K-77"]
    msg = _warnings(mock_logger)
    assert (
        f"doc {did} NOT fully read (llm_extraction_partial): 1 of 3 window(s) failed; "
        f"2 fact(s) from the windows that answered"
    ) in msg
    assert "K-77" not in msg and "some field text" not in msg   # counts only


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_reindex_with_a_failed_window_keeps_the_prior_llm_facts_title_and_date(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    from unittest.mock import patch

    uid, did = await _ingest_full_set(pg_async_engine, monkeypatch)
    await _set_document_date(pg_async_engine, did, dt.date(2026, 2, 1))
    before = await _doc_title_and_date(pg_async_engine, did)
    rows_before = await _fact_rows(pg_async_engine, did)
    assert before == ("Rechnung Stadtwerke", dt.date(2026, 2, 1))

    with patch("services.schicht_a_extractor.logger") as mock_logger:
        title = await _reindex_with(pg_async_engine, monkeypatch, uid, did, _windowed_partial())

    # The incomplete LLM set (K-77) did NOT replace the prior one (Rechnung);
    # the unchanged identifier kept its row.
    assert await _fact_rows(pg_async_engine, did) == rows_before
    assert await _doc_title_and_date(pg_async_engine, did) == before
    title.assert_not_awaited()
    msg = _warnings(mock_logger)
    assert f"doc {did} NOT fully read (llm_extraction_partial): 1 of 3 window(s) failed" in msg
    assert (
        f"doc {did} re-extraction incomplete; kept 1 LLM fact(s), title and "
        f"document date; deterministic facts: 1 kept, 0 added, 0 removed"
    ) in msg
    assert "K-77" not in msg and "some field text" not in msg


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_reindex_with_a_failed_window_and_no_identifier_keeps_everything(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    uid, did = await _ingest_full_set(pg_async_engine, monkeypatch)
    before = await _doc_title_and_date(pg_async_engine, did)
    rows_before = await _fact_rows(pg_async_engine, did)

    title = await _reindex_with(pg_async_engine, monkeypatch, uid, did,
                                _windowed_partial(with_identifier=False))

    assert await _fact_rows(pg_async_engine, did) == rows_before
    assert await _doc_title_and_date(pg_async_engine, did) == before
    title.assert_not_awaited()


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_reindex_with_every_window_answering_replaces_the_facts(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    """Negative control for the two tests above: the same windowed result
    WITHOUT a failed window is a complete set and replaces the prior one — and
    logs no 'NOT fully read'."""
    from unittest.mock import patch

    uid, did = await _ingest_full_set(pg_async_engine, monkeypatch)
    complete = _windowed_partial()
    complete.error, complete.failed_windows = None, 0

    with patch("services.schicht_a_extractor.logger") as mock_logger:
        await _reindex_with(pg_async_engine, monkeypatch, uid, did, complete)

    assert await _fact_values(pg_async_engine, did) == ["114/5876/5293", "K-77"]
    assert "NOT fully read" not in _warnings(mock_logger)


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_a_long_text_has_no_window_bound_and_no_not_read_warning(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    """Every window is read (no bound on the number of windows): a text of
    20 windows that all answered is stored and logs no 'NOT fully read'."""
    from unittest.mock import patch

    from services import schicht_a_extractor as mod

    long_read = _two_facts()
    long_read.windows, long_read.chars = 20, 240_000
    monkeypatch.setattr(mod.SchichtAExtractor, "extract", AsyncMock(return_value=long_read))
    uid, did = await _seed_user_and_doc(pg_async_engine)

    with patch("services.schicht_a_extractor.logger") as mock_logger:
        await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                                  field_text="some field text")

    assert await _count_facts(pg_async_engine, did) == 2
    assert "NOT fully read" not in _warnings(mock_logger)


# ============================================================================
# No session is held while the model reads the document (review #1, #1742)
# ============================================================================
# An extraction takes minutes; a session open across it is a connection idle in
# a transaction for that long. The hook reads what it needs, gives the session
# back, and opens a fresh one for the storage -- where the document may be gone.


def _counting_sessions(engine):
    """An AsyncSessionLocal stand-in that counts the sessions open right now."""
    maker = async_sessionmaker(engine, expire_on_commit=False)
    state = {"open": 0}

    class _Counted:
        async def __aenter__(self):
            self._s = maker()
            state["open"] += 1
            return await self._s.__aenter__()

        async def __aexit__(self, *exc):
            state["open"] -= 1
            return await self._s.__aexit__(*exc)

    return (lambda: _Counted()), state


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_no_session_is_open_while_the_extraction_runs(
    pg_async_engine, _patch_extractor, monkeypatch
):
    import services.database as db_mod
    from services import schicht_a_extractor as mod

    factory, state = _counting_sessions(pg_async_engine)
    monkeypatch.setattr(db_mod, "AsyncSessionLocal", factory)
    seen: list[int] = []

    async def _extract(self, text, lang=None, pages=None):
        seen.append(state["open"])
        return _two_facts()

    monkeypatch.setattr(mod.SchichtAExtractor, "extract", _extract)
    uid, did = await _seed_user_and_doc(pg_async_engine)
    await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                              field_text="some field text")
    assert seen == [0]
    assert await _count_facts(pg_async_engine, did) == 2  # still stored
    assert state["open"] == 0


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_document_deleted_during_the_extraction_stores_nothing(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    from services import schicht_a_extractor as mod

    uid, did = await _seed_user_and_doc(pg_async_engine)

    async def _extract(self, text_, lang=None, pages=None):
        async with pg_async_engine.begin() as conn:
            await conn.execute(text("DELETE FROM documents WHERE id = :d"), {"d": did})
        return _two_facts()

    monkeypatch.setattr(mod.SchichtAExtractor, "extract", _extract)
    before = mod.HOOK_COUNTERS["document_deleted_during_extraction"]
    await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                              field_text="some field text")
    assert mod.HOOK_COUNTERS["document_deleted_during_extraction"] == before + 1
    assert await _count_facts(pg_async_engine, did) == 0
    async with pg_async_engine.connect() as conn:
        orphans = (await conn.execute(text(
            "SELECT count(*) FROM atoms WHERE atom_type = 'document_fact' "
            "AND owner_user_id = :u"), {"u": uid})).scalar()
    assert orphans == 0


# ============================================================================
# One unstorable fact no longer loses the document's whole set (#1742 review)
# ============================================================================


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_an_iban_like_amount_keeps_every_fact(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    """Numeric(14,2) on real Postgres refuses an IBAN read as an amount; before,
    that one fact failed the flush and the document kept NO facts."""
    from decimal import Decimal

    from services import schicht_a_extractor as mod

    result = _two_facts()
    result.facts.append(ExtractedFact(
        category="universal", kind="total", value="DE89 3704 0044 0532 0130 00",
        amount_value=Decimal("89370400440532013000"), amount_currency="EUR", source="llm",
    ))
    monkeypatch.setattr(mod.SchichtAExtractor, "extract", AsyncMock(return_value=result))
    before = mod.HOOK_COUNTERS["amount_out_of_range"]
    uid, did = await _seed_user_and_doc(pg_async_engine)
    await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                              field_text="some field text")
    assert await _count_facts(pg_async_engine, did) == 3
    assert mod.HOOK_COUNTERS["amount_out_of_range"] == before + 1
    async with pg_async_engine.connect() as conn:
        row = (await conn.execute(text(
            "SELECT amount_value, amount_currency FROM document_facts "
            "WHERE document_id = :d AND kind = 'total'"), {"d": did})).one()
    assert row.amount_value is None and row.amount_currency == "EUR"


# ============================================================================
# Tier comes from the document as it is when the facts are stored (#1742 review)
# ============================================================================


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_a_document_made_private_during_the_extraction_gets_private_facts(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    """The extraction runs minutes with no session open; the owner may narrow
    the document meanwhile. Its facts must not be stored at the old, wider tier."""
    from services import schicht_a_extractor as mod

    uid, did = await _seed_user_and_doc(pg_async_engine, tier=3)

    async def _extract(self, text_, lang=None, pages=None):
        async with pg_async_engine.begin() as conn:
            await conn.execute(text("UPDATE documents SET circle_tier = 0 WHERE id = :d"), {"d": did})
        return _two_facts()

    monkeypatch.setattr(mod.SchichtAExtractor, "extract", _extract)
    await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                              field_text="some field text")
    async with pg_async_engine.connect() as conn:
        fact_tiers = (await conn.execute(text(
            "SELECT circle_tier FROM document_facts WHERE document_id = :d"), {"d": did})).scalars().all()
    assert len(fact_tiers) == 2 and set(fact_tiers) == {0}


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_a_nul_in_a_fact_keeps_every_fact(
    pg_async_engine, _patch_extractor, _wire_session, monkeypatch
):
    """Postgres refuses NUL in text; before, that one fact failed the flush and
    the document kept NO facts."""
    from services import schicht_a_extractor as mod

    result = _two_facts()
    result.facts.append(ExtractedFact(
        category="universal", kind="issuer", value="Stadt\x00werke", excerpt="Stadt\x00werke GmbH",
        source="llm",
    ))
    monkeypatch.setattr(mod.SchichtAExtractor, "extract", AsyncMock(return_value=result))
    before = mod.HOOK_COUNTERS["nul_stripped"]
    uid, did = await _seed_user_and_doc(pg_async_engine)
    await schicht_a_post_document_ingest_hook([], document_id=did, user_id=uid,
                                              field_text="some field text")
    assert await _count_facts(pg_async_engine, did) == 3
    assert mod.HOOK_COUNTERS["nul_stripped"] == before + 1
    async with pg_async_engine.connect() as conn:
        row = (await conn.execute(text(
            "SELECT value, excerpt FROM document_facts WHERE document_id = :d AND kind = 'issuer'"),
            {"d": did})).one()
    assert row.value == "Stadtwerke" and row.excerpt == "Stadtwerke GmbH"
