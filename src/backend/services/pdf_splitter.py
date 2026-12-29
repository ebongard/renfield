"""Execute a multi-document PDF split (docs/design/pdf-split.md).

Writes each validated boundary piece as its own PDF (pypdfium2 — already a
dependency via Docling) and re-enters it through the normal
``folder_ingest.ingest_document`` bridge, so every child gets dedup, owner/tier,
Atom, the Paperless-pending stamp and the worker enqueue exactly like any other
upload. The combined original is archived LAST: ``status='split_archived'``,
``paperless_state='done'`` (settled — never filed), zero chunks (it never
entered Docling) → excluded from retrieval; its bytes stay on the uploads PVC.

Crash-safety model (each element closed a /review finding):

- **Persisted plan.** The boundary LLM is nondeterministic, so a crash-resume
  must NEVER re-detect: the confident verdict is stored as an APPROVED
  ``pdf_split_proposals`` row BEFORE execution, and a redelivered entry replays
  that stored plan verbatim (revalidated against the row's OWN page_count — no
  live pdfium probe whose failure would discard a valid plan).
- **In-flight state.** The parent is stamped ``split_pending`` before the first
  child is created, so a mid-split parent is protected by the worker's
  flag-INDEPENDENT split-owned guard (a flag-off rollback parks it in the PEL
  instead of normally ingesting the combined file next to its children).
- **Persisted part resolutions.** As each part resolves (ingested OR deduped),
  its child ``document_id`` is recorded on the plan row, so a resume never
  depends on byte-identical re-rendering (pdfium stamps a fresh /CreationDate
  per save). Filename matching (parent-hash-prefixed deterministic names,
  lineage-scoped batched probe) remains the second resume layer.
- **Transient vs terminal.** A child ingest that comes back RETRY (disk full,
  lost create race) raises :class:`SplitTransientError` — the worker leaves the
  entry in the PEL and the resume continues later. Only genuinely terminal
  child results raise :class:`SplitExecutionError`. The parent is archived only
  after every piece is accounted for.
"""
from __future__ import annotations

import asyncio
import io
import re
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from models.database import (
    DOC_SPLIT_OWNED_STATUSES,
    DOC_STATUS_PENDING,
    DOC_STATUS_SPLIT_ARCHIVED,
    DOC_STATUS_SPLIT_PENDING,
    DOC_STATUS_SPLIT_REVIEW,
    PAPERLESS_STATE_DONE,
    PAPERLESS_STATE_PENDING,
    PDF_SPLIT_CHILD_SOURCE,
    PDF_SPLIT_PROPOSAL_APPROVED,
    PEER_TRANSFER_SOURCE,
    Atom,
    Document,
    DocumentChunk,
    DocumentFact,
    PdfSplitProposal,
)
from services.document_addressee import split_children_get_admin_grant
from services.folder_ingest import IngestMeta, IngestStatus, ingest_document
from services.pdf_split_detector import (
    VERDICT_MULTI,
    SplitPiece,
    SplitVerdict,
    classify_slow_lane,
    detect_boundaries,
    extract_page_signals,
    validate_boundaries,
)

# Re-exported for callers/tests — the classes live in the import-light errors
# module so the document worker can extend its transient taxonomy without
# pulling this module's LLM import graph.
from services.pdf_split_errors import (
    SplitExecutionError,
    SplitTransientError,
)
from utils.config import settings
from utils.log_safety import error_text_without_content, logged_content
from utils.pdfium_lock import one_pdfium_call_at_a_time

# Re-export (canonical tuple lives in models.database, import-light for the
# worker's flag-independent guard).
SPLIT_OWNED_STATUSES = DOC_SPLIT_OWNED_STATUSES

# A split_pending row whose split_heartbeat_at is younger than this belongs to
# a LIVE slow-lane job (the pdf-split worker refreshes it every 30 s) — other
# actors must not un-park it. Matches the worker's ROW_HEARTBEAT_STALE_S.
SPLIT_ROW_HEARTBEAT_STALE_S = 120


