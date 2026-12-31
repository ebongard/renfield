"""
Knowledge API Routes

Endpoints for document upload, management and RAG search.
With RPBAC permission checks for secure access control.
Pydantic schemas are defined in knowledge_schemas.py.
"""
import hashlib
import os
import uuid
from pathlib import Path

import aiofiles
from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Response, UploadFile
from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import DOC_SPLIT_OWNED_STATUSES, TRANSFER_RECEIVED, Document, DocumentTransfer, KnowledgeBase, User
from models.database import Atom as AtomModel
from models.permissions import Permission, has_permission, holds_no_rung_above
from services.atom_service import AtomService
from services.auth_service import get_optional_user
from services.database import get_db
from services.document_preview import render_page_jpeg
from services.document_processor import e_invoice_text
from services.e_invoice import is_xml_name
from services.e_invoice_pairs import partner_of, separate
from services.paperless_visibility import paperless_visible_to
from services.progress import DocumentProgress
from services.rag_service import (
    DocumentBusyError,
    DuplicateDocumentError,
    RAGService,
    move_changes_owner,
)
from services.redis_client import get_redis

# Worker liveness moved to services/task_queue.py (document_worker_is_alive) —
# it had grown four underscore-private cross-module importers. The local names
# stay as thin delegates so those importers (chat_upload, folder_ingest,
# kb_maintenance_tool, pdf-split) and the tests keep working unchanged.
from services.task_queue import DocumentTaskQueue
from services.task_queue import document_worker_is_alive as _worker_is_alive
from utils.config import settings
from utils.log_safety import error_text_without_content, logged_content


async def _augment_with_progress(
    doc: Document,
    resp_kwargs: dict,
    *,
    include_queue_position: bool,
) -> None:
    """Populate the new #388 progress fields on a DocumentResponse payload.

    Reads stage + pages from DocumentProgress (Redis), and — only for rows
    in pending state — computes a 1-indexed queue position via the
    DocumentTaskQueue's pending count. Mutates ``resp_kwargs`` in place.

    Degrades silently on Redis errors: the row still renders, just without
    live progress. We don't want a stale Redis to 500 the docs list.
    """
    redis = get_redis()
    try:
        progress = DocumentProgress(redis, doc.id)
        live = await progress.read()
        if live.get("stage"):
            resp_kwargs["stage"] = live["stage"]
        if live.get("pages"):
            resp_kwargs["pages"] = live["pages"]
    except Exception as e:
        logger.warning(f"progress read failed for doc {doc.id}: {error_text_without_content(e)}")

    if include_queue_position and doc.status == "pending":
        try:
            queue = DocumentTaskQueue(redis_client=redis)
            pending = await queue.pending_count()
            # Approximation: the user's doc is somewhere in the PEL/stream;
            # without tracking entry-ids we report total backlog + 1 as an
            # upper-bound "your doc is at most this far back". The UI shows
            # "Platz <n>" in the badge — directional not exact.
            if pending > 0:
                resp_kwargs["queue_position"] = pending
            else:
                resp_kwargs["queue_position"] = 1
        except Exception as e:
            logger.warning(f"queue position read failed for doc {doc.id}: {error_text_without_content(e)}")

# Import all schemas from separate file
from .knowledge_schemas import (
    BulkSetDocumentTierRequest,
    DocumentResponse,
    DocumentTransferRequest,
    DocumentTransferResponse,
    EInvoicePartner,
    EInvoiceViewResponse,
    KBPermissionCreate,
    KBPermissionResponse,
    KnowledgeBaseCreate,
    KnowledgeBaseResponse,
    MoveDocumentsRequest,
    SearchRequest,
    SearchResponse,
    SearchResult,
    SearchResultChunk,
    SearchResultDocument,
    SetDocumentTierRequest,
    StatsResponse,
)

router = APIRouter()


# =============================================================================
# Helper Functions
# =============================================================================

def get_rag_service(db: AsyncSession = Depends(get_db)) -> RAGService:
    """Dependency for the RAG service"""
    return RAGService(db)


_SHARE_LEVELS = {"read": 1, "write": 2, "admin": 3}


async def check_kb_access(
    kb: KnowledgeBase,
    user: User | None,
    required_action: str = "read",  # read, write, delete
    db: AsyncSession = None
) -> bool:
    """
    Check if a user has access to a knowledge base.

    Access rules:
    1. Auth disabled → full access
    2. kb.all permission → full access
    3. Owner → full access
    4. Public KB → read access for users with kb.shared (the KB itself; its
       documents follow the retrieval rule, services.document_access)
    5. KB share (the kb_shares row only; a document grant does not count,
       #1446) → read and write at that level; "delete" (documents) ONLY with
       the share's `can_delete` switch, whatever the level; "delete_kb" (the
       KB itself) never through a share — owner and kb.all only; an unknown
       action is denied
    6. kb.own permission → access to own KBs only
    """
    # Auth disabled = full access
    if not settings.auth_enabled:
        return True

    # No user = no access (when auth is enabled)
    if not user:
        return False

    user_perms = user.get_permissions()

    # Admin with kb.all has full access
    if has_permission(user_perms, Permission.KB_ALL):
        return True

    # Owner has full access
    if kb.owner_id == user.id:
        return True

    # Public KB: users with kb.shared can read
    if kb.is_public and required_action == "read":
        if has_permission(user_perms, Permission.KB_SHARED):
            return True

    if not db:
        return False

    # Deleting (a document or the KB itself) destroys the owner's data, so it is
    # NO level: the KB owner grants it per share as a separate switch
    # (`kb_shares.can_delete`, pc20261102). An admin share without it may not
    # delete; a read share with it may. Until #1462 "delete" fell through to the
    # READ level (`.get(action, 1)`), so every grantee could delete.
    from services.kb_shares_service import get_user_kb_permission_level, user_may_delete_in_kb
    if required_action == "delete":
        return await user_may_delete_in_kb(db, kb.id, user.id)
    # Deleting the WHOLE KB is the owner's (and kb.all's, both handled above)
    # alone: no level and no switch reaches it — the switch covers documents.
    if required_action == "delete_kb":
        return False

    # KB share: the kb_shares row only (a document grant opens its document, #1446).
    required_level = _SHARE_LEVELS.get(required_action)
    if required_level is None:
        return False  # an unknown action is denied, never read as "read"
    level = await get_user_kb_permission_level(db, kb.id, user.id)
    return bool(level) and _SHARE_LEVELS.get(level, 0) >= required_level


async def check_document_access(
    doc: Document,
    user: User | None,
    required_action: str,  # "read" | "write" | "delete"
    db: AsyncSession,
) -> bool:
    """Authoritative per-document ACL — IDOR-safe for KB-less documents.

    The per-document endpoints used to gate on ``if doc.knowledge_base_id:``
    and only then call :func:`check_kb_access`. Two holes (security audit):
    a document with ``knowledge_base_id IS NULL`` (uploaded with no KB, or
    orphaned when its KB was deleted via ``ondelete="SET NULL"``) skipped the
    check ENTIRELY, and a set-but-orphaned KB id (row missing) also fell
    through the ``if kb and …`` guard — both granting any authenticated user
    read/delete/reindex/search on another user's document.

    This resolver closes both:
    - auth disabled → allow (single-user mode)
    - no user (auth on) → deny
    - ``kb.all`` (admin) → allow
    - the document **owner** → allow (covers KB-less docs). Ownership lives on the
      linked atoms row (``Document.atom_id`` → ``atoms.owner_user_id``), NOT on the
      documents table — circles v2 moved the access-control unit to the atom
      (docs/design/atoms-granularity.md). Only where the atom owner is the KB's
      owner, or the KB has none / is gone: on a two-owner document (moved across
      owners before #1460) the old atom owner falls to the KB rule.
    - a document with a resolvable KB row → delegate to :func:`check_kb_access`
      (public / explicit grants / KB owner). For "delete" that means the KB
      owner or a share with `can_delete`: a legacy per-document grant has no
      delete concept and never deletes, and a KB-less document is deleted only
      by its atom owner or kb.all.
    - anything else (no resolvable owner atom **and** no resolvable KB, incl. an
      orphaned KB id or a doc with no atom) → **deny, fail-closed**

    "read" is NOT decided here by KB levels: it is the retrieval rule
    (``services.document_access``, the ``circle_sql`` document filter plus
    ``kb.all``; the public-KB flag opens no document), so a document search returns
    is a document the detail, batch and search-in-document routes open (#1469).
    The rules above hold for "write" and "delete".
    """
    if required_action == "read":
        from services.document_access import user_may_read_document
        return await user_may_read_document(db, doc, user)
    if not settings.auth_enabled:
        return True
    if not user:
        return False
    user_perms = user.get_permissions()
    if has_permission(user_perms, Permission.KB_ALL):
        return True
    kb: KnowledgeBase | None = None
    if doc.knowledge_base_id:
        kb = (await db.execute(
            select(KnowledgeBase).where(KnowledgeBase.id == doc.knowledge_base_id)
        )).scalar_one_or_none()
    # The atom owner reaches the document — the KB-less fallback. The owner is
    # the linked atoms row's owner_user_id, reached via Document.atom_id. But
    # only where the atom owner IS the owner the KB names (or there is no KB
    # owner to name): a document moved across owners before #1460 still has the
    # OLD owner on its atom, and that person must not delete, reindex or read
    # through this gate what now sits in somebody else's KB. There the KB
    # rule decides.
    if doc.atom_id:
        owner_id = (await db.execute(
            select(AtomModel.owner_user_id).where(AtomModel.atom_id == doc.atom_id)
        )).scalar_one_or_none()
        if owner_id is not None and owner_id == user.id and (
            kb is None or kb.owner_id is None or kb.owner_id == owner_id
        ):
            return True
    # KB-backed: delegate to the KB ACL (owner / shared / public / grants).
    if kb is not None:
        return await check_kb_access(kb, user, required_action, db)
    # No resolvable owner atom and no resolvable KB (incl. an orphaned KB id
    # whose row is gone, unless its atom owner asks) → deny.
    return False


