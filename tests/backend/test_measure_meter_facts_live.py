"""`bin/measure-meter-facts-live.py` runs over REAL documents — so its report
must not be able to carry content. These tests prove the output rule with
marker strings in every field a model, a document or a database row could
fill, plus the family mapping, the grounding and reason counts, the two arms,
the answer classification and the selection.

Pure: fakes for both arms and the documents, no database, no model.
"""
import asyncio
import importlib.util
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.meter_facts import compose_reading

pytestmark = [pytest.mark.unit]

_SCRIPT = Path(__file__).resolve().parents[2] / "bin" / "measure-meter-facts-live.py"
_spec = importlib.util.spec_from_file_location("measure_meter_facts_live", _SCRIPT)
live = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = live
_spec.loader.exec_module(live)

MARK = "GEHEIM"


def _fact(kind, value, category="universal", normalized=None):
    return SimpleNamespace(category=category, kind=kind, value=value, normalized_value=normalized,
                           excerpt=f"{MARK}-excerpt")


def _reading(value, **fields):
    return _fact("zaehlerstand", value, normalized=compose_reading(value, language="de", **fields))


def _call(**counts):
    base = (dict.fromkeys(live.ANSWER_KEYS, 0) | dict.fromkeys(live.RAW_READING_KEYS, 0)
            | {"calls": 1, "answer_json": 1, "sec": 1.0})
    return base | counts


def _arm(facts, **extra):
    base = dict(facts=facts, calls=[_call()], windows=1, failed_windows=0, language="de")
    return live.Arm(**{**base, **extra})


def _run(docs, extract, baseline=None, **kwargs):
    async def _old(_body, _lang):
        return _arm([])

    lines: list[str] = []
    asyncio.run(live.run(docs, extract, baseline or _old, live.Out(lines.append),
                         max_windows_total=kwargs.get("budget", 120),
                         count_windows=kwargs.get("count_windows", lambda _text, _pages=None: 1),
                         reps=kwargs.get("reps", 1)))
    return "".join(lines)


# ---------------------------------------------------------------------------
# The output rule
# ---------------------------------------------------------------------------


class TestOutputRule:
    def test_no_marker_from_any_field_reaches_the_report(self):
        """Markers in the document text, in every field of the new, the old and
        the stored facts, in the stated language, in the reason counters and in
        an exception's message. None may appear; neither may any digit run of
        the meter id, the reading, the date or the amount."""
        text = (f"{MARK}-Firma {MARK}straße 77123\nZähler {MARK}-9988776655\n"
                f"Stand am 31.12.2024: 54.321,5 kWh\nBetrag 4.711,99 EUR\n")
        new = [
            _fact("zaehlernummer", f"{MARK}-9988776655", "identifier", f"{MARK}-9988776655"),
            _reading("54.321,5", meter=f"{MARK}-9988776655", unit="kWh",
                     reading_date=date(2024, 12, 31), role="end", medium="strom"),
            _fact(f"{MARK}_verbrauch_kind", f"{MARK} 3.141 kWh"),
            _fact(f"{MARK}kind", f"{MARK}-value", f"{MARK}-category", f"{MARK}-normalized"),
            _fact("gesamtbetrag", "4.711,99 EUR"),
            _fact("zahlung", f"{MARK} bis 15.01.2025", "obligation"),
        ]
        old = [_fact(f"zaehlernummer_{MARK}", f"{MARK}-9988776655", "identifier"),
               _fact(f"zaehlerstand_neu_{MARK}", "54.321,5 kWh")]
        stored = [_fact(f"zaehlernummer_{MARK}", f"{MARK}-1122334455", "identifier"),
                  _fact(f"aussteller_{MARK}", f"{MARK} GmbH")]

        async def extract(body, lang, _pages=None):
            if MARK + "-boom" in body:
                raise ValueError(f"{MARK} could not parse 9988776655 in {body!r}")
            return _arm(new, language=f"{MARK}-lang", windows=2,
                        reasons={"reading_ambiguous": 1, f"reading_{MARK}": 2},
                        error=live.error_class(KeyError(MARK)))

        async def baseline(_body, _lang):
            return _arm(old)

        docs = [live.Doc(group="A", chars=len(text), text=text, stored=stored, lang=f"{MARK}"),
                live.Doc(group="B", chars=30_000, text=f"{MARK}-boom {text}", stored=stored),
                live.Doc(group="C", chars=0, text="  ", stored=stored)]
        report = _run(docs, extract, baseline)

        assert MARK not in report and MARK.lower() not in report.lower()
        for digits in ("9988776655", "1122334455", "54321", "54.321", "4711", "4.711", "3141",
                       "2024", "2025", "31.12", "77123"):
            assert digits not in report, digits
        # ... and it is not empty-handed: the counts are there
        assert "doc=1 rep=1 group=A len=0-12k prompt_lang=other lang=other windows=2 pages=0 page_info_missing=0 failed=0 window_size_fallback=0 sec=2" in report
        assert "| new error=KeyError new_facts=6 new_obligations=1" in report
        assert "| meters meters=1 readings=1 norm=1 no_norm=0 reading_ambiguous=1" in report
        assert "reading_other=2" in report
        assert "doc=2 rep=1 group=B len=24-60k run-failed error=ValueError" in report
        assert "doc=3 group=C len=0-12k empty-text" in report
        assert report.rstrip().endswith("done")

    def test_report_holds_only_fixed_words_and_integers(self):
        """The rule read the other way round: every token of a full report is
        an integer or built from the fixed vocabulary of the script."""
        async def extract(_body, _lang, _pages=None):
            return _arm([_fact("zaehlernummer", "X-1", "identifier", "X-1"), _fact(f"{MARK}", "v")])

        report = _run([live.Doc(group="A", chars=10, text="Zähler X-1", stored=[])], extract)
        allowed = set(live.FIXED) | {"yes", "no", "group"}
        for token in report.split():
            for part in re.split(r"[=/]", token):
                assert part.isdigit() or part in allowed, part

    @pytest.mark.parametrize("cell", [
        f"{MARK}", 1.5, None, ("doc", f"{MARK}"), (f"{MARK}", 1), ["doc", 1], b"x", ("doc",),
    ])
    def test_out_refuses_anything_that_is_not_fixed(self, cell):
        lines: list[str] = []
        with pytest.raises(live.OutputRuleViolation) as caught:
            live.Out(lines.append).line("doc", cell)
        assert lines == []                       # nothing of the line was written
        assert MARK not in str(caught.value) and MARK not in repr(caught.value)

    def test_out_accepts_what_the_rule_names(self):
        lines: list[str] = []
        live.Out(lines.append).line(("doc", 3), ("lang", "de"), ("verbrauch", 2, 3, 5), True,
                                    ("error", live.error_class(KeyError(MARK))))
        assert lines == ["doc=3 lang=de verbrauch=2/3/5 yes error=KeyError\n"]

    def test_error_class_is_the_class_name_only(self):
        assert live.error_class(RuntimeError(f"{MARK} 4711")) == "RuntimeError"
        odd = type(f"{MARK} 4711", (Exception,), {})
        assert live.error_class(odd()) == "Exception"

    def test_language_is_a_code_from_the_list_or_other(self):
        assert [live.language(x) for x in ("de", "EN", "de-AT", None, "", "xx", f"{MARK}", "deutsch")] == [
            "de", "en", "de", "none", "none", "other", "other", "de"]

    def test_every_other_channel_is_silenced(self):
        """A subprocess: after `silence_everything` neither print, stderr, a raw
        write to fd 1 or 2, logging nor an uncaught exception shows anything —
        only what goes through `Out` arrives."""
        code = f"""
import importlib.util, logging, os, sys, warnings
spec = importlib.util.spec_from_file_location("live", {str(_SCRIPT)!r})
live = importlib.util.module_from_spec(spec); sys.modules["live"] = live; spec.loader.exec_module(live)
out = live.silence_everything()
print("{MARK}-print"); print("{MARK}-stderr", file=sys.stderr)
os.write(1, b"{MARK}-fd1"); os.write(2, b"{MARK}-fd2")
logging.getLogger("x").error("{MARK}-logging"); warnings.warn("{MARK}-warning")
out.line(("doc", 1), "done")
raise RuntimeError("{MARK}-uncaught")
"""
        done = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=60)
        assert done.stdout == "doc=1 done\n"
        assert done.stderr == ""
        assert done.returncode == 1


