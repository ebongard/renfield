"""Schicht A field extractor — deterministic layer, payload mapping, hybrid merge.

The deterministic identifier layer is the load-bearing piece (whitespace
normalization recovers poppler ``-layout`` letter-spaced Steuernummern). The LLM
layer is exercised with a mocked client — we test our parsing/merge, not the model.
"""
from __future__ import annotations

import sys
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

# Stub modules unavailable in a bare test env (mirrors sibling test files).
_missing_stubs = [
    "asyncpg", "whisper", "piper", "piper.voice", "speechbrain",
    "speechbrain.inference", "speechbrain.inference.speaker",
    "openwakeword", "openwakeword.model",
]
import importlib as _importlib

for _mod in _missing_stubs:
    if _mod in sys.modules:
        continue
    try:
        _importlib.import_module(_mod)
    except Exception:
        sys.modules[_mod] = MagicMock()

from services.schicht_a_extractor import (
    SchichtAExtractor,
    _clean_currency,
    _facts_from_payload,
    _parse_amount,
    _parse_date,
    _parse_llm_json,
    _salvage_truncated_json,
    extract_identifiers,
    normalize_field_text,
)


@pytest.fixture(autouse=True)
def _no_context_probe(monkeypatch):
    """No test asks a real model server for its context: the fallback size."""
    async def _silent_server(_model):
        return None

    monkeypatch.setattr("services.schicht_a_extractor._server_slot_context", _silent_server)
    # No test asks a real model server for its progress (tests that do inject a source).
    monkeypatch.setattr("services.schicht_a_extractor._default_progress_source", lambda: None)


class TestCleanCurrency:
    """amount_currency is validated against ISO-4217, not just truncated."""

    @pytest.mark.parametrize("raw,expected", [
        ("EUR", "EUR"),
        ("eur", "EUR"),       # lowercased input
        (" usd ", "USD"),     # whitespace
        ("€", "EUR"),         # symbol alias
        ("Euro", "EUR"),      # word alias
        ("$", "USD"),
        ("CHF", "CHF"),
        ("GBP", "GBP"),
    ])
    def test_valid_codes_and_aliases(self, raw, expected):
        assert _clean_currency(raw) == expected

    @pytest.mark.parametrize("raw", [
        "XYZ",          # not a real code
        "Dollarsss",    # hallucinated
        "1234",         # numeric junk
        "EU",           # too short / not a code
        "",
        None,
        "   ",
    ])
    def test_invalid_dropped_to_none(self, raw):
        assert _clean_currency(raw) is None

# The doc-44 reality: poppler -layout letter-spaces the wide-tracked line, both
# the keyword AND the value.
LETTER_SPACED_TAX_NUMBER = (
    "Finanzverwaltung NRW Muenster\n"
    "*6871*0001086*  I h r e   S t e u e r n u m m e r :   11 4 / 5 8 7 6 / 5 2 9 3\n"
    "Frist zur Aktivierung: 23.07.2026"
)


# ============================================================ normalization
class TestNormalize:
    def test_collapses_intra_number_spacing(self):
        assert "114/5876/5293" in normalize_field_text(
            "Steuernummer: 11 4 / 5 8 7 6 / 5 2 9 3"
        )

    def test_preserves_prose_spacing(self):
        # Only digit/slash-adjacent spaces collapse — words stay separated.
        out = normalize_field_text("Ihre Frist endet am 23.07.2026 endgueltig")
        assert "Ihre Frist endet am" in out
        assert "23.07.2026" in out

    def test_empty(self):
        assert normalize_field_text("") == ""


