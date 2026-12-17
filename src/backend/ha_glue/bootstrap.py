"""Explicit hook-registration entry point for ha_glue.

This module exists so that registering ha-glue hook handlers requires
an EXPLICIT call from platform startup code (currently
`api/lifecycle.py`). Importing the `ha_glue` package itself is
side-effect-free, which matters because the legacy compat re-export
in `models/database.py::__getattr__` does `from ha_glue.models import
database` to satisfy `from models.database import Room`. If hook
registration lived in `ha_glue/__init__.py` as an import side effect,
every platform service that touched an ha-glue model through the
compat shim would unconditionally register HA behavior — bypassing
the `settings.features["smart_home"]` gate that controls whether
RENFIELD_EDITION=pro deployments activate HA features.

The platform-side bootstrap is a single line:

    from ha_glue.bootstrap import register
    register()

wrapped in try/except so a missing or broken ha_glue package degrades
cleanly to "no HA fallback" without breaking Renfield startup.

## What `register()` wires up

- `intent_fallback_resolve` → `ha_glue.services.intent_fallback::ha_intent_fallback`
  (Day 4: fires when the platform intent classifier crashes on JSON)
- `startup` → `ha_glue_on_startup` (Day 5: async init for presence,
  paperless audit, HA keyword preload, media follow hooks, conversation
  handoff hook — everything that used to live inline in
  `api/lifecycle.py` behind `if ha_glue_settings.X` gates)
- `shutdown` → `ha_glue_on_shutdown` (Day 5: cancels background tasks
  owned by ha_glue — the presence event cleanup scheduler)

All ha_glue-owned asyncio tasks are tracked in `_ha_glue_tasks` below
so the shutdown handler can cancel them cleanly. Platform startup
tasks live in `api/lifecycle.py::_startup_tasks` and stay there.
"""

from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

from utils.log_safety import error_text_without_content, frames_without_content

# Asyncio tasks owned by ha_glue (background schedulers started during
# `ha_glue_on_startup`). The `shutdown` hook cancels each task so the
# pod can exit cleanly. Kept separate from platform's `_startup_tasks`
# list so ha_glue owns its own lifecycle.
_ha_glue_tasks: list[asyncio.Task] = []


def register() -> None:
    """Register all ha_glue hook handlers with the platform hook system.

    Idempotent at the system level — calling twice would register the
    same handlers twice, so the hook would fire twice with first-result
    semantics still picking the same answer. We trust the caller to
    only invoke this once during startup.

    Failures are logged but never propagate. A broken handler module
    must not break Renfield startup.
    """
    try:
        from ha_glue.services.announce_hooks import ha_announce_in_room
        from ha_glue.services.chat_voice_handlers import (
            ha_fetch_tts_audio_cache,
            ha_resolve_room_context_by_ip,
            ha_route_chat_tts_to_device_output,
        )
        from ha_glue.services.device_handlers import (
            ha_deliver_notification,
            ha_get_connected_device_summary,
        )
        from ha_glue.services.intent_context import (
            ha_build_entity_context,
            ha_validate_classified_intent,
        )
        from ha_glue.services.intent_fallback import ha_intent_fallback
        from ha_glue.services.notification_privacy import (
            ha_should_play_tts_for_notification,
        )
        from ha_glue.services.sweep_handlers import (
            ha_chat_context_established,
            ha_resolve_room_occupants,
            ha_resolve_user_current_room,
        )
        from utils.hooks import register_hook
        register_hook("intent_fallback_resolve", ha_intent_fallback)
        register_hook("build_entity_context", ha_build_entity_context)
        register_hook("validate_classified_intent", ha_validate_classified_intent)
        register_hook("chat_context_established", ha_chat_context_established)
        register_hook("should_play_tts_for_notification", ha_should_play_tts_for_notification)
        register_hook("resolve_user_current_room", ha_resolve_user_current_room)
        register_hook("resolve_room_occupants", ha_resolve_room_occupants)
        register_hook("route_chat_tts_to_device_output", ha_route_chat_tts_to_device_output)
        register_hook("resolve_room_context_by_ip", ha_resolve_room_context_by_ip)
        register_hook("fetch_tts_audio_cache", ha_fetch_tts_audio_cache)
        register_hook("get_connected_device_summary", ha_get_connected_device_summary)
        register_hook("deliver_notification", ha_deliver_notification)
        register_hook("announce_in_room", ha_announce_in_room)
        # NOTE: the four "read-only smart-home overview" surfaces (status / sensors /
        # active_devices / devices_per_room) used to register as dispatch_sub_intent
        # hooks here — router short-circuits that answered BEFORE the LLM and misfired
        # on router mis-classification (e.g. "Wie spät ist es?" → sensors). They are
        # now the ONE agent-callable tool internal.smart_home_overview (registered via
        # register_tools below), so the LLM decides when an overview is wanted.
        register_hook("register_tools", ha_glue_register_tools)
        register_hook("execute_tool", ha_glue_execute_tool)
        register_hook("startup", ha_glue_on_startup)
        register_hook("shutdown", ha_glue_on_shutdown)
        register_hook("shutdown_finalize", ha_glue_on_shutdown_finalize)
        register_hook("register_routes", ha_glue_register_routes)
        logger.info(
            "ha_glue.bootstrap: registered 19 handlers across 19 events"
        )
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: hook registration failed — HA features disabled"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )


# ---------------------------------------------------------------------------
# Startup handler — owns all async init that used to live inline in
# api/lifecycle.py behind `if ha_glue_settings.X:` gates.
# ---------------------------------------------------------------------------


async def ha_glue_on_startup(*, app: Any) -> None:
    """Bring up ha-glue subsystems that depend on the platform being ready.

    Called from `api/lifecycle.py::lifespan` via `run_hooks("startup", app=app)`,
    which fires after the platform has already initialized the database,
    auth, Ollama, task queue, MCP client, and agent router. At that point
    every resource ha_glue needs exists and can be opened.

    Each subsystem below is individually gated on its own
    `ha_glue_settings.X` flag, so partial configurations (e.g. presence
    but no media follow) work the same as they did when this logic lived
    inline in lifecycle.py.

    Exceptions here log and are swallowed — one broken subsystem must
    not prevent the others from initializing.
    """
    from ha_glue.utils.config import ha_glue_settings

    # --- Register presence intents with the platform IntentRegistry ---
    # The `PRESENCE_INTENTS` definition used to live inline in
    # `services/intent_registry.py` with an `is_enabled_func` lambda
    # reading `ha_glue_settings`. Moved to ha_glue and registered here
    # via the new `intent_registry.add_integration()` method. The
    # lambda still reads `ha_glue_settings.presence_enabled`, so the
    # intents only appear in the prompt when presence is actually on.
    try:
        from ha_glue.services.presence_intents import PRESENCE_INTENTS
        from services.intent_registry import intent_registry

        intent_registry.add_integration(PRESENCE_INTENTS)
        logger.info("✅ ha_glue: registered PRESENCE_INTENTS with intent_registry")
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: PRESENCE_INTENTS registration failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    # --- Paperless audit ---
    # Moved to platform core (api/lifecycle.py::_init_paperless_audit) so it works on
    # HA-less instances (business/xidra) that never load this plugin. Mounting it here
    # would double-include on HA deploys.

    # --- HA keyword preload (background) ---
    try:
        _schedule_ha_keywords_preload()
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: HA keyword preload scheduling failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    # --- Presence system (webhooks, analytics, BLE device registry, room cache) ---
    if ha_glue_settings.presence_enabled:
        try:
            await _init_presence(app)
        except Exception as e:
            logger.warning(
                "ha_glue.bootstrap: presence init failed"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )

    # --- Conversation handoff (requires presence for room-change detection) ---
    if ha_glue_settings.presence_enabled:
        try:
            from services.conversation_handoff import on_presence_enter_room
            from utils.hooks import register_hook

            register_hook("presence_enter_room", on_presence_enter_room)
            logger.info("✅ Conversation handoff hook registered")
        except Exception as e:
            logger.warning(
                "ha_glue.bootstrap: conversation handoff registration failed"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )

    # --- Media Follow Me (requires both presence and media_follow enabled) ---
    if ha_glue_settings.media_follow_enabled and ha_glue_settings.presence_enabled:
        try:
            from ha_glue.services.media_follow_service import get_media_follow_service
            from utils.hooks import register_hook

            mf_service = get_media_follow_service()
            register_hook("presence_leave_room", mf_service.on_user_leave_room)
            register_hook("presence_enter_room", mf_service.on_user_enter_room)
            register_hook("presence_last_left", mf_service.on_last_left)
            logger.info("✅ Media Follow Me hooks registered")
        except Exception as e:
            logger.warning(
                "ha_glue.bootstrap: media follow registration failed"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )

    # --- Zeroconf service discovery (for satellite auto-registration) ---
    try:
        await _init_zeroconf(app)
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: Zeroconf init failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    # --- Satellite stale sweep (heartbeat timeout + stuck OTA runs) ---
    try:
        _schedule_satellite_cleanup()
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: satellite cleanup scheduling failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    # --- Satellite LED night-dimming (backend-driven brightness push) ---
    # Seeds the current daypart brightness and registers the `daypart_changed`
    # hook so night transitions push a dimmed LED brightness to all satellites.
    try:
        from ha_glue.services.led_dimming_service import get_led_dimming_service

        await get_led_dimming_service().initialize()
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: LED dimming init failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )


