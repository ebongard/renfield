"""Uploads without an answer are settled from the portal's own list."""
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from models.database import Document, SimbaIngestProposal
from services import simba_ingest_review as review
from services import simba_upload_outcome as outcome
from services.simba_ingest_review import _utcnow
from utils.config import settings

NO_HITS = {"success": True, "message": "Keine Dokumente passen zu den Filtern."}
TIMEOUT = {"success": False, "message": "Tool-Aufruf Timeout", "outcome_unknown": True}
pytestmark = pytest.mark.backend


def _day(offset: int = 0) -> str:
    return (_utcnow() + timedelta(days=offset)).strftime("%d.%m.%Y")


def _rows(*rows: tuple[str, str, str]) -> dict:
    """The live grid's shape: the headings are shifted against the cells."""
    return {"success": True, "message": json.dumps({"zeilen": [
        {"Kategorie / Typ": "", "Dateiname": "Dezember 2026", "Beschreibung": name,
         "Bereitgestellt": description, "Dateigröße": day}
        for name, description, day in rows
    ]})}


@pytest.fixture
def settle(db_session, monkeypatch):
    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(outcome, "AsyncSessionLocal", _session)
    monkeypatch.setattr(settings, "folder_ingest_simba_enabled", True)

    async def _run(*answers, minutes=30, description="Muster Rechnung", status="uploading", started=True,
                   filename="Rechnung-1.pdf"):
        doc = Document(filename=filename, file_path="/tmp/Rechnung-1.pdf", status="completed")
        db_session.add(doc)
        await db_session.flush()
        at = _utcnow() - timedelta(minutes=minutes)
        p = SimbaIngestProposal(
            document_id=doc.id, filename=doc.filename, status=status, created_at=at,
            upload_started_at=at if started else None, upload_description=description,
        )
        db_session.add(p)
        await db_session.commit()
        mcp = AsyncMock()
        mcp.execute_tool = AsyncMock(side_effect=list(answers))
        await outcome.settle_unknown_uploads(mcp)
        await db_session.refresh(p)
        return p, mcp.execute_tool

    return _run


async def test_found_in_the_portal_is_uploaded(settle):
    p, calls = await settle(_rows(("Rechnung-1.pdf", "Muster Rechnung", _day())))
    assert p.status == "uploaded" and p.resolved_at is not None
    assert {c.args[0] for c in calls.await_args_list} == {"mcp.simba.list_transfers"}


@pytest.mark.parametrize("in_portal", ["Muster XY.pdf", "Muster £XY.pdf"])
async def test_found_under_the_name_it_was_sent_with(settle, in_portal):
    """The portal takes no "£", so the file goes there as "Muster XY.pdf"."""
    p, calls = await settle(_rows((in_portal, "Muster Rechnung", _day())), filename="Muster £XY.pdf")
    assert p.status == "uploaded"
    assert calls.await_args.args[1]["contains"] == "Muster XY"


async def test_a_file_name_alone_settles_nothing(settle):
    p, calls = await settle(description=None, started=False)
    assert p.status == "uploading" and not calls.await_count


@pytest.mark.parametrize("copies, status", [(1, "uploading"), (2, "uploaded")])
async def test_a_row_counts_for_one_proposal_only(settle, db_session, copies, status):
    """Another document of the same name went up today: its row is not ours."""
    doc = Document(filename="Rechnung-1.pdf", file_path="/tmp/other.pdf", status="completed")
    db_session.add(doc)
    await db_session.flush()
    db_session.add(SimbaIngestProposal(
        document_id=doc.id, filename=doc.filename, status="uploaded",
        upload_description="Muster Rechnung", resolved_at=_utcnow(),
    ))
    await db_session.commit()
    rows = _rows(*[("Rechnung-1.pdf", "Muster Rechnung", _day())] * copies)
    p, _ = await settle(rows, rows)
    assert p.status == status


