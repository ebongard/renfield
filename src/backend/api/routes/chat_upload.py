"""
Chat Upload API Routes

Upload documents directly in chat for quick text extraction.
Optionally index into RAG knowledge base or forward to Paperless-NGX.
"""
import base64
import hashlib
import json
import os
import uuid
from pathlib import Path

import aiofiles
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, UploadFile
from loguru import logger
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    CHAT_PAPERLESS_INTENT_REQUESTED,
    DOC_STATUS_FAILED,
    DOC_STATUS_PENDING,
    UPLOAD_STATUS_COMPLETED,
    UPLOAD_STATUS_FAILED,
    UPLOAD_STATUS_PROCESSING,
    ChatUpload,
    Conversation,
    KnowledgeBase,
)
from models.permissions import Permission
from services.auth_service import get_optional_user, require_permission
from services.chat_paperless_split import route_chat_filing, settle_intent
from services.circle_sql import conversations_circles_filter
from services.conversation_service import ConversationService
from services.database import AsyncSessionLocal, get_db
from services.document_processor import DocumentProcessor
from services.ingest_common import get_or_create_owned_kb
from utils.config import settings
from utils.log_safety import error_text_without_content, logged_content

from .chat_upload_schemas import (
    INDEX_STATUS_DUPLICATE,
    INDEX_STATUS_QUEUED,
    INDEX_STATUS_REQUEUED,
    ChatUploadResponse,
    CleanupResponse,
    EmailForwardRequest,
    EmailForwardResponse,
    IndexRequest,
    IndexResponse,
    PaperlessResponse,
    SimbaCategoriesResponse,
    SimbaSuggestResponse,
    SimbaUploadRequest,
    SimbaUploadResponse,
)
from .knowledge import check_kb_access

router = APIRouter()

# Shown on the attachment chip when no text could be extracted (a crash, or
# a file without any text). Fixed text, no exception detail: that can quote
# the document's content.
EXTRACTION_FAILED_MESSAGE = "No text could be extracted"

_document_processor: DocumentProcessor | None = None


def _get_processor() -> DocumentProcessor:
    global _document_processor
    if _document_processor is None:
        _document_processor = DocumentProcessor()
    return _document_processor


@router.post("/upload", response_model=ChatUploadResponse)
async def upload_chat_document(
    file: UploadFile = File(...),
    session_id: str = Form(...),
    knowledge_base_id: int | None = Form(None),
    db: AsyncSession = Depends(get_db),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    user=Depends(get_optional_user),
):
    """
    Upload a document in chat for quick text extraction.

    Returns extracted text preview and metadata.
    """
    # Fail closed under auth: an anonymous upload would be auto-indexed into
    # the ownerless "Chat Uploads" KB, whose documents' atom owner falls back
    # to the first user (the admin) — the same exposure the per-owner KB ends.
    if settings.auth_enabled and not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    if settings.auth_enabled and not await _may_write_session(db, session_id, user):
        raise HTTPException(
            status_code=403, detail="No write access to this conversation",
        )

    # Validate file extension
    filename = file.filename or "unknown"
    ext = Path(filename).suffix.lower().lstrip('.')
    if ext not in settings.allowed_extensions_list:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format: .{ext}",
        )

    # Read file content
    content = await file.read()

    # Validate file size
    max_bytes = settings.max_file_size_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=400,
            detail=f"File too large (max. {settings.max_file_size_mb}MB)",
        )

    # Compute SHA256 hash
    file_hash = hashlib.sha256(content).hexdigest()

    # Save file to upload dir
    upload_dir = Path(settings.upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)

    safe_name = os.path.basename(filename.replace("\x00", ""))
    unique_filename = f"{uuid.uuid4().hex}_{safe_name}"
    file_path = upload_dir / unique_filename

    try:
        async with aiofiles.open(file_path, 'wb') as f:
            await f.write(content)
    except Exception as e:
        logger.error(f"Chat upload: saving the file failed: {error_text_without_content(e)}")
        raise HTTPException(status_code=500, detail="File save failed")

    # Create the row up-front in PROCESSING state so the client gets an id right
    # away. Text extraction (OCR) can run well past the client's 30s timeout for
    # large/scanned docs (was: synchronous extract → ECONNABORTED on the upload
    # POST). It now runs in a background task that, when done, PUSHES an
    # `upload_processed` event over the chat WS (no client polling).
    upload = ChatUpload(
        session_id=session_id,
        filename=safe_name,
        file_type=ext,
        file_size=len(content),
        file_hash=file_hash,
        extracted_text=None,
        status=UPLOAD_STATUS_PROCESSING,
        error_message=None,
        knowledge_base_id=knowledge_base_id,
        file_path=str(file_path),
        # From the authenticated caller only — never from a form field (#1459).
        uploaded_by_user_id=user.id if user else None,
    )
    db.add(upload)
    await db.commit()
    await db.refresh(upload)

    background_tasks.add_task(
        _extract_and_finalize,
        upload_id=upload.id,
        file_path=str(file_path),
        user_id=user.id if user else None,
        session_id=session_id,
        safe_name=safe_name,
        file_hash=file_hash,
    )

    return ChatUploadResponse(
        id=upload.id,
        filename=upload.filename,
        file_type=upload.file_type,
        file_size=upload.file_size,
        status=upload.status,  # "processing" — result pushed over the chat WS
        text_preview=None,
        error_message=None,
        created_at=upload.created_at.isoformat() if upload.created_at else "",
    )


