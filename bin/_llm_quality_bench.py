"""Shared plumbing of `measure-rag-answer.py`, `measure-extraction.py` and the
bench mode (`--url` / `--model` / `--reps` / `--json-out`) of the `run_*_eval.py`
runners.

(`_llm_bench.py` next to it is the plumbing of `measure-agent-step.py` and
`measure-intent.py` -- a different recorder for a different job: it lets only
the first call of an agent step through. This one records every call of a job
and follows a stream.)

It holds only what is the same in all of its users:

* `pin_endpoint`   -- one endpoint, no way around it: every fallback off, every
                      tier and every model setting pointed at `--url`/`--model`.
* `Recorder`       -- stands between the backend code and its client. Keeps
                      the messages sent, the options, the RAW model text and the
                      latency, and knows whether an answer really came back.
* JSON helpers     -- `strict_json` (parsed without any repair), the think-leak
                      detector, the `--json-out` writer.

It contains NO prompt text and NO parser: both are imported from the backend
by the scripts ("nothing is reconstructed").

Import it lazily (inside `main`), never at module level of a runner: the unit
tests under `tests/eval/` import the runners for their pure scoring functions
and must not need the backend for that.
"""
from __future__ import annotations

import asyncio
import copy
import json
import random
import re
import statistics
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ERROR = "ERROR"
DEFAULT_SEED = 20261205
DEFAULT_TIMEOUT = 300.0

# An address nothing listens on. Every setting the bench does not point at
# `--url` is pointed here, so a code path that resolves "its own" client can
# only fail loudly -- never reach the production model the container's
# environment names.
DEAD_URL = "http://bench-not-configured.invalid"

# Every setting a backend LLM call site reads its model NAME from. llama-server
# ignores the name, but `get_classification_chat_kwargs(name)` decides from it
# whether thinking is switched off -- so the name is part of what is measured.
MODEL_SETTINGS = (
    "ollama_model",
    "ollama_chat_model",
    "ollama_rag_model",
    "agent_model",
    "kg_extraction_model",
    "memory_extraction_model",
    "schicht_a_extraction_model",
    "paperless_extraction_model",
)
OPENAI_TIERS = ("agent", "chat", "rag", "kg", "memory")

# Reasoning / chat-template residue that must never reach an answer.
THINK_LEAK_RE = re.compile(
    r"</?think(?:ing)?>|<\|im_(?:start|end)\|>|<\|channel\|>|<\|message\|>"
    r"|<\|(?:start|end)_of_(?:turn|text)\|>|<\|eot_id\|>|<\|endoftext\|>|/no_think\b",
    re.IGNORECASE,
)


def no_think_leak(raw: str) -> bool | None:
    """None for an empty answer: it leaks nothing because it says nothing, and
    a pass here would make this column better the more a model stays silent."""
    if not (raw or "").strip():
        return None
    return THINK_LEAK_RE.search(raw) is None


def strict_json(raw: str) -> Any:
    """The model text parsed as JSON exactly as sent -- no fence stripping, no
    prose stripping, no truncation repair. None when that fails."""
    try:
        return json.loads((raw or "").strip())
    except (ValueError, TypeError):
        return None


def json_flags(raw: str, parsed: Any, expect_type: type) -> dict[str, bool]:
    """`json_valid`: the raw text IS the JSON value. `salvaged`: it is not, but
    the backend's own parser still got a result out of it (it had to strip a
    fence or prose, or repair a truncated object)."""
    valid = isinstance(strict_json(raw), expect_type)
    return {"json_valid": valid, "salvaged": (not valid) and parsed is not None}


def add_endpoint_args(ap, *, required: bool) -> None:
    """`--url` / `--model` / `--reps` / `--seed` / `--timeout` / `--json-out`.

    `required=True` (the measure-* benches): no default, the script refuses to
    run without both. `required=False` (the eval runners): optional, without
    them the runner behaves exactly as before."""
    if required:
        ap.add_argument("--url", help="APPROVED endpoint serving the model under test (no default)")
        ap.add_argument("--model", help="model name sent with every call (no default)")
        ap.add_argument("--reps", type=int, default=3)
        ap.add_argument("--verbose", action="store_true", help="keep the backend's INFO/DEBUG log lines")
    else:
        ap.add_argument("--url", help="endpoint to use instead of the configured one "
                                      "(a /v1 URL means OpenAI-compatible); needs --model")
        ap.add_argument("--model", help="model name to send instead of the configured one; needs --url")
        ap.add_argument("--reps", type=int, default=None,
                        help="repetitions per case, interleaved and shuffled (default: one pass in fixture order)")
    # The eval runners take the bench path when ANY bench flag is given, so
    # there these two have no argparse default (`setup_runner` fills it in):
    # a default would make "--timeout 60 alone" look like "no flag given".
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED if required else None,
                    help=f"shuffle seed for the job order (default {DEFAULT_SEED})")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT if required else None,
                    help=f"seconds per call (default {DEFAULT_TIMEOUT:g})")
    ap.add_argument("--json-out", metavar="FILE",
                    help="write every job (messages sent, RAW model text, parsed result, "
                         "per-check verdicts, latency) to FILE")


