"""E-invoices through the ingest: gate, processor, facts, triage, Paperless, move.

The invoices under fixtures/e_invoice are invented. The database tests run the REAL
processor, storage hooks and chain; the only stubs are the embedding host and the
model, and the model stub fails the test when somebody asks it for facts.
"""
import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

import services.email_ingest as email_svc
import services.email_triage as triage
import services.folder_ingest as fi
from models.database import (
    DOC_STATUS_COMPLETED,
    EMBEDDING_DIMENSION,
    Document,
    DocumentChunk,
    DocumentFact,
    EmailTriageItem,
    Role,
    User,
)
from services import post_ingest_chain
from services.document_processor import DocumentProcessor
from services.folder_ingest import IngestMeta, IngestStatus, _Decision, ingest_document
from services.rag_service import RAGService
from utils.config import settings

FIXTURES = Path(__file__).parent / "fixtures" / "e_invoice"
UBL, CREDIT, CII, CAMT = (
    (FIXTURES / f"{n}.xml").read_bytes() for n in ("ubl_invoice", "ubl_credit_note", "cii_invoice", "camt_053")
)
NAMES = {UBL: "ubl", CREDIT: "credit", CII: "cii", CAMT: "camt"}
EVIL = b'<!DOCTYPE Invoice [<!ENTITY x SYSTEM "file:///etc/hosts">]>' + UBL.partition(b"-->")[2]



def _id(value):
    """Short test ids instead of a whole XML file."""
    return NAMES.get(value, value[:12].decode()) if isinstance(value, bytes) else None


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(settings, "e_invoice_enabled", True)


@pytest.fixture
def off(monkeypatch):
    monkeypatch.setattr(settings, "e_invoice_enabled", False)


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    """The bridge without a database: records the created row and the enqueue."""
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    monkeypatch.setattr(fi, "classify_existing", AsyncMock(return_value=(_Decision.CREATE, None)))
    monkeypatch.setattr(fi, "moved_away", AsyncMock(return_value=False))
    enqueue = AsyncMock()
    monkeypatch.setattr(fi, "DocumentTaskQueue", MagicMock(return_value=MagicMock(enqueue=enqueue)))
    monkeypatch.setattr(fi, "get_redis", MagicMock())
    doc = MagicMock(id=5, paperless_state=None)
    create = AsyncMock(return_value=doc)
    monkeypatch.setattr(fi, "RAGService", MagicMock(return_value=MagicMock(create_document_record_safe=create)))
    return MagicMock(doc=doc, enqueue=enqueue, create=create, dir=tmp_path)


async def _push(data: bytes, name: str = "rechnung.xml"):
    return await ingest_document(data, IngestMeta(filename=name), db=AsyncMock(), kb_id=None, file_to_paperless=True)


@pytest.mark.unit
@pytest.mark.parametrize("data", [UBL, CREDIT, CII], ids=_id)
@pytest.mark.parametrize("name", ["rechnung.xml", "RECHNUNG.XML"])
async def test_an_e_invoice_is_taken_and_stored_unchanged(on, pipeline, data, name):
    assert (await _push(data, name)).status is IngestStatus.INGESTED
    stored = Path(pipeline.create.await_args.kwargs["file_path"])
    assert stored.read_bytes() == data
    # Paperless takes no XML: never marked for filing, so nothing is ever retried.
    assert pipeline.doc.paperless_state is None


@pytest.mark.unit
@pytest.mark.parametrize("data,reason", [
    (CAMT, "xml_not_e_invoice"), (EVIL, "xml_doctype_refused"), (b"<Invoice", "xml_malformed"),
], ids=_id)
async def test_other_xml_is_refused_with_its_reason(on, pipeline, data, reason):
    out = await _push(data)
    assert (out.status, out.detail) == (IngestStatus.FAILED, reason)
    pipeline.create.assert_not_awaited()
    pipeline.enqueue.assert_not_awaited()
    assert not list(pipeline.dir.iterdir())


