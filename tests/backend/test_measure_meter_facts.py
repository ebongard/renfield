"""`bin/measure-meter-facts.py` scores a model run against invented fixture
documents. These tests prove the fixture and the keep scorer, not the model:
every keep family is reachable from its fixture text, the meter exchange pins
its consumption total AND the consumption per meter, and the scorer catches the
misspelled total a measured run produced (`gesamterbrauch`, 4 of 4 reps).

Pure: no model, no database.
"""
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
    assert verdict == {"found": len(case["keep"]), "expected": len(case["keep"]), "missing": []}


def test_meter_reading_cannot_stand_in_for_consumption():
    """The new meter's end reading prints the same number as its consumption
    (it starts at 0,0); only a consumption fact may satisfy the family."""
    verdict = mmf.score_keep(_case("zaehlerwechsel"),
                             _meter_exchange_facts("verbrauch_strom_gesamt", consumption=False))
    assert "consumption new meter" in verdict["missing"]
    assert "consumption old meter" in verdict["missing"]
