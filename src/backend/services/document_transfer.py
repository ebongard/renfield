"""Move a document to a paired Renfield instance.

The sender hands over the FILE; the receiver builds chunks, facts and graph from
it with its own pipeline. Copying derived rows would duplicate or mislink the
people and companies the receiver already knows. Only once the receiver has
signed that all of it is built does the sender erase its side completely.

    queued --send--> sent --poll "done"--> (erase) --> done
       \\--------------- refused / failed ----------> failed   (nothing erased)

An unreachable receiver leaves the row where it is; the next run tries again.
The envelope travels in a header, so signature, pairing, replay and size are
checked before one byte of the file is read.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    DOC_SPLIT_OWNED_STATUSES,
    DOC_STATUS_COMPLETED,
    DOC_STATUS_FAILED,
    EMAIL_TRIAGE_MOVED,
    EMAIL_TRIAGE_PENDING,
    PAPERLESS_STATE_DONE,
    PAPERLESS_STATE_FAILED,
    PEER_TRANSFER_SOURCE,
    TRANSFER_DONE,
    TRANSFER_FAILED,
    TRANSFER_QUEUED,
    TRANSFER_RECEIVED,
    TRANSFER_SENT,
    Atom,
    Conversation,
    Document,
    DocumentChunk,
    DocumentTransfer,
    EmailIngestLog,
    EmailTriageItem,
    KGEntity,
    KGEntityContactPoint,
    KGRelation,
    Message,
    PaperlessAuditResult,
    PaperlessUploadTracking,
    PeerUser,
)
from services.federation_identity import FederationIdentity, canonical_bytes, get_federation_identity
from utils.config import settings
from utils.log_safety import error_text_without_content

HEADER = "X-Renfield-Document"
SOURCE = PEER_TRANSFER_SOURCE
#: On a sent row: the far side is done, this side is being deleted.
_ERASING = "erasing"
KIND_SEND, KIND_STATUS, KIND_ANSWER = (
    "renfield.document.v1", "renfield.document-status.v1", "renfield.document-answer.v1",
)
#: What the receiver answers. ``unknown``: it does not hold this content.
PROCESSING, DONE, FAILED, UNKNOWN = "processing", "done", "failed", "unknown"
_ANSWERS = (PROCESSING, DONE, FAILED, UNKNOWN)

_HEADER_MAX = 8192
_ANSWER_MAX = 4096
_SEND_TIMEOUT_S = 120.0


class TransferBusy(Exception):
    """Nothing wrong with the request; the sender tries again."""


class TransferRefused(Exception):
    """The receiver turns the envelope down; the route answers uniformly."""


class TransferError(Exception):
    """The user's request cannot be started; ``args[0]`` is a reason code."""


class Envelope(BaseModel):
    kind: str
    version: int = 1
    sender_pubkey: str = Field(..., min_length=64, max_length=64)
    recipient_pubkey: str = Field(..., min_length=64, max_length=64)
    nonce: str = Field(..., min_length=16, max_length=64)
    timestamp: int
    sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    filename: str = Field(default="", max_length=255)
    size: int = Field(default=0, ge=0)
    signature: str = Field(default="", max_length=128)


class Answer(BaseModel):
    kind: str = KIND_ANSWER
    status: str
    detail: str = Field(default="", max_length=64)
    sha256: str
    nonce: str
    responder_pubkey: str
    signature: str = ""


def _signed_bytes(model: BaseModel) -> bytes:
    return canonical_bytes(model.model_dump(exclude={"signature"}))


def _verify(pubkey_hex: str, signature_hex: str, message: bytes) -> bool:
    try:
        return FederationIdentity.verify(bytes.fromhex(pubkey_hex), bytes.fromhex(signature_hex), message)
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Receiver
# ---------------------------------------------------------------------------


