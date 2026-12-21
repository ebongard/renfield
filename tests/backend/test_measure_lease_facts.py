"""`bin/measure-lease-facts.py` scores a model run against invented lease
documents. These tests prove the fixtures and the scorer, not the model: every
expected value is printed in its fixture, an answer in the convention scores
complete, and the scorer reports a lease record on a document that is no lease.

No model, no database. All names and values are invented.
"""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "bin" / "measure-lease-facts.py"
_CASES = _ROOT / "bin" / "extraction-cases" / "lease-documents.json"

_spec = importlib.util.spec_from_file_location("measure_lease_facts", _SCRIPT)
mlf = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mlf
_spec.loader.exec_module(mlf)


def _cases() -> list[dict]:
    return json.loads(_CASES.read_text(encoding="utf-8"))["cases"]


def _case(case_id: str) -> dict:
    return next(c for c in _cases() if c["id"] == case_id)


def test_fixtures_hold_lease_cases_and_negative_controls():
    leases = [c for c in _cases() if c["expect"]["lease"]]
    controls = [c for c in _cases() if not c["expect"]["lease"]]
    assert leases and controls


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["id"])
def test_every_keep_value_is_printed_in_its_fixture(case):
    text = mlf._words(mlf.build_text(case))
    assert [f["family"] for f in case["keep"]
            if not any(mlf._words(v) in text for v in f["value"])] == []


@pytest.mark.parametrize("case", [c for c in _cases() if c["expect"]["lease"]], ids=lambda c: c["id"])
def test_every_expected_party_is_printed_in_its_fixture(case):
    text = mlf._squish(mlf.build_text(case))
    assert all(mlf._squish(name) in text for name, _role in case["expect"]["parties"])


def _entry(kind, value, excerpt, category="other", **extra):
    return {"category": category, "kind": kind, "value": value, "excerpt": excerpt, **extra}


def _lease_answer() -> str:
    """The `mietvertrag-wohnung` fixture answered as the block asks; every
    excerpt is printed in the fixture so grounding keeps it."""
    facts = [
        _entry("mietvertrag_partei", "Erika Beispiel", "Erika Beispiel, Musterweg 5", "party", role="vermieter"),
        _entry("mietvertrag_partei", "Max Muster", "Max Muster und Moritz Muster", "party", role="mieter"),
        _entry("mietvertrag_partei", "Moritz Muster", "Max Muster und Moritz Muster", "party", role="mieter"),
        _entry("mietobjekt", "Wohnung Nr. 3 im 2. OG", "Vermietet wird die Wohnung Nr. 3 im 2. OG",
               unit_label="Nr. 3", floor="2. OG"),
        _entry("wohnflaeche", "72,5 m²", "Die Wohnfläche beträgt 72,5 m²", area_sqm=72.5, scope="wohnung"),
        _entry("mietbeginn", "01.03.2019", "Das Mietverhältnis beginnt am 01.03.2019", "date",
               date="2019-03-01"),
        _entry("personenzahl", "2 Personen", "Die Wohnung wird von 2 Personen bewohnt"),
        _entry("vorauszahlung", "150,00 EUR", "in Höhe von 150,00 EUR", "amount",
               amount={"value": 150, "currency": "EUR"}, art="betriebskosten"),
        _entry("vorauszahlung", "85,00 EUR", "Warmwasserkosten in Höhe von 85,00 EUR", "amount",
               amount={"value": 85, "currency": "EUR"}, art="heizkosten"),
        _entry("umlage_betriebskosten", "§ 2 Nr. 1 bis 3, 8 und 17 BetrKV",
               "Umgelegt werden die Betriebskosten nach § 2 Nr. 1 bis 3, 8 und 17 BetrKV",
               scope="liste", items=["1-3", 8, 17]),
        _entry("heizkosten_verbrauchsanteil", "70 %", "zu 70 % nach Verbrauch", part="heizung"),
        _entry("nettokaltmiete", "640,00 EUR", "Die Nettokaltmiete beträgt monatlich 640,00 EUR", "amount",
               amount={"value": 640, "currency": "EUR"}),
        _entry("kaution", "1.920,00 EUR", "Mietsicherheit von 1.920,00 EUR", "amount",
               amount={"value": 1920, "currency": "EUR"}),
        _entry("vertragsdatum", "15.01.2019", "Beispielstadt, den 15.01.2019", "date"),
    ]
    return json.dumps({"document_language": "de", "obligations": [], "facts": facts}, ensure_ascii=False)


@pytest.fixture
def offline_extractor(monkeypatch):
    from services import schicht_a_extractor as S
    from utils.config import settings

    monkeypatch.setattr(settings, "schicht_a_extraction_model", "fixture-model")
    monkeypatch.setattr(settings, "schicht_a_lease_facts_enabled", False)

    async def _no_context(_model):
        return None

    monkeypatch.setattr(S, "_server_slot_context", _no_context)
    monkeypatch.setattr(S, "_default_progress_source", lambda: None)


def _recorder(reply: str):
    import _llm_quality_bench as bench

    return bench.Recorder(None, dry_reply=reply)


def test_an_answer_in_the_convention_scores_complete(offline_extractor):
    from utils.config import settings

    case = _case("mietvertrag-wohnung")
    run = asyncio.run(mlf.run_once(case, mlf.build_text(case), _recorder(_lease_answer()), lease_on=True))
    assert settings.schicht_a_lease_facts_enabled is False          # restored after the run
    assert run["error"] is None and run["calls"] == 1
    verdict = mlf.score(case, run["facts"])
    for cls in mlf.CLASSES:
        assert verdict[cls][0] == verdict[cls][1], (cls, verdict)
    assert verdict["missing"] == [] and verdict["extra"] == [] and verdict["skipped"] == 0
    assert mlf.score_keep(case, run["facts"])["missing"] == []