# ====================================================== deterministic identifiers
class TestExtractIdentifiers:
    def test_letter_spaced_steuernummer_recovered(self):
        """The headline case: raw exact-match fails, the extractor recovers it."""
        assert "114/5876/5293" not in LETTER_SPACED_TAX_NUMBER          # raw: defeated
        facts = extract_identifiers(LETTER_SPACED_TAX_NUMBER)
        tax_numbers = [f for f in facts if f.kind == "steuernummer"]
        assert len(tax_numbers) == 1
        assert tax_numbers[0].normalized_value == "114/5876/5293"
        assert tax_numbers[0].category == "identifier"
        assert tax_numbers[0].source == "deterministic"

    def test_steuernummer_requires_keyword_gate(self):
        """A NN/NNNN/NNNN run with no 'steuernummer' anywhere is not emitted as one."""
        facts = extract_identifiers("Rechnung 114/5876/5293 vom Lieferanten")
        assert not any(f.kind == "steuernummer" for f in facts)

    def test_steuernummer_keyword_must_be_colocated(self):
        """The keyword must be NEAR the number, not merely somewhere in the doc —
        a footer mention of 'Steuernummer' must not tag an unrelated slashed
        number 200 chars away as one."""
        far = "Steuernummer im Briefkopf. " + "x " * 120 + " Bestellnummer 114/5876/5293"
        facts = extract_identifiers(far)
        assert not any(f.kind == "steuernummer" for f in facts)

    def test_german_iban_group_spaced(self):
        facts = extract_identifiers("Konto IBAN DE89 3704 0044 0532 0130 00 bei der Bank")
        iban = [f for f in facts if f.kind == "iban"]
        assert len(iban) == 1
        assert iban[0].normalized_value == "DE89370400440532013000"

    def test_dedup_repeated_steuernummer(self):
        text = "Steuernummer 114/5876/5293 ... siehe oben 114/5876/5293"
        tax_numbers = [f for f in extract_identifiers(text) if f.kind == "steuernummer"]
        assert len(tax_numbers) == 1

    def test_empty_returns_nothing(self):
        assert extract_identifiers("") == []


# ============================================================ helper parsers
class TestParsers:
    @pytest.mark.parametrize("raw,expected", [
        ("2026-07-23", date(2026, 7, 23)),
        ("23.07.2026", date(2026, 7, 23)),
        ("7.4.2026", date(2026, 4, 7)),
        ("not a date", None),
        ("2026-13-01", None),
        (None, None),
    ])
    def test_parse_date(self, raw, expected):
        assert _parse_date(raw) == expected

    @pytest.mark.parametrize("raw,expected", [
        ("107.10", Decimal("107.10")),
        ("1.234,56", Decimal("1234.56")),
        ("1234,56", Decimal("1234.56")),
        (107.10, Decimal("107.1")),
        ("€ 99,00", Decimal("99.00")),
        (None, None),
        ("", None),
    ])
    def test_parse_amount(self, raw, expected):
        assert _parse_amount(raw) == expected