async def _admit(db: AsyncSession, header: str | None, kind: str) -> tuple[Envelope, PeerUser]:
    """Every check that needs no body. Nothing is stored for an unpaired key."""
    from services.federation_query_responder import (
        NONCE_WINDOW_SECONDS,
        FederationQueryError,
        FederationQueryResponder,
        _admit_paired_envelope,
    )
    from services.federation_rate_limits import acquire_document_token

    async def token(key: str) -> bool:
        if not await acquire_document_token(key):
            raise TransferBusy
        return True

    if not header or len(header) > _HEADER_MAX:
        raise TransferRefused("envelope missing or too large")
    try:
        env = Envelope.model_validate_json(base64.b64decode(header, validate=True))
    except ValueError as exc:
        raise TransferRefused(f"malformed envelope ({type(exc).__name__})") from None
    if env.kind != kind or not _verify(env.sender_pubkey, env.signature, _signed_bytes(env)):
        raise TransferRefused("wrong kind or signature")
    if env.recipient_pubkey != get_federation_identity().public_key_hex():
        raise TransferRefused("addressed to another instance")
    now = time.time()
    if abs(now - env.timestamp) > NONCE_WINDOW_SECONDS:
        raise TransferRefused("timestamp outside the window")
    try:
        peer = await FederationQueryResponder(db)._lookup_peer(env.sender_pubkey)
        await _admit_paired_envelope(
            asker_pubkey=env.sender_pubkey, nonce=env.nonce, now=now,
            acquire_token=token,
            replay_error="nonce already seen", rate_error="rate limit exceeded",
        )
    except FederationQueryError as exc:
        raise TransferRefused(str(exc)) from exc
    return env, peer


def _answer(env: Envelope, status: str, detail: str = "") -> Answer:
    identity = get_federation_identity()
    answer = Answer(
        status=status, detail=detail, sha256=env.sha256, nonce=env.nonce,
        responder_pubkey=identity.public_key_hex(),
    )
    answer.signature = identity.sign(_signed_bytes(answer)).hex()
    return answer


async def receive_document(
    db: AsyncSession, header: str | None, read_body: Callable[[int], Awaitable[bytes | None]],
) -> Answer:
    """File a peer's document into the inbox of the user who paired with it."""
    from services.folder_ingest import IngestMeta, IngestStatus, ingest_document
    from services.ingest_common import get_or_create_owned_kb

    env, peer = await _admit(db, header, KIND_SEND)
    if not 0 < env.size <= settings.max_file_size_mb * 1024 * 1024:
        return _answer(env, FAILED, "size")
    owner_id = peer.circle_owner_id
    data = await read_body(env.size)
    if data is None or len(data) != env.size or hashlib.sha256(data).hexdigest() != env.sha256:
        raise TransferRefused("body does not match the envelope")

    kb = await get_or_create_owned_kb(
        db, settings.federation_document_kb_name, owner_id,
        description="Documents moved here from connected instances",
    )
    result = await ingest_document(
        data, IngestMeta(filename=Path(env.filename).name, sha256=env.sha256),
        db=db, kb_id=kb.id, owner_user_id=owner_id, default_tier=0,
        file_to_paperless=settings.federation_document_to_paperless, source=SOURCE,
    )
    if result.status is IngestStatus.FAILED:
        return _answer(env, FAILED, result.detail or "")
    if result.document_id is None:
        raise TransferBusy  # not stored (disk full, ...): the sender tries again
    if result.status is IngestStatus.DUPLICATE:
        # Here already, but its last run could not build everything: once more.
        await db.execute(
            update(Document).where(Document.id == result.document_id, Document.post_ingest_failures.is_not(None))
            .values(post_ingest_failures=None, post_ingest_completed_at=None)
        )
    # The record that THIS peer delivered it: the status route answers from here.
    peer_id = peer.id
    receipt = await _receipt(db, peer_id, env.sha256)
    if receipt is None:
        receipt = DocumentTransfer(user_id=owner_id, peer_user_id=peer_id, sha256=env.sha256, status=TRANSFER_RECEIVED)
        db.add(receipt)
    receipt.document_id = result.document_id
    await db.commit()
    return _answer(env, PROCESSING)


async def _receipt(db: AsyncSession, peer_id: int, sha256: str) -> DocumentTransfer | None:
    return (
        await db.execute(
            select(DocumentTransfer).where(
                DocumentTransfer.peer_user_id == peer_id, DocumentTransfer.sha256 == sha256,
                DocumentTransfer.status == TRANSFER_RECEIVED,
            ).limit(1)
        )
    ).scalar_one_or_none()


