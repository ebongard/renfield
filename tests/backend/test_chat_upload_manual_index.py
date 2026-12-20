"""#1829 — the manual ``POST /api/chat/upload/{id}/index`` files through the
document worker, the same seam as the auto-index path.

Before, the route ran ``rag.ingest_document`` inline: Docling and the
embeddings in the API pod on the request's session, ``create_document_record``
without the race handling (a duplicate was a 500), no PDF split, no filing
intent, no actor for the worker. Now it creates the pending Document row with
``create_document_record_safe``, links the upload, enqueues the job and
returns ``status="queued"``; a file already in the KB yields
``status="duplicate"``.

Real Postgres, the real ``RAGService`` record creation (atom owner + tier are
part of what is under test). Stubbed: the worker heartbeat, the Redis queue
and the background poll task.
"""
from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from models.database import Atom, ChatUpload, Conversation, Document, KnowledgeBase, Role, User
from services.auth_service import get_optional_user
from services.rag_service import DuplicateDocumentError

pytestmark = [pytest.mark.backend, pytest.mark.database]


async def _user(db, name: str) -> User:
    role = Role(name=f"role-{name}", permissions=["kb.shared", "chat.own", "rag.use"], is_system=False)
    db.add(role)
    await db.flush()
    user = User(username=name, password_hash="x", role_id=role.id)
    db.add(user)
    await db.commit()
    await db.refresh(user, attribute_names=["role"])
    return user


@pytest.fixture
def auth_on(monkeypatch):
    from utils.config import settings
    monkeypatch.setattr(settings, "auth_enabled", True)


@pytest.fixture(autouse=True)
def _clear_user_override():
    yield
    from main import app
    app.dependency_overrides.pop(get_optional_user, None)


def _as(user: User | None):
    from main import app
    app.dependency_overrides[get_optional_user] = lambda: user


@pytest.fixture
def tmp_file():
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(b"%PDF-1.4 manual index")
        path = f.name
    yield path
    Path(path).unlink(missing_ok=True)


@pytest.fixture
async def owner(db_session):
    return await _user(db_session, "index-owner")


async def _kb(db, owner: User, *, tier: int = 2) -> KnowledgeBase:
    kb = KnowledgeBase(name="Manual KB", owner_id=owner.id, default_circle_tier=tier)
    db.add(kb)
    await db.commit()
    await db.refresh(kb)
    return kb


async def _upload(db, owner: User, path: str, file_hash: str = "manual-hash") -> ChatUpload:
    db.add(Conversation(session_id="s-manual", user_id=owner.id))
    upload = ChatUpload(
        session_id="s-manual", filename="letter.pdf", file_type="pdf", file_size=21,
        file_hash=file_hash, status="completed", file_path=path,
        uploaded_by_user_id=owner.id,
    )
    db.add(upload)
    await db.commit()
    await db.refresh(upload)
    return upload


@contextlib.contextmanager
def _worker(*, alive: bool = True, **extra):
    """The worker side of the seam: heartbeat, queue, background poll — plus
    a tripwire on the inline Docling path that must never run again."""
    stubs = {
        "enqueue": AsyncMock(return_value="1-0"),
        "track": AsyncMock(),
        "ingest": AsyncMock(side_effect=AssertionError("inline ingest in the API pod")),
    }
    patches = {
        "api.routes.knowledge._worker_is_alive": AsyncMock(return_value=alive),
        "services.redis_client.get_redis": MagicMock(return_value=MagicMock()),
        "services.task_queue.DocumentTaskQueue.enqueue": stubs["enqueue"],
        "api.routes.chat_upload._track_kb_index": stubs["track"],
        "services.rag_service.RAGService.ingest_document": stubs["ingest"],
        **extra,
    }
    with contextlib.ExitStack() as stack:
        for target, value in patches.items():
            stack.enter_context(patch(target, new=value))
        yield stubs


async def _index(client, upload_id: int, kb_id: int):
    return await client.post(
        f"/api/chat/upload/{upload_id}/index", json={"knowledge_base_id": kb_id},
    )


