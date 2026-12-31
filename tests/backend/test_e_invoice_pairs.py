"""PDF and XML of one invoice: pairing, one deadline, undo; the XML inside a PDF.

All invoices are invented. The database tests run the real chain (Schicht A ->
addressee -> pairing); the model's answer for a PDF is a list of facts.
"""
import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import func, select, text
from sqlalchemy.orm import selectinload

import services.pdf_e_invoice as pdf_svc
from models.database import (
    EMBEDDING_DIMENSION,
    DocumentDuplicateProposal,
    DocumentFact,
    ObligationAcknowledgement,
    Role,
    User,
)
from services import e_invoice_pairs, post_ingest_chain, schicht_a_extractor
from services.document_dedupe_service import DocumentDedupeService
from services.document_fact_retrieval import DocumentFactRetrieval
from services.document_processor import DocumentProcessor
from services.e_invoice import parse_e_invoice
from services.e_invoice_facts import e_invoice_facts, overlay
from services.rag_service import RAGService
from services.schicht_a_extractor import ExtractedFact, SchichtAResult
from utils.config import settings

FIXTURES = Path(__file__).parent / "fixtures" / "e_invoice"
UBL, CREDIT, CII = ((FIXTURES / f"{n}.xml").read_bytes() for n in ("ubl_invoice", "ubl_credit_note", "cii_invoice"))
TODAY = date(2026, 3, 25)
DUE = date(2026, 3, 31)


def _fact(category, kind, value, **more) -> ExtractedFact:
    normalized = "".join(value.split()) if category == "identifier" else None
    return ExtractedFact(category=category, kind=kind, value=value, normalized_value=normalized,
                         source=more.pop("source", "llm"), **more)


def _printed(**change) -> list[ExtractedFact]:
    """What the model reads from the PDF of fixtures/e_invoice/ubl_invoice.xml."""
    v = {"issuer": "Muster Handel GmbH, Beispielweg 1", "number": "TEST 2026-0001", "date": "01.03.2026",
         "gross": Decimal("1469.10"), "due": DUE, **change}
    return [
        _fact("universal", "aussteller", v["issuer"]),
        _fact("identifier", "rechnungsnummer", v["number"]),
        _fact("universal", "rechnungsdatum", v["date"]),
        _fact("universal", "gesamtbetrag", str(v["gross"]), amount_value=v["gross"], amount_currency="EUR"),
        _fact("identifier", "kundennummer", "K-77"),
        _fact("obligation", "zahlungsfrist", "Zahlbar bis 31.03.", obligation_date=v["due"],
              amount_value=Decimal("1000.00"), amount_currency="EUR"),
        _fact("obligation", "kuendigung", "Kündbar bis 30.03.", obligation_date=date(2026, 3, 30)),
    ]


