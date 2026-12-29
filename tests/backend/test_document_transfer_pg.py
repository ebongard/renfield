"""Moving a document between two paired instances: both halves, real Postgres.

Both instances share the test database; they are told apart by their users,
their pairing rows and the identity key that is active while each one works.
"""
import base64
import hashlib
from datetime import datetime, timedelta

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519
from fastapi import FastAPI
from sqlalchemy import func, select

import services.document_transfer as svc
import services.federation_identity as identity_mod
from models.database import (
    Document,
    DocumentTransfer,
    EmailIngestLog,
    EmailTriageItem,
    KGEntity,
    KGRelation,
    PeerUser,
    Role,
    User,
)
from services.database import get_db
from services.federation_identity import FederationIdentity
from services.rag_service import RAGService

pytestmark = [pytest.mark.asyncio]
DATA = b"%PDF-1.4 invented invoice"
SHA = hashlib.sha256(DATA).hexdigest()
T0 = datetime(2026, 1, 5, 10, 0, 0)


class Far:
    """The receiving instance behind an ASGI transport that swaps the identity."""

    def __init__(self, db, monkeypatch):
        from api.routes.federation_query import router

        self.near, self.far = (FederationIdentity(ed25519.Ed25519PrivateKey.generate()) for _ in range(2))
        self.active, self.down, self.requests = self.near, False, []
        monkeypatch.setattr(svc, "get_federation_identity", lambda: self.active)
        monkeypatch.setattr(identity_mod, "get_federation_identity", lambda: self.active)
        app = FastAPI()
        app.include_router(router, prefix="/api/federation")

        async def _db():
            yield db

        app.dependency_overrides[get_db] = _db
        inner = httpx.ASGITransport(app=app)

        async def handle(request):
            if self.down:
                raise httpx.ConnectError("down")
            self.requests.append(request)
            self.active = self.far
            try:
                return await inner.handle_async_request(request)
            finally:
                self.active = self.near

        self.client = httpx.AsyncClient(transport=type("T", (httpx.AsyncBaseTransport,), {
            "handle_async_request": lambda _self, r: handle(r)})())


@pytest.fixture
async def world(db_session, monkeypatch, tmp_path):
    db = db_session
    monkeypatch.setattr(svc.settings, "upload_dir", str(tmp_path / "far"))
    monkeypatch.setattr(svc.settings, "federation_document_receive_enabled", True)
    monkeypatch.setattr(svc.settings, "federation_document_to_paperless", False)

    async def _endpoint(peer):
        return "https://far.example"

    monkeypatch.setattr("services.federation_query_asker._usable_endpoint", _endpoint)

    class _Queue:
        def __init__(self, *a, **k): ...
        async def enqueue(self, *a, **k): ...

    monkeypatch.setattr("services.folder_ingest.DocumentTaskQueue", _Queue)
    monkeypatch.setattr("services.folder_ingest.get_redis", lambda: None)
    far = Far(db, monkeypatch)
    role = Role(name="member", permissions=["kb.own"])
    db.add(role)
    await db.flush()
    sender, receiver, other = (
        User(username=n, password_hash="x", role_id=role.id) for n in ("sender", "receiver", "other"))
    db.add_all([sender, receiver, other])
    await db.flush()
    out = PeerUser(circle_owner_id=sender.id, remote_pubkey=far.far.public_key_hex(), remote_display_name="R",
                   transport_config={})
    back = PeerUser(circle_owner_id=receiver.id, remote_pubkey=far.near.public_key_hex(), remote_display_name="S",
                    transport_config={})
    db.add_all([out, back])
    await db.commit()
    path = tmp_path / "invoice.pdf"
    path.write_bytes(DATA)
    doc = await RAGService(db).create_document_record_safe(
        file_path=str(path), knowledge_base_id=None, filename="Invoice Muster.pdf", file_hash=SHA,
        owner_user_id_override=sender.id, circle_tier_override=0)
    doc.status, doc.created_at = "completed", T0
    doc.processed_at = doc.post_ingest_completed_at = T0 + timedelta(minutes=2)
    await db.commit()

    class W: ...
    w = W()
    w.db, w.far, w.doc_id, w.path = db, far, doc.id, path
    w.sender, w.receiver, w.other, w.peer, w.back = sender.id, receiver.id, other.id, out.id, back.id
    return w


async def _start(w, user=None, peer=None):
    doc = await w.db.get(Document, w.doc_id)
    return (await svc.start_transfer(w.db, doc, user or w.sender, peer or w.peer)).id