async def _extract_and_finalize(
    *,
    upload_id: int,
    file_path: str,
    user_id: int | None,
    session_id: str,
    safe_name: str,
    file_hash: str,
) -> None:
    """Background worker for an async chat upload: extract text (OCR), persist it
    on the ChatUpload row, then fire the KG hook + auto-index. Runs AFTER the
    upload response, so slow OCR can't time out the client. Uses its own DB
    session (the request's is already closed)."""
    extracted_text = None
    status = UPLOAD_STATUS_COMPLETED
    error_message = None
    try:
        extracted_text = await _get_processor().extract_text_only(file_path)
    except Exception as e:
        logger.error(f"Chat upload {upload_id}: text extraction failed: {error_text_without_content(e)}")
        extracted_text = None
    # No usable text — None, "" or whitespace only — is FAILED with a fixed
    # message the user sees on the chip, never COMPLETED with nothing behind
    # it (#1830), and never the exception text (it can quote the document).
    # ``extract_text_only`` returns None both for a crash and for an image or
    # scan without any text, so the call site cannot tell them apart; that is
    # why FAILED here means "no text", not "file unusable": the file is
    # stored, and the forwarding actions (Paperless, e-mail, KB) stay
    # available on such an upload (AttachmentQuickActions).
    if extracted_text is None or not extracted_text.strip():
        extracted_text = None
        status = UPLOAD_STATUS_FAILED
        error_message = EXTRACTION_FAILED_MESSAGE

    try:
        async with AsyncSessionLocal() as db:
            upload = await db.get(ChatUpload, upload_id)
            if upload is None:
                logger.warning(f"Chat upload {upload_id} vanished before finalize")
                return
            upload.extracted_text = extracted_text
            upload.status = status
            upload.error_message = error_message
            await db.commit()
    except Exception as e:
        logger.error(f"Chat upload {upload_id}: status persist failed: {error_text_without_content(e)}")
        return

    # Push the extraction result over the chat WebSocket so the attachment chip
    # flips from "processing" to ready (or failed) — no client polling.
    if session_id:
        try:
            from api.websocket.shared import notify_session
            await notify_session(session_id, {
                "type": "upload_processed",
                "upload_id": upload_id,
                "filename": safe_name,
                "status": status,
                "text_preview": extracted_text[:500] if extracted_text else None,
                "error": error_message,
            })
        except Exception as e:
            logger.warning(f"Chat upload {upload_id}: notify_session failed: {error_text_without_content(e)}")

    if status != UPLOAD_STATUS_COMPLETED:
        return

    # KG extraction (fire-and-forget) — mirrors the old inline path.
    if extracted_text and settings.knowledge_graph_enabled:
        try:
            from utils.hooks import run_hooks
            await run_hooks(
                "post_document_ingest",
                # In sections, as for a knowledge-base document: one call over a
                # whole long file finds only its most prominent names.
                chunks=[c["text"] for c in _get_processor()._simple_chunk(extracted_text)],
                document_id=None,
                user_id=user_id,
            )
        except Exception as e:
            logger.warning(f"Chat upload {upload_id}: KG hook failed: {error_text_without_content(e)}")

    if settings.chat_upload_auto_index:
        await _auto_index_to_kb(
            upload_id, file_path, safe_name, file_hash, session_id=session_id,
            user_id=user_id,
        )


# ============================================================================
# Manual KB Index Endpoint
# ============================================================================


async def _get_owned_upload(
    db: AsyncSession,
    upload_id: int,
    user,
) -> ChatUpload | None:
    """Fetch a ChatUpload, scoped to the conversations the caller can REACH.

    Access model: ChatUpload rows carry ``session_id`` only; the link back to a
    user runs through the conversation. We join chat_uploads → conversations and
    apply the same four-branch circle filter the conversation itself uses
    (auth-on §8.1) — an attachment follows the thread it hangs in. Owner
    equality would show a member the message and 404 the image inside it, a
    visible break in one and the same conversation.

    When ``user`` is None (AUTH_ENABLED=false or anonymous dev setup), the
    scoping filter is skipped — matches the single-user fallback convention
    established in #433. In auth-enabled multi-user mode, an out-of-reach lookup
    returns None (soft 404) rather than a 403, so the response doesn't leak
    the existence of other users' uploads.

    Auth on and no user (anonymous request) → None, fail-closed: skipping the
    filter there would hand any upload to an unauthenticated caller.
    """
    if settings.auth_enabled and user is None:
        return None
    query = select(ChatUpload).where(ChatUpload.id == upload_id)
    if user is not None:
        query = query.join(
            Conversation, Conversation.session_id == ChatUpload.session_id,
        )
        if settings.auth_enabled:
            clause, params = conversations_circles_filter(user.id, alias="conversations")
            query = query.where(text(clause).bindparams(**params))
        else:
            query = query.where(Conversation.user_id == user.id)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def _may_write_session(db: AsyncSession, session_id: str, user) -> bool:
    """May the caller attach a file to conversation ``session_id``? (auth on)

    The SAME rule the chat's own message write applies
    (``ConversationService.save_message`` with ``enforce_ownership``): an
    existing conversation must be within the caller's REACH
    (``ConversationService.reaches``, the four-branch circle filter) — so a
    member may attach to a shared room thread they may post in, and nobody
    may attach to a thread they cannot reach; an ownerless one reaches nobody.
    No row yet is a brand-new session the client minted: the browser attaches
    before its first message creates the conversation, and that message then
    creates it for this caller — allowed, as in ``save_message``.
    """
    conversation_id = (await db.execute(
        select(Conversation.id).where(Conversation.session_id == session_id)
    )).scalar_one_or_none()
    if conversation_id is None:
        return True
    return await ConversationService(db).reaches(conversation_id, user.id)


