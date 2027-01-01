"""The conversation bench must not wait forever on a turn that never ends.

A hung turn blocked a whole measurement run for hours (starlette's
receive_json has no deadline). The bench now gives up after the turn timeout
and records where every task of the app stood.
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_conversation_bench as bench
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute
from starlette.testclient import TestClient

pytestmark = pytest.mark.unit


async def _never_answers_the_turn(websocket):
    await websocket.accept()
    await websocket.receive_json()
    await websocket.send_json({"type": "stream", "content": "Moment"})
    await asyncio.Event().wait()  # the turn never sends "done"


async def _answers_the_turn(websocket):
    await websocket.accept()
    await websocket.receive_json()
    await websocket.send_json({"type": "stream", "content": "Erledigt."})
    await websocket.send_json({"type": "done", "sources": []})
    await websocket.receive_json()


def _client(endpoint):
    return TestClient(Starlette(routes=[WebSocketRoute("/ws", endpoint)]))


def test_a_turn_that_never_ends_times_out_and_says_where_it_hangs(monkeypatch):
    monkeypatch.setenv("RENFIELD_CONV_BENCH_TURN_TIMEOUT", "0.5")
    with _client(_never_answers_the_turn) as client, client.websocket_connect("/ws") as ws:
        started = time.monotonic()
        with pytest.raises(bench.TurnTimeout):
            bench._run_turn(ws, "Hallo", "s1")
        assert time.monotonic() - started < 5
        stacks = bench.hang_stacks(ws)
    assert any("_never_answers_the_turn" in s for s in stacks), stacks


def test_a_turn_that_ends_is_read_as_before(monkeypatch):
    monkeypatch.setenv("RENFIELD_CONV_BENCH_TURN_TIMEOUT", "5")
    with _client(_answers_the_turn) as client, client.websocket_connect("/ws") as ws:
        result = bench._run_turn(ws, "Hallo", "s1")
        ws.send_json({"type": "bye"})
    assert result == {"answer": "Erledigt.", "error": None,
                      "frames": ["stream", "done"], "sources": 0}
