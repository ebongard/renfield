"""
Application lifecycle management for Renfield AI Assistant.

This module handles:
- Startup initialization (database, services)
- Background task management
- Graceful shutdown with device notification
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from loguru import logger

from services.database import AsyncSessionLocal, init_db
from services.ollama_service import OllamaService
from services.task_queue import TaskQueue
from utils.config import settings
from utils.log_safety import error_text_without_content, frames_without_content

if TYPE_CHECKING:
    from fastapi import FastAPI

# Track background tasks for graceful shutdown
_startup_tasks: list[asyncio.Task] = []


def _spawn_periodic_task(
    *,
    name: str,
    interval: int,
    work: Callable[[], Awaitable[None]],
    started_msg: str,
    run_at_boot: bool = False,
) -> None:
    """Spawn a fire-and-forget background task that runs ``work`` every
    ``interval`` seconds.

    Contract:
      - ``work`` is a no-arg async callable invoked once per tick.
      - ``CancelledError`` terminates the loop cleanly on shutdown.
      - Any other exception is logged at WARNING and the loop continues
        — transient DB hiccups must not kill the scheduler permanently.
      - The created task is appended to ``_startup_tasks`` so the
        graceful-shutdown path can cancel it.
      - ``started_msg`` is logged at INFO on spawn so log aggregation
        sees the same "X scheduler started" line as before this helper
        existed.
      - ``run_at_boot`` (opt-in): run one tick promptly after spawn,
        BEFORE the first ``sleep(interval)``, then fall into the normal
        cadence. Required for schedulers whose ``interval`` is on the
        order of (or longer than) the pod's lifetime: the plain
        sleep-then-work loop fires its first tick ``interval`` seconds
        after boot and the timer resets on every restart, so a pod that
        recycles more often than ``interval`` NEVER runs the work (#678).
        Leave False for short-interval schedulers — they reach their
        first real tick well within a normal pod lifetime.

    Gates (``settings.X_enabled``) are the caller's responsibility — they
    decide whether the scheduler runs AT ALL, distinct from the loop
    body which decides what work happens per tick.
    """
    async def _loop() -> None:
        if run_at_boot:
            try:
                await work()
            # CancelledError (BaseException, not Exception) is intentionally
            # NOT caught here: a shutdown cancel during the boot tick should
            # propagate so the task settles as cancelled, same as the loop
            # below. Only a genuine work() failure is logged and swallowed,
            # so a transient boot-run error still falls into the interval
            # loop instead of disabling the scheduler.
            except Exception as e:
                logger.warning(f"{name} failed (boot run): {error_text_without_content(e)}")
        while True:
            try:
                await asyncio.sleep(interval)
                await work()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"{name} failed: {error_text_without_content(e)}")

    task = asyncio.create_task(_loop())
    _startup_tasks.append(task)
    logger.info(started_msg)


async def _init_database():
    """Initialize database and run migrations."""
    await init_db()
    logger.info("✅ Database initialised")


async def _reconcile_credentials_boot():
    """Self-heal DB-stored integration tokens from their authoritative Secret
    source at boot (services/credential_reconciler). No-op unless a token diverged
    (e.g. after a DB wipe). Never blocks startup."""
    try:
        from services.credential_reconciler import reconcile_credentials

        await reconcile_credentials()
    except Exception as e:
        logger.warning(f"credential-reconciler boot pass failed: {error_text_without_content(e)}")


_KB_SHARES_CHECK_TIMEOUT_S = 30.0


async def _warn_uncovered_kb_shares() -> None:
    """Boot warning for the #1446 precondition: a KB share comes ONLY from
    ``kb_shares``. A legacy per-document grant whose (KB, user) pair has no row
    there no longer gives KB level -- the grantee lost the KB in his list and
    every KB-level right until ``bin/backfill_kb_shares.py`` has run. Counts only;
    never acts (suspicious pairs need the owner's decision). Auth off: no-op.

    The query is quadratic in the legacy grants while the backfill has not run,
    so it is bounded (``_KB_SHARES_CHECK_TIMEOUT_S``) and runs off the startup
    path (:func:`_schedule_kb_shares_warning`)."""
    if not settings.auth_enabled:
        return
    try:
        from services.kb_shares_service import uncovered_legacy_pairs

        async def _check():
            async with AsyncSessionLocal() as db_session:
                return await uncovered_legacy_pairs(db_session)

        pairs = await asyncio.wait_for(_check(), _KB_SHARES_CHECK_TIMEOUT_S)
        if pairs.clean or pairs.suspicious:
            logger.warning(
                f"⚠️  kb_shares: {len(pairs.clean)} legacy (KB, user) pair(s) without a "
                f"kb_shares row and {len(pairs.suspicious)} suspicious pair(s) awaiting the "
                "owner -- those grantees have no KB-level access. Run "
                "bin/backfill_kb_shares.py (dry run first)."
            )
    except TimeoutError:
        logger.warning(
            f"kb_shares precondition check failed: no answer within "
            f"{_KB_SHARES_CHECK_TIMEOUT_S:.0f}s -- run bin/backfill_kb_shares.py (dry run)"
        )
    except Exception as e:
        logger.warning(f"kb_shares precondition check failed: {error_text_without_content(e)}")


def _schedule_kb_shares_warning() -> None:
    """Run :func:`_warn_uncovered_kb_shares` in the background: a warning must
    not hold up the startup. Tracked in ``_startup_tasks`` (cancelled on
    shutdown); the coroutine logs its own failures."""
    _startup_tasks.append(asyncio.create_task(_warn_uncovered_kb_shares()))


async def _init_auth():
    """Initialize authentication system with default roles and admin user."""
    # The admin password is an API-only secret: checked here, where it is
    # used, not in every worker that builds Settings.
    settings.warn_on_api_changeme_defaults()
    try:
        from services.auth_service import ensure_admin_user, ensure_default_roles

        async with AsyncSessionLocal() as db_session:
            # Ensure default roles exist
            roles = await ensure_default_roles(db_session)
            logger.info(f"✅ Auth roles initialised: {[r.name for r in roles]}")

            # Ensure default admin user exists (only if no users exist)
            admin = await ensure_admin_user(db_session)
            if admin:
                logger.warning(
                    f"⚠️  Default admin created: '{admin.username}' - "
                    f"CHANGE THE PASSWORD IMMEDIATELY!"
                )
    except Exception as e:
        logger.error(f"❌ Auth initialisation failed: {type(e).__name__}: {error_text_without_content(e)}")
        logger.error(f"at {frames_without_content(e)}")


async def _init_ollama(app: "FastAPI") -> OllamaService:
    """Initialize Ollama service and ensure model is loaded."""
    ollama = OllamaService()
    await ollama.ensure_model_loaded()
    app.state.ollama = ollama
    logger.info("✅ Ollama service ready")
    return ollama


async def _init_task_queue(app: "FastAPI") -> TaskQueue:
    """Initialize the task queue."""
    task_queue = TaskQueue()
    app.state.task_queue = task_queue
    logger.info("✅ Task queue ready")
    return task_queue


def _schedule_whisper_preload():
    """Schedule Whisper model preloading in background."""
    try:
        from api.websocket import get_whisper_service

        async def preload_whisper():
            """Load Whisper model in background."""
            try:
                whisper_service = get_whisper_service()
                whisper_service.load_model()
                logger.info("✅ Whisper service ready (STT enabled)")
            except Exception as e:
                logger.warning(f"⚠️  Whisper could not be preloaded: {error_text_without_content(e)}")
                logger.warning("💡 Speech input will be loaded on first use")

        task = asyncio.create_task(preload_whisper())
        _startup_tasks.append(task)
    except Exception as e:
        logger.warning(f"⚠️  Whisper preloading failed: {error_text_without_content(e)}")


def _schedule_reminder_checker():
    """Start the periodic reminder checker (Phase 3b)."""
    if not settings.proactive_reminders_enabled:
        return

    async def _tick():
        from services.reminder_service import check_due_reminders
        await check_due_reminders()

    _spawn_periodic_task(
        name="Reminder check",
        interval=settings.proactive_reminder_check_interval,
        work=_tick,
        started_msg=(
            f"✅ Reminder Checker gestartet "
            f"(interval={settings.proactive_reminder_check_interval}s)"
        ),
    )


def _schedule_kiosk_weather_refresh(app):
    """Backend-internal weather refresher → PUSHES a ``weather_updated`` delta to
    the kiosk hub when the reading changes.

    This is the §1.6-sanctioned exception to the no-polling rule: Open-Meteo has
    no push, so a backend timer refreshes the external cache at the TTL cadence
    and streams new values to the wall displays — the kiosk's browser never polls
    our API for weather. Diff-gated in ``refresh_and_push_kiosk_weather`` so a
    tick that produces the same reading stays silent. Gated on weather being on
    AND a kiosk location configured; a no-op otherwise.
    """
    location = (settings.kiosk_weather_location or "").strip()
    if not settings.weather_enabled or not location:
        return

    from api.websocket.kiosk_data import _WEATHER_TTL_SECONDS

    async def _tick():
        from api.websocket.kiosk_data import refresh_and_push_kiosk_weather
        from api.websocket.kiosk_handler import _kiosk_clients

        # No wall display connected → skip the external MCP round-trip nobody
        # would consume (the broadcast would no-op anyway).
        if not _kiosk_clients:
            return
        mgr = getattr(app.state, "mcp_manager", None)
        if mgr is None:
            return
        await refresh_and_push_kiosk_weather(mgr)

    _spawn_periodic_task(
        name="Kiosk weather refresh",
        interval=_WEATHER_TTL_SECONDS,
        work=_tick,
        started_msg=(
            f"Kiosk weather refresher gestartet "
            f"(interval={_WEATHER_TTL_SECONDS}s, location={location})"
        ),
    )


def _schedule_kiosk_internal_health_refresh(app):
    """Backend-internal refresher → PUSHES an ``internal_health_changed`` delta to
    the kiosk hub when a knowledge/presence/media verdict changes.

    Same no-poll model as the weather refresher: the backing state (enrollment/
    auth, ingest worker liveness, Redis queue depth) has no push of its own, so a
    backend timer recomputes it and streams only actual changes to the wall
    displays — the kiosk browser never polls. Diff-gated in
    ``refresh_and_push_internal_health``; skipped when no wall display is
    connected so it does no work nobody would consume.
    """
    from api.websocket.kiosk_data import _INTERNAL_HEALTH_REFRESH_SECONDS

    async def _tick():
        from api.websocket.kiosk_data import refresh_and_push_internal_health
        from api.websocket.kiosk_handler import _kiosk_clients

        if not _kiosk_clients:
            return
        await refresh_and_push_internal_health()

    _spawn_periodic_task(
        name="Kiosk internal-health refresh",
        interval=_INTERNAL_HEALTH_REFRESH_SECONDS,
        work=_tick,
        started_msg=(
            f"Kiosk internal-health refresher gestartet "
            f"(interval={_INTERNAL_HEALTH_REFRESH_SECONDS}s)"
        ),
    )


def _schedule_kiosk_peer_status_refresh(app):
    """Backend-internal refresher → PUSHES a ``peer_status_changed`` delta to the
    kiosk hub when federation-peer reachability changes.

    Same no-poll model as the weather + internal-health refreshers: peer
    ``last_seen_at`` has no push of its own, so a backend timer recomputes
    reachability and streams only actual changes to the wall displays. Diff-gated
    in ``refresh_and_push_peer_status``; skipped when no wall display is connected.

    With ``federation_reachability_enabled`` the same tick first runs a probe
    round (``services.federation_reachability.probe_due_peers``): a signed ping
    to each pairing whose stored result is older than the probe interval. That
    IS a periodic check -- every 5 minutes per pairing -- and a sanctioned
    exception to the no-polling rule (approved by the owner, 2026-11-14):
    whether another instance is reachable cannot be known without asking it.
    Its bounds are in `.claude/rules/kiosk.md`. It is consumer-gated: it runs
    only while a wall display is connected, like everything else here, so with
    nobody watching no ping leaves the instance.
    """
    from api.websocket.kiosk_data import _PEER_STATUS_REFRESH_SECONDS

    async def _tick():
        from api.websocket.kiosk_data import probe_and_push_peer_status
        from api.websocket.kiosk_handler import _kiosk_clients

        if not _kiosk_clients:
            return
        await probe_and_push_peer_status()

    _spawn_periodic_task(
        name="Kiosk peer-status refresh",
        interval=_PEER_STATUS_REFRESH_SECONDS,
        work=_tick,
        started_msg=(
            f"Kiosk peer-status refresher gestartet "
            f"(interval={_PEER_STATUS_REFRESH_SECONDS}s)"
        ),
    )


def _schedule_user_events_subscriber(app):
    """Start the ONE per-pod Redis subscriber that fans per-user events out to
    local ``/ws/user`` sockets. Dark when the feature is off. Persistent loop
    (like the notification poller), tracked in ``_startup_tasks`` → cancelled on
    shutdown; the shared Redis client is closed separately via ``close_redis()``.
    """
    if not settings.user_events_enabled:
        return

    async def subscriber_main():
        from services.redis_client import get_redis
        from services.user_events import run_user_events_subscriber

        await run_user_events_subscriber(
            get_redis(),
            coalesce_window_seconds=settings.user_events_coalesce_window_seconds,
        )

    task = asyncio.create_task(subscriber_main())
    _startup_tasks.append(task)
    logger.info("User-events subscriber scheduled (/ws/user)")


def _schedule_notification_poller(app):
    """Start the MCP notification poller for servers with notifications enabled."""
    if not settings.notification_poller_enabled:
        return
    if not getattr(app.state, "mcp_manager", None):
        return

    async def poller_main():
        from services.notification_poller import NotificationPollerService

        poller = NotificationPollerService(app.state.mcp_manager)
        app.state.notification_poller = poller
        await poller.start()

    task = asyncio.create_task(poller_main())
    _startup_tasks.append(task)
    logger.info("Notification Poller scheduled")


def _schedule_telephony_client():
    """Start the telephony client (#1650): one outbound WebSocket to the gateway,
    call events by push. Dark when the feature is off; tracked in
    ``_startup_tasks`` → cancelled on shutdown."""
    if not settings.telephony_enabled:
        return

    async def telephony_main():
        from services.telephony_client import run_telephony_client

        await run_telephony_client()

    task = asyncio.create_task(telephony_main())
    _startup_tasks.append(task)
    logger.info("Telephony client scheduled")

    if settings.voicemail_transcript_enabled:
        # #1669: the transcript loop; every replica runs one (SKIP LOCKED claim).
        async def voicemail_main():
            from services.voicemail_transcript import run_voicemail_transcripts

            await run_voicemail_transcripts()

        _startup_tasks.append(asyncio.create_task(voicemail_main()))
        logger.info("Voicemail transcript loop scheduled")

    if settings.telephony_fax_enabled:
        # #1677: the fax filing loop; every replica runs one (SKIP LOCKED claim).
        async def fax_main():
            from services.telephony_fax import run_fax_jobs

            await run_fax_jobs()

        _startup_tasks.append(asyncio.create_task(fax_main()))
        logger.info("Fax filing loop scheduled")


async def _init_mcp(app: "FastAPI"):
    """Initialize MCP client connections to external tool servers."""
    if not settings.mcp_enabled:
        app.state.mcp_manager = None
        logger.info("MCP client disabled")
        return

    try:
        from services.intent_registry import intent_registry
        from services.mcp_client import MCPManager

        manager = MCPManager()
        manager.load_config(settings.mcp_config_path)
        await manager.connect_all()

        # Load DB-persisted tool overrides and re-filter servers
        async with AsyncSessionLocal() as db_session:
            await manager.load_tool_overrides(db_session)
        for server_name in manager._servers:
            manager._refilter_server(server_name)

        await manager.start_refresh_loop()
        app.state.mcp_manager = manager

        # Register MCP tools with IntentRegistry for visibility in admin UI
        mcp_tools = manager.get_all_tools()
        tool_dicts = [
            {
                "intent": tool.namespaced_name,
                "description": tool.description,
                "server": tool.server_name,
                "input_schema": tool.input_schema,
            }
            for tool in mcp_tools
        ]
        intent_registry.set_mcp_tools(tool_dicts)

        # Pass bilingual examples from YAML config to intent registry
        mcp_examples = manager.get_server_examples()
        intent_registry.set_mcp_examples(mcp_examples)

        # Pass prompt_tools filter from YAML config
        prompt_tools = manager.get_prompt_tools_config()
        intent_registry.set_mcp_prompt_tools(prompt_tools)

        logger.info(f"✅ MCP client ready: {len(mcp_tools)} tools registered")

        # Federation peer registry (F3c) — register paired PeerUsers as
        # virtual FEDERATION-transport MCP servers so the agent loop sees
        # `mcp.peer_<id>.query_brain` alongside every other MCP tool.
        # Non-fatal on failure: an empty peer list or schema-migration-
        # not-yet-applied DB should not block backend startup.
        try:
            from services.peer_mcp_registry import sync_peers
            async with AsyncSessionLocal() as peer_session:
                await sync_peers(manager, peer_session)
        except Exception as peer_error:
            logger.warning(
                f"Federation peer registry sync skipped at startup: {error_text_without_content(peer_error)}"
            )
    except Exception as e:
        logger.error(f"MCP client could not be initialised: {type(e).__name__}: {error_text_without_content(e)}")
        logger.error(f"at {frames_without_content(e)}")
        app.state.mcp_manager = None



async def _report_internal_tools_without_a_role(mcp_manager) -> None:
    """One start-up line naming the internal tools no role lists.

    Some are meant to be reachable from any turn (memories, contacts); a
    tool that was added without its role entry shows up in the same list.
    Never fatal: the list is a report, the instance starts either way.
    """
    try:
        from services.agent_tools import AgentToolRegistry
        from services.tool_areas import internal_tools_without_a_role

        registry = await AgentToolRegistry.create(mcp_manager=mcp_manager)
        unlisted = internal_tools_without_a_role(registry.get_tool_names())
        if unlisted:
            logger.warning(
                "Internal tools listed by no role in agent_roles.yaml "
                "(reachable only on a turn without one area): {}", unlisted,
            )
    except Exception as e:
        logger.warning(f"Could not check internal tools against the roles: {type(e).__name__}")

async def _init_agent_router(app: "FastAPI"):
    """Initialize the Agent Router with role definitions."""
    if not settings.agent_enabled:
        app.state.agent_router = None
        app.state.agent_roles_config = None
        logger.info("Agent router disabled (agent_enabled=false)")
        return

    try:
        from services.agent_router import AgentRouter, load_roles_config

        roles_config = load_roles_config(settings.agent_roles_path)
        if not roles_config:
            logger.warning(f"Agent roles config empty or not found: {settings.agent_roles_path}")
            app.state.agent_router = None
            app.state.agent_roles_config = None
            return

        mcp_manager = getattr(app.state, 'mcp_manager', None)
        router = AgentRouter(
            roles_config,
            mcp_manager=mcp_manager,
            classify_timeout=settings.agent_router_timeout,
        )
        app.state.agent_router = router
        app.state.agent_roles_config = roles_config
        logger.info(f"✅ Agent router ready: {len(router.roles)} roles")

        # Initialize Semantic Router for fast classification
        if settings.semantic_router_enabled if hasattr(settings, 'semantic_router_enabled') else True:
            try:
                from services.semantic_router import SemanticRouter
                sr = SemanticRouter(
                    threshold=getattr(settings, 'semantic_router_threshold', 0.75)
                )
                await sr.initialize(router.roles)
                router.set_semantic_router(sr)
            except Exception as e:
                logger.warning(f"SemanticRouter init failed (non-fatal): {error_text_without_content(e)}")

        # Load entity patterns for context-aware routing
        try:
            from services.reference_resolver import compile_patterns, load_entity_patterns
            from utils.hooks import run_hooks

            base_patterns = load_entity_patterns()
            # Let plugins extend patterns
            hook_results = await run_hooks("load_entity_patterns")
            for plugin_patterns in (hook_results or []):
                if isinstance(plugin_patterns, dict):
                    for domain, cfg in plugin_patterns.items():
                        if domain in base_patterns:
                            existing = base_patterns[domain].get("patterns", [])
                            new = cfg.get("patterns", []) if isinstance(cfg, dict) else []
                            base_patterns[domain]["patterns"] = existing + new
                        else:
                            base_patterns[domain] = cfg
            compile_patterns(base_patterns)
        except Exception as e:
            logger.debug(f"Entity patterns not loaded (non-fatal): {error_text_without_content(e)}")
    except Exception as e:
        logger.error(f"❌ Agent router could not be initialised: {type(e).__name__}: {error_text_without_content(e)}")
        logger.error(f"at {frames_without_content(e)}")
        app.state.agent_router = None
        app.state.agent_roles_config = None


async def _cancel_startup_tasks():
    """Cancel any pending startup tasks."""
    for task in _startup_tasks:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


# `_notify_devices_shutdown` moved to ha_glue/bootstrap.py; ha_glue's
# `shutdown` hook handler now broadcasts the server_shutdown message
# to connected devices.


# Startup-plugin load outcomes, keyed by spec ("module:callable"). Populated by
# _load_one_plugin so health surfaces (the kiosk) can tell a plugin that FAILED
# to load apart from one that simply registered nothing — the two were
# indistinguishable before (a failed plugin just silently never called
# register_hook). Read via get_plugin_status()/failed_plugins().
_plugin_status: dict[str, dict[str, object]] = {}


def get_plugin_status() -> dict[str, dict[str, object]]:
    """Snapshot of startup-plugin load outcomes: spec → {ok, error}."""
    return dict(_plugin_status)


def failed_plugins() -> list[str]:
    """Specs whose module failed to load (ok=False)."""
    return [spec for spec, st in _plugin_status.items() if not st.get("ok")]


class PluginLoadError(RuntimeError):
    """A configured startup plugin failed to load while ``PLUGIN_REQUIRED`` is on."""


async def _load_one_plugin(spec: str):
    """Load and invoke a single plugin spec.

    Format: "package.module:callable" — the callable receives no args
    and is expected to call register_hook() for the events it cares about.
    A failing plugin is logged and swallowed here, and the outcome is recorded
    in _plugin_status so health surfaces can flag it. Whether a failure stops
    startup is decided by the caller (_load_plugin_module, PLUGIN_REQUIRED).
    """
    try:
        # One implementation for the API startup and the migration CLI. It also
        # rolls back what the plugin registered (permissions, page, migration
        # chain) when its callable raises: a plugin that failed to load
        # contributes nothing.
        from utils.plugin_registry import load_plugin_spec

        await load_plugin_spec(spec)

        _plugin_status[spec] = {"ok": True, "error": None}
        logger.info(f"Plugin module loaded: {spec}")
    except Exception as e:
        _plugin_status[spec] = {
            "ok": False, "error": f"{type(e).__name__}: {error_text_without_content(e)}"}
        logger.error(
            f"Failed to load plugin module: {spec}"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )


async def _restrict_roles_to_registered_tools(app: "FastAPI") -> None:
    """Drop the agent roles whose `requires_tools` are not registered.

    Runs once the plugins are loaded: they register their `register_tools`
    hook in `_load_plugin_module`, which comes AFTER `_init_agent_router`, so
    the router cannot know the plugin tools when it is built. One full registry
    (every MCP server, every internal tool, every hook) is built here and its
    names decide. A failing registration drops every role that requires tools
    (fail-closed): such a role is offered only when its tools are proven there.
    """
    router = getattr(app.state, "agent_router", None)
    if router is None:
        return
    try:
        from services.agent_tools import AgentToolRegistry

        registry = await AgentToolRegistry.create(mcp_manager=getattr(app.state, "mcp_manager", None))
        registered = registry.get_tool_names()
    except Exception as e:
        logger.error(
            "Agent tool registry could not be built — roles that require tools are not offered"
            f": {type(e).__name__}: {error_text_without_content(e)}"
        )
        registered = []
    dropped = router.restrict_to_registered_tools(registered)
    if dropped:
        logger.info(f"Agent roles not offered (required tools missing): {', '.join(dropped)}")


async def _load_plugin_module():
    """Load all configured startup plugins.

    Sources, in order: settings.plugin_module (singular, backward-compat) then
    settings.plugin_modules (a comma-separated list of "module:callable"
    entries). Entries are deduped so the same spec is invoked only once even if
    it appears in both. Each is loaded independently — one failing plugin is
    logged and skipped.

    With ``settings.plugin_required`` on, every spec is still attempted (so the
    log names all failures, not just the first), and then a PluginLoadError
    naming the failed specs is raised: lifespan aborts and the process never
    becomes ready. Off (default), a failure never crashes startup.

    The flag judges the load step of the specs that ARE configured. No spec
    configured means nothing to require, so nothing fails. A spec without a
    callable ("package.module") counts as loaded once the import succeeds.
    """
    from utils.plugin_registry import configured_plugin_specs

    specs = configured_plugin_specs(settings.plugin_module, settings.plugin_modules)

    for spec in specs:
        await _load_one_plugin(spec)

    if not settings.plugin_required:
        return
    # Judged over the specs of THIS call, not the module-wide record.
    failed = [
        f"{spec} ({_plugin_status[spec].get('error')})"
        for spec in specs
        if not _plugin_status.get(spec, {}).get("ok")
    ]
    if failed:
        # Not called `message`: in this backend that name means the chat
        # message, and the log-content check (test_log_content_structure)
        # rightly treats it as user content. This is specs and error types.
        failure = "PLUGIN_REQUIRED is set and a startup plugin failed to load: " + "; ".join(failed)
        logger.critical(f"🛑 {failure} — aborting startup")
        raise PluginLoadError(failure)


async def _init_paperless_audit(app: "FastAPI") -> None:
    """Mount the Paperless audit REST router + start its service, from PLATFORM CORE.

    The audit code lives under ``ha_glue/`` for historical packaging reasons, but it
    needs no Home Assistant — only the Paperless MCP + ``paperless_audit_enabled``.
    Mounting it here (not inside the ha_glue plugin) makes it available on HA-less
    instances (e.g. the business/xidra deploy that never loads ha_glue), which is
    where it previously 404'd. This is the SINGLE owner of the mount — the ha_glue
    plugin no longer mounts it, so there is no double-include on HA deploys.

    Gated: no-op unless ``paperless_audit_enabled`` AND the Paperless MCP server is
    configured. Stores the service on ``app.state.paperless_audit`` for the shutdown
    path. Best-effort — a failure here must not break startup.
    """
    try:
        from ha_glue.utils.config import ha_glue_settings

        if not ha_glue_settings.paperless_audit_enabled:
            return
        mcp_manager = getattr(app.state, "mcp_manager", None)
        if not mcp_manager or not mcp_manager.has_server("paperless"):
            logger.info("Paperless MCP not configured — audit disabled")
            return

        from ha_glue.api.routes.paperless_audit import router as audit_router
        from ha_glue.services.paperless_audit_service import PaperlessAuditService
        from services.database import AsyncSessionLocal

        app.include_router(audit_router)
        audit_service = PaperlessAuditService(
            mcp_manager=mcp_manager, db_factory=AsyncSessionLocal
        )
        app.state.paperless_audit = audit_service
        await audit_service.start()
        logger.info("✅ Paperless Audit: routes mounted + service started (platform-core)")
    except Exception as e:
        logger.warning(
            "Paperless audit init failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )


async def _setup_task_engine(app):
    """Start the Scheduled Tasks engine (#1137, docs/design/scheduled-tasks.md).

    One-time boot work (register handlers, seed built-ins ON CONFLICT DO NOTHING,
    boot-force run_at_boot tasks — the #678 fix) then the periodic engine tick.
    The engine always runs; built-ins carry their existing enabled-defaults and
    the paperless-dedupe job self-gates on its runtime flag, so this is inert
    until a task is activated. Failures log at ERROR (a dead engine stops every
    scheduled task) but never break startup."""
    from services.scheduled_tasks.builtins import register_builtin_handlers
    from services.scheduled_tasks.engine import (
        ensure_builtin_tasks,
        force_run_at_boot_tasks,
        run_engine_tick,
    )

    # Handler registration is pure in-process dict inserts and must succeed for
    # tasks to resolve; if it somehow fails, don't start a tick loop that can only
    # skip everything.
    try:
        register_builtin_handlers()
    except Exception as e:
        logger.error(
            "Scheduled Tasks handler registration failed — engine not started"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )
        return

    # One-time seed + boot-force is BEST-EFFORT and DECOUPLED from the tick loop:
    # run_engine_tick only SELECTs due rows (already present from a prior boot), so
    # a transient DB error here must not stop the resilient periodic tick for the
    # pod's whole lifetime. Log at ERROR (new built-ins may be missing this boot).
    try:
        await ensure_builtin_tasks()
        await force_run_at_boot_tasks()
    except Exception as e:
        logger.error(
            "Scheduled Tasks seeding/boot-force failed — starting the engine anyway "
            "(existing rows still run; new built-ins may be missing until next boot)"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    async def _tick():
        await run_engine_tick(app)

    try:
        _spawn_periodic_task(
            name="Scheduled tasks engine",
            interval=settings.scheduled_tasks_engine_tick_seconds,
            work=_tick,
            started_msg=(
                f"Scheduled Tasks Engine gestartet "
                f"(tick={settings.scheduled_tasks_engine_tick_seconds}s, "
                f"max_concurrent={settings.scheduled_tasks_max_concurrent})"
            ),
            run_at_boot=True,
        )
    except Exception as e:
        logger.error(
            "Scheduled Tasks engine tick loop failed to start"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )


@asynccontextmanager
async def lifespan(app: "FastAPI"):
    """
    Application lifespan context manager.

    Handles startup and shutdown of all services:
    - Database initialization
    - Authentication system setup
    - Ollama LLM service
    - Task queue
    - Whisper STT (background)
    - Home Assistant keywords (background)
    - Zeroconf for satellite discovery
    """
    logger.info("🚀 Renfield is starting...")

    # Block startup if auth is enabled but secret_key is still the default
    if settings.auth_enabled and settings.secret_key.get_secret_value() == "changeme-in-production-use-strong-random-key":
        logger.critical(
            "SECRET_KEY is still the default value! "
            "Set a strong random SECRET_KEY before enabling AUTH_ENABLED=true."
        )
        raise SystemExit(1)

    # Block startup if federation requires a persisted identity but the key was
    # generated ephemerally (operator forgot to provision the secret). Loud boot
    # failure beats silently-broken pairings a deploy later. No-op unless
    # federation_require_persistent_identity is set.
    from services.federation_identity import enforce_persistent_identity
    try:
        enforce_persistent_identity()
    except (RuntimeError, ValueError) as e:
        # RuntimeError = ephemeral-key-when-required; ValueError = the provisioned
        # persisted key is malformed (e.g. 33-byte trailing-newline). Both are a
        # clean, deliberate boot failure — never a silent ephemeral fallback that
        # would break pairings.
        logger.critical(f"Federation identity check failed: {error_text_without_content(e)}")
        raise SystemExit(1) from e

    # Warn about insecure defaults when auth is enabled.
    # (The former "WS_AUTH_ENABLED=false while auth is on" warning is gone with
    # the flag: the WebSocket surface is now governed by AUTH_ENABLED itself, so
    # the state it warned about can no longer exist.)
    if settings.auth_enabled:
        if settings.cors_origins == "*":
            logger.warning(
                "⚠️  CORS_ORIGINS='*' — all origins allowed. "
                "Set CORS_ORIGINS to your frontend domain(s) in production."
            )

    # Web Push (#79): flag on but a precondition missing => the feature stays
    # off; this is the one line that says why.
    from services.push_preconditions import warn_if_push_misconfigured
    warn_if_push_misconfigured()

    # Stage 0: Bootstrap ha_glue. The ha_glue package itself is
    # side-effect-free (the legacy compat re-export in models/database.py
    # imports the package as part of attribute resolution, so any
    # registration via __init__.py would bypass the smart_home gate
    # below). Hook registration only happens when this explicit
    # `bootstrap.register()` call fires.
    #
    # Gated on the smart_home feature flag so `RENFIELD_EDITION=pro`
    # deployments don't activate HA behavior even though the package
    # ships in the same monorepo. Wrapped in a broad try/except so the
    # eventual X-idra/renfield platform-only deploy (no ha_glue
    # installed) AND any future broken handler degrades cleanly.
    #
    # This is the ONE structural platform -> ha_glue import line.
    # Phase 2/3 will move it to a PLUGIN_MODULE entry point and remove
    # it from this file.
    if settings.features["smart_home"]:
        try:
            from ha_glue.bootstrap import register as _ha_glue_register
            _ha_glue_register()
            logger.info("✅ ha_glue bootstrap loaded")
        except ImportError:
            logger.info("ha_glue not installed — running platform-only")
        except Exception as e:
            logger.warning(
                "ha_glue bootstrap raised — HA fallback disabled, continuing startup"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )

    # Stage 1: Sequential (auth depends on database)
    await _init_database()
    await _init_auth()
    # Self-heal DB-stored integration tokens from their authoritative Secret source
    # so a DB wipe doesn't leave folder/email-ingest pushes 403ing (2026-07 incident).
    await _reconcile_credentials_boot()
    _schedule_kb_shares_warning()

    # Stage 2: Independent services (parallel)
    await asyncio.gather(
        _init_ollama(app),
        _init_task_queue(app),
        _init_mcp(app),
    )

    # Stage 3: Depends on MCP
    await _init_agent_router(app)

    # Background preloading (platform-owned schedulers only — ha_glue's
    # HA keyword preloader and presence event cleanup scheduler are started
    # from ha_glue.bootstrap.ha_glue_on_startup via the `startup` hook).
    if settings.features["voice"]:
        _schedule_whisper_preload()
    _schedule_reminder_checker()
    _schedule_notification_poller(app)
    _schedule_telephony_client()
    _schedule_kiosk_weather_refresh(app)
    _schedule_kiosk_internal_health_refresh(app)
    _schedule_kiosk_peer_status_refresh(app)
    _schedule_user_events_subscriber(app)
    await _setup_task_engine(app)

    # Self-learning Phase 1: load bundled seed skills into the database.
    # Idempotent — seeds with a matching title are skipped, so re-running
    # on every boot is safe. Gated on skills_enabled + skill_seed_load_on_boot.
    if settings.skills_enabled and settings.skill_seed_load_on_boot:
        try:
            from services.skill_seed_loader import load_all_seeds
            async with AsyncSessionLocal() as db_session:
                loaded = await load_all_seeds(db_session)
                if loaded:
                    logger.info(f"🌱 Skill seeds loaded: {loaded}")
        except Exception as e:
            logger.warning(f"⚠️  Skill seed loading failed: {error_text_without_content(e)}")

    # Presence / paperless audit / media follow / conversation handoff /
    # Zeroconf satellite discovery are bootstrapped by ha_glue via its
    # startup hook handler (fired below by `run_hooks("startup", ...)`).
    # Each subsystem gates itself on the relevant `ha_glue_settings.X`
    # flag internally. ha_glue also handles its own shutdown cleanup via
    # `shutdown` and `shutdown_finalize` hook handlers.

    # Knowledge Graph message/context hooks (chat path, API-pod only).
    if settings.knowledge_graph_enabled:
        from services.knowledge_graph_service import (
            kg_post_message_hook,
            kg_retrieve_context_hook,
        )
        from utils.hooks import register_hook

        register_hook("post_message", kg_post_message_hook)
        register_hook("retrieve_context", kg_retrieve_context_hook)
        logger.info("✅ Knowledge Graph message/context hooks registered")

    # Routing traces for /admin/routing (#1524): the platform's own post_routing consumer.
    if settings.routing_traces_enabled:
        from services.routing_trace_service import record_routing_trace
        from utils.hooks import register_hook

        register_hook("post_routing", record_routing_trace)
        logger.info("✅ Routing-trace hook registered")

    # post_document_ingest consumers (KG + Schicht A field extractor). Shared
    # with the document-worker via services/document_ingest_hooks.py — the
    # worker is the primary ingestion path and registers these in its own
    # startup, so the registration logic lives in one place to avoid drift.
    from services.document_ingest_hooks import register_document_ingest_hooks

    register_document_ingest_hooks()

    # Whisper prompt cache invalidation — listen on household_graph_changed.
    from services.whisper_prompt_builder import whisper_prompt_household_changed
    from utils.hooks import register_hook as _register_hook

    _register_hook("household_graph_changed", whisper_prompt_household_changed)
    logger.info("✅ Whisper prompt-cache invalidation hook registered")

    # Speaker vocabulary handler. Registered BEFORE the platform default has a
    # chance to run (no platform default registers on this hook — the default
    # is the inline fallback inside WhisperPromptBuilder._resolve, only used
    # when all hook handlers return None). The vocab handler returns None on
    # cold-start (no rows yet) so the platform default kicks in transparently.
    if settings.speaker_vocab_capture_enabled:
        from services.speaker_vocabulary_service import vocab_initial_prompt_handler

        _register_hook("build_whisper_initial_prompt", vocab_initial_prompt_handler)
        logger.info("✅ Speaker vocabulary STT-bias hook registered")

    # Backend i18n
    from utils.i18n import load_translations
    load_translations()

    # MCP Response Compaction
    from services.mcp_compact import load_compact_config
    load_compact_config()

    # Context Variable Extraction
    from services.context_extractor import load_extraction_config
    load_extraction_config()

    # Plugin / Hook System
    await _load_plugin_module()
    from utils.hooks import run_hooks
    await run_hooks("startup", app=app)
    await _restrict_roles_to_registered_tools(app)
    # After the plugins: most internal tools are registered by a plugin hook.
    if getattr(app.state, "agent_router", None) is not None:
        await _report_internal_tools_without_a_role(getattr(app.state, "mcp_manager", None))
    await run_hooks("register_routes", app=app)

    # With the local password provider off, a login needs an identity consumer
    # registered by a plugin — checked only now that all plugins are loaded.
    from auth.registry import assert_login_possible
    try:
        assert_login_possible()
    except RuntimeError as e:
        logger.critical(f"Credential provider check failed: {error_text_without_content(e)}")
        raise SystemExit(1) from e

    # Paperless audit — mounted from platform core (not the ha_glue plugin) so it
    # works on HA-less instances too. Runs after register_routes so it's the single
    # mount owner regardless of whether ha_glue is loaded.
    await _init_paperless_audit(app)

    yield

    # Shutdown sequence
    logger.info("👋 Renfield is shutting down...")

    from utils.hooks import run_hooks
    await run_hooks("shutdown", app=app)

    await _cancel_startup_tasks()

    # Drain in-flight Scheduled Tasks runs (the tick loop is cancelled above, but
    # the per-task runs it spawned are tracked separately) — BEFORE MCP shutdown
    # so a mid-flight handler using the MCP (e.g. paperless-dedupe) unwinds cleanly.
    try:
        from services.scheduled_tasks.engine import drain_running_tasks
        await drain_running_tasks()
    except Exception as e:
        logger.warning(
            "Scheduled Tasks drain failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    # Stop paperless audit before MCP shutdown
    if getattr(app.state, "paperless_audit", None):
        await app.state.paperless_audit.stop()

    # Stop notification poller before MCP shutdown
    if getattr(app.state, "notification_poller", None):
        await app.state.notification_poller.stop()

    # Device shutdown notification handled by ha_glue's shutdown hook
    # handler (see ha_glue/bootstrap.py::ha_glue_on_shutdown).

    # Shutdown MCP
    if getattr(app.state, "mcp_manager", None):
        await app.state.mcp_manager.shutdown()

    # Zeroconf is stopped by ha_glue's shutdown hook handler
    # (see ha_glue/bootstrap.py::ha_glue_on_shutdown).

    # Late-phase cleanup — fires AFTER everything platform owns has
    # shut down. Plugins register handlers here for resources that
    # were still in use during earlier teardown steps (e.g. HTTP
    # client singletons MCP was calling during its shutdown).
    await run_hooks("shutdown_finalize", app=app)

    # Close the shared Redis client used by the knowledge routes (#388).
    try:
        from services.redis_client import close_redis
        await close_redis()
    except Exception as e:  # pragma: no cover — defensive cleanup
        logger.warning(f"redis close failed: {error_text_without_content(e)}")

    # Dispose the readiness probe's own NullPool engine + Redis client.
    try:
        from services import health_check
        await health_check.dispose()
    except Exception as e:  # pragma: no cover — defensive cleanup
        logger.warning(f"health check dispose failed: {error_text_without_content(e)}")

    logger.info("✅ Shutdown complete")