async def _caller_owns_upload(db: AsyncSession, upload: ChatUpload, user) -> bool:
    """True when the upload is the caller's own: they UPLOADED it, or it hangs
    in a conversation they OWN.

    ``uploaded_by_user_id`` (#1459) lets a member of a shared room thread file
    or forward their own attachment, which the thread owner (e.g. the kitchen
    device account) still may as well. A row from before the column existed
    has NULL there and keeps the owner-only rule — nobody is guessed. A
    conversation without an owner belongs to nobody here — fail-closed.
    """
    if upload.uploaded_by_user_id == user.id:  # NULL never matches
        return True
    owner_id = (await db.execute(
        select(Conversation.user_id)
        .where(Conversation.session_id == upload.session_id)
    )).scalar_one_or_none()
    return owner_id is not None and owner_id == user.id


@router.get("/upload/{upload_id}", response_model=ChatUploadResponse)
async def get_chat_upload(
    upload_id: int,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_optional_user),
):
    """Status-read for a chat upload (status + preview + error). The live update
    is PUSHED over the chat WS (``upload_processed``); the frontend does NOT poll
    this — it exists as a reconnect-recovery / debugging fallback. Ownership-scoped."""
    upload = await _get_owned_upload(db, upload_id, user)
    if upload is None:
        raise HTTPException(status_code=404, detail="Upload not found")
    return ChatUploadResponse(
        id=upload.id,
        filename=upload.filename,
        file_type=upload.file_type,
        file_size=upload.file_size,
        status=upload.status,
        text_preview=upload.extracted_text[:500] if upload.extracted_text else None,
        error_message=upload.error_message,
        created_at=upload.created_at.isoformat() if upload.created_at else "",
    )


@router.post("/upload/{upload_id}/index", response_model=IndexResponse)
async def index_chat_upload(
    upload_id: int,
    request: IndexRequest,
    db: AsyncSession = Depends(get_db),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    user=Depends(get_optional_user),
):
    """Index a chat upload into a RAG knowledge base.

    Queues the upload for the document worker and returns at once with
    ``status="queued"``; the outcome reaches the chat as a ``document_ready``
    / ``document_error`` push. A file the KB already holds is linked, not
    filed twice: ``status="duplicate"``; one the worker left failed is
    retried: ``status="requeued"``.

    Under auth this is a WRITE twice over, and both halves are checked:

    - the upload must be the caller's own — they uploaded it, or they own the
      conversation it hangs in (``_caller_owns_upload``): reaching it through
      a shared conversation (circle reach) is enough to read it, not to file
      it — the filed document gets an owner, and that must not become
      somebody else's content;
    - the target KB must be one the caller may write (``check_kb_access``:
      owner, ``kb.all``, or an explicit write/admin share). The KB owner is
      granted every document in the KB and becomes the document's atom owner,
      so filing into a foreign KB hands the upload to that user.
    """
    if settings.auth_enabled and user is None:
        raise HTTPException(status_code=401, detail="Authentication required")

    # Fetch upload (scoped to the authenticated user's conversations)
    upload = await _get_owned_upload(db, upload_id, user)
    if not upload:
        raise HTTPException(status_code=404, detail="Upload not found")
    if settings.auth_enabled and not await _caller_owns_upload(db, upload, user):
        raise HTTPException(
            status_code=403, detail="Only the owner of this upload can index it",
        )

    # Check file exists on disk
    if not upload.file_path or not Path(upload.file_path).is_file():
        raise HTTPException(status_code=400, detail="File no longer available on disk")

    # Already indexed?
    if upload.document_id is not None:
        raise HTTPException(status_code=409, detail="Already indexed")

    # Verify KB exists
    kb_result = await db.execute(
        select(KnowledgeBase).where(KnowledgeBase.id == request.knowledge_base_id)
    )
    kb = kb_result.scalar_one_or_none()
    if not kb:
        raise HTTPException(status_code=404, detail="Knowledge base not found")
    if not await check_kb_access(kb, user, "write", db):
        raise HTTPException(
            status_code=403, detail="No write access to this knowledge base",
        )

    # The same seam as the auto-index path: a pending Document row and a job
    # for the document worker — never Docling in the API pod (#1829). Owner
    # and tier come from the KB server-side; the actor is the caller.
    upload_filename = upload.filename
    upload_session_id = upload.session_id
    try:
        doc_id, chunk_count, outcome = await _file_upload_into_kb(
            db,
            upload_id=upload.id,
            kb_id=kb.id,
            file_path=upload.file_path,
            filename=upload_filename,
            file_hash=upload.file_hash,
            actor_user_id=user.id if user else None,
        )
    except _WorkerUnavailable:
        raise HTTPException(status_code=503, detail="Document worker unavailable")
    except IntegrityError:
        # Not the hash race (that one is a clean duplicate): an FK / NOT NULL
        # failure. Opaque — never the failed statement in the response body.
        raise HTTPException(status_code=500, detail="Database integrity error")

    # Follow the worker in the background and push document_ready /
    # document_error to the chat, as for an auto-indexed attachment.
    background_tasks.add_task(
        _track_kb_index, upload_id, doc_id, request.knowledge_base_id,
        upload_filename, upload_session_id,
    )

    messages = {
        INDEX_STATUS_QUEUED: "Queued for indexing",
        INDEX_STATUS_REQUEUED: "Queued again after a failed attempt",
        INDEX_STATUS_DUPLICATE: "Already in this knowledge base",
    }
    return IndexResponse(
        success=True,
        status=outcome,
        document_id=doc_id,
        knowledge_base_id=request.knowledge_base_id,
        # Only a linked existing document has chunks to report yet.
        chunk_count=chunk_count if outcome == INDEX_STATUS_DUPLICATE else None,
        message=messages[outcome],
    )