async def test_one_open_proposal_per_document(settle, db_session):
    p, _ = await settle(minutes=1)
    db_session.add(SimbaIngestProposal(document_id=p.document_id, filename=p.filename, status="pending"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_not_found_proves_nothing_and_never_reopens(settle):
    """The MCP says so as well when the portal's list had not loaded."""
    p, calls = await settle(NO_HITS, NO_HITS)
    assert p.status == "uploading"
    assert [c.args[1]["contains"] for c in calls.await_args_list] == ["Rechnung-1", "Muster Rechnung"]


async def test_an_upload_confirmed_again_meanwhile_is_not_settled_by_the_old_one(settle, db_session):
    p, _ = await settle(NO_HITS, NO_HITS)
    assert not await review.mark_uploaded(db_session, p.id, started=p.upload_started_at - timedelta(hours=1))
    assert not await review._revert_claim(db_session, p.id, started=p.upload_started_at - timedelta(hours=1))
    await db_session.refresh(p)
    assert p.status == "uploading"


@pytest.mark.parametrize("in_simba, status", [(True, "uploaded"), (False, "pending")])
@pytest.mark.parametrize("described", [True, False])
async def test_the_owner_decides_what_stays_unclear(settle, db_session, in_simba, status, described):
    p, _ = await settle(NO_HITS, NO_HITS, description="Muster" if described else None, started=described)
    assert [u.id for u in await review.list_undecided(db_session, None)] == [p.id]
    assert await review.decide_unknown(db_session, p.id, None, in_simba=in_simba)
    await db_session.refresh(p)
    assert p.status == status
    assert not await review.decide_unknown(db_session, p.id, None, in_simba=in_simba)


async def test_nothing_to_decide_while_it_may_still_be_queued_or_for_strangers(settle, db_session, monkeypatch):
    p, _ = await settle(NO_HITS, NO_HITS, minutes=5)
    assert not await review.decide_unknown(db_session, p.id, None, in_simba=False)
    p.upload_started_at -= timedelta(hours=1)
    await db_session.commit()
    monkeypatch.setattr(settings, "auth_enabled", True)
    assert not await review.decide_unknown(db_session, p.id, None, in_simba=False)
    await db_session.refresh(p)
    assert p.status == "uploading"


@pytest.mark.parametrize("answers", [
    [TIMEOUT, TIMEOUT],
    [RuntimeError("portal down"), NO_HITS],
    [NO_HITS, TIMEOUT],
    [{"success": True, "message": "Keine Dokumente gefunden (oder das Grid war noch nicht geladen)."}, NO_HITS],
    [{"success": True, "message": json.dumps({"zeilen": []})}, NO_HITS],
    # Similar rows prove neither: an older copy, another description, another file.
    [_rows(("Rechnung-1.pdf", "Muster Rechnung", _day(-40))), NO_HITS],
    [_rows(("Rechnung-1.pdf", "Etwas anderes", _day())), NO_HITS],
    [_rows(("Rechnung-11.pdf", "Muster Rechnung", _day())), NO_HITS],
])
async def test_anything_unclear_stays_locked(settle, answers):
    p, _ = await settle(*answers)
    assert p.status == "uploading"


async def test_a_running_confirm_is_left_alone(settle):
    p, calls = await settle(minutes=1)
    assert p.status == "uploading" and not calls.await_count


@pytest.mark.parametrize("status", ["pending", "uploaded", "rejected"])
async def test_only_unsettled_uploads_are_looked_up(settle, status):
    p, calls = await settle(status=status)
    assert p.status == status and not calls.await_count


async def test_off_without_the_simba_review(settle, monkeypatch, db_session):
    monkeypatch.setattr(settings, "folder_ingest_simba_enabled", False)
    mcp = AsyncMock()
    assert await outcome.settle_unknown_uploads(mcp) is None
    assert not mcp.execute_tool.await_count