async def test_manual_index_queues_for_the_worker_and_never_ingests_inline(
    async_client: AsyncClient, db_session, owner, auth_on, tmp_file,
):
    kb = await _kb(db_session, owner, tier=2)
    upload = await _upload(db_session, owner, tmp_file)

    _as(owner)
    with _worker() as stubs:
        resp = await _index(async_client, upload.id, kb.id)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    assert body["status"] == "queued"
    assert body["knowledge_base_id"] == kb.id
    assert body["chunk_count"] is None
    stubs["ingest"].assert_not_awaited()

    doc = (await db_session.execute(
        select(Document).where(Document.id == body["document_id"])
    )).scalar_one()
    assert doc.status == "pending"
    assert doc.knowledge_base_id == kb.id
    assert doc.file_hash == "manual-hash"
    # Owner and tier are server-side: the KB's owner, the KB's default tier.
    assert doc.circle_tier == 2
    atom = (await db_session.execute(select(Atom).where(Atom.atom_id == doc.atom_id))).scalar_one()
    assert atom.owner_user_id == owner.id

    # The upload is linked before the worker runs.
    await db_session.refresh(upload)
    assert upload.document_id == doc.id
    assert upload.knowledge_base_id == kb.id

    # One job; the actor is the authenticated caller, never a request field.
    stubs["enqueue"].assert_awaited_once()
    job = stubs["enqueue"].await_args.args[0]
    assert job["document_id"] == doc.id
    assert job["user_id"] == owner.id

    # The worker's outcome reaches the chat through the background tracker.
    stubs["track"].assert_awaited_once()
    assert stubs["track"].await_args.args == (upload.id, doc.id, kb.id, "letter.pdf", "s-manual")


async def test_file_already_in_the_kb_is_a_clean_duplicate(
    async_client: AsyncClient, db_session, owner, auth_on, tmp_file,
):
    kb = await _kb(db_session, owner)
    existing = Document(
        filename="letter.pdf", file_path="/tmp/earlier.pdf", file_hash="manual-hash",
        knowledge_base_id=kb.id, status="completed", chunk_count=7,
    )
    db_session.add(existing)
    await db_session.commit()
    await db_session.refresh(existing)
    upload = await _upload(db_session, owner, tmp_file)

    _as(owner)
    with _worker() as stubs:
        resp = await _index(async_client, upload.id, kb.id)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "duplicate"
    assert body["document_id"] == existing.id
    assert body["chunk_count"] == 7
    stubs["enqueue"].assert_not_awaited()
    await db_session.refresh(upload)
    assert upload.document_id == existing.id
    count = len((await db_session.execute(
        select(Document.id).where(Document.knowledge_base_id == kb.id)
    )).all())
    assert count == 1


async def test_concurrent_duplicate_insert_is_a_clean_duplicate(
    async_client: AsyncClient, db_session, owner, auth_on, tmp_file,
):
    """The pre-check missed it (a concurrent filing won the INSERT race):
    ``create_document_record_safe`` raises ``DuplicateDocumentError`` with
    the winner — the response links to it, no 500."""
    kb = await _kb(db_session, owner)
    upload = await _upload(db_session, owner, tmp_file)
    winner = Document(
        filename="letter.pdf", file_path="/tmp/winner.pdf", file_hash="other-hash",
        knowledge_base_id=kb.id, status="processing",
    )
    db_session.add(winner)
    await db_session.commit()
    await db_session.refresh(winner)

    _as(owner)
    raced = AsyncMock(side_effect=DuplicateDocumentError(winner))
    with _worker(**{"services.rag_service.RAGService.create_document_record_safe": raced}) as stubs:
        resp = await _index(async_client, upload.id, kb.id)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "duplicate"
    assert resp.json()["document_id"] == winner.id
    raced.assert_awaited_once()
    stubs["enqueue"].assert_not_awaited()


