"""
WebSocket handler for real-time chat (/ws endpoint).

This module handles:
- Real-time chat with streaming responses
- Intent extraction and action execution
- RAG (Retrieval-Augmented Generation) support
- Conversation persistence
- Room context auto-detection
"""

import asyncio
import re
import uuid
from dataclasses import replace

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from loguru import logger
from pydantic import ValidationError

from models.websocket_messages import WSChatMessage, WSErrorCode
from services.conversation_service import ConversationNotOwnedError, record_asker
from services.conversation_thread import ACTION_SUMMARY_KEY, TOOLS_USED_KEY, tools_used
from services.database import AsyncSessionLocal
from services.input_guard import detect_injection
from services.intent_registry import intent_registry
from services.turn_extraction import (
    # Re-exported under their historical private names: these two coroutines
    # used to live here, and moved to services/turn_extraction.py so the
    # SATELLITE voice path runs the same extraction instead of a second copy.
    extract_memories_background as _extract_memories_background,  # noqa: F401
)
from services.turn_extraction import (
    extract_structured_background as _extract_structured_background,  # noqa: F401
)
from services.turn_extraction import (
    spawn_memory_extraction,
    spawn_post_message_hooks,
)
from services.voice_turn_trace_service import schedule_browser_voice_turn
from services.websocket_auth import WSAuthError, authenticate_websocket
from services.websocket_rate_limiter import get_rate_limiter
from utils.config import settings
from utils.log_safety import error_text_without_content, frames_without_content, logged_content
from utils.prompt_safety import neutralize_delimiters
from utils.request_context import request_id as request_id_var
from utils.voice_context import voice_originated

from .shared import (
    ClientFrameReader,
    ConversationSessionState,
    history_needs_reload,
    is_followup_question,
    register_ws_connection,
    send_ws_error,
    unregister_ws_connection,
)

router = APIRouter()

# ---------------------------------------------------------------------------
# Media transport shortcut — regex-based, zero LLM calls
# ---------------------------------------------------------------------------

_MEDIA_TRANSPORT_PATTERNS: list[tuple[re.Pattern, str]] = [
    # stop
    (re.compile(
        r'^(?:stopp?(?:\s+die\s+musik)?|halt|beende\s+die\s+musik|musik\s+aus)(?:\s|$)',
        re.I | re.UNICODE,
    ), "stop"),
    # pause
    (re.compile(
        r'^(?:pause|pausiere?)(?:\s|$)',
        re.I | re.UNICODE,
    ), "pause"),
    # resume  (anchor "weiter" only as full word or with "abspielen/spielen")
    (re.compile(
        r'^(?:weiter\s*(?:abspielen|spielen)|fortsetzen|resume|play)(?:\s|$)',
        re.I | re.UNICODE,
    ), "resume"),
    # next
    (re.compile(
        r'^(?:(?:nächste[rs]?|next)\s+(?:track|lied|song|titel)|skip|überspring(?:en|e)?)(?:\s|$)',
        re.I | re.UNICODE,
    ), "next"),
    # previous
    (re.compile(
        r'^(?:(?:vorherige[rs]?|previous)\s+(?:track|lied|song|titel)|zurück)(?:\s|$)',
        re.I | re.UNICODE,
    ), "previous"),
]

_ROOM_PATTERN = re.compile(
    r'\b(?:im|in\s+(?:der|dem|die|das)?)\s+(\w+)', re.I | re.UNICODE,
)

# Per-turn chat language detection. The web agent otherwise runs EVERY turn
# under ``ollama.default_lang`` regardless of the message language, so an
# English question gets the German system prompt and a German answer. The
# Teams path already detects per-message; this brings the web path to parity.
# ``detect_document_language`` (rag_service) bails under 50 chars, useless for
# short chat turns, so this is a light stopword heuristic instead: German
# chars/stopwords → "de", a clear English signal → "en", otherwise the
# configured ``default`` (so a German-default deployment never regresses on an
# ambiguous message; only a confident English signal flips the turn).
_DE_STOPWORDS = re.compile(
    r"\b(der|die|das|den|dem|des|und|oder|ich|mir|mich|mein|meine|welche|welcher|"
    r"sind|ist|war|haben|hat|hatte|wurde|werden|zeige|zeig|bitte|gibt|für|nach|"
    r"mit|im|am|beim|vom|zum|zur|auf|aus|ein|eine|einen|was|wie|wo|wann|warum|"
    r"kann|soll|muss|nicht|kein|keine|alle|aktiv|aktiven|aktive|zwischen|über|"
    r"unter|wir|unser|unsere|diese|dieser|dieses)\b", re.I)
_EN_STOPWORDS = re.compile(
    r"\b(the|is|are|was|were|show|list|give|what|which|when|where|why|how|who|"
    r"can|could|should|would|do|does|did|deploy|release|releases|depend|depends|"
    r"dependency|dependencies|freeze|window|windows|conflict|conflicts|earliest|"
    r"safe|governance|active|all|between|for|with|about|there|any|our|approved|"
    r"exceptions)\b", re.I)


def detect_message_language(text: str, default: str) -> str:
    """de/en for a short chat message; falls back to ``default`` when unclear."""
    t = text or ""
    if re.search(r"[äöüßÄÖÜ]", t):
        return "de"
    if _DE_STOPWORDS.search(t):
        return "de"
    if _EN_STOPWORDS.search(t):
        return "en"
    return default


def _detect_media_transport(message: str) -> tuple[str, str | None] | None:
    """Detect simple media transport commands (stop/pause/resume/next/previous).

    Returns ``(action, explicit_room_name)`` or ``None`` if the message is not
    a simple transport command.  ``explicit_room_name`` is ``None`` when no room
    was mentioned in the message.
    """
    text = message.strip()
    for pattern, action in _MEDIA_TRANSPORT_PATTERNS:
        if pattern.search(text):
            # Try to extract an explicit room from the message
            room_match = _ROOM_PATTERN.search(text)
            room_name = room_match.group(1) if room_match else None
            return action, room_name
    return None


# Prevent background tasks from being garbage-collected
_background_tasks: set[asyncio.Task] = set()


async def _lookup_user_id_for_speaker(speaker_id: int) -> int | None:
    """Look up the User.id linked to a Speaker via the User.speaker_id FK.

    Used by the voice-driven identity claim when no JWT user is present.
    Opens a fresh AsyncSessionLocal so the caller's session lifecycle is
    untouched. Returns None when the Speaker has no linked User (e.g.
    auto-enrolled guests).
    """
    from sqlalchemy import select

    from models.database import User

    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(User.id).where(User.speaker_id == speaker_id)
        )
        return result.scalar_one_or_none()


async def _resolve_wire_speaker(
    embedding: list[float] | None,
    audio_duration_s: float | None,
) -> dict | None:
    """Mark the turn voice-originated and resolve its wire speaker embedding.

    ``voice_originated`` derives from the embedding's PRESENCE alone (truthy =
    came from the voice path) and is set regardless of speaker recognition —
    it drives voice-specific behavior (TTS routing, answer style), not identity.

    Resolution (find-or-auto-enrol) is gated on ``speaker_recognition_enabled``:
    the resolver persists an ECAPA voiceprint (biometric data, Art. 9 GDPR) and,
    with the default ``speaker_auto_enroll``/``speaker_continuous_learning``,
    would create an "Unbekannter Sprecher #N" row on EVERY voice turn. An
    instance that turned recognition off must not store voiceprints just
    because a browser mic is in use. The resolver re-checks the flag (defense
    in depth). Best-effort: any failure returns None (speaker unknown).
    """
    voice_originated.set(bool(embedding))
    if not embedding:
        return None
    if not settings.speaker_recognition_enabled:
        return None
    try:
        from services.speaker_resolver import resolve_speaker_from_embedding
        async with AsyncSessionLocal() as spk_session:
            speaker_info = await resolve_speaker_from_embedding(
                spk_session, embedding,
                audio_duration_s=audio_duration_s,
            )
        if speaker_info and speaker_info.get("speaker_id"):
            logger.info(
                f"🎤 chat-WS speaker resolved: "
                f"{logged_content(speaker_info.get('speaker_name'))} "
                f"(id={speaker_info.get('speaker_id')}, "
                f"conf={speaker_info.get('speaker_confidence', 0):.2f}, "
                f"new={speaker_info.get('is_new_speaker')})"
            )
        return speaker_info
    except Exception as e:
        logger.warning(f"⚠️ Speaker resolution from wire-embedding failed: {error_text_without_content(e)}")
        return None


async def _session_registerable_by(session_id: str, auth_user_id: int | None) -> bool:
    """#657: a client may only register a session for server-push delivery
    (`register_ws_connection` → `notify_session`) if the conversation is within
    its REACH, or the session is brand-new. Without this, an authenticated user
    could register another user's `session_id` and intercept (or evict) their
    pushed notifications — the registration boundary was previously unchecked.

    Reach, not owner equality (auth-on §8.1): this is the BOUNDARY, and it runs
    before anything else — `_replacement_session_for` swaps the session id right
    here. Left on equality it would hand a member who may read and continue the
    shared kitchen thread a fresh, context-less session instead, and the reach
    conversion inside `ConversationService` would never be reached on the WS
    path at all. The same four-branch filter, so there is ONE rule and not a
    second one written in Python.

    The reach rule is only enforced when auth is enabled AND a JWT caller
    identity exists; the single-user (auth off) and device/satellite
    (`user_id=None`) paths keep the legacy always-register behavior for an
    EXISTING row.

    A session id with NO row that belonged to a deleted conversation is refused
    for every caller (#1485): the browser that still holds it would otherwise
    recreate the deleted conversation under the same id. The fresh id
    `_replacement_session_for` hands out is never recorded, so there is no
    replacement loop.
    """
    from sqlalchemy import select

    from models.database import Conversation
    from services.conversation_service import ConversationService
    from services.conversation_tombstones import is_deleted_session

    try:
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(Conversation.id).where(
                    Conversation.session_id == session_id
                )
            )
            row = result.first()
            # No ROW yet → a brand-new session, created for this caller:
            # allowed, unless the id belonged to a deleted conversation.
            # An EXISTING row must be within reach. An ownerless one is not
            # (auth-on cutover, P0 Nr. 5): with adoption gone it stays
            # ownerless, every reach branch keys on the owner, so `reaches`
            # refuses it — which is the intended answer, since anyone holding
            # the client-minted id could otherwise register for its pushes.
            if row is None:
                return not await is_deleted_session(session, session_id)
            if not settings.auth_enabled or auth_user_id is None:
                return True
            return await ConversationService(session).reaches(row.id, auth_user_id)
    except Exception as e:
        # The call sites run inside the receive loop, whose only `except` is
        # OUTSIDE the loop — a raised DB error here would tear down the whole
        # chat WS. Fail closed (refuse the push-registration) but never raise, so
        # a transient DB blip can't kill an otherwise-healthy connection.
        # Where the reach rule does not apply (auth off, device token) the
        # check only guards against reviving a deleted id, and a blip must not
        # swap a working conversation for an empty one: allow there.
        reach_applies = settings.auth_enabled and auth_user_id is not None
        logger.warning(
            f"⚠️ WS session check failed for session {session_id}; "
            f"{'refusing' if reach_applies else 'allowing'} push-register "
            f"(connection kept alive): {error_text_without_content(e)}"
        )
        return not reach_applies


async def _probe_session_freshness(session_id: str) -> tuple[int | None, bool]:
    """The newest message id of a live session, and whether it was deleted.

    Feeds `history_needs_reload`. "Deleted" is only asked when there is no
    newest message: a conversation deleted elsewhere while this socket held it
    (#1485) has none, and the reload is where the boundary check swaps the id.
    A failure answers ``(None, False)`` -- no measurement, no reload.
    """
    try:
        from services.conversation_service import ConversationService
        from services.conversation_tombstones import is_deleted_session

        async with AsyncSessionLocal() as db:
            newest = await ConversationService(db).latest_message_id(session_id)
            if newest is not None:
                return newest, False
            return None, await is_deleted_session(db, session_id)
    except Exception as e:
        logger.warning(f"⚠️ Freshness check failed: {error_text_without_content(e)}")
        return None, False


async def _carry_uploads_to_replacement(
    old_session_id: str, new_session_id: str, auth_user_id: int | None,
) -> None:
    """A file attached under a DELETED id goes along to the fresh one (#1485).

    The tab still showed the deleted conversation and uploaded for its next
    turn; that turn now runs under the new id, and under auth the attachment
    lookup matches the session (``_fetch_document_context``). Only uploads made
    after the delete move, and nothing moves for a foreign session
    (``carry_uploads_to_replacement``). Never fails the turn.
    """
    try:
        from services.conversation_tombstones import carry_uploads_to_replacement

        async with AsyncSessionLocal() as db:
            moved = await carry_uploads_to_replacement(
                db, old_session_id, new_session_id, auth_user_id,
                auth_enabled=settings.auth_enabled,
            )
        if moved:
            logger.info(f"📎 {moved} upload(s) moved to the replacement session")
    except Exception as e:
        logger.warning(f"⚠️ Moving uploads to the replacement session failed: {error_text_without_content(e)}")


async def _replacement_session_for(
    websocket: WebSocket, session_id: str, auth_user_id: int | None
) -> str | None:
    """A fresh session id when the named one is not the caller's, else None.

    Checked at the BOUNDARY — the `register` frame and the first message of a
    session — not at persistence. Everything a turn starts keys on the session
    id it began with (the scan return path remembers it in Redis, the
    paperless-confirm lookup, the push registration, the summary), so deciding
    late would leave those pointing at a conversation the turn no longer writes
    to. Deciding here means the whole turn runs on an id the caller owns.

    Announced to the client immediately; the late `ConversationNotOwnedError`
    path stays as a backstop for clients that never register.
    """
    if await _session_registerable_by(session_id, auth_user_id):
        return None
    new_id = str(uuid.uuid4())
    await _carry_uploads_to_replacement(session_id, new_id, auth_user_id)
    await websocket.send_json({"type": "session_replaced", "session_id": new_id})
    logger.info(
        f"🔁 Session replaced: the named one is not the caller's or was deleted "
        f"(user={auth_user_id})"
    )
    return new_id


async def _persist_turn_context_vars(
    session_id: str, extracted: dict, tool_summaries: list, user_id: int | None,
) -> None:
    """Store a saved turn's context variables for the next turn's prompt (#1447).

    Never fails the turn: the variables are a convenience for follow-ups.
    """
    if not extracted and not tool_summaries:
        return
    if settings.auth_enabled and user_id is None:
        # No asker (a device account, an unidentified voice): the variables
        # would reach nobody, and the write would be refused anyway.
        return
    try:
        from services.conversation_service import ConversationService

        async with AsyncSessionLocal() as db:
            await ConversationService(db).save_turn_context_vars(
                session_id, extracted,
                tool_summaries=tool_summaries,
                user_id=user_id,
                enforce_ownership=settings.auth_enabled,
            )
    except Exception as e:
        logger.warning(f"⚠️ Failed to save context vars: {error_text_without_content(e)}")


async def _restart_conversation_for_caller(
    websocket: WebSocket,
    db_session,
    ollama,
    *,
    user_id: int | None,
    content: str,
    response: str,
    user_metadata: dict | None,
    assistant_metadata: dict | None,
) -> tuple[str | None, int | None, int | None]:
    """The named session is not the caller's → give them a fresh one (P0 Nr. 5).

    The session id is minted by the CLIENT and never validated, so it can point
    at a conversation that belongs to someone else or to nobody. Refusing the
    write alone would be silent data loss: the turn is answered, the history
    quietly is not there, and nobody can tell "not saved" from "saved
    elsewhere". So the server opens a conversation of its own, saves the turn
    into it, and tells the client which id to use from now on.

    The frame carries the new id and NOTHING else — no reason, no owner. A
    "that one is taken" would turn this into an oracle for probing session ids.

    The same path answers a conversation deleted while the turn ran (#1485,
    ``ConversationDeletedError``): the turn lands in a fresh conversation
    instead of reviving the deleted id.

    Returns ``(session_id, user_message_id, assistant_message_id)``; the session
    id is ``None`` when, under auth, the turn carries no identity to own a
    conversation — a replacement would then just mint another ownerless row,
    one per turn. Under auth-off every row is ownerless and the only refusal is
    a deleted id, which the client stops naming once it got the new one.
    """
    if user_id is None and settings.auth_enabled:
        logger.warning(
            "⚠️ Refused session, and no identity to open a replacement for — "
            "turn not persisted"
        )
        return None, None, None
    new_session_id = str(uuid.uuid4())
    user_msg = await ollama.save_message(
        new_session_id, "user", content, db_session,
        metadata=user_metadata if user_metadata else None,
        user_id=user_id,
        enforce_ownership=settings.auth_enabled,
    )
    assistant_msg = await ollama.save_message(
        new_session_id, "assistant", response, db_session,
        metadata=assistant_metadata,
        user_id=user_id,
        enforce_ownership=settings.auth_enabled,
    )
    await websocket.send_json(
        {"type": "session_replaced", "session_id": new_session_id}
    )
    logger.info(
        f"🔁 Session replaced: the turn was saved in a new conversation "
        f"(user={user_id})"
    )
    return new_session_id, user_msg.id, assistant_msg.id