# ---------------------------------------------------------------------------
# Answers: JSON / salvaged / empty / unusable, counted by a client in front
# ---------------------------------------------------------------------------


def _parse(raw):
    """Stands in for the extractor's parser: strips a fence, else gives up."""
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json")
    return json.loads(text)


class TestAnswers:
    def test_json_as_sent(self):
        raw = json.dumps({"facts": [{"kind": "zaehlerstand", "value": "1"},
                                    {"kind": "zaehlerstand", "value": "2", "meter": "M", "reading": 2},
                                    {"kind": "aussteller"}],
                          "obligations": [{}]})
        counts = live.classify_answer(raw, _parse)
        assert (counts["answer_json"], counts["answer_salvaged"], counts["raw_facts"],
                counts["raw_obligations"]) == (1, 0, 3, 1)
        assert (counts["raw_readings"], counts["raw_no_meter"], counts["raw_no_number"]) == (2, 1, 1)
        assert (counts["raw_value_number"], counts["raw_value_empty"]) == (0, 0)

    @pytest.mark.parametrize("entry,number,empty", [
        ({"value": 4567, "reading": 4567}, 1, 0),        # value as a JSON number
        ({"value": 12345.6}, 1, 0),
        ({"value": "", "reading": 4567}, 0, 1),          # reading given, value empty
        ({"value": "  ", "reading": "4567"}, 0, 1),
        ({"reading": 4567}, 0, 1),                       # value missing
        # negative controls
        ({"value": "4567", "reading": 4567}, 0, 0),      # both as asked
        ({"value": True, "reading": 4567}, 0, 0),        # a bool is no number
        ({"value": ""}, 0, 0),                           # empty, but no reading either
        ({"value": "", "reading": ""}, 0, 0),
    ])
    def test_value_as_number_and_value_empty_beside_a_reading(self, entry, number, empty):
        raw = json.dumps({"facts": [{"kind": "zaehlerstand", **entry}]})
        counts = live.classify_answer(raw, _parse)
        assert (counts["raw_readings"], counts["raw_value_number"], counts["raw_value_empty"]) == (
            1, number, empty)

    def test_salvaged_empty_and_unusable(self):
        assert live.classify_answer('```json\n{"facts": []}\n```', _parse)["answer_salvaged"] == 1
        assert live.classify_answer("   ", _parse)["answer_empty"] == 1
        unusable = live.classify_answer(f"{MARK} kein JSON", _parse)
        assert unusable["answer_unparsed"] == 1 and unusable["answer_json"] == 0
        assert live.classify_answer("[1, 2]", _parse)["answer_unparsed"] == 1   # JSON, but not an object

    def test_counting_client_keeps_numbers_only(self):
        class _Client:
            def __init__(self, answers):
                self.answers = list(answers)

            async def chat(self, **_kwargs):
                answer = self.answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return SimpleNamespace(message=SimpleNamespace(content=answer))   # a whole answer

        client = live.CountingClient(_Client([f'{{"facts": [{{"kind": "{MARK}"}}]}}', TimeoutError(MARK)]),
                                     parse=_parse, content=lambda r: r.message.content)
        asyncio.run(client.chat(model="m"))
        with pytest.raises(TimeoutError):
            asyncio.run(client.chat(model="m"))
        assert [c["raw_facts"] for c in client.calls] == [1, 0]
        assert [c["call_failed"] for c in client.calls] == [0, 1]
        assert MARK not in repr(client.calls)               # the answer itself is not kept


# ---------------------------------------------------------------------------
# Families
# ---------------------------------------------------------------------------