async def document_status(db: AsyncSession, header: str | None) -> Answer:
    """How far this instance is with a document the asking peer delivered. Content
    it did not deliver is ``unknown``, whether or not it exists here."""
    env, peer = await _admit(db, header, KIND_STATUS)
    receipt = await _receipt(db, peer.id, env.sha256)
    doc = await db.get(Document, receipt.document_id) if receipt and receipt.document_id else None
    if doc is None:
        return _answer(env, UNKNOWN)
    if doc.status == DOC_STATUS_FAILED:
        return _answer(env, FAILED, "processing")
    if await db.scalar(
        select(DocumentTransfer.id).where(
            DocumentTransfer.document_id == doc.id, DocumentTransfer.status.in_((TRANSFER_QUEUED, TRANSFER_SENT)),
        ).limit(1)
    ):
        # On its way out of here: if both sides said "done", both would delete.
        return _answer(env, FAILED, "moving")
    if doc.status != DOC_STATUS_COMPLETED or doc.post_ingest_completed_at is None:
        return _answer(env, PROCESSING)
    if doc.post_ingest_failures:
        return _answer(env, FAILED, "incomplete")
    if doc.paperless_state in (None, PAPERLESS_STATE_DONE):
        return _answer(env, DONE)
    if doc.paperless_state == PAPERLESS_STATE_FAILED:
        return _answer(env, FAILED, "paperless")
    return _answer(env, PROCESSING)


# ---------------------------------------------------------------------------
# Sender
# ---------------------------------------------------------------------------


async def own_peer_ids(db: AsyncSession, user_id: int | None) -> list[int]:
    if user_id is None:
        return []
    return list((
        await db.execute(
            select(PeerUser.id).where(PeerUser.circle_owner_id == user_id, PeerUser.revoked_at.is_(None))
        )
    ).scalars())


async def queue_triage_item(db: AsyncSession, item: EmailTriageItem, user_id: int, peer_id: int) -> None:
    """Move a held mail attachment that was never filed here. Commits."""
    db.add(DocumentTransfer(
        triage_item_id=item.id, user_id=user_id, peer_user_id=peer_id,
        sha256=item.attachment_sha256, status=TRANSFER_QUEUED,
    ))
    await db.commit()


async def _owner_of(db: AsyncSession, doc: Document) -> int | None:
    if not doc.atom_id:
        return None
    return await db.scalar(select(Atom.owner_user_id).where(Atom.atom_id == doc.atom_id))


async def start_transfer(db: AsyncSession, doc: Document, user_id: int, peer_id: int) -> DocumentTransfer:
    """Queue the move. The caller has checked the user's read and delete rights on
    ``doc``; giving it away to another instance is its owner's alone."""
    if await _owner_of(db, doc) != user_id:
        raise TransferError("not_owner")
    peer = await db.get(PeerUser, peer_id)
    # Only one's own pairing: it decides whose inbox the document lands in.
    if peer is None or peer.revoked_at is not None or peer.circle_owner_id != user_id:
        raise TransferError("unknown_peer")
    if (
        doc.status != DOC_STATUS_COMPLETED
        or doc.status in DOC_SPLIT_OWNED_STATUSES
        or doc.post_ingest_completed_at is None
        or doc.paperless_state not in (None, PAPERLESS_STATE_DONE)
    ):
        raise TransferError("busy")
    if not doc.file_hash or not doc.file_path or not Path(doc.file_path).is_file():
        raise TransferError("no_file")
    # Serialises two clicks on the same document.
    await db.execute(select(Document.id).where(Document.id == doc.id).with_for_update())
    running = (
        await db.execute(
            select(DocumentTransfer.id).where(
                DocumentTransfer.document_id == doc.id,
                DocumentTransfer.status.in_((TRANSFER_QUEUED, TRANSFER_SENT)),
            )
        )
    ).first()
    if running:
        await db.rollback()
        raise TransferError("already_moving")
    row = DocumentTransfer(
        document_id=doc.id, user_id=user_id, ingest_owner_id=doc.ingest_owner_id, peer_user_id=peer.id,
        sha256=doc.file_hash, status=TRANSFER_QUEUED,
    )
    db.add(row)
    await db.commit()
    return row


class CertificateChanged(Exception):
    pass


