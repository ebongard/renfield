"""`bin/measure-meter-facts.py` scores a model run against invented fixture
documents. These tests prove the fixture and the keep scorer, not the model:
every keep family is reachable from its fixture text, the meter exchange pins
its consumption total AND the consumption per meter, and the scorer catches the
misspelled total a measured run produced (`gesamterbrauch`, 4 of 4 reps).

Pure: no model, no database.
"""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from services.schicht_a_extractor import ExtractedFact

pytestmark = [pytest.mark.unit]

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "bin" / "measure-meter-facts.py"
_CASES = _ROOT / "bin" / "extraction-cases" / "meter-documents.json"

_spec = importlib.util.spec_from_file_location("measure_meter_facts", _SCRIPT)
mmf = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mmf
_spec.loader.exec_module(mmf)


def _cases() -> list[dict]:
    return json.loads(_CASES.read_text(encoding="utf-8"))["cases"]


def _case(case_id: str) -> dict:
    return next(c for c in _cases() if c["id"] == case_id)


def _unreachable(case: dict) -> list[str]:
    """Keep families none of whose value variants is printed in the text."""
    text = mmf._words(mmf.build_text(case))
    return [family["family"] for family in case.get("keep", [])
            if not any(mmf._words(value) in text for value in family["value"])]


def _fact(kind: str, value: str, category: str = "universal", **extra) -> ExtractedFact:
    return ExtractedFact(category=category, kind=kind, value=value, excerpt=value, **extra)


def _meter_exchange_facts(total_kind: str, *, consumption: bool = True) -> list[ExtractedFact]:
    """The facts of the `zaehlerwechsel` fixture as the measured run7 answer
    carried them, with the total under `total_kind`."""
    facts = [
        _fact("aussteller", "Stadtwerke Beispielstadt GmbH"),
        _fact("rechnungsdatum", "20.01.2025"),
        _fact("gesamtbetrag", "1.930,22", amount_value="1930.22", amount_currency="EUR"),
        _fact("zaehlernummer", "1ESY1100111222", category="identifier"),
        _fact("zaehlernummer", "1ESY1100999888", category="identifier"),
        _fact("zaehlerstand", "20.150,0"),
        _fact("zaehlerstand", "22.870,5"),
        _fact("zaehlerstand", "0,0"),
        _fact("zaehlerstand", "2.640,3"),
    ]
    if consumption:
        facts += [
            _fact("verbrauch_strom_alt", "2.720,5"),
            _fact("verbrauch_strom_neu", "2.640,3"),
            _fact(total_kind, "5.360,8"),
        ]
    return facts


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["id"])
def test_every_keep_value_is_printed_in_its_fixture(case):
    assert _unreachable(case) == []


def test_unreachable_keep_value_is_reported():
    """Negative control for the reachability helper: a value the text does
    not print is reported, a printed one is not."""
    case = {"text": ["Verbrauch: 1.234,5 kWh"],
            "keep": [{"family": "printed", "label": [], "value": ["1.234,5"]},
                     {"family": "not printed", "label": [], "value": ["9.876,5"]}]}
    assert _unreachable(case) == ["not printed"]


def test_meter_exchange_pins_total_and_per_meter_consumption():
    keep = {family["family"]: family["value"] for family in _case("zaehlerwechsel")["keep"]}
    assert keep["consumption total"] == ["5.360,8"]
    assert keep["consumption old meter"] == ["2.720,5"]
    assert keep["consumption new meter"] == ["2.640,3"]


def test_keep_scorer_misses_the_misspelled_total():
    """The recorded failure: run7 wrote the total as `gesamterbrauch`."""
    verdict = mmf.score_keep(_case("zaehlerwechsel"), _meter_exchange_facts("gesamterbrauch"))
    assert verdict["missing"] == ["consumption total"]


def test_keep_scorer_finds_the_convention_labels():
    case = _case("zaehlerwechsel")
    verdict = mmf.score_keep(case, _meter_exchange_facts("verbrauch_strom_gesamt"))
    assert verdict == {"found": len(case["keep"]), "expected": len(case["keep"]), "missing": [],
                       "misnamed": []}