async def _init_zeroconf(app: Any) -> None:
    """Start the Zeroconf mDNS service for satellite auto-discovery.

    Stores the service instance on `app.state.zeroconf_service` so the
    shutdown hook can stop it. Previously lived in platform
    `api/lifecycle.py::_init_zeroconf`; moved here because Zeroconf
    satellite discovery is a pure home-automation consumer feature.
    """
    from ha_glue.services.zeroconf_service import get_zeroconf_service
    zeroconf_service = get_zeroconf_service(port=8000)
    await zeroconf_service.start()
    app.state.zeroconf_service = zeroconf_service
    logger.info("✅ Zeroconf service ready")


def _schedule_ha_keywords_preload() -> None:
    """Schedule Home Assistant keywords preloading in background."""
    try:
        from ha_glue.integrations.homeassistant import HomeAssistantClient

        async def preload_keywords():
            try:
                ha_client = HomeAssistantClient()
                keywords = await ha_client.get_keywords()
                logger.info(
                    f"✅ Home Assistant keywords preloaded: {len(keywords)} keywords"
                )
            except Exception as e:
                logger.warning(f"⚠️  Could not preload keywords: {error_text_without_content(e)}")

        task = asyncio.create_task(preload_keywords())
        _ha_glue_tasks.append(task)
    except Exception as e:
        logger.warning(f"⚠️  Keyword preloading failed: {error_text_without_content(e)}")