def _pin_check(pinned: str) -> Callable[[str, dict], Awaitable[None]]:
    """Checks the pin on the very connection the file goes over, before a byte of
    the request is written. A probe on a connection of its own proves nothing
    about the next one."""
    wanted, seen = "".join(c for c in pinned.lower() if c in "0123456789abcdef"), []

    async def trace(event: str, info: dict) -> None:
        if event.endswith("start_tls.complete"):
            tls = info["return_value"].get_extra_info("ssl_object")
            seen.append(hashlib.sha256(tls.getpeercert(binary_form=True) or b"").hexdigest())
        elif event.endswith("send_request_headers.started") and seen != [wanted]:
            raise CertificateChanged

    return trace


async def _call(
    peer: PeerUser, path: str, env: Envelope, content: bytes, client: httpx.AsyncClient | None,
) -> Answer | str | None:
    """The verified answer; a reason code when refused for good; None = try again."""
    from services.federation_query_asker import _join, _tls_verify_for_peer, _usable_endpoint

    endpoint = await _usable_endpoint(peer)
    if endpoint is None:
        return "no_endpoint"
    if not endpoint.lower().startswith("https://"):
        return "insecure_endpoint"  # a query may go unencrypted if so configured, a file not
    pinned = (peer.transport_config or {}).get("tls_fingerprint")

    env.signature = get_federation_identity().sign(_signed_bytes(env)).hex()
    headers = {
        HEADER: base64.b64encode(env.model_dump_json().encode()).decode(),
        "Content-Type": "application/octet-stream", "Accept-Encoding": "identity",
    }
    owned = None
    if client is None:
        verify = _tls_verify_for_peer(peer)
        owned = client = httpx.AsyncClient(
            timeout=httpx.Timeout(_SEND_TIMEOUT_S, connect=10.0),
            **({} if verify is None else {"verify": verify}),
        )
    try:
        async with client.stream(
            "POST", _join(endpoint, path), content=content, headers=headers,
            extensions={"trace": _pin_check(pinned)} if pinned else {},
        ) as resp:
            if resp.status_code == 404:
                return "not_accepting"
            if resp.status_code == 400:
                return "refused"
            if resp.status_code != 200 or resp.headers.get("content-encoding", "identity") != "identity":
                return None
            raw = b""
            async for chunk in resp.aiter_raw():
                raw += chunk
                if len(raw) > _ANSWER_MAX:
                    return None
        answer = Answer.model_validate_json(raw)
    except CertificateChanged:
        return "certificate_changed"
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.info(f"document transfer: peer {peer.id} not reached ({type(exc).__name__})")
        return None
    finally:
        if owned is not None:
            await owned.aclose()
    # Pair anchor: signed by the key we paired with, for exactly this request.
    if (
        answer.responder_pubkey != peer.remote_pubkey
        or answer.nonce != env.nonce or answer.sha256 != env.sha256
        or answer.kind != KIND_ANSWER or answer.status not in _ANSWERS
        or not _verify(answer.responder_pubkey, answer.signature, _signed_bytes(answer))
    ):
        return "invalid_answer"
    return answer


def _envelope(kind: str, sha256: str, peer: PeerUser, **more: Any) -> Envelope:
    return Envelope(
        kind=kind, recipient_pubkey=peer.remote_pubkey, sender_pubkey=get_federation_identity().public_key_hex(),
        nonce=secrets.token_hex(16), timestamp=int(time.time()), sha256=sha256, **more,
    )


