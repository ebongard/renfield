"""HA-glue Pydantic settings class.

Phase 1 Week 1.2 Day 3 of the platform/ha-glue extraction. This module
owns all HomeAssistant-flavored configuration (home_assistant_*,
frigate_*, paperless_*, presence_*, media_follow_*, ha_*, radio_*,
jellyfin_*, satellite_*) that used to live inline in the platform
`utils/config.py::Settings` class.

## Why a separate BaseSettings class

Pydantic's `BaseSettings` reads env vars into class fields at
instantiation time. Multiple `BaseSettings` subclasses can coexist in
the same Python process, each reading from the same env space — the
only constraint is that field names don't conflict. Since this class
and `utils.config.Settings` declare a disjoint set of fields, both can
load from the same `.env` file / K8s ConfigMap / Docker secrets dir
without interference.

Critically, this means env var names **stay exactly as they are**.
`HOME_ASSISTANT_URL`, `PAPERLESS_API_URL`, `PRESENCE_WEBHOOK_SECRET`,
etc. all map to `HaGlueSettings` fields with no prefix change. No
existing deploy breaks. The only migration is updating the consumer
import path from `from utils.config import settings` to
`from ha_glue.utils.config import ha_glue_settings` — one line per
consumer file, and most consumers will move to `ha_glue/` anyway in
Week 2.

## When is HaGlueSettings loaded

Lazy — the module-level instance `ha_glue_settings = HaGlueSettings()`
is constructed on first import of this module. Platform-only
deployments (future `X-idra/renfield`) simply don't have this module
on disk; consumers that try to `from ha_glue.utils.config import ...`
get a clean `ModuleNotFoundError` at import time, naming the missing
package.

Platform code that currently leaks HA references (see
`docs/architecture/renfield-platform-boundary.md` in the parent Reva
repo) can either:

1. Import `ha_glue_settings` directly with a try/except guard for
   platform-only deploys (transitional — Week 4 CI lint catches this)
2. Call into ha-glue via a hook and have ha_glue check its own settings
   (the clean long-term answer — planned for Week 2/Day 5)

## Fields owned by this module

See the `HaGlueSettings` class below. Total: 39 fields, mapping 1:1
to what was removed from `utils.config.Settings` in the same commit.
"""

from __future__ import annotations

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings


class HaGlueSettings(BaseSettings):
    """HomeAssistant / consumer-hardware configuration for ha_glue."""

    # === Home Assistant ===
    home_assistant_url: str | None = None
    home_assistant_token: SecretStr | None = None

    # === Frigate (cameras / NVR) ===
    frigate_url: str | None = None
    frigate_timeout: float = Field(default=10.0, ge=1.0, le=120.0)
    frigate_mqtt_broker: str = "localhost"
    frigate_mqtt_port: int = Field(default=1883, ge=1, le=65535)

    # === HA integration cache / timeout ===
    ha_timeout: float = Field(default=10.0, ge=1.0, le=120.0)
    ha_cache_ttl: int = Field(default=300, ge=10, le=86400)
    ha_mcp_enabled: bool = False

    # === Paperless-NGX ===
    paperless_enabled: bool = False
    paperless_api_url: str | None = None
    paperless_api_token: SecretStr | None = None

    # === Paperless Audit ===
    paperless_audit_enabled: bool = False
    paperless_audit_model: str = ""              # Empty = use default model
    # The daily run is the built-in scheduled task `paperless_audit` (seeded
    # 02:00 local, edited in Admin → Geplante Aufgaben); no schedule setting here.
    paperless_audit_fix_mode: str = "review"     # review | auto_threshold | auto_all
    paperless_audit_confidence_threshold: float = 0.9
    paperless_audit_ocr_threshold: int = 2       # OCR <= 2 → suggest re-OCR
    paperless_audit_batch_delay: float = 2.0     # Seconds between documents
    # Per-call timeout for the full-archive enumeration (list_all_documents walks
    # every page of the archive in one MCP call; the default 30 s is too short).
    paperless_audit_list_timeout_s: float = Field(default=180.0, ge=30.0, le=600.0)
    # After a successful audit re-OCR (local OCR beat the stored text and was
    # written back to Paperless), also enqueue a renfield reindex for the SAME
    # document so the KB's chunks/facts/KG pick up the improved OCR — otherwise the
    # audit only refreshes the Paperless copy while renfield keeps its ingest-time
    # (garbled) chunks. Maps paperless_document_id → the renfield Document. Skipped
    # for Paperless-only docs (no KB copy). Best-effort, never breaks the re-OCR.
    paperless_audit_reindex_on_reocr: bool = True
    # After a re-OCR fixes the text, re-derive the Paperless metadata (title /
    # correspondent / document_type / tags / date) from the NOW-good content and
    # apply it in the same action — the old metadata was extracted from the garbled
    # text, so a bare re-OCR left it wrong (the "why isn't the metadata updated too"
    # gap). Best-effort; auto-applies (metadata is easily corrected, and the prior
    # state was wrong). Default on.
    paperless_audit_rederive_metadata_after_reocr: bool = True

    # === Presence Detection (BLE-based room-level) ===
    presence_enabled: bool = False                      # Master-Switch for BLE presence detection
    presence_stale_timeout: int = 120                   # Seconds before user marked absent
    presence_hysteresis_scans: int = 2                  # Consecutive scans before room change (legacy fallback when the RSSI filter is disabled)
    presence_rssi_threshold: int = -80                  # dBm, signals weaker than this are ignored
    # Asymmetric RSSI filter + margin hysteresis (#10 — the field-standard
    # ESPresense/Bermuda approach). Each room's mean RSSI is smoothed with a
    # fast attack (approaching a room) / slow release (leaving), and a room only
    # WINS if its filtered value beats the current room by the enter margin.
    presence_rssi_filter_enabled: bool = True           # ACTIVE by default (live real-world validation). True → asymmetric-filter + margin path; False → legacy raw-mean + N-consecutive-scan behavior. Set PRESENCE_RSSI_FILTER_ENABLED=false to instantly fall back to legacy. See TODOS #10 for the behaviors to watch + tune against.
    presence_rssi_filter_alpha_up: float = 0.5          # EWMA weight when a room's signal is STRENGTHENING (fast — snappy room entry)
    presence_rssi_filter_alpha_down: float = 0.1        # EWMA weight when WEAKENING (slow — damps departures + strays)
    presence_filter_fresh_seconds: float = 35.0         # a room not heard within this is treated as fading and decays toward the floor
    presence_switch_enter_margin_db: float = 8.0        # dB the challenger's FILTERED value must beat the current room by to switch (replaces the scan count)
    presence_voice_hold_seconds: float = 60.0           # Seconds a voice/auth sighting pins the room against BLE readings (0 = off: the next BLE scan may move the user at once)
    presence_voice_release_margin_db: float = 10.0      # dB above presence_rssi_threshold a room's FILTERED RSSI needs to take a user out of a voice/auth room the phone was never heard in (0 = off: any reading takes over once the hold ends). RSSI-filter path only.
    # Placement v2 (stage 1 = shadow only): a second room decision with a reject
    # option runs beside the legacy one and is LOGGED, never acted on. See
    # ha_glue/services/presence_placement.py and docs/design/ble-presence-improvement.md.
    presence_placement_v2_shadow_enabled: bool = False  # Off: the new decision is not imported, not run, not logged
    # Per-receiver parameters as JSON, keyed by satellite id:
    #   {"<satellite_id>": {"offset_db": 0, "in_room_dbm": -60, "cutoff_dbm": -80}}
    # EMPTY by default and on purpose: these are measurements of one receiver in
    # one room, there is no value that holds for another. A receiver that is not
    # listed keeps a user "home" but can never place them.
    presence_placement_v2_receivers: str = ""
    # Open-plan zones as JSON: {"<zone name>": [<room_id>, <room_id>]}. Empty = every room is its own zone.
    presence_placement_v2_zones: str = ""
    # The decision's own numbers. Choices, not measurements. Validated together
    # with the JSON above when the shadow starts; an invalid value switches the
    # shadow off with an ERROR instead of stopping the backend.
    presence_placement_v2_time_constant_seconds: float = 6.0  # Weight of a reading falls to 1/e after this long
    presence_placement_v2_fresh_seconds: float = 20.0         # A receiver "hears" the device only with a reading this young
    presence_placement_v2_margin_db: float = 10.0             # dB the claiming zone must lead every receiver outside it
    presence_placement_v2_hysteresis_db: float = 3.0          # dB the bound and the margin are relaxed by for the incumbent zone
    # Placement v2, stage 2: presence STATE follows the v2 verdicts instead of
    # the legacy decision (docs/design/ble-presence-improvement.md → stage 2).
    # Uses the receiver/zone settings above; unusable settings keep the legacy
    # decision acting, with one ERROR line. Off: byte-identical legacy path.
    presence_placement_v2_state_enabled: bool = False
    presence_household_roles: str = "Admin,Familie"     # Roles considered household members for privacy TTS
    presence_webhook_url: str = ""                      # URL to POST presence events (empty = disabled)
    presence_webhook_secret: SecretStr | None = None    # Shared secret for webhook auth (X-Webhook-Secret header)
    presence_analytics_retention_days: int = 90         # Days to keep presence events for analytics
    presence_analytics_timezone: str = "Europe/Berlin"  # Local TZ for heatmap/forecast hour+day bucketing (events stored UTC)
    presence_history_enabled: bool = True               # Persistent presence-history timeline routes + agent tool (gate; events are always persisted)
    bt_scan_enabled: bool = False                       # On-demand Bluetooth discovery scan ("scan all bluetooth devices") fanned out to satellites

    # === Announce / message-relay camera occupancy check ===
    # For a personal announcement, after the BLE gate passes, optionally take a
    # snapshot from the room's satellite camera and count people via the vision
    # model — to catch a bystander NOT tracked by BLE. Off => BLE gate only.
    announce_camera_occupancy_check: bool = True        # Use the camera check when a camera is in the room
    announce_camera_check_fail_closed: bool = False     # On snapshot/vision failure: True=block, False=fall back to BLE gate
    announce_snapshot_timeout: float = 8.0              # Seconds to wait for the satellite snapshot

    # === Media Follow Me (playback follows user between rooms) ===
    media_follow_enabled: bool = False                         # Master switch (requires presence_enabled)
    media_follow_suspend_timeout: float = 600.0                # Seconds before suspended session expires
    media_follow_resume_delay: float = 2.0                     # Delay before resuming in new room

    # === Duck-on-listen (docs/design/speaker-enrollment-redesign.md Phase 4, item 4) ===
    # When a room's satellite is LISTENING, duck the volume of media playing in
    # that room over DLNA so the far-field mic doesn't capture the room's own
    # audio (the XVF3800 has no AEC reference for a networked speaker). Restore on
    # turn end. Dark by default. The industry-standard 'duck the source' answer to
    # AEC-with-an-external-loudspeaker.
    duck_on_listen_enabled: bool = False                       # Opt-in
    duck_on_listen_volume: int = 20                            # Duck target volume 0-100 (low = removes the echo source)
    duck_on_listen_max_seconds: float = 30.0                   # Safety: restore even if the turn never returns to IDLE

    # === Radio (TuneIn) ===
    radio_enabled: bool = False
    tunein_partner_id: str = ""

    # Jellyfin has no fields here: the MCP server reads JELLYFIN_ENABLED,
    # JELLYFIN_URL, JELLYFIN_API_KEY and JELLYFIN_USER_ID from the environment
    # through config/mcp_servers.yaml.

    # === Satellite OTA Updates ===
    # FALLBACK only. The authoritative latest version is read at runtime from the
    # bundled satellite source (__version__ in renfield_satellite/__init__.py) by
    # SatelliteUpdateService.get_latest_version — so the advertised version can't
    # drift from the package actually served. This value (or the
    # SATELLITE_LATEST_VERSION env) is used only when the source isn't bundled.
    satellite_latest_version: str = "1.4.0"  # Fallback latest satellite version
    satellite_package_cache_ttl: int = Field(default=300, ge=10, le=86400)
    # Security H6: require a valid offline-signed release manifest before pushing
    # an OTA update. Default off (verify-if-present) until the release-signing
    # pipeline + per-satellite pinned public keys are in place; flip to fail-closed
    # once the fleet has the release pubkeys.
    satellite_ota_require_signature: bool = False

    # Tick for SatelliteManager.cleanup_stale. That sweep implements the
    # heartbeat timeout AND (since #1209) the stuck-update timeout, but it had
    # NO production caller — so neither ever ran. The scheduler in
    # ha_glue.bootstrap is what gives both an effect.
    satellite_cleanup_interval: int = Field(default=30, ge=5, le=3600)
    # An OTA run that reports no terminal state within this window is failed by
    # the sweep, so a satellite cannot read "wird aktualisiert" forever (#1209).
    # Generous by design: a Pi Zero install over a slow link is legitimately
    # slow, and a premature verdict would be a worse lie than a late one.
    satellite_update_timeout: float = Field(default=900.0, ge=60.0, le=86400.0)

    # === Satellite camera on a voice turn ===
    # A camera satellite photographs the room on every wake word. Off (legacy):
    # any turn with an image goes to the vision model. On: the intent model first
    # asks whether the utterance wants to SEE something; only then is the image
    # used, otherwise the turn is answered without it (also when the check fails).
    satellite_vision_query_gate_enabled: bool = False

    # === Satellite filler on a slow turn (#1576) ===
    # When the action + the phrasing of its answer run longer than
    # `satellite_filler_after_seconds`, the satellite says a fixed phrase
    # ("Moment, ich schaue nach."). Only to satellites >= 1.4.22 (they queue
    # TTS clips; an older one would DROP the answer behind the filler) and only
    # in a language with its own Piper voice. Dark by default.
    satellite_filler_enabled: bool = False
    satellite_filler_after_seconds: float = Field(default=1.5, ge=0.3, le=10.0)

    # === Rooms ===
    rooms_auto_create_from_satellite: bool = True  # Auto-create rooms when satellites register

    class Config:
        env_file = ".env"
        secrets_dir = "/run/secrets"
        case_sensitive = False
        extra = "ignore"  # Allow platform fields to coexist in the same env space


# Module-level singleton. Constructed once, on first import of this module.
ha_glue_settings = HaGlueSettings()