@pytest.fixture
async def world(db_session, own_session_to_test_db, monkeypatch, tmp_path):
    from services import document_addressee
    from utils import hooks

    for name in ("e_invoice_enabled", "schicht_a_extraction_enabled", "auth_enabled", "document_dedupe_enabled"):
        monkeypatch.setattr(settings, name, True)
    monkeypatch.setattr(schicht_a_extractor, "generate_document_title", AsyncMock(return_value=None))
    monkeypatch.setitem(hooks._hooks, "post_document_ingest", [
        schicht_a_extractor.schicht_a_post_document_ingest_hook,
        document_addressee.addressee_post_document_ingest_hook,
        e_invoice_pairs.e_invoice_pair_post_document_ingest_hook,
    ])
    role = Role(name="member", permissions=["kb.own"])
    db_session.add(role)
    await db_session.flush()
    users = [User(username=n, password_hash="x", role_id=role.id) for n in ("owner", "other")]
    db_session.add_all(users)
    await db_session.commit()

    class World:
        db, owner, other = db_session, users[0].id, users[1].id
        n = 0

        async def add(self, kind, data=UBL, facts=None, owner=None, tier=0) -> int:
            """One document through processing and the whole chain."""
            self.n += 1
            path = tmp_path / f"{self.n}.{kind}"
            path.write_bytes(data if kind == "xml" else b"%PDF-1.4 " + str(self.n).encode())
            rag = RAGService(db_session)
            doc = await rag.create_document_record_safe(
                file_path=str(path), knowledge_base_id=None, filename=path.name,
                file_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
                owner_user_id_override=owner or self.owner, circle_tier_override=tier,
            )
            doc_id = doc.id
            await self.process(doc_id, kind, facts)
            return doc_id

        async def process(self, doc_id, kind, facts=None, **kw):
            rag = RAGService(db_session)
            rag._contextualize_chunks = AsyncMock(side_effect=lambda chunks, _s: chunks)
            rag.get_embedding = AsyncMock(return_value=[0.01] * EMBEDDING_DIMENSION)
            if kind == "pdf":
                rag.processor.process_document = AsyncMock(return_value={
                    "metadata": {"file_type": "pdf"}, "status": "completed", "field_text": "Rechnung", "field_pages": None,
                    "chunks": [{"text": "Rechnung über einen Schreibtisch", "chunk_index": 0,
                                "metadata": {"chunk_type": "paragraph", "headings": [], "page_number": 1}}],
                })
                monkeypatch.setattr(schicht_a_extractor.SchichtAExtractor, "extract",
                                    AsyncMock(return_value=SchichtAResult(facts=facts or _printed())))
            await rag.process_existing_document(doc_id, **kw)
            await post_ingest_chain.drain(10)
            db_session.expire_all()

        async def partner(self, doc_id):
            found = await e_invoice_pairs.partner_of(db_session, doc_id)
            return found[0] if found else None

        async def agenda(self, asker=None) -> list[tuple]:
            rows = await DocumentFactRetrieval(db_session).obligations(asker_id=asker or self.owner)
            return [(r["document_id"], r["kind"]) for r in rows]

        async def delete(self, doc_id):
            assert await RAGService(db_session).delete_document(doc_id)
            db_session.expire_all()

    return World()


# ---------------------------------------------------------------------------
# Pairing
# ---------------------------------------------------------------------------


@pytest.mark.database
@pytest.mark.parametrize("xml_first", [True, False])
async def test_either_order_makes_one_invoice(world, xml_first):
    ids = {}
    for kind in ("xml", "pdf") if xml_first else ("pdf", "xml"):
        ids[kind] = await world.add(kind)
    assert await world.partner(ids["xml"]) == ids["pdf"]
    assert await e_invoice_pairs.partner_of(world.db, ids["pdf"]) == (ids["xml"], True)
    # One payment deadline, the XML's; a deadline of another kind stays the PDF's.
    assert await world.agenda() == [(ids["pdf"], "kuendigung"), (ids["xml"], "zahlung")]
    # Nothing was taken from the PDF.
    kinds = {f["kind"] for f in await DocumentFactRetrieval(world.db).facts_for_document(ids["pdf"], asker_id=world.owner)}
    assert {"zahlungsfrist", "gesamtbetrag", "kundennummer"} <= kinds


@pytest.mark.database
async def test_both_halves_at_the_same_moment_make_one_row(world):
    import asyncio

    ids = [await world.add("pdf"), await world.add("xml")]
    for _ in range(5):
        await world.db.execute(text("DELETE FROM document_duplicate_proposals"))
        await world.db.commit()
        await asyncio.gather(*(
            e_invoice_pairs.e_invoice_pair_post_document_ingest_hook(document_id=i) for i in ids))
        assert await world.db.scalar(select(func.count()).select_from(DocumentDuplicateProposal)) == 1


@pytest.mark.database
async def test_a_sum_over_the_facts_counts_the_invoice_once(world):
    pdf, xml = await world.add("pdf"), await world.add("xml")
    facts = DocumentFactRetrieval(world.db)
    hits = await facts.search("gesamtbetrag", asker_id=world.owner, top_k=20)
    assert [(h["document_id"], h["amount_value"]) for h in hits] == [(xml, 1469.10)]
    # What only the PDF says stays findable.
    assert pdf in {h["document_id"] for h in await facts.search("kundennummer K-77", asker_id=world.owner, top_k=20)}