# ============================================================================
# Paperless Forward Endpoint
# ============================================================================


@router.post("/upload/{upload_id}/paperless", response_model=PaperlessResponse)
async def forward_to_paperless(
    upload_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_optional_user),
):
    """Forward a chat upload to Paperless-NGX via MCP."""
    # Fetch upload (scoped to the authenticated user's conversations)
    upload = await _get_owned_upload(db, upload_id, user)
    if not upload:
        raise HTTPException(status_code=404, detail="Upload not found")

    # Check file exists on disk
    if not upload.file_path or not Path(upload.file_path).is_file():
        raise HTTPException(status_code=400, detail="File no longer available on disk")

    # A batch PDF is cut into its letters at ingest; file those, never the
    # combined original (services/chat_paperless_split.py).
    routed = await route_chat_filing(db, upload)
    if routed is not None:
        return PaperlessResponse(success=True, message=routed["message"])

    # Get MCP manager
    manager = getattr(request.app.state, "mcp_manager", None)
    if not manager:
        raise HTTPException(status_code=503, detail="MCP not available")

    # Read and base64-encode file
    async with aiofiles.open(upload.file_path, 'rb') as f:
        file_bytes = await f.read()
    file_content_base64 = base64.b64encode(file_bytes).decode("ascii")

    # Build the upload-tool params. Default is filename-only — same as the
    # pre-auto-extraction behaviour, kept as the safe fallback if the
    # extractor errors. The metadata-extraction block below populates
    # additional fields (correspondent, document_type, tags, etc.) when
    # they resolve cleanly against the live Paperless taxonomy.
    upload_params: dict = {
        "title": upload.filename,
        "filename": upload.filename,
        "file_content_base64": file_content_base64,
    }
    extracted_fields: list[str] = []  # for the response message

    # Auto-extract metadata. Same pipeline the audit flow uses, just with
    # the ambiguity-resolution step skipped — only EXACT/strong-fuzzy
    # resolutions on the live taxonomy go into upload_params. Anything
    # the extractor flagged as needing user decision is dropped silently
    # so this stays a one-click action; users who want curation reach for
    # the audit flow instead.
    try:
        from services.paperless_metadata_extractor import PaperlessMetadataExtractor

        extractor = PaperlessMetadataExtractor(mcp_manager=manager)
        extraction = await extractor.extract(
            attachment_id=upload_id,
            session_id=upload.session_id,
            lang="de",
        )
        if extraction.error:
            logger.info(
                f"Paperless metadata extraction returned an error; "
                f"falling back to filename-only: {extraction.error}"
            )
        else:
            meta = extraction.metadata
            if meta.title:
                upload_params["title"] = meta.title
                extracted_fields.append("title")
            if meta.correspondent:
                upload_params["correspondent"] = meta.correspondent
                extracted_fields.append("correspondent")
            if meta.document_type:
                upload_params["document_type"] = meta.document_type
                extracted_fields.append("type")
            if meta.tags:
                upload_params["tags"] = meta.tags
                extracted_fields.append(f"{len(meta.tags)} tags")
            if meta.storage_path:
                upload_params["storage_path"] = meta.storage_path
                extracted_fields.append("path")
            if meta.created_date:
                upload_params["created_date"] = meta.created_date.isoformat()
                extracted_fields.append("date")
    except Exception as e:
        # The extractor is best-effort; never let it block the bare upload.
        # OCR failures, taxonomy fetch errors, and LLM timeouts all funnel
        # here. The user still gets the document into Paperless — just
        # without auto-filled metadata.
        logger.warning(f"Paperless metadata extraction failed; falling back to filename-only: {error_text_without_content(e)}")

    # Execute MCP tool with the (possibly metadata-enriched) params.
    try:
        mcp_result = await manager.execute_tool(
            "mcp.paperless.upload_document",
            upload_params,
        )
    except Exception as e:
        logger.error(f"Paperless forward failed: {error_text_without_content(e)}")
        raise HTTPException(status_code=502, detail=f"Paperless forwarding failed: {error_text_without_content(e)}")

    # Parse MCP response for task_id
    task_id = None
    if mcp_result and mcp_result.get("message"):
        try:
            inner = json.loads(mcp_result["message"])
            if inner.get("success") and inner.get("data"):
                task_id = inner["data"].get("task_id")
        except (json.JSONDecodeError, TypeError):
            pass

    if not mcp_result or not mcp_result.get("success"):
        raise HTTPException(status_code=502, detail="Paperless forwarding failed")

    if extracted_fields:
        message = f"Sent to Paperless with auto-extracted: {', '.join(extracted_fields)}"
    else:
        message = "Sent to Paperless"

    return PaperlessResponse(
        success=True,
        paperless_task_id=str(task_id) if task_id else None,
        message=message,
    )


# ============================================================================
# Simba tax-portal transfer (xidra-only; the `simba` MCP)
# ============================================================================


