"""Low-quality-OCR list keyed by documents.id (#1834) -- real Postgres.

The audit listing (`get_results(low_quality_only=True)`) starts from
`paperless_audit_results`, so a document Paperless never got -- one rejected on
OCR quality, an upload, a chat document -- never showed. These tests run the
new `get_low_quality_documents` on the test database: the documents.id-keyed
source, its dedupe against Paperless-filed rows, and the circle gate on rows
that name a Renfield document.

The negative control (`TestTheAuditListingMissesUnfiledDocuments`) pins the old
gap: the very document the new list shows is absent from the audit listing.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ha_glue.services.paperless_audit_service import PaperlessAuditService
from models.database import (
    Document,
    DocumentProcessingHistory,
    KnowledgeBase,
    PaperlessAuditResult,
)
from tests.backend.dbrows import ensure_role, ensure_user
from utils.config import settings

pytestmark = [pytest.mark.backend, pytest.mark.database]

TIER_SELF = 0
PUBLIC = "https://paperless.example.org"
ADMIN_ID = 1
OWNER_ID = 2


@pytest.fixture
async def service(async_engine, db_session: AsyncSession, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "paperless_public_url", PUBLIC, raising=False)
    await ensure_role(db_session)
    await ensure_user(db_session, ADMIN_ID, username="verwalter")
    await ensure_user(db_session, OWNER_ID, username="besitzerin")
    await db_session.commit()
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    return PaperlessAuditService(mcp_manager=MagicMock(), db_factory=factory)


async def _kb(db: AsyncSession, owner_id: int) -> int:
    kb = KnowledgeBase(name=f"KB {owner_id}", is_active=True, owner_id=owner_id,
                       default_circle_tier=TIER_SELF)
    db.add(kb)
    await db.commit()
    return kb.id


async def _doc(db: AsyncSession, kb_id: int, name: str, *, status: str = "completed",
               error: str | None = None, paperless_id: int | None = None,
               age_days: int = 0) -> Document:
    doc = Document(
        knowledge_base_id=kb_id, filename=f"{name}.pdf", file_path=f"/tmp/{name}.pdf",
        status=status, error_message=error, paperless_document_id=paperless_id,
        circle_tier=TIER_SELF,
        # documents.created_at is TIMESTAMP WITHOUT TIME ZONE (UTC by convention).
        created_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=age_days),
    )
    db.add(doc)
    await db.commit()
    return doc


async def _history(db: AsyncSession, doc_id: int, produced: int, dropped: int,
                   *, minutes_ago: int = 0, trigger: str = "initial_ingest") -> None:
    db.add(DocumentProcessingHistory(
        document_id=doc_id, status="completed", force_ocr=False, trigger=trigger,
        chunks_produced=produced, chunks_dropped_low_quality=dropped,
        started_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
    ))
    await db.commit()


async def _audit(db: AsyncSession, paperless_id: int, title: str) -> int:
    row = PaperlessAuditResult(paperless_doc_id=paperless_id, current_title=title,
                               status="pending")
    db.add(row)
    await db.commit()
    return row.id


async def _list(service, *, asker_id=ADMIN_ID, enforce_circles=True, paperless_links=True,
                page=1, per_page=20) -> dict:
    return await service.get_low_quality_documents(
        page=page, per_page=per_page, asker_id=asker_id,
        enforce_circles=enforce_circles, paperless_links=paperless_links,
    )


class TestTheAuditListingMissesUnfiledDocuments:
    async def test_a_rejected_unfiled_document_is_in_the_new_list_not_the_old(
        self, service, db_session
    ):
        kb = await _kb(db_session, ADMIN_ID)
        doc = await _doc(db_session, kb, "abgelehnt", status="failed",
                         error="ocr_quality_low")

        old = await service.get_results(page=1, per_page=20, low_quality_only=True)
        assert old["total"] == 0  # the gap #1834 reports

        new = await _list(service)
        assert new["total"] == 1
        assert [r["document_id"] for r in new["results"]] == [doc.id]


class TestRenfieldSideSignals:
    async def test_failed_on_ocr_quality_shows_with_a_view_link_shape(self, service, db_session):
        kb = await _kb(db_session, ADMIN_ID)
        doc = await _doc(db_session, kb, "verrauscht", status="failed",
                         error="ocr_quality_low_after_forced_ocr")

        row = (await _list(service))["results"][0]

        assert row == {
            "document_id": doc.id,
            "paperless_doc_id": None,
            "audit_result_id": None,
            "title": "verrauscht.pdf",
            "low_quality_ocr": True,
            "chunks_dropped": None,
            "chunks_total": None,
            "quality_ignored": False,
            "paperless_url": None,
        }

    async def test_the_latest_history_decides_the_drop_signal(self, service, db_session):
        kb = await _kb(db_session, ADMIN_ID)
        dropped = await _doc(db_session, kb, "viel-verworfen")
        await _history(db_session, dropped.id, produced=6, dropped=4)
        healed = await _doc(db_session, kb, "nachgebessert")
        await _history(db_session, healed.id, produced=2, dropped=8, minutes_ago=60)
        await _history(db_session, healed.id, produced=10, dropped=0, trigger="user_reindex")

        rows = (await _list(service))["results"]

        assert [(r["document_id"], r["chunks_dropped"], r["chunks_total"]) for r in rows] == [
            (dropped.id, 4, 10)
        ]

    async def test_healthy_and_otherwise_failed_documents_stay_out(self, service, db_session):
        kb = await _kb(db_session, ADMIN_ID)
        await _doc(db_session, kb, "gesund")
        await _doc(db_session, kb, "kaputt", status="failed", error="Unbekannter Fehler")
        low = await _doc(db_session, kb, "knapp-drunter")
        await _history(db_session, low.id, produced=8, dropped=2)  # 20 % < 30 %

        assert (await _list(service))["total"] == 0


class TestPaperlessFiledRowsAndDedupe:
    async def test_an_audited_document_keeps_its_audit_row_and_shows_once(
        self, service, db_session
    ):
        kb_a = await _kb(db_session, ADMIN_ID)
        kb_b = await _kb(db_session, OWNER_ID)
        first = await _doc(db_session, kb_a, "kopie-a", status="failed", error="ocr_quality_low",
                           paperless_id=900)
        await _doc(db_session, kb_b, "kopie-b", status="failed", error="ocr_quality_low",
                   paperless_id=900)
        audit_id = await _audit(db_session, 900, "Stromrechnung")

        result = await _list(service)

        assert result["total"] == 1
        row = result["results"][0]
        assert row["document_id"] == first.id
        assert row["paperless_doc_id"] == 900
        assert row["audit_result_id"] == audit_id
        assert row["title"] == "Stromrechnung"
        assert row["paperless_url"] == f"{PUBLIC}/documents/900/details"

    async def test_no_paperless_link_without_the_paperless_verdict(self, service, db_session):
        kb = await _kb(db_session, ADMIN_ID)
        await _doc(db_session, kb, "abgelegt", status="failed", error="ocr_quality_low",
                   paperless_id=901)
        await _audit(db_session, 901, "Versicherung")

        row = (await _list(service, paperless_links=False))["results"][0]

        assert row["paperless_url"] is None
        assert row["paperless_doc_id"] == 901


class TestCircleGate:
    async def test_another_members_private_unfiled_document_is_withheld(
        self, service, db_session
    ):
        kb = await _kb(db_session, OWNER_ID)
        doc = await _doc(db_session, kb, "privat", status="failed", error="ocr_quality_low")

        # Control: the owner, and an auth-off instance, see it.
        assert [r["document_id"] for r in (await _list(service, asker_id=OWNER_ID))["results"]] == [
            doc.id
        ]
        assert (await _list(service, enforce_circles=False))["total"] == 1

        assert (await _list(service, asker_id=ADMIN_ID))["total"] == 0
        assert (await _list(service, asker_id=None))["total"] == 0

    async def test_an_audit_backed_row_shows_as_before(self, service, db_session):
        kb = await _kb(db_session, OWNER_ID)
        await _doc(db_session, kb, "privat-abgelegt", status="failed", error="ocr_quality_low",
                   paperless_id=902)
        await _audit(db_session, 902, "Bescheid")

        rows = (await _list(service, asker_id=ADMIN_ID))["results"]

        assert [r["paperless_doc_id"] for r in rows] == [902]


class TestPaging:
    async def test_newest_first_and_the_total_spans_pages(self, service, db_session):
        kb = await _kb(db_session, ADMIN_ID)
        old = await _doc(db_session, kb, "alt", status="failed", error="ocr_quality_low",
                         age_days=3)
        new = await _doc(db_session, kb, "neu", status="failed", error="ocr_quality_low")

        first = await _list(service, per_page=1, page=1)
        second = await _list(service, per_page=1, page=2)

        assert (first["total"], first["pages"]) == (2, 2)
        assert [r["document_id"] for r in first["results"]] == [new.id]
        assert [r["document_id"] for r in second["results"]] == [old.id]


class TestIgnoreByDocumentId:
    async def test_flips_the_document_and_its_paperless_siblings_only(self, service, db_session):
        kb = await _kb(db_session, ADMIN_ID)
        a = await _doc(db_session, kb, "a", paperless_id=903)
        b = await _doc(db_session, kb, "b", paperless_id=903)
        lone = await _doc(db_session, kb, "einzeln")
        other = await _doc(db_session, kb, "fremd", paperless_id=904)

        result = await service.set_documents_quality_ignored([a.id, lone.id], True)

        assert result == {"updated": 3}
        flags = dict((await db_session.execute(
            select(Document.id, Document.quality_ignored).execution_options(
                populate_existing=True)
        )).all())
        assert flags == {a.id: True, b.id: True, lone.id: True, other.id: False}

    async def test_empty_list_touches_nothing(self, service):
        assert await service.set_documents_quality_ignored([], True) == {"updated": 0}