@pytest.mark.database
async def test_reminder_digest_and_calendar_see_one_payment(world, monkeypatch):
    from services.obligation_calendar_sync import ObligationCalendarSync
    from services.obligation_deadline_notifier import ObligationDeadlineNotifier
    from services.obligation_digest import ObligationDigest

    monkeypatch.setattr(settings, "proactive_enabled", True)
    await world.add("pdf")
    await world.add("xml")
    assert (await ObligationDeadlineNotifier(world.db).run_for_user(world.owner, today=TODAY)).scanned == 2
    assert (await ObligationDigest(world.db).run_for_user(world.owner, today=TODAY)).obligations == 2
    sync = ObligationCalendarSync(world.db, MagicMock(execute_tool=AsyncMock(
        return_value={"success": True, "message": '{"id": "ev"}'})))
    monkeypatch.setattr(sync, "get_pref", AsyncMock(return_value="cal"))
    created = []

    async def _create(*args, **kwargs):
        created.append(args)
        return {"success": True, "message": json.dumps({"id": f"ev{len(created)}"})}

    sync.mcp = MagicMock(execute_tool=_create)
    report = await sync.run_for_user(world.owner, today=TODAY)
    assert report.created == 2, report


@pytest.mark.database
@pytest.mark.parametrize("change", [
    {"number": "TEST-2026-0002"}, {"date": "02.03.2026"}, {"gross": Decimal("1469.11")}, {"issuer": "Anderer Laden AG"},
])
async def test_one_difference_and_nothing_is_paired(world, change):
    xml = await world.add("xml")
    pdf = await world.add("pdf", facts=_printed(**change))
    assert await world.partner(xml) is None
    assert {(pdf, "zahlungsfrist"), (xml, "zahlung")} <= set(await world.agenda())


@pytest.mark.database
async def test_the_same_account_stands_in_for_a_brand_name(world):
    xml = await world.add("xml")
    facts = [*_printed(issuer="Musterladen"), _fact("identifier", "iban", "DE00 0000 0000 0000 0000 00")]
    assert await world.partner(xml) is None
    assert await world.add("pdf", facts=facts) == await world.partner(xml)


@pytest.mark.database
async def test_two_candidates_are_not_paired_silently(world):
    first, second = await world.add("pdf"), await world.add("pdf")
    xml = await world.add("xml")
    assert await world.partner(xml) is None
    assert len(await world.agenda()) == 5
    # The owner drops the copy: now it is certain.
    row = DocumentDuplicateProposal(user_id=world.owner, document_a_id=first, document_b_id=second)
    world.db.add(row)
    await world.db.commit()
    await DocumentDedupeService(world.db).resolve_proposal(
        row, user_id=world.owner, resolution="supersede", survivor_id=second)
    world.db.expire_all()
    assert await world.partner(xml) == second


@pytest.mark.database
async def test_a_pdf_that_fits_two_xml_files_is_not_paired_from_the_xml_side(world):
    await world.add("pdf")
    xml, again = await world.add("xml"), await world.add("xml", data=UBL + b"\n")
    await world.db.execute(text("DELETE FROM document_duplicate_proposals"))
    await world.db.commit()
    assert await e_invoice_pairs.pair_document(world.db, xml) is None
    assert await e_invoice_pairs.pair_document(world.db, again) is None


@pytest.mark.database
@pytest.mark.parametrize("where", ["owner", "tier"])
async def test_never_across_owners_or_circles(world, where):
    xml = await world.add("xml")
    await world.add("pdf", **({"owner": world.other} if where == "owner" else {"tier": 2}))
    assert await world.partner(xml) is None


