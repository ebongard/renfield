"""
Minimal async hook system for the Open-Core plugin architecture.

Plugins (e.g. renfield-twin) register async callbacks for well-known
lifecycle events. Renfield never crashes due to a plugin error — each
hook is wrapped in try/except.
"""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Coroutine
from typing import Any

from loguru import logger

from utils.log_safety import error_text_without_content, frames_without_content

HOOK_EVENTS: frozenset[str] = frozenset({
    "startup",
    "shutdown",
    # Late shutdown phase — fires AFTER MCP shutdown, zeroconf stop, and
    # all other platform-owned teardown. Used by plugins that need to
    # clean up dependencies the platform was still using during its own
    # shutdown (e.g. ha_glue's HA/Frigate HTTP client singletons, which
    # MCP may still invoke during its shutdown sequence). Handlers
    # receive `app` as the only kwarg. Exceptions from handlers are
    # logged and ignored — late-shutdown must never block pod exit.
    "shutdown_finalize",
    "register_routes",
    "register_tools",
    "execute_tool",
    "post_message",
    # Speak a short text in one room (kwargs: room_id: int, text: str). Lets core
    # code report back by voice without importing the HA/room layer — first user:
    # a scan started by voice announces its outcome where it was asked for.
    # Handlers must apply their own privacy rules; callers pass public text only.
    "announce_in_room",
    # Synchronous Adaptive-Card build — fired by the WebSocket chat
    # handler AFTER the agent loop produces its final answer but BEFORE
    # the `done` marker is sent. Unlike `post_message` (fire-and-forget,
    # runs after `done`), this hook is awaited inline so the card lands
    # in the same logical event as the streamed prose — eliminates the
    # "prose first, card overlays a second later" flip web-chat users
    # see on release-list and similar card-able responses.
    #
    # Kwargs: `tool_summaries: list[tuple[str,str]] | None`,
    # `assistant_msg: str`, `lang: str`, `user_id: int | None`,
    # `session_id: str`, `rid: str`. Handlers return a dict
    # `{"card": <adaptive-card>, "replace_text": <1-line lede>}` (the
    # `replace_text` key is optional) or None to contribute nothing.
    #
    # `run_hooks` does NOT short-circuit — it runs every registered
    # handler and returns a list of all non-None results. The caller is
    # responsible for picking `results[0]` (registration order is
    # precedence) and emitting exactly one card. Handlers MUST be pure
    # with respect to transport: no WebSocket send, no DB write. The
    # caller owns emission — a handler that sends a card itself will
    # double-send (the caller emits results[0] AND the handler already
    # sent), producing two cards with no warning. Handler exceptions are
    # caught by `run_hooks` and logged — a card-build failure degrades
    # to no-card, never blocks the response.
    "build_assistant_card",
    "post_document_ingest",
    "retrieve_context",
    "pre_agent_context",
    "pre_save_message",
    "presence_enter_room",
    "presence_leave_room",
    "presence_first_arrived",
    "presence_last_left",
    # Time-of-day transition — fired by the lifecycle daypart watcher when the
    # computed daypart changes (or on the first tick after boot). Lets features
    # react to day/evening/night boundaries (e.g. satellite LED dimming).
    # Kwargs: `previous: str` (the prior daypart, or None on first tick),
    # `current: str` (the new daypart), `local_time: str` (HH:MM in the
    # configured local timezone).
    "daypart_changed",
    "compact_mcp_result",
    "authenticate",
    # Pluggable-auth identity resolution — fired ONCE by /auth/login after
    # any provider (credential-walk winner OR redirect callback) authenticates
    # a human, BEFORE the JWT is minted. Kwarg: `result: ProviderResult`
    # (auth/provider_contract.py — the ebongard/renfield#591 cross-repo seam).
    # The Reva consumer adapts it, runs the canonical-identity join, and
    # returns the resolved renfield user id (int or str-castable). First
    # non-None result wins (registration order = precedence). If a consumer is
    # registered but none resolve, the login is DENIED (no half-bound token).
    # If NO consumer is registered at all (standalone Renfield), /auth/login
    # falls back to legacy behavior (JWT from the authenticated User row) —
    # see the post_authenticate contract docstring in provider_contract.py.
    "post_authenticate",
    # Login GRANTED — fired once per login that ends in a session, AFTER every
    # check has passed (identity resolved, account active, second factor done or
    # not required), in the same request: the password path just before the
    # tokens are minted, the voice second factor just before its tokens, the
    # redirect (SSO) callback after the hand-off code is stored (not at
    # /sso/exchange). Never on a refusal of any kind. Kwargs: `user_id: int`,
    # `provider_id: str | None` (the provider that authenticated the first
    # factor; None only for a voice ticket issued before this field existed),
    # `channel: str`. Return values are ignored and a crashing handler does not
    # affect the login (run_hooks swallows it) — this is a notification, not a
    # gate. Use `post_authenticate` to decide, this to act on a decision that
    # stands (e.g. keep a token the provider issued during the login).
    "post_login_granted",
    # Intent classification fallback — fired by the LLM intent dispatcher
    # when JSON parsing fails and a domain-specific consumer (e.g. HA via
    # ha_glue) might still recognize the user's intent from raw keywords.
    # Handlers receive `message: str, lang: str` and return a dict
    # `{"intent": str, "parameters": dict, "confidence": float}` on success
    # or None to fall through. First well-shaped non-None result wins —
    # registration order determines precedence, so earlier-registered
    # handlers shadow later ones for the same input. The call site
    # validates each candidate is a dict with an "intent" key before
    # accepting it.
    "intent_fallback_resolve",
    # Entity context for intent classification — fired by OllamaService
    # .extract_intent to build a domain-specific "available entities" block
    # that gets injected into the intent prompt. Handlers receive
    # `message: str, room_context: dict | None, lang: str` and return a
    # formatted string (multi-line prompt context) or None. First
    # well-shaped non-None result wins. Empty string fall-through means
    # "no domain context available" and the intent prompt is built without
    # an entity list. ha_glue's handler returns the HA entity list filtered
    # by message keywords.
    "build_entity_context",
    # Post-classification validation — fired by OllamaService.extract_intent
    # AFTER the LLM returns a structured intent. Handlers receive
    # `intent_data: dict, message: str, lang: str` and return EITHER an
    # override dict (`{"intent": ..., "parameters": ..., "confidence": ...}`)
    # that replaces the classification, OR None to leave the classification
    # unchanged. First well-shaped non-None override wins — registration
    # order determines precedence. ha_glue's handler uses this to validate
    # `homeassistant.*` intents against an HA keyword set and fall back to
    # `general.conversation` when the message doesn't actually contain
    # HA-shaped words.
    "validate_classified_intent",
    # Chat message context established — fired by the WebSocket chat
    # handler when an authenticated user's message starts processing and
    # a room context is known. Kwargs: `user_id: int, room_id: int,
    # room_name: str | None, lang: str`. Handlers return nothing. Used
    # by ha_glue to register BLE voice-auth presence when a user speaks
    # from a known room. Platform default (no handler) is a no-op.
    "chat_context_established",
    # Privacy-aware TTS gate for notifications — fired by the notification
    # service when delivering a non-public notification that may require
    # suppression based on room occupancy. Kwargs: `privacy: str,
    # target_user_id: int | None, room_id: int | None`. Handlers return
    # `bool` — True if TTS allowed, False to suppress. First well-shaped
    # non-None result wins. Platform default (no handler) falls back to
    # "suppress non-public TTS" as fail-safe.
    "should_play_tts_for_notification",
    # Resolve a user's current room — fired by the notification service
    # when a notification has a target user but no explicit room. Kwargs:
    # `user_id: int`. Handlers return a dict
    # `{"room_id": int, "room_name": str}` or None. First well-shaped
    # non-None result wins. Platform default (no handler) leaves the
    # notification un-roomed.
    "resolve_user_current_room",
    # Reverse lookup of room occupancy. Fired by services that need to know
    # who is currently in a room (e.g. the Whisper prompt builder uses room
    # occupancy to bias STT toward likely speaker names when the speaker
    # has not yet been identified). Kwargs: `room_id: int`. Handlers return
    # a list of user_ids `list[int]` or None. First well-shaped non-None
    # result wins. Platform default (no handler): empty list — caller treats
    # as "occupancy unknown".
    "resolve_room_occupants",
    # Build the per-request `initial_prompt` bias string for faster-whisper.
    # Fired by services that call `transcribe_*` and want a household-aware
    # vocabulary bias (Phase B-3 of the voice pipeline plan). Kwargs:
    # `user_id: int | None, room_id: int | None, language: str`. Handlers
    # return a ~150-200 char prompt string or None to defer to the platform
    # default. First non-None result wins — registration order determines
    # precedence. Plugins (e.g. Reva) register before the platform default
    # so domain-specific vocab biases the platform's household-name list.
    # The platform default builder pulls user/room names from the DB; see
    # services/whisper_prompt_builder.py.
    "build_whisper_initial_prompt",
    # Broadcast — the household graph (users / rooms) mutated. Fired by
    # user/room mutation routes (POST/PATCH/DELETE on /api/users, /api/rooms)
    # and by ha_glue's HA-area sync paths when they auto-create or rename
    # rooms. Kwargs: `kind: str` ("user" | "room"), `mutation: str`
    # ("created" | "updated" | "deleted"). Handlers are fire-and-forget;
    # exceptions are swallowed. Currently consumed by the WhisperPromptBuilder
    # to drop its 5-min TTL cache so renamed rooms / new users land in the
    # next STT prompt immediately. Other listeners (future entity-list
    # caches, intent-context builders) plug in here without further wiring.
    "household_graph_changed",
    # Route a chat response's TTS audio to a device output. Fired by
    # `api/websocket/chat_handler.py` when an LLM response is ready and
    # the chat session has a room context. Kwargs: `room_context: dict,
    # response_text: str`. Handlers return `bool` — True if TTS was
    # handled server-side (ha_glue synthesized + sent to HA media
    # player or similar), False if the frontend should play it. First
    # well-shaped result wins. Platform default (no handler): False.
    "route_chat_tts_to_device_output",
    # Resolve a room context from a client IP address. Fired by
    # `api/websocket/chat_handler.py` on WebSocket connect to auto-
    # detect which room a device is in. Kwargs: `ip_address: str`.
    # Handlers return a dict (room_id, room_name, device_id, device_name)
    # or None. First well-shaped result wins. Platform default: None —
    # chat proceeds without room context.
    "resolve_room_context_by_ip",
    # Fetch cached TTS audio by its audio_id. Fired by
    # `api/routes/voice.py::get_tts_cache` which serves HA media players
    # that fetch pre-generated TTS audio via HTTP. Kwargs:
    # `audio_id: str`. Handlers return `bytes | None`. First well-shaped
    # result wins. Platform default: None — endpoint returns 404.
    "fetch_tts_audio_cache",
    # Connected device summary for /health endpoint. Fired by
    # main.py `/health` to report how many devices (satellites +
    # Renfield web panels) are currently connected. Handlers return
    # a dict like `{"connected": int, "active_sessions": int}`.
    # First well-shaped result wins. Platform default (no handler):
    # health endpoint reports `{"status": "unknown"}`.
    "get_connected_device_summary",
    # Deliver a notification to connected devices. Fired by
    # `services/notification_service.py::_deliver` after persisting
    # a Notification row. Handlers receive the Notification ORM
    # object + `tts: bool` and are responsible for (a) WebSocket
    # broadcast (b) privacy-gated TTS delivery. Handlers return
    # `list[str]` of device_ids that actually received the notification.
    # Platform default (no handler): empty list — notification is
    # persisted but not broadcast.
    "deliver_notification",
    # ---------- Router / orchestrator uplift events ----------
    # These events are declared here so plugins (e.g. Reva) can register
    # handlers without register_hook() raising ValueError. They were
    # declared before Renfield fired them (the "router / orchestrator
    # uplift" tracked in the Reva project notes); since #1447 every one of
    # them has a call site. Declaring the event names
    # up-front decouples the plugin-side registration from the platform-side
    # firing, so plugins can ship forward-looking handlers safely.
    #
    # See docs/architecture/design-router-uplift.md and
    # docs/architecture/design-orchestrator-uplift.md for the call-site
    # design. When Renfield starts firing these events, handlers already
    # registered in plugins begin participating automatically.
    #
    # Return contracts (for plugin authors):
    #   load_entity_patterns: (no kwargs) -> list[dict] | None
    #       Return a list of entity pattern dicts to extend Renfield's
    #       router with plugin-specific recognizers (e.g. Reva's JIRA
    #       issue keys, release IDs). First non-None result is merged,
    #       not replaced.
    #   post_routing: (message, domain, session_id, user_id,
    #                  entity_matches, layer, confidence, sub_intent) -> None
    #       Fired after the router classifies a message. Used for
    #       telemetry and routing-decision persistence; the platform's
    #       own consumer is services.routing_trace_service (#1524).
    #       `layer`/`confidence` come from AgentRole.route_layer /
    #       route_confidence (confidence is None for layers without a score).
    #   extend_orchestrator_roles: (no kwargs) -> list[str] | None
    #       Return additional role names the orchestrator should
    #       consider for cross-MCP fan-out.
    #   pre_orchestration / post_orchestration: (query, plan, results)
    #       Fired before and after the orchestrator runs its sub-agents
    #       in parallel. Plugins can inspect or annotate the plan.
    #   pre_sub_agent / post_sub_agent: (role, query, result)
    #       Fired around each sub-agent step inside the orchestrator.
    #   check_output: (content: str, role: str | None, user_id: int | None) -> str | None
    #       Final gate before returning a response to the user. Handlers
    #       receive the synthesized response and may return a redacted
    #       string (used in place of `content`) or None to defer. Used
    #       by Reva's GDPR / prompt-leakage output guard.
    #
    #       SECURITY-CRITICAL: callers should treat handler crashes as
    #       fail-closed (refuse to send the unredacted text). Use
    #       `run_hooks_with_errors` instead of `run_hooks` to surface
    #       failures, then choose a fail-closed response.
    #   extract_context_vars: (tool_summaries: list, session_id, user_id)
    #       -> dict | None
    #       Fired (awaited) by ConversationService.save_turn_context_vars
    #       after an agent turn was saved, on every agent entry point (chat
    #       WS single-role + orchestrated, REST /api/chat/send).
    #       `tool_summaries` is the turn's successful tool results as
    #       `(tool_name, data)` pairs. A handler returns further
    #       per-conversation variables (e.g. current_release_id), merged over
    #       the YAML-extracted ones (config/context_extraction.yaml) and then
    #       bounded (public keys only, scalar values, size caps — see
    #       services/context_extractor.bound_context_vars) before they are
    #       stored and shown to the agent on the next turn. `user_id` is the
    #       WRITER: under auth what the handler returns lands in that user's
    #       own bucket and is shown only to that user's next turns (#1568).
    #   build_synthesis_context: (message, sub_results, lang) -> str | None
    #       Fired inside QueryOrchestrator._synthesize before the synth
    #       prompt is templated. Plugins return a text block that gets
    #       APPENDED to the collected sub-results before the synthesizer
    #       LLM sees it. Reva uses this to inject a <contacts> block so
    #       the synthesized prose can mention contact persons. First
    #       non-None result wins (deterministic ordering by registration).
    #   synthesis_prompt_override: (message, collected_data, lang) -> str | None
    #       Fired inside QueryOrchestrator._synthesize to let plugins
    #       fully replace the default synthesizer prompt template. Plugins
    #       return the FINAL TEMPLATED PROMPT (already formatted with
    #       message + collected_data), not a template. None defers to
    #       Renfield's default. First non-None result wins.
    "load_entity_patterns",
    "post_routing",
    "extend_orchestrator_roles",
    "pre_orchestration",
    "post_orchestration",
    "pre_sub_agent",
    "post_sub_agent",
    # Per-request tool filtering for the MAIN agent loop — fired by the
    # WebSocket chat handler right after AgentToolRegistry.create() and before
    # AgentService runs, with the classified role (and its `sub_intent`) in
    # scope. The orchestrator sub-agent path already has `pre_sub_agent`; this
    # is the symmetric seam for the single-role web-chat loop. Handlers receive
    # `registry`, `role`, `message` and may mutate `registry._tools` in place to
    # restrict the tool set (e.g. deterministic sub-intent → tool-set filtering).
    # Return value is ignored; exceptions are caught (run_hooks) so a faulty
    # filter degrades to the unfiltered registry rather than breaking the turn.
    "filter_agent_tools",
    # Role-specific system prompt for the MAIN agent loop — fired by
    # AgentService once per request (where the JSON system message is built),
    # with the classified `role` and `lang` in scope. A handler returns a
    # string to PREPEND to the system message (e.g. an edition's role-specific
    # prompt), or None. Renfield does not ship a handler; the default is
    # byte-identical. Symmetric, for the system prompt, to filter_agent_tools.
    "agent_system_prompt",
    "check_output",
    "extract_context_vars",
    "build_synthesis_context",
    "synthesis_prompt_override",
    # Sub-intent dispatch — fired by chat_handler after AgentRouter
    # classification when the matched role declares a sub_intent with a
    # ``dispatch: {type: handler, handler: <name>}`` config. Handlers
    # receive ``role: str, sub_intent: str, handler_name: str,
    # message: str, lang: str, session_id, user_id, user_name,
    # conversation_id, mcp_manager, ctx_vars`` and return either
    # ``{"handled": True, "answer": str, "card": dict | None,
    # "entry_mapping": list}`` to fully own the turn (bypassing the
    # orchestrator and agent loop) or ``None`` to decline. First
    # plugin returning ``handled=True`` wins. This is the web-chat
    # equivalent of the Teams transport's ``_DISPATCH_HANDLERS`` table.
    "dispatch_sub_intent",
    # Pre-MCP tool call rewrite — fired by ActionExecutor right before
    # ``MCPManager.execute_tool`` for any ``mcp.*`` intent. Handlers
    # receive ``intent: str, parameters: dict, user_id: int | None`` and
    # may return a ``dict`` to **replace** the parameters before the MCP
    # call, or ``None`` to leave them unchanged. **CHAINED** (since the
    # 2026-08 twin-guard hardening): handlers run in registration order and
    # each receives the CURRENT parameters — i.e. including earlier
    # handlers' rewrites — and a well-shaped dict result becomes the new
    # current parameters for the next handler and, ultimately, the call.
    # (The old first-dict-wins contract let any earlier plugin's repair
    # silently discard a later security rewrite.) Handlers must therefore
    # be idempotent and preserve keys they don't own. NOTE: a handler that
    # RAISES is skipped (logged) — a security-critical handler must be
    # exception-free by construction rather than rely on ordering.
    # Used by plugins to repair LLM tool calls and by the twin adapter's
    # self-access guard (host-resolved ``user_subject`` override).
    # Platform default (no handler) is a no-op.
    "pre_mcp_call",
    # Pre-MCP tool call gate — fired by ActionExecutor BEFORE
    # ``pre_mcp_call`` for any ``mcp.*`` intent. Handlers receive
    # ``intent: str, parameters: dict, user_id: int | None,
    # voice_originated: bool`` and return:
    #
    #   * ``None`` — defer to other handlers / platform (proceed normally)
    #   * ``{"abort": True, "user_response": <str | dict>}`` — skip the
    #     tool call. ``user_response`` is returned to the agent loop in
    #     the synthesized result (string in ``message`` for plain text,
    #     Adaptive Card dict in ``data`` for rich UI). The synthesized
    #     result has ``success=False, action_taken=False`` so the agent
    #     loop does NOT chain a follow-up tool call.
    #   * ``{"abort": False}`` — explicit allow (currently equivalent to
    #     None; reserved for future "force-allow over a later abort"
    #     semantics).
    #
    # Multi-handler resolution: ``run_hooks`` filters None and returns
    # all non-None contributions in registration order. ActionExecutor
    # iterates and short-circuits on the FIRST ``{"abort": True}`` —
    # later handlers' aborts are discarded silently. If you need to
    # observe later handlers' opinions even after an abort, do that
    # plumbing in your handler, not on the platform side.
    #
    # Ordering vs ``pre_mcp_call``: ``verify_tool_call`` runs FIRST.
    # The gate decides whether to execute at all; param repair is
    # wasted work if the call is going to be aborted, and an audit log
    # should record what the LLM intended (pre-rewrite), not the
    # platform-corrected version. If your ``pre_mcp_call`` handler
    # normalizes a field a ``verify_tool_call`` policy reads (e.g.
    # case-folding ``transition_issue.status``), the gate sees the
    # pre-normalized value. Plugin authors: either move the rewrite to
    # a different hook or write the policy against the LLM-shaped value.
    #
    # Failure semantics: handler exceptions are caught and logged via
    # ``run_hooks`` — a crashed handler returns no opinion and the call
    # proceeds. This is fail-OPEN at the platform layer. Plugins that
    # need fail-CLOSED semantics (e.g. BaFin/regulated tenants where a
    # crashed gate must not silently allow voice-destructive calls)
    # MUST add their own outer try/except inside the handler that
    # converts any exception to an abort sentinel.
    #
    # Platform default (no handler) is a no-op — proceeds to
    # ``pre_mcp_call`` and the MCP call as before.
    "verify_tool_call",
    # Obligations (deadlines) a plugin contributes that do not belong to a
    # document (#1748). PULL hook, asked per user by
    # services/obligation_plugin_sources.PluginObligationCollector — never via
    # run_hooks (each handler gets its own timeout). Register with
    # `register_obligation_source(source, handler)` from that module: a handler
    # speaks for exactly one source (the plugin's id, `[a-z][a-z0-9_-]{0,31}`).
    # `register_hook` RAISES for this event (`_DEDICATED_REGISTRATION` below) —
    # a handler without a source would never be asked, yet switch every
    # consumer on.
    # Kwargs: `user_id: int`, `today: date`. A handler returns a list of dicts
    # `{"key": str, "due": date | "YYYY-MM-DD", "title": str, "detail": str}`
    # (detail optional) — that user's COMPLETE open set from this plugin — or
    # None/[] for nothing open. On its own failure it must RAISE: an empty
    # answer makes the core forget that source's reminder ledger. Nothing is
    # stored: an item no longer returned is gone. `key` is the plugin's stable identity of the obligation
    # (`[A-Za-z0-9._:-]{1,128}`); reminders fire once per
    # (source, key, user, milestone). Title/detail are plain text and are
    # shown to `user_id` only. A handler that raises or takes longer than
    # HOOK_TIMEOUT_SECONDS is skipped and logged; a malformed item is dropped.
    # Consumers: deadline notifier, weekly digest, agenda route, .ics export.
    # NOT the calendar auto-push (its ledger is keyed on fact ids). Platform
    # default (no handler): nothing changes anywhere.
    "collect_obligations",
    # ---------- Turn privacy (services/turn_privacy.py) ----------
    # Declared ahead of their call sites; with TURN_PRIVACY_ENABLED=false
    # neither event is ever fired.
    #
    # Turn classification — fired once per conversational turn by
    # ``services.turn_privacy.open_turn`` (via ``run_hooks_with_errors``)
    # BEFORE retrieval, routing or any tool runs. Kwargs: ``turn:
    # TurnContext`` (the live per-turn object, shared by reference with
    # everything else in the turn), ``message: str``, ``user_id: int |
    # None``, ``session_id: str | None``, ``channel: str``, ``lang: str``.
    # Handlers return ``"private"``, ``"normal"`` or None (no opinion;
    # ``"unknown"`` counts as None).
    # Resolution: any ``"private"`` → the turn is private; every non-None
    # answer ``"normal"`` (at least one) → normal; otherwise unknown.
    # FAIL-CLOSED: a handler that RAISES, or returns anything else, makes
    # THIS turn private (not the conversation; nothing is persisted by the
    # classifier). A handler may also call ``turn.mark_private(source=...)``
    # itself. A classification that takes longer than
    # ``turn_privacy.CLASSIFY_TIMEOUT_SECONDS`` (5 s) is cancelled and makes
    # the turn private, the same as a raising handler — also when a handler
    # swallows the cancellation and answers late; no further handler starts
    # once the bound has run out. The handler sees the
    # user's message: it must not send it off the host — classify locally.
    # Register with ``local_only=True``; ``register_hook`` raises otherwise.
    "classify_turn",
    # Per-tool admission policy — fired at the tool seam (``ActionExecutor``)
    # before a tool runs, AFTER the host's own checks (flag, private turn vs.
    # host-local tools) and BEFORE ``verify_tool_call``. Kwargs: ``turn:
    # TurnContext | None``, ``intent: str`` (the tool name), ``parameters:
    # dict``, ``user_id: int | None``. Handlers return ``{"allow": bool,
    # "reason_code": str}`` or None (no opinion). Policies only TIGHTEN:
    # ``allow: False`` refuses, ``allow: True`` never overrides a host
    # refusal or another policy's refusal. FAIL-CLOSED: a handler that
    # raises refuses the tool (``run_hooks_with_errors``). A handler may
    # call ``turn.mark_private(source=...)``; the host re-checks the
    # private-turn rule after the policies ran. ``reason_code`` is a short
    # code for logs and the refusal text, never content. The parameters carry
    # the turn's content: register with ``local_only=True``;
    # ``register_hook`` raises otherwise.
    "tool_policy",
})