# ============================================================ LLM payload mapping
class TestFactsFromPayload:
    def test_obligation_mapped(self):
        facts = _facts_from_payload({
            "obligations": [{
                "kind": "zahlung", "date": "2026-04-17",
                "amount": {"value": 107.10, "currency": "eur"},
                "excerpt": "Date due April 17, 2026", "payment_method": "manual",
            }],
        })
        ob = next(f for f in facts if f.category == "obligation")
        assert ob.kind == "zahlung"
        assert ob.obligation_date == date(2026, 4, 17)
        assert ob.amount_value == Decimal("107.10")
        assert ob.amount_currency == "EUR"
        assert ob.payment_method == "manual"
        assert ob.legal_gate is False
        assert ob.source == "llm"

    def test_widerspruch_forces_legal_gate(self):
        """Statutory kinds are ALWAYS human-confirmed even if the LLM says false."""
        facts = _facts_from_payload({
            "obligations": [{"kind": "widerspruch", "legal_gate": False,
                             "excerpt": "Einspruch binnen eines Monats"}],
        })
        assert facts[0].legal_gate is True

    def test_universal_issuer_total_identifier(self):
        facts = _facts_from_payload({
            "universal_facts": {
                "issuer": "Anthropic, PBC",
                "total": {"value": 107.10, "currency": "EUR"},
                "identifiers": [{"kind": "rechnungsnummer", "value": "1SOGUR2D0010"}],
            },
        })
        kinds = {f.kind for f in facts}
        assert {"issuer", "total", "rechnungsnummer"} <= kinds
        total = next(f for f in facts if f.kind == "total")
        assert total.amount_value == Decimal("107.10")

    @pytest.mark.parametrize("kind", [
        "verbrauch", "verbrauch_strom", "verbrauch_gas_alt", "verbrauch_wasser_neu",
        "verbrauch_waerme_gesamt", "zaehlerstand", "zaehlernummer",
        # drift and English labels the model also writes
        "gesamtverbrauch_kwh", "stromverbrauch", "verbrauch_heizung", "consumption",
        "electricity_usage", "consumption_amount",
        # a drifted meter label is folded first, then counts as a meter kind
        "zaehlerstand_neu",
    ])
    def test_quantity_fact_drops_money_amount(self, kind):
        """#1812: kWh with a currency would be stored as euros."""
        stats: dict[str, int] = {}
        facts = _facts_from_payload({"facts": [{
            "category": "amount", "kind": kind, "value": "2.720,5 kWh",
            "amount": {"value": 2720.5, "currency": "EUR"},
        }]}, stats=stats)
        assert len(facts) == 1
        assert facts[0].value == "2.720,5 kWh"
        assert facts[0].amount_value is None
        assert facts[0].amount_currency is None
        assert stats["amount_dropped_quantity"] == 1

    @pytest.mark.parametrize("kind", [
        # negative control: money kinds and labels outside the closed list
        "verbrauchskosten", "gesamtbetrag", "verbrauch_strom_kosten", "abschlag_strom",
        "consumption_charge", "verbrauchspreis", "verbrauch_gebuehr",
    ])
    def test_money_fact_keeps_its_amount(self, kind):
        stats: dict[str, int] = {}
        facts = _facts_from_payload({"facts": [{
            "category": "amount", "kind": kind, "value": "33,82 €",
            "amount": {"value": 33.82, "currency": "EUR"},
        }]}, stats=stats)
        assert facts[0].amount_value == Decimal("33.82")
        assert facts[0].amount_currency == "EUR"
        assert "amount_dropped_quantity" not in stats

    @pytest.mark.parametrize("value", ["33,82 €", "EUR 33,82", "33,82 Euro"])
    def test_consumption_label_with_a_money_value_keeps_its_amount(self, value):
        """A value that names a currency is money even under a consumption label."""
        facts = _facts_from_payload({"facts": [{
            "category": "amount", "kind": "verbrauch_strom", "value": value,
            "amount": {"value": 33.82, "currency": "EUR"},
        }]})
        assert facts[0].amount_value == Decimal("33.82")
        assert facts[0].amount_currency == "EUR"

    def test_malformed_entries_skipped_not_fatal(self):
        facts = _facts_from_payload({
            "obligations": ["garbage", {"no_kind": 1}, {"kind": "termin", "date": "2026-01-01"}],
        })
        assert [f.kind for f in facts] == ["termin"]

    def test_open_obligation_kind_free_label_kept(self):
        """The obligation kind is now open — a free label like 'klagefrist' must
        be kept, not dropped against a fixed enum."""
        facts = _facts_from_payload({
            "obligations": [{"kind": "klagefrist", "date": "2026-03-01",
                             "excerpt": "Klage binnen eines Monats"}],
        })
        assert facts[0].kind == "klagefrist"
        assert facts[0].legal_gate is True  # 'klage' keyword

    def test_legal_gate_keyword_in_excerpt(self):
        """A non-statutory-looking kind whose excerpt cites a statutory remedy
        still forces the gate (keyword matched across kind AND excerpt)."""
        facts = _facts_from_payload({
            "obligations": [{"kind": "termin", "legal_gate": False,
                             "excerpt": "Widerspruch binnen eines Monats moeglich"}],
        })
        assert facts[0].legal_gate is True

    def test_ordinary_obligation_not_gated(self):
        facts = _facts_from_payload({
            "obligations": [{"kind": "zahlung", "excerpt": "Bitte ueberweisen Sie den Betrag"}],
        })
        assert facts[0].legal_gate is False

    def test_open_facts_list_mapped(self):
        """The open facts[] schema: rich category collapses to the 2 stored
        buckets; identifier/reference get a normalized value, amounts parse."""
        facts = _facts_from_payload({
            "facts": [
                {"category": "party", "kind": "aussteller", "value": "Stadtwerke",
                 "excerpt": "Stadtwerke Musterstadt"},
                {"category": "date", "kind": "rechnungsdatum", "value": "01.01.2020",
                 "excerpt": "Rechnungsdatum: 01.01.2020"},
                {"category": "identifier", "kind": "vertragskonto", "value": "20 1234 5678",
                 "excerpt": "Vertragskonto 20 1234 5678"},
                {"category": "amount", "kind": "gesamtbetrag", "value": "12,34",
                 "amount": {"value": 12.34, "currency": "EUR"}, "excerpt": "12,34 EUR"},
            ],
        })
        by_kind = {f.kind: f for f in facts}
        assert by_kind["aussteller"].category == "universal"
        assert by_kind["rechnungsdatum"].category == "universal"
        assert by_kind["rechnungsdatum"].value == "01.01.2020"
        # identifier-category fact lands in the IDENTIFIER bucket + normalized.
        assert by_kind["vertragskonto"].category == "identifier"
        assert by_kind["vertragskonto"].normalized_value == "2012345678"
        # amount-category fact stays in the UNIVERSAL bucket (not identifier).
        assert by_kind["gesamtbetrag"].category == "universal"
        assert by_kind["gesamtbetrag"].amount_value == Decimal("12.34")
        assert by_kind["gesamtbetrag"].amount_currency == "EUR"

    def test_open_facts_malformed_entries_skipped(self):
        facts = _facts_from_payload({
            "facts": ["garbage", {"category": "date"}, {"value": "no kind"},
                      {"category": "date", "kind": "rechnungsdatum", "value": "2024-01-01"}],
        })
        assert [f.kind for f in facts] == ["rechnungsdatum"]

    def test_reference_category_maps_to_identifier_bucket(self):
        """identifier AND reference both collapse to the IDENTIFIER bucket and
        get a whitespace-stripped normalized_value."""
        facts = _facts_from_payload({
            "facts": [{"category": "reference", "kind": "aktenzeichen",
                       "value": "AZ 12 3", "excerpt": "Aktenzeichen AZ 12 3"}],
        })
        assert facts[0].category == "identifier"
        assert facts[0].normalized_value == "AZ123"

    def test_open_facts_nonstr_category_not_fatal(self):
        """A hostile non-str category must NOT raise out of _facts_from_payload
        (which would discard the whole batch) — it falls back to UNIVERSAL."""
        facts = _facts_from_payload({
            "facts": [{"category": ["identifier"], "kind": "x", "value": "y"},
                      {"category": 7, "kind": "z", "value": "w"}],
        })
        assert {f.kind for f in facts} == {"x", "z"}
        assert all(f.category == "universal" for f in facts)

    def test_nonlist_obligations_and_facts_not_fatal(self):
        """A truthy non-list for obligations/facts must coerce to empty, not
        raise on slice/iteration."""
        assert _facts_from_payload({"obligations": {"k": "v"}, "facts": "nope"}) == []
        assert _facts_from_payload({"facts": 5, "obligations": True}) == []

    def test_no_count_cap_in_the_mapping(self):
        """The mapping keeps every entry; admission is by grounding in the
        extractor, not by a count (a cap cost real facts of rich documents)."""
        facts = _facts_from_payload({
            "facts": [{"category": "other", "kind": f"k{i}", "value": f"v{i}"} for i in range(500)],
            "obligations": [{"kind": f"frist{i}", "excerpt": f"bis {i}"} for i in range(200)],
        })
        assert len(facts) == 700

    def test_legal_gate_substring_false_positive_not_gated(self):
        """Prefix-boundary match: a routine bill whose excerpt merely contains a
        legal keyword as a suffix/infix (Anklage, Preisrevision) is NOT gated."""
        facts = _facts_from_payload({
            "obligations": [{"kind": "zahlung", "legal_gate": False,
                             "excerpt": "Preisrevision; siehe Beklagtenanschrift"}],
        })
        assert facts[0].legal_gate is False

    def test_legal_gate_german_compound_still_gated(self):
        """Open right edge: a compound like Widerspruchsfrist still gates."""
        facts = _facts_from_payload({
            "obligations": [{"kind": "termin", "legal_gate": False,
                             "excerpt": "Die Widerspruchsfrist endet bald"}],
        })
        assert facts[0].legal_gate is True


