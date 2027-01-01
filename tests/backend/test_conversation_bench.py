"""Conversation bench driver -- a measurement, not a test.

Skipped unless `RENFIELD_CONV_BENCH_CASES` names a case file; start it with
`bin/measure-conversation.py`, which sets the variables below and runs this
module through `bin/run-backend-tests.sh` on a database of its own.

Every conversation runs turn by turn through the REAL chat WebSocket route
(`api/websocket/chat_handler.py`) on real Postgres, with the real area
question, tool preselection, agent loop, memory retrieval and memory
extraction, against the production models and the production ConfigMap
values. Only two things are stood in for:

  - the MCP servers: a real `MCPManager` with captured tool lists
    (`_llm_bench.standin_manager`); what a call answers comes from the case's
    tool script (`_conversation_bench.find_script`);
  - the login: the asker is a seeded admin user.

Internal tools without a script run for real against the (empty) test
database. One pytest item is one conversation in one repetition, so the
harness empties the database between conversations.

Environment:
  RENFIELD_CONV_BENCH_CASES    case file(s), `:`-separated
  RENFIELD_CONV_BENCH_OUT      JSONL file, one line per turn (appended)
  RENFIELD_CONV_BENCH_REPS     repetitions per conversation (default 1)
  RENFIELD_CONV_BENCH_ONLY     regular expression over conversation ids
  RENFIELD_CONV_BENCH_SPLIT    all | train | holdout (default all)
  RENFIELD_CONV_BENCH_MODE     socket (one connection per conversation,
                               default) | reconnect (a new connection per
                               turn: history comes from the database) |
                               satellite (the voice path of a satellite, only
                               STT and TTS replaced; #1726 step 0)
  RENFIELD_CONV_BENCH_EXTRACT  wait (default: the next turn starts after the
                               memory extraction of the last one finished) |
                               nowait
  RENFIELD_CONV_BENCH_OLLAMA   URL that stands in for the in-cluster
                               `http://ollama:11434` (router, embeddings)
  RENFIELD_CONV_BENCH_CONFIGMAP  ConfigMap whose renfield-env values apply
                               (default k8s/configmap.yaml)
  RENFIELD_CONV_BENCH_PROMPTS  1: keep every LLM prompt of a turn, not only
                               the last agent prompt
  RENFIELD_CONV_BENCH_PLUGINS  `<dir>=<spec>;...` plugins to load like
                               PLUGIN_MODULES (e.g. the rental plugin)
  RENFIELD_CONV_BENCH_TURN_TIMEOUT  seconds one turn may take before the
                               bench dumps the stack of every task of the app
                               into the turn's line (`hang_stacks`) and ends
                               the conversation (default 300; a turn that never
                               finishes otherwise blocks the run for good)
  RENFIELD_CONV_BENCH_SET      `K=V;K=V` settings applied over the ConfigMap
                               (an ablation: another router model, a cap)
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CASES = os.environ.get("RENFIELD_CONV_BENCH_CASES", "")

pytestmark = [
    pytest.mark.backend,
    pytest.mark.database,
    pytest.mark.skipif(not CASES, reason="conversation bench: set RENFIELD_CONV_BENCH_CASES"),
]

BENCH_USER_ID = 1
BENCH_SPEAKER_ID = 9101
BENCH_SPEAKER = "bench-voice"
BENCH_DEVICE_ID = 9102
BENCH_SECOND_USER_ID = 9103
BENCH_SECOND_SPEAKER_ID = 9104
BENCH_SECOND_SPEAKER = "bench-voice-2"
#: The speaker of a turn that names none: the bench user, recognised.
RECOGNISED = {"confidence": 0.9}
BENCH_SATELLITE = "bench-sat"

DEFAULT_NOW = "2026-12-22T10:00:00"
# ConfigMap keys that describe the cluster, not the behaviour under test.
_INFRA_SUFFIXES = ("_URI", "_HOST", "_PATH", "_DIR", "_FILE", "_PORT", "_SECRET", "_TOKEN")
_LLM_URL_KEYS = {
    "OLLAMA_URL", "OLLAMA_EMBED_URL", "OLLAMA_VISION_URL", "OLLAMA_FALLBACK_URL",
    "LLM_OPENAI_BASE_URL", "LLM_OPENAI_EMBED_BASE_URL", "AGENT_ROUTER_URL", "AGENT_OLLAMA_URL",
}


def _conversations() -> list[dict]:
    if not CASES:
        return []
    sys.path.insert(0, str(ROOT / "bin"))
    from _conversation_bench import load_conversations

    return load_conversations(
        CASES.split(":"),
        only=os.environ.get("RENFIELD_CONV_BENCH_ONLY") or None,
        split=os.environ.get("RENFIELD_CONV_BENCH_SPLIT", "all"),
    )


def _params():
    reps = int(os.environ.get("RENFIELD_CONV_BENCH_REPS", "1"))
    return [pytest.param(conv, rep, id=f"{conv['id']}-r{rep}")
            for conv in _conversations() for rep in range(reps)]


# --------------------------------------------------------------------------
# Production configuration
# --------------------------------------------------------------------------

def _apply_configmap(monkeypatch) -> dict:
    """The renfield-env values of the production ConfigMap, applied to
    `settings` the way pydantic would read them from the environment.
    Returns what was applied (for the run header)."""
    import yaml

    from utils.config import settings

    path = Path(os.environ.get("RENFIELD_CONV_BENCH_CONFIGMAP", ROOT / "k8s" / "configmap.yaml"))
    data = next(d for d in yaml.safe_load_all(path.read_text(encoding="utf-8"))
                if d and d.get("metadata", {}).get("name") == "renfield-env")["data"]
    ollama = os.environ.get("RENFIELD_CONV_BENCH_OLLAMA", "")
    applied = {}
    for key, value in data.items():
        if key.startswith(("AUTH_", "DATABASE", "REDIS", "POSTGRES")):
            continue
        if key.endswith("_URL") and key not in _LLM_URL_KEYS:
            continue
        if key.endswith(_INFRA_SUFFIXES):
            continue
        value = str(value)
        if ollama:
            value = value.replace("http://ollama:11434", ollama.rstrip("/"))
        monkeypatch.setenv(key, value)
        applied[key] = value
    # Overrides for an ablation run (`measure-conversation.py run --set K=V`).
    for pair in filter(None, os.environ.get("RENFIELD_CONV_BENCH_SET", "").split(";")):
        key, _, value = pair.partition("=")
        monkeypatch.setenv(key.strip(), value)
        applied[key.strip()] = value
    fresh = type(settings)()
    for key in applied:
        field = key.lower()
        if field in type(settings).model_fields:
            monkeypatch.setattr(settings, field, getattr(fresh, field))
    return applied


# --------------------------------------------------------------------------
# Recording one turn
# --------------------------------------------------------------------------

class TurnRecorder:
    """What one turn did, filled from wrappers around the real code."""

    def __init__(self):
        self.scripts: list[dict] = []
        self.sink_id = None
        self.reset()

    def reset(self):
        self.role = None
        self.route_layer = None
        self.route_confidence = None
        self.offered = None
        self.preselect_called = False
        self.calls: list[dict] = []
        self.llm: list[dict] = []
        self.budget: list[str] = []
        self.log: list[str] = []
        self.extraction = None


# Which part of the turn an LLM call belongs to. Set by the wrappers below and
# copied into every task they start (asyncio.wait_for runs the call in a task
# of its own, so the call stack alone does not reach the caller).
_PHASE: contextvars.ContextVar[str | None] = contextvars.ContextVar("bench_phase", default=None)
_LOGGED_MODULES = ("agent_router", "semantic_router", "agent_service", "chat_handler")


def _caller() -> str:
    phase = _PHASE.get()
    if phase:
        return phase
    frame = sys._getframe(2)
    while frame is not None:
        name = frame.f_code.co_filename
        if ("/services/" in name or "/api/" in name) and "llm_client" not in name:
            module = Path(name).stem
            return f"{module}.{frame.f_code.co_name}"
        frame = frame.f_back
    return "other"


def _instrument(monkeypatch, rec: TurnRecorder) -> None:
    import ollama
    from _conversation_bench import UNSCRIPTED_MCP, find_script, scripted_answer
    from loguru import logger
    from openai.resources.chat.completions import AsyncCompletions

    import api.websocket.chat_handler as ch
    import services.action_executor as ae
    import services.agent_router as ar
    import services.agent_service as asvc


    def _messages_chars(messages) -> int:
        return sum(len(str(m.get("content") or "")) for m in messages or [])

    real_create = AsyncCompletions.create

    async def create(self, *args, **kwargs):
        caller = _caller()
        started = time.monotonic()
        response = await real_create(self, *args, **kwargs)
        usage = getattr(response, "usage", None)
        rec.llm.append({
            # `model` is the name REQUESTED; llama-server answers every name
            # with the one model it serves (qwen3.6 here, 2026-12-23), so a
            # role's `model: qwen3:8b` reaches qwen3.6 on this path. `via`
            # says which server answered.
            "caller": caller, "model": kwargs.get("model"), "via": "openai",
            "prompt_chars": _messages_chars(kwargs.get("messages")),
            "prompt_tokens": getattr(usage, "prompt_tokens", None),
            "completion_tokens": getattr(usage, "completion_tokens", None),
            "seconds": round(time.monotonic() - started, 2),
            "messages": kwargs.get("messages"),
        })
        return response

    monkeypatch.setattr(AsyncCompletions, "create", create)

    real_ollama_chat = ollama.AsyncClient.chat

    async def ollama_chat(self, *args, **kwargs):
        caller = _caller()
        started = time.monotonic()
        response = await real_ollama_chat(self, *args, **kwargs)
        rec.llm.append({
            "caller": caller, "model": kwargs.get("model"), "via": "ollama",
            "prompt_chars": _messages_chars(kwargs.get("messages")),
            "prompt_tokens": getattr(response, "prompt_eval_count", None),
            "completion_tokens": getattr(response, "eval_count", None),
            "seconds": round(time.monotonic() - started, 2),
            "messages": kwargs.get("messages"),
        })
        return response

    monkeypatch.setattr(ollama.AsyncClient, "chat", ollama_chat)

    real_classify = ar.AgentRouter.classify_with_context

    async def classify_with_context(self, *args, **kwargs):
        token = _PHASE.set("router")
        try:
            role = await real_classify(self, *args, **kwargs)
        finally:
            _PHASE.reset(token)
        rec.role = getattr(role, "name", None)
        rec.route_layer = getattr(role, "route_layer", None)
        rec.route_confidence = getattr(role, "route_confidence", None)
        return role

    monkeypatch.setattr(ar.AgentRouter, "classify_with_context", classify_with_context)

    # The single loop settles the role here; the classifier above runs only
    # where a measurement switches the old router back on.
    real_role_for_turn = ar.AgentRouter.role_for_turn

    async def role_for_turn(self, *args, **kwargs):
        token = _PHASE.set("router")
        try:
            role, chosen = await real_role_for_turn(self, *args, **kwargs)
        finally:
            _PHASE.reset(token)
        rec.role = getattr(role, "name", None)
        rec.route_layer = getattr(role, "route_layer", None)
        rec.route_confidence = getattr(role, "route_confidence", None)
        return role, chosen

    monkeypatch.setattr(ar.AgentRouter, "role_for_turn", role_for_turn)

    real_run = asvc.AgentService.run

    async def run(self, *args, **kwargs):
        token = _PHASE.set("agent")
        try:
            async for step in real_run(self, *args, **kwargs):
                yield step
        finally:
            try:
                _PHASE.reset(token)
            except ValueError:  # finalized in another context
                pass

    monkeypatch.setattr(asvc.AgentService, "run", run)

    import services.followup_service as fus

    real_followups = fus.generate_followups

    async def generate_followups(*args, **kwargs):
        token = _PHASE.set("followups")
        try:
            return await real_followups(*args, **kwargs)
        finally:
            _PHASE.reset(token)

    monkeypatch.setattr(fus, "generate_followups", generate_followups)

    real_preselect = asvc.AgentService._preselect_tools

    async def preselect(self, *args, **kwargs):
        token = _PHASE.set("preselect")
        try:
            tools = await real_preselect(self, *args, **kwargs)
        finally:
            _PHASE.reset(token)
        rec.preselect_called = True
        # An EMPTY offer is an offer (no tool); only None means "all".
        rec.offered = sorted(tools) if tools is not None else None
        return tools

    monkeypatch.setattr(asvc.AgentService, "_preselect_tools", preselect)

    real_execute = ae.ActionExecutor.execute

    async def execute(self, intent_data, user_permissions=None, user_id=None, progress_sink=None):
        tool = intent_data.get("intent") or ""
        params = intent_data.get("parameters") or {}
        entry = find_script(rec.scripts, tool, params)
        call = {"tool": tool, "parameters": params, "scripted": entry is not None}
        if entry is not None:
            result = scripted_answer(entry, tool)
        elif tool.startswith("mcp."):
            result = dict(UNSCRIPTED_MCP)
        else:
            result = await real_execute(self, intent_data, user_permissions=user_permissions,
                                        user_id=user_id, progress_sink=progress_sink)
        call["success"] = bool(result.get("success"))
        rec.calls.append(call)
        return result

    monkeypatch.setattr(ae.ActionExecutor, "execute", execute)

    real_spawn = ch.spawn_memory_extraction

    def spawn(**kwargs):
        token = _PHASE.set("memory_extraction")
        try:
            handle = real_spawn(**kwargs)
        finally:
            _PHASE.reset(token)
        rec.extraction = handle
        return handle

    monkeypatch.setattr(ch, "spawn_memory_extraction", spawn)

    def _sink(message):
        record = message.record
        text = record["message"]
        if text.startswith("Budget pass"):
            rec.budget.append(text[:80])
        if len(rec.log) < 60:
            rec.log.append(f"{record['level'].name[0]} {record['name'].rsplit('.', 1)[-1]}: {text[:200]}")

    rec.sink_id = logger.add(_sink, level="INFO",
                             filter=lambda r: r["name"].rsplit(".", 1)[-1] in _LOGGED_MODULES)


# --------------------------------------------------------------------------
# The app under test
# --------------------------------------------------------------------------

@pytest.fixture
async def bench_user(db_session):
    from models.permissions import Permission
    from tests.backend.dbrows import ensure_user

    user = await ensure_user(db_session, BENCH_USER_ID, username="bench",
                             role_name="bench-admin", permissions=[p.value for p in Permission])
    if os.environ.get("RENFIELD_CONV_BENCH_MODE") == "satellite":
        # The voice of the bench user is recognised; the room thread belongs to
        # the device account of the ConfigMap, as in production.
        from tests.backend.dbrows import ensure_speaker
        from utils.config import settings

        user.speaker_id = (await ensure_speaker(db_session, BENCH_SPEAKER_ID, BENCH_SPEAKER)).id
        # A second person of the household, for a turn spoken by somebody else.
        second = await ensure_user(db_session, BENCH_SECOND_USER_ID, username="bench-2",
                                   role_name="bench-admin")
        second.speaker_id = (await ensure_speaker(
            db_session, BENCH_SECOND_SPEAKER_ID, BENCH_SECOND_SPEAKER)).id
        # An unrecognised voice acts as the device account, with the rights of
        # the shipped guest role.
        from models.permissions import DEFAULT_ROLES

        guest = next(r for r in DEFAULT_ROLES if r["name"] == "Gast")
        device = await ensure_user(db_session, BENCH_DEVICE_ID,
                                   username=settings.satellite_device_account or "bench-device",
                                   role_name="bench-device", permissions=list(guest["permissions"]))
        device.is_device_account = True
    await db_session.commit()


@pytest.fixture
def bench(monkeypatch, bench_user, own_session_to_test_db):
    from _llm_bench import standin_manager
    from fastapi import FastAPI
    from loguru import logger
    from starlette.testclient import TestClient

    import api.websocket.chat_handler as ch
    import services.daypart_service as daypart
    from utils import hooks, llm_client
    from utils.config import settings

    applied = _apply_configmap(monkeypatch)
    monkeypatch.setattr(settings, "agent_roles_path", str(ROOT / "config" / "agent_roles.yaml"))
    llm_client.clear_client_cache()

    async def _auth(_ws, _token=None):
        return {"authenticated": True, "user_id": BENCH_USER_ID, "auth_method": "jwt"}

    class _AllowAll:
        def check(self, _ip, **_kwargs):
            return True, ""

    monkeypatch.setattr(ch, "authenticate_websocket", _auth)
    monkeypatch.setattr(ch, "get_rate_limiter", lambda: _AllowAll())

    now = {"value": datetime.fromisoformat(DEFAULT_NOW)}
    real_now_local = daypart._now_local
    monkeypatch.setattr(daypart, "_now_local", lambda _now=None: real_now_local(_now or now["value"]))

    rec = TurnRecorder()
    _instrument(monkeypatch, rec)

    saved_hooks = {k: list(v) for k, v in hooks._hooks.items()}
    hooks._hooks.clear()
    from ha_glue.bootstrap import register as ha_glue_register

    ha_glue_register()

    # Plugins the instance loads in production (`PLUGIN_MODULES`), so the
    # router offers the same roles and the agent the same tools. Each entry is
    # `<source dir>=<spec>`; the dir goes on sys.path. Their tools are answered
    # by the case scripts like any other; an unscripted one hits the empty test
    # schema, which has no plugin tables.
    from utils import plugin_registry

    plugin_entries = [e for e in os.environ.get("RENFIELD_CONV_BENCH_PLUGINS", "").split(";") if e]
    for entry in plugin_entries:
        source, _, spec = entry.partition("=")
        if source not in sys.path:
            monkeypatch.syspath_prepend(source)
        asyncio.run(plugin_registry.load_plugin_spec(spec))
        applied[f"plugin:{spec}"] = source

    # What a plugin's `retrieve_context` hook would know (case field
    # `context`: [{"when": <regex on the message>, "line": <text>}]).
    scripted_context = {"entries": []}

    async def _scripted_context(query="", **_kw):
        import re as _re

        lines = [e["line"] for e in scripted_context["entries"] if _re.search(e["when"], query or "")]
        return "\n".join(lines) or None

    hooks.register_hook("retrieve_context", _scripted_context)

    manager = standin_manager()

    @asynccontextmanager
    async def lifespan(app):
        from api.lifecycle import _init_agent_router
        from services.ollama_service import OllamaService

        app.state.ollama = OllamaService()
        app.state.mcp_manager = manager
        await _init_agent_router(app)
        # As production after its plugins load: a role whose `requires_tools`
        # are not registered is not offered (without this the bench offered
        # `rental` with none of its tools).
        from api.lifecycle import _restrict_roles_to_registered_tools

        await _restrict_roles_to_registered_tools(app)
        yield

    app = FastAPI(lifespan=lifespan)
    app.include_router(ch.router)
    # Corrections a case stores before its first turn go through the route
    # the chat UI posts to, so they are stored exactly as a user's are.
    from types import SimpleNamespace

    from api.routes import feedback
    from services.auth_service import get_current_user

    app.include_router(feedback.router, prefix="/api/feedback")
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=BENCH_USER_ID)
    satellite = None
    if os.environ.get("RENFIELD_CONV_BENCH_MODE") == "satellite":
        satellite = _satellite_edges(monkeypatch, rec)
        app.add_api_websocket_route("/ws/satellite", satellite["handler"].satellite_websocket)
    try:
        with TestClient(app) as client:
            router = app.state.agent_router
            semantic = getattr(router, "_semantic_router", None)
            roles = {"offered": sorted(getattr(router, "roles", {}) or {}),
                     "semantic_roles_embedded": len(getattr(semantic, "_role_embeddings", {}) or {})}
            yield {"client": client, "rec": rec, "now": now, "config": applied, "roles": roles,
                   "satellite": satellite, "context": scripted_context}
    finally:
        logger.remove(rec.sink_id)
        hooks._hooks.clear()
        hooks._hooks.update(saved_hooks)
        if plugin_entries:
            plugin_registry.clear_registry()
        llm_client.clear_client_cache()


# --------------------------------------------------------------------------
# The satellite transport (`--mode satellite`, #1726 step 0)
# --------------------------------------------------------------------------

def _satellite_edges(monkeypatch, rec) -> dict:
    """The real `satellite_websocket` with only its edges replaced: the
    transcript is the turn's text spoken by the bench user's recognised voice,
    TTS records the answer text instead of synthesising it. Everything between
    -- intent ranking, execution, answer wording, room history, identity --
    runs as on a real satellite. Background memory extraction is off: it does
    not shape the turn and would compete for model slots."""
    from unittest.mock import AsyncMock, MagicMock

    from ha_glue.api.websocket import satellite_handler as handler
    from ha_glue.services import satellite_manager as manager_mod
    from ha_glue.utils.config import ha_glue_settings
    from utils.config import settings

    monkeypatch.setattr(settings, "satellite_enrollment_enabled", False)
    monkeypatch.setattr(ha_glue_settings, "rooms_auto_create_from_satellite", False)
    mgr = manager_mod.SatelliteManager()
    monkeypatch.setattr(manager_mod, "get_satellite_manager", lambda: mgr)
    allow = MagicMock()
    allow.can_connect.return_value = (True, "")
    allow.check.return_value = (True, "")
    monkeypatch.setattr(handler, "get_connection_limiter", lambda: allow)
    monkeypatch.setattr(handler, "get_rate_limiter", lambda: allow)
    monkeypatch.setattr(handler, "authenticate_websocket", AsyncMock(return_value={"sub": "bench"}))
    wakeword = MagicMock()
    wakeword.get_config = AsyncMock(return_value=MagicMock(to_satellite_config=lambda: {}))
    monkeypatch.setattr(handler, "get_wakeword_config_manager", lambda: wakeword)
    monkeypatch.setattr(handler, "_spawn_satellite_extraction", lambda **_kw: None)
    builder = MagicMock()
    builder.build = AsyncMock(return_value="")
    monkeypatch.setattr("services.whisper_prompt_builder.get_whisper_prompt_builder", lambda: builder)
    monkeypatch.setattr("services.whisper_prompt_builder.resolve_first_speaker_from_room",
                        AsyncMock(return_value=None))

    spoken: dict = {"text": None, "answers": [], "speaker": RECOGNISED}

    async def _transcribe(*_a, **_kw):
        return {"text": spoken["text"], "speaker_alias": None, **recognition(spoken["speaker"])}

    whisper = MagicMock()
    whisper.load_model = lambda: None
    whisper.transcribe_bytes_with_speaker = AsyncMock(side_effect=_transcribe)
    monkeypatch.setattr(handler, "get_whisper_service", lambda: whisper)

    async def _synthesize(text, **_kw):
        spoken["answers"].append(text)
        return b""

    piper = MagicMock()
    piper.synthesize_to_bytes = AsyncMock(side_effect=_synthesize)
    monkeypatch.setattr("services.piper_service.get_piper_service", lambda: piper)
    return {"handler": handler, "spoken": spoken}


def recognition(speaker: dict | None) -> dict:
    """What speaker recognition reports for a turn's ``speaker`` entry:
    ``None`` is a voice nobody was recognised in; ``{"confidence": c}`` the
    bench user at that confidence; ``{"name": "second"}`` the household's
    second person."""
    if speaker is None:
        return {"speaker_name": None, "speaker_confidence": 0.0}
    name = BENCH_SECOND_SPEAKER if speaker.get("name") == "second" else BENCH_SPEAKER
    return {"speaker_name": name, "speaker_confidence": float(speaker.get("confidence", 0.9))}


def _run_satellite_turn(ws, text: str, n: int, spoken: dict) -> dict:
    """One spoken turn: wake word, a second of audio, end of speech; the turn
    is over when the satellite is sent back to idle after processing."""
    import base64

    spoken["text"], spoken["answers"] = text, []
    sid = f"bench-turn-{n}"
    pcm = base64.b64encode(b"\0" * 32000).decode("ascii")
    ws.send_json({"type": "wakeword_detected", "keyword": "hey_renfield", "confidence": 0.9,
                  "session_id": sid})
    ws.send_json({"type": "audio", "session_id": sid, "chunk": pcm, "sequence": 1})
    ws.send_json({"type": "audio_end", "session_id": sid, "reason": "silence"})
    frames: list[str] = []
    processing = False
    deadline = _turn_deadline()
    while True:
        frame = _receive_json(ws, deadline)
        kind = frame.get("type")
        frames.append(f"{kind}:{frame.get('state')}" if kind == "state" else kind)
        if kind == "state" and frame.get("state") == "processing":
            processing = True
        elif kind == "state" and frame.get("state") == "idle" and processing:
            break
    answer = " ".join(a for a in spoken["answers"] if a)
    return {"answer": answer, "error": None if answer else "no spoken answer",
            "frames": frames, "sources": 0}


# --------------------------------------------------------------------------
# One conversation
# --------------------------------------------------------------------------

class TurnTimeout(Exception):
    """The app sent nothing that ends the turn within the turn timeout."""


def _turn_deadline() -> float:
    return time.monotonic() + float(os.environ.get("RENFIELD_CONV_BENCH_TURN_TIMEOUT", "300"))


async def _receive_within(ws, seconds: float):
    import anyio
    with anyio.fail_after(seconds):
        return await ws._send_rx.receive()


def _receive_json(ws, deadline: float):
    """ws.receive_json() with a deadline (starlette's own call waits forever)."""
    try:
        message = ws.portal.call(_receive_within, ws, max(deadline - time.monotonic(), 0.01))
    except TimeoutError as exc:
        raise TurnTimeout from exc
    ws._raise_on_close(message)
    return json.loads(message["text"])


_LIBRARY_ROOTS = tuple({sys.base_prefix, sys.prefix} | {p for p in sys.path if "site-packages" in p})


def _own_frame(filename: str) -> bool:
    return not filename.startswith(_LIBRARY_ROOTS) and "site-packages" not in filename


def _await_chain(task) -> list[tuple[str, int, str]]:
    """The frames a task awaits through, outermost first. Task.get_stack()
    returns only ONE frame for a suspended coroutine, so walk cr_await."""
    frames = []
    obj = task.get_coro()
    while obj is not None:
        frame = getattr(obj, "cr_frame", None) or getattr(obj, "gi_frame", None) or getattr(obj, "ag_frame", None)
        if frame is not None:
            frames.append((frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name))
        obj = (getattr(obj, "cr_await", None) or getattr(obj, "gi_yieldfrom", None)
               or getattr(obj, "ag_await", None))
    return frames


async def _task_stacks() -> list[str]:
    """Where every task of the app's event loop stands: the tasks that await
    through our own code (library-only tasks, the loop's plumbing, are left out)."""
    stacks = []
    for task in asyncio.all_tasks():
        if task is asyncio.current_task():
            continue
        chain = _await_chain(task)
        if not any(_own_frame(f) for f, _, _ in chain):
            continue
        stacks.append(f"{task.get_name()}\n" + "\n".join(f"  {f}:{n} {fn}" for f, n, fn in chain))
    return stacks


def hang_stacks(ws) -> list[str]:
    try:
        return ws.portal.call(_task_stacks)
    except Exception as exc:  # the dump must never hide the timeout itself
        return [f"stack dump failed: {exc!r}"]


def _run_turn(ws, text: str, session_id: str, use_rag: bool = False) -> dict:
    # `use_rag`: the knowledge-base switch of the chat input (a turn's
    # `"use_rag": true` in the case file).
    frame = {"type": "text", "content": text, "session_id": session_id}
    if use_rag:
        frame["use_rag"] = True
    ws.send_json(frame)
    deadline = _turn_deadline()
    answer: list[str] = []
    frames: list[str] = []
    error = None
    done: dict = {}
    while True:
        frame = _receive_json(ws, deadline)
        kind = frame.get("type")
        frames.append(kind)
        if kind == "stream":
            answer.append(frame.get("content") or "")
        elif kind == "error":
            error = frame.get("message") or frame.get("content") or "error frame"
            break
        elif kind == "done":
            done = frame
            break
    return {"answer": "".join(answer), "error": error, "frames": frames,
            "sources": len(done.get("sources") or [])}


def _wait_for_extraction(rec: TurnRecorder, limit: float = 180.0) -> float | None:
    handle = rec.extraction
    task = getattr(handle, "task", None)
    if task is None:
        return None
    started = time.monotonic()
    while not task.done() and time.monotonic() - started < limit:
        time.sleep(0.2)
    return round(time.monotonic() - started, 2)


@pytest.mark.parametrize(("conversation", "rep"), _params())
def test_conversation(bench, conversation, rep):
    from _conversation_bench import agent_ran, judge_turn, not_run_line

    client, rec = bench["client"], bench["rec"]
    bench["now"]["value"] = datetime.fromisoformat(conversation.get("now", DEFAULT_NOW))
    bench["context"]["entries"] = conversation.get("context", [])
    mode = os.environ.get("RENFIELD_CONV_BENCH_MODE", "socket")
    wait = os.environ.get("RENFIELD_CONV_BENCH_EXTRACT", "wait") == "wait"
    keep_prompts = os.environ.get("RENFIELD_CONV_BENCH_PROMPTS") == "1"
    out = os.environ.get("RENFIELD_CONV_BENCH_OUT")
    session_id = f"bench-{conversation['id']}-{rep}"

    satellite = bench.get("satellite")
    if mode == "satellite":
        # One satellite connection per conversation: the room thread lives in
        # it, like a real device between two wake words.
        ws_cm = client.websocket_connect("/ws/satellite")
        ws = ws_cm.__enter__()
        ws.send_json({"type": "register", "satellite_id": f"{BENCH_SATELLITE}-{conversation['id']}-{rep}",
                      "room": "Wohnzimmer", "capabilities": {}})
    else:
        ws_cm = client.websocket_connect("/ws") if mode == "socket" else None
        ws = ws_cm.__enter__() if ws_cm else None
    lines = []
    try:
        for correction in conversation.get("corrections", []):
            stored = client.post("/api/feedback/correction", json={
                "message_text": correction["message"],
                "feedback_type": correction.get("type", "intent"),
                "original_value": correction["original"],
                "corrected_value": correction["corrected"],
            })
            assert stored.status_code == 200, stored.text
        session_no = 0
        for index, turn in enumerate(conversation["turns"]):
            if turn.get("new_session"):
                # A new conversation of the same user: only memory carries over.
                session_no += 1
                session_id = f"bench-{conversation['id']}-{rep}-s{session_no}"
                if ws_cm and mode == "satellite":
                    ws_cm.__exit__(None, None, None)
                    ws_cm = client.websocket_connect("/ws/satellite")
                    ws = ws_cm.__enter__()
                    ws.send_json({"type": "register",
                                  "satellite_id": f"{BENCH_SATELLITE}-{conversation['id']}-{rep}-s{session_no}",
                                  "room": "Wohnzimmer", "capabilities": {}})
                elif ws_cm:
                    ws_cm.__exit__(None, None, None)
                    ws_cm = client.websocket_connect("/ws")
                    ws = ws_cm.__enter__()
            rec.reset()
            rec.scripts = list(turn.get("tools", [])) + list(conversation.get("tools", []))
            started = time.monotonic()
            stacks = None
            try:
                if mode == "satellite":
                    satellite["spoken"]["speaker"] = turn.get(
                        "speaker", conversation.get("speaker", RECOGNISED))
                    result = _run_satellite_turn(ws, turn["user"], index, satellite["spoken"])
                elif mode == "reconnect":
                    with client.websocket_connect("/ws") as fresh:
                        result = _run_turn(fresh, turn["user"], session_id, bool(turn.get("use_rag")))
                else:
                    result = _run_turn(ws, turn["user"], session_id, bool(turn.get("use_rag")))
            except TurnTimeout:
                stacks = hang_stacks(ws)
                result = {"answer": "", "error": "turn timeout", "frames": [], "sources": 0}
            seconds = round(time.monotonic() - started, 2)
            waited = _wait_for_extraction(rec) if wait and stacks is None else None
            observed = {
                "role": rec.role,
                "offered_tools": rec.offered,
                "calls": rec.calls,
                "answer": result["answer"],
                "seconds": seconds,
                "error": result["error"],
            }
            observed["agent_ran"] = agent_ran({"calls": rec.calls, "log": rec.log})
            verdict = judge_turn(turn.get("expect", {}), observed)
            agent_prompts = [c for c in rec.llm if c["caller"] == "agent"]
            llm = [{k: v for k, v in c.items() if k != "messages"} for c in rec.llm]
            line = {
                "conversation": conversation["id"], "rep": rep, "turn": index,
                "area": conversation.get("area"),
                "capabilities": sorted(set(conversation.get("capabilities", []))
                                       | set(turn.get("capabilities", []))),
                "holdout": bool(conversation.get("holdout")),
                "user": turn["user"], **observed,
                "preselect_called": rec.preselect_called,
                "route_layer": rec.route_layer, "route_confidence": rec.route_confidence,
                "frames": result["frames"], "sources": result["sources"],
                "budget_passes": rec.budget, "llm": llm, "log": rec.log,
                "router_roles": bench["roles"] if index == 0 else None,
                "max_prompt_tokens": max((c.get("prompt_tokens") or 0 for c in rec.llm), default=0),
                "extraction_wait": waited,
                "hang_stacks": stacks,
                "verdict": verdict,
                "prompts": [c["messages"] for c in rec.llm] if keep_prompts else
                           ([agent_prompts[-1]["messages"]] if agent_prompts else []),
            }
            lines.append(line)
            if out:
                with open(out, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
            if stacks is not None:
                # The connection still waits on the hung turn: the rest of
                # this conversation would measure that, not itself. Each turn
                # that did not run is written as failed -- left out, a
                # comparison would drop it from both sides and a change that
                # hangs turn N would look like it lost nothing after N.
                for later, skipped in enumerate(conversation["turns"][index + 1:], start=index + 1):
                    line = not_run_line(conversation, rep, later, skipped["user"])
                    lines.append(line)
                    if out:
                        with open(out, "a", encoding="utf-8") as fh:
                            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
                break
    finally:
        if ws_cm:
            # Cancels the app's scope of this connection, a hung turn included.
            ws_cm.__exit__(None, None, None)
    # A measurement records misses; it fails only when the turn never finished.
    unfinished = [line["turn"] for line in lines if line["verdict"]["failure"] == "infrastructure"]
    assert not unfinished, f"turns that never finished: {unfinished}"