async def get_user_kb_permission(
    kb: KnowledgeBase,
    user: User | None,
    db: AsyncSession
) -> str | None:
    """
    Get the user's permission level on a KB.

    Returns: "owner", "admin", "write", "read", or None
    """
    if not settings.auth_enabled or not user:
        return "admin"  # Full access when auth disabled

    user_perms = user.get_permissions()

    # Admin with kb.all = admin level
    if has_permission(user_perms, Permission.KB_ALL):
        return "admin"

    # Owner = owner level
    if kb.owner_id == user.id:
        return "owner"

    # KB share: the kb_shares row only (a document grant opens its document, #1446).
    from services.kb_shares_service import get_user_kb_permission_level
    level = await get_user_kb_permission_level(db, kb.id, user.id)
    if level:
        return level

    # Public KB + kb.shared = read
    if kb.is_public and has_permission(user_perms, Permission.KB_SHARED):
        return "read"

    return None


async def _lists_whole_kb(kb: KnowledgeBase, user: User, db: AsyncSession) -> bool:
    """The KB owner or a KB share reads every document of the KB — the KB-level
    read without the public flag, which opens no document (#1469). Not for a
    caller without a KB rung (Gast, Kiosk): a share does not lift that gate."""
    if holds_no_rung_above(user.get_permissions(), Permission.KB_NONE):
        return False
    if kb.owner_id == user.id:
        return True
    from services.kb_shares_service import get_user_kb_permission_level
    return await get_user_kb_permission_level(db, kb.id, user.id) is not None


# =============================================================================
# Document Upload
# =============================================================================

