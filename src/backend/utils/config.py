"""
Configuration and settings
"""
import json
import os
from functools import lru_cache
from typing import Literal

from loguru import logger
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings

# W13 — Names of fields whose Settings-class default is a placeholder
# meant to fail loudly when running against any real environment. The
# `Settings.warn_on_changeme_defaults()` validator reads each name's
# CURRENT default off `Settings.model_fields[name].default` at runtime
# and compares to the resolved value — no hand-maintained mirror string
# that can silently drift if someone changes the default literal.
#
# Update this list when introducing a new placeholder-defaulted secret.
# These are the secrets EVERY process reads (backend and workers alike),
# so the check runs wherever Settings is built.
_CHANGEME_FIELDS: tuple[str, ...] = (
    "postgres_password",
    "secret_key",
)

# Placeholder-defaulted secrets only the API process reads: the default admin
# password is used by the admin bootstrap and the password change route, never
# by a worker. The workers are not given it (one pod fewer holding a secret),
# so checking it in the Settings validator made every worker start warn about
# a secret it never uses — a warning that fires on every start trains everyone
# to skip it, a real hit included. Checked by `warn_on_api_changeme_defaults()`,
# which the API startup calls.
_API_CHANGEME_FIELDS: tuple[str, ...] = ("default_admin_password",)

_DEVELOPMENT_ENVS = frozenset({"development", "dev", "test"})


# RENFIELD_ENV values that mean "a real deployment": they arm the boot guards
# (insecure SECRET_KEY, cookie posture, self-registration). One place to extend.
_REAL_DEPLOY_ENVS = frozenset({"production", "prod", "staging"})

#: How long the responder keeps an inbound federated request, and how long
#: the asking side polls for it (`federation_query_asker.MAX_POLL_DURATION_SECONDS`).
#: Retrieval and synthesis both have to END inside it, or the far side gives
#: up on an answer that is still being made. Defined here, not in the pending
#: store, so that the settings can be validated against it.
FEDERATION_REQUEST_TTL_SECONDS = 60

#: What the two steps must leave of that window: the revocation re-checks
#: (three short sessions), storing the answer, the audit row, and the asker's
#: next poll (interval 0.5 s plus its round trip).
FEDERATION_ANSWER_HEADROOM_SECONDS = 5.0
#: How much earlier than the retrieval step's deadline the retrieval's own
#: budget ends (at most a tenth of the step): a graph expansion cancelled at
#: the budget needs a moment to let go of its statement, and the step's
#: backstop must not fire into that.
FEDERATION_RETRIEVE_CANCEL_MARGIN_SECONDS = 1.0