HookFn = Callable[..., Coroutine[Any, Any, Any]]

_hooks: dict[str, list[HookFn]] = defaultdict(list)


# (event, fn) -> priority for handlers registered with a non-default priority.
# Kept OUTSIDE _hooks so the list representation (and every test doing
# `_hooks[event].remove(fn)`) stays untouched; a stale entry after a direct
# list removal is harmless (keyed by fn identity, re-registration overwrites).
_hook_priorities: dict[tuple[str, int], int] = {}

# (event, fn) -> fn for handlers registered with ``local_only=True``. Kept
# beside _hook_priorities for the same reason. The value holds the function
# itself so ``is_local_only`` can check identity: a bare ``id(fn)`` key could
# be reused by a different function after the first one is garbage-collected,
# and a stale "local" mark is the fail-OPEN direction for a privacy filter.
_hook_local_only: dict[tuple[str, int], HookFn] = {}

# Events with a registration function of their own, which records something
# register_hook cannot (the source a handler speaks for). A handler registered
# past it would count as "a plugin is there" without ever being asked, so
# register_hook refuses these events and names the function to use. The value
# is only that name: this module imports nothing from the services.
_DEDICATED_REGISTRATION: dict[str, str] = {
    "collect_obligations": "services.obligation_plugin_sources.register_obligation_source",
}