def _slug(title: str, cap: int = 40) -> str:
    text = (title or "").lower()
    text = (
        text.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
        .replace("ß", "ss")
    )
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:cap].rstrip("-") or "dokument"


def child_filename(
    parent_filename: str, parent_hash: str | None, part_index: int, title: str
) -> str:
    """Deterministic per-piece filename — the resume key. ``part_index`` is
    1-based and position-stable within one PERSISTED piece list. The parent's
    content-hash prefix makes the name unique per source file, so recurring
    scanner names + recurring title slugs ('rechnung-stadtwerke' every month)
    cannot collide across different batch scans."""
    stem = _slug(Path(parent_filename or "dokument").stem, cap=60)
    token = (parent_hash or "nohash")[:8]
    return f"{stem}_{token}_teil{part_index:02d}_{_slug(title)}.pdf"


@one_pdfium_call_at_a_time
def split_pdf_bytes(file_path: str, pieces: list[SplitPiece]) -> list[bytes]:
    """Write one PDF per piece (blocking — callers use ``run_in_executor``).
    Page ranges are 1-based inclusive; pdfium indices are 0-based.

    Callers render ONE piece per call to bound peak RAM; the repeated
    ``PdfDocument(file_path)`` open is cheap (pdfium parses lazily off the
    xref — it does not re-parse every page) and keeps each executor call's
    pdfium state self-contained (no cross-thread handle sharing)."""
    import pypdfium2 as pdfium

    src = pdfium.PdfDocument(file_path)
    try:
        out: list[bytes] = []
        for piece in pieces:
            dest = pdfium.PdfDocument.new()
            try:
                dest.import_pages(
                    src, list(range(piece.start_page - 1, piece.end_page))
                )
                buf = io.BytesIO()
                dest.save(buf)
                out.append(buf.getvalue())
            finally:
                dest.close()
        return out
    finally:
        src.close()


async def _resolve_parent_owner(db: AsyncSession, parent: Document) -> int | None:
    if not parent.atom_id:
        return None
    return (
        await db.execute(
            select(Atom.owner_user_id).where(Atom.atom_id == parent.atom_id)
        )
    ).scalar_one_or_none()


async def _existing_children(
    db: AsyncSession, parent: Document, names: list[str]
) -> dict[str, Document]:
    """One batched probe for already-materialized parts, scoped to THIS parent:
    a row only counts when its lineage points at the parent, or is still
    unstamped (the crash window between child-create and the lineage stamp —
    the hash-token filename makes an unstamped same-name foreign row
    practically impossible). Rows with foreign lineage are ignored."""
    rows = (
        (
            await db.execute(
                select(Document)
                .where(
                    Document.filename.in_(names),
                    Document.knowledge_base_id == parent.knowledge_base_id,
                    (Document.split_from_document_id == parent.id)
                    | (Document.split_from_document_id.is_(None)),
                )
                .order_by(Document.id)
            )
        )
        .scalars()
        .all()
    )
    by_name: dict[str, Document] = {}
    for row in rows:
        # Prefer a lineage-stamped row over an unstamped one; first-by-id wins
        # within the same class.
        current = by_name.get(row.filename)
        if current is None or (
            current.split_from_document_id is None
            and row.split_from_document_id == parent.id
        ):
            by_name[row.filename] = row
    return by_name


def _recorded_child_id(plan_row: PdfSplitProposal | None, part_index: int) -> int | None:
    """Child document_id persisted on the plan row for a resolved part (the
    strongest resume signal — survives non-deterministic re-rendering AND
    intra-split dedup onto foreign rows)."""
    if plan_row is None or not isinstance(plan_row.proposal, list):
        return None
    try:
        entry = plan_row.proposal[part_index]
    except (IndexError, TypeError):
        return None
    if isinstance(entry, dict):
        child_id = entry.get("document_id")
        return child_id if isinstance(child_id, int) else None
    return None