async def _init_presence(app: Any) -> None:
    """Bring up the presence subsystem: webhooks, analytics, BLE service, cleanup."""
    from ha_glue.services.presence_analytics import register_presence_analytics_hooks
    from ha_glue.services.presence_service import get_presence_service
    from ha_glue.services.presence_webhook import register_presence_webhooks
    from services.database import AsyncSessionLocal

    register_presence_webhooks()
    register_presence_analytics_hooks()
    _schedule_presence_event_cleanup()

    presence_svc = get_presence_service()
    async with AsyncSessionLocal() as db_session:
        await presence_svc.load_device_registry(db_session)

    # Placement v2 calibration: the tables are the source (seeded once from the
    # JSON settings). Until this runs the decision uses the JSON numbers it was
    # built with. A failure leaves those in effect and never stops the start.
    from ha_glue.services.presence_calibration import apply_calibration, load_calibration

    try:
        async with AsyncSessionLocal() as db_session:
            apply_calibration(presence_svc, await load_calibration(db_session))
    except Exception as e:
        logger.error(
            f"Presence calibration: loading the tables failed ({type(e).__name__}); "
            "the JSON settings stay in effect"
        )

    # Cache room names for presence display. `Room` imports through the
    # legacy compat shim — platform `models.database.__getattr__` forwards
    # to `ha_glue.models.database`. Same path the rest of ha_glue uses.
    from sqlalchemy import select

    from models.database import Room

    async with AsyncSessionLocal() as db_session:
        rooms = (await db_session.execute(select(Room))).scalars().all()
        for room in rooms:
            presence_svc.set_room_name(room.id, room.name)


def _schedule_satellite_cleanup() -> None:
    """Give `SatelliteManager.cleanup_stale` a tick.

    That sweep existed with NO production caller anywhere in the tree — only a
    test invoked it. So the heartbeat timeout it implements never actually ran:
    a satellite that vanished without closing its socket stayed in the roster,
    and the kiosk kept showing it online, until the pod restarted. The stuck-OTA
    timeout added for #1209 lives in the same sweep and would have inherited
    exactly that fate. Scheduling it is therefore not a detail of the OTA fix —
    it is what makes both timeouts real.
    """
    from ha_glue.utils.config import ha_glue_settings

    interval = ha_glue_settings.satellite_cleanup_interval

    async def cleanup_loop():
        while True:
            try:
                await asyncio.sleep(interval)
                from ha_glue.services.satellite_manager import get_satellite_manager

                # The module-level singleton — the same instance the satellite
                # WebSocket handler registers into. A second instance would
                # sweep an empty roster and be silently useless.
                await get_satellite_manager().cleanup_stale()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"Satellite cleanup failed: {error_text_without_content(e)}")

    task = asyncio.create_task(cleanup_loop())
    _ha_glue_tasks.append(task)
    logger.info(f"✅ Satellite cleanup scheduler started (every {interval}s)")


def _schedule_presence_event_cleanup() -> None:
    """Schedule daily cleanup of old presence analytics events."""
    from ha_glue.utils.config import ha_glue_settings

    async def cleanup_loop():
        while True:
            try:
                await asyncio.sleep(86400)  # 24 hours
                from ha_glue.services.presence_analytics import PresenceAnalyticsService
                from services.database import AsyncSessionLocal

                async with AsyncSessionLocal() as db_session:
                    service = PresenceAnalyticsService(db_session)
                    await service.cleanup_old_events()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"Presence event cleanup failed: {error_text_without_content(e)}")

    task = asyncio.create_task(cleanup_loop())
    _ha_glue_tasks.append(task)
    logger.info(
        f"Presence event cleanup scheduler started "
        f"(retention={ha_glue_settings.presence_analytics_retention_days}d, daily)"
    )


# ---------------------------------------------------------------------------
# Shutdown handler — cancel background tasks owned by ha_glue
# ---------------------------------------------------------------------------