@router.post("/upload", response_model=DocumentResponse)
async def upload_document(
    response: Response,
    file: UploadFile = File(...),
    knowledge_base_id: int | None = Query(None, description="Knowledge Base ID"),
    force_ocr: bool = Query(False, description="Force full-page OCR (ignores embedded text). Useful for scanned PDFs with garbled text layer."),
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Uploads a document and indexes it for RAG.

    Supported formats: PDF, DOCX, TXT, MD, HTML, PPTX, XLSX

    Requires (auth on): write access to a named KB (check_kb_access);
    a KB-less upload requires rag.manage.
    """
    # Permission check
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")

        user_perms = user.get_permissions()

        # A named target KB must be one the caller may WRITE — whatever else
        # the caller holds. ``rag.manage`` is "may upload and process
        # documents", not "may write every KB": the KB owner is granted every
        # document in the KB and becomes the new document's atom owner, so
        # filing into a foreign KB hands the upload to that user. Only
        # ``kb.all`` (inside check_kb_access) reaches every KB.
        if knowledge_base_id:
            result = await db.execute(
                select(KnowledgeBase).where(KnowledgeBase.id == knowledge_base_id)
            )
            kb = result.scalar_one_or_none()
            if kb is None:
                raise HTTPException(status_code=404, detail="Knowledge base not found")
            if not await check_kb_access(kb, user, "write", db):
                raise HTTPException(
                    status_code=403,
                    detail="No write access to this knowledge base"
                )
        elif not has_permission(user_perms, Permission.RAG_MANAGE):
            # A KB-less upload has no KB to check: rag.manage only.
            raise HTTPException(
                status_code=403,
                detail="Permission required: rag.manage"
            )
    # Validation: file format -- 415 Unsupported Media Type is the semantic
    # match. Frontend reads the structured detail to render allowed-format
    # copy; legacy clients that only read status codes also get the right
    # signal.
    extension = Path(file.filename).suffix.lower().lstrip('.')
    allowed = settings.allowed_extensions_list

    if extension not in allowed:
        raise HTTPException(
            status_code=415,
            detail={
                "message": f"Dateiformat '{extension}' nicht unterstützt.",
                "allowed": sorted(allowed),
                "received": extension,
            },
        )

    # Validation: file size -- 413 Content Too Large is the correct code.
    # Include max_mb in the detail so the frontend can show the limit
    # without hard-coding it.
    file.file.seek(0, 2)
    size = file.file.tell()
    file.file.seek(0)

    max_size = settings.max_file_size_mb * 1024 * 1024
    if size > max_size:
        raise HTTPException(
            status_code=413,
            detail={
                "message": f"Datei zu groß ({size // 1024 // 1024} MB).",
                "max_mb": settings.max_file_size_mb,
                "received_mb": size // 1024 // 1024,
            },
        )

    # Read the file contents and compute the SHA256 hash
    content = await file.read()
    file_hash = hashlib.sha256(content).hexdigest()
    logger.info(f"📄 File hash computed: {file_hash[:16]}... ({logged_content(file.filename)})")

    # Duplicate check: is there already a document with this hash in the same knowledge base?
    existing_doc = await rag.db.execute(
        select(Document).where(
            Document.file_hash == file_hash,
            Document.knowledge_base_id == knowledge_base_id
        )
    )
    existing = existing_doc.scalar_one_or_none()

    if existing:
        logger.warning(f"⚠️ Duplicate detected: {logged_content(file.filename)} is identical to {logged_content(existing.filename)} (ID: {existing.id})")
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Dieses Dokument existiert bereits in der Knowledge Base",
                "existing_document": {
                    "id": existing.id,
                    "filename": existing.filename,
                    "uploaded_at": existing.created_at.isoformat() if existing.created_at else None
                }
            }
        )

    # Create the upload directory
    upload_dir = Path(settings.upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)

    # Generate a unique filename
    safe_name = os.path.basename((file.filename or "unknown").replace("\x00", ""))
    unique_filename = f"{uuid.uuid4().hex}_{safe_name}"
    file_path = upload_dir / unique_filename

    # Save the file
    try:
        async with aiofiles.open(file_path, 'wb') as f:
            await f.write(content)

        logger.info(f"File stored: {file_path}")

    except Exception as e:
        logger.error(f"Failed to store the file: {error_text_without_content(e)}")
        raise HTTPException(status_code=500, detail=f"Fehler beim Speichern: {error_text_without_content(e)}")

    # Worker path (#388): create the Document row synchronously (cheap
    # INSERT so the client has an id to poll), enqueue on the Redis
    # Stream, return 202. The worker pod runs Docling out-of-process so
    # a large PDF can't OOM the API serving path.
    if not await _worker_is_alive():
        # Nobody's consuming the stream — don't silently queue into the
        # void. Clean up the saved file so the next retry doesn't race
        # with an orphan on disk, and surface a 503 with a retry CTA.
        if file_path.exists():
            try:
                os.remove(file_path)
            except OSError as e:
                logger.warning(f"failed to clean up orphan upload {file_path}: {error_text_without_content(e)}")
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Document worker unavailable",
                "retryable": True,
            },
        )

    try:
        # Shared race-safe create (D3): the uq_documents_file_hash_kb
        # concurrent-insert race is handled in one place
        # (rag.create_document_record_safe), reused by the folder-ingest
        # bridge. A concurrent winner surfaces as DuplicateDocumentError.
        doc = await rag.create_document_record_safe(
            file_path=str(file_path),
            knowledge_base_id=knowledge_base_id,
            filename=file.filename,
            file_hash=file_hash,
        )
    except DuplicateDocumentError as dup:
        # Concurrent-upload race: someone else committed the same
        # (file_hash, knowledge_base_id) pair between our SELECT-based dup
        # check and the INSERT. Clean up the orphan file and return the same
        # 409 the pre-insert check produces so the frontend opens the
        # duplicate dialog either way.
        if file_path.exists():
            try:
                os.remove(file_path)
            except OSError as cleanup_err:
                logger.warning(f"failed to clean up orphan upload {file_path}: {error_text_without_content(cleanup_err)}")
        winner = dup.winner
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Dieses Dokument existiert bereits in der Knowledge Base",
                "existing_document": {
                    "id": winner.id if winner else None,
                    "filename": winner.filename if winner else file.filename,
                    "uploaded_at": (
                        winner.created_at.isoformat()
                        if winner and winner.created_at
                        else None
                    ),
                },
            },
        )
    except IntegrityError:
        # Non-hash-race integrity error (FK / NOT NULL): the helper already
        # rolled back and re-raised. Keep the original opaque 500 — don't leak
        # the failed INSERT statement + driver error in the response body.
        if file_path.exists():
            try:
                os.remove(file_path)
            except OSError as cleanup_err:
                logger.warning(f"failed to clean up orphan upload {file_path}: {error_text_without_content(cleanup_err)}")
        raise HTTPException(status_code=500, detail="Database integrity error")
    except Exception as e:
        if file_path.exists():
            try:
                os.remove(file_path)
            except OSError as cleanup_err:
                # Don't let cleanup mask the real DB error the user
                # needs to see. Log it and move on.
                logger.warning(f"failed to clean up orphan upload {file_path}: {error_text_without_content(cleanup_err)}")
        logger.error(f"Failed to create the document record: {error_text_without_content(e)}")
        raise HTTPException(status_code=500, detail=error_text_without_content(e))

    queue = DocumentTaskQueue(redis_client=get_redis())
    await queue.enqueue({
        "document_id": doc.id,
        "force_ocr": force_ocr,
        "user_id": user.id if user else None,
    })

    response.status_code = 202
    return DocumentResponse(
        id=doc.id,
        filename=doc.filename,
        title=doc.title,
        file_type=doc.file_type,
        file_size=doc.file_size,
        status=doc.status,  # "pending"
        error_message=None,
        chunk_count=0,
        page_count=None,
        knowledge_base_id=doc.knowledge_base_id,
        created_at=doc.created_at.isoformat() if doc.created_at else "",
        processed_at=None,
    )


# =============================================================================
# Document Management
# =============================================================================

@router.get("/documents", response_model=list[DocumentResponse])
async def list_documents(
    knowledge_base_id: int | None = Query(None),
    status: str | None = Query(None),
    q: str | None = Query(None, description="Ranked hybrid document search (name + facts + content). Empty → recency list."),
    sort: str | None = Query(None, description="Sort key: name | imported | document_date. Default: recency."),
    order: str = Query("desc", description="asc | desc"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """List documents -- by recency, OR (with ``q``) as a ranked hybrid search
    (name + layer-A facts + content) that also finds documents beyond the
    100-most-recent window."""
    # Without a KB id no KB read check scopes the recency list, so (auth on, no
    # kb.all) it gets the per-document reach filter the `q` search gate applies.
    recency_circles = False
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        user_perms = user.get_permissions()
        if not has_permission(user_perms, Permission.KB_ALL):
            kb_read = False
            if knowledge_base_id:
                result = await db.execute(
                    select(KnowledgeBase).where(KnowledgeBase.id == knowledge_base_id)
                )
                kb = result.scalar_one_or_none()
                # Owner or a KB share lists the whole KB. NOT the public flag:
                # `is_public` opens no document (#1469), so it must not open
                # the KB-filtered list either.
                kb_read = kb is not None and await _lists_whole_kb(kb, user, db)
            # Without that, a kb.own holder still lists the documents of that KB
            # he reaches by the retrieval rule (tier reach, a document grant)
            # instead of a 403 (#1469).
            if not kb_read:
                if not has_permission(user_perms, Permission.KB_OWN):
                    if knowledge_base_id:
                        raise HTTPException(status_code=403, detail="No access to this knowledge base")
                    raise HTTPException(status_code=403, detail="Permission required: kb.own or higher")
                recency_circles = True
    if q and q.strip():
        from services.document_search import search_documents
        documents = await search_documents(
            db, q,
            asker_id=(user.id if user else None),
            knowledge_base_id=knowledge_base_id,
            status=status,
            limit=limit,
            offset=offset,
            # Auth off = one implicit user, no per-user circles to enforce; the
            # filter would then reduce every result to the public rung.
            enforce_circles=settings.auth_enabled,
        )
        # Search returns relevance-ranked; if the user picked a sort, apply it to
        # the returned page (page-level — the recency branch sorts the full set).
        documents = _sort_document_page(documents, sort, order)
    else:
        documents = await rag.list_documents(
            knowledge_base_id=knowledge_base_id,
            status=status,
            limit=limit,
            offset=offset,
            sort_by=sort,
            order=order,
            asker_id=(user.id if user else None),
            enforce_circles=recency_circles,
        )

    # Batch-compute Simba-uploaded membership for the page (one query) so the
    # per-row status icon doesn't fan out N queries.
    simba_uploaded = await _simba_uploaded_ids(db, [d.id for d in documents])

    delete_rights = await _document_delete_rights(db, user, documents)
    paperless_visible = paperless_visible_to(user)

    responses: list[DocumentResponse] = []
    for doc in documents:
        kwargs = _doc_to_response_kwargs(
            doc, paperless_visible=paperless_visible, in_simba=doc.id in simba_uploaded,
        )
        kwargs["can_delete"] = delete_rights[doc.id]
        # Queue position only meaningful on single-doc + batch polling
        # endpoints; the list view is a bulk screen and we don't want to
        # spam Redis with XPENDING on every listed row.
        await _augment_with_progress(doc, kwargs, include_queue_position=False)
        responses.append(DocumentResponse(**kwargs))
    return responses


async def _document_delete_rights(
    db: AsyncSession, user: User | None, documents: list[Document],
) -> dict[int, bool]:
    """Batch form of ``check_document_access(doc, user, "delete")`` for a page.

    Same rule, three queries per page (atom owners, KB owners, delete
    switches) instead of up to three per row: the atom owner where she
    is the KB's owner (or there is no KB owner / no KB), else the KB rule —
    the KB owner or a share with the delete switch. Auth off and kb.all may
    delete everything."""
    if not settings.auth_enabled or (
        user is not None and has_permission(user.get_permissions(), Permission.KB_ALL)
    ):
        return {doc.id: True for doc in documents}
    if user is None:
        return {doc.id: False for doc in documents}
    from services.kb_shares_service import get_user_kb_delete_switches

    atom_ids = {doc.atom_id for doc in documents if doc.atom_id}
    kb_ids = {doc.knowledge_base_id for doc in documents if doc.knowledge_base_id}
    owners: dict = {}
    if atom_ids:
        rows = await db.execute(
            select(AtomModel.atom_id, AtomModel.owner_user_id).where(AtomModel.atom_id.in_(atom_ids))
        )
        owners = {r.atom_id: r.owner_user_id for r in rows}
    kb_owner: dict[int, int | None] = {}
    if kb_ids:
        rows = await db.execute(
            select(KnowledgeBase.id, KnowledgeBase.owner_id).where(KnowledgeBase.id.in_(kb_ids))
        )
        kb_owner = {r.id: r.owner_id for r in rows}
    switches = await get_user_kb_delete_switches(db, user.id, kb_owner.keys())

    rights: dict[int, bool] = {}
    for doc in documents:
        has_kb = doc.knowledge_base_id in kb_owner
        owner_of_kb = kb_owner.get(doc.knowledge_base_id) if has_kb else None
        atom_owner = owners.get(doc.atom_id) if doc.atom_id else None
        if atom_owner is not None and atom_owner == user.id and (
            not has_kb or owner_of_kb is None or owner_of_kb == atom_owner
        ):
            rights[doc.id] = True
        elif has_kb:
            rights[doc.id] = owner_of_kb == user.id or doc.knowledge_base_id in switches
        else:
            rights[doc.id] = False
    return rights


def _sort_document_page(documents: list[Document], sort: str | None, order: str) -> list[Document]:
    """Sort a fetched page of Documents (used for the q-search branch). NULL
    document dates sort last regardless of direction."""
    if not sort:
        return documents
    reverse = (order or "desc").lower() != "asc"
    if sort == "name":
        return sorted(
            documents,
            key=lambda d: (d.generated_title or d.title or d.filename or "").lower(),
            reverse=reverse,
        )
    keyfn = {
        "imported": lambda d: d.created_at,
        "document_date": lambda d: d.document_date,
    }.get(sort)
    if keyfn is None:
        return documents
    with_val = [d for d in documents if keyfn(d) is not None]
    without = [d for d in documents if keyfn(d) is None]
    with_val.sort(key=keyfn, reverse=reverse)
    return with_val + without


async def _simba_uploaded_ids(db: AsyncSession, doc_ids: list[int]) -> set[int]:
    """Document ids (from the given page) that have a Simba proposal in the
    UPLOADED state → the 'in Simba' status icon. Empty when none / no ids."""
    if not doc_ids:
        return set()
    from models.database import SIMBA_PROPOSAL_UPLOADED, SimbaIngestProposal
    rows = (
        await db.execute(
            select(SimbaIngestProposal.document_id).where(
                SimbaIngestProposal.document_id.in_(doc_ids),
                SimbaIngestProposal.status == SIMBA_PROPOSAL_UPLOADED,
            )
        )
    ).scalars().all()
    return {int(r) for r in rows}


def paperless_document_url(
    paperless_document_id: int | None, *, public_only: bool = False
) -> str | None:
    """The link to a document in Paperless, or None.

    🛑 ONE place: `_doc_to_response_kwargs` serves `GET /documents`,
    `/documents/batch`, `/documents/{id}` and `PATCH /documents/{id}/tier`
    (`/upload` and `/reindex` answer without a link); the chat sources call
    it with `public_only=True`. A URL assembled in several places drifts apart.

    The base is `PAPERLESS_PUBLIC_URL` (what a browser reaches), falling back
    to `PAPERLESS_API_URL` (what the backend reaches) when it is unset.

    None when the id is missing (the document is not filed yet, or it was a
    duplicate) or no base URL is configured. The trailing
    slash is stripped so no `//documents/` is produced.

    `public_only=True` drops the fallback: the link is built from
    `PAPERLESS_PUBLIC_URL` or not at all. The chat source chips use it
    (`api/websocket/document_sources.py`) -- a link persisted into a
    conversation must not be the backend-facing address, which on one instance
    is a cluster-internal service name no browser resolves. The document
    endpoints keep the fallback (their behaviour before the split).
    """
    if not isinstance(paperless_document_id, int) or isinstance(paperless_document_id, bool):
        return None
    base = (settings.paperless_public_url or "").strip()
    if not base and not public_only:
        base = (settings.paperless_api_url or "").strip()
    base = base.rstrip("/")
    if not base:
        return None
    return f"{base}/documents/{paperless_document_id}/details"


def _doc_to_response_kwargs(
    doc: Document, *, paperless_visible: bool, in_simba: bool = False,
) -> dict:
    """Common Document → DocumentResponse mapping. Lives in one place so
    new fields land consistently across single-doc, list, and batch
    endpoints.

    ``paperless_visible`` is `paperless_visible_to(<the requesting user>)`
    and has no default: every caller decides it. 🛑 The circles let a member
    see the document; the Paperless link names its Paperless id, which only
    `mcp.paperless.read` gives (`services/paperless_visibility.py`, the same
    rule as the chat sources). Without it the link is None. `in_paperless`
    stays: a filing status for the row icon, it carries no id.
    `paperless_link_withheld` tells the client WHY a filed document has no
    link, so a withheld link does not read as a duplicate without an id.

    ``in_simba`` is passed by the list handler (batch-computed once); other
    callers default it to False."""
    return {
        "id": doc.id,
        "filename": doc.filename,
        "title": doc.title,
        # The UI display name: prefer the LLM-synthesized facts title, then the
        # metadata title, then the filename — so the list never shows a bare
        # scan-timestamp filename when we have something better.
        "display_name": doc.generated_title or doc.title or doc.filename,
        "file_type": doc.file_type,
        "file_size": doc.file_size,
        "status": doc.status,
        "error_message": doc.error_message,
        "chunk_count": doc.chunk_count or 0,
        "page_count": doc.page_count,
        "knowledge_base_id": doc.knowledge_base_id,
        "created_at": doc.created_at.isoformat() if doc.created_at else "",
        "processed_at": doc.processed_at.isoformat() if doc.processed_at else None,
        # The document's own date (invoice/letter date) for the "Dokumentdatum"
        # sort; NULL when none was derivable.
        "document_date": doc.document_date.isoformat() if doc.document_date else None,
        # Integration upload status for the per-row status icons.
        "in_paperless": (doc.paperless_document_id is not None or doc.paperless_state == "done"),
        # A finished link rather than a raw id: the frontend should not have
        # to know a Paperless address, and the composition stays in one place.
        "paperless_url": (
            paperless_document_url(doc.paperless_document_id) if paperless_visible else None
        ),
        "paperless_link_withheld": (
            doc.paperless_document_id is not None and not paperless_visible
        ),
        "in_simba": in_simba,
        # Circle visibility for the tier-control UX. Denormalized on the
        # documents row; atom_id may be NULL on legacy / global-RAG docs.
        "circle_tier": doc.circle_tier or 0,
        "atom_id": str(doc.atom_id) if doc.atom_id else None,
    }


@router.get("/documents/batch", response_model=list[DocumentResponse])
async def get_documents_batch(
    ids: str = Query(..., description="Comma-separated list of document ids (e.g. ?ids=1,2,3)"),
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Batch lookup of document status + live progress.

    Added for the polling frontend (#388): one request per poll interval
    instead of one-per-in-flight-doc. Permission check mirrors the single
    GET endpoint; documents the caller can't read are silently dropped.
    """
    try:
        id_list = [int(x) for x in ids.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(status_code=400, detail="ids must be a comma-separated list of integers")
    if not id_list:
        return []
    # Cap the batch to avoid pathological URL-length / N+1 queries. 50 is
    # well above realistic per-user in-flight upload counts.
    if len(id_list) > 50:
        raise HTTPException(status_code=400, detail="Batch too large (max 50 ids)")

    result = await db.execute(select(Document).where(Document.id.in_(id_list)))
    documents = result.scalars().all()

    # The read rule of check_document_access(..., "read") for the whole batch in
    # one pass; no user under auth reads nothing (rows skipped, not a 401).
    from services.document_access import readable_document_ids
    readable = await readable_document_ids(db, documents, user)

    paperless_visible = paperless_visible_to(user)
    responses: list[DocumentResponse] = []
    for doc in documents:
        if doc.id not in readable:
            continue
        kwargs = _doc_to_response_kwargs(doc, paperless_visible=paperless_visible)
        await _augment_with_progress(doc, kwargs, include_queue_position=True)
        responses.append(DocumentResponse(**kwargs))
    return responses


@router.get("/documents/{document_id}", response_model=DocumentResponse)
async def get_document(
    document_id: int,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """Fetch the details of a document."""
    document = await rag.get_document(document_id)

    if not document:
        raise HTTPException(status_code=404, detail="Dokument nicht gefunden")

    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if not await check_document_access(document, user, "read", db):
            raise HTTPException(status_code=403, detail="No access to this document")

    kwargs = _doc_to_response_kwargs(document, paperless_visible=paperless_visible_to(user))
    await _augment_with_progress(document, kwargs, include_queue_position=True)
    return DocumentResponse(**kwargs)


@router.get("/documents/{document_id}/preview")
async def get_document_preview(
    document_id: int,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """The first page as a picture, to recognise a document without opening it.

    The read rule of ``GET /documents/{id}``, checked before the file is
    touched. 404 also when there is no picture (a text file, a file that is
    gone or unreadable). ``no-store``: the next person at the same browser may
    not be allowed to see this page.
    """
    if not settings.document_preview_enabled:
        raise HTTPException(status_code=404, detail="Not found")
    document = await rag.get_document(document_id)
    if not document:
        raise HTTPException(status_code=404, detail="Dokument nicht gefunden")
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if not await check_document_access(document, user, "read", db):
            raise HTTPException(status_code=403, detail="No access to this document")

    file_path = document.file_path
    await db.commit()  # hand the connection back: renders queue behind each other
    data = await render_page_jpeg(file_path)
    if data is None:
        raise HTTPException(status_code=404, detail="Keine Vorschau")
    return Response(content=data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


async def _e_invoice_document(
    document_id: int, action: str, rag: RAGService, user: User | None, db: AsyncSession,
) -> Document:
    """The document, if the feature is on and the caller may ``action`` it."""
    document = await rag.get_document(document_id) if settings.e_invoice_enabled else None
    if not document:
        raise HTTPException(status_code=404, detail="Dokument nicht gefunden")
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if not await check_document_access(document, user, action, db):
            raise HTTPException(status_code=403, detail="No access to this document")
    return document


@router.get("/documents/{document_id}/e-invoice", response_model=EInvoiceViewResponse)
async def get_e_invoice_view(
    document_id: int,
    response: Response,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """An XML e-invoice as readable text, and the other half of its pair.

    Always JSON: the XML itself is never sent. ``text`` is None for a PDF. The
    partner is named only to a caller who may read that document too.
    """
    document = await _e_invoice_document(document_id, "read", rag, user, db)
    response.headers["Cache-Control"] = "no-store"
    pair = None
    found = await partner_of(db, document.id)
    if found is not None:
        partner = await rag.get_document(found[0])
        if partner is not None and await check_document_access(partner, user, "read", db):
            pair = EInvoicePartner(
                document_id=partner.id,
                display_name=partner.generated_title or partner.title or partner.filename,
                leads=found[1],
            )
    file_path = document.file_path
    await db.commit()  # hand the connection back before the file is read
    text = await e_invoice_text(file_path) if is_xml_name(file_path) else None
    if text is None and pair is None:
        raise HTTPException(status_code=404, detail="Keine E-Rechnung")
    return EInvoiceViewResponse(document_id=document_id, text=text, pair=pair)


@router.delete("/documents/{document_id}/e-invoice/pair", status_code=204)
async def separate_e_invoice_pair(
    document_id: int,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """PDF and XML are not the same invoice after all: both count on their own
    again and are never paired a second time. Needs write access to BOTH."""
    document = await _e_invoice_document(document_id, "write", rag, user, db)
    found = await partner_of(db, document.id)
    if found is None:
        raise HTTPException(status_code=404, detail="Kein Paar")
    await _e_invoice_document(found[0], "write", rag, user, db)
    await separate(db, document_id, user_id=user.id if user else None)


@router.delete("/documents/{document_id}")
async def delete_document(
    document_id: int,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """Delete a document and all its chunks."""
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        doc = await rag.get_document(document_id)
        if doc and not await check_document_access(doc, user, "delete", db):
            raise HTTPException(status_code=403, detail="No delete access to this document")
    success = await rag.delete_document(document_id)

    if not success:
        raise HTTPException(status_code=404, detail="Dokument nicht gefunden")

    return {"message": "Dokument erfolgreich gelöscht", "id": document_id}


def _transfer_view(row) -> DocumentTransferResponse:
    return DocumentTransferResponse(
        id=row.id, document_id=row.document_id, peer_id=row.peer_user_id,
        status=row.status, error=row.error,
        created_at=row.created_at.isoformat() if row.created_at else None,
    )


@router.post("/documents/{document_id}/transfer", response_model=DocumentTransferResponse, status_code=202)
async def transfer_document(
    document_id: int,
    request: DocumentTransferRequest,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """Move a document, with everything derived from it, to one of the caller's
    paired instances. It is deleted here once that instance has finished it."""
    from services.document_transfer import TransferError, start_transfer

    if not user:  # a pairing belongs to a person; without one there is none
        raise HTTPException(status_code=401, detail="Authentication required")
    doc = await rag.get_document(document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Dokument nicht gefunden")
    for right in ("read", "delete"):  # it leaves for elsewhere, and leaves here
        if not await check_document_access(doc, user, right, db):
            raise HTTPException(status_code=403, detail=f"No {right} access to this document")
    try:
        return _transfer_view(await start_transfer(db, doc, user.id, request.peer_id))
    except TransferError as e:
        raise HTTPException(
            status_code={"unknown_peer": 404, "not_owner": 403}.get(e.args[0], 409), detail={"reason": e.args[0]},
        ) from None


@router.get("/transfers", response_model=list[DocumentTransferResponse])
async def list_transfers(
    user: User | None = Depends(get_optional_user), db: AsyncSession = Depends(get_db)
):
    """The caller's own moves, newest first."""
    if not user:
        return []
    rows = await db.execute(
        select(DocumentTransfer)
        .where(DocumentTransfer.user_id == user.id, DocumentTransfer.status != TRANSFER_RECEIVED)
        .order_by(DocumentTransfer.id.desc()).limit(50)
    )
    return [_transfer_view(r) for r in rows.scalars()]


@router.post("/documents/{document_id}/reindex", response_model=DocumentResponse)
async def reindex_document(
    document_id: int,
    response: Response,
    force_ocr: bool = False,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """Re-index a document **asynchronously** via the document-worker (#388).

    Reindex used to run the full Docling/OCR pipeline INLINE in the request.
    OCR is ~45 s/doc, well past the frontend's 30 s timeout, so the browser
    errored while the backend kept working; repeat-clicks then spawned
    OVERLAPPING reindexes that duplicated chunks and raced the Schicht-A fact
    write-then-purge (observed: doc 43 → 36 chunks, 0 facts). Now it enqueues a
    ``user_reindex`` task and returns 202. The worker is a single consumer, so
    concurrent reindex requests for one doc are serialized — no timeout, no
    overlap, double-clicks are harmless.
    """
    doc = await rag.get_document(document_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"Dokument {document_id} nicht gefunden")
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if not await check_document_access(doc, user, "write", db):
            raise HTTPException(status_code=403, detail="No write access to this document")

    # PDF-split lifecycle guard (/review finding): an archived combined
    # original (or a doc parked in the split lane) must not be reindexed —
    # rebuilding chunks for the combined file would resurrect it in retrieval
    # next to its already-ingested children and re-fire KG/Schicht-A on the
    # mixed text. The worker refuses these too; this 409 makes the refusal
    # visible instead of silently acked.
    if doc.status in DOC_SPLIT_OWNED_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=(
                "Dokument ist Teil eines PDF-Splits (kombiniertes Original "
                "archiviert bzw. in Prüfung) und kann nicht neu indexiert "
                "werden — die Einzeldokumente sind separat indexiert."
            ),
        )

    # Dedupe in-flight reindexes (/review finding): a double-click would enqueue
    # a second user_reindex, and the worker would purge+rebuild twice — a wasted
    # OCR pass and a second window where the doc has 0 chunks. If a reindex/ingest
    # is already queued or running, return the in-flight doc so the client just
    # tracks the existing run instead of starting another.
    if doc.status in ("pending", "processing"):
        response.status_code = 202
        return DocumentResponse(
            id=doc.id,
            filename=doc.filename,
            title=doc.title,
            file_type=doc.file_type,
            file_size=doc.file_size,
            status=doc.status,
            error_message=doc.error_message,
            chunk_count=doc.chunk_count or 0,
            page_count=doc.page_count,
            knowledge_base_id=doc.knowledge_base_id,
            created_at=doc.created_at.isoformat() if doc.created_at else "",
            processed_at=doc.processed_at.isoformat() if doc.processed_at else None,
        )

    if not await _worker_is_alive():
        raise HTTPException(
            status_code=503,
            detail="Dokument-Worker nicht verfügbar — bitte gleich erneut versuchen.",
        )

    # Flip to pending so the list/poll immediately shows it queued. The worker
    # purges chunks + rebuilds (reindex_document) under the user_reindex trigger.
    doc.status = "pending"
    doc.error_message = None
    await rag.db.commit()
    await rag.db.refresh(doc)

    queue = DocumentTaskQueue(redis_client=get_redis())
    await queue.enqueue({
        "document_id": doc.id,
        "force_ocr": force_ocr,
        "user_id": user.id if user else None,
        "trigger": "user_reindex",
    })

    response.status_code = 202
    return DocumentResponse(
        id=doc.id,
        filename=doc.filename,
        title=doc.title,
        file_type=doc.file_type,
        file_size=doc.file_size,
        status=doc.status,  # "pending"
        error_message=None,
        chunk_count=doc.chunk_count or 0,
        page_count=doc.page_count,
        knowledge_base_id=doc.knowledge_base_id,
        created_at=doc.created_at.isoformat() if doc.created_at else "",
        processed_at=None,
    )


@router.post("/documents/move")
async def move_documents(
    request: MoveDocumentsRequest,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """Move documents into a different knowledge base."""
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        user_perms = user.get_permissions()
        if not has_permission(user_perms, Permission.KB_OWN):
            raise HTTPException(status_code=403, detail="Permission required: kb.own or higher")

        # Check write access on the target KB
        result = await db.execute(
            select(KnowledgeBase).where(KnowledgeBase.id == request.target_knowledge_base_id)
        )
        target_kb = result.scalar_one_or_none()
        if target_kb and not await check_kb_access(target_kb, user, "write", db):
            raise HTTPException(status_code=403, detail="No write access to target knowledge base")

        # SECURITY (IDOR, audit HIGH-1): validating write access to the TARGET
        # KB is not enough — the caller must also be allowed to move each SOURCE
        # document OUT of where it lives. Without this, any user holding kb.own
        # could re-parent another user's (enumerable, sequential-id) documents
        # into their own KB and then read the content via /documents/{id}/search.
        # Require owner-or-KB-write on every requested source doc; fail closed.
        src_res = await db.execute(
            select(Document).where(Document.id.in_(request.document_ids))
        )
        src_docs = list(src_res.scalars().all())
        for src_doc in src_docs:
            if not await check_document_access(src_doc, user, "write", db):
                raise HTTPException(
                    status_code=403,
                    detail="No access to one or more source documents",
                )

        # #1462: a move into a KB of ANOTHER owner hands the document to that
        # owner (the filters read kb.owner_id, and the atom follows: #1460). A
        # write share lets the grantee work inside the owner's KBs, not give the
        # owner's documents away — least of all to himself, where he would keep
        # reading them after the share is revoked. So a change of owner needs
        # the document's owner (or kb.all); fail closed for the whole batch. Into
        # an ownerless KB counts as a change too (nobody owns it there).
        if target_kb and not has_permission(user_perms, Permission.KB_ALL):
            owners = await rag.document_owners(src_docs)
            for src_doc in src_docs:
                if src_doc.knowledge_base_id == target_kb.id:
                    continue
                doc_owners = owners.get(src_doc.id, frozenset())
                if move_changes_owner(doc_owners, target_kb.owner_id) and user.id not in doc_owners:
                    raise HTTPException(
                        status_code=403,
                        detail="Only the owner may move a document to a knowledge base of another owner",
                    )

    try:
        moved = await rag.move_documents(request.document_ids, request.target_knowledge_base_id)
        return {
            "message": f"{moved} Dokument(e) verschoben",
            "moved_count": moved,
            "target_knowledge_base_id": request.target_knowledge_base_id
        }
    except DocumentBusyError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# =============================================================================
# Document visibility (circle tier) — tier-control UX
# =============================================================================

async def _assert_document_tier_write(
    doc: Document, user: User | None, db: AsyncSession
) -> None:
    """Owner/write gate for changing a document's circle tier.

    Mirrors the established bar: a ``kb.own`` baseline (as ``move_documents``)
    plus per-document KB write access (as ``reindex_document``). KB-less
    (global-RAG) docs are gated by the ``kb.own`` baseline alone — there is no
    KB ACL to consult, and tiering is owner-scoped by construction. No-op when
    auth is disabled (single-user mode).
    """
    if not settings.auth_enabled:
        return
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not has_permission(user.get_permissions(), Permission.KB_OWN):
        raise HTTPException(status_code=403, detail="Permission required: kb.own or higher")
    if doc.knowledge_base_id:
        kb = (await db.execute(
            select(KnowledgeBase).where(KnowledgeBase.id == doc.knowledge_base_id)
        )).scalar_one_or_none()
        if kb and not await check_kb_access(kb, user, "write", db):
            raise HTTPException(status_code=403, detail="No write access to this document")


async def _ensure_document_atom(doc: Document, rag: RAGService, db: AsyncSession) -> str:
    """Resolve the document's atoms-row UUID, minting one if absent.

    Normally-ingested docs already carry ``atom_id`` (set at create time), so
    this is a no-op lookup. Legacy / KB-less docs may have ``atom_id = NULL``
    (the ``circle_sql`` owner-branch atom fallback exists precisely for these);
    for those we mint a ``kb_document`` atom owned by the resolved owner so the
    tier PATCH has a real atoms row to update + cascade from. ``documents.atom_id``
    is a nullable FK, so we pass the real ``source_id`` upfront (no placeholder
    dance).
    """
    if doc.atom_id:
        return str(doc.atom_id)
    atom_svc = AtomService(db)
    kb_owner: int | None = None
    if doc.knowledge_base_id:
        kb_owner = (await db.execute(
            select(KnowledgeBase.owner_id).where(KnowledgeBase.id == doc.knowledge_base_id)
        )).scalar()
    owner = await rag._resolve_owner_user_id(kb_owner)
    if owner is None:
        raise HTTPException(
            status_code=409,
            detail="Document has no owner to attach visibility to — reindex it first",
        )
    atom_id = await atom_svc.create_with_source(
        atom_type="kb_document",
        owner_user_id=owner,
        tier=doc.circle_tier or 0,
        source_id=doc.id,
    )
    doc.atom_id = atom_id
    await db.flush()
    return atom_id


@router.patch("/documents/{document_id}/tier", response_model=DocumentResponse)
async def set_document_tier(
    document_id: int,
    body: SetDocumentTierRequest,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Set a document's circle tier (0 self … 4 public). Owner-gated.

    Resolves (or mints) the document's ``kb_document`` atom and delegates to
    ``AtomService.update_tier``, which cascades the new tier to the document's
    chunks + non-overridden facts. This keeps the frontend out of the atom-UUID
    id-space and closes the null-``atom_id`` gap the raw ``/api/atoms`` route
    can't handle for KB-less docs.
    """
    doc = await rag.get_document(document_id)
    if not doc:
        raise HTTPException(status_code=404, detail=f"Dokument {document_id} nicht gefunden")
    await _assert_document_tier_write(doc, user, db)

    # Decided BEFORE the commit and `expire_all()` below: `user` lives on this
    # same request session, and after the expiry reading its role is a lazy
    # load outside the greenlet -- the check would deny a permitted caller.
    paperless_visible = paperless_visible_to(user)

    atom_id = await _ensure_document_atom(doc, rag, db)
    await AtomService(db).update_tier(atom_id, {"tier": body.tier})
    await db.commit()

    # update_tier issues raw Core UPDATEs that don't expire ORM-tracked rows,
    # and the session runs expire_on_commit=False — so without expiring, the
    # re-read would return the identity-map-cached doc with its pre-update tier.
    db.expire_all()
    fresh = await rag.get_document(document_id)
    return DocumentResponse(**_doc_to_response_kwargs(fresh, paperless_visible=paperless_visible))


@router.post("/documents/tier")
async def bulk_set_document_tier(
    request: BulkSetDocumentTierRequest,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Set the circle tier for several documents at once. Owner-gated per doc.

    Mirrors ``/documents/move``: a single round-trip for a bulk selection.
    Documents the caller can't write are skipped (not fatal); missing ids are
    skipped. Returns the count actually updated.
    """
    updated = 0
    for doc_id in request.document_ids:
        doc = await rag.get_document(doc_id)
        if not doc:
            continue
        try:
            await _assert_document_tier_write(doc, user, db)
        except HTTPException as e:
            if e.status_code == 401:
                raise
            continue  # 403 → skip this doc, keep going
        atom_id = await _ensure_document_atom(doc, rag, db)
        await AtomService(db).update_tier(atom_id, {"tier": request.tier})
        updated += 1
    await db.commit()
    return {"message": f"{updated} Dokument(e) aktualisiert", "updated_count": updated, "tier": request.tier}


# =============================================================================
# Knowledge Base Management
# =============================================================================

@router.post("/bases", response_model=KnowledgeBaseResponse)
async def create_knowledge_base(
    data: KnowledgeBaseCreate,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Create a new knowledge base.

    Requires: kb.own or higher permission
    """
    # Permission check
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")

        user_perms = user.get_permissions()
        if not has_permission(user_perms, Permission.KB_OWN):
            raise HTTPException(status_code=403, detail="Permission required: kb.own or higher")

    try:
        kb = await rag.create_knowledge_base(
            data.name,
            data.description,
            owner_id=user.id if user else None,
            is_public=data.is_public,
        )

        return KnowledgeBaseResponse(
            id=kb.id,
            name=kb.name,
            description=kb.description,
            is_active=kb.is_active,
            is_public=kb.is_public,
            owner_id=kb.owner_id,
            owner_username=user.username if user else None,
            document_count=0,
            created_at=kb.created_at.isoformat() if kb.created_at else "",
            updated_at=kb.updated_at.isoformat() if kb.updated_at else "",
            permission="owner" if user else "admin"
        )

    except Exception as e:
        if "unique" in str(e).lower():
            raise HTTPException(status_code=400, detail=f"Knowledge Base '{data.name}' existiert bereits")
        raise HTTPException(status_code=500, detail=error_text_without_content(e))


def _counts_per_caller(user: User | None) -> bool:
    """Whether KB document counts go through the document reach filter: auth on
    and the caller below ``kb.all``. ``kb.all`` and auth-off count globally."""
    return bool(
        settings.auth_enabled
        and user is not None
        and not has_permission(user.get_permissions(), Permission.KB_ALL)
    )


async def _readable_knowledge_bases(
    all_bases: list[KnowledgeBase], user: User, db: AsyncSession
) -> list[KnowledgeBase]:
    """The KBs a caller below ``kb.all`` sees in the KB list: own, public (with
    ``kb.shared``), or shared to them (``kb_shares``). The single KB-list rule,
    used by ``GET /bases`` and by the per-caller count of ``GET /stats``."""
    from services.kb_shares_service import list_user_shared_kb_ids

    shared_kb_ids: set[int] = await list_user_shared_kb_ids(db, user.id)
    may_see_public = has_permission(user.get_permissions(), Permission.KB_SHARED)
    return [
        kb for kb in all_bases
        if kb.owner_id == user.id or (kb.is_public and may_see_public) or kb.id in shared_kb_ids
    ]


@router.get("/bases", response_model=list[KnowledgeBaseResponse])
async def list_knowledge_bases(
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """
    List knowledge bases, filtered by the user's permissions.

    - kb.all: all KBs
    - kb.shared: own + public + explicitly shared
    - kb.own: own + explicitly shared
    - kb.none (or no KB rung at all): none
    """
    # Get all KBs first. Below kb.all (auth on) each KB's document count runs
    # through the document reach filter, like the document list and /stats.
    all_bases = await rag.list_knowledge_bases(
        asker_id=(user.id if user else None), enforce_circles=_counts_per_caller(user)
    )

    # Filter by access if auth is enabled
    if settings.auth_enabled and user:
        user_perms = user.get_permissions()

        # kb.all = see everything
        if has_permission(user_perms, Permission.KB_ALL):
            accessible_bases = all_bases
        # kb.none (or no KB rung at all) = nothing. Not `has_permission(KB_NONE)`:
        # every higher rung implies kb.none, so that matched every user.
        elif holds_no_rung_above(user_perms, Permission.KB_NONE):
            return []
        else:
            accessible_bases = await _readable_knowledge_bases(all_bases, user, db)
    elif settings.auth_enabled and not user:
        # Auth enabled but no user = no access
        return []
    else:
        # Auth disabled = full access
        accessible_bases = all_bases

    # Batch-load all owner usernames in a single query
    owner_ids = {kb.owner_id for kb in accessible_bases if kb.owner_id}
    owner_map: dict[int, str] = {}
    if owner_ids:
        owner_result = await db.execute(
            select(User.id, User.username).where(User.id.in_(owner_ids))
        )
        owner_map = {row.id: row.username for row in owner_result.all()}

    # Fixes audit K2: previously `get_user_kb_permission(kb, ...)` was called
    # in the loop below, firing one atom_explicit_grants query per KB. The
    # batch helper pulls every grant in a single GROUP BY, and the rest of
    # the permission rules (owner / kb.all / public+kb.shared) resolve from
    # data we already have in memory.
    grants_by_kb: dict[int, str] = {}
    delete_switch_kbs: set[int] = set()
    user_has_kb_all = False
    user_has_kb_shared = False
    if settings.auth_enabled and user:
        user_perms = user.get_permissions()
        user_has_kb_all = has_permission(user_perms, Permission.KB_ALL)
        user_has_kb_shared = has_permission(user_perms, Permission.KB_SHARED)
        kb_ids_for_grants = [kb.id for kb in accessible_bases]
        if kb_ids_for_grants and not user_has_kb_all:
            from services.kb_shares_service import (
                get_user_kb_delete_switches,
                get_user_kb_permission_levels,
            )
            grants_by_kb = await get_user_kb_permission_levels(
                db, user.id, kb_ids_for_grants
            )
            delete_switch_kbs = await get_user_kb_delete_switches(
                db, user.id, kb_ids_for_grants
            )

    def _resolve_can_delete_kb(kb: KnowledgeBase) -> bool:
        """Same rule as check_kb_access(..., "delete_kb")."""
        if not settings.auth_enabled or not user or user_has_kb_all:
            return True
        return kb.owner_id == user.id

    def _resolve_can_delete(kb: KnowledgeBase) -> bool:
        """Same rule as check_kb_access(..., "delete")."""
        if not settings.auth_enabled or not user or user_has_kb_all:
            return True
        return kb.owner_id == user.id or kb.id in delete_switch_kbs

    def _resolve_permission(kb: KnowledgeBase) -> str | None:
        if not settings.auth_enabled or not user:
            return "admin"
        if user_has_kb_all:
            return "admin"
        if kb.owner_id == user.id:
            return "owner"
        grant = grants_by_kb.get(kb.id)
        if grant:
            return grant
        if getattr(kb, "is_public", False) and user_has_kb_shared:
            return "read"
        return None

    # Build response with user-specific info
    response = []
    for kb in accessible_bases:
        perm = _resolve_permission(kb)
        owner_username = owner_map.get(kb.owner_id) if kb.owner_id else None

        response.append(KnowledgeBaseResponse(
            id=kb.id,
            name=kb.name,
            description=kb.description,
            is_active=kb.is_active,
            is_public=kb.is_public if hasattr(kb, 'is_public') else False,
            owner_id=kb.owner_id if hasattr(kb, 'owner_id') else None,
            owner_username=owner_username,
            document_count=getattr(kb, '_document_count', 0),
            created_at=kb.created_at.isoformat() if kb.created_at else "",
            updated_at=kb.updated_at.isoformat() if kb.updated_at else "",
            permission=perm,
            can_delete=_resolve_can_delete(kb),
            can_delete_kb=_resolve_can_delete_kb(kb),
        ))

    return response


@router.get("/bases/{kb_id}", response_model=KnowledgeBaseResponse)
async def get_knowledge_base(
    kb_id: int,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """Fetch a knowledge base by id."""
    kb = await rag.get_knowledge_base(kb_id)

    if not kb:
        raise HTTPException(status_code=404, detail="Knowledge Base nicht gefunden")

    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if not await check_kb_access(kb, user, "read", db):
            raise HTTPException(status_code=403, detail="No access to this knowledge base")

    return KnowledgeBaseResponse(
        id=kb.id,
        name=kb.name,
        description=kb.description,
        is_active=kb.is_active,
        document_count=await rag.count_kb_documents(
            kb.id, asker_id=(user.id if user else None), enforce_circles=_counts_per_caller(user)
        ),
        created_at=kb.created_at.isoformat() if kb.created_at else "",
        updated_at=kb.updated_at.isoformat() if kb.updated_at else ""
    )


@router.delete("/bases/{kb_id}")
async def delete_knowledge_base(
    kb_id: int,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """Delete a knowledge base with all its documents."""
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        kb = await rag.get_knowledge_base(kb_id)
        # The KB itself: owner or kb.all only (no share level, no switch).
        if kb and not await check_kb_access(kb, user, "delete_kb", db):
            raise HTTPException(status_code=403, detail="No delete access to this knowledge base")
    success = await rag.delete_knowledge_base(kb_id)

    if not success:
        raise HTTPException(status_code=404, detail="Knowledge Base nicht gefunden")

    return {"message": "Knowledge Base erfolgreich gelöscht", "id": kb_id}


# =============================================================================
# RAG Search
# =============================================================================

@router.post("/search", response_model=SearchResponse)
async def search_knowledge(
    request: SearchRequest,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Search the knowledge base.

    Returns the most relevant chunks for a query.
    """
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        user_perms = user.get_permissions()
        if holds_no_rung_above(user_perms, Permission.KB_NONE):
            raise HTTPException(status_code=403, detail="No knowledge base access")
        # No KB-level 403 for a KB filter (#1469): rag.search applies the
        # retrieval rule per chunk (user_id below), so a caller without a KB
        # share still finds the documents of that KB he reaches by tier or
        # grant, and nothing else.
    results = await rag.search(
        query=request.query,
        top_k=request.top_k,
        knowledge_base_id=request.knowledge_base_id,
        similarity_threshold=request.similarity_threshold,
        user_id=user.id if user else None,
    )

    return SearchResponse(
        query=request.query,
        results=[
            SearchResult(
                chunk=SearchResultChunk(
                    id=r["chunk"]["id"],
                    content=r["chunk"]["content"],
                    chunk_index=r["chunk"]["chunk_index"],
                    page_number=r["chunk"]["page_number"],
                    section_title=r["chunk"]["section_title"],
                    chunk_type=r["chunk"]["chunk_type"]
                ),
                document=SearchResultDocument(
                    id=r["document"]["id"],
                    filename=r["document"]["filename"],
                    title=r["document"]["title"]
                ),
                similarity=r["similarity"]
            )
            for r in results
        ],
        count=len(results)
    )


@router.get("/search")
async def search_knowledge_get(
    q: str = Query(..., min_length=1, description="Suchanfrage"),
    top_k: int = Query(5, ge=1, le=20),
    knowledge_base_id: int | None = Query(None),
    threshold: float | None = Query(None, ge=0, le=1, description="Similarity threshold (0-1)"),
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Search the knowledge base (GET variant).
    """
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        user_perms = user.get_permissions()
        if holds_no_rung_above(user_perms, Permission.KB_NONE):
            raise HTTPException(status_code=403, detail="No knowledge base access")
        # No KB-level 403 for a KB filter (#1469): rag.search applies the
        # retrieval rule per chunk (user_id below), so a caller without a KB
        # share still finds the documents of that KB he reaches by tier or
        # grant, and nothing else.
    results = await rag.search(
        query=q,
        top_k=top_k,
        knowledge_base_id=knowledge_base_id,
        similarity_threshold=threshold,
        user_id=user.id if user else None,
    )

    return {
        "query": q,
        "results": results,
        "count": len(results)
    }


@router.post("/documents/{document_id}/search")
async def search_in_document(
    document_id: int,
    query: str = Body(..., embed=True),
    top_k: int = Body(5, ge=1, le=20),
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """Searches only inside one specific document"""
    # Check that the document exists
    doc = await rag.get_document(document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Dokument nicht gefunden")

    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if not await check_document_access(doc, user, "read", db):
            raise HTTPException(status_code=403, detail="No access to this document")

    results = await rag.search_by_document(
        query=query,
        document_id=document_id,
        top_k=top_k
    )

    return {
        "document_id": document_id,
        "query": query,
        "results": results,
        "count": len(results)
    }


# =============================================================================
# Statistics
# =============================================================================

@router.get("/stats", response_model=StatsResponse)
async def get_knowledge_stats(
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Return statistics about the knowledge base -- counted per caller.

    Auth on and below ``kb.all``: documents and chunks through the document
    reach filter (the one of the document list), KBs through the KB-list rule.
    ``kb.all`` and auth-off count everything."""
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        user_perms = user.get_permissions()
        if not has_permission(user_perms, Permission.KB_OWN):
            raise HTTPException(status_code=403, detail="Permission required: kb.own or higher")
    if _counts_per_caller(user):
        all_bases = await rag.list_knowledge_bases(asker_id=user.id, enforce_circles=True)
        bases = await _readable_knowledge_bases(all_bases, user, db)
        stats = await rag.get_stats(
            asker_id=user.id, enforce_circles=True, knowledge_base_ids={kb.id for kb in bases}
        )
    else:
        stats = await rag.get_stats(asker_id=None, enforce_circles=False, knowledge_base_ids=None)
    return StatsResponse(**stats)


# =============================================================================
# Model Status
# =============================================================================

@router.post("/reindex-fts")
async def reindex_fts(
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user)
):
    """Rebuild the GIN index over ``document_chunks.search_vector``.

    Post-pc20260529 the search_vector column is GENERATED (multilingual
    union of ``to_tsvector`` across FTS_LANGUAGES) and always reflects
    the current ``content``. No row-level repopulation is needed or
    possible — UPDATEs to a GENERATED column raise. This endpoint exists
    so operators retain a way to rebuild the GIN index if it ever
    becomes bloated after a large delete/update cycle, or to recover an
    INVALID index from an interrupted CONCURRENTLY build.

    Uses ``REINDEX INDEX CONCURRENTLY`` — retrieval keeps working
    against the existing index during the rebuild; Postgres swaps the
    new index in atomically when ready.

    **Operator caveats:**
      - The request blocks until the rebuild completes — for large
        corpora this can take minutes. Don't run from a UI handler
        that has a short request timeout; use the CLI or a job runner.
      - Postgres builds a shadow index alongside the existing one
        during the rebuild, doubling the on-disk size of this index
        for the duration. Ensure free disk capacity.
      - A request cancellation (client disconnect / FastAPI timeout)
        does NOT cancel the Postgres-side build — it continues until
        completion or its own failure. If it fails post-cancel, it may
        leave a ``*_ccnew`` INVALID index that needs manual cleanup.

    Admin-only when auth is enabled.
    """
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        user_perms = user.get_permissions()
        if not has_permission(user_perms, Permission.KB_ALL):
            raise HTTPException(status_code=403, detail="Admin permission required: kb.all")

    result = await rag.reindex_fts()
    return result


@router.post("/rag-eval")
async def run_rag_evaluation(
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_optional_user),
    test_file: str | None = None,
):
    """
    Run RAG quality assessment pipeline with LLM-as-Judge scoring.

    Returns context relevance, faithfulness, answer quality, and source accuracy.
    Admin-only when auth is enabled.
    """
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        user_perms = user.get_permissions()
        if not has_permission(user_perms, Permission.KB_ALL):
            raise HTTPException(status_code=403, detail="Admin permission required: kb.all")

    from services.rag_eval_service import RAGEvalService
    assessment_svc = RAGEvalService(db)
    test_cases = assessment_svc.load_test_cases(test_file)
    results = await assessment_svc.evaluate(test_cases)
    return results


@router.get("/models/status")
async def get_model_status():
    """Check whether the models needed for RAG are available."""
    from services.ollama_service import OllamaService

    ollama = OllamaService()
    status = await ollama.ensure_rag_models_loaded()

    all_ready = all(status.values())

    return {
        "ready": all_ready,
        "models": status,
        "message": "Alle RAG-Modelle verfügbar" if all_ready else "Einige Modelle fehlen"
    }


# =============================================================================
# Knowledge Base Sharing
# =============================================================================

@router.get("/bases/{kb_id}/permissions", response_model=list[KBPermissionResponse])
async def list_kb_permissions(
    kb_id: int,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """
    List all permissions for a knowledge base. Owner or admin only.

    One row per ``kb_shares`` grantee (``kind="kb_share"``), plus one per person
    who holds only grants on documents of the KB (``kind="document_grants"``, no
    KB level, a document count; #1446) -- they still read those documents, so the
    owner must see and be able to revoke them (kb_shares_service.list_kb_shares).
    The `id` field in the response is the granted_to_user_id (same thing
    the revoke endpoint's {permission_id} path param now accepts).
    """
    kb = await rag.get_knowledge_base(kb_id)
    if not kb:
        raise HTTPException(status_code=404, detail="Knowledge Base not found")

    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")

        user_perm = await get_user_kb_permission(kb, user, db)
        if user_perm not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="Only owner or admin can view permissions")

    from services.kb_shares_service import list_kb_shares
    shares = await list_kb_shares(db, kb_id)

    # Batch-load all referenced users
    all_user_ids: set[int] = set()
    for s in shares:
        all_user_ids.add(s["user_id"])
        if s["granted_by"]:
            all_user_ids.add(s["granted_by"])

    user_map: dict[int, User] = {}
    if all_user_ids:
        user_result = await db.execute(select(User).where(User.id.in_(all_user_ids)))
        user_map = {u.id: u for u in user_result.scalars().all()}

    response = []
    for s in shares:
        perm_user = user_map.get(s["user_id"])
        granter = user_map.get(s["granted_by"]) if s["granted_by"] else None
        response.append(KBPermissionResponse(
            id=s["user_id"],
            user_id=s["user_id"],
            username=perm_user.username if perm_user else "Unknown",
            kind=s["kind"],
            permission=s["permission"],
            documents=s["documents"],
            granted_by=s["granted_by"],
            granted_by_username=granter.username if granter else None,
            created_at=s["granted_at"].isoformat() if s["granted_at"] else "",
            can_delete=s["can_delete"],
        ))
    return response


def _may_set_delete_switch(kb: KnowledgeBase, user: User | None) -> bool:
    """Who may set or clear a share's ``can_delete``: the KB owner or kb.all."""
    if not settings.auth_enabled:
        return True
    if not user:
        return False
    return kb.owner_id == user.id or has_permission(user.get_permissions(), Permission.KB_ALL)


@router.post("/bases/{kb_id}/share", response_model=KBPermissionResponse)
async def share_knowledge_base(
    kb_id: int,
    data: KBPermissionCreate,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """Share a knowledge base with another user. Owner or admin only."""
    kb = await rag.get_knowledge_base(kb_id)
    if not kb:
        raise HTTPException(status_code=404, detail="Knowledge Base not found")

    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")

        user_perm = await get_user_kb_permission(kb, user, db)
        if user_perm not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="Only owner or admin can share")

    # The delete switch is the OWNER's (or kb.all's), not a share manager's:
    # get_user_kb_permission() above says "admin" for kb.all AND for an admin
    # grantee, so it cannot decide this. An admin grantee keeps managing shares;
    # its upsert leaves the stored switch as it is (can_delete=None), and naming
    # the switch at all is refused.
    if data.can_delete is not None and not _may_set_delete_switch(kb, user):
        raise HTTPException(
            status_code=403,
            detail="Only the owner may grant or withdraw the right to delete",
        )

    target_result = await db.execute(select(User).where(User.id == data.user_id))
    target_user = target_result.scalar_one_or_none()
    if not target_user:
        raise HTTPException(status_code=404, detail="Target user not found")

    if user and target_user.id == user.id:
        raise HTTPException(status_code=400, detail="Cannot share with yourself")

    if kb.owner_id and target_user.id == kb.owner_id:
        raise HTTPException(status_code=400, detail="User is already the owner")

    from services.kb_shares_service import list_kb_shares, share_kb, user_may_delete_in_kb
    # A share that carries the switch is the owner's to change or replace: an
    # admin grantee could otherwise downgrade it, or revoke and re-create it
    # without the switch.
    if not _may_set_delete_switch(kb, user) and await user_may_delete_in_kb(
        db, kb_id, data.user_id
    ):
        raise HTTPException(
            status_code=403,
            detail="Only the owner may change a share that carries the right to delete",
        )
    await share_kb(
        db, kb_id,
        target_user_id=data.user_id,
        permission_level=data.permission,
        granted_by=user.id if user else None,
        can_delete=data.can_delete,
    )

    # Fetch the share row to echo back
    shares = await list_kb_shares(db, kb_id)
    share_row = next((s for s in shares if s["user_id"] == data.user_id), None)
    granted_at = share_row["granted_at"].isoformat() if share_row and share_row["granted_at"] else ""

    return KBPermissionResponse(
        id=data.user_id,
        user_id=data.user_id,
        username=target_user.username,
        kind="kb_share",
        permission=data.permission,
        granted_by=user.id if user else None,
        granted_by_username=user.username if user else None,
        created_at=granted_at,
        can_delete=bool(share_row and share_row["can_delete"]),
    )


@router.delete("/bases/{kb_id}/permissions/{permission_id}")
async def revoke_kb_permission(
    kb_id: int,
    permission_id: int,
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Revoke a user's access to a knowledge base. Owner or admin only.

    Lane C: `permission_id` is now the `granted_to_user_id` (matches the
    `id` field returned by the list endpoint). Revokes both kinds of entry: the
    kb_shares row and the person's grants on the KB's documents. A
    ``document_grants`` entry has no delete switch, so the switch rule does not
    apply; who may revoke is the same as for a share.
    """
    kb = await rag.get_knowledge_base(kb_id)
    if not kb:
        raise HTTPException(status_code=404, detail="Knowledge Base not found")

    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")

        user_perm = await get_user_kb_permission(kb, user, db)
        if user_perm not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="Only owner or admin can revoke permissions")

    from services.kb_shares_service import revoke_kb_share, user_may_delete_in_kb
    if not _may_set_delete_switch(kb, user) and await user_may_delete_in_kb(
        db, kb_id, permission_id
    ):
        raise HTTPException(
            status_code=403,
            detail="Only the owner may revoke a share that carries the right to delete",
        )
    removed = await revoke_kb_share(db, kb_id, target_user_id=permission_id)
    if removed == 0:
        raise HTTPException(status_code=404, detail="Permission not found")

    return {"message": "Permission revoked"}


@router.patch("/bases/{kb_id}/public")
async def set_kb_public(
    kb_id: int,
    is_public: bool = Body(..., embed=True),
    rag: RAGService = Depends(get_rag_service),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Set a knowledge base as public or private.

    Only owner or admin can change visibility.
    """
    kb = await rag.get_knowledge_base(kb_id)
    if not kb:
        raise HTTPException(status_code=404, detail="Knowledge Base not found")

    # Check access
    if settings.auth_enabled:
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")

        user_perm = await get_user_kb_permission(kb, user, db)
        if user_perm not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="Only owner or admin can change visibility")

    kb.is_public = is_public
    await db.commit()

    return {"message": f"Knowledge Base is now {'public' if is_public else 'private'}", "is_public": is_public}