_clear_callbacks: list[Callable[[], None]] = []

# Events whose handlers receive the turn's content by contract (the message,
# a tool's parameters) on turns that may be private. A handler that sends that
# content off the host would defeat the feature, so register_hook refuses an
# unmarked handler for these events — at plugin load, not on the first turn.
_LOCAL_ONLY_REQUIRED: frozenset[str] = frozenset({"classify_turn", "tool_policy"})


def register_hook(
    event: str, fn: HookFn, *, priority: int = 0, local_only: bool = False,
) -> None:
    """Register an async callback for *event*. Raises ValueError for unknown events.

    ``priority`` orders handlers for callers that consume them via
    ``get_hook_handlers`` (higher runs LATER; ties keep registration order).
    Security handlers that must have the last word in a CHAINED consumer
    (e.g. the self-access guard on ``pre_mcp_call``) register with a
    high priority so no later-loaded plugin can sit behind them by accident.
    ``run_hooks`` deliberately ignores priority (its results are unordered
    contributions, not a chain).

    ``local_only`` declares that the handler keeps everything it receives on
    this host (no network egress with the kwargs' content). On a private turn
    only handlers marked this way are meant to receive content; query it with
    ``is_local_only``. The mark is stored only — dispatch does not read it yet.
    For the events in ``_LOCAL_ONLY_REQUIRED`` (``classify_turn``,
    ``tool_policy``) the mark is mandatory: an unmarked handler raises.
    """
    if event not in HOOK_EVENTS:
        raise ValueError(f"Unknown hook event {event!r}. Valid: {sorted(HOOK_EVENTS)}")
    if event in _DEDICATED_REGISTRATION:
        raise ValueError(
            f"Hook event {event!r} is not registered with register_hook: "
            f"use {_DEDICATED_REGISTRATION[event]}"
        )
    if event in _LOCAL_ONLY_REQUIRED and not local_only:
        raise ValueError(
            f"Hook event {event!r} receives the turn's content: register the "
            f"handler with local_only=True (it must keep the content on this host)"
        )
    _append_hook(event, fn, priority, local_only)


