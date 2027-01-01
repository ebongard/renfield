"""
Config API — frontend-visible feature flags.

The frontend needs to know which optional backend capabilities are enabled so
it can render honest UI (e.g. the Fakten panel distinguishes "no facts found"
from "Schicht-A extraction is disabled"). Backend settings live in
``utils/config.py`` and are NOT otherwise exposed to the browser — this route
is the one narrow, intentional seam.

Only flags that genuinely change frontend behavior belong here. This is a
read-only allowlist (NOT a dump of ``settings``) so a new backend setting never
leaks to the client by accident.

``get_user_or_default`` keeps it working in both auth modes (single-user gets
the default user); it carries no per-user data, so any authenticated caller
sees the same flags.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from models.database import User
from services.auth_service import get_user_or_default
from services.email_triage import triage_enabled
from services.push_preconditions import push_active
from utils.config import settings
from utils.route_table import route_is_mounted


def telephony_outbound_active() -> bool:
    from services import telephony_outbound

    return telephony_outbound.enabled() and settings.auth_enabled


router = APIRouter()

# The richer Reva Wissensbasis surface (`/api/wissensbasis/trace` + `/me/mix`)
# is injected by the Reva adapter and is ABSENT in standalone Renfield, which
# only mounts /graph, /focus, /search. We expose its availability here so the
# frontend can hide the Reva-only side panels WITHOUT probing /me/mix — that
# probe 404s by design in standalone and spammed the browser console with red
# "Failed to load resource" + "API Error" lines. Detect by route presence.
_REVA_WISSENSBASIS_PROBE_PATH = "/api/wissensbasis/me/mix"


def _reva_wissensbasis_mounted(request: Request) -> bool:
    return route_is_mounted(request.app, _REVA_WISSENSBASIS_PROBE_PATH)


def _simba_available(request: Request) -> bool:
    """True when the Simba MCP is connected — gates the chat attachment menu's
    'Send to Simba' items so they only appear where the server is configured."""
    manager = getattr(request.app.state, "mcp_manager", None)
    if not manager:
        return False
    try:
        return any(getattr(t, "server_name", None) == "simba" for t in manager.get_all_tools())
    except Exception:
        return False


class FeatureFlags(BaseModel):
    """Frontend-visible feature flags. Allowlist — add a field here only when
    the frontend must branch on it."""
    schicht_a_extraction_enabled: bool
    # Gates the unified /wissen workspace nav + routing (frontend). Off => the
    # legacy flat corpus nav. See utils/config.py::wissen_workspace_enabled.
    wissen_workspace_enabled: bool
    # Instance-dependent chat starter prompts for the empty chat page. Empty list
    # => the frontend uses its household i18n defaults (weather/light/music). This
    # is RUNTIME config (not the build-time VITE_CHAT_STARTERS), so one shared
    # frontend image can show different starters per instance. See
    # utils/config.py::chat_starters.
    chat_starters: list[str]
    # Gates the chat command palette UI (the `/`-trigger + touch button + overlay).
    # Off => no palette elements rendered. See utils/config.py::command_palette_enabled.
    command_palette_enabled: bool
    # Gates the chat agent-role badge + role-pin. See utils/config.py::role_surfacing_enabled.
    role_surfacing_enabled: bool
    # Gates the chat message-search UI (sidebar search field + results + jump-to-message).
    # Off => no search field rendered. See utils/config.py::message_search_enabled.
    message_search_enabled: bool
    # "Continue last conversation" button on the empty chat state + its window.
    # See utils/config.py::chat_continue_last_enabled.
    chat_continue_last_enabled: bool = False
    chat_continue_last_window_minutes: int = 60
    # Gates chat artifacts Lane A (typed table/list/keyvalue/chart inline renderer).
    # Off => the ArtifactRenderer is inert (artifacts fall back to escaped text).
    # See utils/config.py::artifacts_typed_enabled + docs/design/chat-artifacts-sandbox.md.
    artifacts_typed_enabled: bool
    # Chat document cards: on => the chat renders one card per document of a
    # turn (title, date, open buttons) instead of the grey source chips. The
    # same flag makes the backend write the card fields into the sources, so
    # the two halves switch together. See utils/config.py::chat_document_links_enabled.
    chat_document_links_enabled: bool = False
    # Gates the chat room-handoff affordance (item 8): the quiet inline meta line
    # shown when Media Follow moves the user's playback to a new room. Off => the
    # `media_handoff` device-WS frame is never emitted and the indicator never
    # renders. See utils/config.py::room_handoff_enabled.
    room_handoff_enabled: bool
    # Gates the chat message-branching UI (edit/regenerate per-message actions).
    # Off => no edit/regenerate affordances; the backend also ignores any inbound
    # fork_from_message_id. The conversation tree + active-path query are always
    # on. See utils/config.py::chat_branching_enabled.
    chat_branching_enabled: bool
    # Gates the /projects nav + page (business-instance Phase 1). Off => no
    # Projects nav entry rendered. See utils/config.py::projects_enabled.
    projects_enabled: bool
    # Gates the /notes nav + page (Phase 4B, Notes as a 5th atom_type). Off => no
    # Notes nav/page + the note atom-source stays dark. See utils/config.py::notes_enabled.
    notes_enabled: bool
    # Gates the §2 meeting-transcription surface (upload + status + speaker
    # labeling). Off => no Meetings nav/page. See utils/config.py::
    # meeting_transcription_enabled + docs/design/meeting-transcription.md.
    meeting_transcription_enabled: bool
    # Gates the §2 Phase 3 minutes UI (generate/edit/confirm on a completed
    # meeting). Off => no minutes affordance. See utils/config.py::meeting_minutes_enabled.
    meeting_minutes_enabled: bool
    # Gates the PDF-split review section on /brain/review + the split badge on
    # /knowledge. Off => surfaces absent. See utils/config.py::pdf_split_enabled
    # + docs/design/pdf-split.md.
    pdf_split_enabled: bool
    # Gates the /admin/scheduled-tasks nav + page ("Geplante Aufgaben", #1137).
    # Off => no nav entry / route. The engine itself always runs regardless.
    # See utils/config.py::scheduled_tasks_enabled.
    scheduled_tasks_enabled: bool
    # True when the Reva-only Wissensbasis surface (/trace + /me/mix) is mounted
    # (Reva adapter present). Standalone Renfield => False. Lets the frontend
    # hide the Reva-only side panels without probing an endpoint that 404s.
    wissensbasis_reva_available: bool
    # True when the Simba tax-portal MCP is connected (xidra). Gates the chat
    # attachment menu's Simba items so they only show where it's configured.
    simba_upload_enabled: bool = False
    # True when watch-folder PDFs are routed to the Simba review queue (xidra).
    # Gates the Simba review section on /brain/review.
    simba_ingest_review_enabled: bool = False
    # A mailbox with invoice triage is configured: shows its section on /brain/review.
    email_triage_enabled: bool = False
    # Gates the KB near-duplicate document review section on /brain/review (#1170,
    # Phase 2 UI). Off => surface absent. See utils/config.py::document_dedupe_enabled.
    document_dedupe_enabled: bool = False
    # Gates the addressee review section on /brain/review (#1850; the section
    # also lists nothing for a non-admin). See utils/config.py::
    # ingest_addressee_ownership_enabled.
    ingest_addressee_ownership_enabled: bool = False
    # Per-user live event push (/ws/user). On => the frontend opens the socket and
    # invalidates KB queries on server-side changes. See utils/config.py.
    user_events_enabled: bool = True
    # 🛑 The two switches the VOICE HURDLE depends on -- without them the UI
    # reports "armed" while the factor is in fact DORMANT.
    #
    # The preconditions have two halves
    # (`services/voice_factor_preconditions`): instance-wide switches and the
    # person's profile. User administration saw only the second and called
    # everything else armed. During the cutover window -- collect the consents
    # first, then flip `VOICE_AUTH_ENABLED` -- EVERY consenting row therefore
    # reports the wrong thing, i.e. exactly when it matters.
    #
    # No secret: both only say whether a path is open, not who walks it.
    voice_auth_enabled: bool = False
    speaker_recognition_enabled: bool = True
    # Registry client id the browser sends as ?client= on /ws/voice (runtime, so
    # one shared frontend image serves every instance). Empty => the frontend
    # falls back to the build-time VITE_VOICE_CLIENT_ID, else omits the param.
    # Not a secret — it only names the registry row. See
    # utils/config.py::voice_browser_client_id.
    voice_client_id: str = ""
    # Web Push (#79). True only when EVERY precondition holds (flag, auth, a
    # valid VAPID key pair, contact address) -- the same function the routes
    # and the sender ask, so the UI never offers a toggle that answers 404.
    push_notifications_enabled: bool = False
    # Notification bell in the header (#1653). Off => no bell, endpoints 404.
    notification_bell_enabled: bool = False
    # Contact points on KG entities (#1240). Off => drawer section hidden, routes 404.
    contact_points_enabled: bool = False
    # Description proposals for shared entities (#1753). Off => section absent, routes 404.
    kg_description_proposals_enabled: bool = False
    # Outbound calls (#1683): the "own number for calls" card on the account page.
    telephony_outbound_enabled: bool = False
    # Calls Renfield answered itself (#1696): the /calls page. Only where the agent is on (an
    # instance with telephony but no agent has no calls to show) and with auth (403 without).
    telephony_calls_enabled: bool = False
    # Plugin pages (#1742): on => the shell requests GET /api/plugins/ui and mounts
    # the pages it lists. Off => no request, no route. See utils/config.py::plugin_ui_enabled.
    plugin_ui_enabled: bool = False


@router.get("/features", response_model=FeatureFlags)
async def get_features(
    request: Request,
    _current_user: User = Depends(get_user_or_default),
) -> FeatureFlags:
    """Return the frontend-visible feature-flag allowlist."""
    return FeatureFlags(
        schicht_a_extraction_enabled=settings.schicht_a_extraction_enabled,
        wissen_workspace_enabled=settings.wissen_workspace_enabled,
        chat_starters=settings.chat_starters,
        command_palette_enabled=settings.command_palette_enabled,
        role_surfacing_enabled=settings.role_surfacing_enabled,
        message_search_enabled=settings.message_search_enabled,
        chat_continue_last_enabled=settings.chat_continue_last_enabled,
        chat_continue_last_window_minutes=settings.chat_continue_last_window_minutes,
        artifacts_typed_enabled=settings.artifacts_typed_enabled,
        chat_document_links_enabled=settings.chat_document_links_enabled,
        room_handoff_enabled=settings.room_handoff_enabled,
        chat_branching_enabled=settings.chat_branching_enabled,
        projects_enabled=settings.projects_enabled,
        notes_enabled=settings.notes_enabled,
        meeting_transcription_enabled=settings.meeting_transcription_enabled,
        meeting_minutes_enabled=settings.meeting_minutes_enabled,
        pdf_split_enabled=settings.pdf_split_enabled,
        scheduled_tasks_enabled=settings.scheduled_tasks_enabled,
        wissensbasis_reva_available=_reva_wissensbasis_mounted(request),
        simba_upload_enabled=_simba_available(request),
        simba_ingest_review_enabled=settings.folder_ingest_simba_enabled,
        email_triage_enabled=settings.email_ingest_enabled and triage_enabled(),
        document_dedupe_enabled=settings.document_dedupe_enabled,
        ingest_addressee_ownership_enabled=settings.ingest_addressee_ownership_enabled,
        user_events_enabled=settings.user_events_enabled,
        voice_auth_enabled=settings.voice_auth_enabled,
        speaker_recognition_enabled=settings.speaker_recognition_enabled,
        voice_client_id=settings.voice_browser_client_id,
        push_notifications_enabled=push_active(),
        notification_bell_enabled=settings.notification_bell_enabled,
        contact_points_enabled=settings.contact_points_enabled,
        kg_description_proposals_enabled=settings.kg_description_proposals_enabled,
        telephony_outbound_enabled=telephony_outbound_active(),
        telephony_calls_enabled=bool(settings.telephony_enabled and settings.telephony_inbound_agent_enabled
                                     and settings.auth_enabled),
        plugin_ui_enabled=settings.plugin_ui_enabled,
    )
