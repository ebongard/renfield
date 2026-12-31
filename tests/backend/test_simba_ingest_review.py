"""
Tests for the watch-folder PDF → Simba review flow (hook gating + review actions).
"""
import tempfile
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    EMAIL_INGEST_SOURCE,
    FOLDER_INGEST_SOURCE,
    SIMBA_PROPOSAL_PENDING,
    SIMBA_PROPOSAL_REJECTED,
    SIMBA_PROPOSAL_UPLOADED,
    SimbaIngestProposal,
)
from services import simba_ingest_review as review

# --------------------------------------------------------------------------
# Hook gating (mocked DB)
# --------------------------------------------------------------------------

def _doc(source=FOLDER_INGEST_SOURCE, filename="scan_2026.pdf", atom_id=None):
    from models.database import Document

    # spec=Document: a real Document has NO ``user_id`` column, so a regression to
    # ``doc.user_id`` (the bug this feature shipped with) raises AttributeError
    # instead of silently returning a phantom mock attribute.
    d = MagicMock(spec=Document)
    d.id = 1
    d.source = source
    d.filename = filename
    d.atom_id = atom_id
    return d


async def _run_hook(doc, existing=None, atom_owner=None, user_id=None):
    responses = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=doc)),
        MagicMock(scalar_one_or_none=MagicMock(return_value=existing)),
    ]
    # An atom-backed doc (not short-circuited by an existing proposal) triggers the
    # owner-resolution Atom query.
    if getattr(doc, "atom_id", None) and existing is None:
        atom = MagicMock(owner_user_id=atom_owner) if atom_owner is not None else None
        responses.append(MagicMock(scalar_one_or_none=MagicMock(return_value=atom)))

    db = MagicMock()
    db.execute = AsyncMock(side_effect=responses)
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()

    @asynccontextmanager
    async def _session(*_a, **_k):
        yield db

    with patch("services.simba_ingest_review.AsyncSessionLocal", lambda *a, **k: _session()), patch(
        "services.simba_ingest_review.settings"
    ) as ms, patch(
        "services.simba_classify.classify_simba", AsyncMock(return_value=("Belege", "Ausgangsrechnung"))
    ):
        ms.folder_ingest_simba_enabled = True
        await review.simba_ingest_post_hook(
            document_id=1, field_text="Rechnung", lang="de", user_id=user_id
        )
    return db


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hook_creates_proposal_owner_from_atom():
    """Owner = the document's atom owner (authoritative) — NOT doc.user_id
    (which doesn't exist on Document; the shipped-then-fixed bug)."""
    db = await _run_hook(_doc(atom_id="atom-1"), atom_owner=7)
    db.add.assert_called_once()
    prop = db.add.call_args.args[0]
    assert isinstance(prop, SimbaIngestProposal)
    assert prop.suggested_category == "Belege" and prop.suggested_type == "Ausgangsrechnung"
    assert prop.user_id == 7


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hook_owner_falls_back_to_ingesting_user():
    """No atom → owner falls back to the ingesting user_id the hook was given."""
    db = await _run_hook(_doc(atom_id=None), user_id=9)
    db.add.assert_called_once()
    assert db.add.call_args.args[0].user_id == 9


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hook_skips_non_folder_source():
    db = await _run_hook(_doc(source="meeting_transcript"))
    db.add.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("triaged,proposals", [(True, 1), (False, 0)])
async def test_hook_takes_mail_only_from_the_invoice_triage(triaged, proposals):
    with patch("services.email_triage.is_triaged_import", AsyncMock(return_value=triaged)):
        db = await _run_hook(_doc(source=EMAIL_INGEST_SOURCE))
    assert db.add.call_count == proposals


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hook_skips_non_pdf():
    db = await _run_hook(_doc(filename="photo.jpg"))
    db.add.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hook_skips_when_proposal_exists():
    db = await _run_hook(_doc(), existing=99)
    db.add.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hook_noop_when_flag_off():
    with patch("services.simba_ingest_review.settings") as ms:
        ms.folder_ingest_simba_enabled = False
        # Should return before touching the DB.
        await review.simba_ingest_post_hook(document_id=1, field_text="x")


# --------------------------------------------------------------------------
# Bezeichnung (Simba description) derivation + sanitization
# --------------------------------------------------------------------------

from types import SimpleNamespace