async def _simba_taxonomy(manager) -> dict[str, list[str]]:
    """Fetch the Simba category→type map via the MCP. Returns {} when unavailable."""
    if not manager:
        return {}
    try:
        result = await manager.execute_tool("mcp.simba.list_categories", {"live": False})
    except Exception as e:
        logger.warning(f"Simba categories unavailable: {error_text_without_content(e)}")
        return {}
    if not result or not result.get("success"):
        return {}
    categories: dict = {}
    raw = result.get("message")
    if isinstance(raw, str):
        try:
            inner = json.loads(raw)
            categories = inner.get("kategorien") or inner.get("categories") or {}
        except (json.JSONDecodeError, TypeError):
            categories = {}
    if not isinstance(categories, dict):
        return {}
    return {str(k): [str(t) for t in (v or [])] for k, v in categories.items()}


@router.get("/upload/simba/categories", response_model=SimbaCategoriesResponse)
async def simba_categories(request: Request, user=Depends(get_optional_user)):
    """Categories → document types for the Simba transfer. Also the availability
    gate: 503 when the simba MCP isn't configured (so the UI hides the menu)."""
    manager = getattr(request.app.state, "mcp_manager", None)
    if not manager:
        raise HTTPException(status_code=503, detail="MCP not available")
    categories = await _simba_taxonomy(manager)
    if not categories:
        raise HTTPException(status_code=503, detail="Simba not available")
    return SimbaCategoriesResponse(categories=categories)


@router.get("/upload/{upload_id}/simba/suggest", response_model=SimbaSuggestResponse)
async def simba_suggest(
    upload_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_optional_user),
):
    """Suggest a Simba category/type from the document content, to prefill the
    chat menu picker. Best-effort — nulls when the text/model/taxonomy is missing
    or the classification is invalid. Never a hard error (the user picks manually)."""
    upload = await _get_owned_upload(db, upload_id, user)
    if not upload:
        raise HTTPException(status_code=404, detail="Upload not found")

    text = (upload.extracted_text or "").strip()
    if not text:
        return SimbaSuggestResponse()

    manager = getattr(request.app.state, "mcp_manager", None)
    categories = await _simba_taxonomy(manager)
    if not categories:
        return SimbaSuggestResponse()

    from services.simba_classify import classify_simba

    category, type_ = await classify_simba(text, categories)
    return SimbaSuggestResponse(category=category, type=type_)


@router.post("/upload/{upload_id}/simba", response_model=SimbaUploadResponse)
async def forward_to_simba(
    upload_id: int,
    body: SimbaUploadRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_optional_user),
):
    """Forward a chat upload to the Simba tax portal. A real, irreversible
    transfer to the tax accountant — the explicit UI action (with category/type)
    is the user's confirmation, so this uploads for real (dry_run=false)."""
    if not body.category.strip() or not body.type.strip():
        raise HTTPException(status_code=400, detail="category and type are required")

    upload = await _get_owned_upload(db, upload_id, user)
    if not upload:
        raise HTTPException(status_code=404, detail="Upload not found")
    if not upload.file_path or not Path(upload.file_path).is_file():
        raise HTTPException(status_code=400, detail="File no longer available on disk")

    manager = getattr(request.app.state, "mcp_manager", None)
    if not manager:
        raise HTTPException(status_code=503, detail="MCP not available")

    async with aiofiles.open(upload.file_path, 'rb') as f:
        content_base64 = base64.b64encode(await f.read()).decode("ascii")

    tool_args: dict = {
        "category": body.category.strip(),
        "type": body.type.strip(),
        "dry_run": False,
        "confirm": True,
        "files": [{
            "content_base64": content_base64,
            "filename": upload.filename,
            **({"description": body.description} if body.description else {}),
            **({"comment": body.comment} if body.comment else {}),
        }],
    }
    if body.month is not None:
        tool_args["month"] = body.month
    if body.year is not None:
        tool_args["year"] = body.year

    try:
        result = await manager.execute_tool("mcp.simba.upload_documents", tool_args, resend=False)
    except Exception as e:
        logger.error(f"Simba forward failed: {error_text_without_content(e)}")
        raise HTTPException(status_code=502, detail=f"Simba forwarding failed: {error_text_without_content(e)}")

    from services.simba_ingest_review import MAY_HAVE_LANDED, upload_outcome_unknown

    if upload_outcome_unknown(result):
        raise HTTPException(status_code=502, detail=MAY_HAVE_LANDED)

    # Honest outcome: the MCP envelope success only means "didn't throw"; the doc
    # landed only if uebertragen>0. Mirror the agent bridge's parsing.
    if not result or not result.get("success"):
        detail = (result or {}).get("message") or "unknown error"
        raise HTTPException(status_code=502, detail=f"Simba forwarding failed: {detail}")

    inner: dict = {}
    if isinstance(result.get("message"), str):
        try:
            inner = json.loads(result["message"])
        except (json.JSONDecodeError, TypeError):
            inner = {}

    def _int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    transferred = _int(inner.get("uebertragen"))
    failed = _int(inner.get("fehlgeschlagen"))
    if not (transferred and transferred > 0 and not (failed or 0)):
        res0 = (inner.get("ergebnisse") or [{}])
        res0 = res0[0] if res0 else {}
        errs = inner.get("fehler") or []
        reason = ""
        if errs:
            reason = errs[0].get("error") if isinstance(errs[0], dict) else str(errs[0])
        elif res0:
            status = res0.get("status")
            reason = f"HTTP {status}: {(res0.get('response') or '')[:200]}" if status else (res0.get("response") or "")
        raise HTTPException(status_code=502, detail=f"Simba-Upload nicht angekommen: {reason or 'unbekannt'}")

    return SimbaUploadResponse(
        success=True,
        message=f"An Simba übertragen: {body.category} / {body.type}",
    )