async def advance(db: AsyncSession, transfer_id: int, client: httpx.AsyncClient | None = None) -> str:
    """One step of one transfer. Returns its status afterwards."""
    from services.email_triage import staged_path

    row = await db.get(DocumentTransfer, transfer_id)
    if row is None or row.status not in (TRANSFER_QUEUED, TRANSFER_SENT):
        return row.status if row else TRANSFER_FAILED
    doc = await db.get(Document, row.document_id) if row.document_id else None
    peer = await db.get(PeerUser, row.peer_user_id) if row.peer_user_id else None
    item = await db.get(EmailTriageItem, row.triage_item_id) if row.triage_item_id else None
    if item is None and doc is None and row.error == _ERASING:
        return await _settle(db, row, TRANSFER_DONE, None)  # stopped right after the deletion
    if item is None and (doc is None or doc.file_hash != row.sha256):
        return await _settle(db, row, TRANSFER_FAILED, "document_gone")
    if peer is None or peer.revoked_at is not None or peer.circle_owner_id != row.user_id:
        return await _settle(db, row, TRANSFER_FAILED, "unpaired")
    if (item.owner_user_id if item else await _owner_of(db, doc)) != row.user_id:
        return await _settle(db, row, TRANSFER_FAILED, "not_owner")

    if row.status == TRANSFER_QUEUED:
        try:
            data = (staged_path(item) if item else Path(doc.file_path)).read_bytes()
        except OSError:
            return await _settle(db, row, TRANSFER_FAILED, "no_file")
        if hashlib.sha256(data).hexdigest() != row.sha256:
            return await _settle(db, row, TRANSFER_FAILED, "file_changed")
        env = _envelope(KIND_SEND, row.sha256, peer, filename=_short_name((item or doc).filename), size=len(data))
        path = "/api/federation/peer/document"
    else:
        data, env, path = b"", _envelope(KIND_STATUS, row.sha256, peer), "/api/federation/peer/document/status"
    await db.commit()  # no pooled connection across the network round trip
    answer = await _call(peer, path, env, data, client)

    if answer is None:
        return await _settle(db, row, row.status, "unreachable")
    if isinstance(answer, str):
        return await _settle(db, row, TRANSFER_FAILED, answer)
    if answer.status == FAILED:
        return await _settle(db, row, TRANSFER_FAILED, f"remote_{answer.detail or 'failed'}")
    if row.status == TRANSFER_QUEUED:
        return await _settle(db, row, TRANSFER_SENT, None)
    if answer.status == UNKNOWN:
        return await _settle(db, row, TRANSFER_FAILED, "remote_unknown")
    if answer.status == PROCESSING:
        return await _settle(db, row, TRANSFER_SENT, None)

    if item is not None:
        staged_path(item).unlink(missing_ok=True)
        item.status = EMAIL_TRIAGE_MOVED
        item.message_id = item.sender = item.subject = item.filename = None
        return await _settle(db, row, TRANSFER_DONE, None)
    paperless = await _delete_from_paperless(db, doc)
    if paperless is None:
        return await _settle(db, row, TRANSFER_SENT, "paperless_delete")
    await _settle(db, row, TRANSFER_SENT, _ERASING)
    await erase_document(db, doc)
    return await _settle(db, row, TRANSFER_DONE, None if paperless else "paperless_kept")


def _short_name(name: str | None) -> str:
    """At most 200 characters, keeping the extension the receiver judges by."""
    path = Path(name or "document.pdf")
    return path.name if len(path.name) <= 200 else path.stem[: 200 - len(path.suffix)] + path.suffix


async def _settle(db: AsyncSession, row: DocumentTransfer, status: str, error: str | None) -> str:
    row.status, row.error = status, error
    if status == TRANSFER_FAILED and row.triage_item_id:
        # Back to the owner, who sees it held and decides again.
        await db.execute(
            update(EmailTriageItem).where(EmailTriageItem.id == row.triage_item_id)
            .values(status=EMAIL_TRIAGE_PENDING)
        )
    row.updated_at = datetime.now(UTC).replace(tzinfo=None)
    await db.commit()
    return status


async def run_transfers() -> str | None:
    """Scheduled: move every open transfer one step on, each in its own session."""
    from services.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        ids = (
            await db.execute(
                select(DocumentTransfer.id)
                .where(DocumentTransfer.status.in_((TRANSFER_QUEUED, TRANSFER_SENT)))
                .order_by(DocumentTransfer.updated_at, DocumentTransfer.id).limit(20)
            )
        ).scalars().all()
    for transfer_id in ids:
        try:
            async with AsyncSessionLocal() as db:
                await advance(db, transfer_id)
        except Exception as exc:
            logger.error(f"document transfer {transfer_id} failed: {error_text_without_content(exc)}")
            async with AsyncSessionLocal() as db:  # to the back of the queue
                await db.execute(
                    update(DocumentTransfer).where(DocumentTransfer.id == transfer_id)
                    .values(updated_at=datetime.now(UTC).replace(tzinfo=None))
                )
                await db.commit()
    return f"{len(ids)} open" if ids else None