def _append_hook(
    event: str, fn: HookFn, priority: int = 0, local_only: bool = False,
) -> None:
    _hooks[event].append(fn)
    if priority:
        _hook_priorities[(event, id(fn))] = priority
    if local_only:
        _hook_local_only[(event, id(fn))] = fn
    else:
        # A re-registration without the mark must not inherit an old one.
        _hook_local_only.pop((event, id(fn)), None)
    logger.debug(f"Hook registered: {event} → {getattr(fn, '__qualname__', repr(fn))}")


def _register_dedicated_hook(event: str, fn: HookFn) -> None:
    """Entry for the registration function named in ``_DEDICATED_REGISTRATION``
    — the only caller. Everybody else gets the refusal of ``register_hook``."""
    if event not in _DEDICATED_REGISTRATION:
        raise ValueError(f"Hook event {event!r} has no dedicated registration")
    _append_hook(event, fn)


def on_clear_hooks(reset: Callable[[], None]) -> None:
    """Have ``clear_hooks`` also call ``reset`` — for a module that keeps state
    next to the registry (the source of each obligation handler)."""
    if reset not in _clear_callbacks:
        _clear_callbacks.append(reset)


def is_local_only(event: str, fn: HookFn) -> bool:
    """True if *fn* is currently registered for *event* with ``local_only=True``.

    False for an unmarked handler, for a handler registered for a different
    event only, and for a handler no longer registered (fail-closed: an
    unknown handler is treated as one that may send content off the host).
    """
    return (
        _hook_local_only.get((event, id(fn))) is fn
        and fn in _hooks.get(event, [])
    )