# ============================================================ hybrid extract()
@pytest.mark.asyncio
class TestExtract:
    def _client(self, content: str):
        client = MagicMock()
        client.chat = AsyncMock(return_value=MagicMock(message=MagicMock(content=content)))
        return client

    async def test_merges_deterministic_and_llm(self, monkeypatch):
        monkeypatch.setattr(
            "services.schicht_a_extractor.settings.schicht_a_extraction_model", "x"
        )
        client = self._client(
            '{"obligations": [{"kind": "termin", "date": "2026-07-23", '
            '"excerpt": "Frist zur Aktivierung: 23.07.2026"}], "universal_facts": {}}'
        )
        result = await SchichtAExtractor(llm_client=client).extract(
            LETTER_SPACED_TAX_NUMBER, lang="de"
        )
        kinds = {f.kind for f in result.facts}
        assert "steuernummer" in kinds      # deterministic
        assert "termin" in kinds            # LLM
        assert result.error is None

    async def test_llm_failure_keeps_deterministic_facts(self, monkeypatch):
        monkeypatch.setattr(
            "services.schicht_a_extractor.settings.schicht_a_extraction_model", "x"
        )
        client = self._client("not json at all")
        result = await SchichtAExtractor(llm_client=client).extract(
            LETTER_SPACED_TAX_NUMBER, lang="de"
        )
        assert any(f.kind == "steuernummer" for f in result.facts)
        assert result.error == "llm_extraction_failed"

    async def test_llm_does_not_duplicate_deterministic_identifier(self, monkeypatch):
        monkeypatch.setattr(
            "services.schicht_a_extractor.settings.schicht_a_extraction_model", "x"
        )
        # LLM also surfaces the Steuernummer under identifiers — must be dropped.
        client = self._client(
            '{"obligations": [], "universal_facts": {"identifiers": '
            '[{"kind": "steuernummer", "value": "114/5876/5293"}]}}'
        )
        result = await SchichtAExtractor(llm_client=client).extract(
            LETTER_SPACED_TAX_NUMBER, lang="de"
        )
        tax_numbers = [f for f in result.facts if f.kind == "steuernummer"]
        assert len(tax_numbers) == 1
        assert tax_numbers[0].source == "deterministic"

    async def test_llm_spaced_identifier_deduped_against_deterministic(self, monkeypatch):
        """The deterministic IBAN is stored normalized; the LLM echoes it
        space-grouped. Dedup must key on the normalized form so the spaced LLM
        copy is dropped (regression: keying on raw value missed it)."""
        monkeypatch.setattr(
            "services.schicht_a_extractor.settings.schicht_a_extraction_model", "x"
        )
        client = self._client(
            '{"obligations": [], "universal_facts": {"identifiers": '
            '[{"kind": "iban", "value": "DE89 3704 0044 0532 0130 00"}]}}'
        )
        result = await SchichtAExtractor(llm_client=client).extract(
            "IBAN DE89 3704 0044 0532 0130 00 bei der Bank", lang="de"
        )
        ibans = [f for f in result.facts if f.kind == "iban"]
        assert len(ibans) == 1
        assert ibans[0].source == "deterministic"

    async def test_open_facts_identifier_deduped_against_deterministic(self, monkeypatch):
        """Current schema: the LLM echoes the IBAN via the open facts[] list
        (category=identifier). It must dedup against the deterministic copy the
        same way the legacy universal_facts path does."""
        monkeypatch.setattr(
            "services.schicht_a_extractor.settings.schicht_a_extraction_model", "x"
        )
        client = self._client(
            '{"obligations": [], "facts": [{"category": "identifier", '
            '"kind": "iban", "value": "DE89 3704 0044 0532 0130 00"}]}'
        )
        result = await SchichtAExtractor(llm_client=client).extract(
            "IBAN DE89 3704 0044 0532 0130 00 bei der Bank", lang="de"
        )
        ibans = [f for f in result.facts if f.kind == "iban"]
        assert len(ibans) == 1
        assert ibans[0].source == "deterministic"

    async def test_empty_field_text_no_llm_call(self):
        client = self._client("{}")
        result = await SchichtAExtractor(llm_client=client).extract("   ", lang="de")
        assert result.facts == []
        client.chat.assert_not_called()


