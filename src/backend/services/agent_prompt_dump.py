"""Opt-in dump of the complete agent LLM payload, one file per call (#1793).

Why: replaying an agent step against the model server needs the REAL prompt
of that step. The agent loop logs only its length (rule #1565: no payload in
any log line), the trajectory stores no prompts and the model server shows no
text. This module writes, right before each agent LLM call, the keyword
arguments the client receives -- the very same dict object, so the file cannot
drift from the payload.

Two settings, both empty by default:

* ``agent_prompt_dump_dir`` -- where the files go; empty = off.
* ``agent_prompt_dump_session_prefix`` -- only sessions whose ``session_id``
  starts with it are dumped. 🛑 An EMPTY prefix dumps NOTHING, so "directory
  set, prefix forgotten" writes no file.

🛑 The files hold everything sent to the model (memory, document excerpts,
the conversation). Use only with a prefix that matches synthetic sessions and
switch it off afterwards. Nothing of the payload goes into a log line: DEBUG
names the file's basename and byte count, a failure the exception CLASS.

With either setting empty ``maybe_dump`` returns before any I/O -- the
flag-off path does no extra work.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any

from loguru import logger

_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]")
_MAX_SESSION_CHARS = 128
# A name that exists already gets a counter; past this many the call is
# skipped with a warning rather than looping.
_MAX_COLLISIONS = 100


def should_dump(session_id: str | None, settings: Any) -> bool:
    """True only when the directory AND the prefix are set and the session
    starts with the prefix. Pure: reads two attributes, touches no disk."""
    directory = getattr(settings, "agent_prompt_dump_dir", "") or ""
    prefix = getattr(settings, "agent_prompt_dump_session_prefix", "") or ""
    if not directory or not prefix or not session_id:
        return False
    return session_id.startswith(prefix)


def safe_session_part(session_id: str) -> str:
    """The session id as a file-name part: only ``[A-Za-z0-9._-]`` survive,
    everything else (``/``, ``\\``, NUL, …) becomes ``_``. Without a
    separator the name cannot leave the directory."""
    return _UNSAFE_CHARS.sub("_", session_id)[:_MAX_SESSION_CHARS] or "_"


def _json_default(obj: Any) -> Any:
    """Pydantic models and dataclasses as their fields, anything else as
    ``str`` -- a dump must never fail on an object it cannot serialise."""
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        try:
            return model_dump()
        except Exception:
            pass
    fields = getattr(obj, "__dataclass_fields__", None)
    if fields is not None:
        return {name: getattr(obj, name, None) for name in fields}
    return str(obj)


def serialize(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, indent=2, default=_json_default,
    ).encode("utf-8")


def write_file(directory: str, stem: str, data: bytes) -> str:
    """Create ``{directory}/{stem}.json`` with mode 0600 and write ``data``.

    ``O_CREAT|O_EXCL`` never opens an existing name -- a pre-placed symlink
    included, ``O_EXCL`` refuses it instead of following it. An existing
    name gets a counter (``-2``, ``-3``, …). Returns the path written."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for attempt in range(1, _MAX_COLLISIONS + 1):
        name = f"{stem}.json" if attempt == 1 else f"{stem}-{attempt}.json"
        path = os.path.join(directory, name)
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return path
    raise FileExistsError(stem)


async def maybe_dump(
    settings: Any,
    session_id: str | None,
    step: int,
    call_type: str,
    payload: dict[str, Any],
) -> None:
    """Dump ``payload`` -- the kwargs dict handed to ``client.chat`` -- when
    ``should_dump`` says so. Never raises: a failure is ONE warning with the
    exception class, and the turn goes on.

    The JSON is built here, on the event loop and before the call, so the
    file holds the payload as it is sent; only the disk write goes to a
    thread (a slow or network-mounted directory must not stall other turns).
    """
    if not should_dump(session_id, settings):
        return
    try:
        data = serialize(payload)
        stem = f"{safe_session_part(session_id)}-step{int(step)}-{call_type}"
        path = await asyncio.to_thread(
            write_file, settings.agent_prompt_dump_dir, stem, data,
        )
        logger.debug(f"Agent prompt dump: {os.path.basename(path)} ({len(data)} bytes)")
    except Exception as e:
        logger.warning(f"⚠️ Agent prompt dump failed: {type(e).__name__}")