async def _record_child_id(
    db: AsyncSession,
    plan_row: PdfSplitProposal | None,
    part_index: int,
    child_id: int,
) -> None:
    if plan_row is None or not isinstance(plan_row.proposal, list):
        return
    try:
        entry = plan_row.proposal[part_index]
    except (IndexError, TypeError):
        return
    if isinstance(entry, dict):
        entry["document_id"] = child_id
        # In-place JSONB mutation is invisible to the ORM's change tracking —
        # flag it explicitly (real ORM rows only; test doubles lack the state).
        if hasattr(plan_row, "_sa_instance_state"):
            flag_modified(plan_row, "proposal")
        await db.commit()


async def _purge_parent_facts(db: AsyncSession, parent_id: int) -> int:
    """Purge the parent's Schicht-A facts. Returns the count.

    🛑 WHY THIS HAS TO STAND NEXT TO PURGING THE SECTIONS (#1374)
    ==================================================================
    The sections were always removed -- the archived stack must not show up in
    the search. Its FACTS stayed standing, however, and on an inbox batch of
    nine letters those are stirred together: one sender, one date, one amount
    across the whole stack. Next to them the same matters sit a second time,
    this time correctly, on the children. Measured on 2026-10-04 on document
    460: 21 parent facts against 157 of the children. The Wissensbasis thereby
    carried a layer describing a document that no longer exists.

    🛑 VIA `AtomPurgeService`, NEVER WITH A DIRECT DELETE. The fact row
    hangs off the atom by CASCADE, so the deletion path runs through the atom --
    and that is where the `legal_hold` distinction for `wb_field_provenance`
    sits. A direct `DELETE FROM atoms` skips the archive step and destroys audit
    trails required by BaFin; `tests/backend/test_no_direct_atom_delete.py`
    forbids it for exactly that reason.

    The frequent case -- a split at ingest time -- is unaffected: there the
    parent has no facts yet and the loop runs zero times.
    """
    from services.atom_purge_service import AtomPurgeService

    rows = (await db.execute(
        select(DocumentFact.id, DocumentFact.atom_id).where(
            DocumentFact.document_id == parent_id
        )
    )).all()
    deleted = 0
    for _fact_id, atom_id in rows:
        if not atom_id:
            continue
        try:
            await AtomPurgeService.purge(
                db, atom_id=atom_id, reason="pdf_split_parent_archived"
            )
            deleted += 1
        except Exception as exc:
            # Best-effort: a single atom that is already gone (or whose purge
            # fails) must not hold up the split -- the children are materialised
            # by this point.
            logger.warning(
                f"pdf-split: fact atom {atom_id} of doc {parent_id} not "
                f"cleared: {type(exc).__name__}: {error_text_without_content(exc)}"
            )
    if deleted:
        logger.info(
            f"pdf-split: {deleted} parent fact(s) of doc {parent_id} "
            f"cleared — the archived batch no longer describes a document"
        )
    return deleted


