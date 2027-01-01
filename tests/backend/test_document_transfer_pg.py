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
    DocumentChunk,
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

    db.add(KGEntity(user_id=w.other, name="Somebody Elses", entity_type="person",
                    first_seen_at=during, last_seen_at=during))
    db.add(DocumentChunk(document_id=w.doc_id, content="Loose Name bought annual things. Somebody Elses", chunk_index=0))
    ent("Loose Name", during, during), ent("Ann", during, during)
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
    assert names == {"Shared", "Unrelated", "Kept By Edge", "Somebody Elses", "Ann"}
    assert (await db.execute(select(KGRelation.source_session_id))).scalars().all() == ["chat"]
    assert await db.scalar(select(func.count()).select_from(EmailIngestLog)) == 0
    db.expire_all()
    (item,) = (await db.execute(select(EmailTriageItem))).scalars().all()
    assert (item.subject, item.filename, item.document_id, item.attachment_sha256) == (None, None, None, SHA)


async def test_an_edge_another_source_stated_too_stays(world):
    w, db = world, world.db
    other = Document(filename="o.pdf", file_path="/o.pdf", status="completed")
    db.add(other)
    await db.flush()
    from models.database import Atom
    db.add(Atom(atom_id="a" * 36, atom_type="kb_document", source_table="documents", source_id=str(other.id),
                owner_user_id=w.sender, policy={"tier": 0}))
    await db.flush()
    other.atom_id = "a" * 36
    db.add(DocumentChunk(document_id=other.id, content="Old Shop ships from Old Town", chunk_index=0))
    e = {n: KGEntity(user_id=w.sender, name=n, entity_type="thing", first_seen_at=T0 - timedelta(days=9), last_seen_at=T0)
         for n in ("Old Shop", "Old Town", "Alone", "Twice", "Merged")}
    db.add_all(e.values())
    await db.flush()
    src = f"doc:{w.doc_id}"

    def edge(a, b, predicate="in", source=src, **more):
        db.add(KGRelation(user_id=w.sender, subject_id=e[a].id, object_id=e[b].id, predicate=predicate,
                          source_session_id=source, **more))

    edge("Old Shop", "Old Town")  # before other sources were recorded: another document names both
    edge("Alone", "Old Town")  # likewise, but nothing else names both
    edge("Twice", "Old Town", other_sources=True)
    edge("Old Shop", "Old Town", "only_here", other_sources=False)  # recorded: nobody else
    edge("Merged", "Old Town", other_sources=False)
    edge("Merged", "Old Town", source="chat", is_active=False)  # folded into the one above by a merge
    await db.commit()
    await svc._erase_graph(db, await db.get(Document, w.doc_id))
    await db.commit()
    left = (await db.execute(
        select(KGEntity.name, KGRelation.predicate, KGRelation.source_session_id)
        .join(KGEntity, KGEntity.id == KGRelation.subject_id).where(KGRelation.is_active)
    )).all()
    assert sorted((n, p) for n, p, _ in left) == [("Merged", "in"), ("Old Shop", "in"), ("Twice", "in")]
    assert {s for _, _, s in left} == {None}


async def test_a_second_source_of_an_edge_is_recorded(world):
    from services.knowledge_graph_service import KnowledgeGraphService
    w = world
    a, b = (KGEntity(user_id=w.sender, name=n, entity_type="thing") for n in ("A", "B"))
    w.db.add_all([a, b])
    await w.db.flush()
    kg = KnowledgeGraphService(w.db)
    for source, expected in (("doc:1", False), ("doc:1", False), ("doc:2", True), ("doc:1", True)):
        edge = await kg.save_relation(a.id, "knows", b.id, user_id=w.sender, source_session_id=source)
        assert (edge.source_session_id, edge.other_sources) == ("doc:1", expected)


@pytest.mark.parametrize("answer,complete", [
    ('{"entities": [], "relations": []}', True), ("{}", True), ("", False), ('{"entities": [{"na', False)])
async def test_an_unreadable_graph_answer_is_not_complete(world, monkeypatch, answer, complete):
    from unittest.mock import AsyncMock, MagicMock

    from services import post_ingest_chain as chain
    from services.knowledge_graph_service import KnowledgeGraphService
    kg = KnowledgeGraphService(world.db)
    client = MagicMock(chat=AsyncMock(return_value=MagicMock(message=MagicMock(content=answer))))
    monkeypatch.setattr(kg, "_get_chat_client", AsyncMock(return_value=client))
    parts = set()
    chain._incomplete.set(parts)
    await kg.extract_from_chunks(["Some text"], user_id=world.sender, source_ref="doc:1")
    assert parts == (set() if complete else {"knowledge_graph"})


