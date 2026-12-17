"""The opt-in agent payload dump helper (#1793) -- pure, no backend deps.

The loop wiring (one file per real LLM call, equal to what the client got)
is in ``test_agent_prompt_dump_loop.py``.
"""
import asyncio
import json
import os
import stat
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from loguru import logger

from services.agent_prompt_dump import (
    maybe_dump,
    safe_session_part,
    serialize,
    should_dump,
    write_file,
)


def _settings(directory="", prefix=""):
    return SimpleNamespace(
        agent_prompt_dump_dir=directory,
        agent_prompt_dump_session_prefix=prefix,
    )


@pytest.fixture
def lines():
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), level="DEBUG")
    yield seen
    logger.remove(sink)


# --- should_dump -----------------------------------------------------------

@pytest.mark.unit
def test_empty_prefix_dumps_nothing_even_with_a_directory():
    assert should_dump("canary-1", _settings("/tmp/x", "")) is False


@pytest.mark.unit
def test_empty_directory_dumps_nothing():
    assert should_dump("canary-1", _settings("", "canary-")) is False


@pytest.mark.unit
def test_matching_prefix_dumps():
    assert should_dump("canary-1", _settings("/tmp/x", "canary-")) is True


@pytest.mark.unit
@pytest.mark.parametrize("sid", ["real-session", "xcanary-1", "", None])
def test_non_matching_or_missing_session_dumps_nothing(sid):
    assert should_dump(sid, _settings("/tmp/x", "canary-")) is False


# --- file name -------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize("sid", ["../../etc/passwd", "a/b\\c", "x\x00y", "/abs"])
def test_session_part_has_no_separator(sid):
    part = safe_session_part(sid)
    assert "/" not in part and "\\" not in part and "\x00" not in part
    assert set(part) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")


@pytest.mark.unit
def test_traversal_session_stays_inside_the_directory(tmp_path):
    inner = tmp_path / "dump"
    inner.mkdir()
    payload = {"model": "m", "messages": [{"role": "user", "content": "x"}]}
    asyncio.run(maybe_dump(
        _settings(str(inner), "canary"), "canary/../../escape", 1, "step", payload))
    written = list(inner.iterdir())
    assert len(written) == 1
    assert written[0].parent == inner
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dump"]


# --- writing ---------------------------------------------------------------

@pytest.mark.unit
def test_file_is_0600_and_holds_the_payload(tmp_path):
    payload = {"model": "m", "options": {"temperature": 0.1}, "messages": []}
    asyncio.run(maybe_dump(_settings(str(tmp_path), "canary-"), "canary-1", 3, "retry", payload))
    path = tmp_path / "canary-1-step3-retry.json"
    assert json.loads(path.read_text()) == payload
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


@pytest.mark.unit
def test_existing_name_gets_a_counter_and_a_symlink_is_not_followed(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("untouched")
    os.symlink(target, tmp_path / "s-step1-step.json")
    path = write_file(str(tmp_path), "s-step1-step", b"{}")
    assert os.path.basename(path) == "s-step1-step-2.json"
    assert target.read_text() == "untouched"


@pytest.mark.unit
def test_unserialisable_objects_do_not_raise():
    @dataclass
    class Opt:
        top_p: float = 0.9

    class Model:
        def model_dump(self):
            return {"a": 1}

    data = json.loads(serialize({"o": Opt(), "m": Model(), "x": object()}))
    assert data["o"] == {"top_p": 0.9}
    assert data["m"] == {"a": 1}
    assert isinstance(data["x"], str)


@pytest.mark.unit
def test_write_failure_is_one_warning_with_the_class_only(tmp_path, lines):
    not_a_dir = tmp_path / "file"
    not_a_dir.write_text("")
    secret = "GEHEIMER-INHALT-DER-ANFRAGE"
    asyncio.run(maybe_dump(
        _settings(str(not_a_dir), "c"), "c1", 1, "step",
        {"messages": [{"role": "user", "content": secret}]}))
    warnings = [line for line in lines if "WARNING" in line]
    assert len(warnings) == 1
    assert "NotADirectoryError" in warnings[0]
    assert all(secret not in line for line in lines)


@pytest.mark.unit
def test_success_logs_basename_and_size_never_the_payload(tmp_path, lines):
    secret = "GEHEIMER-INHALT-DER-ANFRAGE"
    asyncio.run(maybe_dump(
        _settings(str(tmp_path), "c"), "c1", 2, "summary",
        {"messages": [{"role": "user", "content": secret}]}))
    assert any("c1-step2-summary.json" in line and "bytes" in line for line in lines)
    assert all(secret not in line and str(tmp_path) not in line for line in lines)


@pytest.mark.unit
def test_flag_off_does_no_io(tmp_path, monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("I/O on the flag-off path")

    monkeypatch.setattr("services.agent_prompt_dump.write_file", boom)
    monkeypatch.setattr("services.agent_prompt_dump.serialize", boom)
    asyncio.run(maybe_dump(_settings(str(tmp_path), ""), "c1", 1, "step", {}))
    asyncio.run(maybe_dump(_settings("", "c"), "c1", 1, "step", {}))
    assert list(tmp_path.iterdir()) == []