# ============================================================================
# Email Forward Endpoint
# ============================================================================


@router.post("/upload/{upload_id}/email", response_model=EmailForwardResponse)
async def forward_via_email(
    upload_id: int,
    email_request: EmailForwardRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_optional_user),
):
    """Forward a chat upload via Email MCP.

    Under auth only the upload's OWNER — its uploader or the conversation's
    owner — may forward it (the same rule as ``/index``): the original file
    leaves the house to any address the caller names. Reaching the upload
    through a shared conversation is enough to read its preview, not to send
    the file on. Paperless and Simba stay reach-based (they file inside the
    household's own systems).
    """
    # Fetch upload (scoped to the authenticated user's conversations)
    upload = await _get_owned_upload(db, upload_id, user)
    if not upload:
        raise HTTPException(status_code=404, detail="Upload not found")
    if settings.auth_enabled and not await _caller_owns_upload(db, upload, user):
        raise HTTPException(
            status_code=403, detail="Only the owner of this upload can forward it",
        )

    # Check file exists on disk
    if not upload.file_path or not Path(upload.file_path).is_file():
        raise HTTPException(status_code=400, detail="File no longer available on disk")

    # Get MCP manager
    manager = getattr(request.app.state, "mcp_manager", None)
    if not manager:
        raise HTTPException(status_code=503, detail="MCP not available")

    # Read and base64-encode file
    async with aiofiles.open(upload.file_path, 'rb') as f:
        file_bytes = await f.read()
    file_content_base64 = base64.b64encode(file_bytes).decode("ascii")

    subject = email_request.subject or f"Document: {upload.filename}"
    body = email_request.body or f"Attached: {upload.filename}"

    # Determine MIME type
    mime_type = "application/octet-stream"
    ext = upload.file_type
    if ext:
        mime_map = {
            "pdf": "application/pdf",
            "txt": "text/plain",
            "md": "text/markdown",
            "html": "text/html",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "doc": "application/msword",
            "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "png": "image/png",
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
        }
        mime_type = mime_map.get(ext, mime_type)

    # Execute MCP tool
    try:
        mcp_result = await manager.execute_tool(
            "mcp.email.send_email",
            {
                "account": settings.chat_upload_email_account,
                "to": email_request.to,
                "subject": subject,
                "body": body,
                "attachments": [{
                    "filename": upload.filename,
                    "mime_type": mime_type,
                    "content_base64": file_content_base64,
                }],
            },
        )
    except Exception as e:
        logger.error(f"Email forward failed: {error_text_without_content(e)}")
        raise HTTPException(status_code=502, detail=f"Email forwarding failed: {error_text_without_content(e)}")

    if not mcp_result or not mcp_result.get("success"):
        envelope = mcp_result or {}
        logger.error(
            f"Email forward MCP result: success={envelope.get('success')!r} "
            f"message={logged_content(envelope.get('message'))}"
        )
        detail = "Email forwarding failed"
        if mcp_result and mcp_result.get("message"):
            detail = f"Email forwarding failed: {mcp_result['message']}"
        raise HTTPException(status_code=502, detail=detail)

    return EmailForwardResponse(
        success=True,
        message=f"Sent to {email_request.to}",
    )


# ============================================================================
# Cleanup Endpoint
# ============================================================================


async def _cleanup_uploads(db: AsyncSession, days: int) -> tuple[int, int]:
    """Delete old non-indexed uploads. Returns (deleted_count, deleted_files)."""
    from datetime import datetime, timedelta

    cutoff = datetime.utcnow() - timedelta(days=days)

    result = await db.execute(
        select(ChatUpload).where(
            ChatUpload.created_at < cutoff,
            ChatUpload.document_id.is_(None),
        )
    )
    uploads = result.scalars().all()

    deleted_files = 0
    for upload in uploads:
        if upload.file_path:
            try:
                p = Path(upload.file_path)
                if p.is_file():
                    p.unlink()
                    deleted_files += 1
            except Exception as e:
                logger.warning(f"Failed to delete file {upload.file_path}: {error_text_without_content(e)}")
        await db.delete(upload)

    deleted_count = len(uploads)
    if deleted_count > 0:
        await db.commit()

    return deleted_count, deleted_files


@router.delete("/upload/cleanup", response_model=CleanupResponse)
async def cleanup_old_uploads(
    days: int = Query(30, ge=1, le=3650),
    db: AsyncSession = Depends(get_db),
    user=Depends(require_permission(Permission.SETTINGS_MANAGE)),
):
    """Delete old non-indexed chat uploads (admin only).

    Security (review M2): was unauthenticated, and a negative ``days`` pushed the
    cutoff into the future so it matched + deleted EVERY non-indexed upload across
    all users. Now SETTINGS_MANAGE-gated with ``days`` floored at 1.
    """
    deleted_count, deleted_files = await _cleanup_uploads(db, days)
    return CleanupResponse(
        success=True,
        deleted_count=deleted_count,
        deleted_files=deleted_files,
        message=f"Deleted {deleted_count} uploads ({deleted_files} files)",
    )


# ============================================================================
# Background Task: Auto-Index to KB
# ============================================================================


