"""`bin/measure-meter-facts-live.py` runs over REAL documents — so its report
must not be able to carry content. These tests prove the output rule with
marker strings in every field a model, a document or a database row could
fill, plus the family mapping, the grounding counts and the selection.

Pure: fakes for the extractor and the documents, no database, no model.
"""
import asyncio
import importlib.util
import re
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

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


def _result(facts, **extra):
    base = dict(facts=facts, windows=1, failed_windows=0, language="de", seconds=1.4, error=None)
    return SimpleNamespace(**{**base, **extra})


def _run(docs, extract, **kwargs):
    lines: list[str] = []
    asyncio.run(live.run(docs, extract, live.Out(lines.append),
                         max_windows_total=kwargs.get("budget", 60),
                         count_windows=kwargs.get("count_windows", lambda _text: 1)))
    return "".join(lines)


# ---------------------------------------------------------------------------
# The output rule
# ---------------------------------------------------------------------------


class TestOutputRule:
    def test_no_marker_from_any_field_reaches_the_report(self):
        """Markers in the document text, in every field of the new and of the
        stored facts, in the stated language and in an exception's message and
        arguments. None of them may appear; neither may any digit run of the
        meter id, the reading, the date or the amount."""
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
        stored = [_fact(f"zaehlernummer_{MARK}", f"{MARK}-1122334455", "identifier"),
                  _fact(f"aussteller_{MARK}", f"{MARK} GmbH")]

        async def extract(body, lang):
            if MARK + "-boom" in body:
                raise ValueError(f"{MARK} could not parse 9988776655 in {body!r}")
            return _result(new, language=f"{MARK}-lang", windows=2)

        docs = [live.Doc(group="A", chars=len(text), text=text, stored=stored),
                live.Doc(group="B", chars=30_000, text=f"{MARK}-boom {text}", stored=stored),
                live.Doc(group="C", chars=0, text="  ", stored=stored)]
        report = _run(docs, extract)

        assert MARK not in report and MARK.lower() not in report.lower()
        for digits in ("9988776655", "1122334455", "54321", "54.321", "4711", "4.711", "3141",
                       "2024", "2025", "31.12", "77123"):
            assert digits not in report, digits
        # ... and it is not empty-handed: the counts are there
        assert "doc=1 group=A len=0-12k windows=2 failed=0 lang=other sec=1 error=none" in report
        assert "meters=1 readings=1 norm=1 no_norm=0 own_meter=1" in report
        assert "doc=2 group=B len=24-60k run-failed error=ValueError" in report
        assert "doc=3 group=C len=0-12k empty-text" in report
        assert report.rstrip().endswith("done")

    def test_report_holds_only_fixed_words_and_integers(self):
        """The rule read the other way round: every token of a full report is
        an integer or built from the fixed vocabulary of the script."""
        async def extract(_body, _lang):
            return _result([_fact("zaehlernummer", "X-1", "identifier", "X-1"), _fact(f"{MARK}", "v")])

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
        live.Out(lines.append).line(("doc", 3), ("lang", "de"), ("verbrauch", 2, 5), True,
                                    ("error", live.error_class(KeyError(MARK))))
        assert lines == ["doc=3 lang=de verbrauch=2/5 yes error=KeyError\n"]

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
# Grounding and agreement
# ---------------------------------------------------------------------------

_TEXT = ("Stadtwerke Beispielstadt GmbH\nZählernummer: 1ESY 1100 456789\n"
         "Zählerstand am 01.01.2024: 12.480,0 kWh\nZählerstand am 2024-12-31: 15.912,0 kWh\n"
         "Verbrauch: 3.432,0 kWh\n")


def _grounded_facts():
    meter = "1ESY1100456789"
    return [
        _fact("zaehlernummer", "1ESY 1100 456789", "identifier", meter),
        _reading("12.480,0", meter=meter, unit="kWh", reading_date=date(2024, 1, 1), role="start"),
        _reading("15.912,0", meter=meter, unit="kWh", reading_date=date(2024, 12, 31), role="end"),
        _fact("verbrauch_strom", "3.432,0 kWh"),
    ]