async def execute_split(
    db: AsyncSession,
    parent: Document,
    pieces: list[SplitPiece],
    *,
    user_id: int | None = None,
    plan_row: PdfSplitProposal | None = None,
) -> list[int]:
    """Split the parent into its pieces and archive it. Returns the child
    document ids (existing + created). Raises :class:`SplitTransientError` for
    retryable child outcomes and :class:`SplitExecutionError` for terminal
    ones — the parent is then left unarchived (in ``split_pending``) so a
    redelivery resumes exactly where this run stopped.

    Safe to re-run: parts already resolved on the plan row (or matched by
    their deterministic, parent-scoped filename) are skipped; an
    already-archived parent is a no-op."""
    if parent.status == DOC_STATUS_SPLIT_ARCHIVED:
        children = (
            (
                await db.execute(
                    select(Document.id).where(
                        Document.split_from_document_id == parent.id
                    )
                )
            )
            .scalars()
            .all()
        )
        return list(children)
    if len(pieces) < 2:
        raise SplitExecutionError("refusing to split into fewer than 2 pieces")

    # In-flight stamp BEFORE the first child exists: from here on the worker's
    # flag-independent split-owned guard protects the parent (a flag-off
    # rollback parks the redelivered entry instead of normally ingesting the
    # combined file next to its children).
    if parent.status != DOC_STATUS_SPLIT_PENDING:
        parent.status = DOC_STATUS_SPLIT_PENDING
        await db.commit()

    # The children's filing intent -- derived, not stored (#1373).
    #
    # 🛑 `paperless_state == 'done'` MEANS TWO THINGS, and therein lay
    # the defect. It means "settled" -- either "filed successfully" OR "set
    # aside, never filed" (which is how this very function stamps the archived
    # parent, see the module docstring). The old derivation read only `pending`
    # and turned both into "do not file".
    #
    # On a split at INGEST TIME that was right: the parent is `pending` there,
    # and the intent inherits correctly. On a RE-RUN it is `done`, because it
    # has long been in Paperless -- and the intent is then not "do not file" but
    # "already filed". Two different things that fell onto the same value.
    #
    # Measured on 2026-10-04: the re-run of document 460 produced eight
    # children, NONE of which reached Paperless. The 38-page stack still stood
    # there with a correspondent that was wrong for seven of the eight letters
    # -- exactly the problem that had motivated the split.
    #
    # The difference is `paperless_document_id`: set means ACTUALLY filed. Then
    # the children want to go there, otherwise they disappear.
    #
    # 🛑 The original is NOT touched in the process. Replacing it would
    # mean deleting a Paperless document -- irreversible, and tags maintained by
    # hand may hang off it. That stays an explicit action by the owner; here it
    # would be a side effect.
    to_paperless = (
        parent.paperless_state == PAPERLESS_STATE_PENDING
        or parent.paperless_document_id is not None
    )
    owner_user_id = await _resolve_parent_owner(db, parent)
    if owner_user_id is None:
        owner_user_id = user_id
    source = parent.source or PDF_SPLIT_CHILD_SOURCE
    # #1850: the children reach every admin from creation on, like their parent.
    grant_admins = await split_children_get_admin_grant(db, parent.id)

    # Which parts still need materializing? Strongest signal first (persisted
    # per-part resolution on the plan row), then the deterministic-filename
    # probe (crash window before the first recording).
    names = [
        child_filename(parent.filename, parent.file_hash, i + 1, piece.title)
        for i, piece in enumerate(pieces)
    ]
    child_ids: list[int | None] = [None] * len(pieces)
    for i in range(len(pieces)):
        recorded = _recorded_child_id(plan_row, i)
        if recorded is not None and await db.get(Document, recorded) is not None:
            child_ids[i] = recorded
    unresolved = [i for i in range(len(pieces)) if child_ids[i] is None]
    if unresolved:
        existing = await _existing_children(
            db, parent, [names[i] for i in unresolved]
        )
        stamped = False
        for i in unresolved:
            row = existing.get(names[i])
            if row is not None:
                if row.split_from_document_id is None:
                    row.split_from_document_id = parent.id
                    stamped = True
                child_ids[i] = row.id
        if stamped:
            await db.commit()

    loop = asyncio.get_running_loop()
    for i, piece in enumerate(pieces):
        if child_ids[i] is not None:
            continue
        # Render one piece at a time — a large scan must not hold every part's
        # bytes in RAM at once on the worker pod.
        data = (
            await loop.run_in_executor(
                None, split_pdf_bytes, parent.file_path, [piece]
            )
        )[0]
        result = await ingest_document(
            data,
            IngestMeta(filename=names[i], root="pdf_split"),
            db=db,
            kb_id=parent.knowledge_base_id,
            owner_user_id=owner_user_id,
            default_tier=parent.circle_tier,
            file_to_paperless=to_paperless,
            source=source,
            grant_admins=grant_admins,
            ingest_owner_id=parent.ingest_owner_id,  # #1850: who delivered the parent
        )
        if result.status is IngestStatus.INGESTED:
            child = await db.get(Document, result.document_id)
            if child is not None and child.split_from_document_id is None:
                child.split_from_document_id = parent.id
                await db.commit()
            child_ids[i] = result.document_id
        elif result.status is IngestStatus.DUPLICATE:
            # Byte-identical content already in the KB (e.g. the same
            # single-page document scanned twice). The part is covered;
            # don't re-stamp lineage on a row that may belong elsewhere.
            logger.info(
                f"pdf-split: part {i + 1} of doc {parent.id} deduped onto "
                f"existing doc {result.document_id}"
            )
            child_ids[i] = result.document_id
        elif result.status is IngestStatus.RETRY:
            # Transient (disk full persisting the recovery copy, a lost create
            # race still in flight): leave the entry in the PEL — the resume
            # re-runs this part later. NOT terminal.
            raise SplitTransientError(
                f"part {i + 1} ({names[i]!r}) transient: {result.detail}"
            )
        else:
            raise SplitExecutionError(
                f"part {i + 1} ({names[i]!r}) not ingested: "
                f"{result.status.value}/{result.detail}"
            )
        # Persist the resolution so a later resume never depends on
        # re-rendering byte-identical bytes (pdfium output is not
        # run-deterministic) nor on filename matching alone.
        await _record_child_id(db, plan_row, i, child_ids[i])

    # Archive LAST — only when every piece is accounted for. 'done' settles the
    # Paperless leg explicitly (the reconciler additionally requires
    # status='completed', so the archive is doubly excluded from filing).
    # Purge any partial chunks a pre-split ingest attempt may have left — the
    # archived combined original must never surface in retrieval.
    await db.execute(
        delete(DocumentChunk).where(DocumentChunk.document_id == parent.id)
    )
    parent.chunk_count = 0
    parent.status = DOC_STATUS_SPLIT_ARCHIVED
    parent.paperless_state = PAPERLESS_STATE_DONE
    parent.error_message = None
    await db.commit()

    # 🛑 AFTER the archive commit, not before. `AtomPurgeService.purge`
    # commits by itself (once per atom) -- with the call above this line, the
    # first purge committed the section deletion while the parent was NOT yet
    # archived. That broke the promise two lines higher -- "Archive LAST, only
    # when every piece is accounted for".
    #
    # Read here it is harmless: purging the facts is idempotent, and a crash
    # before it leaves them standing. That is the state this fix repairs, so no
    # new damage -- a torn archive commit would be one.
    await _purge_parent_facts(db, parent.id)
    logger.info(
        f"pdf-split: doc {parent.id} ({logged_content(parent.filename)}) split into "
        f"{len(pieces)} documents: {[c for c in child_ids if c is not None]}"
    )
    return [c for c in child_ids if c is not None]