async def ha_glue_on_shutdown(*, app: Any) -> None:
    """Cancel background tasks + stop Zeroconf.

    Fires EARLY in the shutdown sequence (before MCP teardown and
    device notification) so long-running loops and service advertisements
    exit gracefully before their dependencies go away.

    HTTP client singletons are NOT closed here — they live until the
    LATE phase (`ha_glue_on_shutdown_finalize`) because MCP may still
    invoke HA tools during its own teardown.

    Never raises. Platform startup is independently reliable.
    """
    # --- Cancel background tasks ---
    if _ha_glue_tasks:
        for task in _ha_glue_tasks:
            if not task.done():
                task.cancel()
        for task in _ha_glue_tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        _ha_glue_tasks.clear()
        logger.info("ha_glue.bootstrap: background tasks cancelled")

    # --- Stop Zeroconf service advertisement ---
    zeroconf_svc = getattr(app.state, "zeroconf_service", None)
    if zeroconf_svc is not None:
        try:
            await zeroconf_svc.stop()
            logger.info("ha_glue.bootstrap: Zeroconf service stopped")
        except Exception as e:
            logger.warning(
                "ha_glue.bootstrap: Zeroconf stop failed"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )

    # --- Notify connected devices about server shutdown ---
    # Previously in platform `api/lifecycle.py::_notify_devices_shutdown`.
    # Broadcasts a server_shutdown message to all active WebSocket
    # connections in the DeviceManager registry and closes them.
    try:
        from ha_glue.services.device_manager import get_device_manager  # moves in Phase B.3
        dm = get_device_manager()
        shutdown_msg = {"type": "server_shutdown", "message": "Server is shutting down"}
        for device in list(dm.devices.values()):
            try:
                await device.websocket.send_json(shutdown_msg)
                await device.websocket.close(code=1001, reason="Server shutdown")
            except Exception:
                pass
        logger.info(f"👋 ha_glue: notified {len(dm.devices)} devices about shutdown")
    except Exception as e:
        logger.warning(f"⚠️  ha_glue device shutdown broadcast failed: {error_text_without_content(e)}")


async def ha_glue_on_shutdown_finalize(*, app: Any) -> None:
    """Close HTTP client singletons AFTER everything else has shut down.

    Fires in the LATE shutdown phase (`shutdown_finalize` hook), which
    runs after MCP teardown and zeroconf stop. MCP may still invoke HA
    tool calls during its shutdown (cleanup notifications, final state
    sync), so the HA/Frigate HTTP clients must stay alive until then.

    Each singleton closer is guarded so a broken one doesn't block the
    others. Never raises — late-shutdown must not block pod exit.
    """
    try:
        from ha_glue.integrations.homeassistant import close_ha_client
        await close_ha_client()
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: close_ha_client failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )
    try:
        from ha_glue.integrations.frigate import close_frigate_client
        await close_frigate_client()
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: close_frigate_client failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )


# ---------------------------------------------------------------------------
# register_routes handler — mount ha_glue-owned FastAPI routers
# ---------------------------------------------------------------------------


async def ha_glue_register_tools(*, registry: Any, **_: Any) -> None:
    """Register ha_glue internal tools with the platform agent tool registry.

    Fires on `register_tools`. Iterates `InternalToolService.TOOLS` and
    adds each tool definition to the registry, respecting the registry's
    `internal_filter` attribute (same semantics as the platform's built-in
    internal tool registration used to have).

    Platform-only deploys (no ha_glue loaded) never hit this handler and
    the agent loop never sees these tools — which is correct. The
    platform's own `knowledge_tool.py` registers `internal.knowledge_search`
    unconditionally; everything else in `internal.*` is owned by ha_glue.
    """
    from ha_glue.services.internal_tools import InternalToolService
    from services.agent_tools import ToolDefinition

    internal_filter = getattr(registry, "internal_filter", None)

    added = 0
    for name, definition in InternalToolService.TOOLS.items():
        if internal_filter is not None and name not in internal_filter:
            continue
        params = {
            param_name: param_desc
            for param_name, param_desc in definition.get("parameters", {}).items()
        }
        tool = ToolDefinition(
            name=name,
            description=definition["description"],
            parameters=params,
        )
        registry._tools[tool.name] = tool
        added += 1
    logger.debug(f"ha_glue: registered {added} internal.* tools with agent registry")


# Internal tools that speak TTS into room speakers — a house-wide control
# action — and so are permission-gated on HA_CONTROL (mirrors the device_action
# frame gate in chat_handler). announce_in_room targets one room, broadcast_
# announcement fans out to every occupied room.
_HA_CONTROL_GATED_TOOLS = frozenset({
    "internal.announce_in_room",
    "internal.broadcast_announcement",
    # Switches lights, scenes and climate through the HA client directly, past
    # the MCP gate. Its one intended caller, the `device_action` frame route
    # in chat_handler, checks HA_CONTROL itself and passes no list; anyone
    # else reaching it with a list is checked here.
    "internal.device_action",
})