def _parse_mcp_raw_data(data: list) -> any:
    """Parse MCP raw_data format: [{"type": "text", "text": "{JSON}"}] → parsed content.

    MCP execute_tool() returns data as a list of content blocks.
    The actual result data is a JSON string inside the "text" field.
    Returns the parsed data (dict or list) or None if not MCP format.
    """
    import json

    if not data or not isinstance(data, list):
        return None

    # Check if this looks like MCP raw_data format
    # MCP format: all items have "type" and "text" keys
    if not all(isinstance(item, dict) and "type" in item and "text" in item for item in data):
        return None

    # Concatenate all text blocks and try to parse as JSON
    # Only TEXT blocks that carry a string: `mcp_client` stores `text: None`
    # for a block without text, and a `None` in the join is a TypeError.
    combined_text = "\n".join(
        item["text"] for item in data
        if item.get("type") == "text" and isinstance(item.get("text"), str)
    )
    if not combined_text:
        return None

    try:
        parsed = json.loads(combined_text)
        return parsed
    except (json.JSONDecodeError, TypeError):
        # Not valid JSON — return as plain text summary
        if len(combined_text) > 50:
            return {"text_summary": combined_text}
        return None


def _extract_agent_sources(tool_results: list) -> list[dict]:
    """Collect provenance sources from this turn's knowledge_search tool results.

    Returns a deduped (by document_id) list of {document_id, filename, title, tier}
    for the chat "source chips" UI. The sources are already circle-filtered at
    retrieval time (rag.search pins to the asker's user_id), so surfacing them is
    pure display — no second permission path. Empty list when the turn used no
    knowledge_search (the UI renders nothing for an empty list).
    """
    sources: list[dict] = []
    seen: set = set()
    for tool_name, data in tool_results:
        if tool_name != "internal.knowledge_search" or not isinstance(data, dict):
            continue
        # `data` is the tool's INNER result dict (AgentStep.data = result["data"],
        # set in agent_service), so `sources` lives at the top level here — NOT
        # nested under another "data" key.
        for src in data.get("sources") or []:
            doc_id = src.get("document_id") if isinstance(src, dict) else None
            if doc_id is None or doc_id in seen:
                continue
            seen.add(doc_id)
            sources.append(src)
    return sources


async def _turn_sources(
    tool_results: list, rag_results: list, user_id: int | None,
    user_permissions: list[str] | None,
) -> list[dict]:
    """The source chips of one turn -- the `done` frame and
    `message_metadata.sources` both carry exactly this list.

    Flag off (`CHAT_DOCUMENT_LINKS_ENABLED`): `_extract_agent_sources`, as
    before -- knowledge_search sources only, passed through untouched.
    Flag on: `document_sources.turn_sources` adds Paperless documents, the
    direct RAG path and server-built open targets. Building chips must never
    cost the user the answer, so a failure there falls back to the flag-off
    list.
    """
    if not settings.chat_document_links_enabled:
        return _extract_agent_sources(tool_results)
    try:
        from api.websocket.document_sources import turn_sources

        return await turn_sources(tool_results, rag_results, user_id, user_permissions)
    except Exception as e:
        from utils.log_safety import error_text_without_content

        logger.warning(
            f"chat sources: building open targets failed, falling back to plain "
            f"knowledge sources: {error_text_without_content(e)}"
        )
        return _extract_agent_sources(tool_results)


# The kiosk active-subsystem pulse helpers (INTERNAL_SUBSYSTEM_LABELS,
# extract_subsystems_used, broadcast_turn_activity) moved to
# ``api.websocket.kiosk_data`` so the voice path (satellite_handler) can emit the
# same pulse — imported at the emit site below.


def _collect_tool_artifacts(tool_results: list) -> list:
    """Gen-UI: gather typed artifacts a tool emitted in its result ``data``.

    The render/weather widget tools return ``data={"artifacts": [...]}``; the
    agent loop already collects every tool result's data into
    ``agent_tool_results``. This flattens the artifacts out so the chat handler
    can hand them to ``_emit_turn_artifacts`` (which re-validates + emits +
    persists, same path as the sub-intent producers). Empty when no tool emitted
    an artifact — a no-op for ordinary turns.
    """
    artifacts: list = []
    for _tool, data in tool_results:
        if isinstance(data, dict):
            arts = data.get("artifacts")
            if isinstance(arts, list):
                artifacts.extend(arts)
    return artifacts


def _note_agent_step(step, outcomes: list, aborted_tools: set, tool_results: list) -> None:
    """What one step of the agent loop adds to the verdict on the turn.

    🛑 The abort reason is read from ANY step. The loop sets it on the `error`
    step that announces the abort; read only from `tool_result` steps -- as it
    was -- it was never seen, and `_failed_agent_actions` got an empty set in
    every turn.
    """
    if step.abort_reason and step.tool:
        # The loop stopped ITSELF -- the repetitions before that are its own,
        # not the tool's.
        aborted_tools.add(step.tool)
    if step.step_type == "tool_result":
        outcomes.append((step.tool, step.success))
        if step.success and step.data:
            tool_results.append((step.tool, step.data))


def _failed_agent_actions(outcomes: list, aborted_tools: set | None = None) -> list:
    """Which ACTIONS of this agent turn ended in failure.

    ``outcomes`` is every ``tool_result`` step of the turn as ``(tool, success)``
    in call order. An action's outcome is its LAST attempt with that tool: the
    agent routinely gets a parameter rejected and immediately retries the same
    tool, and such a turn RECOVERED — it did not fail. A tool that was never
    retried and ended in failure DID fail, even when a different tool succeeded
    afterwards: the shape measured on 2026-10-04 is `route_scan` failing and a
    read tool then succeeding while the agent explains why.

    Order matters, dict insertion order does not: the verdict is per tool name,
    so the list is "actions that ended badly", not "calls that failed".

    🛑 ``aborted_tools`` are the tools whose repetition the agent loop aborted
    ITSELF (loop detection). If such a tool already SUCCEEDED in the turn, it
    does not count as failed -- the later attempts were produced by the loop,
    not by the tool.

    Why, observed on 2026-10-29: "scanne nach x-idra" started the scan in
    step 1 (`success=True`, the job `done` 22 s later), the agent called the
    same tool twice more, got "already running", and loop detection aborted.
    Under the "last attempt counts" rule the turn counted as failed -- the user
    saw an error for a scan that had run, and the stale-error marker (#1367)
    passed it on to the next turn. The rule is unchanged for every other
    shape; only the repetitions produced by the abort itself no longer flip the
    verdict.
    """
    last: dict[str, bool | None] = {}
    ever_succeeded: set = set()
    for tool, success in outcomes:
        name = tool or "?"
        last[name] = success
        if success:
            ever_succeeded.add(name)
    aborted = aborted_tools or set()
    return [
        tool for tool, success in last.items()
        if success is False
        and not (tool in aborted and tool in ever_succeeded)
    ]


def _build_agent_action_result(tool_results: list, failed_actions: list | None = None) -> dict:
    """Build a synthetic action_result from agent tool results for conversation history.

    Agent loop responses don't have action_result like single-intent paths.
    This collects the most useful tool results (searches, not downloads) and
    builds a result dict that _build_action_summary can process.

    ``success`` is the turn's OUTCOME, not the fact that a call came back
    (#1367). It used to be hardcoded ``True``, so a tool reporting its failure
    inside its own payload — `{"ok": false, …}` from the scanner — produced
    ``action_success: true`` and the stale-error marker in
    ``agent_service._build_agent_prompt`` never fired: the next turn read the old
    refusal as present fact and answered from it without calling the tool again.
    Fixing only ``mcp_client._detect_inner_error`` is NOT enough — a failed step
    carries no ``data``, so it never reaches ``tool_results`` and the turn would
    merely go from ``true`` to ``None``, which is just as unmarked.

    Returns None only when the turn neither produced usable data nor failed.
    """
    # Search/list/get results carry the IDs and titles a follow-up names
    # ("das zweite", "schick das per mail"); download/send results do not.
    # EVERY such result is kept, in call order (`_agent_results`): keeping only
    # the last one dropped the Paperless hits whenever an empty knowledge-base
    # search ran after them in the same step, and "Öffne das zweite" then
    # guessed document_id=2 (conversation bench, 2026-12-23, 10/10 on both
    # sides once the documents agent searched both sources every time).
    with_data = [(name, data) for name, data in tool_results if data]
    picked = [
        (name, data) for name, data in with_data
        if any(kw in (name or "") for kw in ("search", "list", "get_"))
    ] or with_data[-1:]

    if not picked and not failed_actions:
        return None

    best_intent, best_data = picked[-1] if picked else (None, None)
    result = {
        "success": not failed_actions,
        "data": best_data,
        "_agent_intent": best_intent,
        "_agent_results": picked,
    }
    if failed_actions:
        # Tool NAMES only — the reason stays out of the metadata. The operator
        # needs to know WHICH action failed without reading someone's chat.
        result["failed_actions"] = list(failed_actions)
    return result