def test_keep_scorer_reports_the_compound_total_label():
    """`gesamtverbrauch` carries the printed total, so the lenient check finds
    it -- the strict one reports it is not the convention label."""
    verdict = mmf.score_keep(_case("zaehlerwechsel"), _meter_exchange_facts("gesamtverbrauch"))
    assert verdict["missing"] == []
    assert verdict["misnamed"] == [
        "consumption total: gesamtverbrauch (expected verbrauch_strom_gesamt)"]


def test_keep_scorer_reports_swapped_meter_labels():
    """The old meter's consumption under `_neu` and the new one's under `_alt`:
    both values are found, both labels are wrong."""
    facts = [f for f in _meter_exchange_facts("verbrauch_strom_gesamt")
             if f.kind not in ("verbrauch_strom_alt", "verbrauch_strom_neu")]
    facts += [_fact("verbrauch_strom_neu", "2.720,5"), _fact("verbrauch_strom_alt", "2.640,3")]
    verdict = mmf.score_keep(_case("zaehlerwechsel"), facts)
    assert verdict["missing"] == []
    assert verdict["misnamed"] == [
        "consumption old meter: verbrauch_strom_neu (expected verbrauch_strom_alt)",
        "consumption new meter: verbrauch_strom_alt (expected verbrauch_strom_neu)",
    ]


def test_keep_scorer_label_check_is_off_without_a_kind():
    """A family without `kind` stays lenient: any label substring is fine."""
    case = {"keep": [{"family": "consumption", "label": ["verbrauch"], "value": ["1.234,5"]}]}
    verdict = mmf.score_keep(case, [_fact("stromverbrauch", "1.234,5 kWh")])
    assert verdict == {"found": 1, "expected": 1, "missing": [], "misnamed": []}


def test_meter_reading_cannot_stand_in_for_consumption():
    """The new meter's end reading prints the same number as its consumption
    (it starts at 0,0); only a consumption fact may satisfy the family."""
    verdict = mmf.score_keep(_case("zaehlerwechsel"),
                             _meter_exchange_facts("verbrauch_strom_gesamt", consumption=False))
    assert "consumption new meter" in verdict["missing"]
    assert "consumption old meter" in verdict["missing"]


# ---------------------------------------------------------------------------
# The convention labels through the real mapping, the scorer and the script
# ---------------------------------------------------------------------------

_MEDIA = ("strom", "gas", "wasser", "waerme")
_CONVENTION_LABELS = [f"verbrauch_{medium}{suffix}" for medium in _MEDIA
                      for suffix in ("", "_alt", "_neu", "_gesamt")]


@pytest.mark.parametrize("label", _CONVENTION_LABELS)
def test_convention_label_survives_the_mapping_unchanged(label):
    """Every label the prompt's consumption line can produce fits the 32-char
    kind column and is NOT folded into a meter kind: `fold_meter_kind` folds
    only `zaehlerstand_*` / `zaehlernummer_*`, so `_alt` / `_neu` on a
    consumption label must pass through as the model wrote it."""
    from services.meter_facts import fold_meter_kind
    from services.schicht_a_extractor import _facts_from_payload

    assert len(label) <= 32
    assert fold_meter_kind(label) == (label, None, None)
    facts = _facts_from_payload({"facts": [
        {"category": "amount", "kind": label.upper(), "value": "1.234,5 kWh",
         "excerpt": "Verbrauch: 1.234,5 kWh"}]})
    assert [(f.kind, f.category, f.normalized_value) for f in facts] == [(label, "universal", None)]


def test_meter_suffix_is_folded_negative_control():
    """Negative control for the test above: the same `_alt` suffix on a meter
    reading IS folded, so the invariance check can fail."""
    from services.meter_facts import METER_READING_KIND, fold_meter_kind

    assert fold_meter_kind("zaehlerstand_alt")[0] == METER_READING_KIND
    assert fold_meter_kind("zaehlerstand_alt_ende")[0] == METER_READING_KIND