async def run_hooks(event: str, **kwargs: Any) -> list[Any]:
    """Run all hooks for *event*, return non-None results. Never raises.

    Handler exceptions are caught and logged with full traceback at warning
    level; the result list contains only successful, non-None contributions.
    Callers cannot distinguish "no handler registered" from "handler crashed"
    via the return value alone — use ``run_hooks_with_errors`` when the
    distinction matters (e.g. fail-closed gates like ``check_output``).
    """
    results: list[Any] = []
    for fn in _hooks.get(event, []):
        try:
            result = await fn(**kwargs)
            if result is not None:
                results.append(result)
        except Exception as e:
            logger.warning(
                f"Hook {getattr(fn, '__qualname__', repr(fn))} failed for {event}"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )
    return results


async def run_hooks_with_errors(
    event: str, **kwargs: Any,
) -> tuple[list[Any], list[tuple[HookFn, BaseException]]]:
    """Like ``run_hooks`` but also returns a list of (handler, exception) pairs.

    Use this for fail-closed semantics: when a handler crash means the
    caller should refuse the operation rather than silently degrade. The
    GDPR ``check_output`` gate is the canonical example — a redactor crash
    must not cause unredacted text to ship.

    Failures are still logged at warning level via the same path as
    ``run_hooks``; this only changes whether the caller can observe them.
    """
    return await _collect_with_errors(event, None, kwargs)