@pytest.mark.unit
def test_upload_description_prefers_generated_title():
    doc = SimpleNamespace(generated_title="Audi Rechnung", title="raw", filename="x.pdf")
    assert review._upload_description(doc) == "Audi Rechnung"


@pytest.mark.unit
def test_upload_description_falls_back_to_title_then_filename_stem():
    assert review._upload_description(
        SimpleNamespace(generated_title=None, title="Der Titel", filename="x.pdf")
    ) == "Der Titel"
    assert review._upload_description(
        SimpleNamespace(generated_title=None, title=None, filename="scan_2026.pdf")
    ) == "scan_2026"


@pytest.mark.unit
def test_upload_description_sanitizes_disallowed_chars():
    # em-dash, comma, colon, slash → collapsed to single spaces; umlauts kept.
    doc = SimpleNamespace(
        generated_title="Audi AG — Rechnung, 14/07: Ölwechsel", title=None, filename="x.pdf"
    )
    assert review._upload_description(doc) == "Audi AG Rechnung 14 07 Ölwechsel"


@pytest.mark.unit
def test_upload_description_caps_at_100():
    doc = SimpleNamespace(generated_title="A" * 250, title=None, filename="x.pdf")
    assert len(review._upload_description(doc)) == 100


@pytest.mark.unit
def test_upload_description_empty_when_no_source():
    assert review._upload_description(SimpleNamespace(generated_title=None, title=None, filename="")) == ""


@pytest.mark.unit
def test_sanitize_desc_all_disallowed_or_none_is_empty():
    # An all-disallowed edited value (or None) sanitizes to "" so confirm()'s
    # `_sanitize_desc(description) or _upload_description(doc)` falls back to the title.
    assert review._sanitize_desc("///") == ""
    assert review._sanitize_desc(None) == ""
    assert review._sanitize_desc("  ") == ""


# --------------------------------------------------------------------------
# Ownership gate (_owns) — the auth-bypass fix
# --------------------------------------------------------------------------

def _user(uid, admin=False):
    u = MagicMock()
    u.id = uid
    u.get_permissions.return_value = ["admin"] if admin else ["ha.read"]
    return u


def _prop(owner):
    p = MagicMock(spec=SimbaIngestProposal)
    p.user_id = owner
    return p


@pytest.mark.unit
def test_owns_auth_off_sees_everything():
    with patch("services.simba_ingest_review.settings") as ms:
        ms.auth_enabled = False
        assert review._owns(_prop(7), None) is True
        assert review._owns(_prop(None), None) is True


@pytest.mark.unit
def test_owns_auth_on_unauthenticated_denied():
    with patch("services.simba_ingest_review.settings") as ms:
        ms.auth_enabled = True
        assert review._owns(_prop(7), None) is False
        assert review._owns(_prop(None), None) is False


@pytest.mark.unit
def test_owns_auth_on_owner_only():
    with patch("services.simba_ingest_review.settings") as ms:
        ms.auth_enabled = True
        assert review._owns(_prop(7), _user(7)) is True
        # A different logged-in user cannot see someone else's proposal.
        assert review._owns(_prop(7), _user(8)) is False


@pytest.mark.unit
def test_owns_auth_on_null_owner_admin_only():
    with patch("services.simba_ingest_review.settings") as ms:
        ms.auth_enabled = True
        # Null-owner (folder-ingest with no atom owner) — admins only, not every user.
        with patch("models.permissions.has_permission", lambda perms, p: "admin" in perms):
            assert review._owns(_prop(None), _user(8, admin=True)) is True
            assert review._owns(_prop(None), _user(8, admin=False)) is False


# --------------------------------------------------------------------------
# Review routes (real DB via fixtures)
# --------------------------------------------------------------------------

async def _real_doc(db, filename: str) -> int:
    """A real Document row — `simba_ingest_proposals.document_id` is a foreign key."""
    from models.database import Document as _Doc

    doc = _Doc(filename=filename, file_path=f"/tmp/{filename}", status="completed")
    db.add(doc)
    await db.flush()
    return doc.id


