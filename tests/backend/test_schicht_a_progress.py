"""The progress watch of one extraction call (services/schicht_a_progress.py):
abort only when the server itself reports no progress on OUR request -- a
long queue or a long prompt processing never counts."""
from __future__ import annotations

import pytest

from services.schicht_a_progress import (
    LEGACY_SILENCE_S,
    NO_PROGRESS_POLLS,
    REASON_NO_PROGRESS_SERVER,
    REASON_SILENCE_UNKNOWN,
    STATE_QUEUED,
    ProgressWatch,
    parse_metrics,
)

pytestmark = [pytest.mark.unit]

SEED = 424242


def _slot(seed=SEED, *, processing=True, decoded=0, slot_id=0, **extra):
    return {"id": slot_id, "id_task": 7, "n_ctx": 262144, "is_processing": processing,
            "params": {"seed": seed, "temperature": 0.1},
            "next_token": {"has_next_token": True, "n_remain": -1, "n_decoded": decoded}, **extra}


def _poll(watch, slots, metrics=None, *, chunks=0, silent_s=1.0):
    return watch.observe(slots, metrics, chunks=chunks, silent_s=silent_s)


class TestNeverAbort:
    def test_a_long_queue_never_counts(self):
        """Our request in no slot, every slot busy with other work -- for as
        long as it takes, also past the old 600 s of silence."""
        watch = ProgressWatch(seed=SEED)
        others = [_slot(seed=1, decoded=5, slot_id=i) for i in range(4)]
        verdicts = [_poll(watch, others, silent_s=LEGACY_SILENCE_S * 3) for _ in range(50)]
        assert not any(v.abort for v in verdicts)
        assert {v.state for v in verdicts} == {STATE_QUEUED}

    def test_deferred_requests_count_as_a_queue(self):
        watch = ProgressWatch(seed=SEED)
        idle = [_slot(seed=1, processing=False)]
        metrics = "llamacpp:requests_deferred 2\nllamacpp:requests_processing 1\n"
        assert not any(_poll(watch, idle, metrics, silent_s=10_000).abort for _ in range(50))

    def test_a_long_prompt_processing_the_server_does_not_expose_never_counts(self):
        watch = ProgressWatch(seed=SEED)
        assert not any(_poll(watch, [_slot()], silent_s=10_000).abort for _ in range(50))
        assert watch.identified

    def test_a_decoding_slot_whose_counter_moves_never_counts(self):
        watch = ProgressWatch(seed=SEED)
        assert not any(_poll(watch, [_slot(decoded=n)], chunks=0).abort for n in range(1, 50))

    def test_one_moving_poll_resets_the_standstill(self):
        watch = ProgressWatch(seed=SEED)
        polls = [5] * (NO_PROGRESS_POLLS - 1) + [6] + [6] * (NO_PROGRESS_POLLS - 1)
        assert not any(_poll(watch, [_slot(decoded=n)]).abort for n in polls)


class TestAbort:
    def test_a_decoding_slot_that_stands_still_aborts_after_the_consecutive_polls(self):
        watch = ProgressWatch(seed=SEED)
        verdicts = [_poll(watch, [_slot(decoded=9)], chunks=3) for _ in range(NO_PROGRESS_POLLS + 1)]
        # the first poll sets the baseline; then NO_PROGRESS_POLLS standing polls
        assert [v.abort for v in verdicts] == [False] * NO_PROGRESS_POLLS + [True]
        assert verdicts[-1].reason == REASON_NO_PROGRESS_SERVER

    def test_our_slot_idle_while_our_stream_is_open_aborts(self):
        watch = ProgressWatch(seed=SEED)
        verdicts = [_poll(watch, [_slot(processing=False)]) for _ in range(NO_PROGRESS_POLLS)]
        assert [v.abort for v in verdicts] == [False] * (NO_PROGRESS_POLLS - 1) + [True]

    def test_an_exposed_prompt_counter_that_stands_still_aborts(self):
        watch = ProgressWatch(seed=SEED)
        verdicts = [_poll(watch, [_slot(n_past=4096)]) for _ in range(NO_PROGRESS_POLLS + 1)]
        assert verdicts[-1].abort and not any(v.abort for v in verdicts[:-1])

    def test_an_exposed_prompt_counter_that_moves_does_not(self):
        watch = ProgressWatch(seed=SEED)
        assert not any(_poll(watch, [_slot(n_past=n * 512)]).abort for n in range(50))

    def test_metrics_alone_nothing_processing_aborts_something_processing_does_not(self):
        idle, busy = "llamacpp:requests_processing 0\nllamacpp:requests_deferred 0\n", \
            "llamacpp:requests_processing 1\nllamacpp:requests_deferred 0\n"
        watch = ProgressWatch(seed=SEED)
        assert not any(_poll(watch, None, busy).abort for _ in range(50))
        verdicts = [_poll(watch, None, idle) for _ in range(NO_PROGRESS_POLLS)]
        assert verdicts[-1].abort and not any(v.abort for v in verdicts[:-1])


class TestUnknown:
    @pytest.mark.parametrize("slots", [
        [_slot(seed=1, processing=False)],                        # ours not there, nothing queued
        [_slot(slot_id=0), _slot(slot_id=1)],                     # two slots claim our seed
    ])
    def test_unidentified_slot_keeps_todays_silence_rule(self, slots):
        watch = ProgressWatch(seed=SEED)
        assert not any(_poll(watch, slots, silent_s=LEGACY_SILENCE_S - 1).abort for _ in range(50))
        verdict = _poll(watch, slots, silent_s=LEGACY_SILENCE_S)
        assert verdict.abort and verdict.reason == REASON_SILENCE_UNKNOWN
        assert not watch.identified and watch.unknown_polls == 51

    def test_no_source_answers_is_unavailable(self):
        watch = ProgressWatch(seed=SEED)
        assert not _poll(watch, None, None).abort
        assert watch.unavailable_polls == 1 and not watch.identified


def test_parse_metrics_reads_llamacpp_samples_only():
    text = ("# HELP llamacpp:requests_processing x\nllamacpp:requests_processing 2\n"
            'llamacpp:prompt_tokens_total{model="m"} 1.5e3\nother_metric 9\nllamacpp:broken x\n')
    assert parse_metrics(text) == {"llamacpp:requests_processing": 2.0, "llamacpp:prompt_tokens_total": 1500.0}
    assert parse_metrics(None) == {}
