"""The stall stop of a streamed extraction answer (services/schicht_a_stream.py).

Pure: the answer is fed piece by piece as a model would stream it. The
negative controls matter most — a long answer of distinct facts and an answer
that revisits an earlier fact must run to the end.
"""
import json

import pytest

from services.schicht_a_stream import MIN_RUN, AnswerWatch, entry_signature

pytestmark = [pytest.mark.unit]


def _fact(i, kind="rechnungsnummer"):
    return {"category": "identifier", "kind": kind, "value": f"R-{i}", "excerpt": f"Rechnung R-{i}"}


def _answer(facts, obligations=(), language="de"):
    return json.dumps({"obligations": list(obligations), "facts": list(facts),
                       "document_language": language}, ensure_ascii=False)


def _feed(text, piece=7, watch=None):
    """Feed in small pieces; returns (watch, characters fed until the stop)."""
    watch = watch or AnswerWatch()
    for start in range(0, len(text), piece):
        if watch.feed(text[start:start + piece]):
            return watch, start + piece
    return watch, len(text)


class TestLoop:
    def test_a_loop_is_cut_and_every_distinct_fact_before_it_is_kept(self):
        distinct = [_fact(i) for i in range(63)]
        looping = distinct + distinct * 17                   # ~1,100 entries, 63 distinct
        text = _answer(looping)
        watch, fed = _feed(text)
        assert watch.stalled and fed < len(text) // 4        # stopped long before the end
        kept = watch.kept_text()
        assert kept.endswith("}")                            # ends after the last NEW entry
        payload = json.loads(kept + "]}")                    # what the parser's salvage closes
        assert payload["facts"] == distinct                  # all distinct facts, no repeat

    def test_a_single_fact_repeated_is_cut_after_the_minimum_run(self):
        text = _answer([_fact(1), _fact(2)] + [_fact(2)] * 500)
        watch, _ = _feed(text)
        assert watch.stalled
        assert watch.entries == 2 + MIN_RUN

    def test_the_loop_is_recognised_in_the_obligations_too(self):
        ob = {"kind": "zahlung", "date": "2025-01-15", "excerpt": "zahlbar bis 15.01.2025"}
        watch, _ = _feed(_answer([], obligations=[ob] * 200))
        assert watch.stalled


class TestNoCut:
    def test_a_long_answer_of_distinct_facts_runs_to_the_end(self):
        """Negative control: 2,000 distinct facts are a long answer, not a loop."""
        text = _answer([_fact(i) for i in range(2000)])
        watch, fed = _feed(text, piece=50)
        assert not watch.stalled and fed == len(text)
        assert watch.kept_text() == text and watch.entries == 2000

    def test_revisiting_one_earlier_fact_once_is_not_cut(self):
        facts = [_fact(i) for i in range(30)]
        text = _answer(facts + [facts[3]] + [_fact(i) for i in range(30, 60)])
        watch, _ = _feed(text)
        assert not watch.stalled and watch.kept_text() == text

    def test_restating_a_handful_of_facts_at_the_end_is_not_cut(self):
        """A summary of 10 facts repeated at the end: below the minimum run."""
        facts = [_fact(i) for i in range(40)]
        watch, _ = _feed(_answer(facts + facts[:10]))
        assert not watch.stalled

    def test_a_cycle_repeated_only_once_is_not_cut(self):
        """30 distinct facts, then all 30 again once: one repetition of the
        cycle is not yet a loop (the run must cover the cycle twice)."""
        facts = [_fact(i) for i in range(30)]
        watch, _ = _feed(_answer(facts + facts))
        assert not watch.stalled

    def test_new_facts_between_repeats_reset_the_run(self):
        facts = [_fact(i) for i in range(5)]
        mixed = []
        for i in range(300):
            mixed += [*facts, _fact(1000 + i)]              # a new fact after every 5 repeats
        watch, _ = _feed(_answer(mixed))
        assert not watch.stalled

    def test_same_value_under_another_label_is_no_repeat(self):
        same_value = [_fact(1, kind=f"kind_{i}") for i in range(200)]
        watch, _ = _feed(_answer(same_value))
        assert not watch.stalled


class TestScanner:
    def test_braces_and_quotes_inside_strings_do_not_confuse_it(self):
        tricky = [{"kind": "notiz", "value": 'a "}{" b ] [ \\" c', "excerpt": "x"}] * 3
        text = "```json\n" + _answer([_fact(i) for i in range(5)] + tricky) + "\n```"
        watch, _ = _feed(text, piece=3)
        assert not watch.stalled and watch.entries == 8

    def test_entries_without_a_label_never_count_as_repeats(self):
        watch, _ = _feed(_answer([{"value": "x"}] * 300))
        assert not watch.stalled

    def test_signature(self):
        assert entry_signature({"kind": "Rechnungs-Nummer", "value": " R 1 "}) == ("rechnungsnummer", "r1")
        assert entry_signature({"kind": "k", "excerpt": "E"}) == ("k", "e")
        assert entry_signature({"value": "x"}) is None and entry_signature("x") is None


class TestNoEntryStop:
    """Streaming on without completing an entry: stopped relative to the
    answer's own longest entry, never while entries keep arriving."""

    def test_a_runaway_value_is_stopped_and_the_entries_before_are_kept(self):
        head = '{"facts": [' + json.dumps(_fact(1))
        text = head + ', {"kind": "x", "value": "' + "a" * 100_000 + '"}]}'
        watch, fed = _feed(text, piece=50)
        assert watch.stalled and watch.stop_reason == "no_entry"
        assert fed < len(text) // 10
        assert watch.kept_text() == head

    def test_long_distinct_entries_never_trigger_it(self):
        """A short first entry, then entries 15 times as long: below the ratio,
        and every completed entry resets the count."""
        facts = [{"kind": "k0", "value": "v"}] + [
            {"kind": f"k{i}", "value": f"{i}-" + "x" * (15 * 30)} for i in range(1, 40)]
        text = _answer(facts)
        watch, fed = _feed(text)
        assert not watch.stalled and watch.stop_reason is None and fed == len(text)

    def test_nothing_before_the_first_entry_can_trigger_it(self):
        text = '{"document_language": "' + "d" * 50_000 + '", "facts": [' + json.dumps(_fact(1)) + "]}"
        watch, _fed = _feed(text)
        assert not watch.stalled

    def test_a_loop_still_reports_loop(self):
        watch, _fed = _feed(_answer([_fact(1)] * (MIN_RUN + 5)))
        assert watch.stop_reason == "loop"