async def test_a_reindexed_document_takes_only_what_it_linked(world):
    w, db = world, world.db
    doc = await db.get(Document, w.doc_id)
    doc.post_ingest_completed_at = T0 + timedelta(days=90)
    at = T0 + timedelta(days=30)
    db.add(DocumentChunk(document_id=w.doc_id, content="Loose Name and Own Shop", chunk_index=0))
    loose, own, town = (KGEntity(user_id=w.sender, name=n, entity_type="thing", first_seen_at=at, last_seen_at=at)
                        for n in ("Loose Name", "Own Shop", "Town"))
    db.add_all([loose, own, town])
    await db.flush()
    db.add(KGRelation(user_id=w.sender, subject_id=own.id, predicate="in", object_id=town.id,
                      source_session_id=f"doc:{w.doc_id}", other_sources=False))
    await db.commit()
    await svc._erase_graph(db, doc)
    assert (await db.execute(select(KGEntity.name))).scalars().all() == ["Loose Name"]


async def test_done_means_the_far_side_built_everything(world, monkeypatch):
    """The model server is down there: no erase; the chain runs again; then a clear reason."""
    from contextlib import asynccontextmanager

    from services import post_ingest_chain as chain
    w = world

    @asynccontextmanager
    async def _session():
        yield w.db

    monkeypatch.setattr("services.database.AsyncSessionLocal", _session)
    broken = [True]

    async def hooks(event, **kwargs):
        if broken[0]:
            chain.note_incomplete("facts")

    monkeypatch.setattr("utils.hooks.run_hooks", hooks)
    tid = await _start(w)
    await _step(w, tid)
    (there,) = await _remote(w)
    there.status, there.processed_at = "completed", T0
    await w.db.commit()
    for run in range(1, chain.MAX_INCOMPLETE_RUNS + 1):
        await chain.schedule(there.id, T0)
        await w.db.refresh(there)
        assert there.post_ingest_failures == run
        assert (there.post_ingest_completed_at is None) is (run < chain.MAX_INCOMPLETE_RUNS)
        assert await _step(w, tid) == ("sent" if run < chain.MAX_INCOMPLETE_RUNS else "failed")
    assert (await w.db.get(DocumentTransfer, tid)).error == "remote_incomplete"
    # Moved again: the far side takes it up again, and now it works.
    tid = await _start(w)
    assert await _step(w, tid) == "sent"
    await w.db.refresh(there)
    assert (there.post_ingest_failures, there.post_ingest_completed_at) == (None, None)
    broken[0] = False
    await chain.schedule(there.id, T0)
    await w.db.refresh(there)
    assert there.post_ingest_failures is None and there.post_ingest_completed_at is not None
    assert await _step(w, tid) == "done"


async def test_an_ordinary_document_is_marked_finished_as_before(world, monkeypatch):
    from contextlib import asynccontextmanager

    from services import post_ingest_chain as chain

    @asynccontextmanager
    async def _session():
        yield world.db

    monkeypatch.setattr("services.database.AsyncSessionLocal", _session)
    doc = await world.db.get(Document, world.doc_id)
    doc.post_ingest_completed_at = None
    await world.db.commit()
    assert await chain.mark_done(doc.id, doc.processed_at, incomplete=True)
    await world.db.refresh(doc)
    assert doc.post_ingest_completed_at is not None and doc.post_ingest_failures == 1


async def test_both_sides_moving_the_same_file_keeps_one(world):
    w = world
    there = await _start(w)
    await _step(w, there)
    await _finish_remote(w)
    (remote,) = await _remote(w)
    w.db.add(DocumentTransfer(document_id=remote.id, user_id=w.receiver, peer_user_id=w.back, sha256=SHA, status="queued"))
    await w.db.commit()
    assert await _step(w, there) == "failed"
    assert (await w.db.get(DocumentTransfer, there)).error == "remote_moving"
    assert await w.db.get(Document, w.doc_id) is not None