@pytest.mark.database
async def test_a_pair_whose_halves_part_company_has_no_effect(world):
    pdf, xml = await world.add("pdf"), await world.add("xml")
    await world.db.execute(text(
        "UPDATE atoms SET owner_user_id = :o WHERE atom_id = (SELECT atom_id FROM documents WHERE id = :d) "
        "OR atom_id IN (SELECT atom_id FROM document_facts WHERE document_id = :d)"), {"o": world.other, "d": xml})
    await world.db.commit()
    assert (pdf, "zahlungsfrist") in await world.agenda()
    from services.obligation_deadline_notifier import ObligationDeadlineNotifier

    # The reminder asks no access rule: the owner check of the pair itself decides.
    assert (await ObligationDeadlineNotifier(world.db).run_for_user(world.owner, today=TODAY)).scanned == 2


@pytest.mark.database
async def test_whoever_sees_only_the_pdf_keeps_its_deadline(world):
    pdf, _xml = await world.add("pdf"), await world.add("xml")
    await world.db.execute(text("UPDATE documents SET circle_tier = 4 WHERE id = :d"), {"d": pdf})
    await world.db.execute(text("UPDATE document_facts SET circle_tier = 4 WHERE document_id = :d"), {"d": pdf})
    await world.db.commit()
    assert (pdf, "zahlungsfrist") in await world.agenda(world.other)
    assert (pdf, "zahlungsfrist") not in await world.agenda(world.owner)


@pytest.mark.database
async def test_an_xml_without_a_due_date_leaves_the_printed_one(world):
    pdf = await world.add("pdf")
    xml = await world.add("xml", data=UBL.replace(b"<cbc:DueDate>2026-03-31</cbc:DueDate>", b""))
    assert await world.partner(pdf) == xml
    assert await world.agenda() == [(pdf, "kuendigung"), (pdf, "zahlungsfrist")]


@pytest.mark.database
async def test_a_credit_note_says_there_is_nothing_to_pay(world):
    xml = await world.add("xml", data=CREDIT)
    facts = [
        _fact("universal", "aussteller", "Muster Handel"), _fact("identifier", "gutschriftsnummer", "GS-2026-7"),
        _fact("universal", "gutschriftsdatum", "02.04.2026"),
        _fact("universal", "rechnungsbetrag", "-119,00", amount_value=Decimal("-119.00")),
        _fact("obligation", "zahlung", "bis 30.04.", obligation_date=date(2026, 4, 30)),
    ]
    assert await world.add("pdf", facts=facts) == await world.partner(xml)
    assert await world.agenda() == []


# ---------------------------------------------------------------------------
# Undo, delete, reprocess
# ---------------------------------------------------------------------------


@pytest.mark.database
async def test_separated_for_good(world):
    pdf, xml = await world.add("pdf"), await world.add("xml")
    assert await e_invoice_pairs.separate(world.db, pdf, user_id=world.owner)
    assert {(pdf, "zahlungsfrist"), (xml, "zahlung")} <= set(await world.agenda())
    await world.process(xml, "xml", replace_chunks=True)
    assert await world.partner(xml) is None
    assert await e_invoice_pairs.separate(world.db, pdf, user_id=world.owner) is False


@pytest.mark.database
@pytest.mark.parametrize("gone", ["xml", "pdf"])
async def test_deleting_one_side_leaves_the_other_whole(world, gone):
    ids = {"pdf": await world.add("pdf"), "xml": await world.add("xml")}
    await world.delete(ids[gone])
    kept = "pdf" if gone == "xml" else "xml"
    payment = "zahlungsfrist" if kept == "pdf" else "zahlung"
    assert (ids[kept], payment) in await world.agenda()
    assert await world.db.scalar(select(func.count()).select_from(DocumentDuplicateProposal)) == 0
    assert await world.db.scalar(select(func.count()).select_from(DocumentFact)) > 0