def quiet_backend_logs(verbose: bool) -> None:
    """The backend logs every prompt build at DEBUG; a bench table drowns in
    it. Warnings and errors stay."""
    if verbose:
        return
    from loguru import logger

    logger.remove()
    logger.add(sys.stderr, level="WARNING")


def pin_endpoint(url: str | None, model: str | None) -> str:
    """Point the whole backend configuration at ONE endpoint and switch every
    fallback off. Returns the protocol used: `openai`, `ollama` or `dry-run`.

    With no URL (the dry run) every endpoint is the dead address."""
    from utils import llm_client
    from utils.config import settings

    settings.ollama_fallback_url = ""
    settings.llm_openai_fallback_enabled = False
    openai_style = bool(url) and "/v1" in url
    settings.llm_openai_base_url = url if openai_style else None
    if openai_style:
        settings.llm_openai_model = model or ""
        for tier in OPENAI_TIERS:
            setattr(settings, f"llm_openai_for_{tier}", True)
    settings.ollama_url = url if (url and not openai_style) else DEAD_URL
    settings.agent_ollama_url = url or DEAD_URL
    # Tiers with an endpoint of their own. No bench using this module measures
    # them, so a job that reaches for one cannot get an answer from the model
    # the container's environment names. (The Recorder does not stand in front
    # of these clients: where the backend swallows the failure, it stays
    # invisible -- but it is a failure, not a foreign model's answer.)
    settings.ollama_vision_url = DEAD_URL
    settings.ollama_embed_url = DEAD_URL
    settings.llm_openai_embed_base_url = None
    settings.agent_router_url = DEAD_URL
    if model:
        for name in MODEL_SETTINGS:
            setattr(settings, name, model)
    llm_client.clear_client_cache()
    return "openai" if openai_style else ("ollama" if url else "dry-run")


def endpoint_banner(url: str | None, model: str | None, style: str) -> str:
    """One line saying what the calls really carry -- the thinking switch is
    decided by the model NAME, which is easy to get wrong for a candidate."""
    from utils.config import settings
    from utils.llm_client import get_classification_chat_kwargs

    kwargs = get_classification_chat_kwargs(model or "")
    return (f"model={model} url={url} url-style={style} "
            f"thinking-kwargs-for-this-name={kwargs or '{} (thinking NOT switched off)'} "
            f"reasoning_effort={settings.llm_openai_reasoning_effort}")


def _fake_response(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        message=SimpleNamespace(content=text, thinking=None, tool_calls=None, role="assistant"),
        done_reason="stop", done=True, model="dry-run",
    )


