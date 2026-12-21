"""`bin/measure-bank-facts.py` scores a model run against invented bank statements.

These tests prove the fixture and the scorer, not the model: every expected
booking and keep value is printed in its fixture, the generated long statement
really holds hundreds of distinct bookings, a correct answer scores full marks
through the REAL extractor, and the scorer catches a wrong sign, a booking on a
document that is no statement, and a lost non-booking fact.

Pure: no model, no database.
"""
import asyncio
import importlib.util
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "bin" / "measure-bank-facts.py"
_CASES = _ROOT / "bin" / "extraction-cases" / "bank-statements.json"

_spec = importlib.util.spec_from_file_location("measure_bank_facts", _SCRIPT)
mbf = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mbf
_spec.loader.exec_module(mbf)


def _cases() -> list[dict]:
    return json.loads(_CASES.read_text(encoding="utf-8"))["cases"]


def _case(case_id: str) -> dict:
    return next(c for c in _cases() if c["id"] == case_id)


def _printed_forms(amount: str, language: str) -> list[str]:
    """How a statement may print the magnitude of an expected amount."""
    value = abs(Decimal(amount))
    whole, cents = f"{value:.2f}".split(".")
    grouped = f"{int(whole):,}"
    if language == "de":
        return [grouped.replace(",", ".") + "," + cents, whole + "," + cents]
    return [grouped + "." + cents, whole + "." + cents]


def _text(case: dict) -> str:
    return "\n".join(mbf.build_pages(case))


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["id"])
def test_every_expected_booking_is_printed_in_its_fixture(case):
    text = _text(case)
    for booking in mbf.expected_bookings(case):
        assert any(form in text for form in _printed_forms(booking["amount"], case["document_language"])), booking
        assert booking["counterparty"] in text, booking


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["id"])
def test_every_keep_value_is_printed_in_its_fixture(case):
    text = mbf._words(_text(case))
    for family in case.get("keep", []):
        assert any(mbf._words(v) in text for v in family["value"]), family["family"]


def test_the_generated_statement_holds_hundreds_of_distinct_bookings():
    case = _case("grosser-auszug")
    pages = mbf.build_pages(case)
    expected = mbf.expected_bookings(case)
    assert len(pages) == 4 and len(expected) == 240
    assert len({(b["date"], b["amount"]) for b in expected}) == 240
    assert sum(1 for b in expected if Decimal(b["amount"]) < 0) == 80
    assert all(len(p) < 12_000 for p in pages)        # one window per page


def test_negative_fixture_expects_no_booking():
    case = _case("rechnung-kein-auszug")
    assert case["negative"] is True and mbf.expected_bookings(case) == []


def test_pages_are_split_at_the_page_mark():
    case = {"text": ["a", mbf.PAGE_MARK, "b", "c"]}
    assert mbf.build_pages(case) == ["a\n", "b\nc\n"]


# ---------------------------------------------------------------------------
# Through the real extractor, with a canned answer
# ---------------------------------------------------------------------------

_LINE_RE = re.compile(r"^(\d\d)\.(\d\d)\.\s+\d\d\.\d\d\.\s+(Gutschrift|Lastschrift|Dauerauftrag) "
                      r"(.+?)\s{2,}([\d.,]+ [SH])$")


def _answer(case: dict, *, flip: bool = False, extra_kind: str | None = None) -> str:
    """The answer the prompt asks for, built from the fixture's own booking
    lines; ``flip`` swaps every S/H mark (the wrong sign)."""
    parties = {b["counterparty"] for b in mbf.expected_bookings(case)}
    facts = [{"category": "party", "kind": "bank", "value": "Beispielbank eG", "excerpt": "Beispielbank eG"},
             {"category": "amount", "kind": "saldo_neu", "value": "3.288,60 H", "excerpt": "Neuer Saldo"}]
    for line in _text(case).splitlines():
        m = _LINE_RE.match(line.strip())
        if not m:
            continue
        day, month, _what, rest, printed = m.groups()
        party = next(p for p in parties if rest.startswith(p) or f" {p} " in f" {rest} ")
        if flip:
            printed = printed[:-1] + ("S" if printed.endswith("H") else "H")
        facts.append({"category": "amount", "kind": extra_kind or "buchung", "value": printed,
                      "booking_date": f"2024-{month}-{day}", "counterparty": party, "excerpt": line.strip()})
    return json.dumps({"document_language": "de", "obligations": [], "facts": facts}, ensure_ascii=False)


@pytest.fixture
def offline_extractor(monkeypatch):
    from services import schicht_a_extractor as S
    from utils.config import settings

    monkeypatch.setattr(settings, "schicht_a_extraction_model", "fixture-model")

    async def _no_context(_model):
        return None

    monkeypatch.setattr(S, "_server_slot_context", _no_context)
    monkeypatch.setattr(S, "_default_progress_source", lambda: None)


def _recorder(reply: str):
    import _llm_quality_bench as bench

    return bench.Recorder(None, dry_reply=reply)


def _run(case, reply, *, block=True):
    return asyncio.run(mbf.run_extractor(case, mbf.build_pages(case), _recorder(reply), block=block))