async def test_a_busy_or_full_receiver_is_asked_again(world, monkeypatch):
    from services import federation_rate_limits as limits
    from services import folder_ingest

    limits.reset_for_tests()
    w = world
    tid = await _start(w)
    monkeypatch.setattr(svc.settings, "federation_document_rate_per_minute", 1)
    real = folder_ingest._persist_bytes

    async def full(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(folder_ingest, "_persist_bytes", full)
    assert await _step(w, tid) == "queued"  # stored nothing, so nothing is promised
    monkeypatch.setattr(folder_ingest, "_persist_bytes", real)
    assert await _step(w, tid) == "queued"  # budget spent
    limits.reset_for_tests()
    assert await _step(w, tid) == "sent"
    limits.reset_for_tests()


async def test_a_moved_document_is_not_brought_back_by_the_watcher(world):
    from services.folder_ingest import MOVED_AWAY, IngestMeta, ingest_document
    w = world
    mailbox = User(username="mailbox", password_hash="x", role_id=(await w.db.get(User, w.sender)).role_id)
    w.db.add(mailbox)
    await w.db.flush()
    mailbox_id = mailbox.id
    (await w.db.get(Document, w.doc_id)).ingest_owner_id = mailbox_id  # the addressee rule gave it to the sender
    await w.db.commit()
    tid = await _start(w)
    await _step(w, tid)
    await _finish_remote(w)
    assert await _step(w, tid) == "done"

    async def push(owner, source):
        return await ingest_document(DATA, IngestMeta(filename="f.pdf"), db=w.db, kb_id=None, owner_user_id=owner,
                                     default_tier=0, source=source)

    for owner in (w.sender, mailbox_id):
        again = await push(owner, "email_ingest")
        assert (again.status.value, again.document_id, again.detail) == ("duplicate", None, MOVED_AWAY)
    assert (await push(w.other, "email_ingest")).status.value == "ingested"
    assert (await push(w.sender, "peer_transfer")).status.value != "failed"  # moved back


async def test_a_moved_document_is_not_split_again(world, monkeypatch):
    from services import pdf_splitter
    monkeypatch.setattr(pdf_splitter.settings, "pdf_split_enabled", True)
    seen = []

    async def _plan(db, doc_id):
        seen.append(doc_id)
        raise RuntimeError("asked")

    monkeypatch.setattr(pdf_splitter, "_load_stored_plan", _plan)
    doc = await world.db.get(Document, world.doc_id)
    with pytest.raises(RuntimeError):
        await pdf_splitter.maybe_split_at_ingest(world.db, doc.id)
    doc.source = "peer_transfer"
    await world.db.commit()
    assert await pdf_splitter.maybe_split_at_ingest(world.db, doc.id) is False
    assert seen == [doc.id]


async def test_a_stop_right_after_the_deletion_counts_as_done(world):
    w = world
    tid = await _start(w)
    await w.db.delete(await w.db.get(Document, w.doc_id))
    row = await w.db.get(DocumentTransfer, tid)
    row.status, row.error = "sent", svc._ERASING
    await w.db.commit()
    w.db.expire_all()
    assert await _step(w, tid) == "done"


async def test_waiting_moves_do_not_block_newer_ones(world, monkeypatch):
    from contextlib import asynccontextmanager
    w = world

    @asynccontextmanager
    async def _session():
        yield w.db

    monkeypatch.setattr("services.database.AsyncSessionLocal", _session)
    w.db.add_all([DocumentTransfer(user_id=w.sender, sha256=SHA, status="sent", updated_at=T0) for _ in range(25)])
    await w.db.commit()
    done = []

    async def _advance(db, tid):
        done.append(tid)
        raise RuntimeError("stuck")

    monkeypatch.setattr(svc, "advance", _advance)
    await svc.run_transfers()
    await svc.run_transfers()
    assert len(set(done)) == 25


async def test_a_paperless_copy_without_a_known_number_is_reported_as_kept(world):
    doc = await world.db.get(Document, world.doc_id)
    assert await svc._delete_from_paperless(world.db, doc) is True
    doc.paperless_state = "done"
    assert await svc._delete_from_paperless(world.db, doc) is False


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
    out = await w.db.get(PeerUser, w.peer)

    def signed(**change):
        env = svc._envelope(svc.KIND_SEND, SHA, out, filename="a.pdf", size=len(DATA)).model_copy(update=change)
        env.signature = w.far.near.sign(svc._signed_bytes(env)).hex()
        return base64.b64encode(env.model_dump_json().encode()).decode()

    assert await post(signed(), b"%PDF-1.4 something else!!") == 400
    # Properly signed, but meant for another instance the sender is paired with.
    assert await post(signed(recipient_pubkey="a" * 64)) == 400
    assert await _remote(w) == []


async def test_an_answer_signed_by_another_key_erases_nothing(world, monkeypatch):
    w = world
    tid = await _start(w)
    await _step(w, tid)
    await _finish_remote(w)
    real, stranger = svc._answer, FederationIdentity(ed25519.Ed25519PrivateKey.generate())

    def forged(env, status, detail=""):
        answer = real(env, status, detail)
        answer.signature = stranger.sign(svc._signed_bytes(answer)).hex()
        return answer

    monkeypatch.setattr(svc, "_answer", forged)
    assert await _step(w, tid) == "failed"
    assert (await w.db.get(DocumentTransfer, tid)).error == "invalid_answer"
    assert await w.db.get(Document, w.doc_id) is not None


async def test_a_peer_cannot_ask_about_content_it_did_not_deliver(world):
    w = world
    path = w.path.with_name("own.pdf")
    path.write_bytes(DATA)
    own = await RAGService(w.db).create_document_record_safe(
        file_path=str(path), knowledge_base_id=None, filename="own.pdf", file_hash=SHA,
        owner_user_id_override=w.receiver, circle_tier_override=0)
    own.status, own.post_ingest_completed_at = "completed", T0
    await w.db.commit()
    peer = await w.db.get(PeerUser, w.peer)
    answer = await svc._call(
        peer, "/api/federation/peer/document/status", svc._envelope(svc.KIND_STATUS, SHA, peer), b"", w.far.client)
    assert answer.status == "unknown"


async def test_the_owner_is_checked_again_before_sending(world):
    from models.database import Atom
    w = world
    doc = await w.db.get(Document, w.doc_id)
    with pytest.raises(svc.TransferError, match="not_owner"):
        await svc.start_transfer(w.db, doc, w.other, w.peer)
    tid = await _start(w)
    (await w.db.get(Atom, doc.atom_id)).owner_user_id = w.other
    await w.db.commit()
    assert await _step(w, tid) == "failed"
    assert w.far.requests == []


async def test_a_held_attachment_that_changed_hands_is_not_sent(world):
    w = world
    item = EmailTriageItem(mailbox_id="m", message_key="k", attachment_sha256=SHA, verdict="private", status="moving",
                           owner_user_id=w.sender, filename="f.pdf")
    w.db.add(item)
    await w.db.flush()
    await svc.queue_triage_item(w.db, item, w.sender, w.peer)
    item.owner_user_id = w.other
    await w.db.commit()
    tid = await w.db.scalar(select(DocumentTransfer.id))
    assert await _step(w, tid) == "failed"
    assert (await w.db.get(DocumentTransfer, tid)).error == "not_owner"
    assert w.far.requests == []


async def test_a_file_never_goes_out_unencrypted(world, monkeypatch):
    async def _plain(peer):
        return "http://far.example"

    monkeypatch.setattr("services.federation_query_asker._usable_endpoint", _plain)
    tid = await _start(world)
    assert await _step(world, tid) == "failed"
    assert world.far.requests == []


@pytest.mark.parametrize("pin_matches", [True, False])
async def test_the_pin_is_checked_on_the_connection_that_carries_the_file(world, tmp_path, monkeypatch, pin_matches):
    import asyncio
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "far.example")])
    now = datetime.now()
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - timedelta(days=2)).not_valid_after(now + timedelta(days=2))
            .sign(key, hashes.SHA256()))
    pem = tmp_path / "c.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(pem)
    got = []

    async def serve(reader, writer):
        got.append(await reader.read(65536))
        if got[-1]:
            writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=ctx)

    async def _endpoint(peer):
        return f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    monkeypatch.setattr("services.federation_query_asker._usable_endpoint", _endpoint)
    w = world
    peer = await w.db.get(PeerUser, w.peer)
    pin = cert.fingerprint(hashes.SHA256()).hex(":").upper() if pin_matches else "ab" * 32
    peer.transport_config = {"tls_fingerprint": pin}
    env = svc._envelope(svc.KIND_SEND, SHA, peer, filename="a.pdf", size=len(DATA))
    outcome = await svc._call(peer, "/x", env, DATA, None)
    await asyncio.sleep(0.05)
    server.close()
    assert outcome == ("refused" if pin_matches else "certificate_changed")
    assert any(got) is pin_matches