class TestFamily:
    @pytest.mark.parametrize("category,kind,expected", [
        ("identifier", "zaehlernummer", "zaehlernummer"),
        ("identifier", "zaehlernummer_gas", "zaehlernummer"),
        ("universal", "alter_zaehler_nr", "zaehlernummer"),
        ("universal", "Zählernummer", "zaehlernummer"),
        ("universal", "zaehlerstand", "zaehlerstand"),
        ("universal", "zaehlerstand_alt_datum", "zaehlerstand"),     # a reading's date is the reading's
        ("universal", "endstand_alter_zaehler_kwh", "zaehlerstand"),
        ("universal", "vorheriger_zaehlerstand", "zaehlerstand"),
        ("universal", "verbrauch_strom", "verbrauch"),
        ("universal", "gesamtverbrauch_kwh", "verbrauch"),
        ("universal", "arbeitspreis", "preis"),
        ("universal", "grundpreis_betrag", "preis"),
        ("universal", "gesamtbetrag", "betrag"),
        ("universal", "kosten_gas", "betrag"),
        ("universal", "naechster_abschlag", "betrag"),
        ("universal", "rechnungsdatum", "datum"),
        ("universal", "leistungszeitraum", "datum"),
        ("universal", "aussteller", "aussteller"),
        ("obligation", "zahlung", "frist"),
        ("obligation", "termin", "frist"),
        ("universal", "widerspruchsfrist", "frist"),
        ("identifier", "kundennummer", "identifier"),
        ("universal", "rechnungsnummer", "identifier"),
        ("identifier", "steuer_id", "identifier"),
        ("universal", "kunde", "other"),
        ("universal", "", "other"),
        (None, None, "other"),
    ])
    def test_fixed_substring_rules(self, category, kind, expected):
        assert live.family(category, kind) == expected

    def test_every_result_is_a_printable_family(self):
        for kind in ("zaehlerstand", f"{MARK}", "x" * 300, "ÄÖÜ ß", "verbrauch\nstrom"):
            assert live.family("universal", kind) in live.FAMILIES
            assert live.family("universal", kind) in live.FIXED


# ---------------------------------------------------------------------------
# Grounding, reasons, agreement, the two arms
# ---------------------------------------------------------------------------

_TEXT = ("Stadtwerke Beispielstadt GmbH\nZählernummer: 1ESY 1100 456789\n"
         "Zählerstand am 01.01.2024: 12.480,0 kWh\nZählerstand am 2024-12-31: 15.912,0 kWh\n"
         "Verbrauch: 3.432,0 kWh\n")
_METER = "1ESY1100456789"


def _grounded_facts():
    return [
        _fact("zaehlernummer", "1ESY 1100 456789", "identifier", _METER),
        _reading("12.480,0", meter=_METER, unit="kWh", reading_date=date(2024, 1, 1), role="start"),
        _reading("15.912,0", meter=_METER, unit="kWh", reading_date=date(2024, 12, 31), role="end"),
        _fact("verbrauch_strom", "3.432,0 kWh"),
    ]


def _measure(new_facts, old_facts=(), stored=(), text=_TEXT, **new_extra):
    return live.measure(text, _arm(list(new_facts), **new_extra), _arm(list(old_facts)), list(stored))


class TestGrounding:
    def test_everything_printed_in_the_text_is_grounded(self):
        row = _measure(_grounded_facts())
        assert (row["meters"], row["readings"], row["norm"], row["no_norm"], row["own_meter"]) == (1, 2, 2, 0, 2)
        assert (row["grounded_meters"], row["grounded_values"]) == (1, 2)
        assert (row["dates_found"], row["dates_stated"]) == (2, 2)     # dd.mm.yyyy and ISO
        assert (row["ungrounded_meters"], row["ungrounded_readings"]) == (0, 0)

    def test_whitespace_and_case_do_not_matter(self):
        text = _TEXT.replace("1ESY 1100 456789", "1esy1100 4567 89").replace("12.480,0", "12.480, 0")
        row = _measure(_grounded_facts(), text=text)
        assert (row["grounded_meters"], row["grounded_values"]) == (1, 2)

    def test_what_is_not_in_the_text_is_ungrounded(self):
        """Negative control: an invented meter, reading and date."""
        facts = [
            _fact("zaehlernummer", "9ZZZ0000000001", "identifier", "9ZZZ0000000001"),
            _reading("77.777,7", meter="9ZZZ0000000001", unit="kWh",
                     reading_date=date(2023, 6, 30), role="end"),
            _reading("12.480,0", meter=_METER, unit="kWh", reading_date=date(2024, 1, 1), role="start"),
        ]
        row = _measure(facts)
        assert (row["meters"], row["grounded_meters"], row["ungrounded_meters"]) == (1, 0, 1)
        assert (row["readings"], row["grounded_values"], row["ungrounded_readings"]) == (2, 1, 1)
        assert (row["dates_found"], row["dates_stated"]) == (1, 2)
        assert row["own_meter"] == 1

    def test_a_date_printed_in_words_is_not_found(self):
        facts = [_reading("2,345", meter="G4", reading_date=date(2024, 5, 31), role="end")]
        row = _measure(facts, text="Latest reading on 31 May 2024: 2,345 m3 - meter G4")
        assert (row["grounded_values"], row["dates_found"], row["dates_stated"]) == (1, 0, 1)