async def _step(w, tid):
    return await svc.advance(w.db, tid, w.far.client)


async def _remote(w):
    from models.database import Atom
    return (await w.db.execute(
        select(Document).join(Atom, Atom.atom_id == Document.atom_id).where(Atom.owner_user_id == w.receiver)
    )).scalars().all()


async def _finish_remote(w):
    (doc,) = await _remote(w)
    doc.status, doc.post_ingest_completed_at = "completed", T0
    await w.db.commit()


async def test_a_document_moves_and_leaves_only_after_the_far_side_is_done(world):
    w = world
    tid = await _start(w)
    assert await _step(w, tid) == "sent"
    (there,) = await _remote(w)
    assert (there.filename, there.file_hash, there.source, there.circle_tier) == (
        "Invoice Muster.pdf", SHA, "peer_transfer", 0)
    assert await _step(w, tid) == "sent"  # still being processed there
    assert await w.db.get(Document, w.doc_id) is not None and w.path.exists()
    await _finish_remote(w)
    assert await _step(w, tid) == "done"
    w.db.expire_all()
    assert await w.db.get(Document, w.doc_id) is None and not w.path.exists()
    assert len(await _remote(w)) == 1
    row = await w.db.get(DocumentTransfer, tid)
    assert (row.document_id, row.error) == (None, None)


async def test_the_graph_forgets_what_only_this_document_knew(world):
    w, db = world, world.db
    old, during = T0 - timedelta(days=9), T0 + timedelta(minutes=1)

    def ent(name, first, last):
        e = KGEntity(user_id=w.sender, name=name, entity_type="person", first_seen_at=first, last_seen_at=last)
        db.add(e)
        return e

    own, shared, _ = ent("Own Shop", during, during), ent("Shared", old, during), ent("Unrelated", during, during)
    kept = ent("Kept By Edge", during, during)
    await db.flush()
    db.add_all([
        KGRelation(user_id=w.sender, subject_id=own.id, predicate="billed", object_id=shared.id,
                   source_session_id=f"doc:{w.doc_id}"),
        KGRelation(user_id=w.sender, subject_id=kept.id, predicate="knows", object_id=shared.id,
                   source_session_id="chat"),
    ])
    db.add(EmailIngestLog(mailbox_id="m", message_id="<1@example.org>", attachment_sha256=SHA,
                          document_id=w.doc_id, subject="private"))
    db.add(EmailTriageItem(mailbox_id="m", message_key="k", attachment_sha256=SHA, verdict="invoice",
                           status="imported", subject="private", filename="f.pdf", document_id=w.doc_id))
    await db.commit()
    tid = await _start(w)
    await _step(w, tid)
    await _finish_remote(w)
    assert await _step(w, tid) == "done"
    names = set((await db.execute(select(KGEntity.name))).scalars())
    assert names == {"Shared", "Unrelated", "Kept By Edge"}
    assert (await db.execute(select(KGRelation.source_session_id))).scalars().all() == ["chat"]
    assert await db.scalar(select(func.count()).select_from(EmailIngestLog)) == 0
    db.expire_all()
    (item,) = (await db.execute(select(EmailTriageItem))).scalars().all()
    assert (item.subject, item.filename, item.document_id, item.attachment_sha256) == (None, None, None, SHA)


async def test_an_outage_loses_nothing(world):
    w = world
    tid = await _start(w)
    w.far.down = True
    assert await _step(w, tid) == "queued"
    assert (await w.db.get(DocumentTransfer, tid)).error == "unreachable"
    w.far.down = False
    assert await _step(w, tid) == "sent"
    w.far.down = True
    assert await _step(w, tid) == "sent"
    assert await w.db.get(Document, w.doc_id) is not None


async def test_a_receiver_that_failed_or_lost_it_leaves_the_original(world):
    w = world
    tid = await _start(w)
    await _step(w, tid)
    (there,) = await _remote(w)
    there.status = "failed"
    await w.db.commit()
    assert await _step(w, tid) == "failed"
    assert (await w.db.get(DocumentTransfer, tid)).error == "remote_processing"
    assert await w.db.get(Document, w.doc_id) is not None and w.path.exists()


async def test_receiving_is_off_by_default(world, monkeypatch):
    from utils.config import Settings
    assert Settings.model_fields["federation_document_receive_enabled"].default is False
    monkeypatch.setattr(svc.settings, "federation_document_receive_enabled", False)
    tid = await _start(world)
    assert await _step(world, tid) == "failed"
    assert (await world.db.get(DocumentTransfer, tid)).error == "not_accepting"
    assert await _remote(world) == []


