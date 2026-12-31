"""PDF and XML of the same invoice count as ONE invoice; the XML leads.

A pair is stored as a settled row of ``document_duplicate_proposals`` with the
signal ``e_invoice_pair`` and the XML as ``suggested_survivor_id``. That table
already says "these two documents belong together", its rows leave with either
document, and the duplicate detector never proposes a pair that has a row there.
``approved`` = paired, ``rejected`` = separated by hand and never paired again.

Nothing is removed from the PDF: its facts stay stored. Only the queries that
list, remind or sum leave out what the XML already says (:func:`led_by_xml_sql`).
So deleting or separating the XML brings the PDF's own deadline back at once.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from loguru import logger
from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models.database import (
    DOC_DUP_PROPOSAL_APPROVED,
    DOC_DUP_PROPOSAL_PENDING,
    DOC_DUP_PROPOSAL_REJECTED,
    DOC_DUP_SIGNAL_E_INVOICE_PAIR,
    DOC_STATUS_COMPLETED,
    Atom,
    Document,
    DocumentDuplicateProposal,
    DocumentFact,
)
from services.document_contact_points import _LEGAL_FORM_RE, ISSUER_KINDS
from services.e_invoice import GROSS_KINDS, PAYMENT_KIND_PARTS
from utils.config import settings
from utils.log_safety import error_text_without_content

XML, PDF = "xml", "pdf"
#: pg_advisory_xact_lock namespace, objid = owner: PDF and XML of one mail are
#: processed side by side, and both ends must not pair at the same moment. "EI".
_PAIR_LOCK_NS = 0x4549

_NUMBER_KIND_RE = re.compile(r"(rechnung|invoice|gutschrift|credit|beleg).*(nummer|nr|number|num|no)$")


# ---------------------------------------------------------------------------
# What the queries leave out
# ---------------------------------------------------------------------------

_PAYMENT_SQL = "(df.category = 'obligation' AND NOT df.legal_gate AND ({}))".format(
    " OR ".join(f"df.kind LIKE '%{part}%'" for part in PAYMENT_KIND_PARTS)
)
# The XML names the due date, or says that nothing is to be paid. An XML with
# neither leaves the PDF's deadline standing: it is the only one there is.
_SETTLED_SQL = (
    "((exf.category = 'obligation' AND exf.kind = 'zahlung' AND exf.obligation_date IS NOT NULL) "
    "OR (exf.kind = 'zahlbetrag' AND exf.amount_value <= 0) OR exf.kind = 'gutschriftsnummer')"
)


def led_by_xml_sql(*, amounts: bool = False, visible: str = "TRUE") -> str:
    """``AND NOT EXISTS (...)`` for a query over ``document_facts df``: drops the
    payment deadline of a PDF whose paired XML settles it. ``amounts`` also drops
    the amounts the XML carries as well. Empty while the feature is off.

    ``visible`` is an access clause over the XML's fact (aliases ``exf``, ``ex``,
    ``exkb``): whoever sees only the PDF keeps its deadline. A pair whose two
    documents have come to belong to different people has no effect."""
    if not settings.e_invoice_enabled:
        return ""
    covered = f"({_PAYMENT_SQL} AND {_SETTLED_SQL})"
    if amounts:
        covered = f"({covered} OR (df.category <> 'obligation' AND df.amount_value = exf.amount_value))"
    return f"""
        AND NOT EXISTS (
            SELECT 1 FROM document_duplicate_proposals ep
            JOIN documents ex ON ex.id = ep.suggested_survivor_id AND ex.superseded_by_document_id IS NULL
            JOIN atoms exa ON exa.atom_id = ex.atom_id
            JOIN documents ed ON ed.id = df.document_id
            JOIN atoms eda ON eda.atom_id = ed.atom_id AND eda.owner_user_id = exa.owner_user_id
            JOIN document_facts exf ON exf.document_id = ex.id AND exf.source = 'deterministic'
            LEFT JOIN knowledge_bases exkb ON exkb.id = ex.knowledge_base_id
            WHERE ep.signal = '{DOC_DUP_SIGNAL_E_INVOICE_PAIR}' AND ep.status = '{DOC_DUP_PROPOSAL_APPROVED}'
              AND df.document_id IN (ep.document_a_id, ep.document_b_id) AND df.document_id <> ex.id
              AND {covered} AND {visible}
        ) """


# ---------------------------------------------------------------------------
# Pairing
# ---------------------------------------------------------------------------


@dataclass
class _Key:
    numbers: set[str] = field(default_factory=set)
    issuers: set[str] = field(default_factory=set)
    ibans: set[str] = field(default_factory=set)
    gross: set[Any] = field(default_factory=set)
    amounts: set[Any] = field(default_factory=set)
    currencies: set[str] = field(default_factory=set)


def _alnum(value: str | None) -> str:
    return "".join(c for c in (value or "").casefold() if c.isalnum())


def _issuer(value: str | None) -> str:
    """The name without legal form and without an address behind a comma."""
    first = re.split(r"[\n,;|]", (value or "").strip(), maxsplit=1)[0]
    return _alnum(_LEGAL_FORM_RE.sub("", first))


def _key(facts: list[DocumentFact]) -> _Key:
    key = _Key()
    for f in facts:
        kind = (f.kind or "").lower()
        if _NUMBER_KIND_RE.search(kind):
            key.numbers.add(_alnum(f.value))
        elif kind in ISSUER_KINDS:
            key.issuers.add(_issuer(f.value))
        elif kind == "iban":
            key.ibans.add(_alnum(f.value))
        if f.amount_value is not None:
            amount = abs(f.amount_value)  # a credit note may be printed with a minus
            key.amounts.add(amount)
            if kind in GROSS_KINDS:
                key.gross.add(amount)
            if f.amount_currency:
                key.currencies.add(f.amount_currency.upper())
    for found in (key.numbers, key.issuers, key.ibans):
        found.discard("")
    return key


def _same_invoice(xml: _Key, pdf: _Key) -> bool:
    """Number, issuer and gross amount agree (the date is part of the query).

    A shared IBAN stands in for the issuer's name: a letterhead often shows the
    brand, the XML the registered company. Where the PDF names no gross amount,
    any of its amounts may carry it."""
    return bool(
        xml.numbers & pdf.numbers
        and (xml.issuers & pdf.issuers or xml.ibans & pdf.ibans)
        and xml.gross & (pdf.gross or pdf.amounts)
        and (not xml.currencies or not pdf.currencies or xml.currencies & pdf.currencies)
    )


async def _facts(db: AsyncSession, document_id: int) -> list[DocumentFact]:
    return list((await db.execute(
        select(DocumentFact).where(DocumentFact.document_id == document_id)
    )).scalars().all())


def _row_of(document_id: int):
    p = DocumentDuplicateProposal
    return and_(
        p.signal == DOC_DUP_SIGNAL_E_INVOICE_PAIR,
        or_(p.document_a_id == document_id, p.document_b_id == document_id),
    )


async def _live_row(db: AsyncSession, document_id: int) -> DocumentDuplicateProposal | None:
    """The pair a document is in. A partner that was superseded no longer counts."""
    a, b = aliased(Document), aliased(Document)
    p = DocumentDuplicateProposal
    return (await db.execute(
        select(p).join(a, a.id == p.document_a_id).join(b, b.id == p.document_b_id).where(
            _row_of(document_id), p.status == DOC_DUP_PROPOSAL_APPROVED, p.suggested_survivor_id.isnot(None),
            a.superseded_by_document_id.is_(None), b.superseded_by_document_id.is_(None),
        ).order_by(p.id).limit(1)
    )).scalar_one_or_none()


async def _matches(db: AsyncSession, doc: Document, owner_id: int) -> list[int]:
    """The unpaired counterparts that are the same invoice as ``doc``."""
    other = PDF if doc.file_type == XML else XML
    candidates = (await db.execute(
        select(Document.id).join(Atom, Atom.atom_id == Document.atom_id).where(
            Atom.owner_user_id == owner_id,
            Document.circle_tier == doc.circle_tier,
            Document.file_type == other,
            Document.document_date == doc.document_date,
            Document.status == DOC_STATUS_COMPLETED,
            Document.superseded_by_document_id.is_(None),
        ).order_by(Document.id)
    )).scalars().all()
    if not candidates:
        return []
    separated = {
        i for row in (await db.execute(
            select(DocumentDuplicateProposal.document_a_id, DocumentDuplicateProposal.document_b_id)
            .where(_row_of(doc.id), DocumentDuplicateProposal.status == DOC_DUP_PROPOSAL_REJECTED)
        )).all() for i in row
    }
    own = _key(await _facts(db, doc.id))
    found = []
    for candidate in candidates:
        if candidate in separated or await _live_row(db, candidate) is not None:
            continue
        theirs = _key(await _facts(db, candidate))
        if _same_invoice(own, theirs) if doc.file_type == XML else _same_invoice(theirs, own):
            found.append(int(candidate))
    return found


async def _carry_acknowledgements(db: AsyncSession, source_id: int, target_id: int) -> None:
    """What was confirmed or already reminded on one side holds for the other: a
    paid invoice must not come back because its XML arrived later. A reminder step
    only counts for the same date."""
    kinds = " OR ".join(f"s.kind LIKE '%{part}%'" for part in PAYMENT_KIND_PARTS)
    target_kinds = kinds.replace("s.kind", "t.kind")
    await db.execute(text(f"""
        INSERT INTO obligation_acknowledgements (document_fact_id, user_id, milestone, created_at)
        SELECT DISTINCT t.id, oa.user_id, oa.milestone, now() AT TIME ZONE 'utc'
        FROM obligation_acknowledgements oa
        JOIN document_facts s ON s.id = oa.document_fact_id AND s.document_id = :source
             AND NOT s.legal_gate AND ({kinds})
        JOIN document_facts t ON t.document_id = :target AND t.category = 'obligation'
             AND NOT t.legal_gate AND ({target_kinds})
        WHERE oa.milestone = 'confirmed' OR s.obligation_date = t.obligation_date
        ON CONFLICT (document_fact_id, user_id, milestone) DO NOTHING
    """), {"source": source_id, "target": target_id})


async def pair_document(db: AsyncSession, document_id: int) -> int | None:
    """Pair a processed document with its counterpart; the partner's id or None.

    Only on exactly ONE match that itself matches nothing else. Commits."""
    if not settings.e_invoice_enabled:
        return None
    if db.bind is None or db.bind.dialect.name != "postgresql":
        return None
    owner_id = await db.scalar(
        select(Atom.owner_user_id).join(Document, Document.atom_id == Atom.atom_id).where(Document.id == document_id)
    )
    if owner_id is None:
        return None
    # Waits for the other half; then reads what that run has committed.
    await db.execute(text("SELECT pg_advisory_xact_lock(:ns, :uid)"), {"ns": _PAIR_LOCK_NS, "uid": int(owner_id)})
    doc = await db.get(Document, document_id, populate_existing=True)
    partner = await _pair_locked(db, doc, int(owner_id)) if doc is not None else None
    await db.commit()
    return partner


async def _pair_locked(db: AsyncSession, doc: Document, owner_id: int) -> int | None:
    if doc.status != DOC_STATUS_COMPLETED or doc.superseded_by_document_id is not None:
        return None
    if doc.file_type not in (XML, PDF):
        return None
    row = await _live_row(db, doc.id)
    if row is None:
        if doc.document_date is None:
            return None
        found = await _matches(db, doc, owner_id)
        if len(found) > 1:
            logger.info(f"e-invoice pair: doc {doc.id} matches {len(found)} documents; not paired")
        if len(found) != 1:
            return None
        partner = await db.get(Document, found[0])
        if await _matches(db, partner, owner_id) != [doc.id]:
            logger.info(f"e-invoice pair: doc {found[0]} matches more than doc {doc.id}; not paired")
            return None
        row = await _store(db, doc, partner, owner_id)
        logger.info(f"e-invoice pair: docs {row.document_a_id} and {row.document_b_id} are one invoice")
    # Also for an existing pair: a reindex has replaced the facts.
    xml_id = int(row.suggested_survivor_id)
    pdf_id = row.document_a_id if row.document_b_id == xml_id else row.document_b_id
    await _carry_acknowledgements(db, pdf_id, xml_id)
    return pdf_id if doc.id == xml_id else xml_id


async def _store(db: AsyncSession, doc: Document, partner: Document, owner_id: int) -> DocumentDuplicateProposal:
    low, high = sorted((doc.id, partner.id))
    p = DocumentDuplicateProposal
    # An open duplicate proposal about these two is answered by the pair.
    row = (await db.execute(
        select(p).where(p.document_a_id == low, p.document_b_id == high, p.status == DOC_DUP_PROPOSAL_PENDING)
    )).scalar_one_or_none()
    if row is None:
        row = p(user_id=owner_id, document_a_id=low, document_b_id=high)
        db.add(row)
    row.signal = DOC_DUP_SIGNAL_E_INVOICE_PAIR
    row.shared_key = None
    row.status = DOC_DUP_PROPOSAL_APPROVED
    row.suggested_survivor_id = doc.id if doc.file_type == XML else partner.id
    row.resolved_at = datetime.now(UTC).replace(tzinfo=None)
    await db.flush()
    return row


async def partner_of(db: AsyncSession, document_id: int) -> tuple[int, bool] | None:
    """(partner id, whether the PARTNER is the leading XML), or None."""
    row = await _live_row(db, document_id)
    if row is None:
        return None
    partner = row.document_a_id if row.document_b_id == document_id else row.document_b_id
    return int(partner), partner == row.suggested_survivor_id


async def separate(db: AsyncSession, document_id: int, *, user_id: int | None) -> bool:
    """Undo the pair for good; both documents then count on their own. Commits."""
    row = await _live_row(db, document_id)
    if row is None:
        return False
    xml_id = int(row.suggested_survivor_id)
    pdf_id = row.document_a_id if row.document_b_id == xml_id else row.document_b_id
    await _carry_acknowledgements(db, xml_id, pdf_id)
    row.status = DOC_DUP_PROPOSAL_REJECTED
    row.resolved_at = datetime.now(UTC).replace(tzinfo=None)
    row.resolved_by_user_id = user_id
    await db.commit()
    return True


async def e_invoice_pair_post_document_ingest_hook(
    chunks: list[str] | None = None,
    document_id: int | None = None,
    **kwargs: Any,
) -> None:
    """Runs after Schicht A and the addressee rule: it needs the facts and the
    final owner. Best effort; a missed pair costs a second entry, never a deadline."""
    if not settings.e_invoice_enabled or document_id is None:
        return
    from services.database import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as db:
            await pair_document(db, int(document_id))
    except Exception as e:
        logger.warning(
            f"e-invoice pairing failed for doc {document_id}: {type(e).__name__}: {error_text_without_content(e)}"
        )
