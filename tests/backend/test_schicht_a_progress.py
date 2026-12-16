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
    STATE_UNKNOWN,
    ProgressWatch,
    parse_metrics,
)

pytestmark = [pytest.mark.unit]

SEED = 424242


def _slot(seed=SEED, *, processing=True, decoded=0, slot_id=0, **extra):
    """The shape of a real llama-server slot (2026-12): ``next_token`` a list,
    no ``n_past``; prompt counters only when a test passes them."""
    return {"id": slot_id, "id_task": 7, "n_ctx": 262144, "is_processing": processing,
            "params": {"seed": seed, "temperature": 0.1}, "speculative": False,
            "next_token": [{"has_next_token": True, "has_new_line": False, "n_remain": -1, "n_decoded": decoded}],
            **extra}


def _real(n_prompt_tokens, n_decoded, n_remain, *, processing=True):
    """Verbatim from two polls of the real server 1.5 s apart (only the seed is
    ours): n_prompt_tokens_processed stays 24 (prompt cache), n_prompt_tokens
    grows with the generated tokens."""
    return {"id": 0, "id_task": 1234, "is_processing": processing, "n_ctx": 262144,
            "n_prompt_tokens": n_prompt_tokens, "n_prompt_tokens_cache": 0, "n_prompt_tokens_processed": 24,
            "next_token": [{"has_next_token": True, "has_new_line": True, "n_remain": n_remain,
                            "n_decoded": n_decoded}],
            "params": {"seed": SEED}, "speculative": False}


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
        verdicts = [_poll(watch, [_slot(n_prompt_tokens_processed=4096)]) for _ in range(NO_PROGRESS_POLLS + 1)]
        assert verdicts[-1].abort and not any(v.abort for v in verdicts[:-1])

    def test_an_exposed_prompt_counter_that_moves_does_not(self):
        watch = ProgressWatch(seed=SEED)
        assert not any(_poll(watch, [_slot(n_prompt_tokens_processed=n * 512)]).abort for n in range(50))


class TestRealSlotShape:
    """The /slots shape measured on the real server (2026-12)."""

    def test_decoding_with_a_constant_processed_prompt_count_never_aborts(self):
        watch = ProgressWatch(seed=SEED)
        polls = [_real(280, 256, 344), _real(524, 501, 99)]
        polls += [_real(524 + 245 * i, 501 + 245 * i, 99) for i in range(1, 40)]
        assert not any(_poll(watch, [slot], chunks=0).abort for slot in polls)

    def test_the_two_real_polls_differ_only_by_their_moving_counters(self):
        watch = ProgressWatch(seed=SEED)
        first, second = _poll(watch, [_real(280, 256, 344)]), _poll(watch, [_real(524, 501, 99)])
        assert not first.abort and not second.abort and watch.stale_polls == 0 and watch.identified

    def test_all_three_counters_standing_still_while_processing_aborts(self):
        watch = ProgressWatch(seed=SEED)
        verdicts = [_poll(watch, [_real(524, 501, 99)], chunks=12) for _ in range(NO_PROGRESS_POLLS + 1)]
        assert [v.abort for v in verdicts] == [False] * NO_PROGRESS_POLLS + [True]
        assert verdicts[-1].reason == REASON_NO_PROGRESS_SERVER

    def test_n_decoded_alone_moving_is_progress(self):
        watch = ProgressWatch(seed=SEED)
        slots = [dict(_real(524, 501 + i, 99), n_prompt_tokens=524) for i in range(40)]
        assert not any(_poll(watch, [slot]).abort for slot in slots)

    def test_n_prompt_tokens_alone_moving_is_progress(self):
        watch = ProgressWatch(seed=SEED)
        assert not any(_poll(watch, [_real(524 + i, 501, 99)]).abort for i in range(40))

    @pytest.mark.parametrize("next_token", [
        [{"n_decoded": 3}, {"n_decoded": 4}],           # one entry per sequence: summed
        {"n_decoded": 7},                               # a dict accepted too
    ])
    def test_next_token_list_or_dict(self, next_token):
        from services.schicht_a_progress import _decoded
        assert _decoded({"next_token": next_token}) == 7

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


class TestVanishedAfterIdentified:
    """Once our request was seen in a slot (or delivered chunks) it is past the
    queue; a busy slot list without it is no progress, not a queue -- else a
    request the server dropped would wait forever on a busy server (#1742)."""

    def test_identified_then_vanished_while_all_slots_busy_aborts(self):
        watch = ProgressWatch(seed=SEED)
        assert not _poll(watch, [_slot(decoded=3)], chunks=1).abort
        others = [_slot(seed=1, decoded=5, slot_id=i) for i in range(4)]
        verdicts = [_poll(watch, others, chunks=1) for _ in range(NO_PROGRESS_POLLS)]
        assert [v.abort for v in verdicts] == [False] * (NO_PROGRESS_POLLS - 1) + [True]
        assert verdicts[-1].reason == REASON_NO_PROGRESS_SERVER

    def test_never_identified_with_growing_chunks_never_aborts(self):
        """Seed not echoed, or the fail-over streams while the primary's /slots
        answers: an answer still arriving is progress (#1742 review)."""
        watch = ProgressWatch(seed=SEED)
        others = [_slot(seed=1, decoded=5, slot_id=i) for i in range(4)]
        verdicts = [_poll(watch, others, chunks=n) for n in range(1, 60)]
        assert not any(v.abort for v in verdicts)

    def test_identified_then_vanished_with_growing_chunks_never_aborts(self):
        watch = ProgressWatch(seed=SEED)
        _poll(watch, [_slot(decoded=3)], chunks=1)
        others = [_slot(seed=1, decoded=5, slot_id=i) for i in range(4)]
        assert not any(_poll(watch, others, chunks=n).abort for n in range(2, 60))

    def test_never_identified_with_standing_chunks_takes_the_silence_rule(self):
        """Chunks arrived but stand still and our slot was never seen: cannot be
        told -- UNKNOWN, the 600 s silence decides, never the poll count."""
        watch = ProgressWatch(seed=SEED)
        others = [_slot(seed=1, decoded=5, slot_id=i) for i in range(4)]
        quiet = [_poll(watch, others, chunks=2, silent_s=30) for _ in range(NO_PROGRESS_POLLS * 3)]
        assert not any(v.abort for v in quiet) and quiet[-1].state == STATE_UNKNOWN
        late = _poll(watch, others, chunks=2, silent_s=LEGACY_SILENCE_S)
        assert late.abort and late.reason == REASON_SILENCE_UNKNOWN

    def test_metrics_alone_with_growing_chunks_never_aborts(self):
        """The primary's /metrics says idle while the fail-over streams."""
        watch = ProgressWatch(seed=SEED)
        idle = "llamacpp:requests_processing 0\nllamacpp:requests_deferred 0\n"
        assert not any(_poll(watch, None, idle, chunks=n).abort for n in range(1, 60))

    def test_never_identified_and_all_busy_keeps_waiting(self):
        """Negative control: a request still in the queue is never stopped."""
        watch = ProgressWatch(seed=SEED)
        others = [_slot(seed=1, decoded=5, slot_id=i) for i in range(4)]
        verdicts = [_poll(watch, others, chunks=0, silent_s=10_000) for _ in range(50)]
        assert not any(v.abort for v in verdicts)
        assert {v.state for v in verdicts} == {STATE_QUEUED}