class TestReasons:
    def test_reasons_come_from_the_extractor_and_the_raw_answer(self):
        facts = [_fact("zaehlerstand", "12.480,0", normalized=None),
                 _fact("zaehlerstand", "15.912,0", normalized=None)]
        row = _measure(facts, reasons={"reading_ambiguous": 1, "reading_contradiction": 1},
                       calls=[_call(raw_readings=2, raw_no_meter=2, raw_no_number=1)])
        assert (row["readings"], row["norm"], row["no_norm"], row["grounded_values"]) == (2, 0, 2, 2)
        assert (row["reading_ambiguous"], row["reading_contradiction"], row["reading_other"]) == (1, 1, 0)
        assert all(row[key] == 0 for key in live.READING_REASONS[2:] + live.READING_NOTES)
        assert (row["raw_readings"], row["raw_no_meter"], row["raw_no_number"]) == (2, 2, 1)

    def test_every_malformed_branch_and_note_has_its_own_column(self):
        from services.meter_facts import (
            MALFORMED_REASONS,
            NOTE_METER_IS_UNIT,
            NOTE_TRAILING_DIGITS,
            NOTE_TRAILING_TEXT,
        )

        assert {f"reading_{r}" for r in MALFORMED_REASONS} <= set(live.READING_REASONS)
        notes = (NOTE_TRAILING_TEXT, NOTE_TRAILING_DIGITS, NOTE_METER_IS_UNIT)
        assert {f"read_with_{n}" for n in notes} == set(live.READING_NOTES)
        reasons = {"reading_malformed_date_like": 2, "reading_malformed_no_digit": 1,
                   "read_with_trailing_digits": 3, "reading_unheard_of": 4}
        row = _measure([], reasons=reasons, calls=[_call(raw_value_number=1, raw_value_empty=2)])
        assert (row["reading_malformed_date_like"], row["reading_malformed_no_digit"],
                row["reading_malformed_grouping"]) == (2, 1, 0)
        # a note is no reason: it does not land in reading_other, an unknown reason does
        assert (row["read_with_trailing_digits"], row["read_with_trailing_text"], row["reading_other"]) == (3, 0, 4)
        assert (row["raw_value_number"], row["raw_value_empty"]) == (1, 2)

    def test_stored_meter_missed_is_split_by_whether_the_text_still_has_it(self):
        stored = [_fact("zaehlernummer_strom", "1ESY 1100 456789", "identifier"),
                  _fact("zaehlernummer_gas", "7GMT0098765", "identifier"),     # not in today's text
                  _fact("zaehlernummer", "1ESY1100456789X", "identifier"),     # not in the text either
                  _fact("kundennummer", "60031942", "identifier")]
        facts = [_fact("zaehlernummer", "Stadtwerke", "identifier", "Stadtwerke")]   # grounded, new
        row = _measure(facts, stored=stored)
        assert (row["stored_meters"], row["refound"]) == (3, 0)
        assert (row["stored_missed_in_text"], row["stored_missed_not_in_text"]) == (1, 2)
        assert (row["new_ids"], row["new_ids_grounded"], row["new_ids_alnum_stored"]) == (1, 1, 0)

    def test_new_id_equal_to_a_stored_one_apart_from_punctuation(self):
        stored = [_fact("zaehlernummer", "1ESY-1100-456789", "identifier")]
        row = _measure(_grounded_facts(), stored=stored)
        assert (row["refound"], row["new_ids"], row["new_ids_alnum_stored"]) == (0, 1, 1)


class TestArms:
    def test_like_for_like_counts_drifting_old_labels_as_meters(self):
        old = [_fact("zaehlernummer_strom", "1ESY 1100 456789", "identifier"),
               _fact("zaehler_nr_gas", "9ZZZ1"),                                # not in the text
               _fact("zaehlerstand_neu", "15.912,0 kWh"),                       # value carries the unit
               _fact("zaehlerstand_alt", "12.480,0")]
        row = _measure(_grounded_facts(), old)
        assert (row["old_like_meters"], row["old_like_meters_grounded"]) == (2, 1)
        assert (row["new_like_meters"], row["new_like_meters_grounded"]) == (1, 1)
        assert (row["old_like_readings"], row["old_like_readings_grounded"]) == (2, 2)
        assert (row["new_like_readings"], row["new_like_readings_grounded"]) == (2, 2)

    def test_families_three_columns_and_new_below_old(self):
        stored = [_fact("arbeitspreis", "34,10 ct"), _fact("aussteller", "x"), _fact("aussteller", "y")]
        old = [_fact("verbrauch_strom", "3.432,0 kWh"), _fact("arbeitspreis", "34,10 ct"),
               _fact("grundpreis", "142,80 EUR"), _fact("aussteller", "Stadtwerke Beispielstadt GmbH")]
        row = _measure(_grounded_facts(), old, stored)
        assert (row["fam_stored"]["preis"], row["fam_old"]["preis"], row["fam_new"]["preis"]) == (1, 2, 0)
        assert row["new_below_old"] == 2            # preis, aussteller; verbrauch is equal
        assert row["new_below_stored"] == 2         # preis, aussteller
        assert _measure(_grounded_facts(), _grounded_facts())["new_below_old"] == 0   # control

    def test_near_empty_new_against_a_full_old_is_a_number(self):
        full = [_fact(f"k{i}", "v") for i in range(10)]
        assert (_measure([], full)["new_empty_old_not"], _measure([], full)["new_under_half_old"]) == (1, 1)
        few = _measure(full[:4], full)
        assert (few["new_empty_old_not"], few["new_under_half_old"]) == (0, 1)
        same = _measure(full, full)
        assert (same["new_empty_old_not"], same["new_under_half_old"]) == (0, 0)
        assert _measure([], [])["new_empty_old_not"] == 0          # nothing in both: not this defect

    def test_arm_counts_and_slowest_call(self):
        row = live.measure(_TEXT,
                           _arm([_fact("zahlung", "x", "obligation")],
                                calls=[_call(sec=3.4, raw_facts=1), _call(sec=40.6, answer_json=0, answer_empty=1)]),
                           _arm([], calls=[_call(sec=2.0, answer_json=0, answer_salvaged=1)],
                                error=live.error_class(ValueError())), [])
        assert (row["new_facts"], row["new_obligations"], row["new_calls"], row["new_answer_empty"]) == (1, 1, 2, 1)
        assert (row["old_error"], row["old_answer_salvaged"], row["old_facts"]) == (1, 1, 0)
        assert (row["sec"], row["sec_max"]) == (46, 41)

    def test_prompt_language_and_mismatch(self):
        async def extract(_body, _lang, _pages=None):
            return _arm([], language="pt")

        docs = [live.Doc(group="C", chars=10, text="Rechnung", lang="de"),
                live.Doc(group="C", chars=10, text="Rechnung", lang="de")]
        report = _run(docs, extract)
        assert "prompt_lang=de lang=pt" in report
        assert "lang_mismatch=2" in report

    def test_both_arms_see_the_same_text_old_after_new(self):
        seen: list[tuple[str, str]] = []

        async def extract(body, lang, _pages=None):
            seen.append(("new", body))
            return _arm([])

        async def baseline(body, lang):
            seen.append(("old", body))
            return _arm([])

        _run([live.Doc(group="A", chars=8, text="Text 1 x")], extract, baseline)
        assert seen == [("new", "Text 1 x"), ("old", "Text 1 x")]