@pytest.mark.unit
async def test_the_content_gate_holds_even_when_xml_is_a_listed_extension(on, pipeline, monkeypatch):
    monkeypatch.setattr(settings, "allowed_extensions", "pdf,xml")
    assert (await _push(CAMT)).detail == "xml_not_e_invoice"
    assert settings.ingest_extensions_list == ["pdf", "xml"]


@pytest.mark.unit
async def test_flag_off_refuses_xml_as_before(off, pipeline):
    out = await _push(UBL)
    assert (out.status, out.detail) == (IngestStatus.FAILED, "extension_not_allowed")
    assert settings.ingest_extensions_list == settings.allowed_extensions_list


@pytest.mark.unit
async def test_a_pdf_is_still_filed_in_paperless(on, pipeline):
    assert (await _push(b"%PDF-1.4", "a.pdf")).status is IngestStatus.INGESTED
    assert pipeline.doc.paperless_state == "pending"


@pytest.mark.unit
async def test_a_redelivered_e_invoice_is_not_marked_for_paperless(on, pipeline, monkeypatch):
    held = MagicMock(id=9, paperless_state=None)
    monkeypatch.setattr(fi, "classify_existing", AsyncMock(return_value=(_Decision.DUPLICATE, held)))
    assert (await _push(UBL)).status is IngestStatus.DUPLICATE
    assert held.paperless_state is None


@pytest.mark.unit
async def test_the_upload_list_does_not_grow(on):
    """The upload routes check the extension only, never the content."""
    assert "xml" not in settings.allowed_extensions_list
    assert "xml" in settings.ingest_extensions_list


# ---------------------------------------------------------------------------
# The processor
# ---------------------------------------------------------------------------


def _processor(monkeypatch) -> DocumentProcessor:
    proc = DocumentProcessor()
    monkeypatch.setattr(proc, "_ensure_initialized", MagicMock(side_effect=AssertionError("Docling started")))
    return proc


@pytest.mark.unit
async def test_the_processor_reads_the_xml_without_docling(on, monkeypatch, tmp_path):
    from utils.content_quality import is_low_quality_text

    path = tmp_path / "abc_rechnung.xml"
    path.write_bytes(UBL)
    result = await _processor(monkeypatch).process_document(str(path), force_ocr=True)
    assert result["status"] == "completed" and result["metadata"]["file_type"] == "xml"
    assert result["metadata"]["title"] == "Rechnung TEST-2026-0001 – Muster Handel GmbH"
    text = "\n".join(c["text"] for c in result["chunks"])
    assert "Aussteller: Muster Handel GmbH" in text and "Schreibtisch" in text and "<cbc" not in text
    assert not any(is_low_quality_text(c["text"]) for c in result["chunks"])
    assert await _processor(monkeypatch).extract_text_only(str(path)) == result["field_text"]


@pytest.mark.unit
@pytest.mark.parametrize("data,reason", [(CAMT, "xml_not_e_invoice"), (EVIL, "xml_doctype_refused")], ids=_id)
async def test_the_processor_fails_other_xml(on, monkeypatch, tmp_path, data, reason):
    path = tmp_path / "x.xml"
    path.write_bytes(data)
    result = await _processor(monkeypatch).process_document(str(path))
    assert (result["status"], result["error"], result["chunks"]) == ("failed", reason, [])
    assert await _processor(monkeypatch).extract_text_only(str(path)) is None


@pytest.mark.unit
async def test_flag_off_leaves_the_processor_alone(off, monkeypatch, tmp_path):
    path = tmp_path / "x.xml"
    path.write_bytes(UBL)
    proc = DocumentProcessor()
    monkeypatch.setattr(proc, "_ensure_initialized", MagicMock())
    monkeypatch.setattr(proc, "_convert", AsyncMock(return_value=None))
    assert (await proc.process_document(str(path)))["error"] == "conversion_failed"
    proc._convert.assert_awaited_once()


@pytest.mark.unit
async def test_no_preview_picture_of_an_xml_file(on, tmp_path):
    """The only route that shows a stored file renders JPEG; XML has none (404)."""
    from services.document_preview import render_page_jpeg

    path = tmp_path / "x.xml"
    path.write_bytes(UBL)
    assert await render_page_jpeg(str(path)) is None


