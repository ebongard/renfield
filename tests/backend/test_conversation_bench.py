"""Conversation bench driver -- a measurement, not a test.

Skipped unless `RENFIELD_CONV_BENCH_CASES` names a case file; start it with
`bin/measure-conversation.py`, which sets the variables below and runs this
module through `bin/run-backend-tests.sh` on a database of its own.

Every conversation runs turn by turn through the REAL chat WebSocket route
(`api/websocket/chat_handler.py`) on real Postgres, with the real router,
semantic router, tool preselection, agent loop, memory retrieval and memory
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
                               turn: history comes from the database)
  RENFIELD_CONV_BENCH_EXTRACT  wait (default: the next turn starts after the
                               memory extraction of the last one finished) |
                               nowait
  RENFIELD_CONV_BENCH_OLLAMA   URL that stands in for the in-cluster
                               `http://ollama:11434` (router, embeddings)
  RENFIELD_CONV_BENCH_CONFIGMAP  ConfigMap whose renfield-env values apply
                               (default k8s/configmap.yaml)
  RENFIELD_CONV_BENCH_PROMPTS  1: keep every LLM prompt of a turn, not only
                               the last agent prompt
"""
from __future__ import annotations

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
            "caller": caller, "model": kwargs.get("model"),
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
            "caller": caller, "model": kwargs.get("model"),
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
        rec.offered = sorted(tools) if tools else None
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

    await ensure_user(db_session, BENCH_USER_ID, username="bench",
                      role_name="bench-admin", permissions=[p.value for p in Permission])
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

    manager = standin_manager()

    @asynccontextmanager
    async def lifespan(app):
        from api.lifecycle import _init_agent_router
        from services.ollama_service import OllamaService

        app.state.ollama = OllamaService()
        app.state.mcp_manager = manager
        await _init_agent_router(app)
        yield

    app = FastAPI(lifespan=lifespan)
    app.include_router(ch.router)
    try:
        with TestClient(app) as client:
            router = app.state.agent_router
            semantic = getattr(router, "_semantic_router", None)
            roles = {"offered": sorted(getattr(router, "roles", {}) or {}),
                     "semantic_roles_embedded": len(getattr(semantic, "_role_embeddings", {}) or {})}
            yield {"client": client, "rec": rec, "now": now, "config": applied, "roles": roles}
    finally:
        logger.remove(rec.sink_id)
        hooks._hooks.clear()
        hooks._hooks.update(saved_hooks)
        llm_client.clear_client_cache()


# --------------------------------------------------------------------------
# One conversation
# --------------------------------------------------------------------------

def _run_turn(ws, text: str, session_id: str) -> dict:
    ws.send_json({"type": "text", "content": text, "session_id": session_id})
    answer: list[str] = []
    frames: list[str] = []
    error = None
    done: dict = {}
    while True:
        frame = ws.receive_json()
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
    from _conversation_bench import agent_ran, judge_turn

    client, rec = bench["client"], bench["rec"]
    bench["now"]["value"] = datetime.fromisoformat(conversation.get("now", DEFAULT_NOW))
    mode = os.environ.get("RENFIELD_CONV_BENCH_MODE", "socket")
    wait = os.environ.get("RENFIELD_CONV_BENCH_EXTRACT", "wait") == "wait"
    keep_prompts = os.environ.get("RENFIELD_CONV_BENCH_PROMPTS") == "1"
    out = os.environ.get("RENFIELD_CONV_BENCH_OUT")
    session_id = f"bench-{conversation['id']}-{rep}"

    ws_cm = client.websocket_connect("/ws") if mode == "socket" else None
    ws = ws_cm.__enter__() if ws_cm else None
    lines = []
    try:
        session_no = 0
        for index, turn in enumerate(conversation["turns"]):
            if turn.get("new_session"):
                # A new conversation of the same user: only memory carries over.
                session_no += 1
                session_id = f"bench-{conversation['id']}-{rep}-s{session_no}"
                if ws_cm:
                    ws_cm.__exit__(None, None, None)
                    ws_cm = client.websocket_connect("/ws")
                    ws = ws_cm.__enter__()
            rec.reset()
            rec.scripts = list(turn.get("tools", [])) + list(conversation.get("tools", []))
            started = time.monotonic()
            if mode == "reconnect":
                with client.websocket_connect("/ws") as fresh:
                    result = _run_turn(fresh, turn["user"], session_id)
            else:
                result = _run_turn(ws, turn["user"], session_id)
            seconds = round(time.monotonic() - started, 2)
            waited = _wait_for_extraction(rec) if wait else None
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
                "verdict": verdict,
                "prompts": [c["messages"] for c in rec.llm] if keep_prompts else
                           ([agent_prompts[-1]["messages"]] if agent_prompts else []),
            }
            lines.append(line)
            if out:
                with open(out, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
    finally:
        if ws_cm:
            ws_cm.__exit__(None, None, None)
    # A measurement records misses; it fails only when the turn never finished.
    unfinished = [line["turn"] for line in lines if line["verdict"]["failure"] == "infrastructure"]
    assert not unfinished, f"turns that never finished: {unfinished}"
