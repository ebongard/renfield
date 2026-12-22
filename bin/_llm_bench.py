"""Shared plumbing of the model benches `measure-agent-step.py` and
`measure-intent.py`: the recording client, the endpoint pinning and the
stand-in MCP manager.

Not a bench of its own. Import it from a script in `bin/` that runs with the
backend on `PYTHONPATH` (see the docstrings there).
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from _llm_quality_bench import DEAD_URL, repetition_note  # noqa: F401  (re-exported to the benches)

ROOT = Path(__file__).resolve().parent.parent
ERROR = "ERROR"
TOOLS_FIXTURE = ROOT / "bin" / "agent-step-tools.json"
MCP_CONFIG = ROOT / "config" / "mcp_servers.yaml"


class OneCallOnly(RuntimeError):
    """A second LLM call inside one job, refused by the recorder."""


class Recorder:
    """Stands between the code under test and its LLM client.

    Keeps every request exactly as it was sent and the raw text that came
    back. With no client it answers with `dry_answer` itself -- the dry run.

    `max_calls=1` lets only the first call of a job through: the agent loop
    answers an empty or unusable reply with a retry (other prompt, other
    temperature) or a summary call, and either would be a second measurement
    hiding behind the first. A refused call is counted in `refused`.
    """

    def __init__(self, dry_answer: str, max_calls: int | None = None):
        self.client = None
        self.dry_answer = dry_answer
        self.max_calls = max_calls
        self.reset()

    def reset(self) -> None:
        self.calls: list[dict] = []
        self.refused = 0

    @property
    def answered(self) -> bool:
        """Did the FIRST call bring an answer back? A call that raised or
        timed out has none -- the job is an ERROR, never a hit or a miss."""
        return bool(self.calls) and "raw" in self.calls[0]

    @property
    def failed(self) -> bool:
        return any("error" in call for call in self.calls)

    async def chat(self, **kwargs):
        from utils.llm_client import response_was_truncated

        if self.max_calls is not None and len(self.calls) >= self.max_calls:
            self.refused += 1
            raise OneCallOnly("bench: one call per job")
        call: dict = {
            "model": kwargs.get("model"),
            "messages": kwargs.get("messages"),
            "options": kwargs.get("options"),
            "kwargs": {k: v for k, v in kwargs.items()
                       if k not in ("model", "messages", "options")},
        }
        self.calls.append(call)
        started = time.monotonic()
        try:
            if self.client is None:
                response = SimpleNamespace(message=SimpleNamespace(
                    content=self.dry_answer, thinking=None, tool_calls=None))
            else:
                response = await self.client.chat(**kwargs)
        except BaseException as e:  # a timeout arrives as CancelledError
            call["error"] = repr(e)
            call["latency_s"] = round(time.monotonic() - started, 3)
            raise
        call["latency_s"] = round(time.monotonic() - started, 3)
        call["raw"] = response.message.content or ""
        call["thinking"] = getattr(response.message, "thinking", None) or ""
        call["truncated"] = response_was_truncated(response)
        return response


def add_common_arguments(ap) -> None:
    ap.add_argument("--url", help="APPROVED endpoint serving the model (no default)")
    ap.add_argument("--model", help="model name (no default)")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--seed", type=int, default=20261205)
    ap.add_argument("--timeout", type=float, help="seconds per call")
    ap.add_argument("--think", choices=("auto", "off"), default="auto",
                    help="auto: thinking is switched off only where production "
                         "would (by model NAME, see is_thinking_model); off: "
                         "always send think=False")
    ap.add_argument("--only", help="regex on the case id; run only matching cases")
    ap.add_argument("--json-out", metavar="FILE",
                    help="write every job: prompt, raw answer, parsed result, checks, latency")
    ap.add_argument("--verbose", action="store_true", help="keep the backend's log output")
    ap.add_argument("--dry-run", action="store_true")


def quiet_backend_logs(verbose: bool) -> None:
    """The backend logs one line per step; a bench of a few hundred jobs
    drowns its own table in them."""
    if verbose:
        return
    import sys

    from loguru import logger

    logger.remove()
    logger.add(sys.stderr, level="ERROR")


def pin_endpoint(url: str | None, model: str | None, tiers: tuple[str, ...]) -> bool:
    """One endpoint, no way around it. Returns whether it is OpenAI-style.

    A URL containing `/v1` is used the way production uses llama-server
    (OpenAI-compatible adapter); anything else as an Ollama endpoint. Every
    fallback is switched off: a bench that silently measured the fallback
    model would be worse than none.
    """
    from utils import llm_client
    from utils.config import settings

    settings.ollama_fallback_url = ""
    settings.llm_openai_fallback_enabled = False
    openai_style = bool(url) and "/v1" in url
    settings.llm_openai_base_url = url if openai_style else None
    if openai_style:
        settings.llm_openai_model = model
        for tier in tiers:
            setattr(settings, f"llm_openai_for_{tier}", True)
    else:
        settings.ollama_url = url or "http://dry-run.invalid"
    settings.agent_ollama_url = url or "http://dry-run.invalid"
    # Tiers with an endpoint of their own, as in `_llm_quality_bench.pin_endpoint`:
    # neither bench measures them, none may reach the environment's model.
    settings.ollama_vision_url = DEAD_URL
    settings.ollama_embed_url = DEAD_URL
    settings.llm_openai_embed_base_url = None
    settings.agent_router_url = DEAD_URL
    if model:
        settings.ollama_model = model
        settings.agent_model = model
    llm_client.clear_client_cache()
    return openai_style


def forbid_database() -> None:
    """The prompt builders look up learned corrections, tool-health warnings
    and skills in the database (and embed the message for it). A bench must
    not read the development database nor call its embedding endpoint: the
    session factory is replaced by one that refuses, and the builders fall
    back to "nothing learned" on their own."""
    import services.database as database

    def _refuse(*_a, **_kw):
        raise RuntimeError("bench: no database")

    database.AsyncSessionLocal = _refuse


def force_think_off(*modules) -> None:
    for module in modules:
        module.get_classification_chat_kwargs = lambda _model: {"think": False}


def standin_manager(tools_path: Path = TOOLS_FIXTURE, config_path: Path = MCP_CONFIG):
    """A real MCPManager over the real `mcp_servers.yaml`, with no connection.

    Each server in the fixture counts as enabled and connected, and gets the
    tool list the fixture captured for it -- handed in through
    `_install_discovered_tools`, the one place a discovered list becomes live
    state. So `prompt_tools` and `tool_hints` come from the real config.
    """
    import yaml

    from services.mcp_client import MCPManager

    fixture = json.loads(Path(tools_path).read_text(encoding="utf-8"))["servers"]
    text = Path(config_path).read_text(encoding="utf-8")
    # `${VAR}` without a default must resolve for the entry to load at all.
    for var in set(re.findall(r"\$\{([A-Z0-9_]+)\}", text)):
        os.environ.setdefault(var, "http://standin.invalid")
    raw = yaml.safe_load(text)
    for entry in raw["servers"]:
        entry["enabled"] = entry["name"] in fixture
    manager = MCPManager()
    with tempfile.TemporaryDirectory() as tmp:
        patched = Path(tmp) / "mcp_servers.yaml"
        patched.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
        overlay = Path(tmp) / "mcp.d"
        overlay.mkdir()
        manager.load_config(str(patched), overlay_dir=str(overlay))
    missing = sorted(set(fixture) - set(manager._servers))
    if missing:
        raise SystemExit(f"servers in the tool fixture but not loaded from {config_path}: {missing}")
    for name, state in manager._servers.items():
        tools = [
            SimpleNamespace(name=t["name"], description=t["description"],
                            inputSchema=t["input_schema"])
            for t in fixture[name]["tools"]
        ]
        manager._install_discovered_tools(state, tools)
        state.connected = True
    return manager


def load_cases(paths: list[str], only: str | None) -> list[dict]:
    cases: list[dict] = []
    for path in paths:
        cases.extend(json.loads(Path(path).read_text(encoding="utf-8")))
    ids = [case["id"] for case in cases]
    doubled = sorted({i for i in ids if ids.count(i) > 1})
    if doubled:
        raise SystemExit(f"case ids used twice: {doubled}")
    if only:
        cases = [case for case in cases if re.search(only, case["id"])]
        if not cases:
            raise SystemExit(f"--only {only!r} matches no case")
    return cases


def loosely(value) -> str:
    """Lower case, umlauts folded, separators dropped -- "Küche", "Kueche"
    and "kuche" compare equal, and so do "living_room" and "living room"."""
    text = str(value).lower()
    for a, b in (("ä", "a"), ("ö", "o"), ("ü", "u"), ("ß", "ss"),
                 ("ae", "a"), ("oe", "o"), ("ue", "u")):
        text = text.replace(a, b)
    return re.sub(r"[\s_\-.]+", "", text)


def value_matches(expected, got) -> bool:
    """One expected parameter value against what the model sent.

    A list is "any of these". A string `re:<pattern>` is a regular expression
    searched in the value, case-insensitive. Everything else compares
    loosely; an expected scalar also matches a list that contains it
    (`domain: "light"` against `["light"]`) and a number written as a string.
    """
    if isinstance(expected, list):
        return any(value_matches(option, got) for option in expected)
    if got is None:
        return False
    if isinstance(got, list):
        return any(value_matches(expected, item) for item in got)
    if isinstance(expected, str) and expected.startswith("re:"):
        text = got if isinstance(got, str) else json.dumps(got, ensure_ascii=False)
        return re.search(expected[3:], text, re.I | re.S) is not None
    if isinstance(expected, bool) or isinstance(got, bool):
        return loosely(expected) == loosely(got)
    try:
        return float(expected) == float(got)
    except (TypeError, ValueError):
        pass
    if isinstance(got, dict):
        got = json.dumps(got, ensure_ascii=False)
    return loosely(expected) == loosely(got)


def _key_matches(key: str, want, got: dict) -> bool:
    """One expected key. `a|b` is satisfied by either parameter -- except for
    the two negative forms, which must hold for EVERY name: `null` (the
    parameter must be absent or empty) and `not:<pattern>` (absent, or a value
    the pattern does not find)."""
    names = key.split("|")
    if want is None:
        return all(got.get(name) in (None, "", []) for name in names)
    if isinstance(want, str) and want.startswith("not:"):
        return all(got.get(name) is None or not value_matches("re:" + want[4:], got.get(name))
                   for name in names)
    return any(value_matches(want, got.get(name)) for name in names)


def params_match(expected: dict | None, got: dict | None) -> tuple[bool, list[str]]:
    """Every expected key has to hold; extra keys the model sent are not
    judged. See `_key_matches` for `a|b`, `null` and `not:`. Returns (ok, the
    keys that failed)."""
    got = got if isinstance(got, dict) else {}
    failed = [key for key, want in (expected or {}).items() if not _key_matches(key, want, got)]
    return not failed, failed


def outside_json(raw: str) -> tuple[str, str]:
    """The text before and after the first JSON object of the reply."""
    start = raw.find("{")
    if start < 0:
        return raw.strip(), ""
    try:
        _obj, end = json.JSONDecoder(strict=False).raw_decode(raw, start)
    except json.JSONDecodeError:
        end = raw.rfind("}") + 1 or len(raw)
    return raw[:start].strip(), raw[end:].strip()


def format_checks(raw: str) -> dict:
    """no_think_leak: no <think> tag and no prose before the JSON (a bare code
    fence is not prose). no_extra_text: nothing at all outside the object."""
    if not raw.strip():
        # An empty reply has no leak and no extra text because it has no text:
        # not a pass, the checks do not apply.
        return {"no_think_leak": None, "no_extra_text": None}
    before, after = outside_json(raw)
    return {
        "no_think_leak": "<think" not in raw.lower() and "</think" not in raw.lower()
                         and not re.sub(r"^```(?:json)?", "", before).strip(),
        "no_extra_text": not before and not after,
    }


def saved_on_failure(path: str | None, header: dict, jobs: list[dict]):
    """`with saved_on_failure(...)` around a job loop: a run that dies still
    writes what it collected -- `_llm_quality_bench.saved_on_failure` with the
    file shape of this module."""
    from _llm_quality_bench import saved_on_failure as _saved

    return _saved(path, header, jobs, write=write_json_out)


def write_json_out(path: str | None, header: dict, jobs: list[dict]) -> None:
    if not path:
        return
    Path(path).write_text(
        json.dumps({"run": header, "jobs": jobs}, ensure_ascii=False, indent=1, default=str) + "\n",
        encoding="utf-8")
