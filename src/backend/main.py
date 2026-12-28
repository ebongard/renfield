"""
Renfield - personal AI assistant
Main application, FastAPI
"""
import hmac
import os
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.middleware.base import BaseHTTPMiddleware

# Configure logging: one sink that prints no variable values into a traceback,
# and no credential from a URL (`/ws?token=...`) in uvicorn's access/WebSocket
# lines.
from utils.log_safety import error_text_without_content, install_log_sink, install_uvicorn_url_redaction

install_log_sink(os.getenv("LOG_LEVEL", "INFO"))
install_uvicorn_url_redaction()

# Local imports
from api.lifecycle import lifespan
from api.routes import (
    addressee_reviews,
    atoms,
    auth,
    auth_oauth,
    chat,
    chat_upload,
    circles,
    document_dedupe,
    email_ingest,
    email_triage,
    federation_audit,
    federation_links,
    federation_pairing,
    federation_query,
    federation_user_links,
    feedback,
    folder_ingest,
    ingest_credentials,
    intents,
    internal_auth,
    knowledge,
    mcp_health,
    meetings,
    memory,
    notes,
    notifications,
    pdf_split,
    plugin_ui,
    preferences,
    projects,
    roles,
    routing_traces,
    scanner_jobs,
    scheduled_tasks,
    simba_ingest,
    skills,
    speakers,
    tasks,
    telephony_calls,
    tool_health,
    trajectories,
    users,
    voice_turns,
)
from api.routes import config as config_routes
from api.routes import knowledge_graph as kg_routes
from api.routes import mcp as mcp_routes
from api.routes import settings as settings_routes
from api.routes import wissensbasis as wissensbasis_routes
from api.websocket import chat_router, kg_live_router, kiosk_router, user_events_router

# NOTE: device_router, satellite_router, and the HA-specific REST routers
# (camera, homeassistant, paperless_audit, presence, rooms, satellites)
# all moved to ha_glue.api.* and are mounted via the register_routes hook
# from ha_glue.bootstrap.
from models.database import User
from models.permissions import Permission
from services.api_rate_limiter import setup_rate_limiter
from services.auth_service import get_current_user, require_permission
from services.database import AsyncSessionLocal
from services.ollama_service import OllamaService
from utils.config import settings
from utils.metrics import setup_metrics

# Create the FastAPI app
app = FastAPI(
    title="Renfield AI Assistant",
    description="Vollständig offline-fähiger persönlicher KI-Assistent",
    version="1.0.0",
    lifespan=lifespan
)