# ---------------------------------------------------------------------------
# Selection and the budget
# ---------------------------------------------------------------------------


def _candidates():
    with_meter = [live.Candidate(i, 5_000 + i, True) for i in range(1, 16)]             # 15
    long_ones = [live.Candidate(100 + i, 13_000 + 1_000 * i, False) for i in range(10)]  # 10
    short_ones = [live.Candidate(200 + i, 800 + i, False) for i in range(40)]            # 40
    empty = [live.Candidate(300, 0, False)]
    return with_meter + long_ones + short_ones + empty


class TestSelect:
    def test_groups_and_caps(self):
        chosen = live.select(_candidates(), limit=24, seed=7)
        groups = {g: [c for c, group in chosen if group == g] for g in "ABC"}
        assert [len(groups[g]) for g in "ABC"] == [12, 6, 6]
        assert all(c.has_meter_fact for c in groups["A"])
        assert sorted(c.chars for c in groups["B"]) == [17_000, 18_000, 19_000, 20_000, 21_000, 22_000]
        assert not any(c.has_meter_fact for c in groups["B"] + groups["C"])
        assert all(c.chars > 0 for c in groups["C"])
        assert len({c.document_id for c, _g in chosen}) == 24

    def test_a_small_limit_goes_to_group_a_first(self):
        chosen = live.select(_candidates(), limit=5, seed=7)
        assert [g for _c, g in chosen] == ["A"] * 5

    def test_few_meter_documents_leave_room_for_the_others(self):
        candidates = [c for c in _candidates() if not c.has_meter_fact or c.document_id <= 2]
        chosen = live.select(candidates, limit=24, seed=7)
        assert sorted(g for _c, g in chosen) == ["A"] * 2 + ["B"] * 6 + ["C"] * 16

    def test_same_seed_same_choice_other_seed_other_order(self):
        first = [c.document_id for c, _g in live.select(_candidates(), limit=24, seed=7)]
        assert first == [c.document_id for c, _g in live.select(_candidates(), limit=24, seed=7)]
        assert first != [c.document_id for c, _g in live.select(_candidates(), limit=24, seed=8)]
        assert first != sorted(first)                      # shuffled: the number tells no group

    def test_selection_print_shows_sizes_and_buckets_only(self):
        lines: list[str] = []
        chosen = live.select(_candidates(), limit=24, seed=7)
        live.print_selection(live.Out(lines.append), chosen, candidates=66, limit=24, seed=7)
        assert lines[0] == "selection candidates=66 selected=24 limit=24 seed=7\n"
        assert lines[1] == "group A documents=12 buckets 0-12k=12 12-24k=0 24-60k=0 60k+=0\n"
        assert lines[2] == "group B documents=6 buckets 0-12k=0 12-24k=6 24-60k=0 60k+=0\n"

    def test_named_documents_keep_the_named_order_and_count_matches(self):
        rows = [(live.Candidate(5, 100, False), "b.pdf"), (live.Candidate(3, 200, True), "a.pdf"),
                (live.Candidate(9, 300, False), "a.pdf")]
        chosen, matches = live.select_named(rows, ["a.pdf", "missing.pdf", "b.pdf"])
        assert [(c.document_id, g) for c, g in chosen] == [(3, "U"), (9, "U"), (5, "U")]
        assert matches == [2, 0, 1]
        # Control: a name that matches nothing selects nothing.
        assert live.select_named(rows, ["nope.pdf"]) == ([], [0])

    def test_named_selection_prints_counts_never_a_name(self):
        lines: list[str] = []
        rows = [(live.Candidate(5, 100, False), f"{MARK}.pdf")]
        chosen, matches = live.select_named(rows, [f"{MARK}.pdf"])
        out = live.Out(lines.append)
        live.print_selection(out, chosen, candidates=1, limit=24, seed=1)
        out.line("selection", ("requested", 1), ("matches", *matches))
        assert "group U documents=1" in "".join(lines)
        assert lines[-1] == "selection requested=1 matches=1\n"
        assert MARK not in "".join(lines)

    @pytest.mark.parametrize("chars,expected", [
        (0, "0-12k"), (12_000, "0-12k"), (12_001, "12-24k"), (24_000, "12-24k"),
        (24_001, "24-60k"), (60_000, "24-60k"), (60_001, "60k+"),
    ])
    def test_length_buckets(self, chars, expected):
        assert live.bucket(chars) == expected


class TestBudget:
    def test_budget_counts_both_arms(self):
        calls: list[str] = []

        async def extract(_body, _lang, _pages=None):
            calls.append("new")
            return _arm([], windows=3)

        async def baseline(_body, _lang):
            calls.append("old")
            return _arm([])

        docs = [live.Doc(group="B", chars=30_000, text="x" * 10) for _ in range(4)]
        report = _run(docs, extract, baseline, budget=9, count_windows=lambda _text, _pages=None: 3)
        assert calls == ["new", "old", "new", "old"]          # 3 + 1 per document
        assert "window-budget-reached windows_used=8 budget=9 not_run=2" in report
        assert "model-calls windows_used=8 budget=9" in report
        assert "total overall documents=2 windows=6" in report

    def test_closing_line_compares_new_against_old(self):
        async def extract(_body, _lang, _pages=None):
            return _arm([_fact("zaehlernummer", "9ZZZ1", "identifier", "9ZZZ1"),
                         _reading("77.777,7", meter="9ZZZ1", role="end")])

        async def baseline(_body, _lang):
            return _arm([_fact("zaehlernummer_strom", "1ESY 1100 456789", "identifier"),
                         _fact("verbrauch_strom", "3.432,0 kWh")])

        stored = [_fact("arbeitspreis", "34,10 ct")]           # below stored, NOT below old
        docs = [live.Doc(group="A", chars=len(_TEXT), text=_TEXT, stored=stored) for _ in range(2)]
        report = _run(docs, extract, baseline)
        assert ("DECIDES ungrounded_meters=2 ungrounded_readings=2 new_below_old=2 new_empty_old_not=0 "
                "old_like_meters_grounded=2 new_like_meters_grounded=0") in report
        assert "new_below_stored=2" in report