class Settings(BaseSettings):
    """Application settings."""

    # Edition & Feature Flags
    #
    # Each `feature_*` field maps to a UI nav item / route guard. `None`
    # means "fall through to the edition preset". Setting True or False
    # via env (e.g. FEATURE_KNOWLEDGE_GRAPH=true) overrides the preset.
    #
    # If you add a feature key to the `features` property below, ALSO add
    # the matching `feature_<name>: bool | None = None` field here —
    # otherwise Pydantic Settings has nothing to bind the env var to and
    # the override silently no-ops while the preset wins. (Cherry-pick
    # 4f3344a originally added tasks/knowledge/knowledge_graph to the
    # property without the fields, breaking per-deploy overrides until
    # this commit.)
    renfield_edition: str = "community"  # "community" (full/home) or "pro" (business, no smart home)
    feature_smart_home: bool | None = None       # None = use edition default
    feature_cameras: bool | None = None          # None = use edition default
    feature_satellites: bool | None = None       # None = use edition default
    feature_voice: bool | None = None            # None = use edition default
    feature_tasks: bool | None = None            # None = use edition default
    feature_knowledge: bool | None = None        # None = use edition default
    feature_knowledge_graph: bool | None = None  # None = use edition default

    # Day/night awareness — time-of-day windows used by services/daypart_service.py
    # to compute the current daypart (day/evening/night) for the agent prompt and
    # the `daypart_changed` hook. Windows are HH:MM in the local timezone.
    daypart_timezone: str = ""  # empty => reuse ha_glue presence_analytics_timezone, else UTC
    daypart_night_start: str = "22:00"
    daypart_night_end: str = "07:00"
    daypart_evening_start: str = "18:00"
    # Satellite LED brightness (0-31, APA102/XVF3800 scale) per daypart. The
    # backend pushes the night level to all connected satellites on the
    # `daypart_changed` → night transition (and rides it in register_ack so a
    # mid-night reconnect comes up dimmed). Animations are never disabled — only
    # their brightness is scaled. See ha_glue/services/led_dimming_service.py.
    led_day_brightness: int = 20
    led_night_brightness: int = 5

    # Database -- individual fields, for assembling DATABASE_URL dynamically
    database_url: str | None = None
    postgres_user: str = "renfield"
    postgres_password: SecretStr = "changeme"
    postgres_host: str = "postgres"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = "renfield"
    # 10 + 20 = 30 connections/process. backend + document-worker each get their
    # own pool → 2 × 30 = 60 max, comfortably under Postgres max_connections=100.
    # (Briefly bumped to 15+30 during the 2026-07-01 folder-ingest backlog flood,
    # but that only treated the symptom — the real cause was the Paperless leg
    # holding a pooled connection across a multi-second external wait on the push
    # path. That is now decoupled to the async paperless_reconciler (Design Z), so
    # the original headroom is sufficient again.) Env-overridable if the DB's
    # max_connections is raised. Do NOT push per-process total past ~45 while
    # max_connections=100 and two processes share it, or you trade pool timeouts
    # for "too many connections".
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_max_overflow: int = Field(default=20, ge=0, le=200)
    db_pool_recycle: int = Field(default=3600, ge=60, le=86400)

    # Redis
    redis_url: str = "redis://redis:6379"

    # Ollama - multi-model configuration
    ollama_url: str = "http://ollama:11434"
    ollama_model: str = "llama3.2:3b"  # Legacy fallback; recommended: qwen3:14b
    ollama_chat_model: str = "llama3.2:3b"      # Default for dev; recommended: qwen3:14b
    ollama_rag_model: str = "llama3.2:latest"   # Default for dev; recommended: qwen3:14b
    ollama_embed_model: str = "nomic-embed-text" # Default for dev; recommended: qwen3-embedding:4b (2560 dim)
    ollama_intent_model: str = "llama3.2:3b"    # Default for dev; recommended: qwen3:8b
    ollama_num_ctx: int = 32768                   # Context window for every Ollama call
    ollama_connect_timeout: float = 10.0          # TCP connect timeout in seconds (fast-fail when host is down)
    ollama_read_timeout: float = 300.0            # Read timeout for long LLM responses
    ollama_fallback_url: str = ""                 # Fallback Ollama URL if primary is unreachable (e.g. http://host.docker.internal:11434)
    ollama_vision_model: str = ""                  # Vision-capable model (e.g. "minicpm-v"). Empty = vision disabled.
    ollama_vision_url: str | None = None         # Separate Ollama URL for vision model (default: ollama_url)
    # Paperless metadata extraction — per docs/design/paperless-llm-metadata.md
    # § 2. Vision-first on scanned docs, Docling text-layer shortcut for
    # plain-text PDFs/docx/md. Empty → falls back to ollama_vision_model,
    # then ollama_chat_model. The extractor uses whichever is set.
    paperless_extraction_model: str = ""
    #: The name of THIS instance as the scan target registry carries it
    #: (`household`, `xidra`). Empty means: unknown.
    #:
    #: 🛑 Until 2026-10-27 an instance did not know itself -- it carried only its
    #: Ed25519 federation key, which is not a readable name. That gap made the
    #: following bug possible: a scan from the household to xidra delivers a
    #: completion notice WITH xidra's document id to the household. Since
    #: both instances keep their own sequences, that id exists here too --
    #: for a different document. A button on it does not go nowhere but
    #: somewhere wrong.
    #:
    #: 🛑 FAIL-CLOSED: if the value is empty, EVERY targeted reference counts as
    #: remote. So an unconfigured instance never links wrongly -- it does not
    #: link at all. Design: `docs/design/cross-instance-document-reference.md`.
    instance_id: str = ""
    ollama_embed_url: str | None = None          # Separate Ollama URL for embeddings (default: ollama_url)

    # Voice-server (B.4) — when set, backend's /api/voice/voice-chat
    # orchestrator delegates STT + TTS to the voice-server pod instead
    # of running them in-process. None = legacy in-process path
    # (whisper_service + piper_service). After B.4 lands the in-process
    # path becomes a fallback for dev environments without a
    # voice-server deployment.
    voice_server_url: str | None = None

    # When False, the backend sends NO bearer token to the voice-server, so a
    # voice-server running auth_required=false treats the call as anonymous.
    # Set False on an instance that shares ANOTHER instance's voice-server: its
    # own SECRET_KEY differs, so a token it minted would fail signature
    # verification (401) even though the voice-server is "unauthenticated" (that
    # flag only skips auth for a MISSING token, not a present-but-invalid one).
    # Default True = the normal same-instance path (local-mode JWT validation).
    # Interim until the shared voice-server gets real multi-tenant auth.
    voice_server_auth_enabled: bool = True

    # Client id for the shared voice-server's registry auth (AUTH_MODE=registry).
    # When set, the backend sends it as the X-Voice-Client header on every
    # voice-server call so the server routes token verification to THIS product's
    # backend (or honors its anonymous row). Empty = omit the header, which keeps
    # the legacy local/callback single-tenant voice-servers working unchanged.
    # Each deployment sets its own: reva=reva, xidra=xidra, household=renfield.
    voice_client_id: str = ""

    # Client id the BROWSER sends as ?client= on its /ws/voice handshake to the
    # shared registry voice-server. NOT the same thing as voice_client_id above
    # (that one is the backend→voice-server header, e.g. the household's
    # anonymous row): the browser id selects the registry row whose verify_url
    # points back at THIS instance, so a user's scope:"voice" token is verified
    # by the backend that minted it. Exposed to the frontend as `voice_client_id`
    # in /api/config/features (runtime, so one shared frontend image serves every
    # instance). Empty = the frontend falls back to the build-time
    # VITE_VOICE_CLIENT_ID, else omits the parameter (household: byte-identical).
    # xidra=xidra. Restricted charset: it lands in a URL query string.
    voice_browser_client_id: str = Field(default="", pattern=r"^[a-z0-9_-]{0,64}$")

    # Home Assistant / Frigate settings moved to ha_glue/utils/config.py
    # (see `HaGlueSettings`). Access via:
    #     from ha_glue.utils.config import ha_glue_settings
    # Env var names (HOME_ASSISTANT_URL, HOME_ASSISTANT_TOKEN, FRIGATE_URL,
    # FRIGATE_TIMEOUT) are unchanged.

    # n8n — field exists so .env can set N8N_API_URL for the n8n-mcp stdio subprocess
    n8n_api_url: str | None = None

    # MCP integration toggles (used by mcp_servers.yaml)
    weather_enabled: bool = False
    # Home location for the kiosk weather tile (city or postal code). Empty =
    # no weather tile on /kiosk. Kept in the env, never in git (no real place
    # names committed). Consumed by the kiosk weather push (api/websocket/kiosk_data.py).
    kiosk_weather_location: str = ""
    # The place this installation stands in (city or postal code): the weather
    # tool uses it when a question names no place. Empty = the kiosk's place
    # above, and with both empty the agent asks. Env only, never in git.
    home_location: str = ""
    news_enabled: bool = False
    search_enabled: bool = False
    calendar_enabled: bool = False

    # Language
    default_language: str = "de"
    supported_languages: str = "de,en,it,fr"  # Comma-separated list of supported languages
    whisper_model: str = "base"
    # Recommended overrides via env: WHISPER_MODEL=medium for CPU production,
    # WHISPER_MODEL=large-v3 on GPU hosts (~3 GB VRAM in float16).
    whisper_device: str = "cpu"  # "cpu" or "cuda" — set WHISPER_DEVICE=cuda on GPU hosts
    whisper_compute_type: str = "int8"  # CPU default. Use "float16" with device=cuda; "int8_float16" is the GPU low-memory mode.
    whisper_beam_size: int = 5
    whisper_initial_prompt: str = ""  # Empty = no context bias (Renfield is an open system)
    piper_voices: str = "de:de_DE-thorsten-high,en:en_US-amy-medium"  # Language:Voice mapping
    piper_default_voice: str = "de_DE-thorsten-high"  # Fallback voice when requested language has no entry in piper_voices
    # TTS LRU cache for synthesized WAV bytes. Keyed on (voice, text). 0 disables.
    # Repeated confirmations ("Verstanden", "Bestätigt", "Wird erledigt") dominate
    # household TTS; caching them avoids redundant ONNX inference. Each WAV is
    # ~50-200 KB; default of 256 caps memory at ~50 MB.
    tts_cache_size: int = 256
    # Bound concurrent inference so a burst of N satellites speaking at once
    # doesn't OOM the box. faster-whisper / piper are thread-safe at the model
    # level, so the Semaphore gates request submission, not the model itself.
    whisper_max_concurrent: int = 2
    tts_max_concurrent: int = 4

    # Audio Preprocessing (for better STT quality)
    whisper_preprocess_enabled: bool = True       # Enable audio preprocessing before Whisper
    whisper_preprocess_noise_reduce: bool = True  # Enable noise reduction (removes background noise)
    whisper_preprocess_normalize: bool = True     # Enable audio normalization (consistent volume)
    whisper_preprocess_target_db: float = -20.0   # Target dB level for normalization

    # Speaker Recognition
    speaker_recognition_enabled: bool = True      # Enable speaker recognition
    # P0 of docs/design/voice-identity-wakeword-verification.md (fail-loud
    # fallback): the in-process SpeechBrain ECAPA and the voice-server ONNX
    # ECAPA do NOT share a representation space, yet both historically wrote
    # into the same speaker tables. Default OFF = the backend refuses to
    # extract/compare/store SpeechBrain embeddings (STT itself still works);
    # each refusal logs a WARNING + increments
    # renfield_speaker_inprocess_embedding_blocked_total. Only set True in a
    # dev environment that has NO voice-server and accepts a separate,
    # incompatible embedding space.
    speaker_inprocess_embeddings_enabled: bool = False
    speaker_recognition_threshold: float = 0.25  # Minimum similarity for positive identification (0-1)
    speaker_recognition_device: str = "cpu"      # Device for inference: "cpu" or "cuda"
    speaker_auto_enroll: bool = True             # Auto-create unknown speakers and save embeddings
    speaker_continuous_learning: bool = True     # Add embeddings to known speakers on each interaction
    # Phase 0 quality gating (docs/design/speaker-enrollment-redesign.md). Dark by
    # default → matching/enroll byte-identical when off. On: L2-normalize each
    # embedding before averaging the reference centroid; skip auto-enroll +
    # continuous-learning for too-short turns; only reinforce a profile on a
    # strong match (stops the noisy-turn pollution loop). Duration is best-effort
    # (only the voice-server HTTP paths pass it today; the WS frame doesn't yet).
    speaker_quality_gating_enabled: bool = False
    speaker_recognition_min_duration_s: float = 1.0   # too-short turns don't enroll/reinforce
    speaker_continuous_learning_min_confidence: float = 0.45  # only reinforce on a strong match
    # Controlled enrollment (Phase 1): a deliberate, guided, quality-gated flow
    # that builds ONE trusted reference profile per person via the voice-server
    # ONNX model (same as inference). A sample must be >= min_duration; the set
    # must have >= min_samples that mutually cohere (mean pairwise cosine >=
    # min_cohesion) or the enrollment is rejected — the anti-pollution key.
    speaker_enroll_min_duration_s: float = 2.0
    speaker_enroll_min_samples: int = 3
    speaker_enroll_min_cohesion: float = 0.5
    # Phase 3 (controlled recognition, docs/design/speaker-enrollment-redesign.md).
    # Dark by default → passive recognition unchanged. When ON: identify a turn
    # against ENROLLED reference profiles only, require the best match to beat the
    # runner-up by `speaker_match_min_margin`, do NOT auto-enrol on a miss (a
    # quality-passing unknown goes to the review bucket instead), and never
    # reinforce a reference profile from a passive turn (references are immutable).
    speaker_controlled_enrollment_enabled: bool = False
    speaker_match_min_margin: float = 0.1       # best must beat 2nd-best by this
    speaker_review_bucket_cap: int = 200        # max retained review candidates
    # Per-user vocabulary corpus capture (Phase B-3 follow-up). Confirmed-
    # speaker transcripts are appended to speaker_vocabulary_corpus and a
    # daily batch job rebuilds the per-user vocab table for STT bias.
    speaker_vocab_capture_enabled: bool = True
    speaker_vocab_rebuild_interval_seconds: int = 86400  # Daily

    # Room Management / Satellite OTA moved to ha_glue/utils/config.py.

    # Output Routing
    advertise_host: str | None = None  # Hostname/IP that external services (like HA) can reach
    advertise_port: int = 8000            # Port for advertise_host
    advertise_scheme: Literal["http", "https"] = "http"  # URL scheme for advertise_host-built media URLs. https requires renderers to resolve+trust advertise_host's cert. Pair https with ADVERTISE_PORT=443.
    backend_internal_url: str = "http://backend:8000"  # Internal URL for Docker networking (fallback when advertise_host not set)

    # Wake Word Detection (the on/off switch is per device: satellites decide
    # locally, the browser stores it in localStorage — there is no server flag)
    wake_word_default: str = "hey_renfield"  # Default wake word
    wake_word_threshold: float = 0.5
    wake_word_cooldown_ms: int = 2000

    # Satellite OTA Updates — moved to ha_glue/utils/config.py.

    # Agent (ReAct Loop)
    agent_enabled: bool = False           # Opt-in, disabled by default
    agent_max_steps: int = Field(default=12, ge=1, le=50)
    agent_step_timeout: float = Field(default=30.0, ge=1.0, le=300.0)
    agent_total_timeout: float = Field(default=120.0, ge=5.0, le=600.0)
    agent_model: str | None = None     # Optional: separate model for agent (default: ollama_model)
    agent_ollama_url: str | None = None # Optional: separate Ollama instance for agent (default: ollama_url)

    # Follow-up suggestion chips (chat-ui roadmap item 2). Opt-in/dark. After an
    # assistant answer, a small best-effort LLM call proposes 2-4 tappable
    # follow-up questions, attached to the `done` frame (ephemeral, not persisted).
    # Failure/timeout silently yields no chips — never blocks the turn.
    followup_chips_enabled: bool = False
    # Chat document links: a provenance chip OPENS its document. With the flag
    # on, Paperless tool results (`search_documents`, `get_document`) and the
    # direct RAG path produce source chips too, and every source carries a
    # SERVER-built open target (`paperless_url`, only when PAPERLESS_PUBLIC_URL
    # is set -- never the backend-facing API URL). Off: the `done` frame and
    # `message_metadata.sources` are byte-identical to before
    # (`api/websocket/document_sources.py`). Env: CHAT_DOCUMENT_LINKS_ENABLED.
    chat_document_links_enabled: bool = False
    # Turn privacy: each conversational turn carries a TurnContext whose state
    # (unknown/normal/private) is decided by `classify_turn` hooks; a private
    # turn later keeps its content on the host. Off: open_turn() calls no hook
    # and returns an unknown turn (services/turn_privacy.py). Env:
    # TURN_PRIVACY_ENABLED.
    turn_privacy_enabled: bool = False
    followup_chips_model: str = ""              # "" → ollama_intent_model (small/fast tier)
    followup_chips_count: int = Field(default=3, ge=1, le=5)
    followup_chips_timeout_seconds: float = Field(default=5.0, ge=1.0, le=30.0)

    # Per-user server→browser event push (/ws/user): content-free "refetch"
    # signals so KB surfaces reflect server-side changes (ingest/paperless/simba)
    # without polling or a manual reload. Redis pub/sub bridge → per-pod
    # subscriber → local WS fan-out. On by default (kill-switch, not dark).
    # See docs/design/user-events-ws.md.
    user_events_enabled: bool = True
    # Server-side coalescing window: a burst of same-(user,type) events collapses
    # to one fan-out per window (folder-ingest-backlog guard). <=0 disables.
    user_events_coalesce_window_seconds: float = Field(default=1.0, ge=0.0, le=30.0)

    # OpenAI-compatible LLM endpoint (e.g. llama-server). When set, the agent
    # tier (and optionally chat/RAG/intent via per-tier overrides below) routes
    # through this endpoint instead of Ollama. The URL must include the
    # OpenAI-compatible path prefix, typically `…/v1`.
    llm_openai_base_url: str | None = None
    llm_openai_api_key: SecretStr | None = None    # Any non-empty string is accepted by llama-server
    llm_openai_model: str = "qwen3.6"               # Logical model name exposed by the server (`--alias`)
    # Reasoning-effort control for reasoning models behind the OpenAI-compat
    # endpoint ("minimal"/"low"/"medium"/"high"/"none"; provider-dependent).
    # Emitted as `reasoning_effort` in the request body ONLY when set —
    # OpenRouter/OpenAI-style APIs honor it, llama-server ignores unknown
    # fields, and the default (None) keeps local deployments byte-identical.
    # Without it, reasoning models (GLM-5.x, Kimi, DeepSeek) run at their
    # default (high) effort: measured ~30s time-to-first-token per agent
    # step, ~100s per multi-step turn. Literal-validated: a typo here would
    # otherwise 400 EVERY call on enum-validating providers across all tiers
    # riding the endpoint.
    llm_openai_reasoning_effort: Literal["minimal", "low", "medium", "high", "none"] | None = None
    # A model server that takes a response schema only with an object at its
    # root (Basalt 0.12.0 answers 400 to a root union or root array; llama-server
    # enforces any root). On: the client names the type of a union and sends any
    # other root inside an object, taking it out of the reply again. Off (the
    # default) the schema goes out as the caller built it -- on llama-server the
    # wrapped form moved qwen3.6's area choice (measured 2026-12-30, chat
    # catalog 343 -> 329 of 350), so it is sent only where the server needs it.
    llm_openai_schema_object_root: bool = False
    # Per-tier opt-in: when True, that tier uses llm_openai_base_url instead of Ollama.
    # `agent` defaults to True if llm_openai_base_url is set; chat/rag/intent default
    # to following the agent setting unless explicitly overridden.
    llm_openai_for_agent: bool | None = None
    llm_openai_for_chat: bool | None = None
    llm_openai_for_rag: bool | None = None
    llm_openai_for_intent: bool | None = None
    llm_openai_for_kg: bool | None = None
    llm_openai_for_memory: bool | None = None

    # In-cluster LLM fallback (resilience). The OpenAI-compat primary
    # (llm_openai_base_url, e.g. the external cuda.local llama-server) is a
    # single point of failure: when it is UNREACHABLE the chat/agent/intent
    # call raises and the whole turn fails (observed outage 2026-08-08). When
    # this is on, a connection-level failure against the primary is
    # transparently retried against the in-cluster Ollama (ollama_url) so a
    # downed external GPU box degrades to the local model instead of a total
    # outage. Recovery is automatic: every call tries the primary first.
    # Off by default (opt-in per instance). Only the OpenAI-compat path needs
    # this — the Ollama path already has ollama_fallback_url.
    llm_openai_fallback_enabled: bool = False
    # Model to use on the Ollama fallback. The primary's model name (its alias
    # like "qwen3.6", or a per-role name) is NOT reused — it may not exist on
    # Ollama and would 404 during the very outage this covers. On fail-over EVERY
    # tier that routes here (chat/agent/intent) uses THIS one known-resident
    # model. Empty => ollama_model (recommended: qwen3:14b, pulled in-cluster).
    llm_openai_fallback_model: str = ""

    # Separate OpenAI-compatible endpoint for embeddings (a llama-server pod
    # configured with `--embedding`, hosting an embedding-specific GGUF like
    # Qwen3-Embedding-4B). When set, embeddings route here instead of Ollama.
    llm_openai_embed_base_url: str | None = None
    llm_openai_embed_model: str = "qwen3-embedding"
    # Context window of the external OpenAI-compat server (must match the
    # llama-server's --ctx-size). Used ONLY for the backend-side token budget
    # (_enforce_token_budget) when the agent tier routes to that server — the
    # server itself ignores client num_ctx. None = budget against
    # ollama_num_ctx (legacy behavior). Caveat: with llm_openai_fallback_enabled
    # a prompt wider than ollama_num_ctx degrades on fail-over (the in-cluster
    # fallback model still runs at ollama_num_ctx and truncates).
    # Bounded so a fat-fingered/negative value fails at startup instead of
    # silently disabling budget enforcement (negative max → negative
    # utilization → reduction never fires).
    llm_openai_num_ctx: int | None = Field(default=None, ge=1024, le=2_000_000)
    agent_conv_context_messages: int = 12  # Number of conversation history messages in agent loop
    conversation_summary_threshold: int = 10  # Trigger LLM summary when message count exceeds this
    agent_roles_path: str = "config/agent_roles.yaml"  # Path to agent role definitions
    agent_router_timeout: float = 30.0    # Timeout for router classification LLM call (seconds)
    agent_router_model: str | None = None  # Dedicated router model (default: ollama_intent_model)
    agent_router_url: str | None = None    # Dedicated Ollama URL for router (default: agent_ollama_url)
    agent_orchestrator_enabled: bool = False  # Enable cross-MCP query orchestration (opt-in)
    # Card-emit-inline (card-flip UX fix). When True, the WebSocket chat
    # handler awaits the `build_assistant_card` hook AFTER the agent loop
    # produces its final answer but BEFORE the `done` marker, and emits
    # the card in the same logical event as the streamed prose. When
    # False (default), the call site is dormant and cards are emitted by
    # the fire-and-forget `post_message` hook after `done` (legacy
    # behaviour — prose appears, card overlays it ~1s later).
    #
    # Default False on purpose: the renfield call site and the Reva-side
    # `on_post_message` card-branch gate land as separate PRs with a
    # submodule bump between. A deploy window with new-renfield +
    # old-Reva would emit TWO cards (chat_handler inline AND the
    # un-gated post_message hook) if this defaulted True. Ship both
    # halves, deploy, verify both SHAs in /api/health, THEN flip to True
    # via a ConfigMap patch (no rebuild) — and flip back the same way if
    # `reva_cards_render_errors_total` spikes. See the Reva repo
    # docs/plans/card-emit-inline.md "Rollout" section.
    card_emit_inline: bool = False
    # W5 — previously hardcoded timeouts now configurable
    agent_preselect_timeout: float = Field(default=10.0, ge=1.0, le=60.0)
    """Timeout for tool pre-selection LLM call in agent_service.py:_preselect_tools.
    Short JSON-only response, deterministic — keep low to fail fast."""
    # Binds the tool preselect's answer to a JSON schema (root array, `enum`
    # over the offered names). Dark: the `false` path is byte-identical to the
    # old one, and the prompt is the same either way.
    agent_preselect_typed: bool = False
    agent_preselect_prompt_dump: bool = False
    """Logs the COMPLETE preselect prompt at INFO. Dark.

    🛑 The prompt contains the user's message UNTRUNCATED -- the regular line
    shows only `message[:60]`. Hence a switch of its own rather than
    `LOG_LEVEL=DEBUG`: the sink in `main.py` is GLOBAL and has one level, so a
    DEBUG run would also capture `conversation_service` and
    `conversation_memory_service`, which log stored messages and memory
    excerpts. This switch opens exactly one line, and only that one.

    Turn it on for a diagnosis, run the query in question, turn it off.
    Used on 2026-10-26: `scanne nach x-idra` reproducibly reached for the
    search, and the input signature proved reproducibility -- but WHAT was in
    the prompt could not be read anywhere, and every reconstruction (6, then 10
    of 33 tools) chose correctly and therefore proved nothing."""
    agent_prompt_dump_dir: str = ""
    """Directory for the per-call agent payload dump (#1793). Empty = off.

    🛑 The files hold EVERYTHING sent to the model (memory, document
    excerpts, conversation). Only together with
    `agent_prompt_dump_session_prefix`; see `services/agent_prompt_dump.py`."""
    agent_prompt_dump_session_prefix: str = ""
    """Only sessions whose `session_id` starts with this are dumped (#1793).
    🛑 Empty = NO session is dumped, even with a directory set. Use a prefix
    that matches synthetic canary sessions only, switch off afterwards."""
    agent_preselect_empty_means_none: bool = False
    """An empty preselect answer (`[]`) means "this task needs no tool" (#1599).

    Off (default): `[]` is treated like an unusable answer and the agent gets
    ALL tools -- the old behaviour, byte-identical. On: the agent gets none,
    except what a user correction pins. Only a cleanly parsed EMPTY LIST takes
    this path; malformed JSON, a timeout or only unknown names still fall back
    to all tools.

    Measured before building (agent_trajectories, 2026-10-21..11-20): of 35
    turns that ran with all tools after the preselect gave nothing usable, 34
    called no tool at all."""
    orchestrator_synthesis_timeout: float = Field(default=30.0, ge=5.0, le=300.0)
    """Timeout for orchestrator's synthesis call (combine sub-agent results into one answer)."""
    orchestrator_deterministic_merge: bool = True
    """Phase 0 of the typed-contracts plan. When True (default), the combined
    multi-domain answer is assembled DETERMINISTICALLY by juxtaposing each
    sub-agent's own answer under a role-keyed header — instead of the LLM
    synthesizer (_synthesize). This removes the drop / conflate / cross-label
    failure surface (a section is bound to its own sub-agent and cannot be
    dropped or mislabeled) and removes an LLM round-trip per multi-domain turn.
    Kill-switch: set False to revert to _synthesize (Tier 3 break-glass).
    See docs/architecture/orchestrator-typed-contracts-plan.md."""
    orchestrator_typed_planner: bool = True
    """Phase 4b of the typed-contracts plan. When True (default), detect_multi_domain
    constrains the planner LLM to a typed plan schema (json_schema, role as an
    ENUM of eligible roles) via constrained decoding — so the plan is always
    valid parseable JSON with valid roles (eliminating the free-text parse
    failures that silently collapsed a real multi-domain query to single-role,
    and the invalid-role entries). Kill-switch: set False to use the legacy
    free-text prompt + substring-JSON parse. The parser handles both shapes, so
    a flip is safe either way."""
    orchestrator_typed_contracts: bool = True
    """Phase 2/3 of the typed-contracts plan. When True (default), a domain with
    a registered DomainContract (services.domain_contract) is rendered Tier 1 —
    the merge runs the contract's produce→verify→render on the sub-agent's tool
    data, instead of juxtaposing its prose (Tier 2). Only affects domains that
    have a registered contract; all others stay Tier 2. A contract that declines
    (produce→None), fails verification, or raises demotes to Tier 2. Kill-switch:
    set False to force every domain to Tier 2 (prose juxtaposition)."""

    # MCP Client (Model Context Protocol)
    mcp_enabled: bool = False             # Opt-in, disabled by default
    mcp_config_path: str = "config/mcp_servers.yaml"
    # Directory of instance-local MCP server stanzas (`*.yaml`, each with its own
    # `servers:` list), loaded AFTER mcp_config_path and appended to it. For
    # servers that belong to one installation but not to the shared repo file:
    # the shared file is swapped wholesale on every deploy, so a stanza appended
    # to it by hand is silently dropped by the next one. An overlay entry may
    # not redefine a server already in mcp_config_path (skipped with an error).
    # A missing directory is normal and means "no local servers".
    mcp_config_overlay_dir: str = "config/mcp.d"
    mcp_refresh_interval: int = 60        # Background refresh interval (seconds)
    mcp_connect_timeout: float = 10.0     # Connection timeout per server (seconds)
    mcp_call_timeout: float = 30.0        # Tool call timeout (seconds)
    # Paperless consume-poll timeout: await_consume_result blocks until Paperless
    # finishes OCR-consuming an uploaded doc, which on a fresh/slow instance exceeds
    # the 30s mcp_call_timeout — that cut-off left the doc un-settled → re-enqueued →
    # RE-UPLOADED → duplicates (2026-07). The leg passes this as a per-call timeout
    # override so the first consume verdict actually arrives (no retry, no duplicate).
    # Raised 120→300 in 2026-08: xidra consume averages ~162s (max ~517s), above the
    # old 120s, so the first inline await usually settles in one pass. The durable
    # loop fix is the task_id re-poll guard in folder_ingest_paperless._leg — this
    # just reduces how often a doc falls through to that retry path.
    paperless_consume_timeout_s: float = 300.0
    # SHORT timeout for the re-poll of a PRIOR task_id (the idempotency guard on a
    # refile retry). Must stay small and DISTINCT from paperless_consume_timeout_s:
    # the document worker is replicas:1 and processes entries sequentially, so a
    # batch of stuck docs each blocking ~300s would starve normal ingest. A prior
    # task that already finished returns terminal immediately; one still consuming
    # returns fast — we do not wait out a fresh consume here.
    paperless_refile_poll_timeout_s: float = 30.0
    # Paperless REST base URL + token (same values the paperless MCP gets via
    # mcp_servers.yaml). Read by the backend for the read-only checksum lookup
    # that links a filed KB doc to its real Paperless document id when the
    # consume task returns SUCCESS with no related_document (#1166), and as the
    # FALLBACK base of the "open in Paperless" link. Env: PAPERLESS_API_URL / _TOKEN.
    #
    # 🛑 Declared ONCE. Until 2026-10-31 a second `paperless_api_url: str = ""`
    # stood further up; Pydantic silently let this later one win, so the
    # effective type has always been `str | None`. Every reader uses
    # `or ""`, so None and "" both mean: not configured.
    paperless_api_url: str | None = None
    #: Browser-facing base URL of the Paperless UI, for links out of Renfield
    #: (`api.routes.knowledge.paperless_document_url`). Env: PAPERLESS_PUBLIC_URL.
    #:
    #: 🛑 Split from the API URL on purpose: the API URL is what the BACKEND
    #: reaches (a container name such as `http://paperless:8000` on compose, a
    #: LAN address in the household) and is often useless in a browser.
    #: Unset/empty means: fall back to `paperless_api_url` -- the behaviour
    #: before the split, byte-identical. Both empty means: no link.
    paperless_public_url: str | None = None
    paperless_api_token: str | None = None
    mcp_max_response_size: int = Field(default=131072, ge=1024, le=524288)  # 128KB max response — accommodates list_correspondents on real corpora (~70KB at ~900 entries) without truncating mid-payload
    # MCP exponential-backoff for reconnect / transient failures
    mcp_backoff_initial_delay: float = Field(default=1.0, ge=0.1, le=60.0)
    mcp_backoff_max_delay: float = Field(default=300.0, ge=1.0, le=3600.0)
    mcp_backoff_multiplier: float = Field(default=2.0, ge=1.0, le=10.0)
    mcp_backoff_jitter: float = Field(default=0.1, ge=0.0, le=1.0)

    # W5 — previously hardcoded timeouts now configurable
    geocode_http_timeout: float = Field(default=8.0, ge=1.0, le=30.0)
    """HTTP timeout for the Nominatim geocode httpx client in mcp_client.py."""
    federation_synthesis_timeout: float = Field(default=30.0, ge=5.0, le=59.0)
    """Federation responder synthesis timeout. It has to fit inside the
    responder TTL together with the retrieval; the field range alone does not
    say that, `assert_federated_answer_fits_its_window` does."""
    atom_fanout_source_timeout: float = Field(default=20.0, ge=0.1, le=29.0)
    """Deadline for ONE source of an atom fan-out that runs on own sessions
    (today: the federated retrieval). A source over it is cancelled and
    counted as crashed; the others still make the answer. The sources run
    side by side, so this is also the bound of the fan-out. It must not
    exceed `federation_retrieve_budget` (validated at startup)."""

    # Agent Advanced
    agent_history_limit: int = Field(default=20, ge=1, le=100)       # Max history steps in agent loop
    agent_response_truncation: int = Field(default=2000, ge=100, le=50000)  # Max chars for tool response truncation
    agent_budget_threshold: float = Field(default=0.85, ge=0.5, le=0.99)   # Token budget utilization threshold (triggers reduction above this)
    # Soft prompt target (#1104): OPTIONAL second, lower bound. Above it (but
    # under the hard threshold) ONLY the adaptive tool-result pass runs, sized
    # to this target — prefill-latency control on large-context servers without
    # sacrificing history/memory/documents. None = off (hard budget only).
    agent_prompt_target_tokens: int | None = Field(default=None, ge=1024, le=2_000_000)
    # Per-message char cap when compressing conversation history into the agent
    # prompt (_compress_history_message). Raise together with llm_openai_num_ctx
    # to actually exploit a large server-side context window.
    agent_history_message_max_chars: int = Field(default=500, ge=100, le=50000)
    # Char cap for text-form tool results in the agent scratchpad
    # (AgentContext.build_history_prompt step.content path). Structured results
    # are governed by tool_result_budget_chars / the token budget instead.
    agent_tool_result_text_max_chars: int = Field(default=8000, ge=500, le=500000)
    agent_parallel_tools: bool = True                                       # Allow multi-action in single step
    # Calls one reply may run at once. A longer list runs NOTHING and the model
    # is told. Keep it at or below agent_history_limit / 4: a step is two
    # history entries per call, and the model must still see the step before.
    agent_max_parallel_calls: int = Field(default=5, ge=2, le=20)
    agent_orchestrator_parallel: bool = True                                # Run orchestrator sub-agents in parallel

    # Embeddings
    embedding_dimension: int = Field(default=768, ge=128, le=4096)   # Embedding vector dimension

    # RAG (Retrieval-Augmented Generation)
    rag_enabled: bool = True
    rag_chunk_size: int = Field(default=512, ge=64, le=4096)
    rag_chunk_overlap: int = Field(default=50, ge=0, le=512)
    rag_top_k: int = Field(default=20, ge=1, le=100)
    rag_similarity_threshold: float = Field(default=0.4, ge=0.0, le=1.0)

    # Hybrid Search (Dense + BM25 via PostgreSQL Full-Text Search)
    rag_hybrid_enabled: bool = True           # Enable hybrid search (BM25 + dense)
    rag_hybrid_bm25_weight: float = Field(default=0.5, ge=0.0, le=1.0)
    rag_hybrid_dense_weight: float = Field(default=0.5, ge=0.0, le=1.0)
    rag_hybrid_rrf_k: int = 60                # RRF constant k (standard: 60)
    rag_hybrid_fts_config: str = "german"     # PostgreSQL FTS config: simple/german/english

    # Embedding
    # Timeout for a single embedding call. Sized to survive a cold model load: the
    # embed model can be evicted to CPU under GPU/VRAM pressure on a shared Ollama, so
    # the FIRST embed after eviction cold-loads (~10s) and, under concurrent chat +
    # bulk-ingest load, can queue further. A too-tight timeout silently DROPS the chunk
    # (→ unsearchable / parent-only docs), so favour reliability over failing fast.
    rag_embedding_timeout: float = 60.0
    # Longest text sent to the embedding model in ONE request (#1825 review).
    # Longer chunk texts are embedded in parts and the vectors pooled — nothing
    # is dropped. The server's real context limit is not in our config (no
    # num_ctx is sent with an embedding request), so this stays well below the
    # smallest context an Ollama embedding model runs with (2048 tokens at a
    # pessimistic ~2 chars/token for numbers and tables). Normal chunks
    # (RAG_CHUNK_SIZE 512 MiniLM tokens ≈ 2 000 chars + a context prefix) are
    # never split. A part the server still rejects as too long is halved.
    rag_embed_max_chars: int = Field(default=4000, ge=500, le=100_000)

    # W5 — RAG eval LLM timeouts (previously hardcoded as 60 / 30 in rag_eval_service.py)
    rag_eval_answer_timeout: float = Field(default=60.0, ge=10.0, le=300.0)
    """Timeout for the eval pipeline's answer-generation LLM call."""
    rag_eval_score_timeout: float = Field(default=30.0, ge=5.0, le=180.0)
    """Timeout for the eval pipeline's per-criterion LLM-as-judge scoring call."""

    # Context Window Retrieval
    rag_context_window: int = 1               # Adjacent chunks per direction (0=disabled)
    rag_context_window_max: int = 3           # Maximum allowed window size

    # Contextual Retrieval (LLM-generated context prefix per chunk)
    rag_contextual_retrieval: bool = True      # Generate context prefix during ingestion
    rag_contextual_model: str | None = None    # LLM model for context generation (default: ollama_chat_model)

    # Parent-Child Chunking
    rag_parent_child_enabled: bool = True      # Small chunks for retrieval, large for context
    rag_child_chunk_size: int = Field(default=256, ge=64, le=2048)
    rag_parent_chunk_size: int = Field(default=1024, ge=256, le=4096)

    # Reranking
    rag_rerank_enabled: bool = True            # Rerank results with dedicated model
    rag_rerank_model: str = "mxbai-rerank-base-v1"
    rag_rerank_top_k: int = Field(default=5, ge=1, le=50)  # Final results after reranking
    # Per-chunk char cap when internal.knowledge_search assembles its context
    # block (services/knowledge_tool.py). 0 = no cap: the chunker already bounds
    # a chunk, and a cut one hides the passage the search found.
    knowledge_context_chunk_chars: int = Field(default=0, ge=0, le=100_000)

    # OCR Processing
    rag_force_ocr: bool = False               # Always force full-page OCR (ignores embedded text)
    rag_ocr_auto_detect: bool = True          # Auto-detect garbled embedded text and re-run with OCR
    rag_ocr_space_threshold: float = 0.03    # Space ratio below this triggers auto OCR (default 3%)
    # Page-raster scale for the force_full_page_ocr converter. Memory during a
    # full-page-OCR pass scales ~quadratically with this (a multi-page PDF rasters
    # every page at this factor). 2.0 doubled accuracy-vs-memory; dropped to 1.5 to
    # keep the OCR re-conversion within the worker/backend 6Gi limit after a hybrid
    # doc OOM'd ingestion (the Docling-default → force-OCR re-conversion held two
    # converters + rasters at once). Raise toward 2.0 only if OCR accuracy regresses
    # AND the memory limit is also raised.
    rag_ocr_images_scale: float = Field(default=1.5, ge=0.5, le=4.0)
    # Hard upper bound on ONE Docling conversion (standard, forced full-page OCR,
    # or the re-OCR retry -- each call on its own), #1828. Before it one
    # pathological PDF held the single-consumer document worker forever. A
    # timeout fails the document as `conversion_timeout`. Sized from a
    # measurement (2026-12-20, shipped image, 2 CPUs = the worker pod's limit):
    # the slowest pipeline was the STANDARD conversion of an image-only page at
    # 12.9 s/page (full-page Tesseract OCR 6.2 s/page, a text PDF 1.5 s/page), so
    # a 200-page scan needs ~2600 s; 5400 s leaves a 2x margin.
    rag_conversion_timeout_s: float = Field(default=5400.0, ge=10.0, le=86400.0)
    # How a timeout ends the conversion (services/docling_conversion.py). False:
    # a thread that is abandoned and runs on until Docling returns. True: a
    # spawned child process holding the converters, killed on a timeout (~5 s
    # model load once per process and again after a kill, ~0.6 GB for the second
    # interpreter). Dark by default.
    rag_conversion_subprocess_enabled: bool = False
    # OCR engine for the force_full_page_ocr re-run converter (the pass that
    # reprocesses garbled/scanned docs). "tesseract" (default) won a 148-doc eval
    # over EasyOcr on the flagged corpus (bin/run_ocr_engine_eval.py --all-flagged,
    # 2026-07): 111/148 improved, only 8 regressed, mean quality-gate drop 0.68→0.30,
    # no speed penalty (~22s/doc). Needs tesseract-ocr + deu/eng traineddata in the
    # image (added to the backend Dockerfile 2026-07). FAILS SAFE to EasyOcr if the
    # tesseract CLI/binding is unavailable, so ingest never crashes. "easyocr" keeps
    # the legacy engine. Tesseract lang codes are ISO 639-2 (deu/eng) vs EasyOcr de/en.
    # Literal so a typo (e.g. RAG_OCR_ENGINE=tesserac) fails fast at config load
    # instead of silently routing to the EasyOcr else-branch.
    rag_ocr_engine: Literal["tesseract", "easyocr"] = "tesseract"
    # VLM re-OCR fallback: when Tesseract/EasyOCR output still scores low-quality
    # (rotated / poor scan → character-level garble), render the page(s) and let the
    # vision model transcribe them (robust to orientation/noise). Only used if the
    # VLM result scores strictly better. Dark by default (opt-in per instance);
    # needs a configured OLLAMA_VISION_MODEL.
    ocr_vlm_fallback_enabled: bool = False
    ocr_vlm_fallback_score_threshold: int = 2   # OCR score <= this → try the VLM
    # Page cap — a COST bound (one sequential vision call per page), never a
    # truncation: a longer document is not re-read at all (WARNING) and keeps
    # its complete OCR text, because the VLM transcription replaces every chunk
    # and would otherwise silently delete the pages past the cap. Until
    # 2026-10-31 it was 5 (le=20) and DID truncate: a 6+ page VLM-replaced
    # document lost every page past 5. 50 covers any real letter / contract /
    # statement scan.
    ocr_vlm_fallback_max_pages: int = Field(default=50, ge=1, le=1000)
    # Coverage trigger: even when the SURVIVING (post-drop) text scores fine, a
    # doc whose chunker dropped more than this fraction is mostly-lost content —
    # classically a "usable-but-garbled" embedded text layer (DATEV letter-
    # spacing) that takes the text-layer short-circuit and skips force-OCR. The
    # VLM reads the page IMAGE (unaffected by the broken text layer) and recovers
    # it; Schicht-A positioned tokens are preserved (field_text still unions the
    # raw text layer). 0 disables the coverage trigger (score gate only).
    # Measured 2026-09-01: ~15 xidra + ~56 household docs sit above 0.7.
    ocr_vlm_coverage_drop_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    # Anti-hallucination guard for the COVERAGE-acceptance path: the surviving
    # chunks are known-correct fragments, so a faithful VLM transcription
    # reproduces most of their tokens while a fabrication does not. Require at
    # least this fraction of the survivors' distinct tokens to appear in the VLM
    # text before replacing chunks with it (on financial docs a longer-but-wrong
    # transcription must NOT win on length alone). Only applies when there are
    # survivor tokens to check.
    ocr_vlm_coverage_min_overlap: float = Field(default=0.5, ge=0.0, le=1.0)
    # Autonomous self-healing sweep (scheduled-task built-in `low_coverage_reindex`):
    # finds completed docs whose LATEST processing run dropped most of their content
    # (low coverage) and re-enqueues them so the ingest-time VLM coverage trigger
    # recovers them — no manual action. Drains the pre-fix backlog + future
    # stragglers, then idles. Self-gates on this flag (seeded enabled). A doc already
    # re-derived and still low-coverage is 'attempted' → skipped (no re-OCR loop).
    low_coverage_reindex_enabled: bool = False
    low_coverage_reindex_interval: int = Field(default=3600, ge=60)   # hourly sweep (>= engine tick)
    low_coverage_reindex_cap: int = Field(default=50, ge=1, le=500)  # docs re-enqueued per tick
    # #446: interval for the placeholder-atom reaper scheduled task (deletes
    # orphaned __pending__ atoms left by a crash mid create_with_source).
    placeholder_atom_reaper_interval: int = Field(default=3600, ge=60)  # hourly
    # Adds a fast LM gibberish check (is_ocr_gibberish, intent model) to the VLM
    # trigger + acceptance — catches the 'pronounceable pseudo-word' garble
    # ('ZOGEOLONIGGY') that character statistics can't tell from real words. Without
    # it the fallback only fires on the internal-punctuation garble style. One small
    # text-model call per considered doc, so opt-in.
    ocr_vlm_gibberish_gate_enabled: bool = False
    # Per-chunk-rate trigger that complements rag_ocr_space_threshold.
    # When the chunker drops more than this fraction of chunks as
    # low-quality (utils.content_quality.is_low_quality_text), the
    # document is re-converted with force_full_page_ocr. If the re-run
    # ALSO trips, status='failed' with error_message='ocr_quality_low'.
    # Documents called with force_ocr=True that still trip get the
    # distinct error_message='ocr_quality_low_after_forced_ocr' so the
    # maintenance UI can distinguish "tried our best" from "first attempt".
    rag_chunk_quality_drop_threshold: float = Field(default=0.30, ge=0.0, le=1.0)
    # Text-layer UNION for field extraction (Schicht A). A raw poppler `pdftotext`
    # pass recovers positioned text-layer tokens (e.g. right-aligned deadline dates
    # in subsetted no-ToUnicode fonts) that the Docling/OCR stack drops; Docling OCR
    # in turn recovers image-only values the text layer lacks. process_document unions
    # them into result["field_text"] when the text layer passes these quality gates.
    # A garbled/empty text layer is dropped (OCR-only). Thresholds calibrated on the
    # Schicht A golden set (see tasks T-A0-1/T-A0-2).
    rag_text_layer_min_chars_per_page: int = 50      # below => scan/no text layer => OCR-only
    rag_text_layer_min_space_ratio: float = 0.05     # below => no-space mojibake => drop text layer
    rag_text_layer_max_replacement_ratio: float = 0.02  # above => broken encoding => drop text layer
    rag_text_layer_min_vowel_ratio: float = 0.55     # below => garbled glyphs => drop text layer
    rag_text_layer_max_chars: int = 1_000_000        # cap raw text-layer length (OOM guard on pathological PDFs)
    # Schicht A field extractor (post_document_ingest consumer). Reads field_text,
    # extracts identifiers (deterministic) + obligations (LLM), stores as atoms.
    # Opt-in: the LLM obligation pass costs one classification call per ingest, and
    # the obligation/alert layer that consumes these facts isn't wired yet.
    schicht_a_extraction_enabled: bool = False
    # Lease fixed kinds (services/lease_facts.py): the extraction prompt gains
    # the conditional lease block and the mapping folds lease labels into nine
    # fixed kinds with a normalized form. Off => prompt and stored facts
    # byte-identical to before. Costs prompt tokens on EVERY document: measure
    # with bin/measure-lease-facts.py before switching it on.
    schicht_a_lease_facts_enabled: bool = False
    # Bank-statement block of the Schicht-A prompt (#1848): one fixed-kind
    # `buchung` fact per booking of a PDF Kontoauszug, with a linkable
    # normalized value (services/bank_facts.py). Off => the extraction prompt
    # and the mapping are byte-identical to before.
    schicht_a_bank_transactions_enabled: bool = False
    # Unified "Wissen" workspace (frontend). When on, the 6 corpus nav entries
    # (knowledge/brain/review/fristen/memory/knowledge-graph) collapse into one
    # /wissen workspace and the old routes redirect in. Off => legacy flat nav.
    # Runtime flag (exposed via /api/config/features) so it flips without a rebuild.
    wissen_workspace_enabled: bool = False
    # Instance-dependent chat starter prompts shown on the empty chat page. Empty
    # (default) => the frontend falls back to the household i18n examples
    # (weather/light/music). Set per instance via CHAT_STARTERS as a JSON array,
    # e.g. CHAT_STARTERS='["Fasse die letzte Besprechung zusammen","Welche Fristen
    # stehen an?"]' — the business instance overrides the home-flavored defaults.
    # Exposed to the browser via /api/config/features (RUNTIME config, so one
    # shared frontend image can differ per instance). See api/routes/config.py.
    chat_starters: list[str] = []
    # Gates the chat command palette UI (`/`-trigger + touch button + overlay).
    # Frontend-only gate; the backend `role_hint` handling is always present
    # (no-op when absent), so flipping this needs no backend redeploy.
    command_palette_enabled: bool = False
    # Gates the chat agent-role badge (item 6): shows which agent role answered +
    # lets the user pin a role for the next turn (reuses role_hint). Frontend-only
    # gate; the backend always emits the resolved role on the done frame + persists
    # it, so flipping this needs no backend redeploy.
    role_surfacing_enabled: bool = False
    # Gates the chat message-search UI (item 3): the search field in the
    # conversations sidebar + the results list + jump-to-message. Frontend-only
    # gate; the backend search route + the messages.search_vector column are
    # always present (harmless when unused), so flipping this needs no backend
    # redeploy. See docs/design/chat-ui-modernization.md.
    message_search_enabled: bool = False
    # Chat "continue last conversation" button on the empty state of a new chat
    # (frontend-only): offers the user's most recent OTHER conversation when its
    # last activity lies within `chat_continue_last_window_minutes`. A click only
    # switches to that conversation (the session_id is reused, ownership checked
    # server-side as for the sidebar); nothing is sent and nothing is copied into
    # the new chat. Uses the existing GET /api/chat/conversations.
    chat_continue_last_enabled: bool = False
    chat_continue_last_window_minutes: int = Field(default=60, ge=1, le=10080)
    # Chat artifacts Lane A (typed table/list/keyvalue/chart rendered as real
    # React components — zero model HTML, React's escape boundary is the security
    # story). Gates BOTH the backend `artifact` WS frame emit and the frontend
    # renderer (exposed via /api/config/features). Ships dark; flip without a
    # rebuild. See docs/design/chat-artifacts-sandbox.md §8.
    artifacts_typed_enabled: bool = False
    # Chat room-handoff affordance (item 8): a quiet inline meta line in the chat
    # thread when Media Follow moves the user's OWN playback to the room they just
    # entered ("🔊 Wiedergabe folgt nach {room}"). Gates BOTH the backend
    # `media_handoff` device-WS frame emit and the frontend indicator (exposed via
    # /api/config/features). Reuses the existing presence/Media-Follow data — no
    # new presence mechanism. Surfaces only the acting user's own location, routed
    # to the same room audience as the existing follow info push (no privacy
    # widening). Ships dark; flip without a rebuild.
    room_handoff_enabled: bool = False
    # Chat message branching (edit-and-fork, Phase 1). Gates the FORK affordances:
    # the per-message edit/regenerate actions in the frontend (exposed via
    # /api/config/features) AND whether the backend honors an inbound
    # `fork_from_message_id` on a chat turn. The conversation TREE
    # (messages.parent_message_id / conversations.active_leaf_message_id) and the
    # active-path query are ALWAYS maintained regardless of this flag — the
    # backfill makes flag-off byte-identical to pre-branching. Ships dark; flip
    # without a rebuild. See docs/design/chat-ui-modernization.md.
    chat_branching_enabled: bool = False
    # Business-instance Projects — Phase 1: a minimal Project model +
    # one KnowledgeBase per project + CRUD. Gates BOTH the backend /api/projects
    # routes (404 when off) and the frontend /projects nav (exposed via
    # /api/config/features). Off => the household instance is byte-identical.
    # See the business-instance plan §7.1.
    projects_enabled: bool = False
    # Notes (Phase 4B) — hand-authored atomic notes as a 5th atom_type
    # (circles + polymorphic RRF + /brain). Gates the /api/notes routes (404 when
    # off), the notes RRF source in polymorphic_atom_store, and the frontend
    # surface (via /api/config/features). Off => byte-identical. See
    # docs/design/notes-atom.md.
    notes_enabled: bool = False
    # Dense semantic search over notes (RRF-fused with the FTS branch). When off,
    # note retrieval is FTS-only (4B.1 behavior). Requires notes_enabled + an
    # embed model; degrades gracefully to FTS if the embed call fails.
    notes_semantic_search_enabled: bool = True
    # Meeting transcription §2 — upload a multi-speaker recording -> diarized,
    # speaker-attributed transcript in the KB. Gates the /api/meetings routes
    # (404 when off), the meeting worker, and the frontend surface (via
    # /api/config/features). Off => both instances are byte-identical.
    # See docs/design/meeting-transcription.md.
    meeting_transcription_enabled: bool = False
    # §2 Phase 3: minutes pipeline (summary/decisions/action-items with human
    # confirm) on a completed transcript. Dark by default; needs a chat model.
    meeting_minutes_enabled: bool = False
    # faster-whisper model for meeting batch ASR ("" => reuse the STT default).
    # A larger model (e.g. large-v3-turbo) trades GPU-seconds for accuracy; set
    # from the spike results. Loaded/unloaded per job on the voice-server.
    meeting_whisper_model: str = ""
    # Hard duration ceiling (hours) enforced at upload; also derives the worker's
    # stream visibility window. >4h is a documented escalation (chunked path).
    meeting_max_duration_h: int = Field(default=4, ge=1, le=12)
    # (Auto-match of clusters to ENROLLED speakers is not built and not planned.)
    # §2 Track A: cross-meeting ANONYMOUS speaker fingerprints. On a completed
    # meeting, resolve each diarized cluster's ECAPA centroid to a stable
    # owner+tier-scoped fingerprint ("Speaker A1B2") — the SAME anonymous person
    # across meetings, WITHOUT claiming who they are (that's merge-on-enroll,
    # separate). Distinct from binding clusters to real enrolled Speakers (the
    # unbuilt auto-match). Dark by default; the calibration go/no-go PASSED on
    # public AMI (margin 0.33, EER 0.0018). The threshold errs CONSERVATIVE —
    # prefer a split (two fingerprints for one person, a human can merge later)
    # over a false merge (silently conflating two people). Calibration reference:
    # inter_p95≈0.33, intra_p05≈0.66, EER-threshold≈0.48.
    meeting_fingerprints_enabled: bool = False
    meeting_fingerprint_match_threshold: float = Field(default=0.60, ge=0.0, le=1.0)
    # Best match must beat the runner-up by this cosine margin to fold — else the
    # cluster is ambiguous and mints a NEW fingerprint (prefer split).
    meeting_fingerprint_match_margin: float = Field(default=0.05, ge=0.0, le=1.0)
    # §2 Track A future-meeting AUTO-NAMING: when a NEW meeting's cluster matches a
    # fingerprint a human already named (person_name), show that name instead of
    # "Sprecher N". The payoff of the fingerprint system (name once → recognised
    # forever). SEPARATE sub-flag (needs meeting_fingerprints_enabled too) because
    # it's the RISKIER half: a false fingerprint match becomes a real-name
    # MISATTRIBUTION (worse than a pseudonym). Keep OFF until real-meeting
    # calibration; the human relabel always corrects it, and the fingerprint link
    # is retained so a correction re-propagates.
    meeting_fingerprint_autoname: bool = False
    # Keep the original audio after a completed transcript (opt-in); default is to
    # delete it after the grace window below.
    meeting_keep_audio: bool = False
    meeting_audio_grace_days: int = Field(default=7, ge=0, le=365)
    # Full-retention window (days): a meeting's retention_until is stamped at
    # upload to created_at + this, and the daily retention job then purges the
    # transcript + segments (incl. ECAPA embeddings) + audio + row past it.
    # 0 = retain forever (retention_until left NULL). Consent-gated DE workplace
    # recordings should NOT be 0.
    meeting_retention_days: int = Field(default=365, ge=0, le=3650)
    # (Lane B — free-form HTML/SVG artifacts — is not built; needs its own flag + security review.)
    # Generic output-provider registry for room media/control routing. When on,
    # room output discovery + dispatch route through the pluggable OutputProvider
    # registry (built-in renfield/HA + MCP-declared dlna/samsung/sonos via the
    # `output_provider:` stanza in mcp_servers.yaml) instead of the hardcoded
    # 3-source branches. Off => byte-identical legacy routing. See
    # docs/design/output-providers.md.
    output_providers_enabled: bool = False
    # Per-provider timeout (seconds) for the aggregated available-outputs discover
    # fan-out. A provider that exceeds it is shown DEGRADED (not dropped).
    output_provider_discover_timeout: float = 5.0
    schicht_a_extraction_model: str = ""             # empty => ollama_chat_model || ollama_model
    # Output-token cap for the obligation/universal LLM pass. The old fixed 1200
    # cap (→ OpenAI max_tokens) silently truncated rich docs' JSON → unparseable
    # → all LLM facts lost (doc 43: 1 vs 14). Output size tracks fact DENSITY, not
    # doc size, so no fixed cap is safe. 0 = no cap: let the model generate to
    # completion, bounded by the server context (verified: the densest real doc,
    # an invoice, completes at ~3.2k chars well within context). Set >0 only to
    # deliberately bound a misbehaving model. The parser also salvages a truncated
    # tail as defense-in-depth.
    schicht_a_extraction_num_predict: int = 0

    # Conversation Memory (Long-term)
    memory_enabled: bool = False                                             # Opt-in
    memory_retrieval_limit: int = Field(default=3, ge=1, le=10)              # Max memories per query
    # Cosine threshold for the chat-injection path. Dropped from 0.7 to
    # 0.5 (2026-05-26) — the 0.7 gate was tuned for short paraphrase
    # matches but suppressed natural German question queries against
    # third-person fact memories (e.g. "what does <name> like to eat?"
    # against the matching "<name> likes ..." fact embeds at ~0.55). The
    # /brain page returned 0 hits even though the memory was a direct
    # answer. 0.5 is calibrated for qwen3-embedding:4b's distribution;
    # tune downward if cross-language false negatives still appear.
    memory_retrieval_threshold: float = Field(default=0.5, ge=0.0, le=1.0)  # Cosine-similarity threshold
    memory_max_per_user: int = Field(default=500, ge=10, le=5000)           # Max active memories
    memory_context_decay_days: int = Field(default=30, ge=1, le=365)        # Days until context category expires
    memory_dedup_threshold: float = Field(default=0.9, ge=0.5, le=1.0)     # Deduplication threshold
    memory_extraction_enabled: bool = False                                  # Auto-extract memories from conversations
    memory_extraction_model: str = ""                                         # Model for extraction (default: ollama_model)
    memory_cleanup_interval: int = Field(default=3600, ge=60, le=86400)     # Cleanup interval in seconds
    memory_essential_threshold: float = Field(default=0.9, ge=0.0, le=1.0)   # Importance threshold for always-inject
    memory_contradiction_resolution: bool = False                            # LLM-based contradiction resolution
    memory_contradiction_threshold: float = Field(default=0.6, ge=0.3, le=0.89)  # Similarity range lower bound
    memory_contradiction_top_k: int = Field(default=5, ge=1, le=10)         # Max similar memories to compare
    # Mem0 v2 batched extraction (Lane B/2 of memory architecture plan)
    memory_extraction_retrieve_k: int = Field(default=5, ge=1, le=50)       # Top-K candidates for v2 extract LLM prompt
    memory_extraction_v2_shadow: bool = False                                # Phase A: run v2 in shadow mode alongside v1
    memory_extraction_v2_authoritative: bool = False                         # Phase B: v2 is primary; v1 becomes legacy fallback
    # Lane D — separate retrieval threshold for the v2 extract pipeline.
    # Chat retrieval uses ``memory_retrieval_threshold`` (currently 0.5
    # after the 2026-05-26 brain-quality tune, dropped from 0.7 because
    # natural German question queries embed below 0.7 against fact
    # memories). Extract is a different surface: high recall is what
    # matters, and the LLM plus the drift check together replace the
    # score gate. Defaulting to 0.0 means the LLM sees top-K candidates
    # regardless of similarity.
    #
    # Empirical basis: the 0.7 default produced cross_session_update
    # detection of 0.143; setting this to 0.0 raised it to 0.929 with no
    # regression on any of the four locked baselines. See
    # `docs/lane-d-extract-retrieval-threshold.md` for the full A/B.
    #
    # If you want to experiment with intermediate values, set this via
    # env var (MEMORY_EXTRACT_RETRIEVAL_THRESHOLD). 0.0 is the production
    # default; do not raise above 0.5 without re-running the corpus.
    memory_extract_retrieval_threshold: float = Field(default=0.0, ge=0.0, le=1.0)
    # Lane C two-stage retrieval with recency-aware rerank. Opt-in via
    # `ranker="recency_aware"` on MemoryRetrieval.retrieve(). v2 callers
    # use it by default; web chat / retrieve_for_prompt still on the
    # legacy single-stage ranker until eval data justifies a flip.
    memory_retrieval_recall_k: int = Field(default=50, ge=10, le=500)       # Stage-1 HNSW recall window
    memory_retrieval_recency_weight: float = Field(default=0.2, ge=0.0, le=1.0)  # 0 = ignore recency, 1 = heavy weight
    memory_retrieval_recency_half_life_days: int = Field(default=30, ge=1, le=365)  # Decay half-life for last_accessed_at
    memory_episodic_enabled: bool = False                                         # Opt-in for episodic memory
    memory_episodic_max_per_user: int = Field(default=100, ge=10, le=1000)       # Max episodes per user
    memory_episodic_decay_days: int = Field(default=90, ge=7, le=365)            # Days until episodes deactivate
    memory_episodic_summarize_threshold: int = Field(default=50, ge=10, le=200)  # Episode count before summarization
    memory_retrieval_budget_chars: int = Field(default=2000, ge=500, le=10000)   # Max chars for memory prompt block

    # Procedural Skills (self-learning Phase 1)
    # The agent learns multi-step tool-call recipes from complex turns and
    # reuses them on similar future requests. See docs/SELF_LEARNING.md.
    skills_enabled: bool = False                                            # Opt-in for the whole feature
    skill_extract_enabled: bool = True                                       # Auto-extract from agent turns
    skill_extract_min_tool_calls: int = Field(default=3, ge=1, le=20)        # Threshold for "complex" turn
    skill_extract_model: str = ""                                            # Empty = use ollama_chat_model
    skill_inject_enabled: bool = True                                        # Inject matching skills into agent prompt
    skill_inject_top_k: int = Field(default=3, ge=1, le=10)                  # Max skills injected per turn
    skill_inject_similarity_threshold: float = Field(default=0.75, ge=0.0, le=1.0)  # Min cosine sim
    skill_seed_load_on_boot: bool = True                                     # Load src/backend/seed_skills/*.md at boot
    skill_seed_directory: str = "seed_skills"                                # Relative to backend root
    skill_auto_demote_threshold: int = Field(default=5, ge=1, le=100)        # Failures before auto-deactivate
    skill_auto_demote_success_rate: float = Field(default=0.10, ge=0.0, le=1.0)  # Success rate below this triggers demote

    # Routing traces (#1524): one row per router decision for /admin/routing.
    # Stores the FULL user message (decided 2026-11-10), admin-only, purged
    # after routing_traces_retention_days.
    routing_traces_enabled: bool = False
    routing_traces_retention_days: int = Field(default=14, ge=1, le=365)

    # Voice turn traces (#1613): one CONTENT-FREE row per voice turn end (no
    # user, no text, no audio) for GET /api/admin/voice-turns/stats. Purged
    # after voice_turn_traces_retention_days, also with the flag off.
    voice_turn_traces_enabled: bool = False
    voice_turn_traces_retention_days: int = Field(default=30, ge=1, le=365)

    # Conversation tombstones (#1485, #1529): days a deleted conversation's
    # session id stays recorded in deleted_conversation_sessions. 0 = keep
    # forever (no prune, no query). A record guards against a client that still
    # holds the deleted id; one pruned before that client spoke again lets the
    # id be reused, so pick a window longer than a tab/device sits unused.
    conversation_tombstone_retention_days: int = Field(default=0, ge=0, le=3650)

    # Trajectory capture (self-learning Phase 2)
    # Captures full agent-turn traces as JSONL-exportable training data
    # for downstream LoRA fine-tuning. See docs/SELF_LEARNING.md.
    trajectory_capture_enabled: bool = False                                  # Master switch — implicitly requires skills_enabled
    trajectory_capture_outcomes: str = "success,tool_fail"                    # Comma-separated: outcomes to capture
    trajectory_retention_days: int = Field(default=30, ge=1, le=3650)        # Auto-delete after N days
    trajectory_cleanup_interval: int = Field(default=86400, ge=300, le=604800)  # Cleanup job interval (seconds)
    trajectory_max_per_user: int = Field(default=10000, ge=100, le=100000)   # Soft cap, oldest dropped first
    # COUNT-then-DELETE on every save() costs N round-trips for N inserts;
    # only the last few near the cap actually matter. Run the cap check on
    # every Nth save (probabilistic) — drift up to N rows over the cap is
    # harmless because the cleanup scheduler also prunes by retention.
    trajectory_cap_check_every: int = Field(default=50, ge=1, le=1000)
    # (The export privacy gate is the `require_redacted` query param of the export route, not a setting.)

    # Tool outcome tracking (self-learning Phase 3)
    # Counts every tool_result step in the agent loop; surfaces warnings
    # in the agent prompt when a tool's per-user success rate drops below
    # the floor. Implicitly requires skills_enabled (rides on the same
    # post-turn fire-and-forget task).
    tool_health_tracking_enabled: bool = False                                # Master switch
    tool_health_warn_enabled: bool = True                                     # Inject warnings into agent prompt
    tool_health_warn_min_uses: int = Field(default=5, ge=1, le=100)           # Min total calls before warning
    tool_health_warn_success_rate: float = Field(default=0.5, ge=0.0, le=1.0) # Warn if below
    tool_health_warn_top_k: int = Field(default=3, ge=1, le=10)               # Max warnings per prompt
    tool_health_warn_recent_hours: int = Field(default=24, ge=1, le=720)      # Warn only if the last failure is this recent (kiosk parity; counters never decay)

    # Skill curator (self-learning Phase 4)
    # Periodically dedupes and archives skills the agent has accumulated.
    # Runs as a background scheduler when enabled; can also be triggered
    # manually via /api/skills/curator/run (admin-only).
    skill_curator_enabled: bool = False                                       # Master switch
    skill_curator_interval: int = Field(default=86400, ge=300, le=604800)     # Seconds between runs (default 1d)
    skill_curator_duplicate_threshold: float = Field(default=0.92, ge=0.5, le=1.0)  # Cosine sim to consider as duplicates
    skill_curator_stale_days: int = Field(default=90, ge=7, le=365)           # Archive after N days unused
    skill_curator_stale_success_rate: float = Field(default=0.3, ge=0.0, le=1.0)    # Archive if rate below this AND stale
    skill_curator_min_uses_to_consider_stale: int = Field(default=3, ge=1, le=100)  # Avoid archiving rarely-tested skills
    skill_curator_max_merges_per_run: int = Field(default=20, ge=1, le=200)   # Safety cap

    # KG edge validity (#875 stage 1, docs/design/kg-bitemporal-edges.md). Gates the
    # READ filter `valid_to IS NULL OR valid_to > now` on every live-relation query
    # (services/kg_validity_sql.py). Off = every query's SQL is byte-identical to
    # before the columns existed. Stage 1 never SETS valid_to, so turning it on
    # changes no result either — it only arms the filter for stage 2's detector,
    # which will get its own switch and its own explicit go.
    kg_validity_filter_enabled: bool = False

    # KG entity reconciler (Structured Memory Phase 1, T5). Periodic per-user
    # self-join over kg_entities embeddings: same-tier high-confidence dupes are
    # auto-merged; cross-tier / gray-zone dupes become kg_merge_proposals for
    # owner review (D3). Opt-in.
    kg_reconciler_enabled: bool = False                                          # Master switch
    kg_reconciler_interval: int = Field(default=86400, ge=300, le=604800)        # Seconds between runs (default 1d)
    kg_reconciler_candidate_threshold: float = Field(default=0.85, ge=0.5, le=1.0)   # Cosine to consider a pair at all
    kg_reconciler_auto_merge_threshold: float = Field(default=0.95, ge=0.5, le=1.0)  # Same-tier auto-merge bar (>= candidate)
    kg_reconciler_max_per_run: int = Field(default=50, ge=1, le=500)             # Safety cap per user per run
    kg_reconciler_embed_backfill_per_run: int = Field(default=50, ge=0, le=500)  # Re-embed up to N null-embedding entities per pass (#6); 0 disables. A pre-run candidate estimate must count these: a dry-run self-join over `embedding IS NOT NULL` is systematically optimistic (#1329)
    # KG conflation tripwire (read-only early warning, services/kg_conflation_monitor.py).
    # Logs + gauges DISTINCT-name same-type pairs embedding >= threshold (a forming
    # generic-centroid magnet); never mutates. Expected count: 0.
    kg_conflation_monitor_enabled: bool = False                                  # Master switch (opt-in scheduled scan)
    kg_conflation_monitor_interval: int = Field(default=86400, ge=300, le=604800)    # Seconds between scans (default 1d)
    kg_conflation_monitor_threshold: float = Field(default=0.85, ge=0.5, le=1.0)     # Cosine at/above which a distinct-name same-type pair is flagged
    kg_conflation_monitor_max_pairs: int = Field(default=100, ge=1, le=1000)         # Cap on pairs reported per user per scan
    # KB near-duplicate DOCUMENT detection (#1170). Byte-hash ingest dedup can't
    # catch two different-bytes files of the same document; this per-user detector
    # self-joins document_facts on a shared document-unique identifier
    # (category='identifier' normalized_value, e.g. the same invoice number) and
    # proposes the pair for owner review (propose-only, never auto-deletes).
    document_dedupe_enabled: bool = False                                        # Master switch (opt-in; dark by default)
    document_dedupe_interval: int = Field(default=86400, ge=300, le=604800)      # Seconds between autonomous scans (P3 scheduled task; default 1d)
    document_dedupe_max_per_run: int = Field(default=200, ge=1, le=1000)         # Safety cap on proposals created per user per run
    document_dedupe_recurring_identifier_max_docs: int = Field(default=3, ge=1, le=100)  # An identifier value on MORE than N docs is a recurring id (Steuernummer/IBAN/Kundennr) — skip it, never emit N² pairs
    document_dedupe_min_identifier_length: int = Field(default=4, ge=1, le=64)   # Ignore trivially short identifier values (weak signal)
    # P3 text-similarity signal: a per-user halfvec cosine self-join on the
    # document content_embedding (mean of chunk embeddings) catches re-scans /
    # re-exports that share NO extracted identifier. Needs the content_embedding
    # backfilled first (bin/backfill_document_content_embeddings.py); high threshold
    # keeps distinct-but-similar docs (e.g. two invoices from one vendor) apart.
    document_dedupe_text_similarity_enabled: bool = False                        # Opt-in text pass (needs embeddings backfilled)
    document_dedupe_text_threshold: float = Field(default=0.97, ge=0.5, le=1.0)  # Cosine ≥ this ⇒ near-duplicate candidate (high = near-identical)
    document_dedupe_text_max_pairs: int = Field(default=100, ge=1, le=1000)      # Cap on text-similar pairs proposed per user per run
    document_dedupe_text_neighbors: int = Field(default=5, ge=1, le=50)          # Per-anchor HNSW top-k (index-accelerated; avoids the O(N²) cross-join)
    memory_kg_bridge_enabled: bool = False                                       # Phase 3: link memory subjects to canonical KG entities (save-time + entity-augmented retrieval). Opt-in.
    memory_subsume_to_kg: bool = False                                           # Phase 3-subsume: decomposable facts (category=fact + subject) live in the KG only; skip the flat duplicate. Opt-in, aggressive.
    memory_subsume_require_kg_relation: bool = True                              # Phase 3-subsume recall-loss REDUCER (subject-level proxy, NOT a per-fact guarantee): only drop the flat fact when the subject's person-entity already has >=1 relation — protects never-before-related subjects. A state/feeling fact about an already-related person is still subsumed-and-lost; per-fact fix is a TODOS follow-up. Off = legacy unguarded subsume. Does NOT make subsume multi-user-safe.
    memory_retrieval_subject_union_limit: int = Field(default=5, ge=1, le=50)    # Phase 3c: max deterministic subject-linked memories merged into retrieval per turn

    # Skill draft-gate shadow log (v2.10 admin console rollout). When True,
    # SkillService.find_similar runs a parallel "would-have-injected" query
    # that relaxes the status='approved' filter, so we can measure how much
    # recall the human-in-the-loop gate costs. Disable after the rollout
    # window — the table can grow significantly under load.
    skill_shadow_log_enabled: bool = True
    skill_shadow_log_top_k: int = Field(default=10, ge=1, le=50)              # Cap shadow rows per query
    skill_shadow_log_retention_days: int = Field(default=30, ge=1, le=365)    # Auto-delete shadow rows older than N days
    skill_shadow_log_cleanup_interval: int = Field(default=86400, ge=300, le=604800)  # Cleanup tick (seconds)

    # Knowledge Graph (Entity-Relation triples from conversations)
    knowledge_graph_enabled: bool = False                                        # Opt-in
    kg_extraction_model: str = ""                                                # Empty = use default model
    kg_similarity_threshold: float = Field(default=0.85, ge=0.5, le=1.0)        # Entity dedup threshold (0.85 merges OCR variants)
    kg_retrieval_threshold: float = Field(default=0.70, ge=0.0, le=1.0)         # Context retrieval threshold
    kg_max_entities_per_user: int = Field(default=5000, ge=10, le=50000)         # Max active entities per user
    kg_max_context_triples: int = Field(default=15, ge=1, le=50)                 # Max triples injected into prompt
    # Graph-expansion retrieval (Phase 4, post-RRF) — opt-in, off = byte-identical
    graph_expansion_enabled: bool = False                                       # Walk 1-2 hops from fused kg_node pivots (post-RRF in PolymorphicAtomStore)
    graph_expansion_max_pivots: int = Field(default=8, ge=1, le=50)             # Max fused kg_node pivots to expand from
    graph_expansion_max_hops: int = Field(default=2, ge=1, le=3)               # Traversal depth
    graph_expansion_max_expanded: int = Field(default=15, ge=1, le=100)        # Cap on added neighbour atoms (hub-flood guard)

    # Document Upload
    upload_dir: str = "/app/data/uploads"
    max_file_size_mb: int = Field(default=50, ge=1, le=500)
    allowed_extensions: str = "pdf,docx,doc,txt,md,html,pptx,xlsx,png,jpg,jpeg"  # Comma-separated
    chat_upload_max_context_chars: int = Field(default=0, ge=0, le=2_000_000)  # 0 = what fits the model context
    chat_upload_auto_index: bool = True
    chat_upload_default_kb_name: str = "Chat Uploads"
    chat_upload_retention_days: int = Field(default=30, ge=1, le=365)
    chat_upload_cleanup_enabled: bool = False
    chat_upload_email_account: str = "primary"

    # Folder-ingest (watch-folder auto-ingest via renfield-mcp-filesystem).
    # The dedicated Filesystem MCP pushes settled files to
    # POST /api/folder-ingest/document; the backend never mounts the shares.
    # The Bearer token lives in SystemSetting (revocable), not here. Owner/tier
    # (D4) and the Paperless leg toggle are consumed in later tasks (T5/T6);
    # the push route (T3) uses enabled + kb_name + target_user.
    folder_ingest_enabled: bool = False
    # Ingest client ids (comma-separated) allowed to post scan-job completion
    # events to /api/scanner/job-event — the scanner's own folder-ingest
    # credential(s), e.g. "rfi-scanner" or "legacy". Fail-closed: empty = none.
    scanner_ingest_client_ids: str = ""
    folder_ingest_kb_name: str = "Eingang"  # target KB; auto-created on first push
    folder_ingest_target_user: str = ""  # owner username/id; empty + auth on → admin account provisionally (addressee rule on) or refused no_owner (#1850)
    # #1850: an auto-ingested document (watch folder / scanner, mailbox, their
    # PDF-split children) belongs to the person it is ADDRESSED to. A
    # post-ingest hook after Schicht A matches the recipient facts against the
    # users' first + last name (normalised, exact): first addressee = owner,
    # further ones get a grant; no match / ambiguous = the admin account; every
    # admin always gets a role-following grant. Code default off; ON in every
    # instance's ConfigMap since #1850. Needs
    # SCHICHT_A_EXTRACTION_ENABLED (the recipient facts come from there).
    ingest_addressee_ownership_enabled: bool = False
    folder_ingest_default_tier: int = Field(default=0, ge=0, le=4)  # circle tier at create
    folder_ingest_to_paperless: bool = True
    # #1836: a re-pushed document still `pending` after this many minutes lost its
    # worker enqueue — it is re-enqueued once per window (atomic claim). 0 = never.
    ingest_pending_requeue_minutes: int = Field(default=30, ge=0)
    # xidra-only: watch-folder PDFs also go to the Simba tax portal — but via a
    # REVIEW queue (owner confirms category/type before the irreversible upload),
    # never automatically. Off elsewhere. See services/simba_ingest_review.py.
    folder_ingest_simba_enabled: bool = False
    # After the worker synthesizes documents.generated_title (issuer+type+date),
    # rename the already-moved archive copy in the share's processed/ dir to that
    # human-readable title via the filesystem MCP (mcp.files.rename_processed) so
    # the share is browsable (#881). DARK by default: the post-ingest rename hook
    # is inert until BOTH the backend and the filesystem MCP (rename_processed
    # tool) are deployed and this flag is flipped. Best-effort — a rename failure
    # never breaks ingest.
    folder_ingest_rename_processed_enabled: bool = False
    # Auto-populate the Paperless taxonomy: when on (default), the filing leg
    # resolve-OR-CREATEs document types / tags (like it already does for
    # correspondents) instead of only matching against the pre-curated taxonomy —
    # so on a fresh or wiped Paperless the fields self-populate instead of staying
    # empty. The fuzzy guardrail still prevents near-duplicates. Off = legacy
    # resolve-only (assign existing taxonomy only).
    paperless_autocreate_document_type: bool = True
    paperless_autocreate_tags: bool = True
    # internal.paperless_dedupe — treat a metadata-identical re-scan as a duplicate.
    # A candidate group already shares correspondent + document_type + creation date +
    # title (the cheap prefilter). When on (default), members of such a group that ALSO
    # share the same page_count are treated as the SAME document and deduped even when
    # their OCR text is NOT byte-identical — the "same contract scanned/sent twice"
    # case (e.g. an Audi lease imported three times) that byte-identical matching can
    # never catch. Requires page_count from Paperless AND a non-empty title; when
    # EITHER is missing (no page_count / empty title) it falls back to the
    # byte-identical rule for that candidate group (fail-safe: an absent metadata field
    # is not "identical", so a distinct doc is never deleted on a weak signal). Off =
    # legacy byte-identical-OCR-only behavior.
    paperless_dedupe_metadata_match_enabled: bool = True
    # Max duplicate copies internal.paperless_dedupe deletes per invocation. The
    # Paperless MCP is rate-limited (60/min token bucket), so a bulk delete is done
    # in rate-limit-safe portions: each call sweeps the FULL archive, deletes up to
    # this many extras (with retry/backoff on rate-limit), and reports how many
    # remain so the caller re-runs to continue. Keep comfortably under the MCP rate
    # limit so a batch completes without heavy throttling.
    paperless_dedupe_delete_batch: int = 50
    # Authoritative push token (optional). When set, the boot credential-reconciler
    # (services/credential_reconciler) seeds the DB SystemSetting from this value, so
    # a DB wipe SELF-HEALS the folder-ingest push token on next boot instead of
    # diverging from the MCP's copy (the 2026-07 reset incident: wipe cleared the
    # DB token → MCP push 403). Must equal the filesystem MCP's RENFIELD_INGEST_TOKEN
    # (share one secret). Empty = legacy DB-authoritative behavior (admin-generated
    # token via POST /api/folder-ingest/token, no reconcile).
    folder_ingest_token: str = ""
    folder_ingest_notify_on_filed: bool = True

    # Per-integration ingest credentials (docs/design/ingest-credentials.md).
    # Replaces the single shared SystemSetting token with one credential per
    # pushing client, so each can be rotated/revoked alone and the backend knows
    # WHICH client pushed (what server-authoritative sphere routing needs).
    # OFF ⇒ the legacy shared-token path only, byte-identical to before.
    ingest_credentials_enabled: bool = False

    # First page of a document as a picture (GET /api/knowledge/documents/{id}/preview),
    # for callers that may read the document. Off: the route answers 404.
    document_preview_enabled: bool = False

    # PDF-split: ingest-time detection + splitting of multi-document PDFs
    # (docs/design/pdf-split.md). Runs as a document-worker pre-stage on EVERY
    # ingested PDF when enabled. Deliberately NO page-count settings: input is
    # an arbitrary mix of single-page docs and multi-page contracts, so page
    # count is never a gate, cap, or signal — long inputs are handled by
    # context-window batching, bad scans by unbounded per-page VLM work in the
    # dedicated split worker.
    pdf_split_enabled: bool = False
    # Character budget per boundary-LLM window (context batching, NOT a
    # document-size assumption). Signals beyond one window route to the slow
    # split lane and are processed in overlapping windows.
    pdf_split_window_chars: int = Field(default=24000, ge=4000, le=120000)
    # Per-call time bound for the VLM page transcription in the split worker.
    pdf_split_vlm_page_timeout_s: int = Field(default=45, ge=5, le=600)
    # Whole-file auto-split gate: every proposed piece must reach this
    # confidence or the file goes to owner review instead.
    pdf_split_auto_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    # Blank pages (empty duplex back sides) are detected deterministically
    # (near-empty text layer AND no ink on the rendered page) and folded into
    # the PRECEDING document after the boundary call — a blank page never
    # starts a document and never becomes one. A blank-only piece's confidence
    # is dropped with it, so it can no longer hold a batch under the auto
    # threshold. Off = byte-identical pre-fold behaviour.
    pdf_split_blank_fold_enabled: bool = False
    # Slow-lane worker: cap on TRANSIENT retries (LLM host down etc.) before
    # the fail-safe hand-back to single-document ingest (mirrors
    # meeting_worker_max_transient_retries — never a permanently failed doc).
    pdf_split_worker_max_transient_retries: int = Field(default=10, ge=1, le=100)

    # Async Paperless reconciler (Design Z): folder/email-ingest stamp
    # paperless_state='pending' and this periodic reconciler files them out of
    # band (services/paperless_reconciler.py), so the push never awaits the
    # external Paperless round-trip on a pooled DB connection. Runs whenever
    # folder- OR email-ingest→Paperless is on. Batch bounds per-tick work so a
    # large first-run backlog drains across ticks.
    paperless_reconciler_interval: int = 120  # seconds between reconciler ticks
    paperless_reconciler_batch: int = 25  # pending docs re-enqueued per tick
    # Grace before a still-pending completed doc is re-enqueued for a worker
    # refile — keeps the scan from racing the initial fire-and-forget filing hook
    # (which runs after the doc is marked completed). Only docs completed longer
    # ago than this are treated as genuine stragglers. Must stay ABOVE
    # paperless_consume_timeout_s + the +15s per-call buffer (now ~315s) so the
    # reconciler never re-enqueues a refile while the initial inline await is still
    # in flight; raised 300→360 alongside the consume-timeout bump.
    paperless_reconciler_refile_grace_seconds: int = 360
    # Per-doc refile lease (Redis SET NX EX). ``processed_at`` is fixed at
    # completion, so a still-pending straggler re-selects every tick; without a
    # lease the SAME doc is re-enqueued each interval until it settles (a slow
    # doc then re-runs a full Docling pass per tick). One lease lets a single
    # refile attempt run; it expires so a FAILED attempt retries, and a success
    # drops the row out of the pending select anyway — no explicit release. Keep
    # it well above one refile's worst-case queue-wait + Docling time, below the
    # tolerable retry cadence for a genuinely stuck doc.
    paperless_reconciler_refile_lease_seconds: int = 900

    # --- Async Paperless-commit finalize reconciler (#658) ---
    # The interactive commit's deferred-PATCH + tracking finalize runs
    # fire-and-forget; if the consume outlives the poll window or the pod
    # restarts mid-poll, it's lost. This scan re-runs finalizes persisted as
    # paperless_pending_finalize rows still finalized_at IS NULL past the grace.
    paperless_finalize_reconciler_interval: int = 120  # seconds between ticks
    paperless_finalize_reconciler_batch: int = 25  # rows re-run per tick
    # Grace before a not-yet-finalized row is re-run — above the live task's
    # ~300s poll so the scan never races a still-running in-memory finalize.
    paperless_finalize_reconciler_grace_seconds: int = 360
    # Short poll on a re-run: the doc is almost certainly consumed by now; a
    # still-consuming one shouldn't block the tick — it retries next pass.
    paperless_finalize_reconciler_poll_seconds: float = 30.0
    # Per-row re-finalize lease (Redis SET NX EX) so overlapping ticks / the live
    # task don't double-run a row; expires so a failed attempt retries.
    paperless_finalize_reconciler_lease_seconds: int = 120
    # After this many ERROR attempts a stuck row is closed + logged loudly
    # (never retried forever, never silently dropped). A merely still-consuming
    # ("pending") outcome refunds its attempt so a healthy-but-slow Paperless
    # OCR backlog doesn't burn the budget and get abandoned with unapplied
    # metadata; the wall-clock backstop below still bounds a forever-pending row.
    paperless_finalize_reconciler_max_attempts: int = 5
    # Absolute give-up backstop: a row still unfinalized this long after creation
    # is closed + logged loudly even if every pass was "pending" (Paperless is
    # clearly never going to consume it) — bounds the refunded-pending case.
    paperless_finalize_reconciler_giveup_hours: int = 24

    # --- Scheduled Tasks subsystem (#1137, docs/design/scheduled-tasks.md) ---
    # DB-defined recurring jobs (interval OR cron, start/end dates, enable toggle)
    # run by a single engine loop that spawns each due task as its own asyncio.Task.
    # The engine always runs; individual built-ins carry their existing
    # enabled-defaults, so this is inert until a task is activated.
    # Engine cadence. Also the interval FLOOR — a task with interval_seconds below
    # this is rejected (sub-tick jobs stay on the legacy _spawn_periodic_task path).
    scheduled_tasks_engine_tick_seconds: int = Field(default=10, ge=1, le=300)
    # Per-task run-history retention: the engine records one scheduled_task_runs
    # row per run (the admin UI's per-run "log") and prunes to the newest N per
    # task so the table stays bounded.
    scheduled_tasks_run_history_limit: int = Field(default=50, ge=1, le=1000)
    # Concurrent-task fan-out per tick. Deliberately LOW: each running task holds a
    # dedicated advisory-lock connection for its whole duration AND a migrated
    # per-user looper opens its own per-user lock connection + work sessions, so a
    # task can peak at ~4 connections. The pool (db_pool_size + db_max_overflow =
    # 10+20=30) also serves every request/WS handler, so the engine leaves the bulk
    # for request traffic (Review D1).
    scheduled_tasks_max_concurrent: int = Field(default=3, ge=1, le=20)
    # Frontend feature flag (Phase-2 admin UI "Geplante Aufgaben"); false-safe.
    scheduled_tasks_enabled: bool = False

    # Failure-streak alerting (A2). A scheduled task that fails EVERY run was
    # recorded perfectly and announced to nobody — the Paperless dedupe task
    # failed 50 times in a row over a day and a half in silence. After N
    # consecutive error runs the engine fires ONE proactive alert to the owner
    # admin (and one recovery notice when it succeeds again), never one per run.
    # Costs nothing while everything works, which is why it is a kill-switch
    # (default ON) rather than an opt-in: the failure mode being fixed here IS
    # silence. Needs proactive_enabled for delivery.
    scheduled_task_failure_alert_enabled: bool = True
    # Consecutive error runs before the first alert. >1 so a single transient
    # failure (an upstream blip, a deploy window) stays quiet.
    scheduled_task_failure_alert_threshold: int = Field(default=3, ge=1, le=100)
    # Re-alert an ONGOING failure streak only this often (mirrors
    # mcp_health_realert_seconds — 6h).
    scheduled_task_failure_realert_seconds: float = Field(default=21600.0, ge=60.0)

    # Paperless dedupe reconciler — the first built-in scheduled task. Autonomously
    # drains the Paperless duplicate backlog by calling mcp.paperless.dedupe_documents
    # on a schedule (recoverable trash; keep-lowest-id). The built-in row is seeded
    # present+enabled; this runtime flag self-gates the HANDLER so a ConfigMap
    # env-flip activates it in Phase 1 before the UI toggle exists (Review M7).
    paperless_dedupe_reconciler_enabled: bool = False
    # Seed interval for the built-in row (admin-overridable in the UI once it ships).
    # 3600, not the original 300: a five-minute cadence for an ARCHIVE dedupe
    # produced 50 failed runs in a day and a half against a dead Paperless — that
    # is log noise as much as it is a missing alarm. NOTE this only affects rows
    # created from here on (ensure_builtin_tasks seeds ON CONFLICT DO NOTHING);
    # an existing row keeps its interval until it is changed in the admin UI.
    paperless_dedupe_reconciler_interval: int = Field(default=3600, ge=30, le=86400)
    # Extras deleted per dedupe pass (→ dedupe_documents max_delete). Bounded so one
    # pass stays inside the MCP rate limit + the tool's wall-clock budget; the job
    # re-runs each interval until remaining reaches 0.
    paperless_dedupe_reconciler_max_delete: int = Field(default=200, ge=1, le=1000)
    # Per-call MCP timeout for mcp.paperless.dedupe_documents. It does the WHOLE
    # dedupe in ONE call (full-archive enumeration + grouping + a batch delete
    # bounded by the tool's ~75s wall-clock budget), which on a large archive far
    # exceeds the default 30s mcp_call_timeout → the call would time out and the
    # drain never progresses. Both the scheduled paperless-dedupe job AND the
    # interactive internal.paperless_dedupe pass this as execute_tool(call_timeout=).
    paperless_dedupe_call_timeout_s: float = Field(default=180.0, ge=30.0, le=600.0)

    # Paperless search-index health check + self-heal (Fix B of the 2026-08 re-ingest
    # loop). A stale/partial Paperless full-text index hides documents from search
    # while they still exist. Paperless offers NO REST reindex (only the
    # `document_index reindex` management command on its host); a document PATCH
    # re-indexes that one document. The built-in `paperless_index_health` task calls
    # mcp.paperless.search_index_health, which compares a page of DB document ids
    # against the index. Two separate dark flags so detection can run (and alert)
    # before any write is allowed:
    #   - check: probe + RAISE on a proven degradation → engine failure-streak alert
    #   - heal:  additionally re-save (PATCH unchanged title) the missing documents
    paperless_index_check_enabled: bool = False
    paperless_index_heal_enabled: bool = False
    # Seed interval (hourly). The check is ONE MCP call per run, far below the
    # 60/min MCP rate limit; inside the MCP every Paperless request retries on 429.
    paperless_index_check_interval: int = Field(default=3600, ge=60, le=86400)
    # Documents probed per run (one page of the id-descending list; the task walks
    # the archive page by page across runs and wraps at the end).
    paperless_index_check_sample_size: int = Field(default=50, ge=1, le=200)
    # Max documents re-saved per run when healing is on.
    paperless_index_heal_max_touch: int = Field(default=25, ge=1, le=100)
    # Skip documents added more recently than this — their indexing may still run.
    paperless_index_check_min_age_seconds: int = Field(default=900, ge=0, le=86400)
    # Per-call MCP timeout (the tool has its own 120 s wall-clock budget).
    paperless_index_check_call_timeout_s: float = Field(default=180.0, ge=30.0, le=600.0)
    # A heal re-save ALWAYS fires Paperless's "document updated" signal, so every
    # enabled workflow with a Document-Updated trigger runs per healed document
    # (it may assign tags/owner/permissions, send mail, call webhooks). The MCP
    # therefore refuses to heal while such workflows are active (or cannot be
    # verified) unless this override is set.
    paperless_index_heal_allow_workflows: bool = False
    # Re-save attempts per document before it is given up on: it is then no longer
    # touched, reported to the admin via ops_alert, and the walk moves on.
    paperless_index_heal_max_attempts: int = Field(default=3, ge=1, le=20)

    # Document-worker stale-task recovery. reclaim_stale() re-adopts entries a
    # dead consumer left un-ACKed in the Redis PEL. It used to run ONLY at worker
    # startup, so an entry orphaned WHILE the worker keeps running (an OOMKill
    # mid-OCR where the pod recovers, or a transient-error return) was invisible
    # to the running consumer forever (doc 241, 2026-07-02). Run it periodically
    # in the steady-state loop too. min-idle stays visibility_ms (10min) so it
    # never steals an entry a live worker is mid-processing.
    worker_reclaim_interval_seconds: int = 120
    # OOM-poison guard: a doc that OOM-kills the worker every attempt would, with
    # periodic reclaim, be re-adopted and re-OOM in a loop (crashloop the queue).
    # After a task has been delivered more than this many times it is quarantined
    # (the doc is marked failed and the entry ACKed) instead of re-processed.
    worker_max_deliveries: int = 3
    # Post-ingest chain (#1827): KG → Schicht A facts/title/date → Paperless
    # filing → Simba review, run after a document reaches 'completed'. At most
    # this many chains run at once per process (they share the LLM slots); the
    # rest wait. documents.post_ingest_completed_at records a finished chain.
    post_ingest_max_concurrent: int = Field(default=2, ge=1, le=16)
    # Catch-up sweep in the document worker: every this many seconds it re-runs
    # the chain for a few completed documents whose marker is still NULL (a
    # rollout or crash killed the chain). 0 disables the sweep.
    worker_post_ingest_sweep_interval_seconds: int = Field(default=600, ge=0)
    # Visibility instead of giving up (#1825 review): a document still not
    # completed after this many hours — queued in the worker's PEL, stuck in
    # pending/processing, or completed with its post-ingest chain missing — is
    # reported by the scheduled task `document_ingest_health` (ids only, via the
    # failure-streak alert). Nothing is marked failed. 0 disables the check.
    document_stuck_after_hours: int = Field(default=24, ge=0)
    # Transient-retry cap for the MEETING worker: a voice-server 5xx / unreachable
    # is left in the PEL for reclaim (a restart/model-load DOES recover). But an
    # unbounded transient loop — e.g. a CUDA-OOM that surfaces as a 500 the OOM
    # markers miss, or a pod-killing OOM seen as "unreachable" — would re-burn the
    # shared GPU every reclaim window forever (crash_count never trips the poison
    # guard because transient leaves are excluded from it). After this many
    # transient leaves the meeting is quarantined (marked failed) so it can't
    # thrash indefinitely. Generous vs worker_max_deliveries: a legit voice-server
    # outage (rolling restart / redeploy) should get several reclaim windows
    # (~120 s each) to recover before we give up on the recording.
    meeting_worker_max_transient_retries: int = 10

    # Email-mailbox auto-ingest (Phase 1; ships dark). The dedicated
    # renfield-mcp-email-ingest watcher PUSHES attachments to
    # POST /api/email-ingest/document; the backend owns the SPHERE routing here
    # (server-authoritative — the watcher only sends a mailbox_id). Each entry:
    #   {"id": "<stable mailbox id>", "owner": "<username|id|''>",
    #    "tier": <0-4>, "kb": "<target KB name>"}
    # Optional "triage": "trial" | "live" for a general mailbox: the local model
    # judges each attachment and only invoices are filed (services/email_triage.py).
    # Stored as a JSON STRING (EMAIL_INGEST_MAILBOXES_JSON, or the
    # renfield-mcp-config ConfigMap) and parsed by the email_ingest_mailboxes
    # property — graceful: a malformed value falls back to [] rather than
    # crashing the backend at import (a raw list[dict] env would). An unknown
    # mailbox_id on a push → failed (route).
    email_ingest_enabled: bool = False
    email_ingest_to_paperless: bool = True
    email_ingest_mailboxes_json: str = ""
    # Authoritative push token (optional) — see folder_ingest_token above. Seeds the
    # DB email-ingest token on boot so a wipe self-heals it. Must equal the
    # email-ingest MCP's RENFIELD_INGEST_TOKEN. Empty = legacy DB-authoritative.
    email_ingest_token: str = ""
    # Paperless cold-start confirm ramp: the first N archives show a metadata
    # confirm; after N the system trusts itself and archives silently. 0 =
    # never confirm (always silent). Tunable without a code change.
    paperless_cold_start_confirm_n: int = Field(default=3, ge=0, le=100)

    # Federation (v2 — F5a depth + cycle detection)
    # Max number of federation hops a query can traverse before
    # responders reject with "too deep". 1 = direct asker→responder
    # only (no transitive). Default 3 matches the household assumption
    # of at most A→B→C→D chains; larger values widen the reach but
    # also the latency + trust surface.
    federation_max_depth: int = Field(default=3, ge=1, le=10)
    # Days a federation REVOCATION record (a pairing or person link ended:
    # who, whose, on what authority -- ids only, no content) is kept before
    # the audit prune deletes it. Query rows keep their own 90 days (#1558).
    federation_revocation_retention_days: int = Field(default=730, ge=30, le=3650)

    # Federation (F5b — rate limits).
    # Asker-side: max initiate calls per minute per paired peer. Throttles
    # how fast THIS Renfield can hammer a single remote peer. At 60/min
    # (default) a reasonable upper bound is 1 query/sec sustained.
    federation_asker_rate_per_minute: int = Field(default=60, ge=1, le=600)
    # Responder-side: max initiate calls per minute from any one asker
    # pubkey. Defense against a compromised-or-rogue paired peer flooding
    # us. 30/min (default) is 0.5 QPS sustained — generous for household
    # use, tight enough that abuse is obvious.
    federation_responder_rate_per_minute: int = Field(default=30, ge=1, le=600)

    # Federation (F5c — Redis-backed pending requests).
    # Default off: single-backend deploys (the Renfield default) keep
    # the in-memory store with no behavioral change. Flip on for
    # multi-worker deploys so a poll landing on a different worker
    # than the initiate can still read state, AND so nonce dedup works
    # across workers (replay defense).
    federation_pending_use_redis: bool = False

    # Federation (F-ID-1 — person-scoped identity links).
    # Default off (DARK): the responder ignores any `querier_ref` in a query
    # envelope and always serves the peer-scoped public/guest fallback, and the
    # asker never attaches a `querier_ref` — byte-identical to pre-F-ID-1. When
    # on, a query whose `querier_ref` matches a `federation_user_links` row is
    # served AS the mapped local user (full circle reach). Design:
    # docs/design/federation-identity-mapping.md.
    federation_identity_links_enabled: bool = False

    # Federation — every account SEES the instance's active pairings.
    # Default off (DARK): `GET /api/federation/peers` lists only the pairings
    # the caller owns and `DELETE /api/federation/peers/{id}` is owner-only —
    # byte-identical to before. When on, the list carries every non-revoked
    # pairing of the instance (plus `owned_by_me`, `paired_by`, `linked`,
    # `can_revoke`), and an account holding `admin` may revoke a pairing it
    # does not own. USING a pairing is not affected either way: the asking
    # side never checked the owner (`mcp_client.py`), which is exactly why the
    # list has to show what an account can already use.
    federation_peers_visible_to_all: bool = False

    # Federation — the name THIS INSTANCE goes by on its peers ("Instance A").
    # A pairing used to carry only the name of the PERSON who paired; when the
    # same person owns both instances, each side showed the other under that
    # person's name. Sent as a separately signed attachment with the pairing
    # offer/response, every query and every reachability ping, so existing
    # pairings learn it without re-pairing. Empty = advertise the host of
    # `federation_advertised_url`; if that is empty too, advertise nothing.
    # Never falls back to a person's name. Display text only on the far side
    # -- never an identifier (`services/federation_instance_name.py`).
    federation_instance_name: str = ""
    # Whether a paired peer's instance name may appear in the TOOL DESCRIPTION
    # the agent model reads. Default off: the name is text the far side
    # chooses and can change with any query or ping, and a tool description is
    # part of this instance's prompt. Off = the description is the measured
    # text byte for byte, whatever name is stored. On = an allow-list form of
    # the name (letters, digits, "_", space, ".", "-"; 32 characters) is set
    # into it. 🛑 UNMEASURED: run `bin/measure-preselect.py` before enabling.
    # Covers the tool description ONLY -- the routing prompts have their own
    # switch below.
    federation_peer_name_in_tool_description_enabled: bool = False
    # Whether a paired peer's instance name may appear in the ROUTING prompts:
    # the router's peer rule (`agent_router._peer_rule`) and the cross-MCP
    # planner's (`orchestrator`). Default off, and independent of the switch
    # above. 🛑 A wider reach than a tool description: the router prompt is
    # built for EVERY routed turn of EVERY account, the description only
    # biases the pre-selection inside an agent turn. And a far side that
    # names itself like a household member attracts "frag <Name>, ..." --
    # the question then leaves the instance. Off = the name-free rule ("frag
    # <jemand>s Renfield", "die andere Instanz"); a bare instance name is not
    # recognised. Same allow-list form (32 characters). 🛑 UNMEASURED: run
    # `bin/measure-router.py` before enabling.
    federation_peer_name_in_router_prompt_enabled: bool = False
    # A peer may change the name we store for it at most once per this many
    # seconds; an earlier change is ignored until the interval has passed.
    federation_instance_rename_min_interval_seconds: int = Field(default=600, ge=0, le=86400)

    # Federation — a real, signed round-trip per pairing ("reachable").
    # Default off (DARK): no ping is sent, `POST /api/federation/peer/ping`
    # answers 404 exactly like a version that does not know the route, and the
    # kiosk payload and `GET /api/federation/peers` stay byte-identical. When
    # on, the kiosk refresher probes each pairing while a wall display is
    # connected and the peers page gets a "check now" action; the result is
    # one of reachable / unreachable / pin_mismatch / refused / unsupported /
    # invalid_response / no_endpoint. See `services/federation_reachability.py`.
    federation_reachability_enabled: bool = False
    # Accept documents a paired instance moves here (services/document_transfer.py).
    # They land in the inbox of the user who paired with it. Off: 404, as if the
    # route did not exist. Sending needs no switch: it is a user's own action.
    federation_document_receive_enabled: bool = False
    federation_document_kb_name: str = "Eingang"
    federation_document_to_paperless: bool = True
    federation_document_rate_per_minute: int = Field(default=120, ge=1, le=600)
    # Pings per minute per paired peer, enforced on BOTH sides with buckets of
    # their own -- a ping never spends a query token and a query never a ping
    # token.
    federation_ping_rate_per_minute: int = Field(default=12, ge=1, le=120)

    # Overall deadline (seconds) for reading ONE inbound body on the
    # peer-authenticated routes (`/api/federation/peer/*`). The caller is
    # still unauthenticated while its body arrives; the byte cap alone does
    # not stop it from sending those bytes one at a time and holding the
    # connection. On expiry: the uniform refusal.
    federation_inbound_read_timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)

    # Plain `http://` peer endpoints. Default off: an endpoint must be
    # `https://`, at pairing and before every outbound federation request --
    # the envelope signature protects integrity, not the confidentiality of
    # the question and the answer. Switch on only where both instances talk
    # over a network that is trusted as a whole (same cluster, overlay VPN).
    # See `services/federation_endpoint_guard.py`.
    federation_allow_http_endpoints: bool = False

    # This instance's OWN reachable URL, advertised to a peer during pairing so
    # the peer's PeerUser.transport_config gets a usable endpoint (without it, a
    # UI pairing yields transport_config.endpoints=[] → _select_endpoint→None →
    # "Peer has no usable transport endpoint" — why federation has been
    # population-of-1). The pairing offer/accept already SIGN + PERSIST endpoints
    # (#408/#421); this setting just supplies the value a caller didn't override.
    # 🛑 The instance advertises its OWN, generally reachable name, not the
    # cluster-internal service address. The latter stood here until 2026-10-29
    # as the recommendation for "same-cluster peers" -- but it only holds while
    # both instances happen to sit in the same cluster, and it shows up for the
    # operator as an unintelligible name in the pairing UI. That is exactly
    # what invited typing something in by hand, which produced an endpoint with
    # a typo and sent the federation nowhere.
    # A per-pairing UI field can override it. Empty = advertise nothing (legacy).
    federation_advertised_url: str = ""

    # Federation — where this instance's Ed25519 identity private key lives.
    # MUST point at PERSISTENT storage in production: the default /app/secrets is
    # ephemeral container FS, so the key regenerates on every restart and the
    # pubkey changes → every existing pairing breaks on the next deploy. Point it
    # at a mounted secret (operator-provisioned) so the identity — and thus every
    # peer pairing — survives restarts. See docs/design/federation-identity-mapping.md.
    federation_identity_key_path: str = "/app/secrets/federation_identity_key"

    # The READ-ONLY mounted persisted key location (the `federation-identity`
    # Secret, mounted as a whole dir — NOT subPath). When this file exists it is
    # PREFERRED over the writable path above (a provisioned instance loads the
    # durable key); when absent (secret not provisioned yet) the loader falls
    # through to the writable path and generates ephemerally. Empty = no mount.
    federation_identity_persisted_key_path: str = ""

    # When set, the backend FAILS TO BOOT if the federation identity key was
    # generated fresh at startup instead of loaded from a persisted mount — i.e.
    # the operator forgot to provision the `federation-identity` secret. Default
    # off so non-federating instances are unaffected; set true on any instance
    # that actually pairs, so a misprovision is loud (boot failure) instead of
    # silent (broken pairings one deploy later). See enforce_persistent_identity().
    federation_require_persistent_identity: bool = False

    # Monitoring
    metrics_enabled: bool = False  # Enable Prometheus /metrics endpoint

    # Logging
    log_level: str = "INFO"
    # User content (chat messages, transcriptions, titles, queries, entity
    # names) in log lines. Off: a line names ids and lengths (`<87 chars>`),
    # via `utils.log_safety.logged_content`. On: the text, cut short -- a
    # deliberate debugging switch, per instance, never a default (#1565).
    log_content: bool = False

    # Security
    secret_key: SecretStr = "changeme-in-production-use-strong-random-key"
    # Former SECRET_KEYs, comma-separated, newest first (BL-0357). Stored secrets
    # (BLE IRKs) are Fernet-encrypted under SECRET_KEY; with the previous key(s)
    # listed here they stay DECRYPTABLE after a rotation (MultiFernet: encrypt
    # with the current key, decrypt with any). Rotation runbook:
    # 1) SECRET_KEY=new, SECRET_KEY_PREVIOUS=old → deploy (JWT sessions end);
    # 2) bin/rotate_secret_encryption.py --commit re-encrypts every stored value;
    # 3) drop SECRET_KEY_PREVIOUS. Without this list a rotation is destructive.
    secret_key_previous: SecretStr = ""
    trusted_proxies: str = ""  # Comma-separated CIDRs, e.g. "172.18.0.0/16,127.0.0.1"

    # Jellyfin / Paperless / Paperless Audit settings moved to
    # ha_glue/utils/config.py.

    # Email MCP
    email_mcp_enabled: bool = False
    mail_primary_password: SecretStr | None = None

    # SearXNG
    searxng_api_url: str | None = None
    searxng_instances: str | None = None
    # SearXNG functional health probe (#1162): a reachable instance whose upstream
    # scraper engines are all CAPTCHA-blocked returns 0 real results yet shows green
    # under connectivity-only MCP health. Dark by default; when on, system_health
    # issues a fixed neutral query and marks `search` degraded (never down) when too
    # few distinct general engines contribute, or the backbone is unresponsive.
    search_functional_probe_enabled: bool = False
    search_functional_min_engines: int = Field(default=2, ge=1)
    # Reliable search backbone (CSV) for the #1162 probe — ConfigMap-tunable, no
    # code release needed to change it. Default = the API backbone (bing, google-cse);
    # excludes CAPTCHA-prone scrapers (duckduckgo, google-scrape) whose blockage is
    # expected and must not by itself flag a healthy instance degraded.
    search_functional_backbone_engines: str = "bing,google-cse"

    # n8n MCP has no fields here: the server reads N8N_MCP_ENABLED, N8N_API_URL
    # and N8N_API_KEY from the environment through config/mcp_servers.yaml.

    # Radio (TuneIn) / HA MCP settings moved to ha_glue/utils/config.py.

    # === Plugin / Extension System ===
    plugin_module: str = ""  # e.g. "renfield_twin.hooks:register"
    # Comma-separated list of additional "module:callable" startup plugins,
    # e.g. "renfield_twin.hooks:register,other_pkg.mod:init". Loaded in order
    # after plugin_module; duplicates across both are deduped.
    plugin_modules: str = ""
    # Off (default): a startup plugin that fails to load is logged and skipped,
    # and the backend runs without it. On: any configured plugin that fails to
    # load aborts startup. For a deployment that is nothing without its plugin
    # (the plugin carries its guards), running without it is the worse failure.
    plugin_required: bool = False

    # Optional binding of a startup plugin to the MCP server it backs, so a
    # failed plugin load marks that server "degraded" on the kiosk (connected
    # but not fully functional). Comma-separated "plugin_module_prefix:server",
    # e.g. an adapter plugin backing its sidecar MCP server. The plugin naming
    # stays out of this generic default (empty) — the deployment that ships the
    # plugin sets the binding. Matched by spec.startswith(prefix).
    plugin_mcp_bindings: str = ""

    # Plugin pages (#1742): a loaded plugin may ship a built web UI that the
    # shell loads at runtime. Off (default): GET /api/plugins/ui and
    # /api/plugins/<id>/ui/<file> answer 404 and /api/config/features reports
    # plugin_ui_enabled=false, so the shell asks for nothing. Independent of
    # this flag: plugin permissions and plugin migration chains, which a plugin
    # without a page needs too. See docs/PLUGIN_UI.md.
    plugin_ui_enabled: bool = False

    # === Deployment environment ===
    # Deployment posture marker: "development" (default) | "dev" | "test" |
    # "staging" | "production" | "prod". Read by the security validators below —
    # a real-deployment value (production/prod/staging) ARMS the insecure-JWT-key
    # boot guard even when auth is off (#692) and gates the changeme-default
    # warning. Previously read only via os.getenv at validation time; now a
    # tracked Settings field so it is introspectable + documented and can be set
    # in the ConfigMap alongside the other posture keys (#697). Env: RENFIELD_ENV.
    renfield_env: str = "development"

    # === Authentication ===
    # Set to True to enable authentication (default: False for development).
    # This is THE auth posture — it governs the REST surface AND the WebSocket
    # surface (see ws_auth_enabled_legacy right below for why there is no second
    # flag any more).
    auth_enabled: bool = False

    # Legacy alias of the retired WS_AUTH_ENABLED flag. VALIDATION ONLY — never a
    # behaviour switch: `auth_enabled` is the single source of truth and nothing
    # but assert_auth_config_consistency reads this field.
    #
    # The WebSocket surface carried its own flag for historical reasons (WS auth
    # came later). But the consistency validator (#697) has long refused to boot
    # on `auth_enabled and not ws_auth_enabled`, so only both-on and both-off
    # were ever reachable — the second flag carried no information while looking
    # like a security control an operator could set independently.
    #
    # Kept as a field (rather than dropped outright) for the transition: both live
    # instances still set WS_AUTH_ENABLED, and their ConfigMaps live in two
    # different repos. An AGREEING value must therefore keep booting (with one
    # deprecation warning), and a CONTRADICTING one must fail loudly instead of
    # being silently resolved in favour of either side. Delete the field once no
    # deployment sets the key any more.
    ws_auth_enabled_legacy: bool | None = Field(
        default=None, validation_alias="WS_AUTH_ENABLED"
    )

    # JWT Token settings
    access_token_expire_minutes: int = 60 * 24  # 24 hours
    refresh_token_expire_days: int = 30

    # === JWT HttpOnly-cookie session (XSS token-theft hardening) ===
    # Master switch. OFF (default) → byte-identical to the localStorage-Bearer
    # model: no cookies are set, the token reader falls back to the Authorization
    # header, the CSRF middleware no-ops. ON → token issuers ALSO set HttpOnly
    # cookies, the reader prefers the cookie, and CSRF is enforced on
    # cookie-authenticated mutating requests. Requires a pinned cors_origins and
    # auth_enabled (validated). Reva/voice/Bearer paths keep working (dual-read).
    auth_cookie_enabled: bool = False
    auth_cookie_name: str = "renfield_access"        # HttpOnly access, Path=/
    refresh_cookie_name: str = "renfield_refresh"    # HttpOnly refresh, Path=/api/auth/refresh
    csrf_cookie_name: str = "renfield_csrf"          # JS-readable double-submit token
    cookie_secure: bool = True                       # Secure flag (HTTPS-only)
    cookie_samesite: str = "lax"                     # lax = OIDC redirect + <a> downloads keep working
    cookie_domain: str | None = None                 # None = host-only (recommended)

    # SSO token hand-off hardening — replaces the URL-fragment token hand-off
    # (implicit flow) with a one-time, single-use, PKCE-bound code exchanged over
    # POST (a token never rides in a URL). Gates POST /api/auth/sso/exchange
    # (404 when off) and the issue helper. Dark by default; the legacy fragment
    # path stays until every emitter emits ?code=. See
    # docs/design/sso-token-handoff-hardening.md.
    sso_handoff_enabled: bool = False
    sso_handoff_ttl_seconds: int = 60  # single-use code lifetime

    # Password policy
    password_min_length: int = 8

    # Registration settings
    allow_registration: bool = True  # Allow self-registration

    # === Pluggable auth provider registry (ebongard/renfield#591) ===
    # Per-provider credential walk timeout. A provider exceeding this is
    # skipped (fail-open) — see auth/registry.py.
    auth_provider_timeout_seconds: float = 10.0

    # Shared secret gating POST /api/internal/auth/verify (login-audit finding):
    # the endpoint is unauthenticated and reachable through the /api ingress
    # prefix — an unauthenticated token-validity oracle + claims leak. When set,
    # the endpoint requires a matching X-Verify-Secret header BEFORE any token
    # work, so an external caller without the secret gets a plain 401.
    # TWO-SIDED: the shared voice-server sends X-Verify-Secret only when its own
    # per-client secret is configured (auth_callback_secret / registry-row
    # verify_secret); it is NOT sent unconditionally. Setting this on the backend
    # WITHOUT the matching value on the voice-server side 401s every verify and
    # breaks that client's voice auth. local-mode voice-servers never call this
    # endpoint, so setting it there is safe. None = unauthenticated (legacy,
    # backward-compatible); set it on any instance where the endpoint is
    # ingress-reachable AND coordinate the voice-server secret.
    internal_auth_verify_secret: SecretStr | None = None

    # --- Local password provider (`db`, bcrypt against the users table).
    #     Default on → unchanged. Off makes LDAP the credential authority: a
    #     local password no longer logs in (#1345). Off requires a fully
    #     configured LDAP provider (validator below) — else nobody could log in.
    db_auth_enabled: bool = True

    # --- LDAP credential provider (authn only; group→role authz is a
    #     separate future layer). Default off → DB-only behavior unchanged. ---
    ldap_auth_enabled: bool = False
    ldap_url: str = ""  # ldaps://host:636 only — ldap:// is refused (#1345)
    # CA bundle (PEM) the directory certificate is verified against; empty →
    # the system CA store. The certificate is ALWAYS verified (chain + host).
    ldap_ca_cert_file: str = ""
    ldap_bind_dn: str = ""  # service account DN for the user search
    ldap_bind_password: SecretStr = ""
    ldap_auth_user_base_dn: str = ""  # subtree to search for the user
    ldap_auth_user_filter: str = "(uid={username})"  # {username} substituted
    ldap_connect_timeout: int = 5
    ldap_receive_timeout: int = 10

    # --- Social redirect providers. All ship enabled=False; enabling is a
    #     config-only change (no redeploy). Off the credential critical path.
    #     Login = POST /api/auth/sso/start (JSON, returns the IdP URL) → IdP → /api/auth/sso/callback/{id}
    #     → one-time hand-off code (needs SSO_HANDOFF_ENABLED, validator) (#1344).
    # Lifetime of a pending redirect login (server-bound state + PKCE verifier
    # in Redis): the time a person has at the IdP's consent screen.
    oauth_state_ttl_seconds: int = 600
    # How the login page shows the password form while at least one redirect
    # provider is usable: "visible" (default, unchanged) or "collapsed" — the
    # form sits behind a "sign in without a company account" link and the
    # provider buttons are the main door. Runtime switch, read per request via
    # GET /api/auth/status. Without a usable provider the form is ALWAYS
    # visible, whatever this says: hiding the only door would lock everyone out.
    login_password_form: Literal["visible", "collapsed"] = "visible"
    oauth_google_enabled: bool = False
    oauth_google_client_id: str = ""
    oauth_google_client_secret: SecretStr = ""
    oauth_google_redirect_uri: str = ""

    oauth_github_enabled: bool = False
    oauth_github_client_id: str = ""
    oauth_github_client_secret: SecretStr = ""
    oauth_github_redirect_uri: str = ""

    oauth_apple_enabled: bool = False
    oauth_apple_client_id: str = ""  # Services ID
    oauth_apple_team_id: str = ""
    oauth_apple_key_id: str = ""
    oauth_apple_private_key: SecretStr = ""
    oauth_apple_redirect_uri: str = ""

    # Voice authentication
    voice_auth_enabled: bool = False
    # Lifetime of the one-shot ticket between password and voice. Short: it
    # only bridges the seconds between the two steps.
    voice_second_factor_ttl_seconds: int = 180
    voice_auth_min_confidence: float = 0.7

    # Default admin credentials (only used on first startup)
    default_admin_username: str = "admin"
    default_admin_password: SecretStr = "changeme"  # MUST be changed in production!

    # CORS
    cors_origins: str = "*"  # Comma-separated list or "*" for development

    # WebSocket Security
    # NOTE: WebSocket authentication is NOT a separate switch — it follows
    # `auth_enabled` (the former WS_AUTH_ENABLED is retired; see the legacy alias
    # in the Authentication block above).
    ws_token_expire_minutes: int = 60  # WebSocket token expiration (device token store)
    # Security audit #1116 finding A — server-side scope enforcement for tokens
    # that arrive in the URL query string.
    #
    # `authenticate_websocket` accepts any `type:access` JWT on `?token=`; it
    # does NOT require `scope == "ws"`. The "only short-lived scoped tokens
    # travel in URLs" property is therefore frontend discipline only, which is
    # exactly how the voice path went unnoticed. A URL token lands in proxy
    # access logs, browser history and Referer headers; a full access JWT there
    # is a durable credential in places that are not treated as secret.
    #
    # Rollout mirrors the satellite-enrollment ladder (OFF → soak → enforce):
    #   False (default) — byte-identical to before, except one WARNING per
    #                     unscoped URL token so the remaining callers become
    #                     visible in the logs before anything breaks.
    #   True            — a query-string token MUST carry `scope == "ws"`;
    #                     full access JWTs then only work via the
    #                     `Authorization: Bearer` header or the auth cookie.
    #
    # Do NOT flip this before the soak WARNING is silent for a full deploy
    # cycle. The flag only guards renfield's own /ws/* sockets: the external
    # voice-server is unaffected either way (in `registry` mode it verifies via
    # /internal/auth/verify, which does not read this flag; in `local` mode
    # `voice_server/auth.py::_validate_local` checks neither type nor scope) —
    # requiring a scope there is a separate, cross-repo step. Both instances
    # set it to true in their ConfigMap (#1343); the code default stays False.
    ws_require_scoped_query_token: bool = False
    # Lifetime of the short-lived, WS-scoped access JWT the browser fetches from
    # /api/ws/token and passes as ?token= on the WebSocket URL (security audit M2).
    # Kept tiny: long enough to open the socket, far too short to be useful if
    # harvested from a proxy access log later. A reconnect fetches a fresh one.
    ws_jwt_expire_seconds: int = 90

    # Security (review H1): comma-separated allowlist of satellite_ids permitted
    # to receive per-person BLE IRKs (which permanently de-anonymize a resident's
    # rotating BLE address — a location-tracking key). When non-empty, IRKs are
    # pushed ONLY to listed satellites; when empty (default) the push is ungated
    # for backward compatibility but logs a loud one-shot warning per satellite.
    # NOTE: this is a stop-gap — the full fix is a per-satellite enrollment
    # credential so a rogue LAN device can't register as a satellite at all.
    satellite_irk_allowlist: str = ""

    # Deaf-satellite watch (#1211). A satellite whose microphone delivers no
    # frames still connects, heartbeats and reports 0 errors -- it looks
    # healthy everywhere while hearing nothing (Wohnzimmer, 2026-11: two days).
    # Its heartbeat level (`audio_rms`/`audio_db`) is then frozen: a live mic
    # never repeats the same 0.1-resolution RMS across a dozen heartbeats. A
    # connected satellite whose level has not changed for
    # `satellite_deaf_after_seconds` is reported as not capturing (fleet
    # watchdog + admin page). Dark by default; off, nothing is tracked and the
    # roster entries carry no new key.
    satellite_deaf_watch_enabled: bool = False
    satellite_deaf_after_seconds: int = 600

    # Security (review H1, full fix): per-satellite enrollment credential. When
    # enabled, a satellite must present its enrollment PSK in the register frame
    # (verified constant-time against the bcrypt hash in the `satellites` table).
    # Effective-mode state machine (see docs/private/security/satellite-trust-design.md):
    #   - enabled=False (default): legacy — no PSK checks, byte-identical behavior.
    #   - enabled=True, not enforcing (PERMISSIVE/soak): a presented PSK is
    #     verified (wrong/unknown/revoked → reject); no PSK → allowed but logged
    #     unenrolled; IRKs pushed ONLY to verified-enrolled satellites.
    #   - ENFORCING (auto-flip latched): no valid PSK → reject.
    satellite_enrollment_enabled: bool = False
    # Auto-flip PERMISSIVE→ENFORCING once EVERY enrolled satellite row has
    # authenticated at least once (not just currently-connected ones), then
    # latch it persistently. Default off until the fleet is fully enrolled.
    satellite_enrollment_autoflip_enabled: bool = False
    # Accept the per-satellite enrollment PSK as the WebSocket HANDSHAKE
    # credential (auth-on instances; docs/design/household-auth-on-cutover.md
    # §6.1 Nr. 1, D-4c). Token format is self-identifying —
    # ``sat.<satellite_id>.<secret>`` — so the handshake verifies exactly ONE
    # row (no N×bcrypt per reconnect). Independent of the enrollment GATE above
    # (the register-frame soak/enforce state machine): this path always
    # verifies, never falls back to a user JWT, and binds the connection to the
    # satellite_id only. Dark by default; with AUTH_ENABLED=false the handshake
    # token is never read at all (byte-identical).
    satellite_psk_handshake_enabled: bool = False
    # Permissions a satellite turn WITHOUT a recognised speaker runs with
    # (auth-on instances; docs/design/household-auth-on-cutover.md §6.1 Nr. 2,
    # D-4a). Today such a turn carries `user_permissions=None`, which every MCP
    # and internal-tool gate reads as "no permission model in effect" — the
    # deliberate #690 fail-open so spoken commands keep working. Under auth-on
    # that leaves an unrecognised voice with EVERY tool. This list replaces the
    # None with a concrete grant set — a POSITIVE list over every MCP server:
    # what is named is reachable, everything else (including read-only servers
    # like documents or calendar) is denied for an unrecognised voice.
    # Comma list; EMPTY (the default) keeps today's `None` exactly, and the
    # substitution only ever happens with AUTH_ENABLED=true, so an auth-off
    # household is byte-identical either way.
    # Decided set (D-4a + D-4a-2, 2026-09-21): mcp.homeassistant (HA's MCP
    # server exposes Assist intents only — lights, blinds, media, volume,
    # timers; no service-call escape hatch), mcp.dlna, mcp.radio, mcp.jellyfin,
    # mcp.weather, mcp.search, mcp.news, plus rooms.read and ha.control (the
    # announce/broadcast gate — both inert on the intent path today, kept for
    # the paths that will read them). Scanner, calendar READ and the TV were
    # explicitly refused for unrecognised voices — mcp.calendar.read is not in
    # the set either; those stay for recognised speakers.
    satellite_anonymous_permissions: str = ""
    # Username of the DEVICE account an unrecognised satellite voice runs as
    # (auth-on; §6.1 Nr. 3, D-4b). With it the turn HAS an identity: it reads as
    # far as that account's circle memberships reach (the design gives it tier 2
    # at the admin only) and acts within its role — which then IS the grant set,
    # so SATELLITE_ANONYMOUS_PERMISSIONS above is only for the no-device-account
    # variant. What a device must never do is accumulate a person's traces:
    # `users.is_device_account` blocks memory extraction and presence booking,
    # and a recognised speaker replaces it inside the turn. Empty = no device
    # account (today's behaviour). The named user must carry the flag — a
    # person's account is never borrowed by a device. Every unresolvable case
    # (unknown name, user without the flag, DB hiccup) REFUSES the turn audibly
    # instead of quietly falling back to the list above, with one warning. So a
    # misspelled account name silences unrecognised voices: deliberate, because
    # a loud refusal beats a silent widening of what any voice may do.
    satellite_device_account: str = ""

    # C1 binary Opus transport for satellite audio (docs/design/
    # voice-identity-wakeword-verification.md §4, decision D6). Dark by
    # default: when off, a satellite that requests audio_codec=opus at
    # register is answered "pcm" and keeps the legacy base64-PCM JSON path —
    # byte-identical fleet behavior. When on (and opuslib/libopus is present
    # in the image), an opus-capable satellite streams binary frames that the
    # backend edge-decodes to PCM before the existing buffer, so STT/speaker
    # paths and the voice-server API are untouched.
    satellite_opus_enabled: bool = False

    # WebSocket Rate Limiting
    # Note: Audio streaming sends ~12.5 chunks/second, so limits must accommodate this
    ws_rate_limit_enabled: bool = True
    ws_rate_limit_per_second: int = 50  # Allows audio streaming + overhead
    ws_rate_limit_per_minute: int = 1000  # Allows longer recordings and multiple interactions

    # REST API Rate Limiting
    api_rate_limit_enabled: bool = True
    api_rate_limit_default: str = "100/minute"  # Default rate limit for most endpoints
    api_rate_limit_auth: str = "10/minute"      # Stricter limit for auth endpoints (login, register)
    api_rate_limit_voice: str = "30/minute"     # Voice endpoints (STT, TTS)
    api_rate_limit_chat: str = "60/minute"      # Chat endpoints
    api_rate_limit_admin: str = "200/minute"    # Admin endpoints (higher limit)
    # Folder/email-ingest PUSH endpoints. These are hit by the trusted,
    # Bearer-token-authed MCP watchers (one IP), whose own push-concurrency
    # semaphore is the intended throughput bound — not this per-IP limit, which
    # exists for untrusted user-API abuse. Since the Paperless leg was decoupled
    # (Design Z) the push returns in ms, so a watch-folder backlog now bursts far
    # above the 100/min default and 429s (stalling the drain). This generous
    # ceiling lets the MCP semaphore govern legit throughput while still capping a
    # leaked-token flood (the DB pool is the harder backstop). Env-tunable.
    api_rate_limit_ingest: str = "1200/minute"
    # Storage backend for the REST rate limiter (slowapi/limits URI). Default
    # "memory://" = per-pod counters (backwards-compatible; a multi-replica
    # deploy under-counts because each pod limits independently). Set to the
    # Redis URL (e.g. ${REDIS_URL}) for shared per-CLUSTER limiting so the auth
    # limit holds across replicas — required once the multi-user clone runs >1
    # backend pod (#693). limits accepts "redis://host:port/db".
    api_rate_limit_storage_uri: str = "memory://"
    # Socket timeout (connect + read) for a Redis limiter storage. slowapi checks
    # limits SYNCHRONOUSLY on the event loop, so this bounds how long one check can
    # stall every request when Redis is unreachable; after the first failure the
    # limiter counts in memory per pod until Redis answers again (#1797).
    api_rate_limit_storage_timeout_seconds: float = Field(default=0.5, gt=0)

    # Account lockout — throttle credential-stuffing beyond the per-IP rate
    # limit by locking a USERNAME after repeated failures (#693). Keyed on the
    # normalized username (not IP), so it survives an attacker rotating IPs; the
    # per-IP api_rate_limit_auth still caps request volume. Bounded duration +
    # env-disable keep the username-targeted-DoS surface small (an attacker who
    # knows a username can lock that user out for at most the duration). Backed
    # by Redis (fail-OPEN on outage — a Redis blip must not lock out the whole
    # household). Controlled solely by this flag; it is harmless-but-dormant in
    # the auth-off posture (nobody logs in), so it is not additionally gated on
    # auth_enabled.
    login_lockout_enabled: bool = True
    login_lockout_max_attempts: int = Field(default=5, ge=1, le=1000)  # failures from ONE client IP within the window → lock (username, IP); 0 would lock on every failure
    login_lockout_window_seconds: int = 900    # 15 min rolling failure window
    login_lockout_duration_seconds: int = 900  # 15 min lock once tripped
    # Backstop across ALL source IPs (2026-09-20): the per-IP scope means a
    # stranger who knows a username can lock out only their own address, not
    # the owner; this higher username-wide threshold still stops an attacker
    # rotating IPs. Keep it well above max_attempts or the per-IP scope is moot.
    login_lockout_username_max_attempts: int = Field(default=25, ge=1, le=1000)

    # WebSocket Connection Limits
    ws_max_connections_per_ip: int = 10
    ws_max_message_size: int = 1_000_000  # 1MB max message size
    ws_max_audio_buffer_size: int = 10_000_000  # 10MB max audio buffer per session

    # WebSocket Protocol
    ws_protocol_version: str = "1.0"

    # Satellite session timeouts -- read ONLY by the SatelliteManager (#1209).
    # Browser/web devices (DeviceManager) have NO sweep any more: they leave
    # the list on socket close alone (BL-0502, #1277).
    # This is a safety net for a HUNG satellite, not a second recording cap.
    # The binding recording limit sits on the satellite
    # (vad.max_recording_seconds: fleet 60s, code default 15s) and ends the
    # recording via `audio_end`, which takes the session out of LISTENING. This
    # value only takes effect when no `audio_end` arrives at all. It MUST sit
    # well above every device limit: below it the backend wins and the session
    # is discarded together with its buffered audio -- the recording is gone.
    # Until #1209 this value was never read, so the margin had no consequence;
    # since it took effect, the earlier 30s were too tight -- they would now
    # even sit BELOW the fleet limit of 60s.
    device_session_timeout: float = 120.0  # backstop, see above
    device_heartbeat_timeout: float = 60.0  # satellite silent this long -> disconnected (SatelliteManager only)

    # HA / Frigate integration timeouts moved to ha_glue/utils/config.py.

    # Agent LLM Defaults (fallback when prompt_manager has no config)
    # Answer cap of the agent's calls in tokens; 0 = a share of the model's
    # context (agent_service.agent_answer_tokens). Not unlimited: an answer that
    # outlasts agent_step_timeout is lost as a whole.
    agent_default_num_predict: int = Field(default=0, ge=0, le=32768)

    # Circuit Breaker
    cb_failure_threshold: int = Field(default=3, ge=1, le=50)
    cb_llm_recovery_timeout: float = Field(default=30.0, ge=1.0, le=600.0)
    cb_agent_recovery_timeout: float = Field(default=60.0, ge=1.0, le=600.0)

    # Cache TTLs (seconds) — ha_cache_ttl and satellite_package_cache_ttl
    # moved to ha_glue/utils/config.py.
    intent_feedback_cache_ttl: int = Field(default=300, ge=10, le=86400)
    # Cosine-similarity bars for past-correction matching. Two intentionally
    # different bars: the general bar (0.75) for surfacing similar past
    # corrections, and the stricter complexity-routing bar (0.80) for the
    # binary "is this query simple or complex?" decision where we want fewer
    # false positives. Both configurable so an operator can tune recall vs
    # precision per environment without a code change.
    intent_feedback_similarity_threshold: float = Field(default=0.75, ge=0.0, le=1.0)
    intent_feedback_complexity_threshold: float = Field(default=0.80, ge=0.0, le=1.0)

    # === Proactive Notifications ===
    proactive_enabled: bool = False                    # Master-Switch (opt-in)
    proactive_suppression_window: int = 60             # Dedup window in seconds
    proactive_tts_default: bool = True                 # TTS on by default
    proactive_notification_ttl: int = 86400            # Expiry in seconds (24h)

    # Phase 2: Notification Intelligence
    proactive_semantic_dedup_enabled: bool = False
    proactive_semantic_dedup_threshold: float = 0.85
    proactive_urgency_auto_enabled: bool = False
    proactive_enrichment_enabled: bool = False
    proactive_enrichment_model: str | None = None
    # Gate per notification kind (BL-0424): ONLY notifications of these
    # event_types may pass through the LLM (auto-urgency, enrichment). Default
    # = the technical senders (ops_alert and friends); personal notifications
    # (reminders, deadlines, HA events) stay verbatim and never touch the LLM.
    # Comma list, empty = no kind at all.
    proactive_llm_event_types: str = "ops_health,mcp_health,scheduled_task_health"
    proactive_feedback_learning_enabled: bool = False
    proactive_feedback_similarity_threshold: float = 0.80

    # Presence Detection / Media Follow Me settings moved to
    # ha_glue/utils/config.py.

    # Notification Polling (generic MCP server polling)
    notification_poller_enabled: bool = False           # Master-Switch for MCP notification polling
    notification_poller_startup_delay: int = 30         # Delay before first poll (seconds)

    # Telephony (#1650): Renfield holds ONE outbound WebSocket to the telephony
    # gateway (DMZ) and receives call events by push. The gateway knows numbers
    # only and never picks a recipient — privacy/recipient are decided here.
    telephony_enabled: bool = False
    telephony_gateway_url: str = ""                     # wss://<gateway>:8090/v1/events
    telephony_gateway_token: SecretStr = ""
    telephony_gateway_ca_pem: str = ""                  # self-signed gateway cert (PEM) = pinned trust anchor
    # (Recipients: every ACTIVE user of the instance gets a personal notification --
    # no room announcement, no public device broadcast -- fixed, not configurable.)
    # Voicemail transcript (#1669, docs/design/voicemail-transcript.md): fetch the
    # recording from the gateway, transcribe it on the voice-server WITHOUT a
    # voiceprint (embed=false) and add the text to the voicemail notification.
    # Needs TELEPHONY_ENABLED + VOICE_SERVER_URL. Off = no job, no request, the
    # notification is byte-identical.
    voicemail_transcript_enabled: bool = False

    # Fax reception (#1677, Telefonie Phase 3): a ``fax_received`` event from the
    # gateway queues a job that fetches the PDF (GET /v1/faxes/<name>) and files it
    # through the document pipeline (folder_ingest.ingest_document, Paperless
    # included) for ONE configured owner, who alone is notified. Needs
    # TELEPHONY_ENABLED and TELEPHONY_FAX_OWNER. Off = the event is ignored as before.
    telephony_fax_enabled: bool = False
    telephony_fax_owner: str = ""      # username or id; "" = not started
    telephony_fax_tier: int = Field(default=0, ge=0, le=4)  # circle tier of the filed document
    telephony_fax_kb: str = "Fax"      # the owner's KB (created on first use)
    telephony_fax_to_paperless: bool = True  # stamp for the out-of-band Paperless filing (Design Z)
    # Line alerts (#1680): the gateway's ``line_status`` (a number of THIS instance is
    # no longer registered at the Telekom / again) and the gateway itself being
    # unreachable for TELEPHONY_GATEWAY_ALERT_AFTER_SECONDS become an ops alert to
    # the owner admin (ops_alert.notify_admin). Off = line_status ignored, no alert.
    telephony_line_alerts_enabled: bool = False
    telephony_gateway_alert_after_seconds: int = Field(default=300, ge=60, le=86400)
    # Outbound calls (#1683, Telefonie Phase 4): "ruf mich an und sag mir ..." --
    # internal.phone_call rings the asking user's OWN number (confirmed by a code
    # call, /api/preferences/call-number) and speaks the message (Piper) via the
    # gateway's place_call. Needs TELEPHONY_ENABLED + auth on. Off = no tool, the
    # routes 404, no call is ever placed. The gateway has its own target/rate limits.
    telephony_outbound_enabled: bool = False
    telephony_call_per_hour: int = Field(default=5, ge=1, le=30)   # calls per user (incl. code calls)
    telephony_call_max_chars: int = Field(default=400, ge=50, le=1000)  # spoken message length
    # Call list: the agent can read who called which line, when and for how long
    # (internal.list_calls, "wer hat gestern angerufen?"). Asked from the gateway
    # on demand (GET /v1/calls, Asterisk's call detail records); nothing is stored
    # here. Numbers and times only, never a word a caller said. Needs
    # TELEPHONY_ENABLED + auth on and a gateway that serves /v1/calls. Off = no tool.
    telephony_call_list_enabled: bool = False
    # Inbound agent (#1696, Telefonie Phase 5): Renfield answers calls the gateway
    # offers (agent_offer) on its agent lines and takes a message. Several calls run
    # in parallel, each its own session; over TELEPHONY_AGENT_MAX_CALLS the offer is
    # left alone and the gateway sends the caller to the answering machine. The caller
    # has no user, no tools; no voiceprint. Mode "echo" = diagnostic (repeats what it
    # heard, nothing stored), "message" = the message dialogue with note + transcript
    # (kept TELEPHONY_AGENT_RETENTION_DAYS). Off = offers ignored (gateway falls back).
    telephony_inbound_agent_enabled: bool = False
    telephony_agent_mode: Literal["echo", "message"] = "message"
    telephony_agent_max_calls: int = Field(default=4, ge=1, le=16)
    telephony_agent_max_turns: int = Field(default=8, ge=2, le=20)
    # Start speech recognition on the first pause instead of after the end-of-turn silence; the result
    # is dropped if the caller speaks again (#1696). Saves ~0.45 s per turn, costs GPU on mid-sentence pauses.
    telephony_agent_early_stt: bool = False
    # Speak the answer sentence by sentence while the model still writes its JSON (#1696): the "say"
    # field comes first, so the note fields no longer delay the answer. One playback mark at the end.
    telephony_agent_stream_reply: bool = False
    # Barge-in: the caller speaking over an answer (or a "noch da?" prompt) stops it; the unplayed rest is
    # dropped at the gateway and what the caller says is the next turn. Never during the greeting (AI notice)
    # or the final goodbye. Stricter than a normal turn start (~320 ms at VAD 0.7) so line echo does not cut.
    telephony_agent_barge_in: bool = False
    telephony_agent_max_seconds: int = Field(default=180, ge=30, le=220)  # + one last turn (<= 30 s listen + STT/model/TTS) < Asterisk AGENT_MAX_SECONDS (300)
    telephony_agent_retention_days: int = Field(default=30, ge=1, le=365)
    # The model for the message dialogue; empty = OLLAMA_CHAT_MODEL. Called with thinking
    # off, JSON only, the call's own turns only (no user, tools, memory).
    telephony_agent_model: str = ""
    # Lines (E.164, comma-separated) where Renfield answers AT ONCE (nothing rings): the
    # gateway's "incoming call" for them is not notified, the call note replaces it. Only
    # with the agent on and in "message" mode. Lines that ring first stay notified.
    telephony_agent_answer_lines: str = ""
    # Who Renfield answers for, in the prompt ("Du nimmst für ... Telefonanrufe an"); empty = "einen
    # Haushalt" / "a household". A company line sets e.g. "die Firma Beispiel GmbH".
    telephony_agent_answers_for: str = Field(default="", max_length=120)
    # The first sentence the caller hears; empty = the built-in German greeting. Must name the AI
    # (EU AI Act Art. 50: "KI" or "künstliche Intelligenz") and say that the call is written down.
    telephony_agent_greeting: str = Field(default="", max_length=400)

    # Notification bell (#1653): a bell with an unread badge in the app header
    # that lists the viewer's own notifications (always viewer-scoped, admins
    # included) and refreshes live over /ws/user (`notifications_changed`).
    # Off = no bell, no extra endpoints answer, no events published.
    notification_bell_enabled: bool = False

    # Contact points (#1240): phone / mobile / fax as attributes of KG persons
    # and organizations (docs/design/kg-contact-points.md). Off = no table reads,
    # the routes 404, internal.find_contact refuses, the drawer shows nothing.
    contact_points_enabled: bool = False
    # Description proposals (#1753, docs/design/kg-description-proposals.md): a
    # description / extra types a private source suggests for an entity shared
    # more widely is kept as a proposal only the source's owner sees, instead of
    # being dropped. Off = resolve_entity behaves exactly as before, no row is
    # written, the routes 404, the review section is absent.
    kg_description_proposals_enabled: bool = False
    # Region for numbers written without a country code ("0170 ...").
    contact_points_default_region: str = "DE"
    # Stage 4 (#1240): the issuer's own numbers from documents (letterhead/footer
    # block, deterministic, no LLM; services/document_contact_points.py). Needs
    # CONTACT_POINTS_ENABLED too. Off = the Schicht-A hook writes nothing new.
    contact_points_from_documents_enabled: bool = False
    # Caller lookup (#1240 follow-up, docs/design/caller-lookup.md): the incoming-
    # call / voicemail notification names the caller from the RECIPIENT's visible
    # contact points (a hint, marked "nicht geprüft"), else an offline place hint.
    # Needs CONTACT_POINTS_ENABLED. Off = the notification text is byte-identical.
    caller_lookup_enabled: bool = False
    # Per recipient; a slower lookup announces the plain number instead.
    caller_lookup_timeout_s: float = 0.5

    # Web Push (#79): a content-free wake-up through the browser's push service
    # for the people the in-app notification reaches. Dark by default. The flag
    # alone activates nothing: every precondition (auth on, a valid VAPID key
    # pair, a contact address) is checked in ONE place,
    # ``services.push_preconditions.push_blocker``. The keys come from the
    # environment only (``bin/generate-vapid-keys.py`` prints a pair); nothing
    # is generated or persisted at startup.
    push_notifications_enabled: bool = False
    push_vapid_private_key: SecretStr | None = None    # base64url, raw 32-byte P-256 scalar
    push_vapid_public_key: str = ""                    # base64url, 65-byte uncompressed point
    push_vapid_claims_email: str = ""                  # contact for the push service ("mailto:" optional)
    # The endpoint URL is supplied by the browser and the backend POSTs to it,
    # so it is restricted to the known push services (SSRF). Exact host, or a
    # leading dot for a suffix match.
    push_allowed_endpoint_hosts: str = (
        "fcm.googleapis.com,updates.push.services.mozilla.com,"
        ".push.apple.com,.notify.windows.com"
    )
    push_send_timeout_seconds: float = Field(default=10.0, gt=0, le=60)

    # Phase 3: Reminders
    proactive_reminders_enabled: bool = False
    proactive_reminder_check_interval: int = 15        # seconds

    # Obligation-deadline notifier (Schicht A). Daily idempotent scan over
    # document_facts (obligations are the scheduling source of truth) →
    # owner-targeted lead-time reminders + a (fact, milestone) notified-ledger.
    # Opt-in; delivery degrades gracefully if proactive_enabled is off.
    obligation_notifier_enabled: bool = False
    obligation_notifier_interval: int = 86400          # daily (seconds)
    obligation_notifier_overdue_grace_days: int = 30   # still fire "overdue" within this window
    # MCP health self-detection (Phase 1): poll MCPManager.get_status() for
    # degraded/down servers + accept Plane-B ingest-MCP failure reports at
    # POST /api/mcp-health/report, and fire ONE proactive alert to the admin on a
    # new/recurring problem. Detect-and-notify only (no healing). Needs
    # proactive_enabled for the alert; surfacing in internal.system_health is free.
    mcp_health_monitor_enabled: bool = False
    mcp_health_monitor_interval: int = 120             # Plane-A poll interval (seconds)
    mcp_health_realert_seconds: float = 21600.0        # re-alert an ongoing issue after 6h
    # MCP health Phase 2 (self-healing): before alerting on a degraded/down server,
    # the monitor actively probes it (probe_server → single-shot reconnect). A server
    # that recovers is silently self-healed (no alert, ledger cleared); only a server
    # still broken after the heal attempt alerts. plugin_failed/no_tools that a
    # reconnect can't fix still alert (the post-probe health re-read decides).
    mcp_health_self_heal_enabled: bool = True
    mcp_health_self_heal_max_per_tick: int = 8         # cap probe/reconnect attempts per tick
    # Hard hang-guard per self-heal probe. probe_server's own RPC probes are 2s-
    # bounded, but the reconnect it drives (transport connect + init + tools/list)
    # can wedge on a pathological upstream (observed 2026-08-22: the run_at_boot
    # tick hung in the twin reconnect and silenced the WHOLE monitor loop — #1107).
    # Must exceed a worst-case honest reconnect (~3x mcp_connect_timeout + probes).
    mcp_health_self_heal_probe_timeout: float = Field(default=45.0, ge=5.0, le=600.0)
    # Functional health: track the last N HEALTH-CORRELATED tool-call outcomes per
    # server — True on a clean result, False on a TIMEOUT (server didn't respond).
    # App-level errors (device off / not found / success:false envelopes), caller
    # rejects, and session-death (already → "down") are NOT counted, so a burst of
    # legitimate app errors can't falsely flag a healthy server. A connected server
    # whose calls mostly TIME OUT → degraded (calls_failing).
    mcp_health_call_window: int = 10                   # rolling outcome window per server
    mcp_health_call_min_samples: int = 4               # need this many timeouts/successes before judging
    mcp_health_call_fail_ratio: float = 0.8            # >= this share timed out → calls_failing

    # --- Functional health probes (A1) ---------------------------------------
    # The gap Phase 2 left open: `calls_failing` counts only TIMEOUTS, because an
    # app-level error (device off, parcel not found) says nothing about the SERVER's
    # health — a correctness decision that must NOT be reversed. But it left two
    # blind spots: an upstream that answers every call with HTTP 500 looks like a
    # stream of app errors (Paperless, dead 3d 10h, 13/13 servers green), and a
    # server nobody calls produces no samples at all (n8n, unreachable, green).
    #
    # A probe escapes the bind: WE choose a cheap read-only call that must succeed,
    # so its failure IS a health signal. The verdict is kept separate from the
    # timeout window and folded into _server_health as `probe_failed`.
    #
    # The flag is ON, but the blast radius is the YAML, not the flag: a server with
    # no `health_probe` stanza in mcp_servers.yaml is never probed. That is the
    # deliberate throttle — a probe that itself generates load is worse than none.
    mcp_health_probe_enabled: bool = True
    # Default seconds between probes per server (per-server `interval` overrides).
    # Far longer than the monitor tick: this costs a real upstream request.
    mcp_health_probe_interval: int = Field(default=600, ge=30, le=86400)
    # Default per-probe call timeout (per-server `timeout` overrides).
    mcp_health_probe_timeout: float = Field(default=15.0, ge=1.0, le=300.0)
    # Consecutive failed probes before a server is judged degraded. >1 so a single
    # hiccup, rate-limit or restart window stays quiet.
    mcp_health_probe_fail_threshold: int = Field(default=2, ge=1, le=20)
    # Cap probes per monitor tick so a fleet-wide due-time alignment can't burst.
    mcp_health_probe_max_per_tick: int = Field(default=4, ge=1, le=50)
    # Hard hang-guard per probe, mirroring the self-heal guard: the call itself is
    # bounded by its own timeout, but a wedged transport can hang elsewhere and
    # freezing the monitor loop is exactly the #1107 failure we already paid for.
    mcp_health_probe_guard_timeout: float = Field(default=60.0, ge=5.0, le=600.0)

    # --- Phase 3: no-tools grace, upstream rate-limit signal, Retry-After -----
    # A connected server exposing ZERO tools reads degraded/no_tools at once (the
    # kiosk stays honest), but the ALERT waits this long: tools can register a
    # moment after connect, and the refresh loop (mcp_refresh_interval) re-lists
    # them. Keep it above ~2 refresh intervals or a lazy server alerts on every boot.
    mcp_health_no_tools_grace_seconds: float = Field(default=300.0, ge=0.0, le=86400.0)
    # Upstream throttling (HTTP 429 / "too many requests" inside an ERROR result) as
    # its OWN signal → degraded/rate_limited. Kept apart from the timeout window and
    # from the probe verdict. Dark: our own batch jobs (e.g. the Paperless dedupe
    # against a 60/min MCP) throttle themselves by design, so an operator has to
    # decide that a throttle is worth a kiosk colour and an alert.
    mcp_health_rate_limit_signal_enabled: bool = False
    # Windowed hysteresis: >= min_events throttles within window_seconds. Events age
    # out, so a burst can never pin a server red after the throttling has stopped.
    mcp_health_rate_limit_window_seconds: float = Field(default=900.0, ge=60.0, le=86400.0)
    mcp_health_rate_limit_min_events: int = Field(default=5, ge=1, le=1000)
    # Honour an upstream Retry-After per TOOL: refuse at once until it has passed
    # instead of sending requests we already know will be rejected. Dark, because it
    # changes call semantics.
    mcp_rate_limit_backoff_enabled: bool = False
    # Upper bound on an honoured Retry-After, so a bogus value cannot disable a tool.
    mcp_rate_limit_max_backoff_seconds: float = Field(default=300.0, ge=1.0, le=3600.0)
    # /health/ready bounds its DB check to this. Must stay below the readiness
    # probe's timeoutSeconds (5 s in k8s/backend.yaml).
    health_ready_db_timeout_seconds: float = Field(default=3.0, ge=0.5, le=30.0)
    # /health/ready bounds each OPTIONAL check (Redis ping, device-summary hook) to
    # this. A timeout there reports "degraded"/"unknown" and never fails readiness.
    # All checks run concurrently, so the probe's worst case is the DB bound above.
    health_ready_aux_timeout_seconds: float = Field(default=1.0, ge=0.1, le=10.0)
    # An MCP alert that did not reach the admin (no notification row) is retried
    # only after this backoff — not on every 120 s tick (alert storm during a
    # notification-pipeline outage) and not after the full re-alert TTL (silence).
    mcp_health_alert_retry_seconds: float = Field(default=600.0, ge=60.0, le=21600.0)

    # --- External HTTP watchdog (A3) -----------------------------------------
    # "Who notices that Renfield itself is gone?" A system that is down cannot
    # report itself, so this watches OTHER endpoints and lets the peer instance
    # watch this one. It runs as a scheduled task that RAISES on an unreachable
    # target, which means the A2 failure-streak machinery above provides the
    # threshold, the ledger, the re-alert TTL and the recovery notice — no second
    # alerting mechanism, and the engine's per-task advisory lock guarantees a
    # single replica probes per tick.
    #
    # HONEST LIMIT: mutual watching is silent when BOTH instances die together —
    # exactly what the 2026-09-11 iscsid restart did. Only an observer outside
    # the cluster covers that case.
    watchdog_enabled: bool = True
    # Comma-separated "name=url" targets. EMPTY (the default) → completely inert.
    # Probe the peer's /health/ready, never /health: the latter answers "ok" with a
    # dead database and would have stayed silent through the 21.5h outage.
    watchdog_targets: str = ""
    watchdog_timeout: float = Field(default=10.0, ge=1.0, le=120.0)
    # Seed interval for the built-in watchdog row (seconds).
    watchdog_interval: int = Field(default=120, ge=30, le=86400)

    # Weekly obligation digest — the safety floor under the per-milestone
    # notifier. One owner-targeted summary per ISO week of every OPEN obligation
    # (no lower date bound), so a late-extracted / very-overdue deadline the
    # notifier's grace window missed still surfaces. Opt-in; also needs
    # proactive_enabled (delivery runs through the proactive subsystem).
    obligation_digest_enabled: bool = False
    obligation_digest_interval: int = 604800           # weekly (seconds)
    obligation_digest_horizon_days: int = 30           # include upcoming within N days (overdue always included)

    # Obligation → calendar auto-push (Calendar MCP). Per-user, opt-in: only
    # users who set a calendar preference get their open obligations mirrored as
    # calendar events (create/update/delete reconciler). Needs the calendar MCP
    # (CALENDAR_ENABLED) reachable; degrades gracefully if not. Events are timed
    # at obligation_calendar_event_hour (all-day not supported by the MCP).
    obligation_calendar_sync_enabled: bool = False
    obligation_calendar_sync_interval: int = 86400     # daily (seconds)
    obligation_calendar_event_hour: int = 9            # local hour for the (timed) event
    obligation_calendar_horizon_days: int = 90         # sync obligations due within N days
    obligation_calendar_retain_past_days: int = 30     # keep past-due events this long before cleanup
    obligation_calendar_max_ops_per_run: int = 100     # cap create/update MCP calls per user per pass

    @model_validator(mode="after")
    def warn_voice_browser_client_id_missing(self) -> "Settings":
        """Soft misconfiguration: browser voice on an auth-on instance without a
        registry client id. The shared registry voice-server rejects a /ws/voice
        handshake without ``?client=`` on its primary port, so the mic would
        silently fail for every user. Warn (not fail): a build-time
        VITE_VOICE_CLIENT_ID may still cover it, and auth-off instances use the
        anonymous path. Household (auth off) never trips this."""
        if (
            self.auth_enabled
            and self.features.get("voice")
            and not self.voice_browser_client_id
        ):
            logger.warning(
                "⚠ FEATURE_VOICE and AUTH_ENABLED are on but VOICE_BROWSER_CLIENT_ID "
                "is empty — the browser /ws/voice handshake carries no ?client= "
                "unless the frontend was built with VITE_VOICE_CLIENT_ID, and the "
                "shared registry voice-server rejects it. Set "
                "VOICE_BROWSER_CLIENT_ID to this instance's registry row."
            )
        return self

    @property
    def features(self) -> dict[str, bool]:
        """Resolve feature flags: explicit override > edition preset."""
        presets = {
            "community": {"smart_home": True, "cameras": True, "satellites": True, "voice": True, "tasks": True, "knowledge": True, "knowledge_graph": True},
            "pro": {"smart_home": False, "cameras": False, "satellites": False, "voice": False, "tasks": False, "knowledge": False, "knowledge_graph": False},
        }
        defaults = presets.get(self.renfield_edition, presets["pro"])
        return {
            "smart_home": self.feature_smart_home if self.feature_smart_home is not None else defaults["smart_home"],
            "cameras": self.feature_cameras if self.feature_cameras is not None else defaults["cameras"],
            "satellites": self.feature_satellites if self.feature_satellites is not None else defaults["satellites"],
            "voice": self.feature_voice if self.feature_voice is not None else defaults["voice"],
            "tasks": getattr(self, 'feature_tasks', None) if getattr(self, 'feature_tasks', None) is not None else defaults.get("tasks", True),
            "knowledge": getattr(self, 'feature_knowledge', None) if getattr(self, 'feature_knowledge', None) is not None else defaults.get("knowledge", True),
            "knowledge_graph": getattr(self, 'feature_knowledge_graph', None) if getattr(self, 'feature_knowledge_graph', None) is not None else defaults.get("knowledge_graph", True),
            # Notes is gated by its own flag (not an edition default). It must be
            # present here so the frontend `isFeatureEnabled('notes')` — which the
            # /wissen Notizen lens visibility uses — agrees with `notes_enabled`
            # (the route gate via /api/config/features). Without it an unknown key
            # defaults to visible, so with the workspace ON but notes OFF (the
            # household default) the lens would show and dead-end on a blank route.
            "notes": self.notes_enabled,
        }

    @property
    def allowed_extensions_list(self) -> list[str]:
        """Returns allowed_extensions as a list"""
        return [ext.strip().lower() for ext in self.allowed_extensions.split(",")]

    @property
    def email_ingest_mailboxes(self) -> list[dict]:
        """Parsed email-ingest routing table from ``email_ingest_mailboxes_json``.
        Graceful: a malformed JSON value logs + falls back to ``[]`` so a config
        typo can't crash the backend at import (a typed ``list[dict]`` env would).
        """
        raw = (self.email_ingest_mailboxes_json or "").strip()
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            logger.warning("email_ingest_mailboxes_json is not valid JSON; using []")
            return []
        if not isinstance(data, list):
            logger.warning("email_ingest_mailboxes_json is not a JSON list; using []")
            return []
        return [e for e in data if isinstance(e, dict)]

    @property
    def supported_languages_list(self) -> list[str]:
        """Returns supported_languages as a list"""
        return [lang.strip().lower() for lang in self.supported_languages.split(",")]

    @property
    def piper_voice_map(self) -> dict[str, str]:
        """
        Returns piper_voices as a dictionary mapping language code to voice name.
        Example: {"de": "de_DE-thorsten-high", "en": "en_US-amy-medium"}
        """
        voice_map = {}
        for pair in self.piper_voices.split(","):
            if ":" in pair:
                lang, voice = pair.strip().split(":", 1)
                voice_map[lang.strip().lower()] = voice.strip()
        # Ensure default language has a voice (fallback to piper_default_voice)
        if self.default_language not in voice_map:
            voice_map[self.default_language] = self.piper_default_voice
        return voice_map

    @model_validator(mode="after")
    def warn_deprecated_extract_mode_env(self) -> "Settings":
        """Surface stale `MEMORY_EXTRACT_RETRIEVAL_MODE` env vars.

        The mode enum (`threshold_filter`/`no_filter`/`score_aware`) was an
        experiment-only knob introduced and removed within the 2026-05-15
        Lane D work. Silent-ignore is the Pydantic Settings default for
        unknown env vars; operators who followed internal notes and set
        the env var would think the knob is still wired. Bark loudly so
        they switch to `MEMORY_EXTRACT_RETRIEVAL_THRESHOLD`.
        """
        if os.getenv("MEMORY_EXTRACT_RETRIEVAL_MODE"):
            logger.warning(
                "MEMORY_EXTRACT_RETRIEVAL_MODE is set but no longer recognised "
                "(removed in PR #583). Use MEMORY_EXTRACT_RETRIEVAL_THRESHOLD "
                "(float 0.0-1.0; production default 0.0) instead. See "
                "docs/lane-d-extract-retrieval-threshold.md."
            )
        return self

    @model_validator(mode="after")
    def assemble_database_url(self) -> "Settings":
        """Assembles DATABASE_URL from parts when not set explicitly."""
        if self.database_url is None:
            self.database_url = (
                f"postgresql://{self.postgres_user}:{self.postgres_password.get_secret_value()}"
                f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
            )
        return self

    @model_validator(mode="after")
    def warn_on_changeme_defaults(self) -> "Settings":
        """W13 — Emit a loud WARNING for any secret/password field still set
        to its placeholder default.

        For each field name in `_CHANGEME_FIELDS`, compare the current
        resolved value to the field's class-level default (read live from
        `Settings.model_fields[name].default`). If they match, the env
        override didn't take effect — i.e. the placeholder is in use.

        Gated to non-development environments so dev/test runs aren't
        spammed with a warning that exists to catch production-deploy
        regressions. Trigger condition: `RENFIELD_ENV` is set to anything
        other than the default `"development"` (e.g. `"production"`,
        `"staging"`, or `"prod"`). Tests can opt in to the warning path
        by setting RENFIELD_ENV explicitly.

        Only the secrets every process reads; the API-only ones are checked
        by :meth:`warn_on_api_changeme_defaults` at API startup.
        """
        self._warn_on_placeholders(_CHANGEME_FIELDS)
        return self

    def warn_on_api_changeme_defaults(self) -> None:
        """The W13 warning for the secrets only the API process reads
        (`_API_CHANGEME_FIELDS`). Called by the API startup, never by a
        worker — a worker is not given these secrets."""
        self._warn_on_placeholders(_API_CHANGEME_FIELDS)

    def _warn_on_placeholders(self, field_names: tuple[str, ...]) -> None:
        env = self.renfield_env.strip().lower()
        if env in _DEVELOPMENT_ENVS:
            return

        offenders: list[str] = []
        for field_name in field_names:
            field_info = type(self).model_fields.get(field_name)
            if field_info is None:
                continue  # field renamed/removed — silent skip is intentional
            placeholder_default = field_info.default
            if isinstance(placeholder_default, SecretStr):
                placeholder_default = placeholder_default.get_secret_value()
            value = getattr(self, field_name, None)
            if value is None:
                continue
            current = value.get_secret_value() if isinstance(value, SecretStr) else value
            if current == placeholder_default:
                offenders.append(field_name)

        if offenders:
            logger.warning(
                f"⚠ INSECURE DEFAULT(S) IN USE — RENFIELD_ENV={env!r} but the "
                f"following fields are still on their class-level placeholder "
                f"default: {', '.join(offenders)}. Set them via env vars "
                f"({', '.join(name.upper() for name in offenders)}) or "
                "Docker Secrets."
            )

    @model_validator(mode="after")
    def fail_closed_on_insecure_jwt_key(self) -> "Settings":
        """Security (review M1 + #692): refuse to boot when the JWT signing key
        is insecure and it matters.

        A WARNING is insufficient: the placeholder is public (ships in the repo),
        so a known/weak key lets anyone forge a valid admin JWT (HS256 over the
        key) — a full auth bypass the moment auth is used. Enforced when EITHER
        ``AUTH_ENABLED=true`` OR ``RENFIELD_ENV`` declares a real deployment
        (production/prod/staging) — the latter closes the "auth is off today but
        the key is still weak" gap (#692). Insecure = the placeholder default OR
        shorter than 32 chars (too little entropy for HS256).

        Dev/test and the current single-user household deploy (AUTH_ENABLED=false
        with RENFIELD_ENV unset → "development") are unaffected: the guard only
        arms once an operator declares production, at which point a strong
        SECRET_KEY must already be provisioned.
        """
        env = self.renfield_env.strip().lower()
        is_real_env = env in _REAL_DEPLOY_ENVS
        if not (self.auth_enabled or is_real_env):
            return self

        field_info = type(self).model_fields.get("secret_key")
        placeholder = field_info.default if field_info else None
        if isinstance(placeholder, SecretStr):
            placeholder = placeholder.get_secret_value()
        current = (
            self.secret_key.get_secret_value()
            if isinstance(self.secret_key, SecretStr)
            else self.secret_key
        ) or ""

        reason = None
        if placeholder is not None and current == placeholder:
            reason = "still the placeholder default (public — it ships in the repo)"
        elif len(current) < 32:
            reason = f"too short ({len(current)} chars; need >= 32 for HS256 entropy)"

        if reason:
            raise ValueError(
                f"SECRET_KEY is insecure: {reason}. (AUTH_ENABLED={self.auth_enabled}, "
                f"RENFIELD_ENV={env!r}) — refusing to start. A weak/known key lets an "
                "attacker forge JWTs. Set SECRET_KEY to a strong random value "
                "(>= 32 random chars, env var or Docker secret)."
            )
        return self

    @model_validator(mode="after")
    def assert_auth_config_consistency(self) -> "Settings":
        """Security (#697): fail loud on an incoherent auth posture, warn on soft
        misconfigurations. Prevents a deploy that *looks* authenticated but has a
        security control silently disabled.

        HARD FAIL — a ``WS_AUTH_ENABLED`` that CONTRADICTS ``AUTH_ENABLED``. The
        separate WebSocket flag is retired: the WS surface follows
        ``auth_enabled``. This check used to guard the phantom-control case
        (``AUTH_ENABLED=true`` + ``WS_AUTH_ENABLED=false``, where HTTP routes
        authenticate but ``authenticate_websocket`` short-circuits to
        auth-skipped, so no ``user_id`` resolves and the WS chat-session
        ownership check (#657) becomes a no-op). It now guards the transition
        instead: a leftover key that agrees is a deprecation warning, a leftover
        key that disagrees means the operator's intent is ambiguous — refuse to
        boot rather than silently pick a side.

        WARN (not fatal — may be intentional in some deploys):
        - ``AUTH_ENABLED=true`` with wildcard ``CORS_ORIGINS='*'`` — with Bearer
          tokens this is less severe than with cookies, but a real deployment
          should pin origins.
        - A real ``RENFIELD_ENV`` (production/prod/staging) with
          ``ALLOW_REGISTRATION=true`` — open self-registration in a multi-user
          deployment lets anyone mint a Gast account.

        HARD FAIL (2026-09-20) — a real ``RENFIELD_ENV`` with ``AUTH_ENABLED=true``
        and ``ALLOW_REGISTRATION`` NOT set at all (inherited default): an
        authenticated production instance must decide on signup explicitly;
        a value from any settings source (env, .env) counts as set.

        The current single-user posture (auth off) trips nothing: every check is
        gated on ``auth_enabled`` (or a production env), so an all-false config
        is byte-identical.
        """
        if self.ws_auth_enabled_legacy is not None:
            if self.ws_auth_enabled_legacy != self.auth_enabled:
                raise ValueError(
                    "Inconsistent auth config: WS_AUTH_ENABLED="
                    f"{str(self.ws_auth_enabled_legacy).lower()} contradicts "
                    f"AUTH_ENABLED={str(self.auth_enabled).lower()}. "
                    "WS_AUTH_ENABLED is RETIRED — the WebSocket surface follows "
                    "AUTH_ENABLED. (AUTH_ENABLED=true with WS_AUTH_ENABLED=false "
                    "never booted; the reverse used to boot and left the REST "
                    "surface open, which is exactly the ambiguity being removed.) "
                    "Remove WS_AUTH_ENABLED from the environment/ConfigMap or set "
                    "it to the same value as AUTH_ENABLED (refusing to start on an "
                    "ambiguous auth posture)."
                )
            logger.warning(
                "⚠ WS_AUTH_ENABLED is deprecated and no longer read as a switch — "
                "AUTH_ENABLED alone governs the WebSocket surface. The configured "
                f"value agrees with AUTH_ENABLED={str(self.auth_enabled).lower()}, "
                "so nothing changes; remove the key from the environment/ConfigMap."
            )

        env = self.renfield_env.strip().lower()

        # HARD FAIL — cookie session with a broken/unsafe posture. Cookies need
        # credentialed CORS (impossible with a wildcard origin) AND the WS Origin
        # allowlist as the CSWSH guard (also defeated by a wildcard); they are
        # meaningless with auth off; and a non-Secure cookie leaks the session on
        # plain HTTP. Refuse to boot rather than run a broken/insecure cookie mode.
        if self.auth_cookie_enabled:
            if self.cors_origins.strip() == "*":
                raise ValueError(
                    "Inconsistent auth config: AUTH_COOKIE_ENABLED=true with "
                    "CORS_ORIGINS='*' — credentialed CORS is impossible with a "
                    "wildcard origin (cookies won't be sent) and the WS CSWSH "
                    "Origin allowlist is skipped. Pin CORS_ORIGINS to the "
                    "frontend origin(s) before enabling cookie auth."
                )
            if not self.auth_enabled:
                raise ValueError(
                    "Inconsistent auth config: AUTH_COOKIE_ENABLED=true with "
                    "AUTH_ENABLED=false — a cookie session is meaningless without "
                    "authentication. Enable AUTH_ENABLED or disable cookie auth."
                )
            if not self.cookie_secure and env in _REAL_DEPLOY_ENVS:
                raise ValueError(
                    "Inconsistent auth config: AUTH_COOKIE_ENABLED=true with "
                    f"COOKIE_SECURE=false on RENFIELD_ENV={self.renfield_env!r} — "
                    "the session cookie would be sent over plain HTTP. Set "
                    "COOKIE_SECURE=true (only relax it in a dev env)."
                )
            if self.cookie_samesite.lower() not in {"lax", "strict", "none"}:
                raise ValueError(
                    "Invalid COOKIE_SAMESITE="
                    f"{self.cookie_samesite!r} — must be one of lax/strict/none "
                    "(a typo would 500 at Set-Cookie time, not boot)."
                )
        elif self.auth_enabled and self.cors_origins.strip() == "*":
            logger.warning(
                "⚠ AUTH_ENABLED=true with CORS_ORIGINS='*' (wildcard). A real "
                "deployment should pin CORS_ORIGINS to the frontend origin(s)."
            )

        is_real_env = env in _REAL_DEPLOY_ENVS
        # Self-registration on a real, AUTHENTICATED instance must be a decision,
        # not an inheritance: the code default is True (dev + the auth-off
        # household), so an instance that merely forgot the key would expose
        # signup to the internet. Checked on model_fields_set, independent of the
        # default's value — a settings source (env / .env) counts as "set".
        if is_real_env and self.auth_enabled and "allow_registration" not in self.model_fields_set:
            raise ValueError(
                f"RENFIELD_ENV={self.renfield_env!r} with AUTH_ENABLED=true and "
                "ALLOW_REGISTRATION unset — the default (true) would open "
                "self-registration to anyone. Set ALLOW_REGISTRATION=false, or "
                "=true explicitly if public signup is intended."
            )
        if is_real_env and self.allow_registration:
            logger.warning(
                f"⚠ RENFIELD_ENV={self.renfield_env!r} with ALLOW_REGISTRATION=true "
                "— open self-registration lets anyone create an account. Set "
                "ALLOW_REGISTRATION=false unless self-signup is intended."
            )
        return self

    @model_validator(mode="after")
    def assert_credential_provider_config(self) -> "Settings":
        """Fail closed on a credential posture where nobody could log in, or
        where a directory password would cross the wire in clear text (#1345).

        HARD FAIL — ``LDAP_AUTH_ENABLED=true`` with an ``LDAP_URL`` that is not
        ``ldaps://``: there is no StartTLS, so a plain ``ldap://`` bind sends
        the service-account and the user's password unencrypted. ``ldaps://``
        alone is not the whole guarantee: the provider also VERIFIES the server
        certificate (``auth.providers.ldap._verifying_tls``); a configured
        ``LDAP_CA_CERT_FILE`` that is not a file fails here too.

        HARD FAIL — ``DB_AUTH_ENABLED=false`` without a fully configured LDAP
        provider (enabled, ``LDAP_URL``, ``LDAP_AUTH_USER_BASE_DN``): LDAP is
        the only other credential provider, so the walk would decline every
        login. Whether an identity consumer exists to turn an LDAP result into
        a user is checked at startup, after the plugins are loaded
        (``auth.registry.assert_login_possible``).

        The default posture (db on, LDAP off) trips nothing.
        """
        url = self.ldap_url.strip()
        if self.ldap_auth_enabled and url and not url.lower().startswith("ldaps://"):
            raise ValueError(
                f"LDAP_AUTH_ENABLED=true with LDAP_URL={url!r} — only ldaps:// is "
                "supported (no StartTLS); a plain ldap:// bind would send the "
                "service-account and user passwords in clear text. Use "
                "ldaps://host:636 (the server certificate is verified against "
                "LDAP_CA_CERT_FILE or the system CA store)."
            )
        ca_file = self.ldap_ca_cert_file.strip()
        if self.ldap_auth_enabled and ca_file and not os.path.isfile(ca_file):
            raise ValueError(
                f"LDAP_CA_CERT_FILE={ca_file!r} is not a readable file — the "
                "directory certificate could not be verified, so every LDAP "
                "login would fail. Mount the CA bundle or unset the variable "
                "(system CA store)."
            )
        if not self.db_auth_enabled:
            missing = [
                name
                for name, ok in (
                    ("LDAP_AUTH_ENABLED=true", self.ldap_auth_enabled),
                    ("LDAP_URL", bool(url)),
                    ("LDAP_AUTH_USER_BASE_DN", bool(self.ldap_auth_user_base_dn.strip())),
                )
                if not ok
            ]
            if missing:
                raise ValueError(
                    "DB_AUTH_ENABLED=false without another credential provider — "
                    f"missing: {', '.join(missing)}. Nobody could log in. "
                    "Configure LDAP or set DB_AUTH_ENABLED=true."
                )
        return self

    @model_validator(mode="after")
    def assert_oauth_redirect_config(self) -> "Settings":
        """An enabled OAuth redirect provider needs the SSO hand-off (#1344).

        The callback delivers the session to the SPA ONLY through the one-time
        hand-off code (``POST /api/auth/sso/exchange``, gated by
        ``SSO_HANDOFF_ENABLED``) — never a token in a URL. With the hand-off
        off, every federated login would end in a dead callback, so an
        enabled provider without it fails the boot. A non-positive state TTL
        would make every callback fail the same way.
        """
        enabled = [
            name
            for name, on in (
                ("OAUTH_GOOGLE_ENABLED", self.oauth_google_enabled),
                ("OAUTH_GITHUB_ENABLED", self.oauth_github_enabled),
                ("OAUTH_APPLE_ENABLED", self.oauth_apple_enabled),
            )
            if on
        ]
        if not enabled:
            return self
        if not self.sso_handoff_enabled:
            raise ValueError(
                f"{', '.join(enabled)}=true requires SSO_HANDOFF_ENABLED=true — "
                "the OAuth callback hands the session to the browser only via the "
                "one-time hand-off code."
            )
        if self.oauth_state_ttl_seconds <= 0:
            raise ValueError("OAUTH_STATE_TTL_SECONDS must be positive.")
        return self

    @model_validator(mode="after")
    def assert_subsume_is_single_user(self) -> "Settings":
        """Subsume is single-user until the cutover says otherwise (§8.2, D-7).

        ``MEMORY_SUBSUME_TO_KG`` DROPS a flat fact memory on the argument that
        the knowledge graph already holds it. That argument is per-asker: with
        several users the graph holds other people's entities too, and a fact
        dropped against the wrong person's node is gone — memories are the one
        corpus with no second copy.

        P0 Nr. 7 makes the decision per-asker (subject resolution through
        ``kg_entities_circles_filter``, the captured set keyed by entity id, the
        relation proof owner-bound). This gate stays on anyway, by decision: the
        household must turn subsume OFF when it turns auth ON, and turn it back
        on deliberately once the multi-user path has been watched in the wild.
        An automatic "it is fixed, carry on" is exactly the silent widening the
        cutover is built to avoid.

        Remove this validator when the cutover is done and subsume has been
        re-enabled on purpose — it is a dated gate, not a permanent invariant.
        The private instance never sets the key (default ``False``), so it is
        untouched, and the auth-off household is untouched today.
        """
        if self.memory_subsume_to_kg and self.auth_enabled:
            raise ValueError(
                "MEMORY_SUBSUME_TO_KG=true with AUTH_ENABLED=true — subsume "
                "DROPS a flat fact memory because the knowledge graph is said to "
                "hold it, and a fact dropped against another user's same-named "
                "entity is unrecoverable. The multi-user path is built (auth-on "
                "cutover §8.2) but not yet released: set MEMORY_SUBSUME_TO_KG="
                "false when switching AUTH_ENABLED on, and re-enable it "
                "deliberately after the cutover."
            )
        return self

    @model_validator(mode="after")
    def assert_login_lockout_thresholds(self) -> "Settings":
        """The username-wide backstop must sit ABOVE the per-IP threshold, or the
        per-IP scope is moot (every lock would be a username-wide lock again —
        the DoS BL-0125 removed). A misordering is a config error, not a posture."""
        if self.login_lockout_username_max_attempts < self.login_lockout_max_attempts:
            raise ValueError(
                f"LOGIN_LOCKOUT_USERNAME_MAX_ATTEMPTS={self.login_lockout_username_max_attempts} "
                f"must be >= LOGIN_LOCKOUT_MAX_ATTEMPTS={self.login_lockout_max_attempts} "
                "— the username-wide backstop is meant to trip AFTER the per-IP scope."
            )
        return self

    @property
    def federation_retrieve_deadline(self) -> float:
        """Seconds the WHOLE retrieval step of an inbound federated query may
        take: the fan-out and graph expansion after it. What the request
        window leaves once the synthesis and the headroom are taken out --
        derived, not configured, so the three numbers cannot drift apart.
        The backstop; the retrieval works to `federation_retrieve_budget`."""
        return (
            FEDERATION_REQUEST_TTL_SECONDS
            - self.federation_synthesis_timeout
            - FEDERATION_ANSWER_HEADROOM_SECONDS
        )

    @property
    def federation_retrieve_budget(self) -> float:
        """Seconds the retrieval itself is given inside
        `federation_retrieve_deadline`: the fan-out must finish within it
        (else the query fails), graph expansion gets what the fan-out leaves
        of it (else the answer is unexpanded). The step deadline behind it is
        only the backstop."""
        step = self.federation_retrieve_deadline
        return step - min(FEDERATION_RETRIEVE_CANCEL_MARGIN_SECONDS, step / 10)

    @model_validator(mode="after")
    def assert_federated_answer_fits_its_window(self) -> "Settings":
        """Retrieval plus synthesis must end inside the window the far side
        polls in. Each field's own range allowed 29 s + 59 s against a window
        of 60 s; the relation was only written in a comment."""
        # Against the BUDGET, not the step deadline: a source allowed to run
        # longer than the fan-out may would turn every slow source into a
        # failed query instead of one crashed source.
        # STRICTLY less: at equality the source's timer and the fan-out's
        # race, and the scheduler decides between one crashed source and a
        # failed query.
        if self.atom_fanout_source_timeout >= self.federation_retrieve_budget:
            raise ValueError(
                f"ATOM_FANOUT_SOURCE_TIMEOUT={self.atom_fanout_source_timeout:g} "
                f"does not stay below the {self.federation_retrieve_budget:g} s the retrieval "
                f"of a federated query is given: the {FEDERATION_REQUEST_TTL_SECONDS} s "
                "a request lives, less FEDERATION_SYNTHESIS_TIMEOUT="
                f"{self.federation_synthesis_timeout:g}, "
                f"{FEDERATION_ANSWER_HEADROOM_SECONDS:g} s headroom and a "
                "cancellation margin. The far side would stop polling before "
                "the answer is ready. Lower one of the two."
            )
        return self

    class Config:
        env_file = ".env"
        secrets_dir = "/run/secrets"
        case_sensitive = False


# The global settings instance
settings = Settings()


@lru_cache
def get_settings() -> Settings:
    """Returns the settings instance (cached)."""
    return settings
