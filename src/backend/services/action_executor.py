"""
Action executor -- carries out recognised intents

All external integrations (Home Assistant, n8n, camera, weather, search, etc.)
are executed via MCP servers. Only internal intents (knowledge/RAG, general
conversation) have dedicated handlers here.
"""
from loguru import logger

from utils.config import settings
from utils.log_safety import error_text_without_content, frames_without_content

# Identity the SERVER supplies to `internal.*` / `knowledge.*` handlers. The
# parameter dict of those intents is LLM-built; a key from this set inside it
# is either a hallucination or an attempt to act as someone else, so it is
# dropped before any handler sees the dict. The authenticated values reach the
# handlers as keyword arguments instead (see `execute`).
SERVER_INJECTED_KEYS = frozenset({"user_id", "session_id", "user_permissions"})


def strip_server_injected_keys(parameters: dict | None) -> dict:
    """Return a copy of ``parameters`` without any key only the server may supply."""
    return {
        k: v for k, v in (parameters or {}).items()
        if k not in SERVER_INJECTED_KEYS
    }


class ActionExecutor:
    """Execute intents and return the results"""

    def __init__(
        self, mcp_manager=None, session_id: str | None = None,
        knowledge_base_id: int | None = None,
    ):
        # MCP system (handles HA, n8n, camera, weather, search, news, etc.)
        self.mcp_manager = mcp_manager
        # Chat session id (WebSocket session), used by ownership-sensitive
        # internal tools like ``forward_attachment_to_paperless`` to scope
        # DB lookups to the user's own conversation. Optional for backwards
        # compatibility with callers that don't carry session context.
        self.session_id = session_id
        # The knowledge base the user picked next to the knowledge switch of
        # the chat input. It scopes `internal.knowledge_search` for this turn
        # and is server-set like the session id, not an LLM parameter.
        self.knowledge_base_id = knowledge_base_id

    async def execute(
        self,
        intent_data: dict,
        user_permissions: list[str] | None = None,
        user_id: int | None = None,
        progress_sink=None,
    ) -> dict:
        """
        Carry out one intent

        Args:
            intent_data: {
                "intent": "mcp.<namespace>.<tool>",
                "parameters": {...},
                "confidence": 0.9
            }
            user_permissions: User's permission strings for MCP access control.
                None means no auth / allow all (backwards-compatible).
            user_id: Authenticated user ID. Passed to MCP tools as user_id
                for per-user filtering (e.g. calendar visibility).
            progress_sink: Optional async `dict -> None` callback for live
                progress relay. F4c forwards federation ProgressChunks
                to the chat WebSocket through this sink. Ignored by
                non-federation paths.

        Returns:
            {
                "success": bool,
                "message": str,
                "data": {...}
            }
        """
        intent = intent_data.get("intent", "general.conversation")
        parameters = intent_data.get("parameters", {})
        confidence = intent_data.get("confidence", 0.0)

        logger.info(f"🎯 Executing intent: {intent} (confidence: {confidence:.2f})")
        logger.debug(f"Parameters: {parameters}")

        # Internal handlers take identity from the authenticated turn only. MCP
        # tools keep their parameters untouched: their schemas belong to the MCP
        # server, and identity travels there as an `execute_tool` kwarg.
        if intent.startswith(("internal.", "knowledge.")):
            parameters = strip_server_injected_keys(parameters)

        # Internal intents (no MCP equivalent)
        if intent.startswith("knowledge."):
            return await self._execute_knowledge(intent, parameters, user_id=user_id)
        elif intent == "general.conversation":
            return {
                "success": True,
                "message": "Normal conversation - no action needed",
                "action_taken": False
            }

        # Platform-owned internal tool: knowledge base RAG search. The
        # authenticated user_id is injected here — never from LLM params — so
        # the search reaches exactly the asker's circle, own documents included.
        if intent == "internal.knowledge_search":
            from services.knowledge_tool import knowledge_search
            return await knowledge_search(
                parameters, user_id=user_id, knowledge_base_id=self.knowledge_base_id,
            )

        # Platform-owned internal tool: enumerate the asker's own memories
        # (no vector threshold) for broad self-knowledge queries. `user_id` is
        # injected from the authenticated context — never from LLM params — so
        # the tool only ever reads the current user's own memories.
        if intent == "internal.list_my_memories":
            from services.memory_list_tool import list_my_memories
            return await list_my_memories(parameters, user_id=user_id)

        # Platform-owned internal tool: create a time-based reminder. The
        # authenticated user_id (the reminder's owner) + session_id are injected
        # here — never from LLM params. Backs "erinnere mich in X Minuten daran"
        # so the chat agent actually persists a reminder instead of hallucinating
        # a confirmation (#1146). Self-gates on proactive_reminders_enabled.
        if intent == "internal.create_reminder":
            from services.reminder_tool import create_reminder
            return await create_reminder(
                parameters, user_id=user_id, session_id=self.session_id,
                user_permissions=user_permissions,
            )

        # Call the asker on their OWN confirmed number (#1683). user_id + permissions
        # are injected here; the handler fails closed on an unidentified turn.
        if intent == "internal.phone_call":
            from services.phone_call_tool import phone_call
            return await phone_call(parameters, user_id=user_id, user_permissions=user_permissions)

        # Incoming calls, metadata only. user_id + permissions are injected here;
        # the handler fails closed on an unidentified turn.
        if intent == "internal.list_calls":
            from services.telephony_call_list import list_calls
            return await list_calls(parameters, user_id=user_id, user_permissions=user_permissions)

        # List / cancel the asker's own pending reminders (#264). Owner-scoped on
        # the injected user_id, admins included — never on an LLM-supplied id.
        if intent == "internal.list_reminders":
            from services.reminder_tool import list_reminders
            return await list_reminders(parameters, user_id=user_id)

        if intent == "internal.cancel_reminder":
            from services.reminder_tool import cancel_reminder
            return await cancel_reminder(parameters, user_id=user_id)

        # Platform-owned internal tool: read-only ingest → KB → Paperless status.
        # Aggregate counts only; user_id injected for symmetry (unused today).
        if intent == "internal.ingest_status":
            from services.kb_maintenance_tool import ingest_status
            return await ingest_status(parameters, user_id=user_id)

        # Read-only whole-system self-diagnosis ("was ist kaputt?"). Needs the LIVE
        # mcp_manager for fleet health; ADMIN-gated so user_permissions is injected.
        if intent == "internal.system_health":
            from services.system_health_tool import system_health
            return await system_health(
                parameters, mcp_manager=self.mcp_manager,
                user_id=user_id, user_permissions=user_permissions,
            )

        # Write/maintenance: re-extract + gap-fill Paperless metadata on filed docs.
        # Needs the live mcp_manager (paperless tools); RAG_MANAGE-gated.
        if intent == "internal.reextract_paperless_metadata":
            from services.paperless_reextract_tool import reextract_paperless_metadata
            return await reextract_paperless_metadata(
                parameters, mcp_manager=self.mcp_manager,
                user_id=user_id, user_permissions=user_permissions,
            )

        # Destructive maintenance: find exact-duplicate Paperless docs and delete
        # the extras (keep oldest). Needs the live mcp_manager; ADMIN-gated.
        if intent == "internal.paperless_dedupe":
            from services.paperless_dedupe_tool import paperless_dedupe
            return await paperless_dedupe(
                parameters, mcp_manager=self.mcp_manager,
                user_id=user_id, user_permissions=user_permissions,
            )

        # Read-only: contact points (#1240) by name or reverse by number. user_id
        # scopes the circle filter -- never taken from the LLM's arguments;
        # user_permissions gates it on KG_VIEW like the REST read.
        if intent == "internal.find_contact":
            from services.contact_point_tool import find_contact
            return await find_contact(
                parameters, user_id=user_id, user_permissions=user_permissions,
            )

        # Write: re-derive contact points from the asker's own documents (#1240).
        # user_id scopes it to their documents; user_permissions gates it on
        # KG_MANAGE (an unidentified turn is refused).
        if intent == "internal.scan_document_contacts":
            from services.contact_point_tool import scan_document_contacts
            return await scan_document_contacts(
                parameters, user_id=user_id, user_permissions=user_permissions,
            )

        # KB near-duplicate detection: find documents that byte-hash dedup misses
        # (different bytes, same document) via a shared identifier. Proposes pairs
        # for owner review — never deletes. user_id scopes the scan to the caller's
        # own docs. Dark until document_dedupe_enabled.
        if intent == "internal.find_duplicate_documents":
            from services.document_dedupe_tool import find_duplicate_documents
            return await find_duplicate_documents(parameters, user_id=user_id)

        # Read-only: list completed docs that have no chunks, BY NAME.
        if intent == "internal.list_chunkless_documents":
            from services.kb_maintenance_tool import list_chunkless_documents
            return await list_chunkless_documents(
                parameters, user_id=user_id, user_permissions=user_permissions
            )

        # Read-only: Paperless filing status BY NAME — list unfiled/failed docs, or
        # (with a query) check whether a specific document is in Paperless.
        # Owner-scoped: user_permissions injected so an admin sees all, a non-admin
        # only their own docs (the query mode is a corpus-wide name search).
        if intent == "internal.list_unfiled_documents":
            from services.kb_maintenance_tool import list_unfiled_documents
            return await list_unfiled_documents(
                parameters, user_id=user_id, user_permissions=user_permissions
            )

        # Write/maintenance: re-file FAILED docs to Paperless (reset + enqueue a
        # worker refile; Docling stays in the worker). RAG_MANAGE-gated, so
        # user_permissions is injected.
        if intent == "internal.refile_to_paperless":
            from services.kb_maintenance_tool import refile_to_paperless
            return await refile_to_paperless(
                parameters, user_id=user_id, user_permissions=user_permissions
            )

        # Platform-owned internal tool: reindex completed docs that have 0 chunks
        # (purge + rebuild via the user_reindex worker path). Write/maintenance —
        # gated on Permission.RAG_MANAGE, so user_permissions is injected here (the
        # tool refuses an authenticated low-privilege caller; auth-off is allowed).
        if intent == "internal.reindex_documents":
            from services.kb_maintenance_tool import reindex_documents
            return await reindex_documents(
                parameters, user_id=user_id, user_permissions=user_permissions
            )

        # Platform-owned internal tool: forward a chat attachment to Paperless.
        # The agent passes only the attachment_id; the tool reads real file
        # bytes from storage and calls mcp.paperless.upload_document under the
        # hood. This removes the base64-hallucination surface the LLM had when
        # it saw mcp.paperless.upload_document directly.
        #
        # ``session_id`` is forwarded so the tool can scope the DB lookup to
        # the current user's conversation — prevents a crafted prompt from
        # addressing an attachment uploaded in someone else's session.
        if intent == "internal.forward_attachment_to_paperless":
            from services.chat_upload_tool import forward_attachment_to_paperless
            return await forward_attachment_to_paperless(
                parameters,
                mcp_manager=self.mcp_manager,
                session_id=self.session_id,
                user_id=user_id,
            )

        # Platform-owned bridge: forward a chat attachment to the Simba tax portal
        # (xidra `simba` MCP). Reads real stored bytes and hands them to
        # mcp.simba.upload_documents as content_base64 — the LLM never sees base64.
        # mcp_manager + session_id + the authenticated user_id are injected here.
        if intent == "internal.forward_attachment_to_simba":
            from services.simba_forward_tool import forward_attachment_to_simba
            return await forward_attachment_to_simba(
                parameters,
                mcp_manager=self.mcp_manager,
                session_id=self.session_id,
                user_id=user_id,
            )

        # Second half of the human-gated Simba flow: the REAL upload, only after
        # the user confirmed the preview (needs the confirm_token + the user's reply).
        if intent == "internal.simba_commit_upload":
            from services.simba_forward_tool import simba_commit_upload
            return await simba_commit_upload(
                parameters,
                mcp_manager=self.mcp_manager,
                session_id=self.session_id,
                user_id=user_id,
            )

        # Paperless commit (second half of the two-tool confirm flow).
        # Reads a pending-confirm row created by forward_attachment_to_paperless
        # during the cold-start window (first N uploads) and finalises the
        # upload on user "ja" / aborts on "nein". See
        # docs/design/paperless-llm-metadata.md § Confirm flow state machine.
        if intent == "internal.paperless_commit_upload":
            from services.paperless_commit_tool import paperless_commit_upload
            return await paperless_commit_upload(
                parameters,
                mcp_manager=self.mcp_manager,
                session_id=self.session_id,
                user_id=user_id,
            )

        # Platform-owned Gen-UI widget tools: the agent renders a table / list
        # widget from data it computed, or a weather widget from the Open-Meteo
        # MCP. Each returns data={"artifacts": [...]}, which the chat handler
        # collects from the tool result and emits. weather_widget needs the MCP
        # manager (injected here); the render tools are pure
        # validation.
        if intent == "internal.render_table":
            from services.widget_tools import render_table
            return await render_table(parameters)
        if intent == "internal.render_list":
            from services.widget_tools import render_list
            return await render_list(parameters)
        if intent == "internal.weather_widget":
            from services.widget_tools import weather_widget
            return await weather_widget(parameters, mcp_manager=self.mcp_manager)

        # Other `internal.*` intents (room resolution, media playback,
        # presence, radio) live in ha_glue and are dispatched via the
        # `execute_tool` hook. Platform-only deploys without ha_glue fall
        # through to the "Unknown intent" response below, which is the
        # correct behavior.
        if intent.startswith("internal."):
            from utils.hooks import run_hooks
            hook_results = await run_hooks(
                "execute_tool",
                intent=intent,
                parameters=parameters,
                user_permissions=user_permissions,
                user_id=user_id,
            )
            if hook_results:
                return hook_results[0]
            return {
                "success": False,
                "message": f"Internal tool not available on this deploy: {intent}",
                "action_taken": False,
            }

        # MCP tool intents (mcp.* prefix — handles HA, n8n, weather, search, etc.)
        if self.mcp_manager and intent.startswith("mcp."):
            logger.info(f"🔌 Executing MCP tool: {intent}")
            from utils.hooks import run_hooks
            from utils.voice_context import voice_originated

            # Plugin gate: ``verify_tool_call`` runs BEFORE ``pre_mcp_call``.
            # Plugins (e.g. Reva's voice-2FA destructive-tool gate) may
            # short-circuit the MCP call by returning an abort sentinel.
            # Param repair via ``pre_mcp_call`` is wasted work if the call
            # is going to be aborted, and the audit row should log what
            # the LLM intended (pre-rewrite), not the corrected version.
            voice_flag = voice_originated.get()
            verify_results = await run_hooks(
                "verify_tool_call",
                intent=intent,
                parameters=parameters,
                user_id=user_id,
                voice_originated=voice_flag,
            )
            for verdict in verify_results:
                if isinstance(verdict, dict) and verdict.get("abort") is True:
                    logger.info(
                        f"🛑 verify_tool_call aborted {intent} "
                        f"(voice_originated={voice_flag})"
                    )
                    user_response = verdict.get("user_response", "")
                    # Adaptive Card dict OR plain string. Both flow back
                    # into the agent loop as the tool result; downstream
                    # rendering is the chat handler's job.
                    #
                    # success=False is intentional: the agent loop must
                    # NOT chain another tool call thinking the original
                    # succeeded. The user response IS the operation's
                    # outcome — a confirmation prompt — not a delivered
                    # action. action_taken=False reinforces this for the
                    # legacy execution-state signal.
                    return {
                        "success": False,
                        "message": user_response if isinstance(user_response, str) else "",
                        "data": user_response if isinstance(user_response, dict) else None,
                        "action_taken": False,
                        "verify_aborted": True,
                    }

            # Plugin pre-call rewrite — CHAINED (2026-08 twin-guard hardening):
            # each handler receives the CURRENT parameters (including earlier
            # handlers' rewrites) and a well-shaped dict result becomes the new
            # current parameters. The old first-dict-wins run_hooks pass let an
            # earlier plugin's repair silently discard a later SECURITY rewrite
            # (the twin self-access guard's user_subject override). A handler
            # that raises is skipped and logged — same fail-open semantics as
            # run_hooks, so security-critical handlers must be exception-free
            # by construction (the twin guard is: dict copy + f-string).
            from utils.hooks import get_hook_handlers
            for pre_call_handler in get_hook_handlers("pre_mcp_call"):
                try:
                    rewritten = await pre_call_handler(
                        intent=intent, parameters=parameters, user_id=user_id
                    )
                except Exception as e:  # mirror run_hooks fail-open semantics
                    # A silently-skipped SECURITY handler must be diagnosable
                    # from the log alone: type, message and the stack. NOT a
                    # full traceback -- it ends in the raw message
                    # (`frames_without_content`).
                    logger.warning(
                        f"pre_mcp_call handler "
                        f"{getattr(pre_call_handler, '__name__', '?')} failed "
                        f"(skipped): {type(e).__name__}: "
                        f"{error_text_without_content(e)} "
                        f"| at {frames_without_content(e)}"
                    )
                    continue
                if isinstance(rewritten, dict):
                    parameters = rewritten
            # `user_id` is passed as a kwarg to `execute_tool()` (used for
            # permission checks + audit), NOT merged into `parameters`. MCP
            # tools have strict Pydantic schemas; every unknown key triggers
            # `Unexpected keyword argument` and the call fails. This was the
            # invisible-until-auth bug: when JWT auth finally returned a real
            # int user_id, every MCP call that used to succeed with
            # `user_id=None` started failing. Fix previously landed on
            # `feat/web-chat-v2` (f45c98e) but never made it to main — this
            # cherry-picks it up. See the ws-auth and /api/auth/status PRs
            # (ebongard/renfield#364 + #365 + #366) for the sibling half-merged
            # fixes from the same branch.
            result = await self.mcp_manager.execute_tool(
                intent, parameters, user_permissions=user_permissions,
                user_id=user_id, progress_sink=progress_sink,
            )
            from services.scanner_jobs import SCAN_START_TOOL

            if intent == SCAN_START_TOOL:
                # The scan runs in the background on the scanner host and reports
                # back later over /api/scanner/job-event. Remember WHO asked, and in
                # which conversation, from the authenticated turn — never from
                # anything the LLM or the scanner could supply.
                from services.scanner_jobs import remember_scan_requester
                from utils.voice_context import origin_room_id

                await remember_scan_requester(
                    result,
                    user_id=user_id,
                    session_id=self.session_id,
                    title=str(parameters.get("title") or ""),
                    room_id=origin_room_id.get(),
                )
            return result

        # Plugin tool dispatch — plugins can register custom tool handlers
        from utils.hooks import run_hooks
        hook_results = await run_hooks(
            "execute_tool", intent=intent, parameters=parameters,
            user_permissions=user_permissions, user_id=user_id,
        )
        if hook_results:
            return hook_results[0]

        # Unknown intent
        return {
            "success": False,
            "message": f"Unknown intent: {intent}",
            "action_taken": False
        }

    async def _execute_knowledge(
        self, intent: str, parameters: dict, user_id: int | None = None,
    ) -> dict:
        """Execute knowledge-base actions (RAG)"""
        query = parameters.get("query") or parameters.get("question") or parameters.get("text", "")

        if not query:
            return {
                "success": False,
                "message": "Keine Suchanfrage angegeben",
                "action_taken": False
            }

        try:
            from services.database import AsyncSessionLocal
            from services.rag_service import RAGService

            async with AsyncSessionLocal() as db:
                rag = RAGService(db)
                results = await rag.search(query=query, top_k=5, user_id=user_id)

            if results:
                # Build context from search results
                context_parts = []
                for r in results:
                    _sim = r.get("similarity", 0)
                    content = r.get("chunk", {}).get("content", "") if isinstance(r.get("chunk"), dict) else r.get("content", "")
                    source = r.get("document", {}).get("filename", "") if isinstance(r.get("document"), dict) else r.get("filename", "")
                    if content:
                        context_parts.append(f"[{source}] {content[:settings.knowledge_context_chunk_chars or None]}")

                return {
                    "success": True,
                    "message": f"Ergebnisse aus der Wissensdatenbank ({len(results)} Treffer)",
                    "action_taken": True,
                    "data": {
                        "query": query,
                        "results_count": len(results),
                        "context": "\n\n".join(context_parts[:5])
                    }
                }
            else:
                return {
                    "success": True,
                    "message": f"Keine Ergebnisse in der Wissensdatenbank für: {query}",
                    "action_taken": True,
                    "empty_result": True,
                    "data": {"query": query, "results_count": 0}
                }

        except Exception as e:
            logger.error(f"❌ Error executing knowledge action: {error_text_without_content(e)}")
            return {
                "success": False,
                "message": f"Fehler bei der Wissensdatenbank-Suche: {e!s}",
                "action_taken": False
            }
