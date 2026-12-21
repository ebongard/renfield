"""Bank bookings as fixed-kind Schicht-A facts (#1848) — the pure convention.

`services/bank_facts.py` reads the signed amount of a printed booking, composes
the linkable normalized form, drops the parts the document text does not hold,
and turns the facts of one document back into typed bookings. Every rule has
its negative next to it: a print that does NOT decide stays undecided.

All names are invented. Pure: no model, no database.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

from services.bank_facts import (
    AMOUNT_ZERO,
    BOOKING_KIND,
    FOLD_NUMBERED,
    FOLD_SUFFIX,
    FOLD_SYNONYM,
    NOTE_SIGN_MODEL_DISAGREED,
    PART_AMOUNT_UNGROUNDED,
    PART_BOOKING_DATE_UNGROUNDED,
    PART_BOOKING_DATE_YEAR_UNRESOLVED,
    PART_COUNTERPARTY_UNGROUNDED,
    PART_LINE_NOT_FOUND,
    PART_PURPOSE_UNGROUNDED,
    PART_VALUE_DATE_UNGROUNDED,
    SIGN_CONTRADICTION,
    SIGN_MODEL,
    SIGN_PRINTED,
    SIGN_UNKNOWN,
    compose_booking,
    fold_bank_kind,
    ground_booking_parts,
    parse_bank_facts,
    parse_normalized_booking,
    read_booking_date,
    read_signed_amount,
    resolve_year,
    statement_period,
)
from services.fact_grounding import GroundingText
from services.meter_facts import READ_AMBIGUOUS, READ_CONTRADICTION, READ_MALFORMED_NO_DIGIT, READ_OK

pytestmark = [pytest.mark.unit]

STATEMENT = """Beispielbank eG — Kontoauszug Nr. 3/2024
Zeitraum 01.03.2024 bis 31.03.2024
Bu-Tag  Wert    Vorgang                                          Betrag
01.03.  01.03.  Gutschrift Erika Beispiel Miete Maerz Whg 2 OG   850,00 H
04.03.  04.03.  Lastschrift Stadtwerke Musterstadt Abschlag      120,50 S
15.03.  16.03.  Dauerauftrag Max Muster Nebenkosten              -95,00
Neuer Saldo                                                      2.634,50 H
"""


def _g(text: str = STATEMENT) -> GroundingText:
    return GroundingText(text)


# ---------------------------------------------------------------------------
# Label drift
# ---------------------------------------------------------------------------


class TestFoldBankKind:
    @pytest.mark.parametrize("kind,cls", [
        ("buchung_1", FOLD_NUMBERED), ("buchung_17", FOLD_NUMBERED), ("buchung3", FOLD_NUMBERED),
        ("buchung_soll", FOLD_SUFFIX), ("buchung_gutschrift", FOLD_SUFFIX),
        ("buchung_lastschrift", FOLD_SUFFIX), ("buchung_dauerauftrag", FOLD_SUFFIX),
        ("kontobewegung", FOLD_SYNONYM), ("kontoumsatz", FOLD_SYNONYM),
        ("bank_transaction", FOLD_SYNONYM), ("bank_booking", FOLD_SYNONYM),
    ])
    def test_variants_fold_to_the_fixed_kind(self, kind, cls):
        assert fold_bank_kind(kind) == (BOOKING_KIND, cls)

    @pytest.mark.parametrize("kind", [
        "buchung", "buchungsdatum", "buchungstext", "buchung_xyz", "umsatz", "saldo_neu",
        "transaction", "booking", "buchung_12345", "gesamtbetrag",
    ])
    def test_other_labels_stay(self, kind):
        """Negative control: the fixed kind itself and everything outside the
        closed lists is left alone (`umsatz` on an invoice is revenue)."""
        assert fold_bank_kind(kind) == (kind, None)


# ---------------------------------------------------------------------------
# The signed amount
# ---------------------------------------------------------------------------


class TestReadSignedAmount:
    @pytest.mark.parametrize("printed,expected", [
        ("850,00 H", Decimal("850.00")),
        ("120,50 S", Decimal("-120.50")),
        ("120,50 Soll", Decimal("-120.50")),
        ("850,00 Haben", Decimal("850.00")),
        ("-95,00", Decimal("-95.00")),
        ("−95,00", Decimal("-95.00")),
        ("95,00-", Decimal("-95.00")),
        ("+1.200,00", Decimal("1200.00")),
        ("EUR -12,50", Decimal("-12.50")),
        ("-12,50 EUR", Decimal("-12.50")),
        ("1.234,56 EUR S", Decimal("-1234.56")),
        ("42.10 DR", Decimal("-42.10")),
        ("42.10 CR", Decimal("42.10")),
    ])
    def test_sign_from_the_print(self, printed, expected):
        amount, source, status, _notes = read_signed_amount(printed, None, "de")
        assert (amount, source, status) == (expected, SIGN_PRINTED, READ_OK)

    def test_sign_from_the_model_when_the_print_has_none(self):
        """A statement with separate debit/credit columns prints no sign."""
        assert read_signed_amount("120,50", -120.5, "de")[:3] == (Decimal("-120.50"), SIGN_MODEL, READ_OK)
        assert read_signed_amount("850,00", 850, "de")[:3] == (Decimal("850.00"), SIGN_MODEL, READ_OK)
        assert read_signed_amount("850,00", "850.00", "de")[:3] == (Decimal("850.00"), SIGN_MODEL, READ_OK)

    def test_no_sign_anywhere_is_no_amount(self):
        """Negative: no print sign and no signed number -- not guessed positive."""
        assert read_signed_amount("120,50", None, "de")[:3] == (None, None, SIGN_UNKNOWN)
        assert read_signed_amount("120,50", 0, "de")[:3] == (None, None, SIGN_UNKNOWN)
        assert read_signed_amount("120,50", True, "de")[:3] == (None, None, SIGN_UNKNOWN)
        assert read_signed_amount("120,50", "n/a", "de")[:3] == (None, None, SIGN_UNKNOWN)

    def test_the_print_wins_over_the_model_and_the_disagreement_is_noted(self):
        amount, source, status, notes = read_signed_amount("120,50 S", 120.5, "de")
        assert (amount, source, status) == (Decimal("-120.50"), SIGN_PRINTED, READ_OK)
        assert notes == [NOTE_SIGN_MODEL_DISAGREED]
        # Negative: agreeing signs note nothing.
        assert read_signed_amount("120,50 S", -120.5, "de")[3] == []

    def test_two_contradicting_marks_are_no_amount(self):
        assert read_signed_amount("-120,50 H", None, "de")[:3] == (None, None, SIGN_CONTRADICTION)
        # Negative: two marks of the same direction are one direction.
        assert read_signed_amount("-120,50 S", None, "de")[0] == Decimal("-120.50")

    def test_zero_is_no_booking(self):
        assert read_signed_amount("0,00 H", None, "de")[:3] == (None, None, AMOUNT_ZERO)

    def test_ambiguous_separator_follows_the_document_language(self):
        assert read_signed_amount("1.234 S", None, "de")[0] == Decimal("-1234")
        assert read_signed_amount("1.234 S", None, "en")[0] == Decimal("-1.234")
        # Negative: no language and no number from the model -- undecided.
        assert read_signed_amount("1.234 S", None, None)[:3] == (None, None, READ_AMBIGUOUS)
        # The model's number decides only between the two readings ...
        assert read_signed_amount("1.234", -1234, None)[0] == Decimal("-1234")
        # ... and contradicts the language rule rather than overriding it.
        assert read_signed_amount("1.234 S", 1.234, "de")[:3] == (None, None, READ_CONTRADICTION)

    def test_unreadable_print(self):
        assert read_signed_amount("siehe Anlage", -5, "de")[:3] == (None, None, READ_MALFORMED_NO_DIGIT)
        assert read_signed_amount(None, -5, "de")[0] is None
        assert read_signed_amount(12.5, -5, "de")[0] is None


# ---------------------------------------------------------------------------
# Write end
# ---------------------------------------------------------------------------


class TestComposeBooking:
    def test_full_form(self):
        normalized, amount = compose_booking(
            "120,50 S", amount_hint=-120.5, currency="EUR",
            booking_date=date(2024, 3, 4), value_date=date(2024, 3, 4),
            counterparty="  Stadtwerke   Musterstadt ", purpose="Abschlag", language="de")
        assert amount == Decimal("-120.50")
        assert json.loads(normalized) == {
            "amount": "-120.50", "sign": "printed", "currency": "EUR",
            "booking_date": "2024-03-04", "value_date": "2024-03-04",
            "counterparty": "Stadtwerke Musterstadt", "purpose": "Abschlag"}
        # Compact, sorted, umlauts kept readable.
        assert normalized.startswith('{"amount":"-120.50","booking_date"')

    def test_optional_fields_only_when_stated(self):
        normalized, _ = compose_booking("850,00 H", language="de", currency="EURO",
                                        counterparty=" ", purpose=17)
        assert json.loads(normalized) == {"amount": "850.00", "sign": "printed"}

    def test_long_purpose_is_not_clipped(self):
        purpose = "SVWZ+ " + "Miete Maerz Whg 2 OG Musterstrasse 1 " * 20
        normalized, _ = compose_booking("850,00 H", purpose=purpose, language="de")
        assert parse_normalized_booking(normalized)["purpose"] == " ".join(purpose.split())

    def test_separators_in_free_text_survive(self):
        normalized, _ = compose_booking("850,00 H", counterparty='Muster; "GbR" = Max', language="de",
                                        purpose="a=b;c")
        parsed = parse_normalized_booking(normalized)
        assert parsed["counterparty"] == 'Muster; "GbR" = Max' and parsed["purpose"] == "a=b;c"

    def test_no_amount_no_form_and_the_reason(self):
        problems: list[str] = []
        assert compose_booking("120,50", language="de", problems=problems) == (None, None)
        assert problems == [SIGN_UNKNOWN]

    def test_notes_are_collected(self):
        notes: list[str] = []
        compose_booking("120,50 S", amount_hint=120.5, language="de", notes=notes)
        assert notes == [NOTE_SIGN_MODEL_DISAGREED]


# ---------------------------------------------------------------------------
# Read end
# ---------------------------------------------------------------------------


class TestParseNormalizedBooking:
    def test_round_trip(self):
        normalized, _ = compose_booking("95,00-", booking_date=date(2024, 3, 15),
                                        value_date=date(2024, 3, 16), language="de", currency="EUR")
        assert parse_normalized_booking(normalized) == {
            "amount": Decimal("-95.00"), "sign": "printed", "currency": "EUR",
            "booking_date": date(2024, 3, 15), "value_date": date(2024, 3, 16)}

    @pytest.mark.parametrize("raw", [
        None, "", 17, "meter=1;reading=2;role=end", "{", "[]", "{}",
        '{"amount":"-1.00"}',                                  # no sign
        '{"sign":"printed"}',                                  # no amount
        '{"amount":"1,00","sign":"printed"}',                  # not a plain decimal
        '{"amount":"0.00","sign":"printed"}',                  # zero
        '{"amount":"1.00","sign":"guess"}',                    # unknown sign source
        '{"amount":"1.00","sign":"model","iban":"DE00"}',      # unknown key
        '{"amount":"1.00","sign":"model","currency":"eur"}',   # not a code
        '{"amount":"1.00","sign":"model","purpose":""}',       # empty field
        '{"amount":"1.00","sign":"model","purpose":3}',        # not text
        '{"amount":"1.00","sign":"model","booking_date":"15.03.2024"}',
        '{"amount":"1.00","sign":"model","value_date":"2024-02-30"}',
    ])
    def test_anything_off_is_none(self, raw):
        assert parse_normalized_booking(raw) is None


# ---------------------------------------------------------------------------
# Grounding of the parts
# ---------------------------------------------------------------------------


class TestDayMonths:
    def test_day_and_month_without_a_year(self):
        assert {(1, 3), (4, 3), (15, 3), (16, 3)} <= _g().day_months

    def test_full_dates_and_amounts_are_no_day_month(self):
        """Negative: `01.03.2024` and `2.634,50` are not read as day.month."""
        g = GroundingText("Zeitraum 01.03.2024 Saldo 2.634,50 Betrag 12.05")
        assert g.day_months == set()

    def test_impossible_day_month_is_skipped(self):
        assert GroundingText("Vorgang 45.13. und 31.12.").day_months == {(31, 12)}


LINE_STADTWERKE = "04.03.  04.03.  Lastschrift Stadtwerke Musterstadt Abschlag      120,50 S"
LINE_MUSTER = "15.03.  16.03.  Dauerauftrag Max Muster Nebenkosten              -95,00"
LINE_BEISPIEL = "01.03.  01.03.  Gutschrift Erika Beispiel Miete Maerz Whg 2 OG   850,00 H"


class TestGroundBookingParts:
    """Every part must stand in the booking's OWN line -- the line(s) its
    verbatim excerpt covers -- never just somewhere in the statement."""

    def _form(self, **kw):
        normalized, _ = compose_booking(kw.pop("printed", "120,50 S"), language="de", **kw)
        return normalized

    def test_everything_printed_in_its_line_stays_unchanged(self):
        form = self._form(booking_date=date(2024, 3, 4), value_date="04.03.",
                          counterparty="Stadtwerke Musterstadt", purpose="Abschlag")
        out, dropped = ground_booking_parts(form, _g(), "120,50 S", LINE_STADTWERKE)
        assert dropped == []
        assert parse_normalized_booking(out)["value_date"] == date(2024, 3, 4)

    def test_a_part_of_another_line_is_dropped_though_the_text_holds_it(self):
        """Negative control for the line scope: each part is in the statement,
        but in the Stadtwerke line, not in this booking's (Erika Beispiel)."""
        form = self._form(printed="850,00 H", booking_date=date(2024, 3, 4),
                          counterparty="Stadtwerke Musterstadt", purpose="Abschlag")
        out, dropped = ground_booking_parts(form, _g(), "850,00 H", LINE_BEISPIEL)
        assert dropped == [PART_BOOKING_DATE_UNGROUNDED, PART_COUNTERPARTY_UNGROUNDED,
                           PART_PURPOSE_UNGROUNDED]
        assert parse_normalized_booking(out) == {"amount": Decimal("850.00"), "sign": "printed"}

    def test_an_amount_of_another_line_takes_the_whole_form(self):
        form = self._form(printed="120,50 S", counterparty="Erika Beispiel")
        assert ground_booking_parts(form, _g(), "120,50 S", LINE_BEISPIEL) == (None, [PART_AMOUNT_UNGROUNDED])

    def test_the_excerpt_may_be_part_of_the_line_or_span_a_wrapped_line(self):
        form = self._form(printed="-95,00", counterparty="Max Muster", purpose="Nebenkosten")
        assert ground_booking_parts(form, _g(), "-95,00", "Dauerauftrag Max Muster")[1] == []
        wrapped = "Beispielbank\n15.03. Dauerauftrag Max\nMuster Nebenkosten -95,00\n20.03. Max Muster 12,00 S\n"
        excerpt = "15.03. Dauerauftrag Max Muster Nebenkosten -95,00"
        assert ground_booking_parts(form, _g(wrapped), "-95,00", excerpt)[1] == []

    def test_of_several_lines_holding_the_excerpt_the_one_with_the_amount_counts(self):
        text = ("Zeitraum 01.03.2024 bis 31.03.2024\n"
                "01.03. Dauerauftrag Max Muster Miete 700,00 H\n"
                "15.03. Dauerauftrag Max Muster Miete 720,00 H\n")
        form = self._form(printed="720,00 H", booking_date="15.03.")
        out, dropped = ground_booking_parts(form, _g(text), "720,00 H", "Dauerauftrag Max Muster Miete")
        assert dropped == [] and parse_normalized_booking(out)["booking_date"] == date(2024, 3, 15)

    def test_an_excerpt_that_is_no_verbatim_line_keeps_only_the_amount(self):
        form = self._form(printed="850,00 H", booking_date=date(2024, 3, 1), counterparty="Erika Beispiel")
        out, dropped = ground_booking_parts(form, _g(), "850,00 H", "Gutschrift ... Whg 2 OG")
        assert dropped == [PART_LINE_NOT_FOUND]
        assert parse_normalized_booking(out) == {"amount": Decimal("850.00"), "sign": "printed"}
        assert ground_booking_parts(self._form(printed="777,77 S"), _g(), "777,77 S", None) == (
            None, [PART_AMOUNT_UNGROUNDED])

    def test_day_month_line_takes_the_year_from_the_statement_period(self):
        """`15.03.` on the line, 2024 only inside the full period dates."""
        form = self._form(printed="-95,00", booking_date="15.03.", value_date="16.03.")
        text = STATEMENT.replace("Kontoauszug Nr. 3/2024", "Kontoauszug Nr. 3")
        out, dropped = ground_booking_parts(form, _g(text), "-95,00", LINE_MUSTER)
        parsed = parse_normalized_booking(out)
        assert dropped == [] and (parsed["booking_date"], parsed["value_date"]) == (
            date(2024, 3, 15), date(2024, 3, 16))

    def test_a_bare_year_elsewhere_is_no_period(self):
        """Negative control for the old rule (year printed anywhere): `Auszug
        2024` fixes no period, so the year-less date stays out."""
        form = self._form(printed="-95,00", booking_date="15.03.")
        out, dropped = ground_booking_parts(form, _g("Auszug 2024\n15.03. Max Muster -95,00"), "-95,00",
                                            "15.03. Max Muster -95,00")
        assert dropped == [PART_BOOKING_DATE_YEAR_UNRESOLVED]
        assert "booking_date" not in parse_normalized_booking(out)

    def test_the_models_year_never_decides_a_year_less_print(self):
        """The model answered 2023 (or 2025) for a `15.03.` line: the period says 2024."""
        for wrong in (date(2023, 3, 15), date(2025, 3, 15)):
            form = self._form(printed="-95,00", booking_date=wrong)
            out, dropped = ground_booking_parts(form, _g(), "-95,00", LINE_MUSTER)
            assert dropped == [] and parse_normalized_booking(out)["booking_date"] == date(2024, 3, 15)

    def test_a_date_the_line_does_not_print_is_dropped(self):
        form = self._form(printed="-95,00", value_date=date(2024, 3, 17))
        out, dropped = ground_booking_parts(form, _g(), "-95,00", LINE_MUSTER)
        assert dropped == [PART_VALUE_DATE_UNGROUNDED]
        assert parse_normalized_booking(out) == {"amount": Decimal("-95.00"), "sign": "printed"}

    def test_counterparty_and_purpose_not_in_the_line_are_dropped(self):
        form = self._form(counterparty="Erfundene Firma AG", purpose="Rechnung 4711 Wartung Heizung")
        out, dropped = ground_booking_parts(form, _g(), "120,50 S", LINE_STADTWERKE)
        assert dropped == [PART_COUNTERPARTY_UNGROUNDED, PART_PURPOSE_UNGROUNDED]
        assert "counterparty" not in parse_normalized_booking(out)

    def test_shortened_purpose_with_an_ellipsis_stays(self):
        form = self._form(printed="850,00 H", purpose="Gutschrift Erika Beispiel ... Whg 2 OG")
        assert ground_booking_parts(form, _g(), "850,00 H", LINE_BEISPIEL)[1] == []

    def test_an_amount_the_text_does_not_print_takes_the_whole_form(self):
        form = self._form(printed="777,77 S")
        assert ground_booking_parts(form, _g(), "777,77 S", LINE_MUSTER) == (None, [PART_AMOUNT_UNGROUNDED])

    def test_a_column_layout_amount_is_grounded_by_its_verbatim_print(self):
        """`03      180,00 H` collapses to `03 180,00`, which the number matcher
        reads as 3180 -- the verbatim print still holds the booking."""
        line = "01.03.  Gutschrift Max Muster Vorauszahlung 03      180,00 H"
        text = f"Kontoauszug 3/2024\n{line}\n"
        form = self._form(printed="180,00 H")
        assert not _g(text).holds_number(Decimal("180.00"))
        assert ground_booking_parts(form, _g(text), "180,00 H", line) == (form, [])
        # Negative: without the print (or with one the text does not hold) it goes.
        assert ground_booking_parts(form, _g(text), None, line) == (None, [PART_AMOUNT_UNGROUNDED])
        assert ground_booking_parts(form, _g(text), "181,00 H", line) == (None, [PART_AMOUNT_UNGROUNDED])

    def test_a_form_of_another_convention_is_left_alone(self):
        assert ground_booking_parts("DE0012345", _g()) == ("DE0012345", [])