class Recorder:
    """Stands between backend code and its LLM client.

    Every `chat()` is appended to `calls` with what was sent and what came
    back. With `client=None` it answers `dry_reply` itself and calls nothing --
    the dry run. `answered` is True only when every call of the current job
    came back; the backend swallows timeouts and connection errors in many
    places and returns an empty result, which would otherwise read as a miss.
    """

    def __init__(self, client: Any = None, *, dry_reply: str = "", timeout: float = 300.0):
        self.client = client
        self.dry_reply = dry_reply
        self.timeout = timeout
        self.calls: list[dict] = []

    def reset(self, dry_reply: str | None = None) -> None:
        self.calls = []
        if dry_reply is not None:
            self.dry_reply = dry_reply

    @property
    def answered(self) -> bool:
        return bool(self.calls) and all(c["answered"] for c in self.calls)

    @property
    def failed(self) -> bool:
        """A call was made and did not come back. Unlike `not answered` this is
        False when NO call was made -- some runner cases are decided by a gate
        in front of the model."""
        return any(not c["answered"] for c in self.calls)

    @property
    def raw(self) -> str:
        return self.calls[-1]["raw"] if self.calls else ""

    @property
    def latency(self) -> float:
        return round(sum(c["latency_s"] or 0.0 for c in self.calls), 3)

    @property
    def truncated(self) -> bool:
        return any(str(c.get("done_reason") or "").lower() == "length" for c in self.calls)

    @property
    def error(self) -> str | None:
        return next((c["error"] for c in self.calls if c["error"]), None)

    def _open_call(self, args: tuple, kwargs: dict) -> dict:
        model = kwargs.get("model", args[0] if args else "")
        messages = kwargs.get("messages", args[1] if len(args) > 1 else None)
        call = {
            "model": model,
            "messages": copy.deepcopy(messages),
            "options": copy.deepcopy(kwargs.get("options")),
            "chat_kwargs": {k: copy.deepcopy(v) for k, v in kwargs.items()
                            if k not in ("model", "messages", "options")},
            "raw": "", "thinking": None, "done_reason": None,
            "latency_s": None, "answered": False, "error": None,
        }
        self.calls.append(call)
        return call

    async def chat(self, *args: Any, **kwargs: Any) -> Any:
        call = self._open_call(args, kwargs)
        if kwargs.get("stream"):
            return self._stream(call, args, kwargs)
        started = time.perf_counter()
        try:
            if self.client is None:
                response = _fake_response(self.dry_reply)
            else:
                response = await asyncio.wait_for(self.client.chat(*args, **kwargs), self.timeout)
        except Exception as exc:
            call["latency_s"] = round(time.perf_counter() - started, 3)
            call["error"] = f"{type(exc).__name__}: {exc}"
            raise
        call["latency_s"] = round(time.perf_counter() - started, 3)
        message = getattr(response, "message", None)
        call["raw"] = (getattr(message, "content", "") or "") if message is not None else ""
        call["thinking"] = getattr(message, "thinking", None) if message is not None else None
        call["done_reason"] = getattr(response, "done_reason", None)
        call["answered"] = True
        return response

    async def _stream(self, call: dict, args: tuple, kwargs: dict):
        started = time.perf_counter()
        parts: list[str] = []
        try:
            if self.client is None:
                parts.append(self.dry_reply)
                yield _fake_response(self.dry_reply)
            else:
                async with asyncio.timeout(self.timeout):
                    stream = await self.client.chat(*args, **kwargs)
                    async for chunk in stream:
                        message = getattr(chunk, "message", None)
                        if message is not None and message.content:
                            parts.append(message.content)
                        reason = getattr(chunk, "done_reason", None)
                        if reason:
                            call["done_reason"] = reason
                        yield chunk
        except GeneratorExit:
            # The caller stopped reading (the extraction's loop stop): what
            # arrived is the answer, and it did come back.
            call["raw"] = "".join(parts)
            call["latency_s"] = round(time.perf_counter() - started, 3)
            call["done_reason"] = call["done_reason"] or "stopped_by_caller"
            call["answered"] = True
            raise
        except Exception as exc:
            call["raw"] = "".join(parts)
            call["latency_s"] = round(time.perf_counter() - started, 3)
            call["error"] = f"{type(exc).__name__}: {exc}"
            raise
        call["raw"] = "".join(parts)
        call["latency_s"] = round(time.perf_counter() - started, 3)
        call["answered"] = True

    def snapshot(self) -> dict:
        """What `--json-out` keeps of the current job's call(s). The fields of
        the LAST call are lifted to the top; a job with several calls keeps
        all of them under `calls`."""
        if not self.calls:
            return {"messages": None, "raw": "", "latency_s": 0.0, "error": None, "calls": []}
        last = self.calls[-1]
        out = {
            "model": last["model"], "messages": last["messages"], "options": last["options"],
            "chat_kwargs": last["chat_kwargs"], "raw": last["raw"], "thinking": last["thinking"],
            "done_reason": last["done_reason"], "latency_s": self.latency, "error": self.error,
        }
        if len(self.calls) > 1:
            out["calls"] = copy.deepcopy(self.calls)
        return out


def shuffled_jobs(keys: list, reps: int, seed: int) -> list[tuple]:
    """(key, rep) for every key and repetition, interleaved and shuffled: run
    in blocks, a server's prefix cache feigns stability."""
    jobs = [(key, rep) for key in keys for rep in range(reps)]
    random.Random(seed).shuffle(jobs)
    return jobs


# ---------------------------------------------------------------------------
# The bench mode of the run_*_eval.py runners
# ---------------------------------------------------------------------------

BENCH_FLAGS = ("url", "model", "reps", "seed", "timeout", "json_out")


def runner_flags_used(args) -> bool:
    """True when an eval runner was started with any of the bench flags. With
    none of them the runner must behave exactly as it did before they existed."""
    return any(getattr(args, name, None) is not None for name in BENCH_FLAGS)