class TestReps:
    def test_every_rep_runs_both_arms_again_and_totals_sum_over_reps(self):
        calls: list[str] = []

        async def extract(_body, _lang, _pages=None):
            calls.append("new")
            return _arm([_fact("gesamtbetrag", "1"), _fact("aussteller", "x")])

        async def baseline(_body, _lang):
            calls.append("old")
            return _arm([_fact("gesamtbetrag", "1")])

        docs = [live.Doc(group="A", chars=8, text="Text eins"), live.Doc(group="C", chars=8, text="Text zwei")]
        report = _run(docs, extract, baseline, reps=3)
        assert calls == ["new", "old"] * 6
        assert "doc=2 rep=3 group=C" in report
        assert "total overall documents=6" in report
        assert "per-rep rep=2 documents=2 new_facts=4 old_facts=2 new_below_old=0" in report
        assert "model-calls windows_used=12 budget=120" in report

    def test_reps_with_a_loss_are_counted_per_family(self):
        """A loss in every rep is a number apart from a loss in one: rep 2 loses
        `betrag`, reps 1 and 3 do not."""
        state = {"n": 0}

        async def extract(_body, _lang, _pages=None):
            state["n"] += 1
            facts = [_fact("aussteller", "x")]
            if state["n"] != 2:
                facts.append(_fact("gesamtbetrag", "1"))
            return _arm(facts)

        async def baseline(_body, _lang):
            return _arm([_fact("gesamtbetrag", "1"), _fact("rechnungsdatum", "d")])

        report = _run([live.Doc(group="A", chars=8, text="Text")], extract, baseline, reps=3)
        assert ("reps-new-below-old runs=3 zaehlernummer=0 zaehlerstand=0 verbrauch=0 preis=0 betrag=1 "
                "datum=3 aussteller=0") in report
        assert "reps-new-above-old runs=3 zaehlernummer=0 zaehlerstand=0 verbrauch=0 preis=0 betrag=0 datum=0 aussteller=3" in report

    def test_budget_cuts_the_last_reps(self):
        async def extract(_body, _lang, _pages=None):
            return _arm([])

        report = _run([live.Doc(group="B", chars=8, text="Text")], extract, reps=4, budget=5,
                      count_windows=lambda _text, _pages=None: 1)
        assert "window-budget-reached windows_used=4 budget=5 not_run=2" in report
        assert "reps-new-below-old runs=2" in report



# ---------------------------------------------------------------------------
# File mode: files that were never ingested, no database
# ---------------------------------------------------------------------------


_FILE_TEXT = (f"{MARK} Stadtwerke\nZählernummer {MARK}-1ESY1100456789\n"
              f"Zählerstand am 31.12.2024: 54.321,5 kWh\nGesamtbetrag 4.711,99 EUR\n")


class _Processor:
    """Stands in for DocumentProcessor.process_document: records the paths it
    was called with and answers per file name."""

    def __init__(self, answers=None):
        self.paths: list[str] = []
        self.answers = answers or {}

    async def __call__(self, path):
        self.paths.append(path)
        answer = self.answers.get(Path(path).name)
        if isinstance(answer, BaseException):
            raise answer
        return answer or {"status": "completed", "metadata": {"page_count": 3, "title": MARK},
                          "chunks": [{"text": MARK}], "field_text": _FILE_TEXT}


def _files(tmp_path, *names):
    for name in names:
        (tmp_path / name).write_bytes(b"%PDF-1.4 " + MARK.encode())
    return tmp_path


def _run_files(files_dir, names, process, extract=None, baseline=None, *, detect=None, dry_run=False, reps=1):
    async def _new(_body, _lang, _pages=None):
        return _arm([_reading("54.321,5", meter=f"{MARK}-1ESY1100456789", unit="kWh"),
                     _fact("zaehlernummer", f"{MARK}-1ESY1100456789", "identifier", f"{MARK}-1ESY1100456789")])

    async def _old(_body, _lang):
        return _arm([_fact("gesamtbetrag", "4.711,99 EUR")])

    lines: list[str] = []
    asyncio.run(live.run_files(live.Out(lines.append), files_dir, names, process=process,
                               detect=detect or (lambda _body: "de"), extract=extract or _new,
                               baseline=baseline or _old, max_windows_total=120,
                               count_windows=lambda _text, _pages=None: 1, reps=reps, dry_run=dry_run))
    return "".join(lines)