class TestYearOfAYearLessDate:
    def test_read_booking_date_keeps_the_print(self):
        assert read_booking_date("2024-03-15") == "2024-03-15"
        assert read_booking_date("15.03.2024") == "2024-03-15"
        assert read_booking_date("15.03.") == "--03-15"
        assert read_booking_date("15.03") == "--03-15"
        assert read_booking_date("--03-15") == "--03-15"
        assert read_booking_date("29.02.") == "--02-29"
        assert read_booking_date(date(2024, 3, 15)) == "2024-03-15"
        for bad in ("31.02.", "15.13.2024", "März", "", None, 15, "15.03.24"):
            assert read_booking_date(bad) is None, bad

    def test_a_stored_form_never_holds_a_year_less_date(self):
        form, _ = compose_booking("850,00 H", booking_date="15.03.", language="de")
        assert '"--03-15"' in form                        # open until grounding ...
        assert parse_normalized_booking(form) is None     # ... and never read as a booking

    def test_the_printed_period_wins_over_other_dates(self):
        text = "Kontoauszug\nZeitraum 01.03.2024 bis 31.03.2024\nZinsabschluss 31.12.2025\n"
        assert statement_period(_g(text)) == (date(2024, 3, 1), date(2024, 3, 31))
        assert statement_period(_g("vom 01.03.2024 - 31.03.2024")) == (date(2024, 3, 1), date(2024, 3, 31))

    def test_without_a_printed_period_the_span_of_the_full_dates(self):
        text = "alter Kontostand vom 29.02.2024\n04.03. Stadtwerke 120,50 S\nneuer Kontostand vom 31.03.2024"
        assert statement_period(_g(text)) == (date(2024, 2, 29), date(2024, 3, 31))
        assert statement_period(_g("Auszug 3/2024\n30.12.  02.01. Miete 850,00 H")) is None

    def test_resolve_year_only_when_the_period_holds_the_day_once(self):
        turn = (date(2024, 12, 15), date(2025, 1, 14))
        assert resolve_year(30, 12, turn) == date(2024, 12, 30)
        assert resolve_year(2, 1, turn) == date(2025, 1, 2)
        assert resolve_year(30, 12, (date(2025, 1, 1), date(2025, 1, 31))) is None   # outside
        assert resolve_year(15, 3, (date(2023, 1, 1), date(2024, 12, 31))) is None   # twice
        assert resolve_year(29, 2, (date(2023, 2, 1), date(2023, 3, 31))) is None    # no such day
        assert resolve_year(15, 3, None) is None