def test_keep_scorer_needs_the_printed_value_not_only_the_label():
    """A consumption total under the convention label but with a value the
    document does not print (e.g. a sum the model computed wrongly) is not
    the family."""
    facts = [f for f in _meter_exchange_facts("verbrauch_strom_gesamt")
             if f.kind != "verbrauch_strom_gesamt"]
    facts.append(_fact("verbrauch_strom_gesamt", "5.360,9"))
    verdict = mmf.score_keep(_case("zaehlerwechsel"), facts)
    assert verdict["missing"] == ["consumption total"]


def test_keep_scorer_reads_the_amount_and_empty_labels():
    """The total amount counts through `amount_value` alone; a family without
    labels (issuer) matches any kind."""
    case = {"keep": [{"family": "total amount", "label": ["betrag"], "value": ["1.930,22"]},
                     {"family": "issuer", "label": [], "value": ["Stadtwerke Beispielstadt"]}]}
    facts = [_fact("rechnungsbetrag", "siehe unten", amount_value="1930.22"),
             _fact("absender", "Stadtwerke Beispielstadt GmbH")]
    assert mmf.score_keep(case, facts)["missing"] == []
    assert mmf.score_keep(case, facts[:1])["missing"] == ["issuer"]


def test_score_counts_the_four_readings_and_no_drift():
    """`score` over the meter-exchange facts as the mapping makes them: the
    consumption labels are not counted as drifted meter labels."""
    from services.schicht_a_extractor import _facts_from_payload

    facts = _facts_from_payload(json.loads(_answer("verbrauch_strom_gesamt")))
    verdict = mmf.score(_case("zaehlerwechsel"), facts)
    assert verdict["meters"] == [2, 2]
    assert verdict["readings"] == [4, 4]
    assert (verdict["date"], verdict["role"], verdict["unit"]) == (4, 4, 4)
    assert verdict["missing"] == [] and verdict["extra"] == []
    assert verdict["drifted"] == [] and verdict["no_norm"] == 0


def test_score_reports_drift_missing_and_extra_readings():
    """Negative control for `score`: a reading of an unknown meter, a missing
    reading and a label outside the fixed kinds are all reported."""
    facts = [_fact("zaehlernummer", "1ESY1100111222", category="identifier",
                   normalized_value="1ESY1100111222"),
             _fact("zaehlerstandsdifferenz", "2.720,5")]
    verdict = mmf.score(_case("zaehlerwechsel"), facts)
    assert verdict["meters"] == [1, 2]
    assert verdict["readings"] == [0, 4]
    assert len(verdict["missing"]) == 4
    assert verdict["drifted"] == ["zaehlerstandsdifferenz"]


def test_other_facts_skip_meter_labels_and_key_obligations_by_date():
    from datetime import date

    facts = [_fact("zaehlerstand", "0,0"),
             _fact("verbrauch_strom_gesamt", "5.360,8 kWh"),
             ExtractedFact(category="obligation", kind="zahlung", value="bis 10.02.",
                           obligation_date=date(2025, 2, 10))]
    assert mmf.other_facts(facts) == {("verbrauch_strom_gesamt", "53608kwh"),
                                      ("zahlung", "2025-02-10")}
    dumped = mmf._dump(facts)
    assert dumped[2]["obligation_date"] == "2025-02-10" and dumped[0]["amount_value"] is None
    assert mmf._pair([5, 6]) == "5/6"
    assert mmf.as_rows(facts[:1])[0] == {"id": 0, "document_id": 0, "category": "universal",
                                         "kind": "zaehlerstand", "value": "0,0",
                                         "normalized_value": None}


def test_build_text_fills_up_to_the_requested_length():
    case = {"text": ["Kopf", "{{FILLER}}", "Fuss"],
            "filler": {"sentences": ["Satz eins.", "Satz zwei."], "min_chars_before": 200}}
    text = mmf.build_text(case)
    assert text.startswith("Kopf\n1. Erläuterung\n") and text.endswith("Fuss\n")
    assert text.index("Fuss") >= 200


def _reading(value: str, meter: str, date: str, role: str, excerpt: str) -> dict:
    return {"category": "other", "kind": "zaehlerstand", "value": value, "meter": meter,
            "reading_date": date, "role": role, "unit": "kWh", "medium": "strom",
            "excerpt": excerpt}