@pytest.mark.unit
@pytest.mark.parametrize("file_type,part", [("xml", "Paperless nimmt XML nicht an"), ("pdf", "interner Upload")])
def test_the_filing_status_says_why(file_type, part):
    from services.kb_maintenance_tool import _filing_status

    label, filed = _filing_status(None, None, show_id=False, file_type=file_type)
    assert part in label and filed is False


# ---------------------------------------------------------------------------
# Facts: ingest, reindex, catch-up
# ---------------------------------------------------------------------------


@pytest.fixture
async def world(db_session, own_session_to_test_db, monkeypatch, tmp_path, on):
    """Two people, an ingest inbox, and the hooks Schicht A -> addressee."""
    from services import document_addressee, schicht_a_extractor
    from utils import hooks

    monkeypatch.setattr(settings, "schicht_a_extraction_enabled", True)
    monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(schicht_a_extractor, "generate_document_title", AsyncMock(return_value=None))
    asked = AsyncMock(side_effect=AssertionError("the model was asked for facts"))
    monkeypatch.setattr(schicht_a_extractor.SchichtAExtractor, "extract", asked)
    monkeypatch.setitem(hooks._hooks, "post_document_ingest", [
        schicht_a_extractor.schicht_a_post_document_ingest_hook,
        document_addressee.addressee_post_document_ingest_hook,
    ])
    role = Role(name="Admin", permissions=["admin"])
    db_session.add(role)
    await db_session.flush()
    admin = User(username="chief", password_hash="x", role_id=role.id, first_name="Alex", last_name="Beispiel")
    erika = User(username="erika", password_hash="x", role_id=role.id, first_name="Erika", last_name="Musterfrau")
    db_session.add_all([admin, erika])
    await db_session.commit()

    path = tmp_path / "abc_rechnung.xml"
    path.write_bytes(UBL)
    rag = RAGService(db_session)
    rag._contextualize_chunks = AsyncMock(side_effect=lambda chunks, _s: chunks)
    rag.get_embedding = AsyncMock(return_value=[0.01] * EMBEDDING_DIMENSION)
    doc = await rag.create_document_record_safe(
        file_path=str(path), knowledge_base_id=None, filename="rechnung.xml",
        file_hash=hashlib.sha256(UBL).hexdigest(), owner_user_id_override=admin.id,
        circle_tier_override=0, source="folder_ingest",
    )
    return MagicMock(db=db_session, rag=rag, doc_id=doc.id, path=path, asked=asked, erika=erika.id)


async def _facts(w) -> dict[str, DocumentFact]:
    rows = (await w.db.execute(
        select(DocumentFact).where(DocumentFact.document_id == w.doc_id).execution_options(populate_existing=True)
    )).scalars().all()
    by_kind = {r.kind: r for r in rows}
    assert len(by_kind) == len(rows)  # one fact per kind: nothing doubled by a second run
    return by_kind


def _assert_facts(facts):
    assert {r.source for r in facts.values()} == {"deterministic"}
    assert facts["rechnungsnummer"].value == "TEST-2026-0001"
    assert facts["empfaenger"].value == "Erika Musterfrau"
    due = facts["zahlung"]
    assert (due.category, due.obligation_date, due.amount_value, due.amount_currency) == (
        "obligation", date(2026, 3, 31), Decimal("1000.00"), "EUR")


@pytest.mark.database
async def test_facts_come_from_the_xml_on_ingest(world):
    from models.database import Atom

    await world.rag.process_existing_document(world.doc_id)
    await post_ingest_chain.drain(10)
    _assert_facts(await _facts(world))
    world.asked.assert_not_awaited()
    doc = await world.db.get(Document, world.doc_id, populate_existing=True)
    assert (doc.status, doc.document_date) == (DOC_STATUS_COMPLETED, date(2026, 3, 1))
    assert doc.post_ingest_completed_at is not None and doc.paperless_state is None
    # The recipient fact reached the addressee rule.
    assert await world.db.scalar(select(Atom.owner_user_id).where(Atom.atom_id == doc.atom_id)) == world.erika