# ---------------------------------------------------------------------------
# parse_bank_facts
# ---------------------------------------------------------------------------


def _row(fid, value, normalized, kind=BOOKING_KIND, document_id=7, excerpt="x"):
    return {"id": fid, "document_id": document_id, "kind": kind, "value": value,
            "normalized_value": normalized, "excerpt": excerpt, "category": "universal"}


class TestParseBankFacts:
    def test_typed_bookings_in_fact_order_and_skips_counted(self):
        a, _ = compose_booking("850,00 H", counterparty="Erika Beispiel", language="de",
                               booking_date=date(2024, 3, 1))
        b, _ = compose_booking("120,50 S", language="de")
        facts = [
            _row(1, "850,00 H", a),
            _row(2, "Beispielbank eG", None, kind="aussteller"),
            _row(3, "120,50 S", b, excerpt=None),
            _row(4, "120,50", None),                        # old free fact: skipped
            _row(5, None, b),                               # no printed value: skipped
            "not a mapping",
        ]
        result = parse_bank_facts(facts)
        assert result.skipped == 2
        assert [(x.fact_id, x.amount, x.sign) for x in result.bookings] == [
            (1, Decimal("850.00"), SIGN_PRINTED), (3, Decimal("-120.50"), SIGN_PRINTED)]
        first = result.bookings[0]
        assert first.counterparty == "Erika Beispiel" and first.booking_date == date(2024, 3, 1)
        assert first.excerpt == "x" and result.bookings[1].excerpt is None

    def test_two_equal_bookings_stay_two(self):
        a, _ = compose_booking("9,99 S", language="de")
        assert len(parse_bank_facts([_row(1, "9,99 S", a), _row(2, "9,99 S", a)]).bookings) == 2

    def test_no_cap_on_the_number_of_bookings(self):
        facts = []
        for i in range(1, 501):
            form, _ = compose_booking(f"{i},00 S", language="de")
            facts.append(_row(i, f"{i},00 S", form))
        assert len(parse_bank_facts(facts).bookings) == 500

    def test_facts_of_several_documents_are_refused(self):
        a, _ = compose_booking("9,99 S", language="de")
        with pytest.raises(ValueError):
            parse_bank_facts([_row(1, "9,99 S", a, document_id=1), _row(2, "9,99 S", a, document_id=2)])