def setup_runner(args) -> Recorder:
    """The bench mode of an eval runner: pin the endpoint when `--url` and
    `--model` are given, then put a Recorder in front of the default-tier
    client for every module that resolves it.

    Without `--url` the runner keeps the endpoint it is configured for --
    fallbacks included, exactly as before; the Recorder then only watches."""
    if bool(args.url) != bool(args.model):
        sys.exit("--url and --model belong together: give both or neither")
    if args.seed is None:
        args.seed = DEFAULT_SEED
    if args.timeout is None:
        args.timeout = DEFAULT_TIMEOUT
    if args.url:
        print(endpoint_banner(args.url, args.model, pin_endpoint(args.url, args.model)))

    from utils import llm_client

    real = llm_client.get_default_client
    recorder = Recorder(real(), timeout=args.timeout)

    def _recorded_client():
        return recorder

    # Modules that bound the name at import time resolve their client through
    # their own copy of it; patch those as well as the source.
    for module in list(sys.modules.values()):
        if getattr(module, "get_default_client", None) is real:
            module.get_default_client = _recorded_client
    return recorder


def runner_jobs(keys: list, reps: int | None, seed: int) -> list[tuple]:
    """One pass in fixture order without `--reps`; otherwise interleaved and
    shuffled like the benches."""
    if not reps or reps == 1:
        return [(key, 0) for key in keys]
    return shuffled_jobs(keys, reps, seed)


def print_messages(title: str, snapshot: dict) -> None:
    """The dry-run print of one call: every message, the options, the kwargs."""
    print(f"===== {title} =====")
    for message in snapshot.get("messages") or []:
        print(f"--- {message.get('role')} ---")
        print(message.get("content"))
    print(f"--- options={snapshot.get('options')} chat_kwargs={snapshot.get('chat_kwargs')} "
          f"model-name={snapshot.get('model')!r} ---\n")


def median(values: list[float]) -> float:
    return round(statistics.median(values), 2) if values else 0.0


def contains_json(raw: str, expect_type: type) -> bool:
    """Is there a JSON value of this type in the text at all -- as sent, in a
    code fence, or with prose around it? For the parsers that answer "nothing
    found" and "could not read it" with the same empty value.

    It takes the FIRST position from which a value of the type decodes, the
    way the backend parsers take the first balanced bracket: `[] (see [1])`
    holds an array, `[1, 2` does not. It is a reading aid, not the parser: a
    reply whose first fence holds prose and whose array comes after it counts
    here although the memory parser gives up on it.

    `run_memory_subject_eval.py` and `run_subsume_recall_loss_eval.py` carry a
    copy (`_holds_json_array`): they must run when copied without this file."""
    text = (raw or "").strip()
    opener = "[" if expect_type is list else "{"
    decoder = json.JSONDecoder()
    start = text.find(opener)
    while start >= 0:
        try:
            value, _end = decoder.raw_decode(text, start)
        except ValueError:
            value = None
        if isinstance(value, expect_type):
            return True
        start = text.find(opener, start + 1)
    return False


def fail_unparsed(checks: dict, names: tuple[str, ...]) -> dict:
    """The verdicts of an answer that could not be parsed: every check in
    `names` that applies to the case is a miss.

    These are the checks that ask for the ABSENCE of something ("nothing
    invented", "no extra entry"). An answer nobody could read contains nothing
    and would pass each of them -- the worse the model, the better the rate."""
    return {name: (False if name in names and verdict is not None else verdict)
            for name, verdict in checks.items()}


def repetition_note(reps: int, temperatures: list) -> str | None:
    """The line a report owes its reader when the repetitions are not
    independent samples: at temperature 0 a repetition re-asks for the same
    answer, so 3/3 is one observation of stability, not three of quality."""
    temperatures = [t for t in temperatures if t is not None]  # a job without a call has none
    if reps < 2 or not temperatures or any(t != 0 for t in temperatures):
        return None
    return (f"every call ran at temperature 0: the {reps} repetitions of a case are the same "
            "sample asked again (they show stability), not independent trials")


@contextmanager
def saved_on_failure(path: str | None, meta: dict, jobs: list[dict], write=None):
    """`with saved_on_failure(path, meta, jobs):` around a job loop -- when the
    loop dies (a bench bug, Ctrl-C), what was collected so far is still
    written, marked `complete: false`. Without it one bad answer in job 290
    of 300 lost the other 289. Nothing collected, nothing written: an earlier
    complete file is not replaced by an empty one.

    `write`: the writer of the other plumbing module, which has its own file
    shape."""
    try:
        yield
    except BaseException as exc:
        if jobs:
            (write or write_json_out)(path, {**meta, "complete": False,
                                             "aborted_by": f"{type(exc).__name__}: {exc}"}, jobs)
        raise


def write_json_out(path: str | None, meta: dict, jobs: list[dict]) -> None:
    if not path:
        return
    Path(path).write_text(
        json.dumps({"meta": meta, "jobs": jobs}, ensure_ascii=False, indent=1, default=str),
        encoding="utf-8",
    )
    # stderr: a runner's stdout may be a machine-readable report (`--json`).
    print(f"json-out: {len(jobs)} job(s) -> {path}", file=sys.stderr)
