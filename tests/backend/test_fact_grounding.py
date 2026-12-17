"""Grounding: a model entry is admitted when the document text holds it.

Every normalization case is kept; the negative controls (a value absent from
the text, a fabricated excerpt) are dropped. Pure: no database, no model.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from services.fact_grounding import (
    REASON_UNGROUNDED,
    REASON_UNGROUNDED_NO_EXCERPT,
    GroundingText,
    admit,
    dates_in,
    number_values,
)

pytestmark = pytest.mark.unit


def _fact(value, excerpt=None):
    return SimpleNamespace(value=value, excerpt=excerpt)


def _kept(text, value, excerpt=None, **kwargs):
    return admit(_fact(value, excerpt), GroundingText(text), **kwargs) is None


class TestVerbatim:
    @pytest.mark.parametrize("text, value", [
        ("Kundennummer: 4711-0815", "4711-0815"),
        ("KUNDENNUMMER 4711 0815", "Kundennummer 47110815"),            # case, blanks
        ("Beispiel\nEnergie GmbH", "Beispiel Energie GmbH"),             # line break
        ("Bei­spiel Energie", "Beispiel Energie"),                   # soft hyphen
        ("Beispiel Energie", "Beispiel Energie"),                    # non-breaking space
        ("Abschlags-\nzahlung fällig", "Abschlagszahlung fällig"),        # OCR hyphenation at a line end
        ("„Sondertarif“", '"Sondertarif"'),                     # typographic quotes
        ("Zeitraum 2024–2025", "2024-2025"),                         # en dash
        ("Zähler", "Zähler"),                                  # composed vs decomposed
        ("V E R T R A G S K O N T O", "Vertragskonto"),                   # letter-spaced OCR
    ])
    def test_kept(self, text, value):
        assert _kept(text, value)

    def test_value_absent_from_the_text_is_dropped(self):
        assert not _kept("Rechnung der Beispiel Energie GmbH", "Muster Wasser AG")
        assert admit(_fact("Muster Wasser AG"), GroundingText("x")) == REASON_UNGROUNDED_NO_EXCERPT


class TestNumbers:
    @pytest.mark.parametrize("text, value", [
        ("Gesamtbetrag 1.234,50 EUR", "1,234.50"),
        ("Total 1,234.50 USD", "1.234,50 €"),
        ("Betrag: 1234,5 €", "1.234,50 EUR"),
        ("Abschlag 85,00 EUR monatlich", "85 €"),
        ("Verbrauch 12 345 kWh", "12345 kWh"),
        ("Guthaben -12,30 EUR", "12,30"),
        ("Arbeitspreis 31,52 ct/kWh", "31,52 ct/kWh"),
        ("Stand 4.711", "4711"),
    ])
    def test_either_convention_and_with_or_without_unit(self, text, value):
        assert _kept(text, value)

    def test_a_different_number_is_dropped(self):
        assert not _kept("Gesamtbetrag 1.234,50 EUR", "1.234,60 EUR")

    def test_a_number_with_words_around_it_must_occur_verbatim(self):
        """Only a bare number (unit/currency around it) is compared as a number:
        'Rechnung 85' does not ride on any 85 in the text."""
        assert not _kept("Abschlag 85,00 EUR", "Rechnung 85")

    def test_neighbouring_numbers_stay_apart_as_numbers(self):
        numbers = GroundingText("am 31.12.2024 4.711,99 EUR").numbers
        assert Decimal("4711.99") in numbers and Decimal("20244711.99") not in numbers

    def test_number_values(self):
        assert number_values("1.234,50") == {Decimal("1234.50")}
        assert number_values("12.345") == {Decimal("12.345"), Decimal("12345")}

    def test_amount_and_reading_number_ground_an_entry(self):
        assert _kept("Summe 99,90", "Gesamtsumme laut Aufstellung", amount=Decimal("99.90"))
        assert _kept("Stand 4.711", "Zaehlerstand", reading_value=Decimal("4711"))
        assert not _kept("Stand 4.711", "Zaehlerstand", reading_value=Decimal("4712"))


class TestDates:
    @pytest.mark.parametrize("text, value", [
        ("fällig am 31.12.2024", "2024-12-31"),
        ("due 2024-12-31", "31.12.2024"),
        ("fällig am 31. Dezember 2024", "31.12.2024"),
        ("due December 31, 2024", "2024-12-31"),
        ("due 31 Dec 2024", "31.12.2024"),
        ("am 1.2.25", "01.02.2025"),
        ("on 12/31/2024", "2024-12-31"),
        ("Zeitraum 01.01.2024 bis 31.12.2024", "01.01.2024 - 31.12.2024"),
    ])
    def test_usual_spellings(self, text, value):
        assert _kept(text, value)

    def test_a_different_date_is_dropped(self):
        assert not _kept("fällig am 31.12.2024", "2024-12-30")

    def test_obligation_date_grounds_an_obligation(self):
        assert _kept("Bitte zahlen Sie bis 15. März 2025.", "Zahlung", obligation_date=date(2025, 3, 15))
        assert not _kept("Bitte zahlen Sie bis 15. März 2025.", "Zahlung", obligation_date=date(2025, 3, 16))

    def test_dates_in(self):
        assert dates_in("31.12.2024 und 2025-01-02") == {date(2024, 12, 31), date(2025, 1, 2)}


class TestExcerpt:
    TEXT = ("Der Abschlag von 85,00 EUR wird jeweils zum 15. eines Monats\n"
            "von Ihrem Konto abgebucht. Bei Fragen erreichen Sie uns werktags.")

    def test_summary_value_passes_by_its_verbatim_excerpt(self):
        assert _kept(self.TEXT, "monatliche Lastschrift", excerpt="wird jeweils zum 15. eines Monats von Ihrem Konto")

    def test_excerpt_shortened_with_an_ellipsis(self):
        assert _kept(self.TEXT, "Lastschrift", excerpt="Der Abschlag ... von Ihrem Konto abgebucht")
        assert _kept(self.TEXT, "Lastschrift", excerpt="Der Abschlag … werktags")

    def test_long_excerpt_with_an_ocr_slip_the_model_corrected(self):
        slipped = self.TEXT.replace("abgebucht", "abgebuoht")
        assert _kept(slipped, "Lastschrift", excerpt="von Ihrem Konto abgebucht. Bei Fragen erreichen Sie uns werktags")

    def test_fabricated_excerpt_is_dropped(self):
        reason = admit(_fact("Kündigungsfrist 3 Monate", "Die Kündigungsfrist beträgt drei Monate zum Jahresende"),
                       GroundingText(self.TEXT))
        assert reason == REASON_UNGROUNDED

    def test_a_short_excerpt_needs_to_occur_whole(self):
        assert not _kept(self.TEXT, "x", excerpt="Abschlag 90 EUR")


class TestVolume:
    def test_many_grounded_facts_all_kept(self):
        text = "\n".join(f"Position {i}: Artikel-{i:04d} {i},50 EUR" for i in range(500))
        grounding = GroundingText(text)
        assert all(admit(_fact(f"Artikel-{i:04d}"), grounding) is None for i in range(500))

    def test_hostile_garbage_all_dropped(self):
        text = "Rechnung Nr. 4711 der Beispiel GmbH, Betrag 12,30 EUR, fällig 31.12.2024."
        grounding = GroundingText(text)
        garbage = [_fact(f"Phantom-{i}-xq", f"erfundener Satz Nummer {i} ohne Beleg") for i in range(5000)]
        assert all(admit(f, grounding) == REASON_UNGROUNDED for f in garbage)

    def test_empty_and_non_text_values(self):
        grounding = GroundingText("Betrag 5")
        assert admit(_fact(""), grounding) == REASON_UNGROUNDED_NO_EXCERPT
        assert admit(_fact(None), grounding) == REASON_UNGROUNDED_NO_EXCERPT
        assert admit(_fact(True), grounding) == REASON_UNGROUNDED_NO_EXCERPT
        assert admit(_fact(5), grounding) is None