def _answer(total_kind: str) -> str:
    """A model answer for the `zaehlerwechsel` fixture as the prompt asks for
    it, with the total under `total_kind`; every excerpt is printed in the
    fixture so grounding keeps it."""
    old, new = "1ESY1100111222", "1ESY1100999888"
    facts = [
        {"category": "party", "kind": "aussteller", "value": "Stadtwerke Beispielstadt GmbH",
         "excerpt": "Stadtwerke Beispielstadt GmbH"},
        {"category": "date", "kind": "rechnungsdatum", "value": "20.01.2025",
         "excerpt": "Rechnungsdatum: 20.01.2025"},
        {"category": "amount", "kind": "rechnungsbetrag", "value": "1.930,22 EUR",
         "amount": {"value": "1930.22", "currency": "EUR"},
         "excerpt": "Rechnungsbetrag brutto: 1.930,22 EUR"},
        {"category": "identifier", "kind": "zaehlernummer", "value": old,
         "excerpt": f"Alter Zähler Nr. {old}"},
        {"category": "identifier", "kind": "zaehlernummer", "value": new,
         "excerpt": f"Neuer Zähler Nr. {new}"},
        _reading("20.150,0", old, "2024-01-01", "start", "Anfangsstand 01.01.2024: 20.150,0 kWh"),
        _reading("22.870,5", old, "2024-06-14", "end", "Endstand bei Ausbau 14.06.2024: 22.870,5 kWh"),
        _reading("0,0", new, "2024-06-14", "start", "Anfangsstand bei Einbau 14.06.2024: 0,0 kWh"),
        _reading("2.640,3", new, "2024-12-31", "end", "Endstand 31.12.2024: 2.640,3 kWh"),
        {"category": "amount", "kind": "verbrauch_strom_alt", "value": "2.720,5 kWh",
         "excerpt": "Verbrauch: 2.720,5 kWh"},
        {"category": "amount", "kind": "verbrauch_strom_neu", "value": "2.640,3 kWh",
         "excerpt": "Verbrauch: 2.640,3 kWh"},
        {"category": "amount", "kind": total_kind, "value": "5.360,8 kWh",
         "excerpt": "Gesamtverbrauch: 5.360,8 kWh"},
    ]
    return json.dumps({"document_language": "de", "obligations": [], "facts": facts},
                      ensure_ascii=False)


@pytest.fixture
def offline_extractor(monkeypatch):
    """The real extractor with a model name and no context probe: windows at
    the fallback size, the answer from the test's Recorder."""
    from services import schicht_a_extractor as S
    from utils.config import settings

    monkeypatch.setattr(settings, "schicht_a_extraction_model", "fixture-model")

    async def _no_context(_model):
        return None

    monkeypatch.setattr(S, "_server_slot_context", _no_context)


def _recorder(reply: str):
    import _llm_quality_bench as bench

    return bench.Recorder(None, dry_reply=reply)


def test_run_current_maps_the_answer_through_the_extractor(offline_extractor):
    case = _case("zaehlerwechsel")
    run = asyncio.run(mmf.run_current(case, mmf.build_text(case),
                                      _recorder(_answer("verbrauch_strom_gesamt"))))
    assert run["error"] is None and run["calls"] == 1 and run["language"] == "de"
    assert run["window_size_fallback"] == 1
    kinds = {f.kind for f in run["facts"]}
    assert {"verbrauch_strom_alt", "verbrauch_strom_neu", "verbrauch_strom_gesamt"} <= kinds
    assert mmf.score_keep(case, run["facts"])["missing"] == []


def test_run_current_reports_an_unusable_answer(offline_extractor):
    case = _case("zaehlerwechsel")
    run = asyncio.run(mmf.run_current(case, mmf.build_text(case), _recorder("kein json")))
    assert run["facts"] == [] and run["error"]