class TestMeasure:
    def test_everything_printed_in_the_text_is_grounded(self):
        row = live.measure(_TEXT, _grounded_facts(), [])
        assert (row["meters"], row["readings"], row["norm"], row["no_norm"], row["own_meter"]) == (1, 2, 2, 0, 2)
        assert (row["grounded_meters"], row["grounded_values"]) == (1, 2)
        assert (row["dates_found"], row["dates_stated"]) == (2, 2)     # dd.mm.yyyy and ISO
        assert (row["ungrounded_meters"], row["ungrounded_readings"]) == (0, 0)

    def test_whitespace_and_case_do_not_matter(self):
        text = _TEXT.replace("1ESY 1100 456789", "1esy1100 4567 89").replace("12.480,0", "12.480, 0")
        row = live.measure(text, _grounded_facts(), [])
        assert (row["grounded_meters"], row["grounded_values"]) == (1, 2)

    def test_what_is_not_in_the_text_is_ungrounded(self):
        """Negative control: an invented meter, an invented reading, an invented
        date — each counted, none grounded."""
        facts = [
            _fact("zaehlernummer", "9ZZZ0000000001", "identifier", "9ZZZ0000000001"),
            _reading("77.777,7", meter="9ZZZ0000000001", unit="kWh",
                     reading_date=date(2023, 6, 30), role="end"),
            _reading("12.480,0", meter="1ESY1100456789", unit="kWh",
                     reading_date=date(2024, 1, 1), role="start"),
        ]
        row = live.measure(_TEXT, facts, [])
        assert (row["meters"], row["grounded_meters"], row["ungrounded_meters"]) == (1, 0, 1)
        assert (row["readings"], row["grounded_values"], row["ungrounded_readings"]) == (2, 1, 1)
        assert (row["dates_found"], row["dates_stated"]) == (1, 2)
        assert row["own_meter"] == 1               # the second reading names a meter without a number fact

    def test_a_date_printed_in_words_is_not_found(self):
        """The stated limit: only ISO and dd.mm.yyyy are looked for."""
        facts = [_reading("2,345", meter="G4", reading_date=date(2024, 5, 31), role="end")]
        row = live.measure("Latest reading on 31 May 2024: 2,345 m3 - meter G4", facts, [])
        assert (row["grounded_values"], row["dates_found"], row["dates_stated"]) == (1, 0, 1)

    def test_reading_without_normalized_form_is_counted_apart(self):
        facts = [_fact("zaehlerstand", "12.480,0", normalized=None)]
        row = live.measure(_TEXT, facts, [])
        assert (row["readings"], row["norm"], row["no_norm"], row["grounded_values"]) == (1, 0, 1, 1)

    def test_agreement_with_the_stored_meter_numbers(self):
        stored = [_fact("zaehlernummer_strom", "1ESY 1100 456789", "identifier"),
                  _fact("zaehlernummer_gas", "7GMT0098765", "identifier"),
                  _fact("kundennummer", "60031942", "identifier")]
        facts = [*_grounded_facts(), _fact("zaehlernummer", "8NEW111", "identifier", "8NEW111")]
        row = live.measure(_TEXT, facts, stored)
        assert (row["stored_meters"], row["refound"], row["new_ids"]) == (2, 1, 1)

    def test_families_stored_against_new(self):
        stored = [_fact("verbrauch_strom", "3.432,0 kWh"), _fact("arbeitspreis", "34,10 ct"),
                  _fact("grundpreis", "142,80 EUR"), _fact("aussteller", "Stadtwerke Beispielstadt GmbH"),
                  _fact("zaehlerstand_alt", "12.480,0 kWh")]
        row = live.measure(_TEXT, _grounded_facts(), stored)
        assert row["old_families"]["preis"] == 2 and row["new_families"]["preis"] == 0
        assert row["old_families"]["verbrauch"] == row["new_families"]["verbrauch"] == 1
        # preis and aussteller are below; the meter families never count here
        assert row["families_new_below_stored"] == 2
        assert live.measure(_TEXT, _grounded_facts(), [])["families_new_below_stored"] == 0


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

    @pytest.mark.parametrize("chars,expected", [
        (0, "0-12k"), (12_000, "0-12k"), (12_001, "12-24k"), (24_000, "12-24k"),
        (24_001, "24-60k"), (60_000, "24-60k"), (60_001, "60k+"),
    ])
    def test_length_buckets(self, chars, expected):
        assert live.bucket(chars) == expected


class TestBudget:
    def test_run_stops_before_the_document_that_exceeds_the_budget(self):
        calls: list[int] = []

        async def extract(body, _lang):
            calls.append(len(body))
            return _result([], windows=3)

        docs = [live.Doc(group="B", chars=30_000, text="x" * 10) for _ in range(4)]
        report = _run(docs, extract, budget=7, count_windows=lambda _text: 3)
        assert len(calls) == 2
        assert "window-budget-reached windows_used=6 budget=7 not_run=2" in report
        assert "model-calls windows_used=6 budget=7" in report
        assert "total overall documents=2 windows=6" in report

    def test_closing_line_carries_the_three_numbers(self):
        async def extract(_body, _lang):
            return _result([_fact("zaehlernummer", "9ZZZ1", "identifier", "9ZZZ1"),
                            _reading("77.777,7", meter="9ZZZ1", role="end")])

        stored = [_fact("verbrauch_strom", "3.432,0 kWh")]
        docs = [live.Doc(group="A", chars=len(_TEXT), text=_TEXT, stored=stored) for _ in range(2)]
        report = _run(docs, extract)
        assert "DECIDES ungrounded_meters=2 ungrounded_readings=2 families_new_below_stored=2" in report