async def _get_or_create_default_kb(
    db: AsyncSession, owner_user_id: int | None
) -> KnowledgeBase:
    """Get or create the uploader's own KB for auto-indexed chat uploads.

    The circle filter grants the KB OWNER every document in the KB, so one
    shared "Chat Uploads" KB with an owner (the circles backfill gave the old
    ownerless one to the admin) let that owner read every user's uploads. The
    lookup is by (name, owner) instead: each uploader gets their own KB, the
    document's atom owner (derived from the KB owner) is the uploader, tier
    reach runs through the uploader's circles, and the per-KB hash dedupe
    never links one user's upload to another user's document. No identity
    (auth off) → the shared ownerless KB of that name, never somebody's."""
    return await get_or_create_owned_kb(
        db,
        settings.chat_upload_default_kb_name,
        owner_user_id,
        description="Automatically indexed documents from chat uploads",
    )


class _WorkerUnavailable(RuntimeError):
    """The document worker sends no heartbeat — nothing would consume the
    queue, so nothing is filed (no Document row, no link)."""


async def _file_upload_into_kb(
    db: AsyncSession,
    *,
    upload_id: int,
    kb_id: int,
    file_path: str,
    filename: str,
    file_hash: str | None,
    actor_user_id: int | None,
) -> tuple[int, int | None, str]:
    """File a chat upload into KB ``kb_id`` through the document worker — the
    ONE seam both the auto-index task and the manual ``/index`` route use.

    No Docling in the API pod: the Document row is created ``pending``
    (``create_document_record_safe``, owner + tier derived server-side from
    the KB exactly as for every other KB document), the chat upload is linked
    to it, and the worker gets the job (PDF split, OCR, filing intent). A file
    already in the KB is reused, never a second INSERT and never a 500 — the
    pre-check catches the common re-upload, ``DuplicateDocumentError`` the
    concurrent one.

    ``actor_user_id`` is the ACTOR the worker hands to the ingest hooks. The
    manual route passes the authenticated caller, as ``/api/knowledge/upload``
    does; the auto-index path keeps ``None`` (the hooks fall back to the atom
    owner, which is the uploader there — ``docs/design/chat-upload-pdf-split.md``).
    Never from a request field.

    A reused document that the worker left ``failed`` is retried: it is
    re-pointed at this upload's file, reset to ``pending`` and enqueued again
    (``INDEX_STATUS_REQUEUED``). Without that, the same file could never be
    filed into this KB again — every attempt would link to the failed row and
    end as ``document_error``. A reused pending / processing / completed
    document is only linked (``INDEX_STATUS_DUPLICATE``).

    Returns ``(document_id, chunk_count, outcome)`` with ``outcome`` one of
    ``INDEX_STATUS_QUEUED`` (new row, enqueued), ``INDEX_STATUS_REQUEUED``
    (failed row, enqueued again) or ``INDEX_STATUS_DUPLICATE`` (linked only).
    """
    from api.routes.knowledge import _worker_is_alive
    from models.database import Document as _Doc
    from services.rag_service import DuplicateDocumentError, RAGService
    from services.redis_client import get_redis
    from services.task_queue import DocumentTaskQueue
    if not await _worker_is_alive():
        raise _WorkerUnavailable("Document worker is unavailable")

    doc = (await db.execute(
        select(_Doc)
        .where(_Doc.file_hash == file_hash)
        .where(_Doc.knowledge_base_id == kb_id)
    )).scalar_one_or_none()
    created = False
    if doc is None:
        try:
            doc = await RAGService(db).create_document_record_safe(
                file_path=file_path,
                knowledge_base_id=kb_id,
                filename=filename,
                file_hash=file_hash,
            )
            created = True
        except DuplicateDocumentError as dup:
            # A concurrent filing of the same file won the INSERT race.
            if dup.winner is None:
                raise
            doc = dup.winner
    doc_id, chunk_count = doc.id, doc.chunk_count

    if created:
        outcome = INDEX_STATUS_QUEUED
    elif doc.status == DOC_STATUS_FAILED:
        # Retry through the same seam: fresh file, clean state, a new job.
        doc.file_path = file_path
        doc.status = DOC_STATUS_PENDING
        doc.error_message = None
        await db.commit()
        outcome = INDEX_STATUS_REQUEUED
        logger.info(
            f"Chat upload {upload_id} matches FAILED doc {doc_id} in KB {kb_id} — re-enqueuing"
        )
    else:
        outcome = INDEX_STATUS_DUPLICATE
        logger.info(
            f"Chat upload {upload_id} matches existing doc {doc_id} "
            f"in KB {kb_id} (hash={(file_hash or '')[:12]}…) — reusing"
        )

    # Link the upload up-front so the UI can show "processing" without waiting
    # for the worker. Re-selected: a duplicate rollback expired loaded rows.
    upload_row = (await db.execute(
        select(ChatUpload).where(ChatUpload.id == upload_id)
    )).scalar_one_or_none()
    if upload_row:
        upload_row.document_id = doc_id
        upload_row.knowledge_base_id = kb_id
        # A filing requested before the document existed lands on it now,
        # before the worker sees it (chat_paperless_split).
        if upload_row.paperless_intent == CHAT_PAPERLESS_INTENT_REQUESTED:
            await settle_intent(db, upload_row)
        await db.commit()

    # A new or a retried row is enqueued. Any other reused document already
    # has a worker task in flight or a usable result; re-enqueuing it would
    # burn worker cycles for no gain.
    if outcome != INDEX_STATUS_DUPLICATE:
        queue = DocumentTaskQueue(redis_client=get_redis())
        await queue.enqueue({
            "document_id": doc_id,
            "force_ocr": False,
            "user_id": actor_user_id,
        })
        logger.info(f"Chat upload {upload_id} enqueued as doc {doc_id} → KB {kb_id}")
    return doc_id, chunk_count, outcome