@pytest.mark.database
async def test_a_reindex_keeps_the_pair(world):
    pdf, xml = await world.add("pdf"), await world.add("xml")
    await world.process(pdf, "pdf", replace_chunks=True)
    await world.process(xml, "xml", replace_chunks=True)
    assert await world.partner(pdf) == xml
    assert await world.db.scalar(select(func.count()).select_from(DocumentDuplicateProposal)) == 1
    assert (xml, "zahlung") in await world.agenda() and (pdf, "zahlungsfrist") not in await world.agenda()


async def _ack(world, doc_id, milestone):
    fact = await world.db.scalar(select(DocumentFact.id).where(
        DocumentFact.document_id == doc_id, DocumentFact.kind.like("zahlung%")))
    world.db.add(ObligationAcknowledgement(document_fact_id=fact, user_id=world.owner, milestone=milestone))
    await world.db.commit()


async def _acks(world, doc_id) -> set[str]:
    return set((await world.db.execute(
        select(ObligationAcknowledgement.milestone)
        .join(DocumentFact, DocumentFact.id == ObligationAcknowledgement.document_fact_id)
        .where(DocumentFact.document_id == doc_id)
    )).scalars())


@pytest.mark.database
async def test_a_confirmed_payment_does_not_come_back_with_the_xml(world):
    pdf = await world.add("pdf")
    await _ack(world, pdf, "confirmed")
    await _ack(world, pdf, "7d")
    xml = await world.add("xml")
    assert await _acks(world, xml) == {"confirmed", "7d"}


@pytest.mark.database
async def test_a_reminder_for_another_date_does_not_count(world):
    pdf = await world.add("pdf", facts=_printed(due=DUE + timedelta(days=9)))
    await _ack(world, pdf, "7d")
    assert await _acks(world, await world.add("xml")) == set()


@pytest.mark.database
async def test_confirmed_on_the_xml_holds_after_the_undo(world):
    pdf, xml = await world.add("pdf"), await world.add("xml")
    await _ack(world, xml, "confirmed")
    await e_invoice_pairs.separate(world.db, xml, user_id=None)
    assert await _acks(world, pdf) == {"confirmed"}


# ---------------------------------------------------------------------------
# Not a duplicate; flag off
# ---------------------------------------------------------------------------


@pytest.mark.database
async def test_pdf_and_xml_are_never_proposed_as_duplicates(world, monkeypatch):
    monkeypatch.setattr(settings, "document_dedupe_text_threshold", 0.5)
    facts = _printed(number="TEST-2026-0001", date="02.03.2026")  # same number, but no pair
    pdf, xml = await world.add("pdf", facts=facts), await world.add("xml")
    assert await world.partner(xml) is None
    service = DocumentDedupeService(world.db)
    assert await service.find_duplicate_pairs(world.owner) == []
    assert await service.find_text_similar_pairs(world.owner) == []
    monkeypatch.setattr(settings, "e_invoice_enabled", False)
    assert [(p.doc_a_id, p.doc_b_id) for p in await service.find_duplicate_pairs(world.owner)] == [(pdf, xml)]
    assert len(await service.find_text_similar_pairs(world.owner)) == 1


@pytest.mark.database
async def test_an_open_duplicate_proposal_is_answered_by_the_pair(world, monkeypatch):
    pdf = await world.add("pdf")
    xml = await world.add("xml")
    row = await world.db.scalar(select(DocumentDuplicateProposal))
    row.status, row.signal = "pending", "shared_identifier"
    await world.db.commit()
    assert await e_invoice_pairs.pair_document(world.db, xml) == pdf
    rows = (await world.db.execute(select(DocumentDuplicateProposal))).scalars().all()
    assert [(r.status, r.signal, r.suggested_survivor_id) for r in rows] == [("approved", "e_invoice_pair", xml)]


@pytest.mark.database
async def test_flag_off_every_query_reads_as_before(world, monkeypatch):
    pdf, xml = await world.add("pdf"), await world.add("xml")
    monkeypatch.setattr(settings, "e_invoice_enabled", False)
    assert e_invoice_pairs.led_by_xml_sql(amounts=True) == ""
    assert {(pdf, "zahlungsfrist"), (xml, "zahlung")} <= set(await world.agenda())
    assert await e_invoice_pairs.pair_document(world.db, xml) is None