def test_the_same_answer_with_the_flag_off_yields_no_lease_records(offline_extractor):
    """Negative control: off, the mapping keeps no normalized form, so the read
    end finds no area, date, persons or amount."""
    case = _case("mietvertrag-wohnung")
    run = asyncio.run(mlf.run_once(case, mlf.build_text(case), _recorder(_lease_answer()), lease_on=False))
    verdict = mlf.score(case, run["facts"])
    assert verdict["areas"] == [0, 1] and verdict["starts"] == [0, 1] and verdict["prepayments"] == [0, 2]
    assert "areas: 72.5" in verdict["missing"]


def test_lease_records_on_a_document_that_is_no_lease_are_reported(offline_extractor):
    case = _case("nebenkostenabrechnung-kein-mietvertrag")
    reply = json.dumps({"document_language": "de", "facts": [
        _entry("wohnflaeche", "72,5 m²", "Ihre Wohnfläche: 72,5 m²", area_sqm=72.5),
        _entry("vorauszahlungen", "1.800,00 EUR", "Ihre Vorauszahlungen (12 x 150,00 EUR)", "amount"),
    ]})
    run = asyncio.run(mlf.run_once(case, mlf.build_text(case), _recorder(reply), lease_on=True))
    verdict = mlf.score(case, run["facts"])
    # The model broke the condition; the read end refuses the record (no lease
    # anchor) and the script reports it as gated, not as a lease record.
    assert verdict["extra"] == [] and verdict["not_a_lease"] == 1
    assert verdict["drifted"] == ["vorauszahlungen"]


def test_prepayment_matching_checks_valid_from_only_where_the_fixture_prints_one():
    assert mlf._matches("prepayments", ["1.00", "gesamt", None], ["1.00", "gesamt", "2024-01-01"])
    assert not mlf._matches("prepayments", ["1.00", "gesamt", "2024-07-01"], ["1.00", "gesamt", "2024-01-01"])
    assert not mlf._matches("prepayments", ["1.00", "gesamt", None], ["1.00", "pauschale", None])


def test_other_facts_skip_lease_kinds_and_key_obligations_by_date():
    from datetime import date

    from services.schicht_a_extractor import ExtractedFact

    facts = [ExtractedFact(category="universal", kind="mietbeginn", value="01.03.2019"),
             ExtractedFact(category="universal", kind="kaution", value="1.920,00 EUR"),
             ExtractedFact(category="obligation", kind="zahlung", value="x", obligation_date=date(2024, 3, 31))]
    assert mlf.other_facts(facts) == {("kaution", "192000eur"), ("zahlung", "2024-03-31")}


def test_block_cost_is_positive_and_leaves_the_flag_as_it_was(offline_extractor):
    from utils.config import settings

    cost = mlf.block_cost()
    assert cost["de"] > 0 and cost["en"] > 0
    assert settings.schicht_a_lease_facts_enabled is False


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
    monkeypatch.setattr(sys, "argv", ["measure-lease-facts.py", "--json-out", str(out), *extra])
    assert asyncio.run(mlf.main()) == 0
    return capsys.readouterr().out, out


def test_main_reports_a_complete_run_and_the_flag_off_comparison(offline_extractor, monkeypatch,
                                                                capsys, tmp_path):
    out, json_out = _run_main(monkeypatch, capsys, tmp_path, _lease_answer(), "--case", "mietvertrag-wohnung",
                              "--url", "http://fixture.invalid/v1", "--model", "m", "--reps", "1")
    assert "the lease block adds" in out
    assert "3/3 (3)" in out                                   # keep, flag on (flag off)
    assert "NOT found" not in out
    job = json.loads(json_out.read_text(encoding="utf-8"))["jobs"][0]
    assert job["verdict"]["parties"] == [3, 3] and job["verdict"]["extra"] == []
    assert job["off"] is not None


def test_main_reports_lease_records_on_a_control(offline_extractor, monkeypatch, capsys, tmp_path):
    reply = json.dumps({"facts": [_entry("wohnflaeche", "72,5 m²", "Ihre Wohnfläche: 72,5 m²")]})
    out, _ = _run_main(monkeypatch, capsys, tmp_path, reply, "--case", "nebenkostenabrechnung-kein-mietvertrag",
                       "--url", "http://fixture.invalid/v1", "--model", "m", "--reps", "1", "--no-baseline")
    assert "lease kinds the model emitted on a document that is no lease, refused by the read end: 1" in out
    assert "lease records on a document that is no lease" not in out
    assert "NON-lease family NOT found" in out


def test_main_dry_run_calls_nothing(offline_extractor, monkeypatch, capsys, tmp_path):
    out, json_out = _run_main(monkeypatch, capsys, tmp_path, '{"obligations": [], "facts": []}', "--dry-run")
    assert "mietvertrag-wohnung:" in out and "expects 10 lease record(s)" in out
    assert "NO lease (control)" in out
    assert "nothing was called" in out
    assert not json_out.exists()


def test_main_refuses_to_run_without_an_endpoint(offline_extractor, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["measure-lease-facts.py"])
    with pytest.raises(SystemExit):
        asyncio.run(mlf.main())