# ---------------------------------------------------------------------------
# Leaving nothing behind
# ---------------------------------------------------------------------------


async def _delete_from_paperless(
    db: AsyncSession, doc: Document, client: httpx.AsyncClient | None = None
) -> bool | None:
    """Delete the archived copy, trash included. None = not confirmed, try again.

    False = left alone: something else refers to it, or it was in Paperless before
    this document (filing a duplicate links the existing entry, which is not ours)."""
    pid = doc.paperless_document_id
    if not pid:
        return doc.paperless_state != PAPERLESS_STATE_DONE  # filed, but nobody knows under which number
    shared = await db.scalar(
        select(func.count()).select_from(Document)
        .where(Document.paperless_document_id == pid, Document.id != doc.id)
    )
    if shared or await db.scalar(
        select(func.count()).select_from(PaperlessUploadTracking)
        .where(PaperlessUploadTracking.paperless_document_id == pid)
    ):
        return False
    if not settings.paperless_api_url or not settings.paperless_api_token or not doc.created_at:
        return None
    created = doc.created_at.replace(tzinfo=UTC)
    await db.commit()
    base = settings.paperless_api_url.rstrip("/")
    headers = {"Authorization": f"Token {settings.paperless_api_token}"}
    owned = client or httpx.AsyncClient(timeout=30.0)
    try:
        entry = await owned.get(f"{base}/api/documents/{pid}/", headers=headers)
        if entry.status_code == 200:
            if datetime.fromisoformat(entry.json()["added"].replace("Z", "+00:00")).astimezone(UTC) < created:
                return False
        elif entry.status_code != 404:
            return None
        gone = await owned.delete(f"{base}/api/documents/{pid}/", headers=headers)
        if gone.status_code not in (204, 404):
            return None
        # 400 = not in the trash (any more), which is what we want.
        emptied = await owned.post(
            f"{base}/api/trash/", headers=headers, json={"documents": [pid], "action": "empty"},
        )
        return True if emptied.status_code in (200, 204, 400) else None
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning(f"document transfer: Paperless not usable ({type(exc).__name__})")
        return None
    finally:
        if client is None:
            await owned.aclose()


async def erase_document(db: AsyncSession, doc: Document) -> None:
    """Delete a document AND what the graph and the mail import know from it.

    ``RAGService.delete_document`` alone keeps the graph: an edge refers to its
    document only by ``source_session_id``."""
    from services.rag_service import RAGService

    await _erase_graph(db, doc)
    await db.execute(delete(EmailIngestLog).where(EmailIngestLog.document_id == doc.id))
    # The hashes stay, so that the same mail is not judged and filed again.
    await db.execute(
        update(EmailTriageItem).where(EmailTriageItem.document_id == doc.id)
        .values(message_id=None, sender=None, subject=None, filename=None)
    )
    if doc.paperless_document_id:
        await db.execute(
            delete(PaperlessAuditResult)
            .where(PaperlessAuditResult.paperless_doc_id == doc.paperless_document_id)
        )
    # Commits everything above together with the document's own rows.
    await RAGService(db).delete_document(doc.id)


async def _known_elsewhere(db: AsyncSession, doc: Document, owner_id: int | None, names: list[str]) -> bool:
    """Whether one other document or chat of the owner mentions all ``names``."""
    def mentions(column, name: str):
        return column.icontains(name, autoescape=True)

    others = select(Document.id).join(Atom, Atom.atom_id == Document.atom_id).where(
        Atom.owner_user_id == owner_id, Document.id != doc.id,
        *(
            select(DocumentChunk.id)
            .where(DocumentChunk.document_id == Document.id, mentions(DocumentChunk.content, n)).exists()
            for n in names
        ),
    )
    chats = select(Conversation.id).where(
        Conversation.user_id == owner_id,
        *(
            select(Message.id).where(Message.conversation_id == Conversation.id, mentions(Message.content, n)).exists()
            for n in names
        ),
    )
    return bool(await db.scalar(others.limit(1)) or await db.scalar(chats.limit(1)))