# ===================================================== truncated-JSON salvage
class TestSalvageTruncatedJson:
    """num_predict truncation cut the LLM JSON mid-object → strict parse failed
    → the whole batch was discarded (doc 43 lost all 14 facts). The salvage
    recovers the complete leading entries instead."""

    # Mirrors the real doc-43 failure: two complete obligations, then a third
    # cut off mid-value with an unterminated string (the token cap hit).
    TRUNCATED = (
        '{\n  "obligations": [\n'
        '    {"kind": "zahlung", "date": "2024-11-15", '
        '"amount": {"value": 33.82, "currency": "EUR"}},\n'
        '    {"kind": "abschlag", "date": "2024-12-01", '
        '"amount": {"value": 51.0, "currency": "EUR"}},\n'
        '    {"kind": "zahlung", "date": "2025-10-15", "amount": {"value": 51.0, '
        '"excerpt": "15.05.2025, 5 = 15.10'
    )

    def test_strict_parse_fails_on_truncation(self):
        import json
        with pytest.raises(json.JSONDecodeError):
            json.loads(self.TRUNCATED)

    def test_salvage_recovers_complete_entries(self):
        payload = _salvage_truncated_json(self.TRUNCATED)
        assert payload is not None
        # The two complete obligations survive; the half-written third is dropped.
        obs = payload["obligations"]
        assert len(obs) == 2
        assert obs[0]["kind"] == "zahlung" and obs[0]["amount"]["value"] == 33.82
        assert obs[1]["kind"] == "abschlag"

    def test_parse_llm_json_uses_salvage(self):
        payload = _parse_llm_json(self.TRUNCATED)
        assert payload is not None
        facts = _facts_from_payload(payload)
        assert len(facts) >= 2  # both complete obligations became facts

    def test_complete_json_unaffected(self):
        good = '{"obligations": [{"kind": "zahlung", "date": "2024-11-15"}], "universal_facts": {}}'
        assert _parse_llm_json(good)["obligations"][0]["kind"] == "zahlung"

    def test_garbage_returns_none(self):
        assert _salvage_truncated_json("not json at all") is None
        assert _parse_llm_json("not json at all") is None

    def test_truncated_nested_array_drops_element_not_completes_it(self):
        """/review finding 4: cutting at a comma inside a truncated nested array
        would present it as complete (e.g. [10,20,30,40<cut> → [10,20,30]) — a
        plausible-but-wrong value. The close-only cut rule must DROP the element
        with the truncated array, not silently complete it."""
        s = (
            '{"obligations": ['
            '{"kind": "a", "date": "2024-01-01"}, '
            '{"kind": "b", "items": [10, 20, 30, 40'
        )
        payload = _salvage_truncated_json(s)
        assert payload is not None
        obs = payload["obligations"]
        assert len(obs) == 1          # only the fully-complete first element
        assert obs[0]["kind"] == "a"
        assert all("items" not in o for o in obs)  # no half-array smuggled in

    def test_top_level_array_comma_cut_still_recovers_scalars(self):
        """The comma branch is KEPT (not dropped) but depth-gated: it still
        recovers complete scalars from a truncated OUTERMOST array — the case
        the container-close rule alone can't handle (scalars don't bracket-close).
        Proves we didn't take the shortcut of removing the branch."""
        assert _salvage_truncated_json('{"vals": [1, 2, 3, 4') == {"vals": [1, 2, 3]}

    @pytest.mark.parametrize("bad", [
        "{",
        "}}}}",
        '{"x": "ends with backslash \\',     # unterminated string + trailing escape
        '{"obligations": "not a list"',       # wrong-typed, truncated
        '{"obligations": [{"kind": "trunc',   # first element incomplete → None
        "",
    ])
    def test_no_crash_on_adversarial_input(self, bad):
        """Untrusted LLM text must never raise — returns None or a dict, and a
        returned dict must survive _facts_from_payload."""
        out = _salvage_truncated_json(bad)
        assert out is None or isinstance(out, dict)
        if isinstance(out, dict):
            _facts_from_payload(out)  # must not raise


