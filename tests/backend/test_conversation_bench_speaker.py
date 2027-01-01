"""Who speaks a turn of the satellite bench.

A turn names its speaker so the room thread can be measured for the voices a
room really hears: nobody recognised, a recognition below the identity floor,
and somebody else speaking next.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_conversation_bench as bench

from utils.config import settings

pytestmark = pytest.mark.unit

_CASES = Path(__file__).resolve().parents[2] / "bin" / "conversation-cases" / "voice-speakers.json"


def test_a_turn_without_a_speaker_entry_is_the_recognised_bench_user():
    assert bench.recognition(bench.RECOGNISED) == {
        "speaker_name": bench.BENCH_SPEAKER, "speaker_confidence": 0.9,
    }


def test_none_is_a_voice_nobody_was_recognised_in():
    assert bench.recognition(None) == {"speaker_name": None, "speaker_confidence": 0.0}


def test_a_confidence_keeps_the_bench_user_at_that_confidence():
    assert bench.recognition({"confidence": 0.5}) == {
        "speaker_name": bench.BENCH_SPEAKER, "speaker_confidence": 0.5,
    }


def test_second_is_another_person():
    reported = bench.recognition({"name": "second"})

    assert reported["speaker_name"] == bench.BENCH_SECOND_SPEAKER != bench.BENCH_SPEAKER
    assert reported["speaker_confidence"] == 0.9


def test_the_low_confidence_cases_lie_below_the_identity_floor():
    """Otherwise they would measure the recognised speaker a second time."""
    low = [
        entry["confidence"]
        for case in json.loads(_CASES.read_text())
        for entry in [case.get("speaker"), *(turn.get("speaker") for turn in case["turns"])]
        if entry and entry.get("confidence", 0.9) < 0.9
    ]

    assert low and all(value < settings.voice_auth_min_confidence for value in low)