async def ha_glue_execute_tool(
    *,
    intent: str,
    parameters: dict,
    user_permissions: list[str] | None = None,
    user_id: int | None = None,
    **_: Any,
) -> dict | None:
    """Dispatch `internal.*` intents to the ha_glue InternalToolService.

    ``user_id`` is the authenticated caller that `ActionExecutor` passes to
    the hook. It is handed to the service at construction, so no handler
    ever reads identity from the LLM-built ``parameters``.

    Fires on `execute_tool`. Returns a result dict if the intent is
    ha_glue-owned, or None to let other handlers / the default dispatch
    deal with it.

    The platform's `internal.knowledge_search` is NOT handled here — it
    is dispatched directly in `action_executor.py` before the hook runs,
    so platform-only deploys don't need ha_glue to answer RAG queries.
    """
    if not intent.startswith("internal."):
        return None
    if intent == "internal.knowledge_search":
        # Platform owns this tool — let the direct dispatch handle it.
        return None

    # Permission gate (fail-closed) for the announce/broadcast tools. They route
    # TTS into room speakers, so an authenticated user needs HA_CONTROL — the
    # same permission the device_action frame gate requires. `user_permissions`
    # is None ONLY in auth-disabled single-user mode OR an unidentified voice
    # turn (no JWT / low-confidence speaker), where the agent actuates freely
    # anyway and a spoken "Ansage an alle" must keep working; physical voice
    # presence is its own authorization. When a permission list IS present (an
    # authenticated user), HA_CONTROL is required — so a low-privilege account
    # (e.g. a Gast with ha.read) cannot drive house-wide TTS.
    if intent in _HA_CONTROL_GATED_TOOLS and user_permissions is not None:
        from models.permissions import Permission, has_permission
        if not has_permission(user_permissions, Permission.HA_CONTROL):
            logger.warning(
                f"🔒 Denied {intent}: user lacks HA_CONTROL "
                f"(has {len(user_permissions)} permission(s))"
            )
            what = "zum Steuern von Geräten" if intent == "internal.device_action" else "für Durchsagen/Ansagen"
            return {
                "success": False,
                "action_taken": False,
                # Without this flag the ranked-intent loops try the next
                # candidate instead of saying it was refused.
                "permission_denied": True,
                "message": f"Keine Berechtigung {what} (HA_CONTROL erforderlich).",
            }

    from ha_glue.services.internal_tools import InternalToolService

    service = InternalToolService(caller_user_id=user_id)
    return await service.execute(intent, parameters)