async def _asserted_elsewhere(db: AsyncSession, doc: Document, owner_id: int | None, edge: KGRelation) -> bool:
    """Whether another source stated this edge too. It names its first one only."""
    if edge.other_sources:
        return True
    # Merging two entities folds equal edges into one and leaves the others inactive.
    if await db.scalar(
        select(KGRelation.id).where(
            KGRelation.id != edge.id, KGRelation.subject_id == edge.subject_id,
            KGRelation.predicate == edge.predicate, KGRelation.object_id == edge.object_id,
            KGRelation.source_session_id.is_distinct_from(edge.source_session_id),
        ).limit(1)
    ):
        return True
    if edge.other_sources is False:
        return False
    # Older than the record of other sources: when in doubt it stays.
    names = (
        await db.execute(select(KGEntity.name).where(KGEntity.id.in_((edge.subject_id, edge.object_id))))
    ).scalars().all()
    return await _known_elsewhere(db, doc, owner_id, [n for n in names if n])


async def _erase_graph(db: AsyncSession, doc: Document) -> None:
    from services.atom_purge_service import AtomPurgeService
    from services.kg_edge_tier import document_source_ref

    owner_id = await _owner_of(db, doc)
    found = (
        await db.execute(select(KGRelation).where(KGRelation.source_session_id == document_source_ref(doc.id)))
    ).scalars().all()
    edges = []
    for edge in found:
        if await _asserted_elsewhere(db, doc, owner_id, edge):
            edge.source_session_id = None
        else:
            edges.append(edge)
    await db.flush()
    ids = [e.id for e in edges]
    linked = {e.subject_id for e in edges} | {e.object_id for e in edges}
    if ids:
        # An edge this document superseded holds again.
        await db.execute(
            update(KGRelation).where(KGRelation.invalidated_by_relation_id.in_(ids))
            .values(valid_to=None, invalidated_by_relation_id=None)
        )
        atoms = [e.atom_id for e in edges if e.atom_id]
        for edge in edges:
            db.expunge(edge)
        await db.execute(delete(KGRelation).where(KGRelation.id.in_(ids)))
        for atom_id in atoms:
            await AtomPurgeService.purge(db, atom_id=atom_id, reason="document_moved", commit=False)
    linked |= set(
        (
            await db.execute(
                delete(KGEntityContactPoint).where(KGEntityContactPoint.document_id == doc.id)
                .returning(KGEntityContactPoint.entity_id)
            )
        ).scalars()
    )

    # Entities only this document knew: first AND last seen while it was being
    # processed, named in its text (or linked by it), and in no remaining edge.
    end = doc.post_ingest_completed_at or doc.processed_at
    if doc.created_at is None or end is None or owner_id is None:
        return
    # Reindexed later on: the time span says little, so only what it linked goes,
    # and only if nothing else mentions it.
    reprocessed = end - doc.created_at > timedelta(days=1)
    text = " ".join(
        (await db.execute(select(DocumentChunk.content).where(DocumentChunk.document_id == doc.id))).scalars()
    ).casefold()
    still_used = select(KGRelation.id).where(
        or_(KGRelation.subject_id == KGEntity.id, KGRelation.object_id == KGEntity.id)
    )
    has_contact = select(KGEntityContactPoint.id).where(KGEntityContactPoint.entity_id == KGEntity.id)
    alone = (
        await db.execute(
            select(KGEntity.id, KGEntity.name, KGEntity.atom_id).where(
                KGEntity.user_id == owner_id,
                KGEntity.first_seen_at >= doc.created_at, KGEntity.last_seen_at <= end, ~still_used.exists(),
                ~has_contact.exists(),
            )
        )
    ).all()
    for entity_id, name, atom_id in alone:
        words = (name or "").casefold().strip()
        if reprocessed and (
            entity_id not in linked or not words or await _known_elsewhere(db, doc, owner_id, [name])
        ):
            continue
        if entity_id not in linked and not (words and re.search(rf"(?<!\w){re.escape(words)}(?!\w)", text)):
            continue
        await db.execute(delete(KGEntity).where(KGEntity.id == entity_id))
        if atom_id:
            await AtomPurgeService.purge(db, atom_id=atom_id, reason="document_moved", commit=False)


def answer_json(answer: Answer) -> dict:
    return json.loads(answer.model_dump_json())