@pytest.mark.database
async def test_a_reindex_rebuilds_the_same_facts(world):
    await world.rag.process_existing_document(world.doc_id)
    await post_ingest_chain.drain(10)
    before = {k: r.id for k, r in (await _facts(world)).items()}
    await world.rag.process_existing_document(world.doc_id, replace_chunks=True)
    await post_ingest_chain.drain(10)
    after = await _facts(world)
    _assert_facts(after)
    assert set(after) == set(before) and not {r.id for r in after.values()} & set(before.values())
    world.asked.assert_not_awaited()


@pytest.mark.database
async def test_the_catch_up_builds_the_facts_from_the_xml(world, monkeypatch):
    """The chain was lost (a rollout): the sweep parses the file again."""
    with monkeypatch.context() as lost:
        lost.setattr(post_ingest_chain, "schedule", MagicMock())
        await world.rag.process_existing_document(world.doc_id)
    assert await _facts(world) == {}
    assert await world.rag.rerun_post_ingest(world.doc_id) is True
    await post_ingest_chain.drain(10)
    _assert_facts(await _facts(world))
    world.asked.assert_not_awaited()


@pytest.mark.database
async def test_a_reindex_with_the_flag_off_keeps_chunks_and_facts(world, monkeypatch):
    await world.rag.process_existing_document(world.doc_id)
    await post_ingest_chain.drain(10)
    monkeypatch.setattr(settings, "e_invoice_enabled", False)
    monkeypatch.setattr(world.rag.processor, "_ensure_initialized", MagicMock())
    monkeypatch.setattr(world.rag.processor, "_convert", AsyncMock(return_value=None))
    await world.rag.process_existing_document(world.doc_id, replace_chunks=True)
    await post_ingest_chain.drain(10)
    _assert_facts(await _facts(world))
    doc = await world.db.get(Document, world.doc_id, populate_existing=True)
    chunks = (await world.db.execute(select(DocumentChunk.id).where(DocumentChunk.document_id == doc.id))).all()
    assert doc.status == DOC_STATUS_COMPLETED and chunks


@pytest.mark.unit
def test_a_document_without_structured_facts_starts_the_chain_as_before(monkeypatch):
    import asyncio

    seen = MagicMock()
    monkeypatch.setattr(post_ingest_chain, "schedule", seen)
    doc = MagicMock(id=1, source=None)
    asyncio.run(RAGService(MagicMock())._fire_post_ingest(
        doc, kg_chunks=["x"], field_text="x", field_pages=None, user_id=None))
    assert set(seen.call_args.kwargs) == {"chunks", "user_id", "field_text", "field_pages", "lang", "source"}


# ---------------------------------------------------------------------------
# Mail triage
# ---------------------------------------------------------------------------


def _model(*answers):
    replies = [MagicMock(message=MagicMock(content=json.dumps(a))) for a in answers]
    return MagicMock(chat=AsyncMock(side_effect=replies))


async def _judge(data, client, by_recipient=False, name="a.xml"):
    return await triage.classify_attachment(
        data, filename=name, subject="Angebot", body="kein Beleg", by_recipient=by_recipient, llm_client=client)


@pytest.mark.unit
@pytest.mark.parametrize("data,verdict", [
    (UBL, "invoice"), (CREDIT, "credit_note"), (CII, "invoice"),
    (CII.replace(b"TypeCode>380<", b"TypeCode>325<"), "unsure"),  # pro forma: the owner decides
], ids=_id)
async def test_the_xml_says_what_it_is(on, data, verdict):
    client = _model()
    assert await _judge(data, client) == verdict
    client.chat.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.parametrize("data,verdict", [(CREDIT, "credit_note"), (CII, "invoice")], ids=_id)