# ---------------------------------------------------------------------------
# Persisted split plan (crash-resume determinism)
# ---------------------------------------------------------------------------

async def _load_stored_plan(
    db: AsyncSession, document_id: int
) -> tuple[PdfSplitProposal | None, list[SplitPiece] | None]:
    """Newest APPROVED plan for this document, revalidated against the row's
    OWN persisted page_count (never a live pdfium probe — a transient probe
    failure must not discard a valid plan and re-open the nondeterministic
    detection path). A corrupt stored plan is ignored (fall through to fresh
    detection) rather than fatal. DB errors propagate — the worker's transient
    taxonomy PEL-retries them."""
    row = (
        await db.execute(
            select(PdfSplitProposal)
            .where(
                PdfSplitProposal.document_id == document_id,
                PdfSplitProposal.status == PDF_SPLIT_PROPOSAL_APPROVED,
            )
            .order_by(PdfSplitProposal.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None, None
    if not row.page_count or row.page_count <= 0:
        logger.warning(
            f"pdf-split: stored plan for doc {document_id} has no page_count — "
            f"ignoring it"
        )
        return row, None
    pieces = validate_boundaries({"documents": row.proposal}, 1, row.page_count)
    if pieces is None or len(pieces) < 2:
        logger.warning(
            f"pdf-split: stored plan for doc {document_id} failed revalidation "
            f"— ignoring it"
        )
        return row, None
    return row, pieces


async def _store_plan(
    db: AsyncSession, parent: Document, verdict: SplitVerdict, user_id: int | None
) -> PdfSplitProposal:
    """Persist the confident verdict BEFORE executing it, so a crash-resume
    replays THIS plan instead of re-running the nondeterministic boundary LLM
    (whose drift could silently drop pages from the resume-keyed parts)."""
    row = PdfSplitProposal(
        document_id=parent.id,
        user_id=user_id,
        status=PDF_SPLIT_PROPOSAL_APPROVED,
        proposal=[p.to_dict() for p in verdict.pieces],
        page_signals=[s.to_dict() for s in verdict.page_signals],
        page_count=verdict.page_signals[-1].page if verdict.page_signals else 0,
        overall_confidence=verdict.min_confidence,
        resolved_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db.add(row)
    await db.commit()
    return row


# ---------------------------------------------------------------------------
# Document-worker pre-stage orchestration
# ---------------------------------------------------------------------------

async def maybe_split_at_ingest(
    db: AsyncSession,
    doc_id: int,
    *,
    skip_split: bool = False,
    user_id: int | None = None,
    resplit: bool = False,
) -> bool:
    """Run PDF-split detection for one enqueued document. Returns True when
    the split lifecycle now OWNS the document (split executed, or the row is
    parked in a done/review split state) — the caller must then ACK and skip
    normal processing. False → proceed with the normal ingest pipeline.

    Guards: ``pdf_split_enabled`` off (authoritative gate — the worker's own
    flag check only avoids the lazy import), a ``skip_split`` task param (the
    loop-breaker set by treat-as-single re-enqueues), a split CHILD
    (``split_from_document_id`` set — children never re-enter detection, which
    would waste an LLM call per child and risk recursive re-splitting), or a
    non-PDF are all no-ops.

    Lifecycle states: ``split_archived``/``split_review`` → True (parked).
    ``split_pending`` = MID-SPLIT → resume by replaying the persisted plan; if
    the plan is unusable, the parent is un-parked back to ``pending`` and
    detection re-runs (loudly — the narrow re-detect residual documented in
    the design doc).

    Error taxonomy: detection errors degrade to False (detection must never
    break ingest) EXCEPT transient LLM-infra failures, which raise
    :class:`SplitTransientError` so the worker PEL-retries instead of
    permanently committing a multi-document PDF as one document. Plan-lookup
    DB errors propagate for the same reason. An error while EXECUTING a split
    always propagates — falling through to normal ingest after children were
    partially created would double-ingest the combined file.
    """
    if not settings.pdf_split_enabled or skip_split:
        return False
    doc = await db.get(Document, doc_id)
    if doc is None:
        return False
    if doc.status in (DOC_STATUS_SPLIT_ARCHIVED, DOC_STATUS_SPLIT_REVIEW):
        # Parked states (done / awaiting owner review) — ack the entry.
        return True
    if doc.split_from_document_id is not None or doc.source == PEER_TRANSFER_SOURCE:
        # A moved document arrives as its sender had it: split already, or kept whole.
        return False
    if not (doc.filename or doc.file_path or "").lower().endswith(".pdf"):
        return False

    # -- Resume: a persisted plan replays verbatim (never re-detect). DB
    # errors here propagate (worker PEL-retries). --
    plan_row, stored = await _load_stored_plan(db, doc.id)
    if stored is not None:
        await execute_split(db, doc, stored, user_id=user_id, plan_row=plan_row)
        return True
    if doc.status == DOC_STATUS_SPLIT_PENDING:
        # Mid-split without a usable plan: either slow-lane-queued (no plan by
        # design) or a corrupt plan. A LIVE slow-lane job (fresh row heartbeat)
        # owns the doc — ack this duplicate delivery rather than un-parking a
        # file the worker is mid-VLM on (which would race a concurrent normal
        # ingest against the imminent split). Only a stale/absent heartbeat
        # un-parks for fresh detection.
        hb = doc.split_heartbeat_at
        if hb is not None and (
            datetime.now(UTC).replace(tzinfo=None) - hb
        ).total_seconds() < SPLIT_ROW_HEARTBEAT_STALE_S:
            logger.info(
                f"pdf-split: doc {doc.id} has a live slow-lane job (fresh "
                f"heartbeat) — acking duplicate delivery"
            )
            return True
        logger.warning(
            f"pdf-split: doc {doc.id} is mid-split but has no usable stored "
            f"plan and no live slow-lane job — un-parking for fresh detection"
        )
        doc.status = DOC_STATUS_PENDING
        await db.commit()

    # -- Durable treat-as-single: an owner-REJECTED proposal outlives its one
    # skip_split task, so a reclaimed stale entry or a REINGEST can never
    # re-park (or auto-split) a document the owner chose to keep whole. --
    if await _rejection_recorded(db, doc.id):
        logger.info(
            f"pdf-split: doc {doc.id} has an owner-rejected split proposal — "
            f"honoring treat-as-single"
        )
        return False

    # -- Detection (best-effort; failures → single-document status quo,
    #    transient LLM failures → SplitTransientError, see docstring) --
    try:
        loop = asyncio.get_running_loop()
        signals = await loop.run_in_executor(
            None, extract_page_signals, doc.file_path
        )
        if not signals:
            return False
        if len(signals) == 1:
            # Analytic, not a heuristic: one page cannot contain two documents
            # (detect_boundaries short-circuits identically). Decided BEFORE
            # slow-lane routing so the dominant single-page-scan case never
            # burns a queued VLM transcription whose result the length check
            # would discard anyway.
            return False
        slow_reason = classify_slow_lane(signals)
        if slow_reason:
            return await _route_to_slow_lane(
                db, doc, slow_reason, user_id, resplit=resplit
            )
        verdict = await detect_boundaries(signals)
    except SplitTransientError:
        raise
    except Exception as e:
        logger.warning(f"pdf-split: detection failed for doc {doc_id}: {error_text_without_content(e)}")
        return False

    outcome = await act_on_verdict(db, doc, verdict, user_id, force_review=resplit)
    return outcome != "single"


async def act_on_verdict(
    db: AsyncSession,
    doc: Document,
    verdict: SplitVerdict,
    user_id: int | None,
    *,
    force_review: bool = False,
) -> str:
    """Shared verdict handling for the inline pre-stage AND the slow-lane
    worker: ``'split'`` (confident — plan persisted + executed), ``'review'``
    (uncertain — pending proposal filed, parent parked), or ``'single'``
    (caller proceeds with / hands back to normal ingest).

    🛑 ``force_review`` -- A RE-RUN PROPOSES, IT DOES NOT EXECUTE (#1372)
    ====================================================================
    On the FIRST run auto-splitting is defensible: nobody has ever seen the
    document, it is not filed anywhere yet, and a wrong split costs a repeat.
    On a RE-RUN that is different -- the document sits in Paperless, may carry
    hand-maintained tags, and somebody has looked at it. There the decision
    belongs to the person.

    The difference got expensive on 2026-10-04: a read-only probe returned
    confidence 0.0 (so: propose), the real run came out above the threshold and
    split immediately -- eight documents created, the original archived, with
    no confirmation, although a proposal had been announced. The same call gave
    9 pieces, 8 pieces and confidence 0.0 across three runs.

    🛑 What the next run will do is NOT derivable from a read-only probe. So on
    a re-run the decision does not hang on the confidence but is fixed: always
    propose.
    """
    if verdict.kind != VERDICT_MULTI:
        return "single"
    if force_review or verdict.min_confidence < settings.pdf_split_auto_threshold:
        # Uncertain boundaries → owner review: file/refresh the PENDING
        # proposal, park the parent in split_review (this ack + the worker
        # guard keep it parked; the MCP re-push keeps the source file in the
        # inbox via RETRY until the review resolves). Lazy import — the
        # proposals module imports helpers from THIS module.
        #
        # "An uncertain verdict never loses a document": a NON-transient
        # failure filing the proposal (e.g. a DataError on the JSON) degrades
        # to the single-document status quo instead of failing the whole doc;
        # transient DB errors propagate for the worker's PEL retry.
        from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError

        from services.pdf_split_proposals import create_review_proposal

        try:
            row = await create_review_proposal(db, doc, verdict, user_id)
        except (OperationalError, InterfaceError, DisconnectionError):
            raise
        except Exception as e:
            logger.warning(
                f"pdf-split: could not file review proposal for doc {doc.id} "
                f"({error_text_without_content(e)}) — processing as a single document"
            )
            await db.rollback()
            return "single"
        # The reason belongs in the line. With `force_review` the confidence
        # can be HIGH -- "confidence X < threshold" would then be wrong, and
        # whoever reads the log would look at the threshold instead of at the
        # re-run.
        held_reason = (
            "resplit — Entscheidung liegt beim Eigentümer"
            if force_review
            else f"min confidence {verdict.min_confidence:.2f} < "
                 f"{settings.pdf_split_auto_threshold}"
        )
        logger.info(
            f"pdf-split: doc {doc.id} looks like {len(verdict.pieces)} "
            f"documents ({held_reason}) — held for owner review (proposal {row.id})"
        )
        return "review"

    # -- Execution: persist the plan FIRST (crash-resume determinism), then
    #    execute — which stamps split_pending before the first child (NOT
    #    swallowed; see docstring) --
    plan_row = await _store_plan(db, doc, verdict, user_id)
    await execute_split(db, doc, verdict.pieces, user_id=user_id, plan_row=plan_row)
    return "split"


async def _rejection_recorded(db: AsyncSession, document_id: int) -> bool:
    """Module-level seam (monkeypatchable in tests) around the durable
    treat-as-single record."""
    from services.pdf_split_proposals import has_rejected_proposal

    return await has_rejected_proposal(db, document_id)


async def _route_to_slow_lane(
    db: AsyncSession,
    doc: Document,
    slow_reason: str,
    user_id: int | None,
    *,
    resplit: bool = False,
) -> bool:
    """Hand a VLM-needing / multi-window file to the dedicated split worker:
    park the parent ``split_pending`` and enqueue on the pdfsplit stream.
    Returns True (caller acks). Fail-safe gates keep the PRE-PR3 status quo
    (single-document ingest, loud log) when the slow lane cannot help:
    no split worker deployed/alive, or a VLM-needing file with no vision
    model configured."""
    from services.task_queue import PdfSplitTaskQueue, pdf_split_worker_is_alive

    if slow_reason == "vlm" and not settings.ollama_vision_model:
        logger.warning(
            f"pdf-split: doc {doc.id} needs VLM page transcription but no "
            f"vision model is configured (OLLAMA_VISION_MODEL) — processing "
            f"as a single document"
        )
        return False
    if not await pdf_split_worker_is_alive():
        logger.warning(
            f"pdf-split: doc {doc.id} needs the slow split lane "
            f"({slow_reason}) but no pdf-split worker is alive — processing "
            f"as a single document"
        )
        return False

    # Park BEFORE enqueue (crash between the two self-heals: a redelivered
    # document-queue entry finds split_pending without a plan, un-parks and
    # re-routes here).
    doc.status = DOC_STATUS_SPLIT_PENDING
    await db.commit()
    from services.redis_client import get_redis

    try:
        await PdfSplitTaskQueue(redis_client=get_redis()).enqueue(
            # 🛑 `resplit` MUST travel along through Redis. The slow
            # path is exactly the one document 460 took (unreadable pages ->
            # VLM); drop the marker here and a re-run would split that very
            # document automatically again. `resplit` ONLY when set: the
            # frequent path keeps its payload byte-identical, and older entries
            # in the stream stay readable (`params.get("resplit")` is false
            # without the key).
            {"document_id": doc.id, "user_id": user_id}
            | ({"resplit": True} if resplit else {})
        )
    except Exception as e:
        # The parent is already parked; a swallowed enqueue failure would let
        # the caller normally ingest the combined multi-doc PDF (permanent —
        # COMPLETED dedups every re-push). Raise TRANSIENT: the entry
        # PEL-retries, finds split_pending without a plan, un-parks and
        # re-routes.
        raise SplitTransientError(
            f"slow-lane enqueue failed for doc {doc.id}: {e}"
        ) from e
    logger.info(
        f"pdf-split: doc {doc.id} routed to the slow split lane ({slow_reason})"
    )
    return True