class TestFileMode:
    def test_no_name_text_or_value_reaches_the_report(self, tmp_path):
        names = [f"{MARK}-rechnung.pdf", f"{MARK} zweite.pdf"]
        report = _run_files(_files(tmp_path, *names), names, _Processor())
        assert MARK not in report and MARK.lower() not in report.lower()
        for digits in ("1100456789", "54321", "54.321", "4711", "2024"):
            assert digits not in report, digits
        assert live.FILE_HEADER[0] in report
        assert "file doc=1 group=F matches=1 pages=3 len=0-12k" in report
        assert "processor-ok error=none" in report
        assert "selection requested=2 matches=2" in report
        assert report.endswith("done\n")

    def test_the_arms_get_the_field_text_and_the_language_derived_from_it(self, tmp_path):
        seen: list[tuple[str, str]] = []
        detected: list[str] = []

        async def extract(body, lang, _pages=None):
            seen.append((body, lang))
            return _arm([])

        def detect(body):
            detected.append(body)
            return "en"

        _run_files(_files(tmp_path, "a.pdf"), ["a.pdf"], _Processor(), extract, detect=detect)
        assert seen == [(_FILE_TEXT, "en")] and detected == [_FILE_TEXT]

    def test_grounding_is_against_the_field_text_and_stored_is_zero(self, tmp_path):
        report = _run_files(_files(tmp_path, "a.pdf"), ["a.pdf"], _Processor())
        assert "grounded_meters=1" in report and "ungrounded_meters=0" in report
        assert "grounded_values=1" in report
        assert "stored-meters stored_meters=0 refound=0" in report
        assert "families stored-old-new zaehlernummer=0/0/1 zaehlerstand=0/0/1" in report

    def test_missing_file_matches_zero_and_is_not_processed(self, tmp_path):
        processor = _Processor()
        files_dir = _files(tmp_path, "b.pdf")
        (tmp_path / "sub").mkdir()
        names = ["missing.pdf", "b.pdf", "../b.pdf", "sub", "sub/b.pdf"]
        report = _run_files(files_dir, names, processor)
        assert processor.paths == [str(files_dir / "b.pdf")]       # only the plain, present file
        assert "file doc=1 group=F matches=0 pages=none len=0-12k proc_sec=0 file-missing" in report
        assert "file doc=2 group=F matches=1 pages=3" in report
        for number in (3, 4, 5):
            assert f"file doc={number} group=F matches=0" in report
        assert "selection requested=5 matches=1" in report
        assert "total overall documents=1" in report               # only the found file ran

    def test_processor_failures_show_class_or_fixed_code_never_the_message(self, tmp_path):
        names = ["raises.pdf", "coded.pdf", "free.pdf"]
        processor = _Processor({
            "raises.pdf": ValueError(f"{MARK} cannot read /tmp/{MARK}.pdf"),
            "coded.pdf": {"status": "failed", "metadata": {"page_count": 2}, "error": "ocr_quality_low"},
            "free.pdf": {"status": "failed", "metadata": {}, "error": f"file not found: /tmp/{MARK}.pdf"},
        })
        report = _run_files(_files(tmp_path, *names), names, processor)
        assert MARK not in report
        assert ("file doc=1 group=F matches=1 pages=none len=0-12k proc_sec=0 processor-failed "
                "error=ValueError") in report
        assert ("file doc=2 group=F matches=1 pages=2 len=0-12k proc_sec=0 processor-failed "
                "error=ocr_quality_low") in report
        assert "processor-failed error=other" in report
        assert "total overall documents=0" in report

    def test_reps_are_honoured(self, tmp_path):
        calls: list[str] = []

        async def extract(_body, _lang, _pages=None):
            calls.append("new")
            return _arm([])

        processor = _Processor()
        report = _run_files(_files(tmp_path, "a.pdf"), ["a.pdf"], processor, extract, reps=3)
        assert calls == ["new"] * 3 and len(processor.paths) == 1   # processed once, measured thrice
        assert "total overall documents=3" in report

    def test_dry_run_checks_the_files_and_processes_nothing(self, tmp_path):
        processor = _Processor()
        report = _run_files(_files(tmp_path, "a.pdf"), ["a.pdf", "b.pdf"], processor, dry_run=True)
        assert processor.paths == []
        assert "selection requested=2 matches=1" in report and "dry-run nothing-was-called" in report

    def test_no_database_session_is_ever_opened(self, tmp_path, monkeypatch):
        """File mode runs without the database: the factory is never called,
        and after `forbid_sessions` calling it raises."""
        import services

        fake = SimpleNamespace(AsyncSessionLocal=MagicMock(name="AsyncSessionLocal"))
        original = fake.AsyncSessionLocal
        monkeypatch.setitem(sys.modules, "services.database", fake)
        monkeypatch.setattr(services, "database", fake, raising=False)

        live.forbid_sessions()
        with pytest.raises(RuntimeError):
            fake.AsyncSessionLocal()
        _run_files(_files(tmp_path, "a.pdf"), ["a.pdf", "missing.pdf"], _Processor())
        original.assert_not_called()

    def test_files_dir_needs_a_filenames_file(self, tmp_path):
        proc = subprocess.run([sys.executable, str(_SCRIPT), "--files-dir", str(tmp_path)],
                              capture_output=True, text=True, timeout=60)
        assert proc.returncode == 2 and "--files-dir needs --filenames-file" in proc.stderr


# ---------------------------------------------------------------------------
# Streams: the extraction streams its answer and may stop a loop early
# ---------------------------------------------------------------------------


class _Streamer:
    def __init__(self, text, piece=5):
        self.text, self.piece = text, piece

    async def chat(self, **_kwargs):
        async def gen():
            for i in range(0, len(self.text), self.piece):
                yield SimpleNamespace(message=SimpleNamespace(content=self.text[i:i + self.piece]))
        return gen()


class TestStreams:
    RAW = json.dumps({"facts": [{"kind": "zaehlerstand", "value": "1"}, {"kind": "aussteller", "value": "x"}]})

    def _client(self, text):
        return live.CountingClient(_Streamer(text), parse=_parse, content=lambda r: r.message.content)

    def test_a_stream_read_to_its_end_is_classified_once(self):
        client = self._client(self.RAW)

        async def consume():
            stream = await client.chat(model="m", messages=[])
            return "".join([chunk.message.content async for chunk in stream])

        assert asyncio.run(consume()) == self.RAW
        assert len(client.calls) == 1
        assert (client.calls[0]["answer_json"], client.calls[0]["raw_facts"], client.calls[0]["raw_readings"]) == (1, 2, 1)

    def test_a_stream_stopped_early_is_classified_on_what_arrived(self):
        client = self._client(self.RAW)

        async def consume():
            stream = await client.chat(model="m", messages=[])
            async for _chunk in stream:
                break
            await stream.aclose()

        asyncio.run(consume())
        assert len(client.calls) == 1 and client.calls[0]["call_failed"] == 0
        assert client.calls[0]["answer_salvaged"] + client.calls[0]["answer_unparsed"] == 1

    def test_stalled_windows_are_reported_per_arm(self):
        async def extract(_body, _lang, _pages=None):
            return _arm([_fact("gesamtbetrag", "1")], stalled=1)

        async def baseline(_body, _lang):
            return _arm([], stalled=0)

        report = _run([live.Doc(group="A", chars=8, text="Text")], extract, baseline)
        assert "new_stalled=1" in report and "old_stalled=0" in report