class TestMeterFactsMapping:
    """The two fixed meter kinds get their bucket and their normalized form
    from the mapping, not from the category the model picked. Every other kind
    keeps the mapping it had (services/meter_facts.py holds the convention)."""

    def test_reading_gets_the_linkable_normalized_form(self):
        facts = _facts_from_payload({"facts": [{
            "category": "other", "kind": "zaehlerstand", "value": "12.345,6 kWh",
            "meter": "1 EMH 00 1234", "reading_date": "2024-12-31", "unit": "kWh",
            "role": "end", "medium": "strom", "reading": 12345.6,
            "excerpt": "Zaehlerstand neu 12.345,6 kWh",
        }]})
        assert len(facts) == 1
        f = facts[0]
        assert f.category == "universal"
        assert f.value == "12.345,6 kWh"          # exactly as printed
        assert f.normalized_value == (
            "meter=1EMH001234;reading=12345.6;unit=kWh;date=2024-12-31;role=end;medium=strom"
        )
        assert f.excerpt == "Zaehlerstand neu 12.345,6 kWh"

    def test_reading_bucket_does_not_follow_the_model_category(self):
        facts = _facts_from_payload({"facts": [{
            "category": "identifier", "kind": "zaehlerstand", "value": "4567",
        }]})
        assert facts[0].category == "universal"
        assert facts[0].normalized_value == "reading=4567;role=unknown"

    def test_uncertain_reading_is_kept_verbatim_without_normalized_form(self):
        """Negative control: no certain number -> no linkable form, but the
        fact itself is not lost."""
        facts = _facts_from_payload({"facts": [
            {"category": "other", "kind": "zaehlerstand", "value": "12.345", "meter": "M1"},
            {"category": "other", "kind": "zaehlerstand", "value": "siehe Anlage"},
        ]})
        assert [(f.value, f.normalized_value) for f in facts] == [
            ("12.345", None), ("siehe Anlage", None)]

    def test_ambiguous_reading_resolved_by_the_numeric_field(self):
        facts = _facts_from_payload({"facts": [{
            "category": "other", "kind": "zaehlerstand", "value": "12.345",
            "meter": "M1", "reading": 12345,
        }]})
        assert facts[0].normalized_value == "meter=M1;reading=12345;role=unknown"

    def test_hostile_extra_fields_are_not_fatal(self):
        facts = _facts_from_payload({"facts": [{
            "category": "other", "kind": "zaehlerstand", "value": "4567",
            "meter": ["M1"], "reading_date": 20241231, "unit": {"u": 1},
            "role": 7, "medium": None, "reading": {"v": 1},
        }]})
        assert facts[0].normalized_value == "reading=4567;role=unknown"

    def test_meter_number_always_lands_in_the_identifier_bucket(self):
        facts = _facts_from_payload({"facts": [
            {"category": "other", "kind": "zaehlernummer", "value": "1 EMH 00 1234"},
        ]})
        assert facts[0].category == "identifier"
        assert facts[0].value == "1 EMH 00 1234"
        assert facts[0].normalized_value == "1EMH001234"

    def test_other_kinds_ignore_the_meter_fields(self):
        """Negative control for 'additive': a non-meter fact carrying the extra
        keys maps exactly as before."""
        facts = _facts_from_payload({"facts": [
            # not a folded variant (closed suffix list): stays an ordinary fact
            {"category": "other", "kind": "zaehlerstand_vortag", "value": "4567",
             "meter": "M1", "role": "end", "reading": 4567},
            {"category": "amount", "kind": "verbrauch", "value": "1.345,6 kWh", "meter": "M1"},
        ]})
        assert [(f.category, f.normalized_value) for f in facts] == [
            ("universal", None), ("universal", None)]

    def test_mapped_facts_parse_back_into_two_separate_meters(self):
        from services.meter_facts import parse_meter_facts

        facts = _facts_from_payload({"facts": [
            {"category": "identifier", "kind": "zaehlernummer", "value": "S-1"},
            {"category": "identifier", "kind": "zaehlernummer", "value": "W-2"},
            {"category": "other", "kind": "zaehlerstand", "value": "500,5", "meter": "S-1",
             "unit": "kWh", "role": "end", "reading_date": "31.12.2024", "medium": "strom"},
            {"category": "other", "kind": "zaehlerstand", "value": "80", "meter": "W-2",
             "unit": "m3", "role": "end", "medium": "wasser"},
        ]})
        rows = [{"id": i, "document_id": 1, "kind": f.kind, "value": f.value,
                 "normalized_value": f.normalized_value} for i, f in enumerate(facts)]
        out = parse_meter_facts(rows)
        assert {m.meter_id: m.medium for m in out.meters} == {"S-1": "strom", "W-2": "wasser"}
        assert {r.meter_id: (r.value, r.reading_date) for r in out.readings} == {
            "S-1": (Decimal("500.5"), date(2024, 12, 31)),
            "W-2": (Decimal("80"), None),
        }
        assert out.skipped == 0