async def test_only_ones_own_pairing_and_only_once(world):
    w = world
    for user, peer in ((w.sender, w.back), (w.sender, 999)):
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
    calls, status, added = [], {"GET": 200, "DELETE": 503, "POST": 200}, ["2026-01-05T11:01:00+01:00"]

    def handler(request):
        calls.append((request.method, request.url.path, request.content))
        return httpx.Response(status[request.method], json={"added": added[0]})

    mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    real = svc._delete_from_paperless
    monkeypatch.setattr(svc, "_delete_from_paperless", lambda db, d: real(db, d, mock))
    tid = await _start(w)
    await _step(w, tid)
    await _finish_remote(w)
    assert await _step(w, tid) == "sent"  # Paperless down: keep all of it, try again
    assert await w.db.get(Document, w.doc_id) is not None
    # In Paperless before this document existed here: somebody else's entry.
    added[0] = "2026-01-05T10:59:00+01:00"
    calls.clear()
    assert await real(w.db, await w.db.get(Document, w.doc_id), mock) is False
    assert [c[0] for c in calls] == ["GET"]
    added[0], status["DELETE"] = "2026-01-05T11:01:00+01:00", 204
    assert await _step(w, tid) == "done"
    assert calls[-2][:2] == ("DELETE", "/api/documents/77/") and calls[-1][1] == "/api/trash/"
    assert b"77" in calls[-1][2] and b"empty" in calls[-1][2]