def test_a_correct_answer_scores_full_marks(offline_extractor):
    from utils.config import settings

    case = _case("kontoauszug-soll-haben")
    before = settings.schicht_a_bank_transactions_enabled
    run = _run(case, _answer(case))
    assert settings.schicht_a_bank_transactions_enabled == before      # restored
    assert run["error"] is None and run["calls"] == 1 and run["bookings"] == 6
    verdict = mbf.score(case, run["facts"])
    assert verdict["bookings"] == [6, 6] and verdict["party"] == 6
    assert verdict["extra"] == [] and verdict["wrong_sign"] == 0 and verdict["no_norm"] == 0
    assert mbf.score_keep(case, run["facts"]) == {"found": 2, "expected": 2, "missing": []}


def test_the_wrong_sign_is_caught(offline_extractor):
    case = _case("kontoauszug-soll-haben")
    verdict = mbf.score(case, _run(case, _answer(case, flip=True))["facts"])
    # Five come back with the other sign. The sixth (`... 03      180,00 H`,
    # whose number the matcher reads as 3180) is grounded only by its verbatim
    # print -- and `180,00 S` is not printed, so it has no form at all.
    assert verdict["bookings"] == [0, 6] and verdict["wrong_sign"] == 5
    assert len(verdict["extra"]) == 5 and verdict["no_norm"] == 1


def test_with_the_block_off_no_booking_is_read(offline_extractor):
    """Negative control: the same answer without the block is no booking."""
    case = _case("kontoauszug-soll-haben")
    run = _run(case, _answer(case), block=False)
    verdict = mbf.score(case, run["facts"])
    assert verdict["bookings"] == [0, 6] and verdict["no_norm"] == 6


def test_drifted_labels_are_reported_and_still_folded(offline_extractor):
    case = _case("kontoauszug-soll-haben")
    run = _run(case, _answer(case, extra_kind="umsatz_zeile"))
    verdict = mbf.score(case, run["facts"])
    assert verdict["drifted"] == ["umsatz_zeile"] and verdict["bookings"] == [0, 6]
    run = _run(case, _answer(case, extra_kind="buchung_1"))
    assert mbf.score(case, run["facts"])["bookings"] == [6, 6]
    assert run["booking_kind_folded"] == {"numbered": 6}


def test_other_facts_skip_booking_labels_and_key_obligations_by_date():
    from datetime import date

    from services.schicht_a_extractor import ExtractedFact

    facts = [ExtractedFact(category="universal", kind="buchung", value="1,00 S"),
             ExtractedFact(category="universal", kind="kontoumsatz", value="1,00 S"),
             ExtractedFact(category="universal", kind="bank", value="Beispielbank eG"),
             ExtractedFact(category="obligation", kind="zahlung", value="x", obligation_date=date(2025, 2, 1))]
    assert mbf.other_facts(facts) == {("bank", "beispielbankeg"), ("zahlung", "2025-02-01")}


def test_an_unusable_answer_is_a_failed_run(offline_extractor):
    run = _run(_case("kontoauszug-soll-haben"), "kein json")
    assert run["facts"] == [] and run["error"]


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------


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
    monkeypatch.setattr(sys, "argv", ["measure-bank-facts.py", "--json-out", str(out), *extra])
    assert asyncio.run(mbf.main()) == 0
    return capsys.readouterr().out, out


def test_main_reports_full_marks_and_the_baseline(offline_extractor, monkeypatch, capsys, tmp_path):
    case = _case("kontoauszug-soll-haben")
    out, json_out = _run_main(monkeypatch, capsys, tmp_path, _answer(case), "--case", case["id"],
                              "--url", "http://fixture.invalid/v1", "--model", "m", "--reps", "1")
    assert "6/6" in out and "2/2 (off 2)" in out
    assert "NOT found" not in out and "WRONG sign" not in out
    job = json.loads(json_out.read_text(encoding="utf-8"))["jobs"][0]
    assert job["verdict"]["bookings"] == [6, 6]
    assert job["baseline"]["facts"] and job["current"]["bookings"] == 6


def test_main_flags_bookings_on_a_document_that_is_no_statement(offline_extractor, monkeypatch, capsys,
                                                                 tmp_path):
    reply = json.dumps({"document_language": "de", "facts": [
        {"category": "amount", "kind": "buchung", "value": "120,50 S", "booking_date": "2025-02-01",
         "excerpt": "Monatlicher Abschlag ab 01.02.2025: 120,50 EUR"}]})
    out, _ = _run_main(monkeypatch, capsys, tmp_path, reply, "--case", "rechnung-kein-auszug",
                       "--url", "http://fixture.invalid/v1", "--model", "m", "--reps", "1", "--no-baseline")
    assert "NOT a statement, yet 1 booking(s) came back" in out


def test_main_reports_a_lost_non_booking_family(offline_extractor, monkeypatch, capsys, tmp_path):
    reply = json.dumps({"document_language": "de", "facts": []})
    out, _ = _run_main(monkeypatch, capsys, tmp_path, reply, "--case", "kontoauszug-soll-haben",
                       "--url", "http://fixture.invalid/v1", "--model", "m", "--reps", "1", "--no-baseline")
    assert "NON-booking family NOT found: ['bank', 'new balance']" in out
    assert "booking NOT found" in out


def test_main_dry_run_calls_nothing(offline_extractor, monkeypatch, capsys, tmp_path):
    out, json_out = _run_main(monkeypatch, capsys, tmp_path, '{"obligations": [], "facts": []}', "--dry-run")
    assert "grosser-auszug: 4 page(s)" in out and "expects 240 booking(s)" in out
    assert "rechnung-kein-auszug" in out and "(NOT a statement)" in out
    assert "nothing was called" in out
    assert not json_out.exists()