@pytest.mark.unit
@pytest.mark.parametrize("on", [True, False])
def test_the_pairing_runs_after_the_addressee_rule(monkeypatch, on):
    from services import document_ingest_hooks
    from utils import hooks

    monkeypatch.setattr(hooks, "_hooks", {"post_document_ingest": []})
    for name in ("schicht_a_extraction_enabled", "ingest_addressee_ownership_enabled"):
        monkeypatch.setattr(settings, name, True)
    monkeypatch.setattr(settings, "e_invoice_enabled", on)
    document_ingest_hooks.register_document_ingest_hooks()
    names = [h.__name__ for h in hooks._hooks["post_document_ingest"]]
    assert ("e_invoice_pair_post_document_ingest_hook" in names) is on
    if on:
        assert names.index("addressee_post_document_ingest_hook") < names.index("e_invoice_pair_post_document_ingest_hook")


# ---------------------------------------------------------------------------
# The readable view
# ---------------------------------------------------------------------------


async def _user(world, user_id) -> User:
    return await world.db.scalar(
        select(User).options(selectinload(User.role)).where(User.id == user_id).execution_options(populate_existing=True))


async def _view(world, doc_id, user_id):
    from api.routes.knowledge import get_e_invoice_view

    response = Response()
    out = await get_e_invoice_view(
        doc_id, response, rag=RAGService(world.db), user=await _user(world, user_id), db=world.db)
    assert response.headers["cache-control"] == "no-store"
    return out


@pytest.mark.database
async def test_the_view_is_text_and_names_the_partner(world):
    pdf, xml = await world.add("pdf"), await world.add("xml")
    out = await _view(world, xml, world.owner)
    assert out.text.startswith("Rechnung (E-Rechnung)") and "<" not in out.text
    assert (out.pair.document_id, out.pair.leads) == (pdf, False)
    out = await _view(world, pdf, world.owner)
    assert out.text is None and (out.pair.document_id, out.pair.leads) == (xml, True)


@pytest.mark.database
async def test_the_view_and_the_undo_follow_the_document_access(world, monkeypatch):
    from api.routes.knowledge import separate_e_invoice_pair

    pdf, xml = await world.add("pdf"), await world.add("xml")
    stranger = await _user(world, world.other)
    with pytest.raises(HTTPException) as refused:
        await _view(world, xml, world.other)
    assert refused.value.status_code == 403
    # Reading the PDF does not reveal the XML's name, nor allow the undo.
    await world.db.execute(text("UPDATE documents SET circle_tier = 4 WHERE id = :d"), {"d": pdf})
    await world.db.commit()
    with pytest.raises(HTTPException) as refused:
        await _view(world, pdf, world.other)
    assert refused.value.status_code == 404
    with pytest.raises(HTTPException) as refused:
        await separate_e_invoice_pair(pdf, rag=RAGService(world.db), user=stranger, db=world.db)
    assert refused.value.status_code == 403
    assert await world.partner(xml) == pdf

    await separate_e_invoice_pair(pdf, rag=RAGService(world.db), user=await _user(world, world.owner), db=world.db)
    assert await world.partner(xml) is None
    monkeypatch.setattr(settings, "e_invoice_enabled", False)
    with pytest.raises(HTTPException) as refused:
        await _view(world, xml, world.owner)
    assert refused.value.status_code == 404


# ---------------------------------------------------------------------------
# The XML inside a PDF
# ---------------------------------------------------------------------------


def _pdf(path: Path, *attachments: tuple[str, bytes], printed="Rechnung CII-42") -> str:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("helvetica", size=12)
    pdf.cell(text=printed)
    for name, data in attachments:
        pdf.embed_file(bytes=data, basename=name)
    pdf.output(str(path))
    return str(path)