async def run_hooks_with_errors_until(
    event: str, deadline: float, **kwargs: Any,
) -> tuple[list[Any], list[tuple[HookFn, BaseException]]]:
    """Like ``run_hooks_with_errors``, but starts no further handler once the
    running loop's clock (``loop.time()``) has reached *deadline*.

    For a caller that bounds a whole round: a handler that swallows the
    cancellation of an outer ``asyncio.wait_for`` and returns would otherwise
    let the remaining handlers run without any bound. Handlers that were not
    started are simply missing from the results; the caller must check the
    clock itself to tell an expired round from a complete one.
    """
    return await _collect_with_errors(event, deadline, kwargs)


async def _collect_with_errors(
    event: str, deadline: float | None, kwargs: dict[str, Any],
) -> tuple[list[Any], list[tuple[HookFn, BaseException]]]:
    results: list[Any] = []
    errors: list[tuple[HookFn, BaseException]] = []
    loop = asyncio.get_running_loop() if deadline is not None else None
    for fn in _hooks.get(event, []):
        if loop is not None and loop.time() >= deadline:
            break
        try:
            result = await fn(**kwargs)
            if result is not None:
                results.append(result)
        except Exception as e:
            errors.append((fn, e))
            logger.warning(
                f"Hook {getattr(fn, '__qualname__', repr(fn))} failed for {event}"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )
    return results, errors