# ---------------------------------------------------------------------------
# Every fact fits its row before it is written (#1742 review)
# ---------------------------------------------------------------------------


class TestFitFactColumns:
    """One fact that does not fit document_facts fails the flush that carries
    the whole document's set. The fact is fitted first: an impossible amount is
    dropped (the fact stays), an over-long string cut to its column."""

    def _fact(self, **kw):
        from services.schicht_a_extractor import ExtractedFact

        base = {"category": "universal", "kind": "total", "value": "x", "source": "llm"}
        return ExtractedFact(**{**base, **kw})

    @pytest.mark.unit
    def test_an_iban_read_as_an_amount_is_dropped_and_the_fact_kept(self):
        from decimal import Decimal

        from services.schicht_a_extractor import fit_fact_columns

        fact = self._fact(value="DE89 3704 0044 0532 0130 00", amount_value=Decimal("89370400440532013000"),
                          amount_currency="EUR")
        fitted, reasons = fit_fact_columns(fact)
        assert fitted.amount_value is None and fitted.value == fact.value
        assert fitted.amount_currency == "EUR"
        assert reasons == ["amount_out_of_range"]

    @pytest.mark.unit
    @pytest.mark.parametrize("amount,fits", [
        ("999999999999.99", True),
        ("-999999999999.99", True),
        ("999999999999.995", False),   # Postgres rounds it to 10^12
        ("1000000000000", False),
        ("12.345", True),
    ])
    def test_the_numeric_14_2_boundary(self, amount, fits):
        from decimal import Decimal

        from services.schicht_a_extractor import fit_fact_columns

        fitted, reasons = fit_fact_columns(self._fact(amount_value=Decimal(amount)))
        assert (fitted.amount_value is not None) is fits
        assert (reasons == []) is fits

    @pytest.mark.unit
    @pytest.mark.parametrize("field", ["value", "normalized_value", "excerpt", "kind", "category",
                                       "amount_currency", "payment_method", "source"])
    def test_a_nul_is_stripped_from_every_string(self, field):
        """Postgres refuses NUL in text; one such fact failed the whole flush."""
        from services.schicht_a_extractor import fit_fact_columns

        clean = self._fact(**{field: "ab"})
        fitted, reasons = fit_fact_columns(self._fact(**{field: "a\x00b"}))
        assert getattr(fitted, field) == getattr(clean, field) == "ab"
        assert reasons == ["nul_stripped"]

    @pytest.mark.unit
    def test_a_nul_is_stripped_before_the_column_clip(self):
        from services.schicht_a_extractor import fit_fact_columns

        fitted, reasons = fit_fact_columns(self._fact(kind="\x00" * 5 + "k" * 30))
        assert fitted.kind == "k" * 30 and reasons == ["nul_stripped"]

    @pytest.mark.unit
    def test_a_clean_fact_is_returned_unchanged(self):
        from services.schicht_a_extractor import fit_fact_columns

        fact = self._fact(excerpt="Betrag 12,00 EUR")
        fitted, reasons = fit_fact_columns(fact)
        assert fitted is fact and reasons == []

    @pytest.mark.unit
    def test_an_over_long_string_is_cut_to_its_column(self):
        from services.schicht_a_extractor import fit_fact_columns

        fitted, reasons = fit_fact_columns(self._fact(kind="k" * 40, payment_method="p" * 20,
                                                      amount_currency="EURO-CASH"))
        assert (len(fitted.kind), len(fitted.payment_method), len(fitted.amount_currency)) == (32, 16, 8)
        assert reasons == ["column_clipped"] * 3

    @pytest.mark.unit
    def test_a_fitting_fact_is_returned_unchanged(self):
        """Negative control: nothing to fit -> the same object, no reason."""
        from decimal import Decimal

        from services.schicht_a_extractor import fit_fact_columns

        fact = self._fact(amount_value=Decimal("107.10"), amount_currency="EUR", payment_method="manual")
        fitted, reasons = fit_fact_columns(fact)
        assert fitted is fact and reasons == []