@pytest.mark.unit
@pytest.mark.parametrize("name", ["factur-x.xml", "zugferd-invoice.xml", "ohne-endung"])
def test_the_embedded_invoice_is_found_by_its_content(tmp_path, name):
    path = _pdf(tmp_path / "a.pdf", ("agb.txt", b"AGB"), (name, CII))
    before = Path(path).read_bytes()
    assert pdf_svc.embedded_e_invoice(path, "Rechnung\nCII-42 vom") == parse_e_invoice(CII)
    assert Path(path).read_bytes() == before


@pytest.mark.unit
@pytest.mark.parametrize("attachments", [
    [], [("x.xml", b"<Invoice")], [("x.xml", (FIXTURES / "camt_053.xml").read_bytes())],
    [("x.xml", UBL)],  # not what ZUGFeRD embeds
    [("a.xml", CII), ("b.xml", CII.replace(b"CII-42", b"CII-43"))],
    [("x.xml", b"<!DOCTYPE a [<!ENTITY x SYSTEM 'file:///etc/hosts'>]>" + CII.partition(b"-->")[2])],
], ids=["none", "broken", "camt", "ubl", "two", "doctype"])
def test_a_foreign_or_broken_attachment_is_ignored(tmp_path, attachments):
    path = _pdf(tmp_path / "a.pdf", *attachments)
    assert pdf_svc.embedded_e_invoice(path, "CII-42 CII-43 TEST-2026-0001") is None


@pytest.mark.unit
def test_an_xml_of_another_invoice_is_ignored(tmp_path):
    assert pdf_svc.embedded_e_invoice(_pdf(tmp_path / "a.pdf", ("x.xml", CII)), "Rechnung CII-41") is None
    assert pdf_svc.embedded_e_invoice(str(tmp_path / "missing.pdf"), "CII-42") is None


@pytest.mark.unit
def test_the_limits_on_count_size_and_time(tmp_path, monkeypatch):
    path = _pdf(tmp_path / "a.pdf", ("a.txt", b"x"), ("b.xml", CII))
    assert pdf_svc.embedded_e_invoice(path, "CII-42") is not None
    with monkeypatch.context() as m:
        m.setattr(pdf_svc, "MAX_FILES", 1)
        assert pdf_svc.embedded_e_invoice(path, "CII-42") is None
    with monkeypatch.context() as m:
        m.setattr(pdf_svc, "MAX_FILE_BYTES", 100)
        assert pdf_svc.embedded_e_invoice(path, "CII-42") is None
    monkeypatch.setattr(pdf_svc, "TIMEOUT_S", 0.0)
    assert pdf_svc.embedded_e_invoice(path, "CII-42") is None


async def _process(monkeypatch, path) -> dict:
    """The real ``process_document`` around a converted document of one line."""
    proc = DocumentProcessor()
    monkeypatch.setattr(proc, "_ensure_initialized", MagicMock())
    monkeypatch.setattr(proc, "_convert", AsyncMock(return_value=MagicMock(export_to_text=lambda: "Rechnung CII-42")))
    monkeypatch.setattr(proc, "_extract_metadata", MagicMock(return_value={"file_type": "pdf", "page_count": 1}))
    monkeypatch.setattr(proc, "_create_chunks", MagicMock(return_value={"chunks": [{"text": "Rechnung CII-42"}]}))
    monkeypatch.setattr(proc, "_vlm_ocr_fallback", AsyncMock(return_value=None))
    monkeypatch.setattr(proc, "_page_texts", MagicMock(return_value=None))
    return await proc.process_document(path)


@pytest.mark.unit
@pytest.mark.parametrize("on", [True, False])
async def test_the_processor_hands_on_the_embedded_facts(monkeypatch, tmp_path, on):
    monkeypatch.setattr(settings, "e_invoice_enabled", on)
    result = await _process(monkeypatch, _pdf(tmp_path / "a.pdf", ("x.xml", CII)))
    assert result["status"] == "completed" and "structured_facts" not in result
    assert ("embedded_facts" in result) is on
    if on:
        assert result["embedded_facts"] == e_invoice_facts(parse_e_invoice(CII))