def has_hook(event: str) -> bool:
    """True if at least one handler is registered for *event*.

    Lets a caller distinguish "no consumer registered" from "consumer
    registered but returned nothing" — `run_hooks` collapses both to an empty
    list. `/auth/login` uses this for the standalone legacy-fallback decision
    (see the post_authenticate contract).
    """
    return bool(_hooks.get(event))


def is_hook_registered(event: str, fn: HookFn) -> bool:
    """True if *fn* is already registered for *event*.

    Handler-level companion to `has_hook` (which is event-level only). Lets a
    caller register idempotently — needed where the same registration may run
    from more than one entry point in a single process (e.g. the document
    ingest hooks, registered by both the API lifecycle and the worker startup
    via services/document_ingest_hooks.py). Keeps the internal `_hooks`
    representation private to this module.
    """
    return fn in _hooks.get(event, [])


def get_hook_handlers(event: str) -> list[HookFn]:
    """Snapshot of the registered handlers for *event*, sorted by priority
    (ascending — higher priority runs LATER), ties in registration order.

    For callers that must CHAIN handler results (feed each handler the
    previous handler's output — e.g. the ``pre_mcp_call`` parameter rewrite),
    which ``run_hooks``' same-kwargs-for-all model cannot express. Returns a
    copy; the internal registry stays private to this module.
    """
    handlers = _hooks.get(event, [])
    return sorted(
        handlers, key=lambda fn: _hook_priorities.get((event, id(fn)), 0)
    )


def clear_hooks() -> None:
    """Remove all registered hooks. Used for test isolation."""
    _hooks.clear()
    _hook_priorities.clear()
    _hook_local_only.clear()
    for reset in _clear_callbacks:
        reset()
