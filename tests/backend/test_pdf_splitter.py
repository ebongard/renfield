"""Unit tests for PDF-split execution + the document-worker pre-stage seam.

``execute_split`` collaborators (db, ingest bridge, pdfium) are mocked; the
pdfium roundtrip itself is covered where pypdfium2 is installed (the worker
image has it via Docling — importorskip locally). ``maybe_split_at_ingest``
branch coverage asserts the hard invariants: flag-off is a no-op, split
children never re-enter detection, a persisted plan replays verbatim on
resume (never re-detect), detection errors never break ingest EXCEPT transient
LLM failures (PEL retry), and a partially-executed split is never followed by
normal ingest of the combined parent.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import services.pdf_splitter as ps
from models.database import (
    DOC_STATUS_PENDING,
    DOC_STATUS_SPLIT_ARCHIVED,
    DOC_STATUS_SPLIT_PENDING,
    DOC_STATUS_SPLIT_REVIEW,
    PAPERLESS_STATE_DONE,
    PAPERLESS_STATE_PENDING,
)
from services.folder_ingest import IngestResult, IngestStatus
from services.pdf_split_detector import (
    VERDICT_MULTI,
    VERDICT_SINGLE,
    PageSignal,
    SplitPiece,
    SplitVerdict,
)
from services.pdf_splitter import (
    SplitExecutionError,
    SplitTransientError,
    child_filename,
    execute_split,
    maybe_split_at_ingest,
)

# asyncio tests run via asyncio_mode=auto (pyproject / the .159 -o flag);
# no module-wide asyncio mark so the sync TestChildFilename cases stay clean.
pytestmark = [pytest.mark.unit]

_HASH = "a1b2c3d4e5f6a7b8" + "0" * 48


def _piece(s, e, title="Rechnung Stadtwerke", conf=0.9):
    return SplitPiece(start_page=s, end_page=e, title=title, doc_type="invoice", confidence=conf)


def _parent(**over):
    defaults = dict(
        id=7,
        filename="stapel_scan.pdf",
        file_path="/uploads/abc_stapel_scan.pdf",
        file_hash=_HASH,
        knowledge_base_id=3,
        status=DOC_STATUS_PENDING,
        paperless_state=PAPERLESS_STATE_PENDING,
        source=None,
        atom_id=None,
        circle_tier=0,
        error_message=None,
        chunk_count=0,
        split_from_document_id=None,
        split_heartbeat_at=None,
        ingest_owner_id=None,
        paperless_document_id=None,
    )
    defaults.update(over)
    return SimpleNamespace(**defaults)


def _db(parent_facts=()):
    """`parent_facts` = [(fact_id, atom_id), ...] -- what the fact query in
    `_purge_parent_facts` finds. Default: none, so the common case (a split at
    ingest time, where the parent has no facts yet)."""
    db = MagicMock()
    db.commit = AsyncMock()
    query_result = MagicMock()
    query_result.all = MagicMock(return_value=list(parent_facts))
    db.execute = AsyncMock(return_value=query_result)
    db.get = AsyncMock(return_value=None)
    db.add = MagicMock()
    return db


# ---------------------------------------------------------------------------
# child_filename — the deterministic, parent-scoped resume key
# ---------------------------------------------------------------------------

class TestChildFilename:
    def test_deterministic(self):
        a = child_filename("Stapel Scan 2026.pdf", _HASH, 3, "Rechnung Müller GmbH")
        b = child_filename("Stapel Scan 2026.pdf", _HASH, 3, "Rechnung Müller GmbH")
        assert a == b

    def test_shape_umlauts_and_hash_token(self):
        name = child_filename("Stapel Scan.pdf", _HASH, 1, "Rechnung Müller & Söhne")
        assert name == "stapel-scan_a1b2c3d4_teil01_rechnung-mueller-soehne.pdf"

    def test_different_parent_hash_never_collides(self):
        # Same scanner filename + same recurring title slug, different content:
        # the hash token keeps the resume keys distinct across batch scans.
        a = child_filename("scan.pdf", "a" * 64, 1, "Rechnung Stadtwerke")
        b = child_filename("scan.pdf", "b" * 64, 1, "Rechnung Stadtwerke")
        assert a != b

    def test_empty_title_and_missing_hash_still_valid(self):
        assert child_filename("x.pdf", None, 2, "") == "x_nohash_teil02_dokument.pdf"


# ---------------------------------------------------------------------------
# execute_split
# ---------------------------------------------------------------------------

def _wire_split(monkeypatch, *, existing=None, ingest_results=None, owner=11, admin_grant=False):
    """Patch execute_split collaborators. ``existing`` maps part index (0-based)
    → fake existing child row. ``ingest_results`` is consumed in order for the
    missing parts."""
    existing = existing or {}
    calls = {"ingest": [], "split_calls": []}

    async def fake_existing_children(db, parent, names):
        by_name = {}
        for i, row in existing.items():
            for name in names:
                if f"teil{i + 1:02d}" in name:
                    by_name[name] = row
        return by_name

    async def fake_ingest(data, meta, **kwargs):
        calls["ingest"].append((data, meta, kwargs))
        return ingest_results.pop(0)

    def fake_split(file_path, pieces):
        calls["split_calls"].append(list(pieces))
        return [b"%PDF-part%" for _ in pieces]

    monkeypatch.setattr(ps, "_existing_children", fake_existing_children)
    monkeypatch.setattr(ps, "ingest_document", fake_ingest)
    monkeypatch.setattr(ps, "split_pdf_bytes", fake_split)
    monkeypatch.setattr(
        ps, "_resolve_parent_owner", AsyncMock(return_value=owner)
    )
    calls["admin_grant"] = AsyncMock(return_value=admin_grant)
    monkeypatch.setattr(ps, "split_children_get_admin_grant", calls["admin_grant"])
    return calls


async def test_execute_split_creates_all_parts_and_archives_last(monkeypatch):
    db = _db()
    parent = _parent()
    child = SimpleNamespace(id=101, split_from_document_id=None)
    db.get = AsyncMock(return_value=child)
    calls = _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=101),
            IngestResult(IngestStatus.INGESTED, document_id=102),
        ],
    )

    out = await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    assert out == [101, 102]
    assert len(calls["ingest"]) == 2
    # one render call PER piece (no all-parts-in-RAM batch)
    assert [len(c) for c in calls["split_calls"]] == [1, 1]
    # children inherit kb / owner / tier / paperless intent / lineage source
    _, meta, kwargs = calls["ingest"][0]
    assert kwargs["kb_id"] == 3
    assert kwargs["owner_user_id"] == 11
    assert kwargs["file_to_paperless"] is True
    assert kwargs["source"] == "pdf_split"
    assert meta.filename.endswith(".pdf")
    # parent archived + Paperless settled
    assert parent.status == DOC_STATUS_SPLIT_ARCHIVED
    assert parent.paperless_state == PAPERLESS_STATE_DONE


@pytest.mark.parametrize("admin_grant", [True, False])
async def test_children_get_the_admin_grant_at_creation_like_their_parent(monkeypatch, admin_grant):
    """#1850: a child of an auto-ingested / admin-granted parent reaches every
    admin from its creation on, as the parent did -- not only once the
    addressee rule has run on it. The decision is asked ONCE, for the parent."""
    db = _db()
    parent = _parent()
    db.get = AsyncMock(return_value=SimpleNamespace(id=101, split_from_document_id=None))
    calls = _wire_split(
        monkeypatch, admin_grant=admin_grant,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=101),
            IngestResult(IngestStatus.INGESTED, document_id=102),
        ],
    )

    await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    calls["admin_grant"].assert_awaited_once_with(db, parent.id)
    assert [kw["grant_admins"] for _, _, kw in calls["ingest"]] == [admin_grant, admin_grant]


async def test_children_inherit_who_delivered_the_parent(monkeypatch):
    """#1850: the addressee rule falls back to the DELIVERING owner; a child was
    delivered by whoever delivered its parent."""
    db = _db()
    parent = _parent(ingest_owner_id=42)
    db.get = AsyncMock(return_value=SimpleNamespace(id=101, split_from_document_id=None))
    calls = _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=101),
            IngestResult(IngestStatus.INGESTED, document_id=102),
        ],
    )

    await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    assert [kw["ingest_owner_id"] for _, _, kw in calls["ingest"]] == [42, 42]


async def test_the_parents_facts_are_purged_through_the_service(monkeypatch):
    """🛑 #1374: the parent's chunks were always cleared, its FACTS were not.

    In an inbox batch of nine letters they are stirred together -- one sender,
    one date, one amount across the whole stack -- and sit correctly a second
    time on the children. Measured on document 460: 21 parent facts against
    157 of the children.

    🛑 Through `AtomPurgeService`, NEVER with a direct DELETE: the fact row
    hangs off the atom by CASCADE, and that is where the `legal_hold`
    distinction for `wb_field_provenance` sits. `test_no_direct_atom_delete.py`
    forbids the short way for exactly this reason.
    """
    db = _db(parent_facts=[(1, "atom-a"), (2, "atom-b")])
    parent = _parent()
    db.get = AsyncMock(return_value=SimpleNamespace(id=101, split_from_document_id=None))
    _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=101),
            IngestResult(IngestStatus.INGESTED, document_id=102),
        ],
    )
    purged = []
    order = []

    class _Purge:
        @staticmethod
        async def purge(session, *, atom_id, reason):
            if parent.status == DOC_STATUS_SPLIT_ARCHIVED and "archiviert" not in order:
                order.append("archiviert")
            order.append(atom_id)
            purged.append((atom_id, reason))
            return 0

    import services.atom_purge_service as aps
    monkeypatch.setattr(aps, "AtomPurgeService", _Purge)

    await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    assert [a for a, _ in purged] == ["atom-a", "atom-b"]
    # The reason belongs in the audit trail, not into nothing.
    assert all(r == "pdf_split_parent_archived" for _, r in purged)
    # 🛑 AFTER the archive commit. `AtomPurgeService.purge` commits itself,
    # once per atom -- with the call before it, the first purge committed the
    # chunk deletion while the parent was not yet archived. The guard against
    # that: at the first purge the status MUST already stand.
    assert order == ["archiviert", "atom-a", "atom-b"], order


async def test_a_parent_without_facts_purges_nothing(monkeypatch):
    """The common case: a split at ingest time. The parent has no facts yet,
    the loop runs zero times -- and must touch nothing."""
    db = _db()  # no facts
    parent = _parent()
    db.get = AsyncMock(return_value=SimpleNamespace(id=101, split_from_document_id=None))
    _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=101),
            IngestResult(IngestStatus.INGESTED, document_id=102),
        ],
    )
    purged = []

    class _Purge:
        @staticmethod
        async def purge(session, *, atom_id, reason):
            purged.append(atom_id)
            return 0

    import services.atom_purge_service as aps
    monkeypatch.setattr(aps, "AtomPurgeService", _Purge)

    await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    assert purged == []


async def test_a_failing_purge_never_stops_the_split(monkeypatch):
    """At this point the children are already materialised. An atom that is
    gone already must not leave the split standing half-way -- otherwise the
    parent would not be archived and the children would exist twice on the
    next attempt."""
    db = _db(parent_facts=[(1, "atom-a")])
    parent = _parent()
    db.get = AsyncMock(return_value=SimpleNamespace(id=101, split_from_document_id=None))
    _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=101),
            IngestResult(IngestStatus.INGESTED, document_id=102),
        ],
    )

    class _Purge:
        @staticmethod
        async def purge(session, *, atom_id, reason):
            raise RuntimeError("Atom schon weg")

    import services.atom_purge_service as aps
    monkeypatch.setattr(aps, "AtomPurgeService", _Purge)

    out = await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    assert out == [101, 102]
    assert parent.status == DOC_STATUS_SPLIT_ARCHIVED


async def test_execute_split_resume_skips_existing_parts(monkeypatch):
    db = _db()
    parent = _parent()
    part1 = SimpleNamespace(id=201, split_from_document_id=7)
    child2 = SimpleNamespace(id=202, split_from_document_id=None)
    db.get = AsyncMock(return_value=child2)
    calls = _wire_split(
        monkeypatch,
        existing={0: part1},
        ingest_results=[IngestResult(IngestStatus.INGESTED, document_id=202)],
    )

    out = await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    assert out == [201, 202]
    assert len(calls["ingest"]) == 1  # only the missing part
    assert [
        (p.start_page, p.end_page) for c in calls["split_calls"] for p in c
    ] == [(3, 5)]  # only the missing piece was rendered
    assert parent.status == DOC_STATUS_SPLIT_ARCHIVED


async def test_execute_split_resume_stamps_unstamped_existing_child(monkeypatch):
    # Crash window: child created but split_from not stamped — resume stamps it.
    db = _db()
    parent = _parent()
    part1 = SimpleNamespace(id=201, split_from_document_id=None)
    child2 = SimpleNamespace(id=202, split_from_document_id=None)
    db.get = AsyncMock(return_value=child2)
    _wire_split(
        monkeypatch,
        existing={0: part1},
        ingest_results=[IngestResult(IngestStatus.INGESTED, document_id=202)],
    )

    await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    assert part1.split_from_document_id == 7


async def test_execute_split_failed_part_raises_terminal_and_leaves_parent(monkeypatch):
    db = _db()
    parent = _parent()
    _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=101),
            IngestResult(IngestStatus.FAILED, detail="create_error"),
        ],
    )
    db.get = AsyncMock(return_value=SimpleNamespace(id=101, split_from_document_id=None))

    with pytest.raises(SplitExecutionError) as exc:
        await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    assert not isinstance(exc.value, SplitTransientError)  # genuinely terminal
    # NOT archived — parked mid-split (the flag-independent worker guard
    # protects this state against normal ingest)
    assert parent.status == DOC_STATUS_SPLIT_PENDING


async def test_execute_split_retry_part_raises_transient(monkeypatch):
    """A RETRY-class child outcome (disk full, lost create race) must be
    TRANSIENT — the worker leaves the entry in the PEL and the idempotent
    resume continues later, instead of permanently failing the parent."""
    db = _db()
    parent = _parent()
    _wire_split(
        monkeypatch,
        ingest_results=[IngestResult(IngestStatus.RETRY, detail="persist_error")],
    )

    with pytest.raises(SplitTransientError):
        await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    # NOT archived, NOT failed — parked mid-split for the PEL retry
    assert parent.status == DOC_STATUS_SPLIT_PENDING


async def test_execute_split_duplicate_part_counts_as_covered(monkeypatch):
    db = _db()
    parent = _parent()
    _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.DUPLICATE, document_id=55),
            IngestResult(IngestStatus.INGESTED, document_id=102),
        ],
    )
    db.get = AsyncMock(return_value=SimpleNamespace(id=102, split_from_document_id=None))

    out = await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    assert out == [55, 102]
    assert parent.status == DOC_STATUS_SPLIT_ARCHIVED


async def test_execute_split_already_archived_is_noop(monkeypatch):
    db = _db()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [101, 102]
    db.execute = AsyncMock(return_value=result)
    parent = _parent(status=DOC_STATUS_SPLIT_ARCHIVED)
    calls = _wire_split(monkeypatch, ingest_results=[])

    out = await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    assert out == [101, 102]
    assert calls["ingest"] == []


async def test_execute_split_refuses_single_piece(monkeypatch):
    _wire_split(monkeypatch, ingest_results=[])
    with pytest.raises(SplitExecutionError):
        await execute_split(_db(), _parent(), [_piece(1, 5)])


async def test_execute_split_no_paperless_parent_means_no_paperless_children(monkeypatch):
    db = _db()
    parent = _parent(paperless_state=None)
    db.get = AsyncMock(return_value=SimpleNamespace(id=1, split_from_document_id=None))
    calls = _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=1),
            IngestResult(IngestStatus.INGESTED, document_id=2),
        ],
    )

    await execute_split(db, parent, [_piece(1, 1), _piece(2, 2)])

    assert all(c[2]["file_to_paperless"] is False for c in calls["ingest"])


# ---------------------------------------------------------------------------
# split_pdf_bytes — real pdfium roundtrip (runs where pypdfium2 is installed)
# ---------------------------------------------------------------------------

async def test_split_pdf_bytes_roundtrip(tmp_path):
    pdfium = pytest.importorskip("pypdfium2")

    src = pdfium.PdfDocument.new()
    for _ in range(6):
        src.new_page(595, 842)
    src_path = tmp_path / "combined.pdf"
    src.save(str(src_path))
    src.close()

    parts = ps.split_pdf_bytes(
        str(src_path), [_piece(1, 2), _piece(3, 3), _piece(4, 6)]
    )

    assert len(parts) == 3
    for data, expected_pages in zip(parts, (2, 1, 3), strict=True):
        out = pdfium.PdfDocument(data)
        try:
            assert len(out) == expected_pages
        finally:
            out.close()


# ---------------------------------------------------------------------------
# maybe_split_at_ingest — the worker pre-stage seam
# ---------------------------------------------------------------------------

def _sig(page):
    return PageSignal(page=page, text="Rechnung", quality_ok=True)


def _wire_prestage(
    monkeypatch,
    *,
    enabled=True,
    doc=None,
    signals=None,
    slow=None,
    verdict=None,
    stored_plan=None,
    threshold=0.85,
):
    monkeypatch.setattr(ps.settings, "pdf_split_enabled", enabled)
    monkeypatch.setattr(ps.settings, "pdf_split_auto_threshold", threshold)
    db = _db()
    db.get = AsyncMock(return_value=doc)
    plan_row = SimpleNamespace(id=1) if stored_plan is not None else None
    monkeypatch.setattr(
        ps, "_load_stored_plan", AsyncMock(return_value=(plan_row, stored_plan))
    )
    store_row = SimpleNamespace(id=2)
    store = AsyncMock(return_value=store_row)
    monkeypatch.setattr(ps, "_store_plan", store)
    monkeypatch.setattr(ps, "_rejection_recorded", AsyncMock(return_value=False))
    monkeypatch.setattr(
        ps, "extract_page_signals", MagicMock(return_value=signals or [])
    )
    monkeypatch.setattr(ps, "classify_slow_lane", MagicMock(return_value=slow))
    monkeypatch.setattr(
        ps,
        "detect_boundaries",
        AsyncMock(return_value=verdict or SplitVerdict(kind=VERDICT_SINGLE)),
    )
    execute = AsyncMock(return_value=[101, 102])
    monkeypatch.setattr(ps, "execute_split", execute)
    return db, execute, store


async def test_prestage_flag_off_is_noop(monkeypatch):
    db, execute, _ = _wire_prestage(monkeypatch, enabled=False, doc=_parent())
    assert await maybe_split_at_ingest(db, 7) is False
    db.get.assert_not_called()
    execute.assert_not_called()


async def test_prestage_skip_split_param_is_loop_breaker(monkeypatch):
    db, execute, _ = _wire_prestage(monkeypatch, doc=_parent())
    assert await maybe_split_at_ingest(db, 7, skip_split=True) is False
    db.get.assert_not_called()
    execute.assert_not_called()


async def test_prestage_split_child_never_re_enters_detection(monkeypatch):
    """A split child (lineage set) must NOT re-run detection — that would
    waste a boundary-LLM call per child and risk recursive re-splitting."""
    doc = _parent(split_from_document_id=42)
    db, execute, _ = _wire_prestage(monkeypatch, doc=doc)
    detector = MagicMock()
    monkeypatch.setattr(ps, "extract_page_signals", detector)

    assert await maybe_split_at_ingest(db, 7) is False

    detector.assert_not_called()
    execute.assert_not_called()


async def test_prestage_non_pdf_is_noop(monkeypatch):
    doc = _parent(filename="notes.docx", file_path="/uploads/x_notes.docx")
    db, execute, _ = _wire_prestage(monkeypatch, doc=doc)
    assert await maybe_split_at_ingest(db, 7) is False
    execute.assert_not_called()


async def test_prestage_missing_doc_is_noop(monkeypatch):
    db, _, _ = _wire_prestage(monkeypatch, doc=None)
    assert await maybe_split_at_ingest(db, 7) is False


@pytest.mark.parametrize(
    "status", [DOC_STATUS_SPLIT_ARCHIVED, DOC_STATUS_SPLIT_REVIEW]
)
async def test_prestage_parked_states_are_acked(monkeypatch, status):
    """A redelivered entry for a PARKED doc (archived / awaiting review) →
    True (ack, skip normal processing) WITHOUT re-running detection."""
    db, execute, _ = _wire_prestage(monkeypatch, doc=_parent(status=status))
    detector = MagicMock()
    monkeypatch.setattr(ps, "extract_page_signals", detector)

    assert await maybe_split_at_ingest(db, 7) is True

    detector.assert_not_called()
    execute.assert_not_called()


async def test_prestage_stored_plan_replays_without_detection(monkeypatch):
    """Crash-resume determinism: a persisted plan is replayed verbatim — the
    nondeterministic boundary LLM must NOT run again (its drift could silently
    drop pages from the resume-keyed parts)."""
    plan = [_piece(1, 2), _piece(3, 5)]
    doc = _parent(status=DOC_STATUS_SPLIT_PENDING)
    db, execute, store = _wire_prestage(monkeypatch, doc=doc, stored_plan=plan)
    detector = MagicMock()
    monkeypatch.setattr(ps, "extract_page_signals", detector)

    assert await maybe_split_at_ingest(db, 7, user_id=5) is True

    detector.assert_not_called()  # no re-detection
    store.assert_not_called()  # no second plan row
    execute.assert_awaited_once()
    assert execute.await_args.args[2] == plan
    assert execute.await_args.kwargs["plan_row"] is not None


async def test_prestage_mid_split_without_plan_unparks_and_redetects(monkeypatch):
    """split_pending with NO usable stored plan (corrupt / lost) must not
    strand the doc: it is un-parked back to pending and re-detected loudly."""
    doc = _parent(status=DOC_STATUS_SPLIT_PENDING)
    db, execute, _ = _wire_prestage(
        monkeypatch,
        doc=doc,
        signals=[_sig(1), _sig(2)],
        verdict=SplitVerdict(kind=VERDICT_SINGLE),
    )

    assert await maybe_split_at_ingest(db, 7) is False  # single verdict now

    assert doc.status == DOC_STATUS_PENDING  # un-parked
    execute.assert_not_called()


async def test_prestage_detection_error_falls_through(monkeypatch):
    db, execute, _ = _wire_prestage(monkeypatch, doc=_parent())
    monkeypatch.setattr(
        ps, "extract_page_signals", MagicMock(side_effect=RuntimeError("pdfium"))
    )
    assert await maybe_split_at_ingest(db, 7) is False
    execute.assert_not_called()


async def test_prestage_transient_llm_error_propagates(monkeypatch):
    """A transient LLM failure must NOT silently commit a single-doc verdict —
    it propagates so the worker PEL-retries the entry."""
    db, execute, _ = _wire_prestage(
        monkeypatch, doc=_parent(), signals=[_sig(1), _sig(2)]
    )
    monkeypatch.setattr(
        ps,
        "detect_boundaries",
        AsyncMock(side_effect=SplitTransientError("ollama down")),
    )

    with pytest.raises(SplitTransientError):
        await maybe_split_at_ingest(db, 7)

    execute.assert_not_called()


async def test_prestage_plan_lookup_db_error_propagates(monkeypatch):
    """A DB error during the stored-plan SELECT is transient infrastructure —
    it must propagate for a worker PEL retry, NOT degrade into fresh
    (nondeterministic) re-detection."""
    from sqlalchemy.exc import OperationalError

    db, execute, _ = _wire_prestage(monkeypatch, doc=_parent())
    monkeypatch.setattr(
        ps,
        "_load_stored_plan",
        AsyncMock(side_effect=OperationalError("SELECT", {}, Exception("blip"))),
    )

    with pytest.raises(OperationalError):
        await maybe_split_at_ingest(db, 7)

    execute.assert_not_called()


async def test_prestage_no_signals_falls_through(monkeypatch):
    db, execute, _ = _wire_prestage(monkeypatch, doc=_parent(), signals=[])
    assert await maybe_split_at_ingest(db, 7) is False
    execute.assert_not_called()


async def test_prestage_slow_lane_routes_to_split_worker(monkeypatch):
    """A VLM-needing / multi-window file is handed to the dedicated split
    worker (PR3) — no inline detection, no execution here."""
    doc = _parent()
    db, execute, _ = _wire_prestage(
        monkeypatch, doc=doc, signals=[_sig(1), _sig(2)], slow="vlm"
    )
    route = AsyncMock(return_value=True)
    monkeypatch.setattr(ps, "_route_to_slow_lane", route)
    detect = AsyncMock()
    monkeypatch.setattr(ps, "detect_boundaries", detect)

    assert await maybe_split_at_ingest(db, 7, user_id=5) is True

    route.assert_awaited_once()
    assert route.await_args.args[1] is doc
    assert route.await_args.args[2] == "vlm"
    detect.assert_not_called()
    execute.assert_not_called()


async def test_route_to_slow_lane_worker_dead_is_status_quo(monkeypatch):
    """No pdf-split worker alive → pre-PR3 status quo (single ingest), never
    park a doc on a stream nobody drains."""
    monkeypatch.setattr(ps.settings, "ollama_vision_model", "qwen-vl")
    monkeypatch.setattr(
        "services.task_queue.pdf_split_worker_is_alive",
        AsyncMock(return_value=False),
    )
    doc = _parent()
    db = _db()

    assert await ps._route_to_slow_lane(db, doc, "vlm", None) is False
    assert doc.status == DOC_STATUS_PENDING  # NOT parked


async def test_route_to_slow_lane_vlm_without_vision_model_is_status_quo(monkeypatch):
    monkeypatch.setattr(ps.settings, "ollama_vision_model", "")
    doc = _parent()

    assert await ps._route_to_slow_lane(_db(), doc, "vlm", None) is False
    assert doc.status == DOC_STATUS_PENDING


async def test_route_to_slow_lane_parks_and_enqueues(monkeypatch):
    monkeypatch.setattr(ps.settings, "ollama_vision_model", "qwen-vl")
    monkeypatch.setattr(
        "services.task_queue.pdf_split_worker_is_alive",
        AsyncMock(return_value=True),
    )
    queue = MagicMock()
    queue.enqueue = AsyncMock()
    monkeypatch.setattr(
        "services.task_queue.PdfSplitTaskQueue", MagicMock(return_value=queue)
    )
    monkeypatch.setattr("services.redis_client.get_redis", MagicMock())
    doc = _parent()
    db = _db()

    assert await ps._route_to_slow_lane(db, doc, "windows", 5) is True

    assert doc.status == DOC_STATUS_SPLIT_PENDING  # parked BEFORE enqueue
    queue.enqueue.assert_awaited_once_with({"document_id": 7, "user_id": 5})


async def test_prestage_single_verdict_falls_through(monkeypatch):
    db, execute, _ = _wire_prestage(
        monkeypatch,
        doc=_parent(),
        signals=[_sig(1), _sig(2)],
        verdict=SplitVerdict(kind=VERDICT_SINGLE),
    )
    assert await maybe_split_at_ingest(db, 7) is False
    execute.assert_not_called()


async def test_prestage_low_confidence_files_review_proposal(monkeypatch):
    """Uncertain multi verdict → PENDING proposal + parent parked in
    split_review (True = ack); the split itself does NOT execute."""
    verdict = SplitVerdict(
        kind=VERDICT_MULTI, pieces=[_piece(1, 1, conf=0.95), _piece(2, 2, conf=0.5)]
    )
    doc = _parent()
    db, execute, _ = _wire_prestage(
        monkeypatch, doc=doc, signals=[_sig(1), _sig(2)], verdict=verdict
    )
    create = AsyncMock(return_value=SimpleNamespace(id=9))
    monkeypatch.setattr(
        "services.pdf_split_proposals.create_review_proposal", create
    )

    assert await maybe_split_at_ingest(db, 7, user_id=5) is True

    create.assert_awaited_once()
    args = create.await_args.args
    assert args[1] is doc and args[2] is verdict and args[3] == 5
    execute.assert_not_called()


async def test_prestage_confident_multi_stores_plan_then_executes(monkeypatch):
    verdict = SplitVerdict(
        kind=VERDICT_MULTI,
        pieces=[_piece(1, 1), _piece(2, 2)],
        page_signals=[_sig(1), _sig(2)],
    )
    doc = _parent()
    db, execute, store = _wire_prestage(
        monkeypatch, doc=doc, signals=[_sig(1), _sig(2)], verdict=verdict
    )

    assert await maybe_split_at_ingest(db, 7, user_id=5) is True

    store.assert_awaited_once()  # plan persisted BEFORE execution
    execute.assert_awaited_once()
    args, kwargs = execute.await_args
    assert args[1] is doc
    assert args[2] == verdict.pieces
    assert kwargs["user_id"] == 5
    assert kwargs["plan_row"] is store.return_value  # resolutions recorded on it


async def test_prestage_execution_error_propagates(monkeypatch):
    """A failure while EXECUTING the split must NOT degrade to normal ingest
    (children may already exist — the combined parent would double-ingest)."""
    verdict = SplitVerdict(kind=VERDICT_MULTI, pieces=[_piece(1, 1), _piece(2, 2)])
    db, execute, _ = _wire_prestage(
        monkeypatch, doc=_parent(), signals=[_sig(1), _sig(2)], verdict=verdict
    )
    execute.side_effect = SplitExecutionError("part 2 failed")

    with pytest.raises(SplitExecutionError):
        await maybe_split_at_ingest(db, 7)


# ---------------------------------------------------------------------------
# stored-plan loading (validation against the real validate_boundaries)
# ---------------------------------------------------------------------------

async def test_load_stored_plan_validates_against_row_page_count(monkeypatch):
    """Revalidation uses the ROW's persisted page_count — never a live pdfium
    probe whose transient failure would discard a valid plan and re-open the
    nondeterministic detection path."""
    row = SimpleNamespace(
        page_count=5,
        proposal=[
            {"start_page": 1, "end_page": 2, "title": "A", "doc_type": "", "confidence": 0.9},
            {"start_page": 3, "end_page": 5, "title": "B", "doc_type": "", "confidence": 0.9},
        ],
    )
    db = _db()
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    db.execute = AsyncMock(return_value=result)

    got_row, pieces = await ps._load_stored_plan(db, 7)
    assert got_row is row
    assert [(p.start_page, p.end_page) for p in pieces] == [(1, 2), (3, 5)]

    # corrupt plan (coverage gap) → ignored, not fatal
    row.proposal = [{"start_page": 1, "end_page": 1}]
    got_row, pieces = await ps._load_stored_plan(db, 7)
    assert got_row is row and pieces is None

    # missing page_count → cannot validate → ignored
    row.page_count = 0
    _, pieces = await ps._load_stored_plan(db, 7)
    assert pieces is None


# ---------------------------------------------------------------------------
# persisted per-part resolutions (resume never re-renders resolved parts)
# ---------------------------------------------------------------------------

async def test_execute_split_uses_recorded_resolutions_on_resume(monkeypatch):
    """A part resolved in run 1 (recorded document_id on the plan row) is
    NEVER re-rendered on resume — pdfium bytes are not run-deterministic, so
    re-rendering a DUPLICATE-covered part would mint a near-duplicate child."""
    db = _db()
    parent = _parent()
    plan_row = SimpleNamespace(
        proposal=[
            {"start_page": 1, "end_page": 2, "document_id": 55},  # resolved run 1
            {"start_page": 3, "end_page": 5},
        ]
    )
    resolved_doc = SimpleNamespace(id=55)
    new_child = SimpleNamespace(id=102, split_from_document_id=None)

    async def fake_get(model, pk):
        return {55: resolved_doc, 102: new_child}.get(pk)

    db.get = AsyncMock(side_effect=fake_get)
    calls = _wire_split(
        monkeypatch,
        ingest_results=[IngestResult(IngestStatus.INGESTED, document_id=102)],
    )

    out = await execute_split(
        db, parent, [_piece(1, 2), _piece(3, 5)], plan_row=plan_row
    )

    assert out == [55, 102]
    assert len(calls["ingest"]) == 1  # only the unresolved part
    assert [
        (p.start_page, p.end_page) for c in calls["split_calls"] for p in c
    ] == [(3, 5)]
    # the newly resolved part was recorded too
    assert plan_row.proposal[1]["document_id"] == 102


async def test_prestage_honors_durable_rejection(monkeypatch):
    """An owner-REJECTED proposal outlives its one skip_split task: any later
    plain task for the doc must skip detection entirely (treat-as-single)."""
    db, execute, _ = _wire_prestage(monkeypatch, doc=_parent())
    monkeypatch.setattr(ps, "_rejection_recorded", AsyncMock(return_value=True))
    detector = MagicMock()
    monkeypatch.setattr(ps, "extract_page_signals", detector)

    assert await maybe_split_at_ingest(db, 7) is False

    detector.assert_not_called()
    execute.assert_not_called()


async def test_route_to_slow_lane_enqueue_failure_raises_transient(monkeypatch):
    """The parent is already parked when the enqueue runs — a swallowed
    failure would let the caller normally ingest the combined PDF. Transient
    → PEL retry re-routes."""
    monkeypatch.setattr(ps.settings, "ollama_vision_model", "qwen-vl")
    monkeypatch.setattr(
        "services.task_queue.pdf_split_worker_is_alive",
        AsyncMock(return_value=True),
    )
    queue = MagicMock()
    queue.enqueue = AsyncMock(side_effect=RuntimeError("redis down"))
    monkeypatch.setattr(
        "services.task_queue.PdfSplitTaskQueue", MagicMock(return_value=queue)
    )
    monkeypatch.setattr("services.redis_client.get_redis", MagicMock())
    doc = _parent()

    with pytest.raises(SplitTransientError):
        await ps._route_to_slow_lane(_db(), doc, "vlm", None)


async def test_prestage_single_page_short_circuits_before_routing(monkeypatch):
    """Analytic: one page cannot contain two documents — decided BEFORE
    slow-lane routing so a single-page bad scan never burns a queued VLM
    transcription (NOT a page-count gate: >= 2 pages always detect)."""
    db, execute, _ = _wire_prestage(
        monkeypatch, doc=_parent(), signals=[_sig(1)], slow="vlm"
    )
    route = AsyncMock()
    monkeypatch.setattr(ps, "_route_to_slow_lane", route)
    classify = MagicMock()
    monkeypatch.setattr(ps, "classify_slow_lane", classify)

    assert await maybe_split_at_ingest(db, 7) is False

    route.assert_not_called()
    classify.assert_not_called()
    execute.assert_not_called()


async def test_prestage_mid_split_with_live_heartbeat_is_acked(monkeypatch):
    """A duplicate document-queue delivery for a doc a slow-lane job is
    actively working (fresh row heartbeat) must NOT un-park it — that would
    race a normal ingest against the imminent split."""
    from datetime import UTC, datetime

    doc = _parent(
        status=DOC_STATUS_SPLIT_PENDING,
        split_heartbeat_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db, execute, _ = _wire_prestage(monkeypatch, doc=doc)  # no stored plan

    assert await maybe_split_at_ingest(db, 7) is True  # ack, hands off

    assert doc.status == DOC_STATUS_SPLIT_PENDING  # NOT un-parked
    execute.assert_not_called()


# ---------------------------------------------------------------------------
# Re-trigger (#1372): propose instead of execute
# ---------------------------------------------------------------------------

async def test_a_resplit_always_proposes_even_when_confident(monkeypatch):
    """🛑 The lesson of 2026-10-04.

    On the FIRST pass auto-splitting is defensible: nobody has ever seen the
    document. On a RE-TRIGGER it stands in Paperless, may carry curated tags,
    and somebody has looked at it.

    The difference turned expensive: a dry read gave confidence 0.0 (so a
    proposal), the real run came over the threshold and split immediately --
    eight documents created, the original archived, without confirmation,
    although a proposal had been announced. The same call gave 9 pieces, 8
    pieces and confidence 0.0 across three runs.

    What the next run will do cannot be derived from a dry read. That is why
    the decision here does NOT hang on the confidence.
    """
    doc = _parent()
    db, execute, _store = _wire_prestage(monkeypatch, doc=doc, threshold=0.85)
    verdict = SplitVerdict(
        kind=VERDICT_MULTI, pieces=[_piece(1, 2, 0.99), _piece(3, 5, 0.99)]
    )
    proposal = AsyncMock(return_value=SimpleNamespace(id=9))
    import services.pdf_split_proposals as props
    monkeypatch.setattr(props, "create_review_proposal", proposal)

    out = await ps.act_on_verdict(db, doc, verdict, None, force_review=True)

    assert out == "review"
    execute.assert_not_awaited()   # NOTHING was split
    proposal.assert_awaited_once()


async def test_without_a_resplit_the_threshold_still_decides(monkeypatch):
    """Counter-check. Without it the test above would also be green if
    `force_review` were hard-wired -- and the first pass would never be allowed
    to split automatically again."""
    doc = _parent()
    db, execute, _store = _wire_prestage(monkeypatch, doc=doc, threshold=0.85)
    verdict = SplitVerdict(
        kind=VERDICT_MULTI, pieces=[_piece(1, 2, 0.99), _piece(3, 5, 0.99)]
    )

    out = await ps.act_on_verdict(db, doc, verdict, None)

    assert out == "split"
    execute.assert_awaited_once()


async def test_the_resplit_flag_travels_in_the_slow_lane_payload(monkeypatch):
    """🛑 The place where it would silently not have worked.

    The slow path lies behind Redis. If its payload did not carry the marker, a
    re-trigger on an unreadable stack would split automatically again -- and
    that is exactly the path the document that set this off went through.
    """
    doc = _parent()
    monkeypatch.setattr(ps.settings, "pdf_split_enabled", True)
    monkeypatch.setattr(
        "services.task_queue.pdf_split_worker_is_alive", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(ps.settings, "ollama_vision_model", "qwen-vl")
    queue = MagicMock()
    queue.enqueue = AsyncMock()
    monkeypatch.setattr("services.task_queue.PdfSplitTaskQueue", MagicMock(return_value=queue))
    db = _db()

    await ps._route_to_slow_lane(db, doc, "vlm", None, resplit=True)

    payload = queue.enqueue.await_args.args[0]
    assert payload.get("resplit") is True, payload

    # Counter-check: without a re-trigger the payload stays byte-identical --
    # an existing test pins it down, and older stream entries do not know the
    # key.
    queue.enqueue.reset_mock()
    await ps._route_to_slow_lane(db, doc, "vlm", None)
    assert "resplit" not in queue.enqueue.await_args.args[0]


# ---------------------------------------------------------------------------
# #1373: the children of a re-trigger have to reach Paperless
# ---------------------------------------------------------------------------

async def test_children_of_an_already_filed_parent_are_filed_too(monkeypatch):
    """🛑 The finding of 2026-10-04.

    `paperless_state == 'done'` means TWO things: "filed successfully" or
    "settled, never filed". The old derivation read only `pending` and turned
    both into "do not file".

    Consequence: the re-trigger of document 460 produced eight children, NONE
    of which reached Paperless. The 38-page stack still stood there with a
    correspondent that was wrong for seven of the eight letters -- exactly the
    problem that had motivated the split.

    The difference is `paperless_document_id`: set means ACTUALLY filed.
    """
    parent = _parent(
        paperless_state=PAPERLESS_STATE_DONE, paperless_document_id=2667
    )
    db = _db()
    db.get = AsyncMock(return_value=SimpleNamespace(id=101, split_from_document_id=None))
    calls = _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=101),
            IngestResult(IngestStatus.INGESTED, document_id=102),
        ],
    )

    await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    _, _meta, kwargs = calls["ingest"][0]
    assert kwargs["file_to_paperless"] is True


async def test_a_settled_parent_that_was_never_filed_keeps_its_children_out(monkeypatch):
    """🛑 The counter-check, and it is the reason for `paperless_document_id`.

    `done` WITHOUT an id means "settled, never filed" -- that is how
    `execute_split` stamps the archived parent itself. Were only `done`
    checked, every split of a document that was never filed would suddenly
    file, and the filing intent would no longer be inheritable but guessed.
    """
    parent = _parent(paperless_state=PAPERLESS_STATE_DONE, paperless_document_id=None)
    db = _db()
    db.get = AsyncMock(return_value=SimpleNamespace(id=101, split_from_document_id=None))
    calls = _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=101),
            IngestResult(IngestStatus.INGESTED, document_id=102),
        ],
    )

    await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    _, _meta, kwargs = calls["ingest"][0]
    assert kwargs["file_to_paperless"] is False


async def test_the_already_filed_original_is_left_alone(monkeypatch):
    """Replacing the original would mean deleting a Paperless document --
    irreversible, and tags curated by hand may hang off it. That stays an
    explicit action by the owner, not a side effect of the split."""
    parent = _parent(
        paperless_state=PAPERLESS_STATE_DONE, paperless_document_id=2667
    )
    db = _db()
    db.get = AsyncMock(return_value=SimpleNamespace(id=101, split_from_document_id=None))
    _wire_split(
        monkeypatch,
        ingest_results=[
            IngestResult(IngestStatus.INGESTED, document_id=101),
            IngestResult(IngestStatus.INGESTED, document_id=102),
        ],
    )

    await execute_split(db, parent, [_piece(1, 2), _piece(3, 5)])

    # The id stays: nothing was removed in Paperless.
    assert parent.paperless_document_id == 2667