async def test_a_revoked_pairing_ends_the_move(world):
    w = world
    tid = await _start(w)
    (await w.db.get(PeerUser, w.back)).revoked_at = T0
    await w.db.commit()
    assert await _step(w, tid) == "failed"
    assert (await w.db.get(DocumentTransfer, tid)).error == "refused"
    assert await _remote(w) == []


async def test_a_replayed_or_altered_request_files_nothing(world):
    w = world
    await _step(w, await _start(w))
    first = w.far.requests[0]
    header = first.headers[svc.HEADER]
    await w.db.delete((await _remote(w))[0])
    await w.db.commit()

    async def post(header, body=DATA):
        return (await w.far.client.post(
            "https://far.example/api/federation/peer/document", content=body, headers={svc.HEADER: header})).status_code

    assert await post(header) == 400  # replay
    env = svc.Envelope.model_validate_json(base64.b64decode(header))
    forged = env.model_copy(update={"filename": "other.pdf", "nonce": "f" * 32})
    assert await post(base64.b64encode(forged.model_dump_json().encode()).decode()) == 400
    assert await post("nonsense") == 400
    fresh = svc._envelope(svc.KIND_SEND, SHA, filename="a.pdf", size=len(DATA))
    fresh.signature = w.far.near.sign(svc._signed_bytes(fresh)).hex()
    assert await post(base64.b64encode(fresh.model_dump_json().encode()).decode(), b"%PDF-1.4 something else!!") == 400
    assert await _remote(w) == []


async def test_an_answer_signed_by_another_key_erases_nothing(world):
    w = world
    tid = await _start(w)
    await _step(w, tid)
    await _finish_remote(w)
    w.far.far = FederationIdentity(ed25519.Ed25519PrivateKey.generate())
    assert await _step(w, tid) == "failed"
    assert (await w.db.get(DocumentTransfer, tid)).error == "invalid_answer"
    assert await w.db.get(Document, w.doc_id) is not None


async def test_only_ones_own_pairing_and_only_once(world):
    w = world
    for user, peer in ((w.other, w.peer), (w.sender, w.back), (w.sender, 999)):
        with pytest.raises(svc.TransferError, match="unknown_peer"):
            await _start(w, user, peer)
    await _start(w)
    with pytest.raises(svc.TransferError, match="already_moving"):
        await _start(w)


async def test_paperless_is_emptied_before_anything_is_erased(world, monkeypatch):
    w = world
    doc = await w.db.get(Document, w.doc_id)
    doc.paperless_document_id, doc.paperless_state = 77, "done"
    await w.db.commit()
    monkeypatch.setattr(svc.settings, "paperless_api_url", "http://paperless.example")
    monkeypatch.setattr(svc.settings, "paperless_api_token", "t")
    calls, status = [], {"DELETE": 503, "POST": 200}

    def handler(request):
        calls.append((request.method, request.url.path, request.content))
        return httpx.Response(status[request.method])

    mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    real = svc._delete_from_paperless
    monkeypatch.setattr(svc, "_delete_from_paperless", lambda db, d: real(db, d, mock))
    tid = await _start(w)
    await _step(w, tid)
    await _finish_remote(w)
    assert await _step(w, tid) == "sent"  # Paperless down: keep all of it, try again
    assert await w.db.get(Document, w.doc_id) is not None
    status["DELETE"] = 204
    assert await _step(w, tid) == "done"
    assert calls[-2][:2] == ("DELETE", "/api/documents/77/") and calls[-1][1] == "/api/trash/"
    assert b"77" in calls[-1][2] and b"empty" in calls[-1][2]


async def test_migration_builds_what_the_model_declares(db_session):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect

    import models.database as models_db

    path = Path(models_db.__file__).parent.parent / "alembic/versions/pc20261229_document_transfers.py"
    spec = importlib.util.spec_from_file_location("mig", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    def run(conn):
        def shape():
            i = inspect(conn)
            return ({c["name"]: (str(c["type"]), c["nullable"]) for c in i.get_columns(mig.TABLE)},
                    {x["name"] for x in i.get_indexes(mig.TABLE)})
        want = shape()
        with Operations.context(MigrationContext.configure(conn)):
            mig.downgrade()
            assert mig.TABLE not in inspect(conn).get_table_names()
            mig.upgrade()
            mig.upgrade()
        assert shape() == want

    await (await db_session.connection()).run_sync(run)