async def ha_glue_register_routes(*, app: Any) -> None:
    """Mount ha_glue-owned FastAPI routers on the platform app.

    After Phase 1 W2 Phase C, all HA-flavored REST endpoints (camera,
    homeassistant, paperless audit, presence, rooms, satellites,
    /admin/refresh-keywords) and WebSockets (/ws/device, /ws/satellite)
    live under ha_glue and are mounted here. Pro deploys (no ha_glue
    loaded) never call this handler, so all HA endpoints cleanly return
    404 — which is correct behavior.

    Each router is individually guarded so a broken module doesn't
    block the others. Feature-flag gating (smart_home / cameras /
    satellites) matches the previous platform-side gates in main.py
    so individual subsystems can still be toggled via the platform
    Settings `features` dict.
    """
    from utils.config import settings as _platform_settings

    # --- /admin/refresh-keywords ---
    try:
        from ha_glue.api.admin import router as admin_router
        app.include_router(admin_router)
        logger.info("✅ ha_glue: mounted /admin/refresh-keywords")
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: admin router mount failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    # --- Camera REST router (Frigate NVR) ---
    if _platform_settings.features.get("cameras"):
        try:
            from ha_glue.api.routes.camera import router as camera_router
            app.include_router(camera_router, prefix="/api/camera", tags=["Camera"])
            logger.info("✅ ha_glue: mounted /api/camera")
        except Exception as e:
            logger.warning(
                "ha_glue.bootstrap: camera router mount failed"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )

    # --- Home Assistant REST router ---
    if _platform_settings.features.get("smart_home"):
        try:
            from ha_glue.api.routes.homeassistant import router as ha_router
            app.include_router(
                ha_router, prefix="/api/homeassistant", tags=["Home Assistant"]
            )
            logger.info("✅ ha_glue: mounted /api/homeassistant")
        except Exception as e:
            logger.warning(
                "ha_glue.bootstrap: homeassistant router mount failed"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )

    # --- Satellites REST router (registration, status, OTA) ---
    if _platform_settings.features.get("satellites"):
        try:
            from ha_glue.api.routes.satellites import router as satellites_router
            app.include_router(
                satellites_router, prefix="/api/satellites", tags=["Satellites"]
            )
            logger.info("✅ ha_glue: mounted /api/satellites")
        except Exception as e:
            logger.warning(
                "ha_glue.bootstrap: satellites router mount failed"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )

        # --- Satellite enrollment admin router (security review H1) ---
        try:
            from ha_glue.api.routes.satellite_enrollment import router as sat_enroll_router
            app.include_router(sat_enroll_router, tags=["Satellites"])
            logger.info("✅ ha_glue: mounted /api/satellite-enrollment")
        except Exception as e:
            logger.warning(
                "ha_glue.bootstrap: satellite_enrollment router mount failed"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )

    # --- Rooms REST router ---
    try:
        from ha_glue.api.routes.rooms import router as rooms_router
        app.include_router(rooms_router, prefix="/api/rooms", tags=["Rooms"])
        logger.info("✅ ha_glue: mounted /api/rooms")
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: rooms router mount failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    # --- Presence REST router (BLE + user location queries) ---
    try:
        from ha_glue.api.routes.presence import router as presence_router
        app.include_router(presence_router, tags=["Presence"])
        logger.info("✅ ha_glue: mounted presence router")
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: presence router mount failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    # --- Presence diagnostics WebSocket (/ws/presence-debug, ADMIN) ---
    try:
        from ha_glue.api.websocket.presence_debug_handler import router as presence_debug_router
        app.include_router(presence_debug_router, tags=["WebSocket Presence Debug"])
        logger.info("✅ ha_glue: mounted /ws/presence-debug")
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: presence_debug_router mount failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    # --- Paperless audit REST router ---
    # Mounted from platform core (api/lifecycle.py::_init_paperless_audit), NOT here —
    # the audit needs no Home Assistant, so it must reach HA-less deploys too. This
    # plugin is the single-owner no more; mounting here would double-include.

    # --- Device WebSocket (/ws/device) — satellites + Renfield web panels ---
    try:
        from ha_glue.api.websocket.device_handler import router as device_router
        app.include_router(device_router, tags=["WebSocket Device"])
        logger.info("✅ ha_glue: mounted /ws/device")
    except Exception as e:
        logger.warning(
            "ha_glue.bootstrap: device_router mount failed"
            f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
        )

    # --- Satellite WebSocket (/ws/satellite) — Pi Zero audio stream ---
    if _platform_settings.features.get("satellites"):
        try:
            from ha_glue.api.websocket.satellite_handler import router as satellite_router
            app.include_router(satellite_router, tags=["WebSocket Satellite"])
            logger.info("✅ ha_glue: mounted /ws/satellite")
        except Exception as e:
            logger.warning(
                "ha_glue.bootstrap: satellite_router mount failed"
                f": {type(e).__name__}: {error_text_without_content(e)} | at {frames_without_content(e)}"
            )