def test_run_baseline_swaps_the_old_prompt_for_one_call_only(offline_extractor):
    from services.prompt_manager import prompt_manager

    original = prompt_manager.get
    baseline = {"de": {"system": "ALTER PROMPT"}}
    recorder = _recorder(_answer("gesamtverbrauch"))
    case = _case("zaehlerwechsel")
    run = asyncio.run(mmf.run_baseline(case, mmf.build_text(case), recorder, baseline))
    assert prompt_manager.get == original
    assert run["error"] is None
    assert recorder.calls[0]["messages"][0]["content"] == "ALTER PROMPT"
    verdict = mmf.score_keep(case, run["facts"])
    assert verdict["missing"] == []
    assert verdict["misnamed"] == [
        "consumption total: gesamtverbrauch (expected verbrauch_strom_gesamt)"]


def _run_main(monkeypatch, capsys, tmp_path, reply: str, *extra: str):
    import _llm_quality_bench as bench

    from utils import llm_client

    class _CannedRecorder(bench.Recorder):
        def __init__(self, _client=None, **kwargs):
            super().__init__(None, **{**kwargs, "dry_reply": reply})

        def reset(self, dry_reply=None):
            super().reset()

    monkeypatch.setattr(bench, "Recorder", _CannedRecorder)
    monkeypatch.setattr(bench, "quiet_backend_logs", lambda _verbose: None)
    monkeypatch.setattr(bench, "pin_endpoint", lambda url, model: "openai" if url else "dry-run")
    monkeypatch.setattr(bench, "endpoint_banner", lambda *_args: "banner")
    monkeypatch.setattr(llm_client, "get_default_client", lambda: object())
    out = tmp_path / "run.json"
    monkeypatch.setattr(sys, "argv", ["measure-meter-facts.py", "--case", "zaehlerwechsel",
                                      "--json-out", str(out), *extra])
    assert asyncio.run(mmf.main()) == 0
    return capsys.readouterr().out, out


def test_main_reports_every_family_found_for_the_convention(offline_extractor, monkeypatch,
                                                           capsys, tmp_path):
    """The whole script over the fixture with an answer in the convention:
    keep 6/6 for the current and the old arm, no 'NOT found' note."""
    out, json_out = _run_main(monkeypatch, capsys, tmp_path, _answer("verbrauch_strom_gesamt"),
                              "--url", "http://fixture.invalid/v1", "--model", "m", "--reps", "1")
    assert "6/6 (old 6)" in out
    assert "NOT found" not in out
    assert "NOT under the convention label" not in out
    job = json.loads(json_out.read_text(encoding="utf-8"))["jobs"][0]
    assert job["verdict"]["keep"]["missing"] == []
    assert job["verdict"]["keep"]["misnamed"] == []
    assert job["verdict"]["readings"] == [4, 4]


def test_main_reports_the_misspelled_total(offline_extractor, monkeypatch, capsys, tmp_path):
    """Negative control, the recorded eval line: `gesamterbrauch` makes the
    script print the 'NON-meter family NOT found' note for the total."""
    out, _ = _run_main(monkeypatch, capsys, tmp_path, _answer("gesamterbrauch"),
                       "--url", "http://fixture.invalid/v1", "--model", "m", "--reps", "1",
                       "--no-baseline")
    assert "NON-meter family NOT found: ['consumption total']" in out
    assert "5/6" in out


def test_main_reports_the_compound_total_label(offline_extractor, monkeypatch, capsys, tmp_path):
    """Negative control for the label check in the script: `gesamtverbrauch`
    counts as found (6/6) and is flagged with `!` and a note."""
    out, _ = _run_main(monkeypatch, capsys, tmp_path, _answer("gesamtverbrauch"),
                       "--url", "http://fixture.invalid/v1", "--model", "m", "--reps", "1",
                       "--no-baseline")
    assert "6/6 !" in out
    assert ("found, but NOT under the convention label: "
            "['consumption total: gesamtverbrauch (expected verbrauch_strom_gesamt)']") in out


def test_main_dry_run_calls_nothing(offline_extractor, monkeypatch, capsys, tmp_path):
    out, json_out = _run_main(monkeypatch, capsys, tmp_path, '{"obligations": [], "facts": []}',
                              "--dry-run")
    assert "zaehlerwechsel:" in out and "6 non-meter famil(ies) to keep" in out
    assert "nothing was called" in out
    assert not json_out.exists()