async def test_worker_down_is_503_and_files_nothing(
    async_client: AsyncClient, db_session, owner, auth_on, tmp_file,
):
    kb = await _kb(db_session, owner)
    upload = await _upload(db_session, owner, tmp_file)

    _as(owner)
    with _worker(alive=False) as stubs:
        resp = await _index(async_client, upload.id, kb.id)

    assert resp.status_code == 503, resp.text
    stubs["enqueue"].assert_not_awaited()
    stubs["ingest"].assert_not_awaited()
    await db_session.refresh(upload)
    assert upload.document_id is None
    docs = (await db_session.execute(
        select(Document.id).where(Document.knowledge_base_id == kb.id)
    )).all()
    assert docs == []


async def test_track_kb_index_pushes_processing_then_ready(db_session, async_engine, owner):
    """The background tracker of the manual route sends the same chat pushes
    as the auto-index path: processing, then the worker's outcome."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from api.routes.chat_upload import _track_kb_index

    kb = await _kb(db_session, owner)
    doc = Document(
        filename="done.pdf", file_path="/tmp/done.pdf", file_hash="done",
        knowledge_base_id=kb.id, status="completed", chunk_count=3,
    )
    db_session.add(doc)
    await db_session.flush()
    upload = ChatUpload(
        session_id="s-track", filename="done.pdf", file_type="pdf", status="completed",
        document_id=doc.id, knowledge_base_id=kb.id,
    )
    db_session.add(upload)
    await db_session.commit()

    pushes: list[dict] = []

    async def _notify(session_id, payload):
        pushes.append({"session": session_id, **payload})

    sessions = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    with patch("api.routes.chat_upload.AsyncSessionLocal", new=sessions), \
            patch("api.websocket.shared.notify_session", new=_notify):
        await _track_kb_index(upload.id, doc.id, kb.id, "done.pdf", "s-track")

    assert [p["type"] for p in pushes] == ["document_processing", "document_ready"]
    assert pushes[-1]["chunk_count"] == 3
    assert pushes[-1]["document_id"] == doc.id


async def test_track_kb_index_turns_a_worker_failure_into_document_error(
    db_session, async_engine, owner,
):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from api.routes.chat_upload import _track_kb_index

    kb = await _kb(db_session, owner)
    doc = Document(
        filename="bad.pdf", file_path="/tmp/bad.pdf", file_hash="bad",
        knowledge_base_id=kb.id, status="failed", error_message="Worker gave up",
    )
    db_session.add(doc)
    await db_session.flush()
    upload = ChatUpload(
        session_id="s-track-bad", filename="bad.pdf", file_type="pdf", status="completed",
        document_id=doc.id, knowledge_base_id=kb.id,
    )
    db_session.add(upload)
    await db_session.commit()

    pushes: list[dict] = []

    async def _notify(session_id, payload):
        pushes.append(payload)

    sessions = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    with patch("api.routes.chat_upload.AsyncSessionLocal", new=sessions), \
            patch("api.websocket.shared.notify_session", new=_notify):
        await _track_kb_index(upload.id, doc.id, kb.id, "bad.pdf", "s-track-bad")

    assert pushes[-1]["type"] == "document_error"
    assert "Worker gave up" in pushes[-1]["error"]


async def test_other_integrity_error_is_an_opaque_500(
    async_client: AsyncClient, db_session, owner, auth_on, tmp_file,
):
    """Not the hash race (FK / NOT NULL): a 500 without the failed statement
    or its parameters in the body."""
    from sqlalchemy.exc import IntegrityError

    kb = await _kb(db_session, owner)
    upload = await _upload(db_session, owner, tmp_file)

    _as(owner)
    broken = AsyncMock(side_effect=IntegrityError(
        "INSERT INTO documents zz-statement-zz", {"filename": "zz-param-zz"}, Exception("fk violation"),
    ))
    with _worker(**{"services.rag_service.RAGService.create_document_record_safe": broken}) as stubs:
        resp = await _index(async_client, upload.id, kb.id)

    assert resp.status_code == 500
    assert resp.json()["detail"] == "Database integrity error"
    assert "zz-" not in resp.text
    stubs["enqueue"].assert_not_awaited()


async def test_duplicate_without_a_winner_files_nothing(db_session, owner, tmp_file):
    """The race winner could not be re-read: the seam re-raises rather than
    link the upload to nothing; no job is queued."""
    from api.routes.chat_upload import _file_upload_into_kb

    kb = await _kb(db_session, owner)
    upload = await _upload(db_session, owner, tmp_file)

    lost = AsyncMock(side_effect=DuplicateDocumentError(None))
    with _worker(**{"services.rag_service.RAGService.create_document_record_safe": lost}) as stubs:
        with pytest.raises(DuplicateDocumentError):
            await _file_upload_into_kb(
                db_session, upload_id=upload.id, kb_id=kb.id, file_path=tmp_file,
                filename="letter.pdf", file_hash="manual-hash", actor_user_id=owner.id,
            )
    stubs["enqueue"].assert_not_awaited()
    await db_session.refresh(upload)
    assert upload.document_id is None


async def _seed_doc(db, kb: KnowledgeBase, *, status: str, error: str | None = None) -> Document:
    doc = Document(
        filename="letter.pdf", file_path="/tmp/earlier-gone.pdf", file_hash="manual-hash",
        knowledge_base_id=kb.id, status=status, error_message=error,
    )
    db.add(doc)
    await db.commit()
    await db.refresh(doc)
    return doc


async def test_failed_copy_in_the_kb_is_requeued(
    async_client: AsyncClient, db_session, owner, auth_on, tmp_file,
):
    """The KB holds the same file, but the worker left it failed: linking to
    it would end in a document_error with no way to retry. The row is
    re-pointed at this upload's file, reset to pending and enqueued again."""
    kb = await _kb(db_session, owner)
    failed = await _seed_doc(db_session, kb, status="failed", error="Docling gave up")
    upload = await _upload(db_session, owner, tmp_file)

    _as(owner)
    with _worker() as stubs:
        resp = await _index(async_client, upload.id, kb.id)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "requeued"
    assert body["document_id"] == failed.id
    assert body["chunk_count"] is None
    await db_session.refresh(failed)
    assert failed.status == "pending"
    assert failed.error_message is None
    assert failed.file_path == tmp_file
    stubs["enqueue"].assert_awaited_once()
    job = stubs["enqueue"].await_args.args[0]
    assert job["document_id"] == failed.id
    assert job["user_id"] == owner.id
    stubs["ingest"].assert_not_awaited()
    await db_session.refresh(upload)
    assert upload.document_id == failed.id
    stubs["track"].assert_awaited_once()