class TestGroundingReport:
    def test_dropped_entries_are_reported_by_reason_and_family_content_free(self):
        async def extract(_body, _lang, _pages=None):
            return _arm([_fact("gesamtbetrag", "1")],
                        dropped=[("ungrounded_value_and_excerpt", "other", f"{MARK}_betrag"),
                                 ("ungrounded_value_no_excerpt", "universal", "zaehlerstand"),
                                 ("ungrounded_value_no_excerpt", "universal", "zaehlerstand")],
                        parts_dropped={"meter_ungrounded": 2})

        report = _run([live.Doc(group="A", chars=8, text="Text")], extract)
        assert "new_kept=1" in report and "ungrounded_value_and_excerpt=1" in report
        assert "ungrounded_value_no_excerpt=2" in report and "meter_ungrounded=2" in report
        assert "zaehlerstand=0/2" in report and "betrag=1/0" in report
        assert MARK not in report                            # the model's label is never printed


class TestWindowSizeReport:
    def test_a_fallback_window_size_is_counted_per_document(self):
        async def extract(_body, _lang, _pages=None):
            return _arm([_fact("gesamtbetrag", "1")], window_size_fallback=1)

        report = _run([live.Doc(group="A", chars=8, text="Text")], extract)
        assert "window_size_fallback=1" in report

    def test_the_window_size_line_is_integers_only(self):
        lines: list[str] = []
        live.Out(lines.append).line("window-size", ("window_chars", 47_500), ("window_size_fallback", 0))
        assert lines == ["window-size window_chars=47500 window_size_fallback=0\n"]


class TestFoldAndInferenceReport:
    def test_folded_kinds_and_inferred_meters_are_reported_as_counts(self):
        async def extract(_body, _lang, _pages=None):
            return _arm([_fact("gesamtbetrag", "1")],
                        reasons={"kind_folded_no_role": 2, "kind_folded_start": 1, "meter_inferred": 3})

        report = _run([live.Doc(group="A", chars=8, text="Text")], extract)
        assert "kind_folded_no_role=2" in report and "kind_folded_start=1" in report
        assert "kind_folded_end=0" in report and "meter_inferred=3" in report
        assert "reading_other=0" in report                  # not mistaken for a reading reason


class TestPageInfo:
    """File mode hands the extractor the processor's `field_pages`, exactly as
    the ingest hook does; the report shows pages and the fallback count."""

    def test_file_mode_passes_the_processor_page_texts(self, tmp_path):
        seen: list = []
        pages = [f"{MARK} eins", f"{MARK} zwei"]

        async def extract(_body, _lang, page_texts=None):
            seen.append(page_texts)
            return _arm([], pages=2)

        process = _Processor({"a.pdf": {"status": "completed", "metadata": {"page_count": 2},
                                      "chunks": [], "field_text": _FILE_TEXT, "field_pages": pages}})
        report = _run_files(_files(tmp_path, "a.pdf"), ["a.pdf"], process, extract=extract)
        assert seen == [pages]
        assert " pages=2 page_info_missing=0 " in report
        assert MARK not in report

    def test_no_page_info_reaches_the_extractor_as_none_and_is_counted(self, tmp_path):
        seen: list = []

        async def extract(_body, _lang, page_texts=None):
            seen.append(page_texts)
            return _arm([], page_info_missing=1)

        report = _run_files(_files(tmp_path, "a.pdf"), ["a.pdf"], _Processor(), extract=extract)
        assert seen == [None]
        assert " pages=0 page_info_missing=1 " in report

    def test_page_texts_that_are_not_strings_are_not_passed(self, tmp_path):
        seen: list = []

        async def extract(_body, _lang, page_texts=None):
            seen.append(page_texts)
            return _arm([])

        process = _Processor({"a.pdf": {"status": "completed", "metadata": {}, "chunks": [],
                                      "field_text": _FILE_TEXT, "field_pages": [1, 2]}})
        _run_files(_files(tmp_path, "a.pdf"), ["a.pdf"], process, extract=extract)
        assert seen == [None]


class TestWindowLines:
    """Per window and per failed call: integers, booleans and fixed words only."""

    STATS = [
        {"page": 0, "overlap_chars": 0, "overlap_table": False, "failed": 0, "meters": 1, "readings": 0,
         "readings_no_meter": 0, "readings_meter_prev_page_only": 0, "readings_meter_in_overlap": 0},
        {"page": 1, "overlap_chars": 42, "overlap_table": True, "failed": 1, "meters": 0, "readings": 3,
         "readings_no_meter": 1, "readings_meter_prev_page_only": 2, "readings_meter_in_overlap": 1},
    ]
    FAILURES = [
        {"error": "NoProgressAbort", "stage": "stream", "reason": "no_progress_server", "sec": 1582,
         "idle_sec": 600, "chunks": 7, "chars": 120},
        {"error": f"{MARK} not a class name", "stage": f"{MARK}", "reason": f"{MARK}", "sec": f"{MARK}",
         "chunks": True},
    ]

    def _report(self):
        async def extract(_body, _lang, _pages=None):
            return _arm([], window_stats=self.STATS, window_failures=self.FAILURES,
                        progress={"stalled_no_entry": 1, "no_progress_retries": 2, "progress_unknown": f"{MARK}"})

        return _run([live.Doc(group="A", chars=100, text="Zaehler Z-1 Stand 1")], extract)

    def test_every_window_and_failure_is_reported(self):
        report = self._report()
        assert ("| window w=2 page=1 overlap_chars=42 overlap_table=yes failed=1 meters=0 readings=3 "
                "readings_no_meter=1 readings_meter_prev_page_only=2 readings_meter_in_overlap=1") in report
        assert ("| window-failed error=NoProgressAbort stage=stream reason=no_progress_server sec=1582 "
                "idle_sec=600 chunks=7 chars=120") in report
        assert ("| progress stalled_no_entry=1 no_progress_retries=2 progress_unknown=0 "
                "progress_unavailable=0") in report
        assert ("| page-breaks overlap_tables=1 win_readings_no_meter=1 win_readings_meter_prev_page_only=2 "
                "win_readings_meter_in_overlap=1 failure_open=0 failure_stream=1 failure_parse=0") in report

    def test_odd_values_become_fixed_words_or_zero(self):
        report = self._report()
        assert "| window-failed error=Exception stage=other reason=other sec=0 idle_sec=0 chunks=0 chars=0" in report
        assert MARK not in report