@pytest.mark.parametrize("arrives", [True, False])
async def test_a_held_mail_attachment_moves_without_being_filed(world, monkeypatch, tmp_path, arrives):
    from services import email_triage as triage

    w = world
    await w.db.delete(await w.db.get(Document, w.doc_id))
    item = EmailTriageItem(mailbox_id="m", message_key="k", attachment_sha256=SHA, verdict="private", status="pending",
                           owner_user_id=w.sender, subject="private", filename="f.pdf")
    w.db.add(item)
    await w.db.commit()
    staged = triage.staged_path(item)
    triage._write_staged(staged, DATA)
    item_id = item.id
    monkeypatch.setattr(svc.settings, "auth_enabled", False)
    sender, stranger = await w.db.get(User, w.sender), await w.db.get(User, w.other)
    assert await triage.move(w.db, item_id, stranger, w.peer) == "not_found"
    # Sees the item like an admin does and has a pairing, but it is not theirs to send.
    assert await triage.move(w.db, item_id, await w.db.get(User, w.receiver), w.back) == "not_found"
    assert await triage.move(w.db, item_id, sender, w.peer) == "ok"
    assert await triage.move(w.db, item_id, sender, w.peer) == "already_resolved"
    # The mail list shows how far it got, so a move says which attachment it is about.
    from api.routes.knowledge import list_transfers

    (shown,) = await list_transfers(user=sender, db=w.db)
    assert (shown.triage_item_id, shown.document_id, shown.status) == (item_id, None, "queued")
    assert shown.updated_at
    tid = await w.db.scalar(select(DocumentTransfer.id))
    assert await _step(w, tid) == "sent"
    (there,) = await _remote(w)
    assert there.filename == "f.pdf"
    if arrives:
        await _finish_remote(w)
        assert await _step(w, tid) == "done"
    else:
        there.status = "failed"
        await w.db.commit()
        assert await _step(w, tid) == "failed"
    w.db.expire_all()
    item = await w.db.get(EmailTriageItem, item_id)
    assert staged.exists() is not arrives
    assert (item.status, item.subject) == (("moved", None) if arrives else ("pending", "private"))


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
                    {x["name"] for x in i.get_indexes(mig.TABLE)},
                    [c["name"] for t, n, _ in mig.COLUMNS for c in i.get_columns(t) if c["name"] == n])
        want = shape()
        with Operations.context(MigrationContext.configure(conn)):
            mig.downgrade()
            assert mig.TABLE not in inspect(conn).get_table_names()
            mig.upgrade()
            mig.upgrade()
        assert shape() == want

    await (await db_session.connection()).run_sync(run)