# Security Headers Middleware (OWASP recommendations)
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add security headers to all responses (OWASP best practices)."""

    # Paths that may be embedded in iframes (e.g. Teams personal tabs).
    # These get relaxed frame-ancestors and cross-origin policies.
    EMBEDDABLE_PREFIXES = ("/tab/", "/api/tab/")

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        embeddable = any(path.startswith(p) for p in self.EMBEDDABLE_PREFIXES)

        # Prevent MIME type sniffing
        response.headers["X-Content-Type-Options"] = "nosniff"

        # Prevent clickjacking
        if embeddable:
            response.headers["X-Frame-Options"] = "ALLOW-FROM https://teams.microsoft.com"
        else:
            response.headers["X-Frame-Options"] = "DENY"

        # XSS Protection (legacy, but still useful for older browsers)
        response.headers["X-XSS-Protection"] = "1; mode=block"

        # Referrer Policy
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        # Permissions Policy (restrict browser features)
        response.headers["Permissions-Policy"] = (
            "accelerometer=(), camera=(), geolocation=(), gyroscope=(), "
            "magnetometer=(), microphone=(self), payment=(), usb=()"
        )

        # Spectre/Meltdown protection + SharedArrayBuffer for WASM (Safari)
        if embeddable:
            response.headers["Cross-Origin-Opener-Policy"] = "unsafe-none"
            response.headers["Cross-Origin-Embedder-Policy"] = "unsafe-none"
            response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
        else:
            response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
            response.headers["Cross-Origin-Embedder-Policy"] = "require-corp"
            response.headers["Cross-Origin-Resource-Policy"] = "same-origin"

        # Content Security Policy
        if embeddable:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' https://res.cdn.office.net; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob:; "
                "font-src 'self' data:; "
                "connect-src 'self'; "
                "frame-ancestors teams.microsoft.com *.microsoft.com *.skype.com;"
            )
        else:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob:; "
                "font-src 'self' data:; "
                "connect-src 'self' ws: wss:; "
                "media-src 'self' blob:; "
                "frame-ancestors 'none';"
            )

        # API responses must never be HTTP-cached. If a transient HTML/SPA
        # fallback is ever served for an /api path (e.g. during a backend
        # rollout), caching it would replay a non-JSON body to the SPA.
        # Only default when the route hasn't set its own policy (e.g. the TTS
        # cache route sets no-cache for DLNA renderers — don't clobber it).
        if path.startswith("/api/") and "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"

        return response


class CSRFMiddleware(BaseHTTPMiddleware):
    """Double-submit CSRF guard for the HttpOnly-cookie session (JWT cookie
    migration). No-op unless ``auth_cookie_enabled``.

    Enforced ONLY when the request is authenticated via the auth **cookie** AND
    the method is mutating: the SPA echoes the JS-readable ``renfield_csrf``
    cookie as ``X-CSRF-Token`` and this compares header == cookie (constant
    time). A Bearer request carries no ambient credential (an attacker's page
    can't read our localStorage) → structurally CSRF-immune → exempt, which also
    covers first-login (no cookie yet), the refresh bootstrap after cookie
    expiry, and every legacy client. ``/api/internal/*`` (server-to-server, no
    browser) is exempt defensively. Safe methods and CORS preflight pass through.
    The OAuth callback (``/api/auth/sso/callback/``, #1344) is exempt as well: the
    IdP's cross-site form POST (Apple) can never carry the header, and the route
    is CSRF-bound by its own server-side ``state`` + browser-binding cookie.
    """

    _SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
    _EXEMPT_PREFIXES = ("/api/internal/", "/api/auth/sso/callback/")

    async def dispatch(self, request: Request, call_next):
        if (
            settings.auth_cookie_enabled
            and request.method not in self._SAFE_METHODS
            and not request.url.path.startswith(self._EXEMPT_PREFIXES)
            and request.cookies.get(settings.auth_cookie_name)  # cookie-authed only
        ):
            header = request.headers.get("X-CSRF-Token")
            cookie = request.cookies.get(settings.csrf_cookie_name)
            # Encode both to bytes: hmac.compare_digest raises TypeError on a
            # non-ASCII str (a crafted header), which would surface as a 500.
            if (
                not header
                or not cookie
                or not hmac.compare_digest(header.encode("utf-8"), cookie.encode("utf-8"))
            ):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "CSRF token missing or invalid"},
                )
        return await call_next(request)


app.add_middleware(SecurityHeadersMiddleware)
# CSRF guard (inner of CORS so preflight OPTIONS is handled by CORS first).
app.add_middleware(CSRFMiddleware)

# CORS Middleware - configured via settings
_cors_origins = (
    ["*"] if settings.cors_origins == "*"
    else [origin.strip() for origin in settings.cors_origins.split(",")]
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=settings.cors_origins != "*",
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID", "X-CSRF-Token"],
)

# Prometheus Metrics (opt-in via METRICS_ENABLED=true)
setup_metrics(app)

# REST API Rate Limiting
setup_rate_limiter(app)

# REST API Routers
app.include_router(auth.router, prefix="/api/auth", tags=["Authentication"])
# OAuth redirect providers (#1344): 404 unless SSO_HANDOFF_ENABLED and the
# provider is enabled + configured.
app.include_router(auth_oauth.router, prefix="/api/auth", tags=["Authentication"])
# Unauthenticated-by-design token oracle for downstream services (voice-server
# callback/registry auth) — opaque 401s; constrain reach at the network layer.
app.include_router(internal_auth.router, prefix="/api/internal", tags=["Internal"])
app.include_router(roles.router, prefix="/api/roles", tags=["Roles"])
# Plugin pages (#1742): manifest + built UI files. 404 unless PLUGIN_UI_ENABLED.
app.include_router(plugin_ui.router, prefix="/api/plugins", tags=["Plugins"])
app.include_router(scheduled_tasks.router, prefix="/api/scheduled-tasks", tags=["Scheduled Tasks"])
app.include_router(users.router, prefix="/api/users", tags=["Users"])
app.include_router(chat.router, prefix="/api/chat", tags=["Chat"])
app.include_router(chat_upload.router, prefix="/api/chat", tags=["Chat Upload"])
app.include_router(tasks.router, prefix="/api/tasks", tags=["Tasks"])
if settings.features["voice"]:
    from api.routes import voice
    app.include_router(voice.router, prefix="/api/voice", tags=["Voice"])
# HA-specific REST routers (camera, homeassistant, satellites, rooms,
# presence, paperless_audit) moved to ha_glue.api.routes and are
# mounted via the register_routes hook in ha_glue/bootstrap.py.
app.include_router(settings_routes.router, prefix="/api/settings", tags=["Settings"])
app.include_router(config_routes.router, prefix="/api/config", tags=["Config"])
app.include_router(speakers.router, prefix="/api/speakers", tags=["Speakers"])
app.include_router(knowledge.router, prefix="/api/knowledge", tags=["Knowledge"])
app.include_router(folder_ingest.router, prefix="/api/folder-ingest", tags=["Folder Ingest"])
app.include_router(
    ingest_credentials.router,
    prefix="/api/ingest-credentials",
    tags=["Ingest Credentials"],
)
app.include_router(pdf_split.router, prefix="/api/pdf-split", tags=["PDF Split"])
app.include_router(simba_ingest.router, prefix="/api", tags=["Simba Ingest"])
app.include_router(document_dedupe.router, prefix="/api", tags=["Document Dedupe"])
app.include_router(addressee_reviews.router, prefix="/api", tags=["Addressee Reviews"])
app.include_router(mcp_health.router, prefix="/api/mcp-health", tags=["MCP Health"])
app.include_router(scanner_jobs.router, prefix="/api/scanner", tags=["Scanner Jobs"])
app.include_router(email_ingest.router, prefix="/api/email-ingest", tags=["Email Ingest"])
app.include_router(email_triage.router, prefix="/api/email-triage", tags=["Email Triage"])
app.include_router(memory.router, prefix="/api/memory", tags=["Memory"])
app.include_router(preferences.router, prefix="/api/preferences", tags=["Preferences"])
app.include_router(telephony_calls.router, prefix="/api/telephony/calls", tags=["Telephony"])
app.include_router(projects.router, prefix="/api/projects", tags=["Projects"])
app.include_router(notes.router, prefix="/api/notes", tags=["Notes"])
app.include_router(meetings.router, prefix="/api/meetings", tags=["Meetings"])
app.include_router(mcp_routes.router, prefix="/api/mcp", tags=["MCP"])
app.include_router(intents.router, prefix="/api/intents", tags=["Intents"])
app.include_router(feedback.router, prefix="/api/feedback", tags=["Feedback"])
app.include_router(skills.router, prefix="/api/skills", tags=["Skills"])
app.include_router(trajectories.router, prefix="/api/trajectories", tags=["Trajectories"])
app.include_router(routing_traces.router, prefix="/api/admin", tags=["Routing Traces"])
app.include_router(voice_turns.router, prefix="/api/admin", tags=["Voice Turns"])
app.include_router(tool_health.router, prefix="/api/tool-health", tags=["Tool Health"])
app.include_router(notifications.router, prefix="/api/notifications", tags=["Notifications"])
# Web Push (#79), dark by default: flag off => no route at all. With the flag
# on, the routes still answer 404 until every precondition holds
# (services/push_preconditions.py).
if settings.push_notifications_enabled:
    from api.routes import push
    app.include_router(push.router, prefix="/api/push", tags=["Push"])
app.include_router(kg_routes.router, prefix="/api/knowledge-graph", tags=["Knowledge Graph"])
app.include_router(wissensbasis_routes.router, prefix="/api/wissensbasis", tags=["Wissensbasis - Graph"])
app.include_router(atoms.router, prefix="/api/atoms", tags=["Circles - Atoms"])
app.include_router(circles.router, prefix="/api/circles", tags=["Circles - Membership"])
app.include_router(federation_pairing.router, prefix="/api/federation", tags=["Federation - Pairing"])
app.include_router(federation_query.router, prefix="/api/federation", tags=["Federation - Query"])
app.include_router(federation_audit.router, prefix="/api/federation", tags=["Federation - Audit"])
app.include_router(federation_user_links.router, prefix="/api/federation", tags=["Federation - Identity Links"])
app.include_router(federation_links.router, prefix="/api/federation", tags=["Federation - Person Handshake"])

# WebSocket Routers
app.include_router(chat_router, tags=["WebSocket Chat"])
# satellite_router + device_router mounted via ha_glue register_routes hook.
if settings.knowledge_graph_enabled:
    app.include_router(kg_live_router, tags=["WebSocket Knowledge Graph"])
# Kiosk push hub (/ws/kiosk) — `kiosk.view`-gated live wall-display projection.
app.include_router(kiosk_router, tags=["WebSocket Kiosk"])
# Per-user event hub (/ws/user) — content-free "refetch" push to a user's tabs.
if settings.user_events_enabled:
    app.include_router(user_events_router, tags=["WebSocket User Events"])


# WebSocket for Wake Word Detection (Server-Side Fallback)
@app.websocket("/ws/wakeword")
async def wakeword_websocket(websocket: WebSocket, token: str | None = Query(None)):
    """
    WebSocket endpoint for server-side wake word detection.

    This is a fallback for clients where browser-based WASM detection
    is not available or performant.

    Protocol:
    - Client sends: Raw audio bytes (16-bit PCM, 16kHz, mono)
                   Expected: 2560 bytes per chunk (1280 samples * 2 bytes)
    - Server sends: JSON messages
                   {"type": "ready"} - Service is ready
                   {"type": "wakeword_detected", "keyword": str, "score": float}
                   {"type": "error", "message": str}
    """
    # Security audit: this endpoint used to accept() with NO authentication —
    # any client could open it and stream audio into the server-side
    # OpenWakeWord service (a compute-DoS vector). Gate it like every other WS
    # endpoint; when AUTH_ENABLED is off (single-user) auth is skipped, so
    # this is a no-op there.
    from services.websocket_auth import authenticate_websocket, close_unauthorized

    auth = await authenticate_websocket(websocket, token)
    if auth is None:
        await close_unauthorized(websocket)
        return

    await websocket.accept()
    logger.info("🎤 Wake word WebSocket connection established")

    try:
        from services.wakeword_service import get_wakeword_service

        service = get_wakeword_service()

        # Check if service is available
        if not service.available:
            await websocket.send_json({
                "type": "error",
                "message": "OpenWakeWord not installed on server"
            })
            await websocket.close()
            return

        # Load model if not already loaded
        if not service.load_model():
            await websocket.send_json({
                "type": "error",
                "message": "Failed to load wake word model"
            })
            await websocket.close()
            return

        # Signal ready
        await websocket.send_json({
            "type": "ready",
            "keywords": service.keywords,
            "threshold": service.threshold
        })

        # Process audio chunks
        while True:
            # Receive audio chunk
            audio_bytes = await websocket.receive_bytes()

            # Process chunk
            result = service.process_audio_chunk(audio_bytes)

            # Send detection if wake word found
            if result.get("detected"):
                await websocket.send_json({
                    "type": "wakeword_detected",
                    "keyword": result["keyword"],
                    "score": result["score"]
                })

    except WebSocketDisconnect:
        logger.info("👋 Wake word WebSocket connection closed")
    except Exception as e:
        logger.error(f"❌ Wake word WebSocket error: {error_text_without_content(e)}")
        try:
            await websocket.send_json({
                "type": "error",
                "message": str(e)
            })
        except Exception:
            pass  # WebSocket may already be closed
        await websocket.close()


# Health Check Endpoints
@app.get("/health")
async def health_check():
    """Quick health check for load balancers.

    Includes `prompt_hashes` (12-char SHA-256 prefixes per loaded YAML file)
    so deploy verification can confirm a release actually changed the prompts.
    Used by Reva's audit trail and the deployment-verification check.
    """
    try:
        from services.prompt_manager import prompt_manager
        prompt_hashes = prompt_manager.prompt_hashes
    except Exception:
        # Health endpoint must never fail — if PromptManager isn't ready, omit the field.
        prompt_hashes = {}
    return {"status": "ok", "prompt_hashes": prompt_hashes}


@app.get("/health/ready")
async def readiness_check():
    """Kubernetes readiness probe - checks all dependencies.

    Only DB REACHABILITY decides the status code — checked on the probe's own
    short-lived connection, never the app pool, so a saturated pool reads as slow,
    not as down (services/health_check.py). Ollama, Redis and the device hook
    report ``degraded``/``unknown`` but never 503, and every optional check is
    time-bounded: a readiness probe that drops every replica while Redis hangs
    would turn a partial outage into a total one. All checks run concurrently, so
    the worst case is the DB bound. Liveness deliberately uses the dependency-free
    ``/health/live`` (see k8s/backend.yaml) so a DB outage never becomes a restart
    storm.
    """
    import asyncio

    from services import health_check

    checks = {}
    overall_healthy = True

    db_result, redis_check, devices_check = await asyncio.gather(
        health_check.check_database(),
        health_check.check_redis(),
        health_check.device_summary(),
        return_exceptions=True,
    )

    if isinstance(db_result, BaseException):
        logger.warning(f"Health check: database unhealthy: {type(db_result).__name__}: {db_result}")
        checks["database"] = {"status": "unhealthy", "error": "connection failed"}
        overall_healthy = False
    else:
        checks["database"] = {"status": "healthy"}

    # Ollama check
    try:
        ollama = app.state.ollama if hasattr(app.state, "ollama") else None
        if ollama:
            checks["ollama"] = {"status": "healthy", "model": settings.ollama_model}
        else:
            checks["ollama"] = {"status": "degraded", "error": "not initialized"}
    except Exception as e:
        logger.warning(f"Health check: ollama unhealthy: {error_text_without_content(e)}")
        checks["ollama"] = {"status": "unhealthy", "error": "connection failed"}
        overall_healthy = False

    # Redis + connected-device summary (ha_glue hook): optional and bounded inside
    # health_check — a hang or error reports degraded/unknown, never 503.
    checks["redis"] = (
        redis_check if isinstance(redis_check, dict)
        else {"status": "degraded", "error": "connection failed"}
    )
    checks["devices"] = devices_check if isinstance(devices_check, dict) else {"status": "unknown"}

    status = "healthy" if overall_healthy else "unhealthy"
    status_code = 200 if overall_healthy else 503

    return JSONResponse(
        content={
            "status": status,
            "version": "1.0.0",
            "checks": checks,
            "timestamp": datetime.now(UTC).replace(tzinfo=None).isoformat()
        },
        status_code=status_code
    )


@app.get("/health/live")
async def liveness_check():
    """Kubernetes liveness probe - just checks if app is running."""
    return {"status": "alive", "timestamp": datetime.now(UTC).replace(tzinfo=None).isoformat()}


# WebSocket Token Generation Endpoint
@app.post("/api/ws/token")
async def create_ws_token(
    device_id: str = None,
    device_type: str = None,
    purpose: str = "ws",
    current_user: User | None = Depends(get_current_user),
):
    """
    Generate a WebSocket authentication token.

    ``purpose`` selects the faucet scope: ``ws`` (default) for renfield's own
    /ws/* sockets (chat/kiosk/kg), or ``voice`` for the browser voice WS to the
    external voice-server (whose verify path accepts a non-"ws" scope; this
    replaces the full 24h access JWT the voice path used to ship in ?token=).

    Only relevant when AUTH_ENABLED=true.
    In production, this endpoint should be protected by authentication.
    """
    from services.auth_service import WS_FAUCET_SCOPES

    if purpose not in WS_FAUCET_SCOPES:
        raise HTTPException(status_code=422, detail="Invalid token purpose")

    if not settings.auth_enabled:
        return {
            "token": None,
            "message": "WebSocket authentication is disabled",
            "expires_in": None
        }

    # Security review H1: this endpoint historically minted a device token to
    # ANY caller (it declared `current_user` but never checked it). When WS auth
    # is on, require an authenticated user — satellites authenticate with their
    # enrollment PSK on the register frame, not via this faucet.
    if current_user is None:
        raise HTTPException(status_code=401, detail="Authentication required")

    # Security audit M2: return a SHORT-LIVED, WS-scoped access JWT bound to this
    # user (not the full 24h API access token, and not the in-memory device token
    # which would be lost on the single-replica Recreate restart). The browser
    # passes it as ?token= on the WebSocket URL; even if harvested from a proxy
    # access log it expires in ~90s and get_current_user rejects its "ws" scope on
    # the REST API. authenticate_websocket (Strategy 1) accepts it as a normal
    # access token after the usual user existence/active/rotation checks.
    from services.auth_service import create_ws_token_jwt

    token = create_ws_token_jwt(
        current_user.id, token_epoch=current_user.token_epoch, scope=purpose
    )

    return {
        "token": token,
        "expires_in": settings.ws_jwt_expire_seconds,
        "protocol_version": settings.ws_protocol_version
    }


# Admin Endpoint /admin/refresh-keywords moved to
# ha_glue.api.admin (mounted via the register_routes hook from
# ha_glue.bootstrap). Platform-only deploys without ha_glue simply
# don't have the endpoint — any attempt to POST to it returns 404.


# Admin Endpoint: Re-Embed All Tables
@app.post("/admin/reembed")
async def reembed_all(
    user=Depends(require_permission(Permission.ADMIN)),
):
    """
    Re-generate embeddings for all tables using the current embed model.

    Useful after switching to a new embedding model. Iterates over all tables
    with embedding columns in batches of 50, skipping individual errors.

    Requires: admin permission (when auth is enabled)
    """
    from sqlalchemy import func, select

    from models.database import (
        ConversationMemory,
        DocumentChunk,
        EpisodicMemory,
        IntentCorrection,
        KGEntity,
        Notification,
        NotificationSuppression,
    )
    from services.notification_service import embedding_text as notification_embedding_text
    from utils.llm_client import get_embed_client

    BATCH_SIZE = 50

    # Table configs: (model, text_extractor_fn, label)
    table_configs = [
        (DocumentChunk, lambda r: r.content, "document_chunks"),
        (ConversationMemory, lambda r: r.content, "conversation_memories"),
        # Reva has thousands of episodic_memories rows; without this entry
        # /admin/reembed silently skipped all of them on a model switch.
        # `summary` is the primary content (NOT NULL); topic + outcome add
        # cheap context without much noise.
        (EpisodicMemory,
         lambda r: f"{r.summary} {r.topic or ''} {r.outcome or ''}".strip(),
         "episodic_memories"),
        (IntentCorrection, lambda r: r.message_text, "intent_corrections"),
        (Notification, notification_embedding_text, "notifications"),
        (NotificationSuppression, lambda r: r.event_pattern, "notification_suppressions"),
        (KGEntity, lambda r: r.name, "kg_entities"),
    ]

    # Route through the EMBED tier, not the default chat tier. Previously this
    # used get_default_client() which resolves to the chat-tier llama-server
    # (no `--embedding` flag) — every re-embed call returned HTTP 501
    # "This server does not support embeddings". get_embed_client() respects
    # LLM_OPENAI_EMBED_BASE_URL / OLLAMA_EMBED_URL.
    client = get_embed_client()
    embed_model = (
        settings.llm_openai_embed_model
        or settings.ollama_embed_model
    )
    counts: dict[str, int] = {}
    errors: dict[str, int] = {}

    async with AsyncSessionLocal() as db:
        for model_cls, text_fn, label in table_configs:
            # Count total records
            total_result = await db.execute(select(func.count(model_cls.id)))
            total = total_result.scalar() or 0

            if total == 0:
                logger.info(f"⏭️ {label}: no records, skipping")
                counts[label] = 0
                continue

            updated = 0
            error_count = 0
            offset = 0

            while offset < total:
                result = await db.execute(
                    select(model_cls)
                    .order_by(model_cls.id)
                    .offset(offset)
                    .limit(BATCH_SIZE)
                )
                batch = list(result.scalars().all())
                if not batch:
                    break

                for record in batch:
                    try:
                        text = text_fn(record)
                        if not text or not text.strip():
                            continue
                        response = await client.embeddings(
                            model=embed_model,
                            prompt=text,
                        )
                        record.embedding = response.embedding
                        updated += 1
                    except Exception as e:
                        error_count += 1
                        logger.warning(
                            f"⚠️ {label} id={record.id}: embedding failed: {error_text_without_content(e)}"
                        )

                await db.commit()
                offset += BATCH_SIZE

            counts[label] = updated
            if error_count:
                errors[label] = error_count
            logger.info(f"✅ {label}: {updated}/{total} re-embedded")

    result = {"counts": counts, "model": embed_model}
    if errors:
        result["errors"] = errors
    return result


# Debug Endpoint: Test Intent Extraction
@app.post("/debug/intent")
async def debug_intent(
    message: str,
    user = Depends(require_permission(Permission.ADMIN))
):
    """
    Test intent extraction for one message

    Useful for debugging problems with intent recognition

    Requires: admin permission (when auth is enabled)
    """
    try:
        ollama: OllamaService = app.state.ollama
        intent = await ollama.extract_intent(
            message, user_id=user.id if user is not None else None,
        )

        return {
            "message": message,
            "intent": intent,
            "timestamp": datetime.now(UTC).replace(tzinfo=None).isoformat()
        }
    except Exception as e:
        logger.error(f"❌ Intent debug error: {error_text_without_content(e)}")
        raise HTTPException(status_code=500, detail=error_text_without_content(e))


# Root Endpoint
@app.get("/")
async def root():
    """API Root"""
    return {
        "name": "Renfield AI Assistant",
        "version": "1.0.0",
        "status": "online",
        "docs": "/docs"
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_level="info",
        # Cap inbound WebSocket frames at the protocol layer (#1116): drops an
        # oversized frame before any handler parses/buffers it, covering every
        # /ws endpoint. All legit inbound frames are small (chat = text + attach
        # IDs, attachments upload via REST; audio streams in ~KB chunks). The
        # prod launch (k8s/backend.yaml uvicorn args) sets the same via
        # --ws-max-size; keep the two in sync with settings.ws_max_message_size.
        ws_max_size=settings.ws_max_message_size,
    )