def _build_agent_results_summary(results: list, max_chars: int = 2000) -> str:
    """One summary line block per tool result of an agent turn, in call order.

    The budget is shared, so two results together never exceed what one
    result could use before (`max_chars`), and each keeps its own head
    (`<tool> → …`) so a follow-up can tell which source an ID came from.
    """
    if not results:
        return ""
    share = max(200, max_chars // len(results))
    parts = [
        _build_action_summary({"intent": name}, {"success": True, "data": data}, share)
        for name, data in results
    ]
    return "\n".join(p for p in parts if p)[:max_chars]


def _build_action_summary(intent: dict, action_result: dict, max_chars: int = 2000) -> str:
    """Build a compact summary of action results for conversation history.

    This enables follow-up references like "die letzte" or "schick das per mail"
    by including structured result data (IDs, titles, dates) in the history.
    """
    import json

    intent_name = intent.get("intent", "") if intent else ""
    data = action_result.get("data")
    if not data:
        return ""

    # For dict results with nested lists (e.g. {"results": [...], "count": 17})
    if isinstance(data, dict):
        results_list = data.get("results") or data.get("items") or data.get("documents")
        if isinstance(results_list, list):
            return _build_action_summary(
                intent, {"success": True, "data": results_list}, max_chars
            )
        # Simple dict — compact JSON
        compact = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        return f"{intent_name} → {compact[:max_chars]}"

    # For list results (e.g. search_documents, MCP tool results)
    if isinstance(data, list):
        # MCP tools return [{"type": "text", "text": "{JSON string}"}]
        # Parse the inner JSON to extract actual result data
        parsed_data = _parse_mcp_raw_data(data)
        if parsed_data is not None:
            return _build_action_summary(intent, {"success": True, "data": parsed_data}, max_chars)

        items = []
        for item in data[:10]:  # max 10 items
            if isinstance(item, dict):
                # Pick key fields: id, title, name, subject, date
                summary_parts = []
                for key in ("id", "title", "name", "subject", "created", "date"):
                    if key in item:
                        summary_parts.append(f"{key}={item[key]}")
                if summary_parts:
                    items.append(", ".join(summary_parts))
            else:
                items.append(str(item)[:100])
        if not items:
            return ""
        result = f"{intent_name} → {len(data)} Ergebnisse:\n" + "\n".join(f"  - {i}" for i in items)
        if len(data) > 10:
            result += f"\n  ... und {len(data) - 10} weitere"
        return result[:max_chars]

    return ""


async def _route_chat_tts_output(
    room_context: dict,
    response_text: str,
    websocket: WebSocket,
) -> bool:
    """Fire the `route_chat_tts_to_device_output` hook for domain routing.

    The actual HA-media-player routing logic used to live here inline
    but moved to `ha_glue/services/chat_voice_handlers.py` in Phase 1
    W2 Phase B.2a. Platform-only deploys (no handler registered) get
    `False` and the frontend plays TTS — same behavior as a pro deploy
    where ha_glue is loaded but smart_home is disabled.
    """
    if not room_context or not room_context.get("room_id"):
        return False

    try:
        from utils.hooks import run_hooks
        results = await run_hooks(
            "route_chat_tts_to_device_output",
            room_context=room_context,
            response_text=response_text,
        )
        for result in results:
            if isinstance(result, bool):
                return result
            logger.warning(
                f"⚠️  route_chat_tts_to_device_output handler returned "
                f"unexpected shape (type={type(result).__name__}); ignoring"
            )
    except Exception as e:
        logger.error(f"❌ Chat TTS routing hook failed: {error_text_without_content(e)}")
    return False


async def _followup_chips_background(
    websocket,
    user_message: str,
    assistant_response: str,
    lang: str,
    model: str,
    count: int,
    timeout: float,
) -> None:
    """Background task: generate follow-up suggestion chips AFTER `done`, then
    push them as a separate `followups` frame.

    Off the turn's critical path on purpose — a synchronous pre-`done` call would
    delay the spinner-off / TTS-resume / wakeword re-arm that the frontend gates
    on `done` (harmful especially for voice turns, which can't use the chips).
    Best-effort + bounded: no chips on any failure/timeout, never raises.
    """
    try:
        from services.followup_service import generate_followups
        chips = await asyncio.wait_for(
            generate_followups(
                user_message, assistant_response, lang=lang, model=model, count=count
            ),
            timeout=timeout,
        )
        if chips:
            await websocket.send_json({"type": "followups", "suggested_followups": chips})
    except Exception as e:
        logger.debug(f"follow-up chips skipped: {error_text_without_content(e)}")


def _format_file_size(size_bytes: int | None) -> str:
    """Format file size in human-readable form."""
    if not size_bytes:
        return "unknown size"
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


# --- Paperless cold-start confirm handoff (deterministic bridge) -----------
# forward_attachment_to_paperless leaves a paperless_pending_confirms row and
# shows the user a preview; the user's NEXT message is their response. The
# router/agent has no notion of a pending confirm, so without this bridge the
# reply ("ja" / "1:neu, 2:x") is treated as a fresh request and the upload never
# commits. We resolve the pending row per session and, when the message looks
# like a confirm reply, route it straight to internal.paperless_commit_upload;
# non-matches fall through to the agent (LLM fallback).
_CONFIRM_REPLY_RE = re.compile(
    r"^\s*(ja|nein|yes|no|ok|okay|abbrechen|cancel|neu|new|x)\b", re.IGNORECASE
)
_CONFIRM_FIELD_RE = re.compile(r"\b\d+\s*:\s*\S+")  # per-field choice, e.g. "1:neu", "2: x"
_PENDING_CONFIRM_MAX_AGE_MIN = 60  # ignore abandoned confirms older than this


def _looks_like_confirm_reply(text: str) -> bool:
    """Does this message look like a reply to a Paperless confirm preview
    (ja/nein, or per-field choices like '1:neu, 2:x')? Only consulted when a
    pending confirm already exists for the session."""
    t = (text or "").strip()
    return bool(_CONFIRM_REPLY_RE.match(t) or _CONFIRM_FIELD_RE.search(t))


async def _pending_paperless_confirm(session_id: str, caller_id: int | None) -> str | None:
    """confirm_token of the most recent *fresh* pending Paperless confirm for
    this session, else None. The row exists only while a confirm awaits the
    user (forward creates it; commit/abort deletes it; edit-rounds keep it). A
    freshness window guards against an abandoned row hijacking a later message.

    Under auth the confirm is the uploader's (#1568): a shared room thread has
    several members, and another member's "ja" must neither commit it nor see
    its token in their prompt. ``caller_id`` is the server's identity of the
    turn; without one nothing matches."""
    if settings.auth_enabled and caller_id is None:
        return None
    try:
        from datetime import datetime, timedelta

        from sqlalchemy import select

        from models.database import PaperlessPendingConfirm

        cutoff = datetime.utcnow() - timedelta(minutes=_PENDING_CONFIRM_MAX_AGE_MIN)
        async with AsyncSessionLocal() as db:
            row = (await db.execute(
                select(PaperlessPendingConfirm)
                .where(
                    PaperlessPendingConfirm.session_id == session_id,
                    PaperlessPendingConfirm.created_at >= cutoff,
                    *(
                        (PaperlessPendingConfirm.user_id == caller_id,)
                        if settings.auth_enabled else ()
                    ),
                )
                .order_by(PaperlessPendingConfirm.created_at.desc())
                .limit(1)
            )).scalar_one_or_none()
            return str(row.confirm_token) if row else None
    except Exception as e:
        logger.warning(f"⚠️ Pending-confirm lookup failed: {error_text_without_content(e)}")
        return None


async def _fetch_document_context(
    attachment_ids: list[int], *, lang: str, session_id: str | None,
) -> str:
    """Fetch extracted text from uploaded documents and format as prompt context.

    Under auth only uploads attached to THIS turn's conversation are read
    (``ChatUpload.session_id == session_id``). The ids come from the client
    and are sequential: without the session match any user could name another
    user's upload id and have its text put into their own prompt, past every
    reach check the REST routes apply. The session is the boundary-checked one
    (after ``_replacement_session_for``), and ``POST /api/chat/upload`` only
    attaches to a session the caller may write — so an upload in this session
    is one the caller reaches. Auth off: unchanged.

    Args:
        attachment_ids: List of ChatUpload IDs to include
        lang: Language for prompt templates (de/en)
        session_id: The turn's (boundary-checked) session id

    Returns:
        Formatted document context string, or empty string on error/no results.
    """
    if not attachment_ids:
        return ""

    try:
        from sqlalchemy import select

        from models.database import ChatUpload
        from services.prompt_manager import prompt_manager

        query = select(ChatUpload).where(
            ChatUpload.id.in_(attachment_ids),
            ChatUpload.status == "completed",
            ChatUpload.extracted_text.isnot(None),
        )
        if settings.auth_enabled:
            if not session_id:
                return ""
            query = query.where(ChatUpload.session_id == session_id)
        async with AsyncSessionLocal() as db:
            uploads = (await db.execute(query)).scalars().all()

        if not uploads:
            return ""

        max_chars = settings.chat_upload_max_context_chars

        if len(uploads) == 1:
            doc = uploads[0]
            text = doc.extracted_text[:max_chars] if doc.extracted_text else ""
            return prompt_manager.get(
                "chat", "document_context_section", lang=lang,
                attachment_id=str(doc.id),
                # #686: uploaded filename + extracted text are untrusted — a
                # crafted doc could otherwise close <uploaded_document> and inject.
                filename=neutralize_delimiters(doc.filename or "document"),
                file_size=_format_file_size(doc.file_size),
                document_text=neutralize_delimiters(text),
            )

        # Multiple documents — distribute max_chars evenly
        per_doc_chars = max_chars // len(uploads)
        doc_sections = []
        for doc in uploads:
            text = doc.extracted_text[:per_doc_chars] if doc.extracted_text else ""
            section = prompt_manager.get(
                "chat", "document_separator", lang=lang,
                attachment_id=str(doc.id),
                # #686: untrusted uploaded filename + extracted text (see above).
                filename=neutralize_delimiters(doc.filename or "document"),
                file_size=_format_file_size(doc.file_size),
                document_text=neutralize_delimiters(text),
            )
            doc_sections.append(section)

        return prompt_manager.get(
            "chat", "document_context_multi_section", lang=lang,
            count=str(len(uploads)),
            documents="\n\n".join(doc_sections),
        )

    except Exception as e:
        logger.warning(f"Document context fetch failed: {error_text_without_content(e)}")
        return ""


def _format_memory_line(m: dict) -> str:
    """Render one retrieved memory as a context line, surfacing its subject.

    The subject tag is the D9 fix for the cross-person conflation: each fact
    carries WHO it is about (``- [FACT · Alice] ...``) so the LLM never merges
    facts about different people. Falls back to the bare category when the
    memory has no subject (speaker-self / general facts).
    """
    cat_label = (m.get("category") or "").upper()
    subject = m.get("subject_name")
    # #686: subject name + memory content are document/conversation-derived
    # (untrusted); neutralize so a stored memory can't forge a prompt delimiter.
    tag = f"{cat_label} · {neutralize_delimiters(subject)}" if subject else cat_label
    return f"- [{tag}] {neutralize_delimiters(m.get('content', ''))}"


# A question about the asker's OWN name (#1801). Two signals must meet in one message: a first-person
# word and a naming word (de/en/it/fr). Deliberately biased towards a match: a false hit ("Wie heißt
# mein Zahnarzt?") only puts the account name back in, which is the pre-#1801 state; a miss leaves
# "Wie heiße ich?" unanswered on an account without memories. Not a classifier — the measured
# alternative (embedding similarity to the anchor line) could not tell "Wie heiße ich?" from "Hallo".
_SELF_WORD = re.compile(
    r"(?<!\w)(?:ich|mich|mir|mein\w*|i|me|my|myself|mi|mio|mia|je|moi|mon|ma)(?!\w)", re.IGNORECASE,
)
_NAMING_WORD = re.compile(
    r"(?<!\w)(?:hei(?:ss|ß)\w*|name\w*|called|nom|nome|chiam\w*|appel\w*"
    r"|wer\s+bin|who\s+am|chi\s+sono|qui\s+suis)",
    re.IGNORECASE,
)


def _asks_for_own_name(content: str) -> bool:
    """True when the message asks for, or needs, the asker's own name (#1801)."""
    return bool(_SELF_WORD.search(content) and _NAMING_WORD.search(content))


async def _memory_speaker_name(db, user_id: int | None) -> str | None:
    """The asker's name from the ACCOUNT, to anchor the memory section.

    Without it the model has no name for the user but the ones in subject-tagged
    lines, and a fact about somebody else ("[FACT · <name>] Name ist <name>",
    extracted from a dunning letter) became the user's name (2026-11-30). Never
    taken from a memory. Sanitised like the KG speaker clause: the profile name is
    user-controlled and lands in the prompt. None when unknown — no line, no guess.
    """
    if user_id is None:
        return None
    from models.database import User
    from services.knowledge_graph_service import KnowledgeGraphService

    user = await db.get(User, user_id)
    if user is None:
        return None
    return KnowledgeGraphService._resolve_speaker_name(user)


async def _retrieve_memory_context(content: str, user_id: int | None, lang: str) -> str:
    """Retrieve relevant memories and format as prompt section."""
    from utils.hooks import run_hooks

    sections: list[str] = []

    # Built-in memory retrieval
    if settings.memory_enabled:
        from services.conversation_memory_service import ConversationMemoryService
        from services.prompt_manager import prompt_manager

        try:
            async with AsyncSessionLocal() as db:
                service = ConversationMemoryService(db)
                # Essential memories (always injected, similarity-independent)
                essential = await service.retrieve_essential(user_id=user_id)
                # Semantic memories (query-dependent)
                semantic = await service.retrieve(content, user_id=user_id)
                # Merge: essential first, then semantic (deduplicated)
                seen_ids = {m["id"] for m in essential}
                combined = list(essential)
                for m in semantic:
                    if m["id"] not in seen_ids:
                        combined.append(m)

                # The account name goes in only when the turn needs it (#1801): with memories, to keep a
                # named line from being read as the user's name (#1692); without, only for a question
                # about the user's own name. Everywhere else it changed the answer — a greeting by name
                # on every turn, and the length of a tool-result answer, in a direction set by the data.
                needs_name = bool(combined) or _asks_for_own_name(content)
                speaker = await _memory_speaker_name(db, user_id) if needs_name else None
                speaker_line = (
                    prompt_manager.get("chat", "memory_speaker_line", lang=lang, name=speaker).strip()
                    if speaker else ""
                )
                if combined:
                    lines = [_format_memory_line(m) for m in combined]
                    memories_str = "\n".join(lines)
                    sections.append(prompt_manager.get(
                        "chat", "memory_context_section", lang=lang,
                        memories=memories_str, speaker_line=speaker_line,
                    ))
                elif speaker_line:
                    # No memories (yet), but a question about the user's own name: without the account
                    # name it had no answer (xidra, 2026-12-01). Never BARE, always under its own
                    # heading (#1799): in the agent prompt the block follows the last tool result.
                    sections.append(prompt_manager.get(
                        "chat", "memory_speaker_section", lang=lang, speaker_line=speaker_line,
                    ))
        except Exception as e:
            logger.warning(f"Memory retrieval failed: {error_text_without_content(e)}")

    # Hook: retrieve_context — plugins can inject additional context (e.g. graph)
    try:
        hook_results = await run_hooks(
            "retrieve_context", query=content, user_id=user_id, lang=lang
        )
        for r in hook_results:
            if isinstance(r, str) and r.strip():
                sections.append(r)
    except Exception as e:
        logger.warning(f"retrieve_context hook failed: {error_text_without_content(e)}")

    return "\n\n".join(sections)


async def _stream_rag_response(
    content: str,
    knowledge_base_id,
    ollama,
    session_state: "ConversationSessionState",
    websocket: WebSocket,
    memory_context: str = "",
    document_context: str = "",
    personality_style: str | None = None,
    personality_prompt: str | None = None,
    user_id: int | None = None,
    time_context: str = "",
    role_name: str | None = None,
    lang: str = "de",
    rag_results_out: list | None = None,
) -> str:
    """Stream a RAG-enhanced or plain conversation response.

    Handles RAG context lookup, caching, follow-up detection, and fallback
    to plain conversation if no RAG context is found.

    ``rag_results_out``: filled with the search results the answer was
    generated FROM (fresh, or the cached ones of a follow-up) -- and only when
    the answer really was RAG-backed, not on the plain-conversation fallback.
    The caller turns them into source chips (`document_sources.turn_sources`).

    Returns:
        The full response text.
    """
    full_response = ""
    used_results: list | None = None

    if settings.rag_enabled:
        try:
            from services.rag_service import RAGService

            rag_context = None
            is_followup = is_followup_question(content, session_state.last_query)

            if is_followup and session_state.is_rag_context_valid():
                rag_context = session_state.last_rag_context
                used_results = session_state.last_rag_results
                logger.info(f"📚 RAG follow-up detected, using cached context ({len(rag_context)} chars)")
            else:
                async with AsyncSessionLocal() as db_session:
                    rag_service = RAGService(db_session)

                    logger.info(f"📚 RAG search: query={logged_content(content)}, kb_id={knowledge_base_id}, is_followup={is_followup}")

                    search_results = await rag_service.search(
                        query=content,
                        knowledge_base_id=knowledge_base_id,
                        user_id=user_id,
                    )

                    if search_results:
                        used_results = search_results
                        rag_context = rag_service.format_context_from_results(search_results)
                        session_state.update_rag_context(
                            context=rag_context,
                            results=search_results,
                            query=content,
                            kb_id=knowledge_base_id
                        )
                        logger.info(f"📚 RAG context found and cached ({len(rag_context)} characters)")

            if rag_context:
                await websocket.send_json({
                    "type": "rag_context",
                    "has_context": True,
                    "knowledge_base_id": knowledge_base_id,
                    "is_followup": is_followup
                })

                from services.output_gate import stream_or_gate
                full_response += await stream_or_gate(
                    ollama.chat_stream_with_rag(
                        content,
                        rag_context,
                        history=session_state.conversation_history if is_followup else None,
                        memory_context=memory_context,
                        document_context=document_context,
                        personality_style=personality_style,
                        personality_prompt=personality_prompt,
                        time_context=time_context,
                    ),
                    websocket,
                    role_name=role_name,
                    user_id=user_id,
                    lang=lang,
                )

                session_state.add_to_history("user", content)
                session_state.add_to_history("assistant", full_response)
                if rag_results_out is not None and used_results:
                    rag_results_out.extend(used_results)
                return full_response
            else:
                logger.info("📚 No RAG context found, using plain conversation")
                await websocket.send_json({
                    "type": "rag_context",
                    "has_context": False,
                    "knowledge_base_id": knowledge_base_id
                })
        except Exception as e:
            logger.error(f"❌ RAG error, falling back to plain conversation: {type(e).__name__}: {error_text_without_content(e)}")
            logger.error(f"at {frames_without_content(e)}")

    # Fallback: plain conversation
    from services.output_gate import stream_or_gate
    full_response += await stream_or_gate(
        ollama.chat_stream(content, history=session_state.conversation_history, memory_context=memory_context, document_context=document_context, personality_style=personality_style, personality_prompt=personality_prompt, time_context=time_context),
        websocket,
        role_name=role_name,
        user_id=user_id,
        lang=lang,
    )

    return full_response


@router.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    token: str = Query(None, description="Authentication token")
):
    """WebSocket connection for real-time chat."""
    # Get client IP for rate limiting
    ip_address = websocket.client.host if websocket.client else "unknown"

    # Check authentication if enabled
    auth_result = await authenticate_websocket(websocket, token)
    if not auth_result:
        await websocket.close(code=WSAuthError.UNAUTHORIZED, reason="Authentication required")
        return

    await websocket.accept()
    logger.info(f"✅ WebSocket connection established (IP: {ip_address})")

    # Get rate limiter
    rate_limiter = get_rate_limiter()

    # Initialize session state for conversation persistence
    session_state = ConversationSessionState()

    # Access app state through websocket.app
    app = websocket.app
    ollama = app.state.ollama
    # Try to auto-detect room context from IP address via hook.
    # ha_glue's handler uses RoomService.get_room_context_by_ip; on pro
    # deploys with no handler, room_context stays None and chat proceeds
    # without it.
    room_context = None
    try:
        if ip_address and ip_address != "unknown":
            from utils.hooks import run_hooks
            results = await run_hooks(
                "resolve_room_context_by_ip",
                ip_address=ip_address,
            )
            for result in results:
                if isinstance(result, dict):
                    room_context = result
                    break
                if result is not None:
                    logger.warning(
                        f"⚠️  resolve_room_context_by_ip handler returned "
                        f"unexpected shape (type={type(result).__name__}); ignoring"
                    )
            if room_context:
                logger.info(
                    f"🏠 Auto-detected room from IP {ip_address}: "
                    f"{room_context.get('room_name')} "
                    f"(device: {room_context.get('device_name', room_context.get('device_id'))})"
                )
            else:
                logger.debug(f"📍 No room context for IP {ip_address}")
    except Exception as e:
        logger.warning(f"⚠️ Failed to detect room context: {error_text_without_content(e)}")

    # Kiosk core-activity: True between marking THIS connection's in-flight chat
    # turn active and clearing it, so a mid-turn disconnect/error still decrements
    # the global counter in the outer handlers below (no stuck "processing" core).
    _chat_turn_marked = False

    # Read the socket for the whole connection, also while a turn runs below:
    # otherwise uvicorn stops reading at the first frame sent during the turn,
    # misses the pong to its keepalive ping and closes with 1011 (#1570). The
    # frames are still processed one at a time, in arrival order.
    frames = ClientFrameReader(websocket, decode="json", label="chat")

    try:
        while True:
            # Receive message
            data = await frames.next()

            # Per-message request id, minted FIRST so every error path
            # (rate-limit, validation) gets a fresh correlator instead of
            # the "--------" sentinel or the previous turn's leftover.
            # Mirrors the voice_originated.set(False) clear-before-validate
            # pattern below. Client-supplied request_id (if any) overwrites
            # this after validation.
            #
            # Without this set(), the ContextVar falls through to its
            # default "--------" — every downstream log line, every Reva
            # observability counter, and every wb_field_provenance row
            # written in the async flush gets the sentinel, defeating
            # correlation. Child tasks spawned via
            # ``asyncio.create_task`` / ``asyncio.gather`` inherit the
            # value automatically (Python 3.7+ context propagation).
            request_id_var.set(uuid.uuid4().hex[:8])

            # Rate limiting check
            allowed, reason = rate_limiter.check(ip_address, at=frames.arrived_at)
            if not allowed:
                await send_ws_error(websocket, WSErrorCode.RATE_LIMITED, reason)
                continue

            # Voice-origin signal: clear FIRST, then set after validation.
            # Two-step so we can't leak the previous message's value if a
            # future refactor adds an early-return path before the post-
            # validation .set(). Child tasks spawned via
            # ``asyncio.create_task`` / ``asyncio.gather`` inherit the
            # value automatically (Python 3.7+ context propagation).
            voice_originated.set(False)

            # Lightweight session-register frame (client sends it on WS open /
            # when it has a session_id). Registers the connection NOW so
            # background pushes — e.g. the async chat-upload `upload_processed`
            # event — can reach this session BEFORE the user's first text
            # message. Without this, register_ws_connection only fires on the
            # first chat message, so an upload-then-wait flow leaves the session
            # unregistered and notify_session silently no-ops (chip stuck in
            # "processing"). WSChatMessage is Literal["text"], so handle the
            # register frame before that validation.
            if isinstance(data, dict) and data.get("type") == "register":
                reg_sid = data.get("session_id")
                if reg_sid:
                    _reg_uid = auth_result.get("user_id") if isinstance(auth_result, dict) else None
                    # Not the caller's (foreign, or ownerless now that adoption
                    # is gone)? Hand out a fresh one here, before anything keys
                    # on the refused id.
                    _replacement = await _replacement_session_for(
                        websocket, reg_sid, _reg_uid
                    )
                    if _replacement is not None:
                        reg_sid = _replacement
                    register_ws_connection(reg_sid, websocket)
                    # A switch to another conversation drops the previous
                    # one's history, so the next message loads this one's.
                    session_state.bind_session(reg_sid)
                continue

            # Structured Paperless-confirm decision from the interactive confirm
            # card. The card submits {type:"paperless_confirm", confirm_token,
            # decisions:[{idx,action,value}], abort?} instead of free text, so we
            # route straight to internal.paperless_commit_upload with the
            # structured decisions — bypassing the free-text parser entirely.
            # Handled before WSChatMessage validation (which is Literal["text"]).
            if isinstance(data, dict) and data.get("type") == "paperless_confirm":
                confirm_token = data.get("confirm_token")
                # Prefer the server-tracked session (set on the `register` frame
                # / first message) over the client-supplied one — the pending
                # lookup is session-scoped, so trusting client input here would
                # let a leaked confirm_token cross session boundaries.
                confirm_sid = session_state.db_session_id or data.get("session_id")
                # `user_id` is a loop-body local (first bound after WSChatMessage
                # validation below), so derive the connection identity locally —
                # referencing the later local here raises UnboundLocalError when a
                # confirm frame is the first frame on a (re)connected socket.
                confirm_user_id = (
                    auth_result.get("user_id") if isinstance(auth_result, dict) else None
                )
                if not confirm_token:
                    await send_ws_error(
                        websocket, WSErrorCode.INVALID_MESSAGE,
                        "paperless_confirm requires 'confirm_token'",
                    )
                    continue
                try:
                    from services.action_executor import ActionExecutor
                    _mcp = getattr(app.state, "mcp_manager", None)
                    _executor = ActionExecutor(mcp_manager=_mcp, session_id=confirm_sid)
                    _params = {"confirm_token": confirm_token}
                    if data.get("abort"):
                        _params["abort"] = True
                    else:
                        _params["decisions"] = data.get("decisions") or []
                    action_result = await _executor.execute(
                        {
                            "intent": "internal.paperless_commit_upload",
                            "parameters": _params,
                            "confidence": 1.0,
                        },
                        user_id=confirm_user_id,
                    )
                    await websocket.send_json({
                        "type": "action",
                        "intent": {"intent": "internal.paperless_commit_upload"},
                        "result": action_result,
                    })
                    _confirm_msg = action_result.get("message", "") or ""
                    if _confirm_msg:
                        await websocket.send_json({"type": "stream", "content": _confirm_msg})
                    await websocket.send_json({"type": "done"})
                    logger.info(
                        f"📎 Paperless confirm card → commit token "
                        f"{str(confirm_token)[:8]} (session {confirm_sid})"
                    )
                except Exception as e:
                    logger.warning(f"⚠️ Paperless confirm card handoff failed: {error_text_without_content(e)}")
                    await send_ws_error(
                        websocket, WSErrorCode.INTERNAL_ERROR,
                        "Bestätigung konnte nicht verarbeitet werden.",
                    )
                continue

            # Interactive device-control widget click (Gen-UI). The widget sends
            # {type:"device_action", entity_id, action}; we gate on the HA_CONTROL
            # permission (fail-closed), then route to internal.device_action which
            # re-validates domain/action/entity before calling HA. The widget can
            # grant NO control the user doesn't already have via the agent (same
            # HA_CONTROL gate). Handled before WSChatMessage validation.
            # NOTE (by design): this direct, authenticated click does NOT fire the
            # `verify_tool_call` hook (which only runs on the agent's `mcp.*`
            # path). A plugin voice-2FA gate on agent-issued HA calls therefore
            # does not intercept widget clicks — that gate is for LLM/voice-
            # originated actions, not a deliberate tap; HA_CONTROL is the gate here.
            if isinstance(data, dict) and data.get("type") == "device_action":
                da_user_id = auth_result.get("user_id") if isinstance(auth_result, dict) else None
                entity_id = data.get("entity_id")
                action = data.get("action")
                da_value = data.get("value")  # optional numeric (brightness / temperature)
                if (not isinstance(entity_id, str) or not entity_id or len(entity_id) > 255
                        or not isinstance(action, str) or not action
                        # bool is an int subclass — exclude it so `value: true`
                        # can't slip through as a numeric (mirrors _require_str /
                        # _finite_number in artifact_service).
                        or (da_value is not None and (isinstance(da_value, bool)
                                                      or not isinstance(da_value, (int, float))))):
                    await send_ws_error(
                        websocket, WSErrorCode.INVALID_MESSAGE,
                        "device_action requires 'entity_id' (≤255 chars), 'action', optional numeric 'value'",
                    )
                    continue
                # AUTH-enabled mode: a frame with NO resolved human user is a
                # device/satellite token (user_id=None) — NOT a person with a
                # permission list. Deny: only TRUE single-user mode (auth
                # disabled) may actuate without HA_CONTROL. (A da_perms=None below
                # is otherwise reachable by such a token and would skip the gate.)
                if settings.auth_enabled and da_user_id is None:
                    await websocket.send_json({
                        "type": "device_action_result",
                        "entity_id": entity_id,
                        "success": False,
                        "message": "Keine Berechtigung zum Steuern von Geräten.",
                    })
                    continue
                # HA_CONTROL gate. da_perms is None ONLY in auth-disabled
                # single-user mode now (parity with the agent's unrestricted
                # actuation there); when a permission list exists, HA_CONTROL is
                # required — fail-closed.
                try:
                    from models.permissions import Permission, has_permission
                    da_perms = None
                    if da_user_id is not None:
                        from sqlalchemy import select as _select
                        from sqlalchemy.orm import selectinload as _sel

                        from models.database import User as _User
                        async with AsyncSessionLocal() as _db:
                            _u = (await _db.execute(
                                _select(_User).options(_sel(_User.role)).where(_User.id == int(da_user_id))
                            )).scalar_one_or_none()
                            # Gone or disabled: no permissions, not "no
                            # permission model" (None passes the gate below).
                            da_perms = _u.get_permissions() if _u and _u.is_active else []
                    if da_perms is None and settings.auth_enabled:
                        da_perms = []  # auth on and nobody behind the frame
                    if da_perms is not None and not has_permission(da_perms, Permission.HA_CONTROL):
                        await websocket.send_json({
                            "type": "device_action_result",
                            "entity_id": entity_id,
                            "success": False,
                            "message": "Keine Berechtigung zum Steuern von Geräten.",
                        })
                        continue

                    from services.action_executor import ActionExecutor
                    _mcp = getattr(app.state, "mcp_manager", None)
                    _params: dict = {"entity_id": entity_id, "action": action}
                    if da_value is not None:
                        _params["value"] = da_value
                    _res = await ActionExecutor(mcp_manager=_mcp).execute(
                        {
                            "intent": "internal.device_action",
                            "parameters": _params,
                            "confidence": 1.0,
                        },
                        user_id=da_user_id,
                    )
                    _rdata = _res.get("data") or {}
                    _frame: dict = {
                        "type": "device_action_result",
                        "entity_id": entity_id,
                        "success": bool(_res.get("success")),
                        "state": _rdata.get("state"),
                        "message": _res.get("message", ""),
                    }
                    # Echo the resolved continuous value so the slider/stepper reconciles.
                    if "brightness" in _rdata:
                        _frame["brightness"] = _rdata["brightness"]
                    if "targetTemp" in _rdata:
                        _frame["targetTemp"] = _rdata["targetTemp"]
                    await websocket.send_json(_frame)
                except Exception as e:
                    logger.warning(f"⚠️ device_action failed: {error_text_without_content(e)}")
                    await websocket.send_json({
                        "type": "device_action_result",
                        "entity_id": entity_id, "success": False,
                        "message": "Aktion fehlgeschlagen.",
                    })
                continue

            # Validate message
            try:
                msg = WSChatMessage(**data)
                message_type = msg.type
                content = msg.content
                # Answer in the language the user wrote in (parity with the
                # Teams path). Falls back to ollama.default_lang when unclear,
                # so German-default deployments are unchanged for German input.
                turn_lang = detect_message_language(content, ollama.default_lang)
                msg_session_id = msg.session_id
                use_rag = msg.use_rag
                knowledge_base_id = msg.knowledge_base_id
                attachment_ids = msg.attachment_ids or []
                msg_speaker_embedding = msg.speaker_embedding
                msg_request_id = msg.request_id
                # Chat branching (Phase 1): a fork is only honored when the flag
                # is on; otherwise the inbound id is ignored and the turn appends
                # normally (CTE-always-on keeps the tree walkable regardless).
                fork_from_message_id = (
                    msg.fork_from_message_id
                    if settings.chat_branching_enabled
                    else None
                )
            except ValidationError as e:
                await send_ws_error(websocket, WSErrorCode.INVALID_MESSAGE, str(e))
                continue

            # Prefer the client-supplied request_id if present — lets the
            # frontend correlate its own outbound id to backend traces.
            # The fresh uuid set at loop-top stays if the client didn't
            # send one.
            if msg_request_id:
                request_id_var.set(msg_request_id[:8])

            # Turn-end trace (#1613): a browser voice turn carries content-free
            # `voice_turn` metadata. Fire-and-forget -- never delays or fails the
            # turn; flag off = returns at once, no task. No user id is passed.
            if msg.voice_turn is not None:
                schedule_browser_voice_turn(msg.voice_turn)

            # Phase B (B.4.a): a truthy embedding = came from the voice path
            # (voice-server /ws/voice → frontend → chat-WS); null/empty = text.
            # _resolve_wire_speaker marks the turn voice-originated and — only
            # when speaker_recognition_enabled — runs the same find-or-auto-enrol
            # policy the in-process Whisper path uses, so `speaker_info` reaches
            # the chat_context_established hook (Reva tenancy, ha_glue presence).
            # Best-effort: failures fall back to the authenticated user identity.
            speaker_info: dict | None = await _resolve_wire_speaker(
                msg_speaker_embedding, msg.speaker_audio_duration_s,
            )

            _log_user_id = auth_result.get("user_id") if isinstance(auth_result, dict) else None
            logger.info(f"📨 WebSocket message: {message_type} - {logged_content(content)} (RAG: {use_rag}, session: {msg_session_id}, user: {_log_user_id})")

            # Prompt injection check
            injection_result = detect_injection(content)
            if injection_result.blocked:
                logger.warning(
                    f"Blocked injection attempt from user_id={_log_user_id}: "
                    f"score={injection_result.score:.2f}, "
                    f"patterns={injection_result.matched_patterns}"
                )
                blocked_msg = (
                    "Ich kann diese Anfrage nicht verarbeiten."
                    if turn_lang == "de"
                    else "I cannot process this request."
                )
                await websocket.send_json({"type": "stream", "content": blocked_msg})
                await websocket.send_json({"type": "done"})
                continue

            # Kiosk core-activity: past all turn-level early-exits (validation /
            # injection block), this turn is committed to processing → the kiosk
            # core shows "processing" (cleared at the `done` frame + crash-safe in
            # the outer finally). Remaining `continue`s below are inner loops only.
            if not _chat_turn_marked:
                from api.websocket.kiosk_handler import note_chat_turn_active

                _chat_turn_marked = True
                await note_chat_turn_active(True)

            # Handle session_id for conversation persistence
            if msg_session_id:
                # 🛑 The history is NOT loaded only once per socket. It grows
                # afterwards through `add_to_history`, and an ASYNCHRONOUS
                # producer does not touch this list: the scanner completion
                # notice, the conversation handover and the Paperless
                # confirmation write straight to the database. The agent
                # therefore read a stale context.
                #
                # Measured on 2026-10-26: a scan failed on a paper jam, the
                # notice was in the database -- and to two further requests
                # the agent answered "the scan is already running in the
                # background, you will be notified" and NEVER called the tool.
                # Invented reassurance about a scan that was not running, in
                # the SAME tab.
                #
                # An indexed `max(id)` query per turn costs nothing against
                # an LLM round (`ix_messages_conversation_id`). `None`
                # means "no answer" and does NOT reload -- a missing
                # measurement must not force a reload cycle.
                #
                # No newest message at all may mean the conversation was
                # deleted elsewhere while this socket held it (#1485): then
                # the reload runs the boundary check below, which hands out a
                # fresh id instead of recreating the deleted conversation.
                _newest, _deleted = None, False
                if (session_state.history_loaded
                        and session_state.db_session_id == msg_session_id
                        and session_state.history_watermark is not None):
                    _newest, _deleted = await _probe_session_freshness(msg_session_id)

                # The rule lives in `shared.history_needs_reload` -- a pure
                # function, so it is testable instead of buried here.
                if history_needs_reload(
                    history_loaded=session_state.history_loaded,
                    known_session_id=session_state.db_session_id,
                    wanted_session_id=msg_session_id,
                    watermark=session_state.history_watermark,
                    newest_in_db=_newest,
                    session_deleted=_deleted,
                ):
                    if _newest is not None:
                        # 🛑 Braces, NOT `%s`: this module's logger is loguru,
                        # which only substitutes `{}`. With `%s` the arguments
                        # silently vanish -- the line printed literally
                        # "(database %s > known %s)", i.e. precisely without
                        # the two numbers needed to measure a reload cycle.
                        # Found live during the acceptance check for the
                        # 2026-10-26 deploy.
                        logger.info(
                            "📬 History stale (database {} > known {}) -- one "
                            "asynchronous producer wrote, reloading",
                            _newest, session_state.history_watermark)
                    _msg_auth_uid = auth_result.get("user_id") if isinstance(auth_result, dict) else None
                    # Same boundary decision as on the `register` frame, for the
                    # client that sends none: replace BEFORE the turn keys on it.
                    _replacement = await _replacement_session_for(
                        websocket, msg_session_id, _msg_auth_uid
                    )
                    if _replacement is not None:
                        msg_session_id = _replacement
                    # Another conversation: the live list belongs to the
                    # previous one. The load below only REPLACES it when it
                    # finds messages, so a fresh or replaced id would
                    # otherwise carry the old turns into the prompt.
                    session_state.bind_session(msg_session_id)
                    register_ws_connection(msg_session_id, websocket)
                    try:
                        # Cross-user IDOR guard: scope the history load to the
                        # authenticated (JWT) caller when auth is enabled. The
                        # established `user_id` is computed further down (and may be
                        # voice-promoted), but the security identity for the
                        # ownership boundary is the JWT one, available here.
                        _auth_user_id = (
                            auth_result.get("user_id")
                            if isinstance(auth_result, dict)
                            else None
                        )
                        async with AsyncSessionLocal() as db_session:
                            db_history = await ollama.load_conversation_context(
                                msg_session_id, db_session,
                                max_messages=settings.agent_conv_context_messages,
                                user_id=_auth_user_id,
                                enforce_ownership=settings.auth_enabled,
                            )
                            if db_history:
                                session_state.conversation_history = db_history
                                logger.info(f"📚 Conversation history loaded: {len(db_history)} messages for session {msg_session_id}")
                            session_state.history_loaded = True
                            # The mark applies to the state we have read
                            # JUST NOW -- even when the history came back empty
                            # (somebody else's session, nothing there).
                            from services.conversation_service import (
                                ConversationService as _CS,
                            )
                            session_state.history_watermark = await _CS(
                                db_session).latest_message_id(msg_session_id)
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to load conversation history: {error_text_without_content(e)}")

            # Retrieve user info and permissions
            user_id = auth_result.get("user_id") if isinstance(auth_result, dict) else None
            # Who ASKED (#1568): the authenticated socket user, taken before
            # any voice promotion below. It is recorded on the assistant message
            # and, under auth, keys the context variables, so a stored tool
            # result re-enters only this caller's prompt -- the history and the
            # vars are READ under the same JWT identity. Under auth-off the
            # variables keep the effective identity they always had. A device
            # account is nobody's asker (`prompt_asker`): a room panel stands
            # for every person who uses it.
            asker_user_id = None
            if user_id is not None:
                from services.conversation_service import prompt_asker

                async with AsyncSessionLocal() as _asker_db:
                    asker_user_id = await prompt_asker(_asker_db, user_id)

            # Voice-driven identity claim: when no JWT user is set
            # (AUTH_ENABLED=false household deployment) and the wire
            # embedding resolved to a Speaker with a linked User, use
            # that User.id as the request-scoped identity. Without
            # this, voice queries land with user_id=None and the
            # circles SQL filter degrades to public-tier-only —
            # meaning the household member can hear themselves
            # identified yet still can't access their own private
            # documents/memories. The biometric resolution is the
            # identity claim in this deployment model. Guest voices
            # (auto-enrolled Unbekannter Sprecher with no User link)
            # stay as user_id=None and the public-tier-only fallback
            # holds — full guest-identity support is option C in the
            # design (deferred PR).
            #
            # Confidence floor (reuses settings.voice_auth_min_confidence,
            # default 0.7 — same threshold the /api/auth/voice endpoint
            # uses to issue JWTs from voice biometrics). The internal
            # speaker_recognition_threshold (0.25) is sized for
            # display/logging purposes; for an identity claim that
            # grants access to private data, defense-in-depth at the
            # promotion site is appropriate.
            if (
                user_id is None
                and speaker_info
                and speaker_info.get("speaker_id")
                and speaker_info.get("speaker_confidence", 0.0) >= settings.voice_auth_min_confidence
            ):
                try:
                    voice_user_id = await _lookup_user_id_for_speaker(
                        speaker_info["speaker_id"]
                    )
                    if voice_user_id is not None:
                        user_id = voice_user_id
                        logger.info(
                            f"🎤 voice-driven identity: speaker "
                            f"{logged_content(speaker_info.get('speaker_name'))} "
                            f"(conf={speaker_info.get('speaker_confidence', 0):.2f}) "
                            f"→ user_id={user_id}"
                        )
                except Exception as e:
                    logger.warning(f"⚠️ speaker→user identity lookup failed: {error_text_without_content(e)}")
            elif (
                user_id is None
                and speaker_info
                and speaker_info.get("speaker_id")
            ):
                # Match found but below confidence floor — log so we can
                # see when legitimate users are being denied. No identity
                # promotion; falls through to public-tier behavior.
                logger.info(
                    f"🎤 voice match below identity threshold: "
                    f"speaker {logged_content(speaker_info.get('speaker_name'))} "
                    f"(conf={speaker_info.get('speaker_confidence', 0):.2f} < "
                    f"{settings.voice_auth_min_confidence}) — "
                    f"identity not elevated"
                )

            user_permissions = None
            user_personality_style = None
            user_personality_prompt = None
            if user_id is not None:
                try:
                    from sqlalchemy import select
                    from sqlalchemy.orm import selectinload

                    from models.database import User
                    async with AsyncSessionLocal() as db_session:
                        result = await db_session.execute(
                            select(User).options(selectinload(User.role)).where(User.id == int(user_id))
                        )
                        user_obj = result.scalar_one_or_none()
                        if user_obj:
                            user_permissions = user_obj.get_permissions()
                            user_personality_style = user_obj.personality_style
                            user_personality_prompt = user_obj.personality_prompt
                except Exception as e:
                    logger.warning(f"⚠️ Failed to load user permissions: {error_text_without_content(e)}")
                    # Fail closed: an authenticated turn whose permissions could
                    # not be loaded must NOT fall through to the None=allow-all
                    # path. Empty list = no permissions = deny. (#690, defense in
                    # depth alongside the auth-aware gate in mcp_client.)
                    if settings.auth_enabled:
                        user_permissions = []

            # Fire chat_context_established hook so domain-specific consumers
            # (e.g. ha_glue's BLE voice-presence registration) can react to
            # an authenticated user speaking from a known room. Platform
            # default: no handler → no-op. Exceptions in handlers are caught
            # by run_hooks and logged.
            if user_id and room_context and room_context.get("room_id"):
                from utils.hooks import run_hooks
                await run_hooks(
                    "chat_context_established",
                    user_id=int(user_id),
                    room_id=room_context["room_id"],
                    room_name=room_context.get("room_name"),
                    # Pre-existing bug surfaced by the B.4.a review: the
                    # outer scope has no `lang` symbol. The handler uses
                    # `ollama.default_lang` everywhere else (lines ~759,
                    # 763, 771). Without this fix every voice message
                    # from a room-aware client raises NameError, which
                    # the outer `except Exception` swallows by closing
                    # the WebSocket.
                    lang=turn_lang,
                    # B.4.a: pass through speaker resolution when this
                    # message came in via the streaming voice path.
                    # Hooks that don't care can ignore the kwarg.
                    speaker_info=speaker_info,
                )

            # === Media Transport Shortcut (pre-memory, pre-router) ===
            # Detect simple stop/pause/resume/next/previous BEFORE memory retrieval
            # and router LLM call.  Skips everything: memory, router, agent loop.
            agent_used = False
            full_response = ""
            intent = None
            action_result = None
            agent_steps_count = 0
            # Provenance sources (knowledge_search) for the chat source-chips UI.
            # Shared init so the persist/done block can reference it on every path
            # (the legacy non-agent path never touches agent_tool_results).
            agent_tool_results: list = []
            # The search results a direct RAG answer was generated from
            # (`_stream_rag_response`), for the source chips. Read only under
            # CHAT_DOCUMENT_LINKS_ENABLED.
            turn_rag_results: list = []
            # Context variables the agent extracted from this turn's tool
            # results (#1447): filled by agent.run / run_orchestrated through
            # `context_vars_out`, persisted after the turn was saved.
            turn_context_vars: dict = {}
            # EVERY tool_result step of the turn as (tool, success) — including
            # the failures, which carry no data and therefore never land in
            # agent_tool_results. This is what makes action_success able to say
            # False on the agent path at all (#1367).
            agent_tool_outcomes: list = []
            agent_aborted_tools: set = set()
            # Validated chat artifacts (Lane A typed table/list/keyvalue/chart)
            # produced by the hook / sub-intent / orchestration card path this
            # turn. Emitted as `artifact` WS frames and persisted into
            # message_metadata["artifacts"] (array, keyed by id). Gated on
            # settings.artifacts_typed_enabled. See services/artifact_service.py.
            turn_artifacts: list[dict] = []

            async def _emit_turn_artifacts(raw_artifacts: object) -> None:
                """Validate (caps/kind), emit `artifact` frames, accumulate for persist.

                Called from each producer path (sub-intent / orchestration /
                build_assistant_card hook). No-op when the Lane A flag is off so
                the feature ships dark. Validation drops rejects (logged); the
                client zod validator owns shape (a shape it can't render → its
                escaped-text fallback). Each accepted artifact is emitted on its
                own frame and queued into ``turn_artifacts`` for persistence.
                """
                if not settings.artifacts_typed_enabled:
                    return
                from services.artifact_service import (
                    build_artifact_frame,
                    validate_artifacts,
                )
                for art in validate_artifacts(raw_artifacts):
                    turn_artifacts.append(art)  # noqa: B023 -- lives only within this turn, see 1427/2404
                    await websocket.send_json(build_artifact_frame(art))

            media_shortcut_handled = False
            paperless_confirm_handled = False
            pending_confirm_token = None

            if settings.agent_enabled:
                transport = _detect_media_transport(content)
                if transport:
                    action_name, explicit_room = transport
                    room = (
                        explicit_room
                        or (room_context.get("room_name") if room_context else None)
                        or session_state.last_media_room
                    )
                    if room:
                        # Media transport is an ha_glue tool (HA / DLNA).
                        # Dispatch via `execute_tool` hook so platform-only
                        # deploys without ha_glue get a clean "not available"
                        # result instead of an import error.
                        from utils.hooks import run_hooks
                        hook_results = await run_hooks(
                            "execute_tool",
                            intent="internal.media_control",
                            parameters={"action": action_name, "room_name": room},
                            user_permissions=user_permissions,
                            user_id=user_id,
                        )
                        result = hook_results[0] if hook_results else {
                            "success": False,
                            "message": "Media control not available on this deploy",
                            "action_taken": False,
                        }
                        intent = {
                            "intent": "internal.media_control",
                            "parameters": {"action": action_name, "room_name": room},
                            "confidence": 1.0,
                        }
                        action_result = result
                        await websocket.send_json({"type": "action", "intent": intent, "result": result})
                        full_response = result.get("message", "")
                        await websocket.send_json({"type": "stream", "content": full_response})
                        logger.info(f"⚡ Media transport shortcut: {action_name} in {room}")
                        session_state.last_media_room = room
                        media_shortcut_handled = True

            # === Paperless confirm handoff (pre-memory, pre-router) ===
            # A fresh pending Paperless confirm + a confirm-like reply → commit
            # deterministically. The router/agent can't be relied on to
            # rediscover the 2-step protocol (it doesn't know a confirm is
            # pending). Non-confirm-like messages fall through to the agent,
            # which then sees the [PENDING_PAPERLESS_CONFIRM] directive below.
            if not media_shortcut_handled and message_type == "text" and content and msg_session_id:
                pending_confirm_token = await _pending_paperless_confirm(
                    msg_session_id, asker_user_id if settings.auth_enabled else user_id,
                )
                if pending_confirm_token and _looks_like_confirm_reply(content):
                    try:
                        from services.action_executor import ActionExecutor
                        _mcp = getattr(app.state, "mcp_manager", None)
                        _executor = ActionExecutor(mcp_manager=_mcp, session_id=msg_session_id)
                        intent = {
                            "intent": "internal.paperless_commit_upload",
                            "parameters": {"confirm_token": pending_confirm_token},
                            "confidence": 1.0,
                        }
                        action_result = await _executor.execute(
                            {
                                "intent": "internal.paperless_commit_upload",
                                "parameters": {
                                    "confirm_token": pending_confirm_token,
                                    "user_response_text": content,
                                },
                                "confidence": 1.0,
                            },
                            user_id=user_id,
                        )
                        full_response = action_result.get("message", "") or ""
                        await websocket.send_json(
                            {"type": "action", "intent": intent, "result": action_result}
                        )
                        if full_response:
                            await websocket.send_json({"type": "stream", "content": full_response})
                        paperless_confirm_handled = True
                        logger.info(
                            f"📎 Paperless confirm handoff → commit token "
                            f"{pending_confirm_token[:8]} (session {msg_session_id})"
                        )
                    except Exception as e:
                        logger.warning(f"⚠️ Paperless confirm handoff failed: {error_text_without_content(e)}")

            # Retrieve memory + document context (skipped for transport shortcuts)
            memory_context = ""
            document_context = ""
            if not media_shortcut_handled and not paperless_confirm_handled:
                memory_context = await _retrieve_memory_context(
                    content, user_id=user_id, lang=turn_lang
                )
                if attachment_ids:
                    document_context = await _fetch_document_context(
                        attachment_ids, lang=turn_lang, session_id=msg_session_id,
                    )
                # LLM fallback: a pending confirm exists but the reply didn't look
                # like ja/nein/field-choices. Tell the agent so it can still route
                # to internal.paperless_commit_upload instead of guessing.
                if pending_confirm_token and not paperless_confirm_handled:
                    document_context += (
                        "\n\n[PENDING_PAPERLESS_CONFIRM] Es liegt eine offene "
                        "Paperless-Bestätigung vor (confirm_token="
                        f"{pending_confirm_token}). Die aktuelle Nutzernachricht ist "
                        "wahrscheinlich die Antwort darauf — rufe "
                        "internal.paperless_commit_upload mit diesem confirm_token und "
                        "user_response_text=<Nachricht> auf; erfinde keine andere Aktion."
                    )

            # Build personality context for agent prompts
            personality_context = ""
            if user_personality_style:
                from services.ollama_service import _build_personality_context
                personality_context = _build_personality_context(
                    user_personality_style, user_personality_prompt, turn_lang
                )

            # Current date/time for EVERY reply path of this turn (agent, plain
            # conversation, RAG), built fresh per turn, never cached on the
            # session. build_time_context wraps everything in try/except and
            # returns "" on any error, so this can never break the turn.
            from services.daypart_service import build_time_context
            time_context = build_time_context(lang=turn_lang)

            # Get router from app state (initialized at startup if agent_enabled)
            agent_router = getattr(app.state, 'agent_router', None)

            # Resolved agent role for this turn — surfaced to the client (role badge)
            # + persisted. Only assigned on the router path below; init None so the
            # shortcut paths (which skip classification) don't NameError when the
            # shared persistence/done blocks reference it.
            role = None

            if not media_shortcut_handled and not paperless_confirm_handled and settings.agent_enabled and agent_router:
                # === Unified Router Path ===
                # Every message goes through router → specialized agent
                from services.action_executor import ActionExecutor
                from services.agent_service import AgentService, step_to_ws_message
                from services.agent_tools import AgentToolRegistry

                mcp_manager = getattr(app.state, 'mcp_manager', None)

                # Load conversation context vars BEFORE routing (needed for continuity scoring)
                _context_vars_text = ""
                _summary_text = ""
                _ctx_vars = {}
                if msg_session_id:
                    try:
                        from services.conversation_service import ConversationService
                        async with AsyncSessionLocal() as _cv_db:
                            _cv_svc = ConversationService(_cv_db)
                            # Same identity and rule as the history load above:
                            # the JWT caller, and only within its reach. Under
                            # auth-on the session boundary lets a caller without
                            # identity keep any session id; reach then gives it
                            # nothing (#1447 review).
                            _read_uid = (
                                auth_result.get("user_id")
                                if isinstance(auth_result, dict) else None
                            )
                            _ctx_vars = await _cv_svc.load_context_vars(
                                msg_session_id, user_id=_read_uid,
                                enforce_ownership=settings.auth_enabled,
                            ) or {}
                            from services.context_extractor import render_context_vars_text
                            _context_vars_text = render_context_vars_text(_ctx_vars)
                            _summary_text = await _cv_svc.load_summary(
                                msg_session_id, user_id=_read_uid,
                                enforce_ownership=settings.auth_enabled,
                            ) or ""
                    except Exception as _e:
                        logger.warning(f"Failed to load context vars/summary: {error_text_without_content(_e)}")

                # Entity ID recognition (pre-routing)
                _resolved = None
                try:
                    from services.reference_resolver import _compiled, resolve_references
                    if _compiled:
                        _resolved = resolve_references(content)
                except Exception as _e:
                    logger.debug(f"Entity resolution skipped: {error_text_without_content(_e)}")

                # Effective role hint: an explicit palette role_hint wins; else a
                # "Korrigieren & neu beantworten" regenerate maps its corrected
                # intent to the owning role (None = fall through to normal routing).
                _role_hint = getattr(msg, "role_hint", None)
                # 🛑 Read outside the `if`: the correction does not only steer
                # the role, it also has to reach the tool PRESELECT. Until
                # 2026-10-26 only the role was derived and the tool name thrown
                # away -- and in every reported miss the role was already the
                # right one, so the correction had no effect.
                _corrected = getattr(msg, "corrected_intent", None)
                if not _role_hint:
                    if _corrected:
                        _role_hint = agent_router.role_for_intent(_corrected)
                        # !r so an injected newline in the client string can't forge log lines.
                        if _role_hint:
                            logger.info(f"Regenerate: corrected intent {_corrected!r} → role '{_role_hint}'")
                        else:
                            logger.debug(f"Regenerate: corrected intent {_corrected!r} mapped to no role; normal routing")

                # Context-aware classification (entity → continuity → semantic → LLM)
                role = await agent_router.classify_with_context(
                    content, _resolved, ollama,
                    conversation_history=session_state.conversation_history if session_state.conversation_history else None,
                    context_vars=_ctx_vars,
                    lang=turn_lang,
                    role_hint=_role_hint,
                )
                logger.info(f"🎯 Router: {logged_content(content)} → {role.name}")

                # Save active domain for continuity scoring on next message
                if msg_session_id and role.name not in ("conversation", "general"):
                    try:
                        async with AsyncSessionLocal() as _ad_db:
                            from services.conversation_service import ConversationService
                            await ConversationService(_ad_db).save_context_vars(
                                msg_session_id, {"_active_domain": role.name},
                                user_id=asker_user_id if settings.auth_enabled else user_id,
                                enforce_ownership=settings.auth_enabled,
                            )
                    except Exception:
                        pass  # Non-critical

                # Fire post_routing hook (async, fire-and-forget) for trace persistence
                # NOTE: do NOT `import asyncio` here. asyncio is imported at module
                # scope (top of file); a function-local import inside this branch
                # makes `asyncio` a LOCAL for the whole websocket_endpoint, so any
                # asyncio.* use on a path that skips this branch raises
                # UnboundLocalError (prod WebSocket crash, chat_handler:~1980).
                from utils.hooks import run_hooks
                _pr_task = asyncio.create_task(run_hooks(
                    "post_routing",
                    message=content,
                    domain=role.name,
                    session_id=msg_session_id,
                    user_id=user_id,
                    entity_matches=[{"id": m.id, "domain": m.domain, "type": m.entity_type} for m in (_resolved.entity_matches if _resolved else [])],
                    layer=role.route_layer,
                    confidence=role.route_confidence,
                    sub_intent=role.sub_intent,
                ))
                _background_tasks.add(_pr_task)
                _pr_task.add_done_callback(_background_tasks.discard)

                # Let plugins modify conversation history before the agent sees it.
                # ``user_id`` is included so plugins can resolve the
                # authenticated user before any Conversation row exists
                # for this session — needed for cross-channel handoff,
                # which has to look up the user's OTHER conversations
                # on the very first turn.
                from utils.hooks import run_hooks
                hook_results = await run_hooks(
                    "pre_agent_context",
                    history=session_state.conversation_history or [],
                    session_id=msg_session_id or "",
                    lang=turn_lang,
                    user_id=user_id,
                )
                if hook_results:
                    session_state.conversation_history = hook_results[0]

                # === Sub-intent dispatch (plugin-owned deliverables) =============
                # When the AgentRouter classifies a ``sub_intent`` with an
                # explicit handler dispatch config, give plugins a chance
                # to fully handle the turn before the orchestrator /
                # single-role agent runs. This mirrors the Teams transport's
                # _DISPATCH_HANDLERS table but works via the hook system so
                # plugins don't need to monkey-patch the transport.
                sub_intent_handled = False
                if (
                    role and role.sub_intent
                    and role.sub_intent_definitions
                ):
                    si_config = role.sub_intent_definitions.get(role.sub_intent) or {}
                    dispatch = si_config.get("dispatch") if isinstance(si_config, dict) else None
                    if isinstance(dispatch, dict) and dispatch.get("type") == "handler":
                        # Resolve the authenticated user's username once —
                        # sub-intent handlers that need to query per-user
                        # data (my_dashboard fetches the caller's releases
                        # from Digital.ai Release by username) would
                        # otherwise receive ``None`` and silently return
                        # empty results.
                        dispatch_user_name: str | None = None
                        if user_id is not None:
                            try:
                                # NOTE: do NOT reimport AsyncSessionLocal
                                # here — a local import inside this
                                # function scope shadows the
                                # module-level binding (line 20) for
                                # the rest of the function, causing
                                # UnboundLocalError in later blocks
                                # (e.g. the save_message path below).
                                from services.auth_service import get_user_by_id
                                async with AsyncSessionLocal() as _db:
                                    _user = await get_user_by_id(_db, user_id)
                                    if _user is not None:
                                        dispatch_user_name = _user.username
                            except Exception as _e:
                                logger.debug(
                                    f"Sub-intent dispatch: username lookup "
                                    f"for user_id={user_id} failed: {error_text_without_content(_e)}"
                                )
                        si_results = await run_hooks(
                            "dispatch_sub_intent",
                            role=role.name,
                            sub_intent=role.sub_intent,
                            handler_name=dispatch.get("handler", ""),
                            message=content,
                            lang=turn_lang,
                            session_id=msg_session_id,
                            user_id=user_id,
                            user_name=dispatch_user_name,
                            conversation_id=msg_session_id,
                            mcp_manager=mcp_manager,
                            ctx_vars=_ctx_vars,
                        )
                        # First plugin that returns a non-None dict wins
                        si_result = next(
                            (r for r in (si_results or []) if isinstance(r, dict)),
                            None,
                        )
                        if si_result and si_result.get("handled"):
                            agent_used = True
                            sub_intent_handled = True
                            full_response = si_result.get("answer", "") or ""
                            card = si_result.get("card")
                            replace_text = si_result.get("replace_text")
                            intent = {
                                "intent": f"sub_intent.{role.sub_intent}",
                                "confidence": 1.0,
                                "parameters": {},
                            }

                            # Stream the final answer + card so the web
                            # chat renders the assistant bubble with the
                            # adaptive card attached. The shared
                            # persistence block below emits the ``done``
                            # marker with ``intent`` / ``agent_steps``
                            # metadata — do NOT emit a separate done
                            # here, it would double-fire and clients that
                            # stop listening after the first done would
                            # miss the payload metadata.
                            if full_response:
                                await websocket.send_json({
                                    "type": "stream",
                                    "content": full_response,
                                })
                            if card:
                                card_msg: dict = {"type": "card", "card": card}
                                if replace_text:
                                    # Frontend overwrites the streamed
                                    # bubble's content with this lede so
                                    # the prose doesn't duplicate the
                                    # card's contents.
                                    card_msg["replace_text"] = replace_text
                                await websocket.send_json(card_msg)
                            # Typed artifacts (Lane A) — a sub-intent handler may
                            # return an `artifacts` list alongside/instead of a card.
                            await _emit_turn_artifacts(si_result.get("artifacts"))
                            logger.info(
                                f"Sub-intent '{role.name}/{role.sub_intent}' "
                                f"handled by plugin (answer_chars={len(full_response)}, "
                                f"card={'yes' if card else 'no'})"
                            )

                # === Cross-MCP Orchestrator (opt-in via agent_orchestrator_enabled) ===
                # Detect multi-domain queries before falling through to single-role
                # dispatch. When detected, sub-agents fan out in parallel and a
                # synthesizer composes the combined answer. Plugins can build an
                # Adaptive Card via the post_orchestration hook — the resulting
                # `card` step lands on the WebSocket as `{"type": "card", ...}`.
                orchestrated = False
                if (
                    not sub_intent_handled
                    and settings.agent_orchestrator_enabled
                    and mcp_manager is not None
                ):
                    from utils.hooks import run_hooks

                    sub_queries: list[dict] | None = None

                    # Step 1 — ask plugins for a pre-computed plan.
                    # Fires UNCONDITIONALLY so a plugin can opt vague
                    # queries into orchestration. None ⇒ defer; non-empty
                    # list[dict] ⇒ use this plan, skip the planner.
                    hook_results = await run_hooks(
                        "pre_orchestration",
                        plan=None,
                        message=content,
                        role=role,
                        lang=turn_lang,
                        user_id=user_id,
                        session_id=msg_session_id,
                    )
                    for hr in hook_results:
                        # A plugin may fully own a cross-domain turn
                        # DETERMINISTICALLY (a fixed-shape deliverable — e.g. a
                        # portfolio status report the LLM planner + ReAct
                        # sub-agents render unreliably) by returning a
                        # ``{"handled": True, "answer", "card", "replace_text"}``
                        # dict instead of a sub-query plan. Short-circuit the
                        # planner + orchestration entirely — same effect as a
                        # sub-intent dispatch, but reachable even when the router
                        # classified a plain role (no sub_intent) for the turn.
                        if isinstance(hr, dict) and hr.get("handled"):
                            agent_used = True
                            sub_intent_handled = True
                            full_response = hr.get("answer", "") or ""
                            card = hr.get("card")
                            replace_text = hr.get("replace_text")
                            intent = {
                                "intent": "plugin.pre_orchestration",
                                "confidence": 1.0,
                                "parameters": {},
                            }
                            # Emit the assistant bubble + card NOW (mirrors the
                            # sub-intent dispatch block). The shared persistence
                            # block below only emits the ``done`` marker — without
                            # these frames the deterministic answer/card is built
                            # but never reaches the browser.
                            if full_response:
                                await websocket.send_json({
                                    "type": "stream",
                                    "content": full_response,
                                })
                            if card:
                                _pre_card_msg: dict = {"type": "card", "card": card}
                                if replace_text:
                                    _pre_card_msg["replace_text"] = replace_text
                                await websocket.send_json(_pre_card_msg)
                            await _emit_turn_artifacts(hr.get("artifacts"))
                            logger.info(
                                "🎼 pre_orchestration: plugin handled the turn "
                                "deterministically — skipping planner + orchestration"
                            )
                            break
                        if not (isinstance(hr, list) and hr):
                            continue
                        # Validate per-element shape — plugin plans are
                        # untrusted input. Drop entries missing role/query
                        # or referencing unknown roles; warn on any drop.
                        validated = [
                            sq for sq in hr
                            if isinstance(sq, dict)
                            and isinstance(sq.get("role"), str)
                            and isinstance(sq.get("query"), str)
                            and sq["role"] in agent_router.roles
                        ]
                        if len(validated) != len(hr):
                            logger.warning(
                                f"pre_orchestration plan: {len(hr)} entries, "
                                f"{len(validated)} valid — discarded malformed entries"
                            )
                        if not validated:
                            continue
                        if len(validated) < 2:
                            logger.info(
                                f"🎼 pre_orchestration plan has only "
                                f"{len(validated)} entry — orchestrator requires "
                                f"≥2 sub-queries; falling through to single-role"
                            )
                            continue
                        sub_queries = validated
                        logger.info(
                            f"🎼 pre_orchestration plan accepted: "
                            f"{len(validated)} sub-queries → "
                            f"{[sq['role'] for sq in validated]}"
                        )
                        break

                    # Step 2 — if no plan, run the LLM planner. Skip the
                    # ~3-10s planner round-trip for chitchat roles.
                    #
                    # Also skip it when the router took a high-confidence entity-id
                    # route (Layer 1, conf 0.9): a specific named entity matched and
                    # ALL matches were in ONE domain (reference_resolver only sets
                    # inferred_domain for single-domain entity sets), so the query is
                    # about that entity. Letting the speculative multi-domain planner
                    # override it over-fans single-entity lookups — e.g. "Zeige mir
                    # REVA-1" fanned to release+jira, where the release sub-agent then
                    # hallucinated a "Release REVA-1" and bled a stale current_release_id.
                    # Genuine cross-domain queries either match entities in multiple
                    # domains (inferred_domain stays None → not gated) or route to a
                    # non-entity layer / "general" (→ not gated); and release↔jira
                    # bridging is still covered by the single agent's own bridge tools
                    # (find_jira_issues_for_release / find_release_for_jira_issue).
                    _entity_id_routed = bool(
                        _resolved
                        and getattr(_resolved, "entity_matches", None)
                        and getattr(_resolved, "inferred_domain", None) == role.name
                    )
                    if _entity_id_routed:
                        logger.info(
                            f"🎼 Orchestrator: skipping planner — entity-id route to "
                            f"'{role.name}' (conf 0.9) is authoritative for a single-entity query"
                        )
                    orchestrator = None
                    if (
                        sub_queries is None
                        and not sub_intent_handled
                        and role.name not in ("conversation", "knowledge")
                        and not _entity_id_routed
                    ):
                        from services.orchestrator import QueryOrchestrator
                        orchestrator = QueryOrchestrator(agent_router, mcp_manager)
                        try:
                            sub_queries = await orchestrator.detect_multi_domain(
                                content, ollama, lang=turn_lang,
                            )
                        except Exception as _orch_err:
                            logger.warning(f"Orchestrator detection failed, falling back to single-role: {error_text_without_content(_orch_err)}")
                            sub_queries = None

                    if sub_queries and len(sub_queries) >= 2:
                        if orchestrator is None:
                            from services.orchestrator import QueryOrchestrator
                            orchestrator = QueryOrchestrator(agent_router, mcp_manager)
                        agent_used = True
                        orchestrated = True
                        logger.info(f"🎼 Orchestrator: {len(sub_queries)} sub-queries → {[sq.get('role') for sq in sub_queries]}")
                        executor = ActionExecutor(mcp_manager=mcp_manager, session_id=msg_session_id)
                        agent_tool_results = []
                        agent_tool_outcomes = []
                        agent_aborted_tools = set()
                        # Buffer final_answer AND card steps so check_output
                        # can redact before send AND the card arrives after
                        # the assistant message bubble it should attach to.
                        # Tool steps still stream live for in-progress UX.
                        deferred_final_answer: str | None = None
                        deferred_card: dict | None = None
                        deferred_replace_text: str | None = None
                        deferred_paperless_confirm: dict | None = None
                        # Typed artifacts (Lane A) carried on the `card` step's
                        # data — deferred like the card so they land after the
                        # synthesis text bubble they attach to.
                        deferred_artifacts: object = None

                        async def _typing_callback() -> None:
                            await websocket.send_json({"type": "typing"})

                        async for step in orchestrator.run_orchestrated(
                            sub_queries=sub_queries,
                            message=content,
                            ollama=ollama,
                            executor=executor,
                            lang=turn_lang,
                            typing_callback=_typing_callback,
                            conversation_history=session_state.conversation_history if session_state.conversation_history else None,
                            room_context=room_context,
                            memory_context=memory_context,
                            document_context=document_context,
                            personality_context=personality_context,
                            time_context=time_context,
                            user_permissions=user_permissions,
                            user_id=user_id,
                            context_vars_text=_context_vars_text,
                            summary_text=_summary_text,
                            # 🛑 Here too: the orchestrator is NOT suppressed by a
                            # correction (the gates at :2030 only check
                            # sub_queries/role/entity). Without this line the
                            # correction falls away one layer deeper on every
                            # multi-domain request -- precisely the silent
                            # ineffectiveness this branch exists to end.
                            # `agent_kwargs` is spread into
                            # `agent.run(**agent_kwargs)`.
                            corrected_intent=_corrected,
                            context_vars_out=turn_context_vars,
                        ):
                            if step.step_type == "final_answer":
                                deferred_final_answer = step.content
                            elif step.step_type == "card":
                                # Hold the card until the assistant text
                                # is on the wire — frontend attaches the
                                # card to the latest assistant message.
                                deferred_card = (step.data or {}).get("card")
                                # post_orchestration may also supply a
                                # 1-line lede via ``replace_text`` to
                                # collapse the streamed synthesis bubble.
                                deferred_replace_text = (step.data or {}).get("replace_text")
                                # …and typed artifacts alongside the card.
                                deferred_artifacts = (step.data or {}).get("artifacts")
                            elif step.step_type == "paperless_confirm":
                                # Same deferral as `card` — the interactive
                                # confirm card attaches to the latest assistant
                                # bubble, so hold it until the synthesis text
                                # is on the wire.
                                deferred_paperless_confirm = step.data
                            else:
                                await websocket.send_json(step_to_ws_message(step))
                            _note_agent_step(
                                step, agent_tool_outcomes, agent_aborted_tools, agent_tool_results)
                            if step.step_type in ("tool_call", "tool_result"):
                                agent_steps_count += 1

                        # check_output: fail-closed gate. If any handler
                        # crashes, refuse to send unredacted text. The
                        # GDPR/output-guard contract requires that a
                        # broken redactor cannot leak data — silently
                        # falling through with the original synthesis
                        # would defeat the gate.
                        full_response = deferred_final_answer or ""
                        if full_response:
                            from services.output_gate import apply_check_output_gate
                            full_response = await apply_check_output_gate(
                                full_response,
                                role_name=role.name if role else None,
                                user_id=user_id,
                                lang=turn_lang,
                            )

                            # Send the (possibly redacted/replaced) final
                            # answer first, then the card. type: "stream"
                            # mirrors step_to_ws_message's final_answer
                            # shape — frontend treats the whole content
                            # as one chunk.
                            await websocket.send_json({
                                "type": "stream",
                                "content": full_response,
                            })

                        if deferred_card:
                            card_msg: dict = {"type": "card", "card": deferred_card}
                            if deferred_replace_text:
                                card_msg["replace_text"] = deferred_replace_text
                            await websocket.send_json(card_msg)

                        await _emit_turn_artifacts(deferred_artifacts)
                        # Gen-UI: also emit widgets a sub-agent rendered via a
                        # render/weather tool during orchestration.
                        await _emit_turn_artifacts(_collect_tool_artifacts(agent_tool_results))

                        if deferred_paperless_confirm:
                            from services.agent_service import AgentStep
                            await websocket.send_json(step_to_ws_message(
                                AgentStep(
                                    step_number=0,
                                    step_type="paperless_confirm",
                                    data=deferred_paperless_confirm,
                                )
                            ))

                        _failed = _failed_agent_actions(agent_tool_outcomes, agent_aborted_tools)
                        if agent_tool_results or _failed:
                            action_result = _build_agent_action_result(
                                agent_tool_results, _failed
                            )
                        if _failed:
                            logger.warning(
                                f"🤖 Orchestrator turn with a failed action: {_failed}"
                            )
                        if not intent:
                            intent = {"intent": "agent.orchestrated", "confidence": 1.0, "parameters": {}}

                        logger.info(f"🎼 Orchestrator finished: {agent_steps_count} steps across {len(sub_queries)} sub-agents")

                if sub_intent_handled:
                    pass  # Sub-intent plugin fully handled the turn
                elif orchestrated:
                    pass  # Orchestrator handled the request — skip single-role dispatch
                elif role.name == "conversation":
                    # Direct LLM response — no tools, no agent loop
                    intent = {"intent": "general.conversation", "parameters": {}, "confidence": 1.0}

                    if use_rag and settings.rag_enabled:
                        # RAG-enhanced conversation
                        full_response = await _stream_rag_response(
                            content, knowledge_base_id, ollama, session_state, websocket,
                            memory_context=memory_context,
                            document_context=document_context,
                            personality_style=user_personality_style,
                            personality_prompt=user_personality_prompt,
                            user_id=user_id,
                            time_context=time_context,
                            role_name=role.name if role else None,
                            lang=turn_lang,
                            rag_results_out=turn_rag_results,
                        )
                    else:
                        from services.output_gate import stream_or_gate
                        full_response += await stream_or_gate(
                            ollama.chat_stream(content, history=session_state.conversation_history, memory_context=memory_context, document_context=document_context, personality_style=user_personality_style, personality_prompt=user_personality_prompt, time_context=time_context),
                            websocket,
                            role_name=role.name if role else None,
                            user_id=user_id,
                            lang=turn_lang,
                        )

                elif role.name == "knowledge":
                    # RAG search → LLM response (dedicated knowledge base path)
                    intent = {"intent": "knowledge.ask", "parameters": {}, "confidence": 1.0}

                    full_response = await _stream_rag_response(
                        content, knowledge_base_id, ollama, session_state, websocket,
                        memory_context=memory_context,
                        document_context=document_context,
                        personality_style=user_personality_style,
                        personality_prompt=user_personality_prompt,
                        user_id=user_id,
                        time_context=time_context,
                        role_name=role.name if role else None,
                        lang=turn_lang,
                        rag_results_out=turn_rag_results,
                    )

                else:
                    # Specialized agent loop (smart_home, documents, media, research, workflow, general)
                    agent_used = True
                    tool_registry = await AgentToolRegistry.create(
                        mcp_manager=mcp_manager,
                        server_filter=role.mcp_servers,
                        federation=role.federation,
                        internal_filter=role.internal_tools,
                    )
                    # Per-request tool filtering seam (mirrors pre_sub_agent for
                    # the orchestrator path). Lets a plugin restrict the tool set
                    # using the classified role + sub_intent before the agent
                    # loop — e.g. deterministic sub-intent → tool-set filtering.
                    # run_hooks swallows handler errors, so a faulty filter just
                    # leaves the registry unfiltered.
                    from utils.hooks import run_hooks
                    await run_hooks(
                        "filter_agent_tools",
                        registry=tool_registry,
                        role=role,
                        message=content,
                    )
                    agent = AgentService(tool_registry, role=role)
                    executor = ActionExecutor(mcp_manager=mcp_manager, session_id=msg_session_id)

                    agent_tool_results = []
                    agent_tool_outcomes = []
                    agent_aborted_tools = set()

                    # F4c — federation progress relay. When the agent's
                    # tool call is a federated query, ProgressChunks
                    # reach this sink with peer identity already enriched.
                    # Forward straight to the chat WS so the user sees
                    # "asking Mom's brain…" live.
                    #
                    # Concurrency: the agent loop's `_exec_parallel` path
                    # (asyncio.gather) can fan out to N peers at once.
                    # Starlette's WebSocket does NOT serialize concurrent
                    # sends — two in-flight `send_json`s can interleave
                    # frame bytes at the ASGI transport. The lock
                    # serializes sink calls so fan-out is safe. In the
                    # serial case it's free.
                    #
                    # Sink errors are swallowed: a closed WebSocket must
                    # not abort a federated query mid-flight.
                    _fed_sink_lock = asyncio.Lock()

                    async def _federation_progress_sink(payload: dict) -> None:
                        async with _fed_sink_lock:  # noqa: B023 -- this turn's lock, see 2147/2183
                            try:
                                await websocket.send_json({
                                    "type": "agent_federation_progress",
                                    **payload,
                                })
                            except Exception as send_err:
                                logger.warning(
                                    f"agent_federation_progress send failed "
                                    f"(peer={str(payload.get('peer_pubkey', '?'))[:12]}…, "
                                    f"label={payload.get('label')}): {error_text_without_content(send_err)}"
                                )

                    async for step in agent.run(
                        message=content,
                        ollama=ollama,
                        lang=turn_lang,
                        executor=executor,
                        conversation_history=session_state.conversation_history if session_state.conversation_history else None,
                        room_context=room_context,
                        memory_context=memory_context,
                        document_context=document_context,
                        personality_context=personality_context,
                        time_context=time_context,
                        user_permissions=user_permissions,
                        user_id=user_id,
                        context_vars_text=_context_vars_text,
                        summary_text=_summary_text,
                        progress_sink=_federation_progress_sink,
                        session_id=msg_session_id,
                        corrected_intent=_corrected,
                        context_vars_out=turn_context_vars,
                    ):
                        if step.step_type == "final_answer" and step.content:
                            # check_output: the same fail-closed gate as the
                            # orchestrator branch above. This loop sent its
                            # answer ungated until #1269's own repro was
                            # measured again (2026-11-10): what is sent, what the
                            # message store keeps and what the later hooks see is
                            # the GATED text. (The agent's own trajectory capture
                            # keeps its internal steps -- a separate store.)
                            from services.output_gate import apply_check_output_gate
                            step = replace(step, content=await apply_check_output_gate(
                                step.content,
                                role_name=role.name if role else None,
                                user_id=user_id,
                                lang=turn_lang,
                            ))
                        if step.step_type == "final_answer":
                            full_response = step.content

                        ws_msg = step_to_ws_message(step)
                        await websocket.send_json(ws_msg)
                        _note_agent_step(
                            step, agent_tool_outcomes, agent_aborted_tools, agent_tool_results)
                        if step.step_type in ("tool_call", "tool_result"):
                            agent_steps_count += 1
                        # Track last media room from agent tool call parameters
                        if (role.name == "media"
                                and step.step_type == "tool_call"
                                and step.parameters):
                            _room = step.parameters.get("room_name") or step.parameters.get("renderer_name")
                            if _room:
                                session_state.last_media_room = _room

                    # Build action summary from agent tool results for conversation
                    # history — and let a tool that FAILED set the turn's outcome,
                    # so the stale-error marker can fire on the next turn (#1367).
                    _failed = _failed_agent_actions(agent_tool_outcomes, agent_aborted_tools)
                    if agent_tool_results or _failed:
                        action_result = _build_agent_action_result(
                            agent_tool_results, _failed
                        )
                    if _failed:
                        logger.warning(
                            f"🤖 Agent turn with a failed action: {_failed}"
                        )

                    # Gen-UI: emit any typed widgets the agent rendered via the
                    # render_table / render_list / weather_widget tools.
                    await _emit_turn_artifacts(_collect_tool_artifacts(agent_tool_results))

                    logger.info(f"🤖 Agent [{role.name}] finished: {agent_steps_count} steps")

                    # Set intent info so frontend can show correction button
                    if not intent:
                        intent = {"intent": f"agent.{role.name}", "confidence": 1.0, "parameters": {}}

            elif not media_shortcut_handled and not paperless_confirm_handled:
                # === Legacy Ranked Intent Path (agent_enabled=false or no router) ===
                logger.info("🔍 Extracting ranked intents...")
                ranked_intents = await ollama.extract_ranked_intents(
                    content,
                    room_context=room_context,
                    conversation_history=session_state.conversation_history if session_state.conversation_history else None,
                    user_id=user_id,
                )

                from services.action_executor import ActionExecutor
                mcp_mgr = getattr(app.state, 'mcp_manager', None)
                intent_used = None

                for intent_candidate in ranked_intents:
                    intent_name = intent_candidate.get("intent", "general.conversation")
                    logger.info(f"🎯 Trying intent: {intent_name} (confidence: {intent_candidate.get('confidence', 0):.2f})")

                    if intent_name == "general.unresolved":
                        logger.info("⏭️ Intent unresolved, skipping...")
                        continue

                    if intent_name == "general.conversation":
                        intent = intent_candidate
                        intent_used = intent_candidate
                        break

                    if not intent_registry.is_offered(intent_name):
                        logger.warning("🔒 Classified intent was not offered to the classifier — not executed")
                        continue

                    executor = ActionExecutor(mcp_manager=mcp_mgr, session_id=msg_session_id)
                    candidate_result = await executor.execute(
                        intent_candidate, user_permissions=user_permissions,
                        user_id=user_id,
                    )

                    if candidate_result.get("success") and not candidate_result.get("empty_result"):
                        intent = intent_candidate
                        action_result = candidate_result
                        intent_used = intent_candidate
                        logger.info(f"✅ Intent {intent_name} succeeded: {logged_content(candidate_result.get('message', ''))}")

                        session_state.update_action_context(intent, action_result)

                        # Sanitize credentials before sending to frontend
                        from services.mcp_client import _sanitize_credentials
                        sanitized_result = dict(action_result)
                        if isinstance(sanitized_result.get("message"), str):
                            sanitized_result["message"] = _sanitize_credentials(sanitized_result["message"])

                        await websocket.send_json({
                            "type": "action",
                            "intent": intent,
                            "result": sanitized_result
                        })
                        break

                    logger.info(f"⏭️ Intent {intent_name} returned no result, trying the next one...")

                if not intent_used:
                    logger.info("💬 All intents failed, falling back to conversation")
                    intent = {"intent": "general.conversation", "parameters": {}, "confidence": 1.0}
                    intent_used = intent

                # Generate response for legacy path
                if not agent_used:
                    if action_result and action_result.get("success"):
                        from services.mcp_client import _sanitize_credentials
                        result_info = _sanitize_credentials(action_result.get('message', ''))

                        if action_result.get('data'):
                            import json
                            data_str = json.dumps(action_result['data'], ensure_ascii=False, indent=2)
                            result_info = f"{result_info}\n\nDaten:\n{_sanitize_credentials(data_str)}"

                        enhanced_prompt = f"""Der Nutzer hat gefragt: "{content}"

Die Aktion wurde ausgeführt:
{result_info}

Gib eine kurze, natürliche Antwort basierend auf den Daten.
WICHTIG: Nutze die ECHTEN Daten aus dem Ergebnis! Gib NUR die Antwort, KEIN JSON!"""

                        from services.output_gate import stream_or_gate
                        full_response += await stream_or_gate(
                            ollama.chat_stream(enhanced_prompt, history=session_state.conversation_history, memory_context=memory_context, document_context=document_context, personality_style=user_personality_style, personality_prompt=user_personality_prompt, time_context=time_context),
                            websocket,
                            role_name=role.name if role else None,
                            user_id=user_id,
                            lang=turn_lang,
                        )

                    elif action_result and not action_result.get("success"):
                        from services.output_gate import apply_check_output_gate
                        full_response = await apply_check_output_gate(
                            f"Entschuldigung, das konnte ich nicht ausführen: {action_result.get('message')}",
                            role_name=role.name if role else None,
                            user_id=user_id,
                            lang=turn_lang,
                        )
                        await websocket.send_json({"type": "stream", "content": full_response})

                    else:
                        if use_rag and settings.rag_enabled:
                            full_response = await _stream_rag_response(
                                content, knowledge_base_id, ollama, session_state, websocket,
                                memory_context=memory_context,
                                document_context=document_context,
                                personality_style=user_personality_style,
                                personality_prompt=user_personality_prompt,
                                user_id=user_id,
                                time_context=time_context,
                                role_name=role.name if role else None,
                                lang=turn_lang,
                                rag_results_out=turn_rag_results,
                            )
                        else:
                            from services.output_gate import stream_or_gate
                            full_response += await stream_or_gate(
                                ollama.chat_stream(content, history=session_state.conversation_history, memory_context=memory_context, document_context=document_context, personality_style=user_personality_style, personality_prompt=user_personality_prompt, time_context=time_context),
                                websocket,
                                role_name=role.name if role else None,
                                user_id=user_id,
                                lang=turn_lang,
                            )

            # Update conversation history with this exchange (in-memory)
            # The tool data of this turn, for follow-up resolution. It stays in
            # the metadata, NOT in the history content: only the agent prompt
            # renders it (services/conversation_thread.py says why).
            action_summary = None
            if action_result and action_result.get("success") and action_result.get("data"):
                # Use agent's tool name if available (from _build_agent_action_result)
                summary_intent = intent
                if action_result.get("_agent_intent"):
                    summary_intent = {"intent": action_result["_agent_intent"]}
                if action_result.get("_agent_results"):
                    action_summary = _build_agent_results_summary(action_result["_agent_results"])
                else:
                    action_summary = _build_action_summary(summary_intent, action_result)

            # Output guard: check for system prompt leakage and role confusion
            if full_response:
                from services.output_guard import check_output
                guard_result = check_output(full_response)
                if not guard_result.safe:
                    logger.warning(
                        f"Output guard violation in chat response: "
                        f"{guard_result.violations}"
                    )

            # Build assistant metadata once and reuse for both in-memory history
            # and DB persistence. ``action_success`` lets the agent prompt builder
            # mark prior failed tool turns so they are not misread as current state.
            assistant_metadata = {
                "intent": intent.get("intent") if intent else None,
                "action_success": action_result.get("success") if action_result else None,
                # Resolved agent role — persisted so the role badge rehydrates on
                # history reload (unlike the live-only intentInfo). None on shortcut paths.
                "agent_role": role.name if role else None,
            }
            if action_summary:
                assistant_metadata[ACTION_SUMMARY_KEY] = action_summary
            # Which tools the turn called: the router reads it on the next turn
            # (conversation_thread.turn_header).
            _tools_used = tools_used(agent_tool_outcomes)
            if _tools_used:
                assistant_metadata[TOOLS_USED_KEY] = _tools_used
            # Every answer names its asker; the prompt gate reads it (#1568).
            record_asker(assistant_metadata, asker_user_id)
            # Provenance: which documents this answer drew on (circle-filtered at
            # retrieval). Persisted so chips rehydrate on history load; also sent
            # on the `done` frame below for the live turn. Empty → key omitted.
            agent_sources = await _turn_sources(
                agent_tool_results, turn_rag_results, user_id, user_permissions,
            )
            if agent_sources:
                assistant_metadata["sources"] = agent_sources

            # Kiosk "active subsystem" pulse: which subsystems this turn touched.
            # Persisted alongside agent_role (durable record + reconnect hydrate)
            # AND broadcast to the kiosk hub as a content-free turn_activity delta.
            from api.websocket.kiosk_data import (
                broadcast_turn_activity,
                extract_subsystems_used,
            )

            subsystems_used = extract_subsystems_used(agent_tool_results)
            if subsystems_used:
                assistant_metadata["subsystems_used"] = subsystems_used
            turn_role = role.name if role else None
            await broadcast_turn_activity(
                turn_role,
                subsystems_used,
                action_result.get("success") if action_result else None,
            )

            # Typed artifacts (Lane A) produced this turn by the sub-intent /
            # orchestration card path. Persisted as message_metadata["artifacts"]
            # (array keyed by id) so they rehydrate on history reload, mirroring
            # `sources`. Empty → key omitted. (Hook-path artifacts emit after this
            # block and are live-only — see the build_assistant_card site.)
            if turn_artifacts:
                from services.artifact_service import merge_artifacts_into_metadata
                merge_artifacts_into_metadata(assistant_metadata, turn_artifacts)

            session_state.add_to_history("user", content)
            if full_response:
                session_state.add_to_history(
                    "assistant", full_response, metadata=assistant_metadata
                )

            # Persist messages to DB if session_id is provided
            saved_user_message_id: int | None = None
            saved_assistant_message_id: int | None = None
            # Hoisted: the PermissionError handler below re-saves the turn into a
            # fresh conversation and needs this even if the failure happened on
            # the very first save.
            user_metadata: dict = {}
            if msg_session_id and full_response:
                try:
                    async with AsyncSessionLocal() as db_session:
                        # Chat branching (Phase 1): resolve the fork shape from the
                        # role of `fork_from_message_id` (only set when the flag is
                        # on). A fork_from pointing at a USER message = REGENERATE
                        # (re-run the same turn → new assistant sibling under that
                        # user message, NO new user message). A fork_from pointing
                        # at an assistant message OR the conversation root (NULL
                        # parent of the edited user msg) = EDIT-AND-RESUBMIT (new
                        # user message as a sibling under fork_from, then the
                        # assistant chains under it). Before generating we already
                        # have full_response; deactivate the abandoned branch's
                        # memories here so they stop being injected.
                        from sqlalchemy import select

                        from models.database import Conversation, Message
                        from services.conversation_service import ConversationService

                        regenerate_mode = False
                        assistant_parent_id: int | None = None
                        if fork_from_message_id is not None:
                            # SECURITY (IDOR): scope the fork-target lookup to the
                            # CALLER'S conversation. The client controls
                            # fork_from_message_id, so an unscoped lookup would let
                            # it name ANY message id in the DB — disclosing another
                            # user's message role and, worse, seeding a fork whose
                            # parent points into a foreign conversation. Joining on
                            # the session id (mirrors the _abandoned query below)
                            # makes a foreign/nonexistent target resolve to None →
                            # treated as "no fork": ignore the id and fall back to a
                            # normal appended turn.
                            _fork_msg = (
                                await db_session.execute(
                                    select(Message.role)
                                    .join(
                                        Conversation,
                                        Message.conversation_id == Conversation.id,
                                    )
                                    .where(
                                        Message.id == fork_from_message_id,
                                        Conversation.session_id == msg_session_id,
                                    )
                                )
                            ).scalar_one_or_none()
                            if _fork_msg is None:
                                # Foreign/nonexistent target → not a valid fork.
                                # Drop the id so the save path below appends a
                                # normal turn (regenerate_mode stays False).
                                logger.warning(
                                    "🌿 Fork target {} not in session {} — "
                                    "ignoring fork_from_message_id (normal turn)",
                                    fork_from_message_id, msg_session_id,
                                )
                                fork_from_message_id = None
                            else:
                                # Phase 2: the abandoned branch's memories are no
                                # longer deactivated one-way here. A single
                                # SYMMETRIC recompute runs AFTER the new turn is
                                # saved (so it keys on the new active leaf) — it
                                # deactivates the abandoned subtree AND reactivates
                                # whatever is back on-path, in one idempotent pass.
                                # See the recompute_memory_activation call below.
                                regenerate_mode = _fork_msg == "user"

                        # Save user message (user_metadata is hoisted above the
                        # try so the replacement path can reuse it)
                        if room_context:
                            user_metadata["room_context"] = room_context
                        if attachment_ids:
                            user_metadata["attachment_ids"] = attachment_ids
                        if regenerate_mode:
                            # Re-run of an existing turn: reuse the existing user
                            # message as the assistant's parent; do NOT duplicate it.
                            saved_user_message_id = fork_from_message_id
                            assistant_parent_id = fork_from_message_id
                        else:
                            _user_msg = await ollama.save_message(
                                msg_session_id, "user", content, db_session,
                                metadata=user_metadata if user_metadata else None,
                                user_id=user_id,
                                parent_message_id=fork_from_message_id,
                                enforce_ownership=settings.auth_enabled,
                            )
                            saved_user_message_id = _user_msg.id
                            # Assistant chains onto the just-saved user message
                            # (save_message advanced the leaf there already; passing
                            # None keeps it appending to that tip).
                            assistant_parent_id = None
                        # Save assistant response (clean content for UI display)
                        # action_summary stored in metadata for LLM context reconstruction
                        _asst_msg = await ollama.save_message(
                            msg_session_id, "assistant", full_response, db_session,
                            metadata=assistant_metadata,
                            user_id=user_id,
                            parent_message_id=assistant_parent_id,
                            enforce_ownership=settings.auth_enabled,
                        )
                        saved_assistant_message_id = _asst_msg.id
                        # 🛑 Our own writes raise the mark ALONG WITH them.
                        # Without that the next turn would always be "stale"
                        # and the freshness check would turn into a permanent
                        # reload -- a behaviour change nobody asked for. The
                        # in-memory history is already level here
                        # (`add_to_history` further up), only the number is
                        # missing.
                        if _asst_msg.id is not None:
                            session_state.history_watermark = max(
                                session_state.history_watermark or 0, _asst_msg.id)
                        logger.debug(f"💾 Messages saved to DB: session_id={msg_session_id}, user_id={user_id}")

                        # Chat branching (Phase 2): on a fork, recompute memory
                        # activation from the NEW active leaf (root→this turn).
                        # Symmetric + idempotent — deactivates the abandoned
                        # sibling subtree and reactivates anything now back
                        # on-path, replacing Phase-1's pre-save one-way deactivate
                        # and closing its race. No-op on a normal append (active
                        # path == all messages). save_message already committed the
                        # new leaf, so reload the conversation to read it.
                        if fork_from_message_id is not None:
                            try:
                                _conv = (
                                    await db_session.execute(
                                        select(Conversation).where(
                                            Conversation.session_id == msg_session_id
                                        )
                                    )
                                ).scalar_one_or_none()
                                if _conv is not None:
                                    _changed = await ConversationService(
                                        db_session
                                    ).recompute_memory_activation(_conv)
                                    if _changed:
                                        await db_session.commit()
                            except Exception as _re:
                                logger.warning(
                                    f"⚠️ Fork memory recompute failed: {error_text_without_content(_re)}"
                                )

                        # Trigger summary generation if conversation is long enough
                        if settings.conversation_summary_threshold > 0:
                            from services.conversation_service import ConversationService
                            _sum_svc = ConversationService(db_session)
                            await _sum_svc.update_summary(
                                msg_session_id,
                                llm_client=ollama.client,
                                model=settings.ollama_chat_model or settings.ollama_model,
                                threshold=settings.conversation_summary_threshold,
                            )
                except ConversationNotOwnedError:
                    # Backstop. The boundary check on `register` / the first
                    # message normally replaces a refused session BEFORE the turn
                    # keys on it; this catches the client that sends no register
                    # frame, and the race where ownership changed mid-turn. Only
                    # THIS exception — a bare PermissionError is a builtin
                    # OSError descendant that a plugin could raise for unrelated
                    # reasons, and pushing the client onto a new session for a
                    # file-permission error would be absurd.
                    try:
                        async with AsyncSessionLocal() as db_session:
                            (
                                _replacement_sid,
                                saved_user_message_id,
                                saved_assistant_message_id,
                            ) = await _restart_conversation_for_caller(
                                websocket, db_session, ollama,
                                user_id=user_id,
                                content=content,
                                response=full_response,
                                user_metadata=user_metadata,
                                assistant_metadata=assistant_metadata,
                            )
                        if _replacement_sid is not None:
                            # Rebind BOTH: the turn-local id and the connection
                            # state. The latter is what the paperless-confirm
                            # lookup and the disconnect-time unregister read —
                            # leaving it on the refused id would aim them at a
                            # conversation this connection no longer writes to.
                            #
                            # The in-memory history belongs to the refused (or
                            # deleted, #1485) conversation; the next message
                            # loads the replacement's own -- this turn.
                            msg_session_id = _replacement_sid
                            session_state.bind_session(_replacement_sid)
                            register_ws_connection(_replacement_sid, websocket)
                    except Exception as e:
                        logger.warning(
                            f"⚠️ Failed to open a replacement conversation: {error_text_without_content(e)}"
                        )
                except Exception as e:
                    logger.warning(f"⚠️ Failed to save messages to DB: {error_text_without_content(e)}")

            # Context variables of this turn (#1447) — only once the turn LANDED:
            # a saved assistant message proves the conversation exists and that
            # `save_message` accepted this caller there (or the replacement path
            # above rebound `msg_session_id` to the caller's fresh thread).
            if msg_session_id and saved_assistant_message_id is not None:
                await _persist_turn_context_vars(
                    msg_session_id, turn_context_vars, agent_tool_results,
                    asker_user_id if settings.auth_enabled else user_id,
                )

            # Check for output routing if we have room context
            tts_handled_by_server = False
            if room_context and room_context.get("room_id") and full_response:
                tts_handled_by_server = await _route_chat_tts_output(
                    room_context, full_response, websocket
                )

            # Card-emit-inline: build + send the Adaptive Card BEFORE the
            # `done` marker so it lands in the same logical event as the
            # streamed prose (no "prose first, card overlays a second
            # later" flip). The `build_assistant_card` hook is
            # transport-pure by contract — it returns the payload; this
            # call site owns the send + its own try/except. Gated on
            # `card_emit_inline`; when off (default), the legacy
            # fire-and-forget `post_message` hook still emits the card
            # after `done`. `run_hooks` runs every handler and returns a
            # list — we take the first well-shaped result (registration
            # order is precedence, per the hook contract). The Reva
            # handler sources `tool_summaries` from its own request-scoped
            # ContextVar (it's Reva-internal agent-loop state, not
            # available here), so the kwarg is left None — it exists as a
            # test-injection override only.
            if settings.card_emit_inline and msg_session_id and full_response:
                try:
                    from utils.hooks import run_hooks
                    _card_results = await run_hooks(
                        "build_assistant_card",
                        tool_summaries=None,
                        assistant_msg=full_response,
                        lang=turn_lang,
                        user_id=user_id,
                        session_id=msg_session_id,
                        rid=request_id_var.get("--------"),
                    )
                    # run_hooks already filters None (the handler returns
                    # None for no-card), so results[0] is the first
                    # registered handler's card — strict registration-order
                    # precedence per the hook contract. The .get("card")
                    # check stays as a shape guard.
                    _card_payload = (_card_results or [None])[0]
                    if isinstance(_card_payload, dict) and _card_payload.get("card"):
                        _ws_card: dict = {
                            "type": "card",
                            "card": _card_payload["card"],
                        }
                        if _card_payload.get("replace_text"):
                            _ws_card["replace_text"] = _card_payload["replace_text"]
                        await websocket.send_json(_ws_card)
                    # Typed artifacts (Lane A) on the same hook payload. NOTE:
                    # this hook fires AFTER the assistant message was persisted
                    # above, so a hook-produced artifact renders live this turn
                    # but does NOT rehydrate on history reload (same property as
                    # the card itself, which this path also never persists). The
                    # persisted artifacts are the sub-intent / orchestration ones
                    # captured into turn_artifacts before the metadata block.
                    if isinstance(_card_payload, dict):
                        await _emit_turn_artifacts(_card_payload.get("artifacts"))
                except Exception as e:
                    # Never block `done` on a card-build/send failure.
                    logger.warning(
                        f"[{request_id_var.get('--------')}] "
                        f"card_emit_inline failed: {error_text_without_content(e)}"
                    )

            # Stream finished - tell frontend if TTS was handled server-side
            done_msg = {
                "type": "done",
                "tts_handled": tts_handled_by_server
            }
            # Chat branching (Phase 1): the persisted message ids for THIS turn so
            # the frontend can attach them to the rendered turn (needed to fork
            # from the latest user/assistant message). Always emitted when known —
            # harmless when the flag is off (the frontend simply doesn't act on
            # them).
            if saved_user_message_id is not None:
                done_msg["user_message_id"] = saved_user_message_id
            if saved_assistant_message_id is not None:
                done_msg["assistant_message_id"] = saved_assistant_message_id
            if agent_used:
                done_msg["agent_steps"] = agent_steps_count
            if agent_sources:
                done_msg["sources"] = agent_sources
            # Include intent info for frontend feedback UI
            if intent:
                done_msg["intent"] = {
                    "intent": intent.get("intent"),
                    "confidence": intent.get("confidence", 0),
                }
            # Resolved agent role for the chat role badge (item 6). Frontend gates
            # display on role_surfacing_enabled; always emitted so the flag flip
            # needs no backend redeploy.
            if role:
                done_msg["role"] = role.name
            await websocket.send_json(done_msg)

            # Kiosk core-activity: turn finished → clear its "processing" mark.
            if _chat_turn_marked:
                from api.websocket.kiosk_handler import note_chat_turn_active

                _chat_turn_marked = False
                await note_chat_turn_active(False)

            # Proactive feedback: ask user when action failed or returned empty.
            # INTENT-PATH ONLY. The question it asks is "did I understand you?",
            # which only the ranked-intent path can get wrong — the agent path
            # has no intent to confirm (its intent is the synthetic
            # `agent.<role>`, confidence 1.0). It was unreachable there while
            # `_build_agent_action_result` hardcoded success=True; now that a
            # failed tool makes the turn False (#1367), the guard has to say so
            # explicitly instead of relying on that accident.
            should_request_feedback = False
            if not agent_used and intent and intent.get("intent") != "general.conversation":
                if action_result and (
                    not action_result.get("success") or action_result.get("empty_result")
                ):
                    should_request_feedback = True

            if should_request_feedback:
                await websocket.send_json({
                    "type": "intent_feedback_request",
                    "message_text": content,
                    "detected_intent": intent.get("intent"),
                    "confidence": intent.get("confidence", 0),
                    "feedback_type": "intent",
                })
                logger.info(f"📝 Proactive feedback requested for intent: {intent.get('intent')}")

            # Background: Extract memories from this exchange.
            # Skip when the turn recorded a failed tool action — extracting
            # memories from error-response text would otherwise re-inject the
            # error string into long-term memory as if it were a stable fact.
            _action_success = assistant_metadata.get("action_success")
            # Shared with the SATELLITE voice path (services/turn_extraction):
            # ONE skip policy + ONE spawn policy for every turn producer. With
            # subsume active the spawned coroutine also OWNS the post_message
            # dispatch (KG exactly once) — see `owns_post_message` below.
            _spawn = spawn_memory_extraction(
                user_message=content,
                assistant_response=full_response,
                user_id=user_id,
                session_id=msg_session_id,
                lang=turn_lang,
                action_success=_action_success,
            )
            if _spawn.task is None:
                # WARN-level so the ABSENCE of extraction is auditable: a silent
                # skip is otherwise indistinguishable from an extractor that ran
                # and found nothing memorable. The fields below ARE the skip
                # policy of spawn_memory_extraction (flags off / empty answer /
                # failed tool action) — this log reports that decision and
                # nothing else. It used to hang off the follow-up-chips branch
                # below, where it announced a memory skip while extraction was
                # in fact running.
                logger.warning(
                    f"📝 Memory extraction skipped: memory_enabled="
                    f"{settings.memory_enabled} extraction_enabled="
                    f"{settings.memory_extraction_enabled} "
                    f"has_response={bool(full_response)} "
                    f"action_success={_action_success}"
                )

            # Background: follow-up suggestion chips (opt-in/dark). Dispatched
            # AFTER `done` so it never delays the turn (see _followup_chips_background).
            # Skipped on error turns, trivially short answers, and spoken (TTS)
            # turns — chips are a visual/tap affordance, useless + wasteful there.
            if (
                settings.followup_chips_enabled
                and full_response
                and len(full_response.strip()) >= 16
                and not tts_handled_by_server
                and (action_result is None or action_result.get("success") is not False)
            ):
                fu_task = asyncio.create_task(
                    _followup_chips_background(
                        websocket,
                        content,
                        full_response,
                        lang=turn_lang,
                        model=settings.followup_chips_model or settings.ollama_intent_model,
                        count=settings.followup_chips_count,
                        timeout=settings.followup_chips_timeout_seconds,
                    )
                )
                _background_tasks.add(fu_task)
                fu_task.add_done_callback(_background_tasks.discard)

            # Hook: post_message (fire-and-forget for plugins like renfield-twin).
            # Skipped ONLY when the subsume-coordination coroutine above already
            # owns the post_message dispatch (it ran iff subsume is active AND
            # memory extraction was scheduled this turn) — guarantees KG runs
            # exactly once. If memory extraction was skipped (failed action /
            # empty response), the coordinated coroutine never ran, so we still
            # fire post_message here so KG + plugins are not starved.
            if not _spawn.owns_post_message:
                spawn_post_message_hooks(
                    user_msg=content,
                    assistant_msg=full_response,
                    user_id=user_id,
                    session_id=msg_session_id,
                    # Real turn language for capture consumers (twin adapter
                    # stamps its events with it) — the subsume-coordinated
                    # path already passed it, this default path did not.
                    lang=turn_lang,
                )

            logger.info(f"✅ WebSocket response sent (tts_handled={tts_handled_by_server})")

    except WebSocketDisconnect:
        if session_state.db_session_id:
            unregister_ws_connection(session_state.db_session_id, websocket)
        logger.info("👋 WebSocket connection closed")
    except Exception as e:
        if session_state.db_session_id:
            unregister_ws_connection(session_state.db_session_id, websocket)
        if frames.closed_for_flood:
            # The reader closed the socket (frame budget, logged there); this
            # is the running turn's next send hitting it.
            logger.info(f"👋 WebSocket closed for a frame flood ({type(e).__name__})")
        else:
            logger.error(f"❌ WebSocket error: {type(e).__name__}: {error_text_without_content(e)}")
            logger.error(f"at {frames_without_content(e)}")
            await websocket.close()
    finally:
        frames.stop()
        # Crash-safe: a turn interrupted between its start-mark and the `done`
        # clear (disconnect / mid-turn error) must still decrement the global
        # counter, or the kiosk core would stay stuck "processing".
        if _chat_turn_marked:
            from api.websocket.kiosk_handler import note_chat_turn_active

            await note_chat_turn_active(False)
        await frames.aclose()