@pytest.mark.database
async def test_the_embedded_facts_win_and_the_text_adds_the_rest(world, monkeypatch, tmp_path):
    """Through ingest, reindex and catch-up: the XML leads, nothing else is lost."""
    path = _pdf(tmp_path / "z.pdf", ("x.xml", CII))
    rag = RAGService(world.db)
    rag._contextualize_chunks = AsyncMock(side_effect=lambda chunks, _s: chunks)
    rag.get_embedding = AsyncMock(return_value=[0.01] * EMBEDDING_DIMENSION)
    result = await _process(monkeypatch, path)
    result["chunks"] = [{"text": "Rechnung CII-42", "chunk_index": 0,
                         "metadata": {"chunk_type": "paragraph", "headings": [], "page_number": 1}}]
    rag.processor.process_document = AsyncMock(return_value=result)
    monkeypatch.setattr(schicht_a_extractor.SchichtAExtractor, "extract", AsyncMock(
        return_value=SchichtAResult(facts=_printed(gross=Decimal("999.99"), number="FALSCH"))))
    doc = await rag.create_document_record_safe(
        file_path=path, knowledge_base_id=None, filename="z.pdf", file_hash="0" * 64,
        owner_user_id_override=world.owner, circle_tier_override=0)
    doc_id = doc.id

    async def _stored():
        await post_ingest_chain.drain(10)
        world.db.expunge_all()
        rows = (await world.db.execute(select(DocumentFact).where(DocumentFact.document_id == doc_id))).scalars().all()
        assert len({r.kind for r in rows}) == len(rows)
        return {r.kind: r for r in rows}

    await rag.process_existing_document(doc_id)
    first = await _stored()
    await rag.process_existing_document(doc_id, replace_chunks=True)
    second = await _stored()
    await world.db.execute(text("DELETE FROM document_facts WHERE document_id = :d"), {"d": doc_id})
    await world.db.commit()
    assert await rag.rerun_post_ingest(doc_id)
    for facts in (first, second, await _stored()):
        assert facts["rechnungsnummer"].value == "CII-42" and facts["gesamtbetrag"].amount_value == Decimal("952.00")
        assert facts["zahlung"].obligation_date == date(2026, 6, 9) and "zahlungsfrist" not in facts
        assert {"kundennummer", "kuendigung"} <= set(facts)


@pytest.mark.unit
def test_a_small_profile_does_not_cost_the_facts_of_the_text():
    """MINIMUM: no due date, no recipient address, no net per line."""
    small = CII.replace(b"20260609", b"").replace(b"<ram:Name>Beispiel Bau AG</ram:Name>", b"")
    xml = e_invoice_facts(parse_e_invoice(small))
    assert not {"zahlung", "empfaenger"} & {f.kind for f in xml}
    printed = [*_printed(), _fact("universal", "empfaenger", "Beispiel Bau AG")]
    kinds = [f.kind for f in overlay(xml, printed)]
    assert {"zahlungsfrist", "empfaenger", "kundennummer"} <= set(kinds)
    assert kinds.count("gesamtbetrag") == 1


@pytest.mark.unit
def test_nothing_left_to_pay_in_the_xml_beats_the_printed_deadline():
    paid = CII.replace(b"<ram:DuePayableAmount>952.00", b"<ram:DuePayableAmount>0.00")
    kinds = {f.kind for f in overlay(e_invoice_facts(parse_e_invoice(paid)), _printed())}
    assert "zahlungsfrist" not in kinds and "kuendigung" in kinds


@pytest.mark.unit
def test_a_second_account_in_the_footer_stays():
    ubl = e_invoice_facts(parse_e_invoice(UBL))
    printed = [_fact("identifier", "iban", v, source="deterministic") for v in ("DE" + "0" * 20, "DE" + "1" * 20)]
    assert [f.value for f in overlay(ubl, printed) if f.kind == "iban"] == ["DE" + "0" * 20, "DE" + "1" * 20]