async def _notify_index_error(
    upload_id: int, filename: str, session_id: str | None, exc: Exception,
) -> None:
    from api.websocket.shared import notify_session

    logger.error(f"KB index failed for upload {upload_id}: {error_text_without_content(exc)}")
    if session_id:
        await notify_session(session_id, {
            "type": "document_error",
            "upload_id": upload_id,
            "filename": filename,
            # A catch-all: a database error must not reach the browser
            # with its statement and parameters.
            "error": error_text_without_content(exc),
        })


async def _await_worker_result(
    upload_id: int,
    doc_id: int,
    kb_id: int,
    filename: str,
    session_id: str | None,
) -> None:
    """Poll the document row until the worker reaches a terminal state and
    push ``document_ready`` / ``document_error`` to the chat session. Raises
    on a worker failure or the poll cap; the callers turn that into the
    ``document_error`` push."""
    import asyncio

    from api.websocket.shared import notify_session
    from models.database import Document as _Doc

    _POLL_INTERVAL_S = 2
    _POLL_TIMEOUT_S = 30 * 60  # 30 minutes — matches frontend cap

    # Check first, sleep after, so a worker that finishes in <2s notifies the
    # UI immediately instead of being punished by an unnecessary full interval.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _POLL_TIMEOUT_S
    while loop.time() < deadline:
        async with AsyncSessionLocal() as db:
            doc_row = (await db.execute(
                select(ChatUpload.document_id, ChatUpload.knowledge_base_id)
                .where(ChatUpload.id == upload_id)
            )).first()
            # Defensive: if the upload was deleted mid-flight, bail
            # silently — the worker will still process the doc row
            # and the user will see it in the knowledge list.
            if not doc_row:
                return
            d = (await db.execute(
                select(_Doc).where(_Doc.id == doc_id)
            )).scalar_one_or_none()
        if d is None:
            return
        if d.status in ("completed", "split_archived"):
            # A batch PDF cut into its letters is just as ready: the
            # parts carry the chunks, the archived original none.
            if session_id:
                await notify_session(session_id, {
                    "type": "document_ready",
                    "upload_id": upload_id,
                    "filename": filename,
                    "document_id": doc_id,
                    "knowledge_base_id": kb_id,
                    "chunk_count": d.chunk_count or 0,
                })
            logger.info(f"Indexed chat upload {upload_id} → doc {doc_id} ({d.chunk_count} chunks)")
            return
        if d.status == "failed":
            raise RuntimeError(d.error_message or "Document processing failed in worker")
        if d.status == "split_review":
            # Terminal for this poll: the owner got the review notice;
            # waiting here would end as a false document_error.
            logger.info(f"Chat upload {upload_id} → doc {doc_id} awaits a split review")
            return
        # Non-terminal — wait and loop.
        await asyncio.sleep(_POLL_INTERVAL_S)

    # Poll cap without a terminal state — worker is stuck or slow.
    raise TimeoutError(f"Worker did not finish within {_POLL_TIMEOUT_S} s")


async def _track_kb_index(
    upload_id: int,
    doc_id: int,
    kb_id: int,
    filename: str,
    session_id: str | None,
) -> None:
    """Background task of the manual ``/index`` route: announce the
    processing, then follow the worker to its outcome — the same pushes the
    auto-index path sends, so the attachment chip behaves the same."""
    from api.websocket.shared import notify_session

    try:
        if session_id:
            await notify_session(session_id, {
                "type": "document_processing",
                "upload_id": upload_id,
                "filename": filename,
            })
        await _await_worker_result(upload_id, doc_id, kb_id, filename, session_id)
    except Exception as e:
        await _notify_index_error(upload_id, filename, session_id, e)


async def _auto_index_to_kb(
    upload_id: int,
    file_path: str,
    filename: str,
    file_hash: str | None,
    session_id: str | None = None,
    user_id: int | None = None,
) -> None:
    """Background task: auto-index a chat upload into the uploader's KB via
    the document-worker pod (#388).

    This used to call ``rag.ingest_document`` inline in the backend pod,
    which meant Docling+EasyOCR ran in the API serving path for every
    chat attachment. Now the shared seam ``_file_upload_into_kb`` creates the
    pending Document row and enqueues it; this task then follows the worker
    to its outcome and fires the same ``notify_session`` messages the old
    inline call did — chat UI contract unchanged.

    Lives in the background-task executor, so the HTTP response for the
    original upload request has already returned. Polling here doesn't
    block anyone.
    """
    from api.websocket.shared import notify_session

    if session_id:
        await notify_session(session_id, {
            "type": "document_processing",
            "upload_id": upload_id,
            "filename": filename,
        })

    try:
        async with AsyncSessionLocal() as db:
            kb = await _get_or_create_default_kb(db, user_id)
            kb_id = kb.id
            doc_id, _chunks, _outcome = await _file_upload_into_kb(
                db,
                upload_id=upload_id,
                kb_id=kb_id,
                file_path=file_path,
                filename=filename,
                file_hash=file_hash,
                actor_user_id=None,
            )
        await _await_worker_result(upload_id, doc_id, kb_id, filename, session_id)
    except Exception as e:
        await _notify_index_error(upload_id, filename, session_id, e)