@pytest.mark.parametrize("in_flight", ["pending", "processing"])
async def test_in_flight_copy_in_the_kb_stays_a_duplicate(
    async_client: AsyncClient, db_session, owner, auth_on, tmp_file, in_flight,
):
    """Negative control for the retry: a copy the worker is still on is only
    linked and tracked — no second job, file and state untouched."""
    kb = await _kb(db_session, owner)
    doc = await _seed_doc(db_session, kb, status=in_flight)
    upload = await _upload(db_session, owner, tmp_file)

    _as(owner)
    with _worker() as stubs:
        resp = await _index(async_client, upload.id, kb.id)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "duplicate"
    assert resp.json()["document_id"] == doc.id
    stubs["enqueue"].assert_not_awaited()
    stubs["track"].assert_awaited_once()
    await db_session.refresh(doc)
    assert doc.status == in_flight
    assert doc.file_path == "/tmp/earlier-gone.pdf"


async def test_failed_copy_with_the_worker_down_stays_failed(
    async_client: AsyncClient, db_session, owner, auth_on, tmp_file,
):
    """The retry goes through the same heartbeat gate: no worker, no reset."""
    kb = await _kb(db_session, owner)
    failed = await _seed_doc(db_session, kb, status="failed", error="Docling gave up")
    upload = await _upload(db_session, owner, tmp_file)

    _as(owner)
    with _worker(alive=False) as stubs:
        resp = await _index(async_client, upload.id, kb.id)

    assert resp.status_code == 503
    stubs["enqueue"].assert_not_awaited()
    await db_session.refresh(failed)
    assert failed.status == "failed"