class TestSimbaIngestRoutes:
    @pytest.mark.backend
    async def test_list_and_reject(self, async_client: AsyncClient, db_session: AsyncSession):
        doc_id = await _real_doc(db_session, "a.pdf")
        p = SimbaIngestProposal(
            document_id=doc_id, user_id=None, filename="a.pdf",
            suggested_category="Belege", suggested_type="Ausgangsrechnung",
            status=SIMBA_PROPOSAL_PENDING,
        )
        db_session.add(p)
        await db_session.commit()
        await db_session.refresh(p)

        resp = await async_client.get("/api/simba-ingest")
        assert resp.status_code == 200
        ids = [x["id"] for x in resp.json()["proposals"]]
        assert p.id in ids

        rej = await async_client.post(f"/api/simba-ingest/{p.id}/reject")
        assert rej.status_code == 200
        await db_session.refresh(p)
        assert p.status == SIMBA_PROPOSAL_REJECTED

        # Now it's gone from the pending list.
        resp2 = await async_client.get("/api/simba-ingest")
        assert p.id not in [x["id"] for x in resp2.json()["proposals"]]

    @pytest.mark.backend
    async def test_confirm_uploads_and_marks(self, async_client: AsyncClient, db_session: AsyncSession):
        import json as _json

        from models.database import Document

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4 x")
            tmp = f.name
        try:
            doc = Document(
                filename="01012027_Muster £XY.pdf", file_path=tmp, status="completed",
                generated_title="Muster Rechnung 2026",
            )
            db_session.add(doc)
            await db_session.commit()
            await db_session.refresh(doc)
            p = SimbaIngestProposal(
                document_id=doc.id, user_id=None, filename="b.pdf",
                suggested_category="Belege", suggested_type="Ausgangsrechnung",
                status=SIMBA_PROPOSAL_PENDING,
            )
            db_session.add(p)
            await db_session.commit()
            await db_session.refresh(p)

            from main import app
            mock = AsyncMock()
            mock.execute_tool = AsyncMock(return_value={
                "success": True, "message": _json.dumps({"uebertragen": 1, "fehlgeschlagen": 0}),
            })
            app.state.mcp_manager = mock
            try:
                resp = await async_client.post(
                    f"/api/simba-ingest/{p.id}/confirm",
                    json={"category": "Posteingang", "type": "Schriftverkehr",
                          "month": 7, "year": 2025, "description": ""},
                )
            finally:
                app.state.mcp_manager = None
            assert resp.status_code == 200
            args = mock.execute_tool.await_args.args[1]
            assert args["dry_run"] is False and args["confirm"] is True
            assert args["category"] == "Posteingang"
            # Bezeichnung (description) is carried from the document's title.
            assert args["files"][0]["description"] == "Muster Rechnung 2026"
            # The portal refuses the OCR's "£" in a file name; the document keeps it.
            assert args["files"][0]["filename"] == "01012027_Muster XY.pdf"
            assert doc.filename == "01012027_Muster £XY.pdf"
            # Booking period forwarded (not the MCP's current-month default).
            assert args["month"] == 7 and args["year"] == 2025
            await db_session.refresh(p)
            assert p.status == SIMBA_PROPOSAL_UPLOADED
            assert p.suggested_category == "Posteingang"  # edited value persisted
        finally:
            Path(tmp).unlink(missing_ok=True)

    @pytest.mark.backend
    async def test_confirm_uses_edited_description_sanitized(
        self, async_client: AsyncClient, db_session: AsyncSession
    ):
        """A user-edited Bezeichnung overrides the derived title and is sanitized
        to the portal charset (so a comma/slash can't break the upload)."""
        import json as _json

        from models.database import Document

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4 x")
            tmp = f.name
        try:
            doc = Document(
                filename="g.pdf", file_path=tmp, status="completed",
                generated_title="Auto Titel",
            )
            db_session.add(doc)
            await db_session.commit()
            await db_session.refresh(doc)
            p = SimbaIngestProposal(document_id=doc.id, filename="g.pdf", status=SIMBA_PROPOSAL_PENDING)
            db_session.add(p)
            await db_session.commit()
            await db_session.refresh(p)

            from main import app
            mock = AsyncMock()
            mock.execute_tool = AsyncMock(return_value={
                "success": True, "message": _json.dumps({"uebertragen": 1, "fehlgeschlagen": 0}),
            })
            app.state.mcp_manager = mock
            try:
                resp = await async_client.post(
                    f"/api/simba-ingest/{p.id}/confirm",
                    json={"category": "Belege", "type": "Ausgangsrechnung",
                          "description": "Rechnung 4/2026, Müller GmbH"},
                )
            finally:
                app.state.mcp_manager = None
            assert resp.status_code == 200
            # em-dash/comma/slash → spaces; umlaut kept; overrides "Auto Titel".
            assert mock.execute_tool.await_args.args[1]["files"][0]["description"] == "Rechnung 4 2026 Müller GmbH"
        finally:
            Path(tmp).unlink(missing_ok=True)

    @pytest.mark.backend
    async def test_list_returns_suggested_description(
        self, async_client: AsyncClient, db_session: AsyncSession
    ):
        """The list endpoint prefills the Bezeichnung from the document title."""
        from models.database import Document

        doc = Document(filename="h.pdf", file_path="/tmp/h.pdf", status="completed",
                       generated_title="Vorschlag Titel")
        db_session.add(doc)
        await db_session.commit()
        await db_session.refresh(doc)
        p = SimbaIngestProposal(document_id=doc.id, filename="h.pdf", status=SIMBA_PROPOSAL_PENDING)
        db_session.add(p)
        await db_session.commit()
        await db_session.refresh(p)

        resp = await async_client.get("/api/simba-ingest")
        assert resp.status_code == 200
        row = next(x for x in resp.json()["proposals"] if x["id"] == p.id)
        assert row["suggested_description"] == "Vorschlag Titel"

    @pytest.mark.backend
    async def test_send_existing_document_creates_and_is_idempotent(
        self, async_client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        """The 'send to Simba' action queues an EXISTING KB doc for review, and
        a second send returns the same pending proposal (idempotent)."""
        from models.database import Document
        from utils.config import settings as cfg

        monkeypatch.setattr(cfg, "folder_ingest_simba_enabled", True)
        doc = Document(filename="kb1.pdf", file_path="/tmp/kb1.pdf", status="completed",
                       generated_title="Bestehendes Dokument")
        db_session.add(doc)
        await db_session.commit()
        await db_session.refresh(doc)

        r1 = await async_client.post(f"/api/simba-ingest/from-document/{doc.id}")
        assert r1.status_code == 200
        pid = r1.json()["proposal_id"]
        assert pid is not None and r1.json()["message"] == "created"

        # It now shows in the pending list.
        lst = await async_client.get("/api/simba-ingest")
        assert pid in [x["id"] for x in lst.json()["proposals"]]

        # Second send → same proposal, not a duplicate.
        r2 = await async_client.post(f"/api/simba-ingest/from-document/{doc.id}")
        assert r2.status_code == 200
        assert r2.json()["proposal_id"] == pid and r2.json()["message"] == "already_pending"

    @pytest.mark.backend
    async def test_send_document_owner_gate(self, db_session: AsyncSession, monkeypatch):
        """Auth-on: only the document's atom-owner (or an admin) may queue it;
        an atom-less/ownerless doc is admin-only (fail-closed)."""
        import uuid

        from models.database import Atom, Document
        from utils.config import settings as cfg

        monkeypatch.setattr(cfg, "auth_enabled", True)
        monkeypatch.setattr("models.permissions.has_permission", lambda perms, p: "admin" in perms)

        def _user(uid, admin=False):
            u = MagicMock()
            u.id = uid
            u.get_permissions.return_value = ["admin"] if admin else ["kb.own"]
            return u

        # Doc owned (via atom) by user 1.
        from tests.backend.dbrows import ensure_user

        await ensure_user(db_session, 1)
        aid = str(uuid.uuid4())
        db_session.add(Atom(atom_id=aid, atom_type="kb_document", source_table="documents",
                            source_id="1", owner_user_id=1, policy={"tier": 0}))
        owned = Document(filename="o.pdf", file_path="/tmp/o.pdf", status="completed", atom_id=aid)
        db_session.add(owned)
        # Atom-less doc (no owner resolvable).
        orphan = Document(filename="orphan.pdf", file_path="/tmp/orphan.pdf", status="completed")
        db_session.add(orphan)
        await db_session.commit()
        await db_session.refresh(owned)
        await db_session.refresh(orphan)

        # Non-owner (user 2) denied on the owned doc.
        r = await review.create_proposal_for_document(db_session, owned.id, _user(2))
        assert r["message"] == "not_found"
        # Owner (user 1) allowed.
        r = await review.create_proposal_for_document(db_session, owned.id, _user(1))
        assert r["success"] and r["message"] == "created"
        # Atom-less doc: non-admin denied, admin allowed.
        assert (await review.create_proposal_for_document(db_session, orphan.id, _user(2)))["message"] == "not_found"
        assert (await review.create_proposal_for_document(db_session, orphan.id, _user(9, admin=True)))["success"]

    @pytest.mark.backend
    async def test_send_document_404_when_missing_or_disabled(
        self, async_client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from utils.config import settings as cfg

        # Disabled → 404 even for a would-be valid id.
        monkeypatch.setattr(cfg, "folder_ingest_simba_enabled", False)
        assert (await async_client.post("/api/simba-ingest/from-document/999999")).status_code == 404
        # Enabled but missing doc → 404.
        monkeypatch.setattr(cfg, "folder_ingest_simba_enabled", True)
        assert (await async_client.post("/api/simba-ingest/from-document/999999")).status_code == 404

    @pytest.mark.backend
    async def test_confirm_second_call_is_409_and_no_reupload(
        self, async_client: AsyncClient, db_session: AsyncSession
    ):
        """Claim-before-act: once a proposal is UPLOADED, a second confirm must
        NOT trigger a second (irreversible) upload — it 409s."""
        import json as _json

        from models.database import Document

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4 x")
            tmp = f.name
        try:
            doc = Document(filename="d.pdf", file_path=tmp, status="completed")
            db_session.add(doc)
            await db_session.commit()
            await db_session.refresh(doc)
            p = SimbaIngestProposal(document_id=doc.id, filename="d.pdf", status=SIMBA_PROPOSAL_PENDING)
            db_session.add(p)
            await db_session.commit()
            await db_session.refresh(p)

            from main import app
            mock = AsyncMock()
            mock.execute_tool = AsyncMock(return_value={
                "success": True, "message": _json.dumps({"uebertragen": 1, "fehlgeschlagen": 0}),
            })
            app.state.mcp_manager = mock
            try:
                r1 = await async_client.post(
                    f"/api/simba-ingest/{p.id}/confirm",
                    json={"category": "Belege", "type": "Ausgangsrechnung"},
                )
                r2 = await async_client.post(
                    f"/api/simba-ingest/{p.id}/confirm",
                    json={"category": "Belege", "type": "Ausgangsrechnung"},
                )
            finally:
                app.state.mcp_manager = None
            assert r1.status_code == 200
            assert r2.status_code == 409
            # The irreversible UPLOAD happened exactly once (there's also a
            # list_transfers duplicate-check call per confirm — count uploads only).
            uploads = [c for c in mock.execute_tool.await_args_list
                       if c.args[0] == "mcp.simba.upload_documents"]
            assert len(uploads) == 1
            # And truncate=False was passed so a truncated envelope can't misread landing.
            assert uploads[0].kwargs.get("truncate") is False
        finally:
            Path(tmp).unlink(missing_ok=True)

    @pytest.mark.backend
    async def test_confirm_blocks_when_already_in_simba(
        self, async_client: AsyncClient, db_session: AsyncSession
    ):
        """If Simba already has a matching transfer, confirm does NOT upload —
        it returns already_in_simba and the proposal stays pending (force absent)."""
        import json as _json

        from models.database import Document

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4 x")
            tmp = f.name
        try:
            doc = Document(filename="dup.pdf", file_path=tmp, status="completed",
                           generated_title="Schon vorhanden")
            db_session.add(doc)
            await db_session.commit()
            await db_session.refresh(doc)
            p = SimbaIngestProposal(document_id=doc.id, filename="dup.pdf", status=SIMBA_PROPOSAL_PENDING)
            db_session.add(p)
            await db_session.commit()
            await db_session.refresh(p)

            def _exec(name, args, **kw):
                if name == "mcp.simba.list_transfers":
                    return {"success": True, "message": _json.dumps(
                        {"anzahl": 1, "zeilen": [{"Beschreibung": "Schon vorhanden", "Monat/Jahr": "07/2025"}]})}
                return {"success": True, "message": _json.dumps({"uebertragen": 1})}

            from main import app
            mock = AsyncMock()
            mock.execute_tool = AsyncMock(side_effect=_exec)
            app.state.mcp_manager = mock
            try:
                resp = await async_client.post(
                    f"/api/simba-ingest/{p.id}/confirm",
                    json={"category": "Belege", "type": "Ausgangsrechnung"},
                )
            finally:
                app.state.mcp_manager = None
            assert resp.status_code == 200
            assert resp.json()["already_in_simba"] is True
            assert "Schon vorhanden" in (resp.json()["existing"] or "")
            # No upload happened; the proposal is still actionable.
            assert not [c for c in mock.execute_tool.await_args_list
                        if c.args[0] == "mcp.simba.upload_documents"]
            await db_session.refresh(p)
            assert p.status == SIMBA_PROPOSAL_PENDING
        finally:
            Path(tmp).unlink(missing_ok=True)

    @pytest.mark.backend
    async def test_confirm_force_uploads_despite_match(
        self, async_client: AsyncClient, db_session: AsyncSession
    ):
        """force=true skips the duplicate check and uploads."""
        import json as _json

        from models.database import Document

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4 x")
            tmp = f.name
        try:
            doc = Document(filename="force.pdf", file_path=tmp, status="completed")
            db_session.add(doc)
            await db_session.commit()
            await db_session.refresh(doc)
            p = SimbaIngestProposal(document_id=doc.id, filename="force.pdf", status=SIMBA_PROPOSAL_PENDING)
            db_session.add(p)
            await db_session.commit()
            await db_session.refresh(p)

            from main import app
            mock = AsyncMock()
            mock.execute_tool = AsyncMock(return_value={
                "success": True, "message": _json.dumps({"uebertragen": 1, "fehlgeschlagen": 0})})
            app.state.mcp_manager = mock
            try:
                resp = await async_client.post(
                    f"/api/simba-ingest/{p.id}/confirm",
                    json={"category": "Belege", "type": "Ausgangsrechnung", "force": True},
                )
            finally:
                app.state.mcp_manager = None
            assert resp.status_code == 200 and resp.json()["success"] is True
            # No list_transfers check ran; the upload did.
            names = [c.args[0] for c in mock.execute_tool.await_args_list]
            assert "mcp.simba.list_transfers" not in names
            assert "mcp.simba.upload_documents" in names
            await db_session.refresh(p)
            assert p.status == SIMBA_PROPOSAL_UPLOADED
        finally:
            Path(tmp).unlink(missing_ok=True)

    @pytest.mark.backend
    @pytest.mark.parametrize("answer", [
        RuntimeError("connection lost"),
        {"success": False, "message": "Tool-Aufruf Timeout", "data": None, "outcome_unknown": True},
        {"success": True, "message": "abgeschnitten …"},
        # The MCP lost the portal after sending, or the portal broke over it.
        {"success": True, "message": '{"uebertragen": 0, "fehler": [{"error": "TypeError: fetch failed"}]}'},
        {"success": True, "message": '{"uebertragen": 0, "ergebnisse": [{"ok": false, "status": 502}]}'},
    ])
    async def test_confirm_without_an_answer_stays_locked(
        self, async_client: AsyncClient, db_session: AsyncSession, monkeypatch, answer
    ):
        """No answer is no failure: the upload may still land, so the proposal stays
        UPLOADING (nobody can send it again) with what was sent on record."""
        from models.database import Document
        from utils.config import settings as cfg

        monkeypatch.setattr(cfg, "folder_ingest_simba_enabled", True)

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4 x")
            tmp = f.name
        try:
            doc = Document(filename="e.pdf", file_path=tmp, status="completed")
            db_session.add(doc)
            await db_session.commit()
            await db_session.refresh(doc)
            p = SimbaIngestProposal(document_id=doc.id, filename="e.pdf", status=SIMBA_PROPOSAL_PENDING)
            db_session.add(p)
            await db_session.commit()
            await db_session.refresh(p)

            from main import app
            mock = AsyncMock()

            async def _exec(name, args, **kw):
                if name != "mcp.simba.upload_documents":
                    return {"success": False, "message": "", "data": None}
                if isinstance(answer, Exception):
                    raise answer
                return answer

            mock.execute_tool = AsyncMock(side_effect=_exec)
            app.state.mcp_manager = mock
            try:
                resp = await async_client.post(
                    f"/api/simba-ingest/{p.id}/confirm",
                    json={"category": "Belege", "type": "Ausgangsrechnung"},
                )
                listed = (await async_client.get("/api/simba-ingest")).json()
                again = await async_client.post(f"/api/simba-ingest/from-document/{doc.id}")
            finally:
                app.state.mcp_manager = None
            assert resp.status_code == 200
            body = resp.json()
            assert body["success"] is False and body["outcome_unknown"] is True
            assert listed["outcome_unknown"] == 1 and listed["proposals"] == []
            assert listed["undecided"] == []  # too early to decide
            assert (await async_client.post(f"/api/simba-ingest/{p.id}/decide", json={"in_simba": False})).status_code == 404
            upload = next(c for c in mock.execute_tool.await_args_list if c.args[0] == "mcp.simba.upload_documents")
            assert upload.kwargs["resend"] is False
            assert again.status_code == 409  # no second proposal, so no second upload
            await db_session.refresh(p)
            assert p.status == "uploading"
            assert p.upload_started_at is not None and p.upload_description == "e"
            assert (p.suggested_category, p.suggested_type) == ("Belege", "Ausgangsrechnung")
            p.upload_started_at -= timedelta(hours=1)
            await db_session.commit()
            listed = (await async_client.get("/api/simba-ingest")).json()
            assert [(u["id"], u["description"]) for u in listed["undecided"]] == [(p.id, "e")]
            decided = await async_client.post(f"/api/simba-ingest/{p.id}/decide", json={"in_simba": False})
            assert decided.status_code == 200
            await db_session.refresh(p)
            assert p.status == SIMBA_PROPOSAL_PENDING
        finally:
            Path(tmp).unlink(missing_ok=True)

    @pytest.mark.backend
    async def test_reject_twice_second_is_404(
        self, async_client: AsyncClient, db_session: AsyncSession
    ):
        """The conditional UPDATE makes a double-resolve safe: the second reject
        finds no PENDING row → 404."""
        doc_id = await _real_doc(db_session, "f.pdf")
        p = SimbaIngestProposal(
            document_id=doc_id, filename="f.pdf", status=SIMBA_PROPOSAL_PENDING,
        )
        db_session.add(p)
        await db_session.commit()
        await db_session.refresh(p)

        r1 = await async_client.post(f"/api/simba-ingest/{p.id}/reject")
        r2 = await async_client.post(f"/api/simba-ingest/{p.id}/reject")
        assert r1.status_code == 200
        assert r2.status_code == 404

    @pytest.mark.backend
    async def test_routes_require_auth_when_enabled(self, db_session: AsyncSession, monkeypatch):
        """The routes 401 an unauthenticated caller when auth is on — proving
        _require_user is actually wired in (not just the _owns predicate)."""
        from fastapi import HTTPException

        from api.routes import simba_ingest as routes
        from utils.config import settings as cfg

        monkeypatch.setattr(cfg, "auth_enabled", True)
        req = MagicMock()

        with pytest.raises(HTTPException) as e1:
            await routes.list_proposals(request=req, db=db_session, user=None)
        assert e1.value.status_code == 401
        with pytest.raises(HTTPException) as e2:
            await routes.reject_proposal(proposal_id=1, db=db_session, user=None)
        assert e2.value.status_code == 401
        with pytest.raises(HTTPException) as e3:
            await routes.confirm_proposal(
                proposal_id=1,
                body=routes.SimbaConfirmRequest(category="Belege", type="Ausgangsrechnung"),
                request=req,
                db=db_session,
                user=None,
            )
        assert e3.value.status_code == 401

    @pytest.mark.backend
    async def test_confirm_not_landed_is_502(self, async_client: AsyncClient, db_session: AsyncSession):
        import json as _json

        from models.database import Document

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4 x")
            tmp = f.name
        try:
            doc = Document(filename="c.pdf", file_path=tmp, status="completed")
            db_session.add(doc)
            await db_session.commit()
            await db_session.refresh(doc)
            p = SimbaIngestProposal(document_id=doc.id, filename="c.pdf", status=SIMBA_PROPOSAL_PENDING)
            db_session.add(p)
            await db_session.commit()
            await db_session.refresh(p)

            from main import app
            mock = AsyncMock()
            mock.execute_tool = AsyncMock(return_value={
                "success": True,
                "message": _json.dumps({"uebertragen": 0, "fehlgeschlagen": 1,
                                        "ergebnisse": [{"ok": False, "status": 401, "response": "no"}]}),
            })
            app.state.mcp_manager = mock
            try:
                resp = await async_client.post(
                    f"/api/simba-ingest/{p.id}/confirm",
                    json={"category": "Belege", "type": "Ausgangsrechnung"},
                )
            finally:
                app.state.mcp_manager = None
            assert resp.status_code == 502
            await db_session.refresh(p)
            assert p.status == SIMBA_PROPOSAL_PENDING  # stays pending on failure
        finally:
            Path(tmp).unlink(missing_ok=True)


# --- #1167: Simba booking period from the document date (not the current month) ---

async def test_document_period_prefers_rechnungsdatum_fact(db_session):
    """The booking period comes from the Schicht-A rechnungsdatum fact (not now,
    and preferred over other date facts)."""
    from models.database import Atom, Document, DocumentFact
    from tests.backend.dbrows import ensure_user

    await ensure_user(db_session, 1)   # the fact atom below needs a real owner
    doc = Document(filename="scan.pdf", file_path="/x.pdf", status="completed",
                   generated_title="Rechnung vom 01.01.2099")  # title date must LOSE to the fact
    db_session.add(doc)
    await db_session.commit()
    await db_session.refresh(doc)

    atom = Atom(atom_id="fact-atom-1167", atom_type="document_fact",
                source_table="document_facts", source_id="1", owner_user_id=1,
                policy={"tier": 0})
    db_session.add(atom)
    await db_session.flush()
    db_session.add_all([
        DocumentFact(document_id=doc.id, category="universal", kind="leistungsabschluss",
                     value="02.02.2020", atom_id=atom.atom_id),   # lower priority
        DocumentFact(document_id=doc.id, category="universal", kind="rechnungsdatum",
                     value="18.03.2026", normalized_value="2026-03-18", atom_id=atom.atom_id),
    ])
    await db_session.commit()

    month, year = await review._document_period(db_session, doc.id, doc)
    assert (month, year) == (3, 2026)


async def test_document_period_falls_back_to_title(db_session):
    """No date facts → parse the date out of the generated title."""
    from models.database import Document
    from tests.backend.dbrows import ensure_user

    await ensure_user(db_session, 1)   # the fact atom below needs a real owner
    doc = Document(filename="scan.pdf", file_path="/x.pdf", status="completed",
                   generated_title="Rechnung der TAXON GmbH vom 18.03.2026")
    db_session.add(doc)
    await db_session.commit()
    await db_session.refresh(doc)

    assert await review._document_period(db_session, doc.id, doc) == (3, 2026)


async def test_document_period_ignores_obligation_and_deadline_dates(db_session):
    """A payment deadline's month is not the booking period: obligation facts and
    deadline kinds never count, so the period comes from the document date."""
    from models.database import Atom, Document, DocumentFact
    from tests.backend.dbrows import ensure_user

    await ensure_user(db_session, 1)   # the fact atom below needs a real owner
    doc = Document(filename="scan.pdf", file_path="/x.pdf", status="completed",
                   generated_title="Rechnung der TAXON GmbH")
    db_session.add(doc)
    await db_session.commit()
    await db_session.refresh(doc)

    atom = Atom(atom_id="fact-atom-docdate-deadline", atom_type="document_fact",
                source_table="document_facts", source_id="1", owner_user_id=1,
                policy={"tier": 0})
    db_session.add(atom)
    await db_session.flush()
    db_session.add_all([
        DocumentFact(document_id=doc.id, category="obligation", kind="zahlung",
                     value="zahlbar bis 15.04.2026", atom_id=atom.atom_id),
        DocumentFact(document_id=doc.id, category="universal", kind="faelligkeitsdatum",
                     value="15.04.2026", atom_id=atom.atom_id),
        DocumentFact(document_id=doc.id, category="universal", kind="belegdatum",
                     value="18.03.2026", atom_id=atom.atom_id),
    ])
    await db_session.commit()

    assert await review._document_period(db_session, doc.id, doc) == (3, 2026)


async def test_document_period_none_when_no_date(db_session):
    """No derivable date → (None, None) so the UI falls back to the current month."""
    from models.database import Document
    from tests.backend.dbrows import ensure_user

    await ensure_user(db_session, 1)   # the fact atom below needs a real owner
    doc = Document(filename="scan.pdf", file_path="/x.pdf", status="completed",
                   generated_title="Ein Dokument ohne Datum")
    db_session.add(doc)
    await db_session.commit()
    await db_session.refresh(doc)

    assert await review._document_period(db_session, doc.id, doc) == (None, None)