async def test_a_recipient_with_a_vat_id_is_a_company(on, data, verdict):
    client = _model()
    assert await _judge(data, client, by_recipient=True) == verdict
    client.chat.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.parametrize("answer,verdict", [
    ({"issuer": "Muster Handel GmbH", "recipient": "Erika Musterfrau", "recipient_type": "person"}, "private"),
    ({"issuer": "Muster Handel GmbH", "recipient": "Erika Musterfrau", "recipient_type": "unclear"}, "no_recipient"),
    ({"issuer": "Muster Handel GmbH", "recipient": "Erika Musterfrau", "recipient_type": "company"}, "invoice"),
    ({"issuer": "x", "recipient": "Jemand Anders", "recipient_type": "person"}, "no_recipient"),
])
async def test_otherwise_the_recipient_is_asked_on_the_readable_text(on, monkeypatch, answer, verdict):
    monkeypatch.setattr(settings, "ollama_chat_model", "m")
    client = _model(answer)
    assert await _judge(UBL, client, by_recipient=True) == verdict
    client.chat.assert_awaited_once()
    asked = client.chat.await_args.kwargs["messages"][1]["content"]
    assert "Empfänger: Erika Musterfrau" in asked and "cbc:" not in asked and "kein Beleg" not in asked


@pytest.mark.unit
async def test_flag_off_asks_the_model_as_before(off, monkeypatch):
    monkeypatch.setattr(settings, "ollama_chat_model", "m")
    client = _model({"class": "other"})
    assert await _judge(UBL, client) == "other"
    assert "(kein Text lesbar)" in client.chat.await_args.kwargs["messages"][1]["content"]


async def _push_mail(db, data, monkeypatch, **entry):
    box = {"id": "alice", "owner": "", "tier": 0, "kb": "Buchhaltung", "triage": "live", **entry}
    monkeypatch.setattr(settings, "email_ingest_mailboxes_json", json.dumps([box]))
    monkeypatch.setattr(settings, "auth_enabled", False)
    return await triage.triage_email_document(
        data, db=db, target=email_svc.resolve_mailbox_target("alice"),
        message_id="<m@example.org>", filename="a.xml", subject="s", sender="x@example.org")


@pytest.mark.database
@pytest.mark.parametrize("data,reason", [(CAMT, "xml_not_e_invoice"), (EVIL, "xml_doctype_refused")], ids=_id)
async def test_triage_refuses_other_xml_without_a_trace(on, db_session, monkeypatch, data, reason):
    ask = AsyncMock()
    monkeypatch.setattr(triage, "_ask", ask)
    out = await _push_mail(db_session, data, monkeypatch)
    assert (out.status, out.detail) == ("failed", reason)
    ask.assert_not_awaited()
    assert (await db_session.execute(select(EmailTriageItem))).scalars().all() == []


@pytest.mark.database
async def test_triage_files_a_credit_note_without_the_model(on, db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    ask, enqueue = AsyncMock(), AsyncMock()
    monkeypatch.setattr(triage, "_ask", ask)
    monkeypatch.setattr(fi, "DocumentTaskQueue", MagicMock(return_value=MagicMock(enqueue=enqueue)))
    monkeypatch.setattr(fi, "get_redis", MagicMock())
    out = await _push_mail(db_session, CREDIT, monkeypatch, private="hold")
    assert out.status == "ingested"
    ask.assert_not_awaited()
    enqueue.assert_awaited_once()
    doc = (await db_session.execute(select(Document))).scalar_one()
    assert Path(doc.file_path).read_bytes() == CREDIT and doc.paperless_state is None
    row = (await db_session.execute(select(EmailTriageItem))).scalar_one()
    assert row.verdict == "credit_note"


@pytest.mark.database
async def test_a_moved_e_invoice_is_done_on_the_receiving_side(world, monkeypatch):
    """``done`` lets the sender erase its copy: an XML that Paperless cannot take
    must not leave the move hanging at ``processing`` or end it as failed."""
    import services.document_transfer as transfer

    await world.rag.process_existing_document(world.doc_id)
    await post_ingest_chain.drain(10)
    env, peer = MagicMock(sha256="0" * 64, nonce="n" * 16), MagicMock(id=1)
    monkeypatch.setattr(transfer, "_admit", AsyncMock(return_value=(env, peer)))
    monkeypatch.setattr(transfer, "_receipt", AsyncMock(return_value=MagicMock(document_id=world.doc_id)))
    monkeypatch.setattr(transfer, "_answer", lambda _env, status, detail="": (status, detail))
    world.db.expire_all()
    assert await transfer.document_status(world.db, "h") == ("done", "")
