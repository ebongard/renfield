"""Meter facts convention (services/meter_facts.py) — write end, read end, round trip.

Pure: no database, no model. All values are synthetic. The negative controls
matter most here — a reading that cannot be read with certainty must be
skipped, never guessed, and two meters in one document must stay apart.
"""
from datetime import date
from decimal import Decimal

import pytest

from services.meter_facts import (
    MALFORMED_REASONS,
    METER_NUMBER_KIND,
    METER_READING_KIND,
    NOTE_METER_IS_UNIT,
    NOTE_TRAILING_DIGITS,
    NOTE_TRAILING_TEXT,
    READ_AMBIGUOUS,
    READ_CONTRADICTION,
    READ_MALFORMED_DATE,
    READ_MALFORMED_GROUPING,
    READ_MALFORMED_NO_DIGIT,
    READ_MALFORMED_NOT_TEXT,
    READ_MALFORMED_SIGN,
    READ_OK,
    READ_SEVERAL_NUMBERS,
    READ_SPLIT_NUMBER,
    ROLE_END,
    ROLE_START,
    ROLE_UNKNOWN,
    _clean_unit,
    clean_language,
    clean_meter_id,
    compose_reading,
    parse_meter_facts,
    parse_printed_reading,
    read_printed,
)

pytestmark = [pytest.mark.unit]


def _number(fact_id, value, document_id=7):
    return {"id": fact_id, "document_id": document_id, "category": "identifier",
            "kind": METER_NUMBER_KIND, "value": value,
            "normalized_value": "".join(value.split())}


def _reading(fact_id, value, normalized, document_id=7):
    return {"id": fact_id, "document_id": document_id, "category": "universal",
            "kind": METER_READING_KIND, "value": value, "normalized_value": normalized}


class TestPrintedReading:
    @pytest.mark.parametrize("printed,expected,unit", [
        ("4567", Decimal("4567"), None),
        ("004567 kWh", Decimal("4567"), "kWh"),
        ("12.345,6 kWh", Decimal("12345.6"), "kWh"),      # German grouping + decimal
        ("12,345.6 kWh", Decimal("12345.6"), "kWh"),      # English grouping + decimal
        ("1.234.567", Decimal("1234567"), None),          # several marks = thousands
        ("123,45 m3", Decimal("123.45"), "m3"),           # lone comma, 2 places = decimal
        ("123.4", Decimal("123.4"), None),
        ("  815,0  m³ ", Decimal("815.0"), "m³"),
    ])
    def test_unambiguous(self, printed, expected, unit):
        assert parse_printed_reading(printed) == (expected, unit)

    @pytest.mark.parametrize("printed", ["12.345", "12.345 kWh", "1,234 m3"])
    def test_ambiguous_separator_is_not_guessed(self, printed):
        """One mark followed by exactly three digits: decimal or thousands —
        the print alone cannot tell, so there is no value without a hint."""
        assert parse_printed_reading(printed) is None

    def test_ambiguous_separator_resolved_by_a_matching_hint(self):
        assert parse_printed_reading("12.345 kWh", hint=12345) == (Decimal("12345"), "kWh")
        assert parse_printed_reading("12.345 kWh", hint=12.345) == (Decimal("12.345"), "kWh")
        assert parse_printed_reading("12.345 kWh", hint="12345") == (Decimal("12345"), "kWh")

    @pytest.mark.parametrize("hint", [99999, "viel", True, None, -12345, [12345]])
    def test_hint_that_matches_neither_reading_resolves_nothing(self, hint):
        assert parse_printed_reading("12.345 kWh", hint=hint) is None

    def test_hint_never_overrides_an_unambiguous_print(self):
        assert parse_printed_reading("12.345,6", hint=1) == (Decimal("12345.6"), None)

    @pytest.mark.parametrize("printed", [
        "", "kWh", "1.23.4567", "12,34,5", "1.2345,6", "1,2,3.4", None, 4567, ["4567"],
    ])
    def test_malformed_is_rejected(self, printed):
        assert parse_printed_reading(printed) is None

    @pytest.mark.parametrize("printed,expected,unit", [
        ("Stand: 4567", Decimal("4567"), None),
        ("ca. 4567 kWh", Decimal("4567"), "kWh"),
        ("Zählerstand neu: 12.345,6 kWh", Decimal("12345.6"), "kWh"),
        ("Endstand 0,0 kWh", Decimal("0.0"), "kWh"),
    ])
    def test_a_label_in_front_of_the_only_number_is_read(self, printed, expected, unit):
        """The model was asked for the reading alone and sent its label with
        it: with ONE number in the value, which number is meant is printed."""
        assert parse_printed_reading(printed) == (expected, unit)

    @pytest.mark.parametrize("printed", [
        "Stand 2024: 12.345,6", "am 31.12.2024: 15.912,0 kWh", "Zähler 2: 4567",
    ])
    def test_a_label_with_several_numbers_is_not_read(self, printed):
        """Negative control: a year, a date or a register number in the label
        — nothing says which number is the reading."""
        assert read_printed(printed, language="de") == (None, None, READ_SEVERAL_NUMBERS)

    @pytest.mark.parametrize("printed", ["-5", "Stand: -5", "Saldo: +12,5", "Differenz \u22124567"])
    def test_a_sign_in_front_makes_it_no_reading(self, printed):
        assert read_printed(printed, language="de")[0] is None

    @pytest.mark.parametrize("printed", ["12 345,6 kWh", "1 234", "Stand: 12 345", "1 234 567"])
    def test_a_blank_inside_the_number_is_refused_not_read_as_its_first_part(self, printed):
        """"12 345,6" used to come out as 12 — a wrong value, silently."""
        assert read_printed(printed, language="de") == (None, None, READ_SPLIT_NUMBER)

    @pytest.mark.parametrize("printed,expected", [("4567 3x", "4567"), ("12 34", "12"), ("12 3456", "12")])
    def test_a_blank_that_is_no_thousands_mark_is_left_alone(self, printed, expected):
        """Control: only 1-3 digits, a blank and exactly three digits look like
        a blank thousands mark; anything else reads as before."""
        assert read_printed(printed, language="de")[::2] == (Decimal(expected), READ_OK)

    def test_trailing_prose_is_not_taken_for_a_unit(self):
        assert parse_printed_reading("4567 am 31.12.2024") == (Decimal("4567"), None)
        assert parse_printed_reading("4567 3x") == (Decimal("4567"), None)


class TestWhyNoNumber:
    """Every branch that finds no number names itself, content-free. The
    parsing is unchanged: these tests pin WHICH branch, not a new reading."""

    @pytest.mark.parametrize("printed,reason", [
        (None, READ_MALFORMED_NOT_TEXT), (4567, READ_MALFORMED_NOT_TEXT), (["4567"], READ_MALFORMED_NOT_TEXT),
        ("", READ_MALFORMED_NO_DIGIT), ("kWh", READ_MALFORMED_NO_DIGIT), ("Stand: kein Wert", READ_MALFORMED_NO_DIGIT),
        ("-5", READ_MALFORMED_SIGN), ("Stand: -5", READ_MALFORMED_SIGN), ("Saldo: +12,5", READ_MALFORMED_SIGN),
        ("Differenz \u22124567", READ_MALFORMED_SIGN),
        ("31.12.2024", READ_MALFORMED_DATE), ("1.6.24", READ_MALFORMED_DATE), ("01.02.2024 kWh", READ_MALFORMED_DATE),
        ("1.23.4567", READ_MALFORMED_GROUPING), ("12,34,5", READ_MALFORMED_GROUPING),
        ("1.2345,6", READ_MALFORMED_GROUPING), ("1,2,3.4", READ_MALFORMED_GROUPING),
        ("32.12.2024", READ_MALFORMED_GROUPING), ("31.13.2024", READ_MALFORMED_GROUPING),
    ])
    def test_each_branch_has_its_reason(self, printed, reason):
        assert read_printed(printed, language="de") == (None, None, reason)

    @pytest.mark.parametrize("printed", ["1.234.567", "12.345,6", "4567", "12.12"])
    def test_numbers_that_merely_resemble_a_date_are_still_read(self, printed):
        """Negative control: date-likeness is only asked once no number came out."""
        assert read_printed(printed, language="de")[2] == READ_OK

    def test_the_reasons_are_exhaustive_and_distinct(self):
        assert len(set(MALFORMED_REASONS)) == 5
        assert all(r.startswith("malformed_") for r in MALFORMED_REASONS)

    @pytest.mark.parametrize("printed,notes", [
        ("4567 laut Ablesung", [NOTE_TRAILING_TEXT]),
        ("4567 kWh (geschaetzt)", [NOTE_TRAILING_TEXT]),
        ("4567 am 31.12.2024", [NOTE_TRAILING_DIGITS]),
        ("2024-12-31", [NOTE_TRAILING_DIGITS]),
        # negative controls: a unit, nothing, or nothing read at all
        ("4567 kWh", []), ("4567", []), ("  815,0  m³ ", []), ("Stand: kein Wert", []), ("12.345", []),
    ])
    def test_text_behind_a_read_number_is_noted_not_refused(self, printed, notes):
        found: list[str] = []
        problems: list[str] = []
        normalized = compose_reading(printed, notes=found, problems=problems)
        assert found == notes
        if notes:
            assert normalized is not None and not problems   # the value stands


class TestMeterIsUnit:
    """The model put the unit into `meter` ("m3"): both readings attached to a
    phantom meter "m3". A unit token is no meter."""

    @pytest.mark.parametrize("meter", ["m3", "M3", "m³", "m 3", " kWh ", "KWH", "MWh", "Wh", "l", "Liter",
                                       "cbm", "GJ", "gj"])
    def test_a_unit_token_is_no_meter_and_becomes_the_unit(self, meter):
        notes: list[str] = []
        normalized = compose_reading("4567", meter=meter, role="end", language="de", notes=notes)
        assert normalized == f"reading=4567;unit={''.join(meter.split())};role=end"
        assert notes == [NOTE_METER_IS_UNIT]

    def test_a_given_unit_wins_over_the_unit_in_meter(self):
        assert compose_reading("4567", meter="m3", unit="kWh") == "reading=4567;unit=kWh;role=unknown"
        assert compose_reading("4567 kWh", meter="m3") == "reading=4567;unit=kWh;role=unknown"

    def test_counted_even_when_the_reading_cannot_be_read(self):
        notes: list[str] = []
        problems: list[str] = []
        assert compose_reading("12.345", meter="m3", notes=notes, problems=problems) is None
        assert notes == [NOTE_METER_IS_UNIT] and problems == [READ_AMBIGUOUS]

    @pytest.mark.parametrize("meter", ["M3-4471", "m3x", "1ESY1100456789", "kWh-Zaehler 7", "L-12", "GJ1"])
    def test_a_real_id_stays_a_meter(self, meter):
        """Negative control: an id that merely starts like a unit is a meter."""
        notes: list[str] = []
        normalized = compose_reading("4567", meter=meter, notes=notes)
        assert normalized.startswith(f"meter={''.join(meter.split())};reading=4567")
        assert notes == []


class TestDocumentLanguageRule:
    """An ambiguous separator is read by the conventions of the DOCUMENT's
    language — where that convention is fixed (de, en), and nowhere else."""

    @pytest.mark.parametrize("printed,language,expected", [
        ("12.345 kWh", "de", Decimal("12345")),      # German: the dot groups
        ("12,345 m3", "de", Decimal("12.345")),      # German: the comma is the decimal sign
        ("12.345 kWh", "en", Decimal("12.345")),     # English: the reverse
        ("12,345 kWh", "en", Decimal("12345")),
        ("12.345", "de-AT", Decimal("12345")),       # region subtags follow the language
        ("12.345", "de_CH", Decimal("12345")),
        ("12.345", " DE ", Decimal("12345")),
        ("12,345", "en-GB", Decimal("12345")),
    ])
    def test_language_decides_the_ambiguous_separator(self, printed, language, expected):
        value, _unit, status = read_printed(printed, language=language)
        assert (value, status) == (expected, READ_OK)

    @pytest.mark.parametrize("language", [None, "", "fr", "it", "nl", "xx", "deutsch!", 7, ["de"]])
    def test_other_or_no_language_keeps_the_strict_rule(self, language):
        """Negative control: French and Italian print 12.345 like German does —
        the convention is still not assumed for them."""
        assert read_printed("12.345 kWh", language=language) == (None, "kWh", READ_AMBIGUOUS)
        assert read_printed("12.345 kWh", hint=12345, language=language) == (
            Decimal("12345"), "kWh", READ_OK)

    @pytest.mark.parametrize("language,hint", [
        ("de", 12.345),      # German rule says 12345, the model says 12.345
        ("de", 99),          # ... or something that is neither reading
        ("en", 12345),
        ("en", "12345"),
    ])
    def test_language_and_model_number_contradict_nothing_is_stored(self, language, hint):
        assert read_printed("12.345 kWh", hint=hint, language=language) == (
            None, "kWh", READ_CONTRADICTION)

    def test_agreeing_or_unusable_model_number_does_not_contradict(self):
        assert read_printed("12.345", hint=12345, language="de")[::2] == (Decimal("12345"), READ_OK)
        assert read_printed("12.345", hint="viel", language="de")[::2] == (Decimal("12345"), READ_OK)
        assert read_printed("12.345", hint=None, language="en")[::2] == (Decimal("12.345"), READ_OK)

    @pytest.mark.parametrize("language", ["de", "en", None])
    def test_unambiguous_print_is_read_the_same_in_every_language(self, language):
        """The language rule only decides what the print leaves open."""
        assert read_printed("12.345,6", language=language)[::2] == (Decimal("12345.6"), READ_OK)
        assert read_printed("12,345.6", language=language)[::2] == (Decimal("12345.6"), READ_OK)
        assert read_printed("123.4", language=language)[::2] == (Decimal("123.4"), READ_OK)
        assert read_printed("4567", hint=1, language=language)[::2] == (Decimal("4567"), READ_OK)

    @pytest.mark.parametrize("language", ["de", "en", None])
    def test_malformed_stays_malformed_in_every_language(self, language):
        assert read_printed("1.23.4567", language=language) == (None, None, READ_MALFORMED_GROUPING)
        assert read_printed("Stand: kein Wert", language=language) == (None, None, READ_MALFORMED_NO_DIGIT)

    def test_compose_reports_why_there_is_no_normalized_form(self):
        problems: list[str] = []
        assert compose_reading("12.345", problems=problems) is None
        assert compose_reading("12.345", hint=12.345, language="de", problems=problems) is None
        assert compose_reading("unleserlich", language="de", problems=problems) is None
        assert problems == [READ_AMBIGUOUS, READ_CONTRADICTION, READ_MALFORMED_NO_DIGIT]
        assert compose_reading("12.345", language="de", problems=problems) == (
            "reading=12345;role=unknown")
        assert len(problems) == 3     # a reading that was read adds none

    @pytest.mark.parametrize("raw,expected", [
        ("de", "de"), ("DE", "de"), ("de-AT", "de"), ("en_US", "en"), (" en ", "en"),
        ("gsw", "gsw"), ("german", None), ("d", None), ("", None), (None, None), (5, None),
        ("de;drop", None),
    ])
    def test_clean_language(self, raw, expected):
        assert clean_language(raw) == expected


class TestComposeReading:
    def test_all_fields_in_fixed_order(self):
        assert compose_reading(
            "12.345,6", meter="1 EMH 00 1234", unit="kWh",
            reading_date=date(2024, 12, 31), role="end", medium="Strom",
        ) == "meter=1EMH001234;reading=12345.6;unit=kWh;date=2024-12-31;role=end;medium=strom"

    def test_only_reading_and_role_are_mandatory(self):
        assert compose_reading("4567") == "reading=4567;role=unknown"

    def test_unit_falls_back_to_the_printed_one(self):
        assert compose_reading("4567 m3") == "reading=4567;unit=m3;role=unknown"
        assert compose_reading("4567 m3", unit="kWh") == "reading=4567;unit=kWh;role=unknown"

    @pytest.mark.parametrize("raw,stored", [
        ("start", ROLE_START), ("Anfang", ROLE_START), ("alt", ROLE_START),
        ("end", ROLE_END), ("Ende", ROLE_END), ("neu", ROLE_END),
        ("zwischen", ROLE_UNKNOWN), (None, ROLE_UNKNOWN), (3, ROLE_UNKNOWN),
    ])
    def test_role_folded_or_unknown(self, raw, stored):
        assert compose_reading("4567", role=raw) == f"reading=4567;role={stored}"

    def test_unusable_optional_fields_are_dropped_not_repaired(self):
        assert compose_reading(
            "4567", meter="A;B=1", unit="k W h", reading_date="2024-12-31",
            medium="oel",
        ) == "reading=4567;role=unknown"

    def test_no_certain_number_no_normalized_form(self):
        assert compose_reading("12.345", meter="M1") is None
        assert compose_reading("unleserlich", meter="M1") is None


class TestParseMeterFacts:
    def test_round_trip_one_meter_two_readings(self):
        start = compose_reading("11.000,0", meter="M-100", unit="kWh",
                                reading_date=date(2024, 1, 1), role="start", medium="strom")
        end = compose_reading("12.345,6", meter="M-100", unit="kWh",
                              reading_date=date(2024, 12, 31), role="end", medium="strom")
        out = parse_meter_facts([
            _number(1, "M-100"),
            _reading(2, "11.000,0", start),
            _reading(3, "12.345,6", end),
            {"id": 4, "document_id": 7, "kind": "rechnungsdatum", "value": "15.01.2025"},
        ])
        assert out.skipped == 0
        assert [(m.meter_id, m.medium, m.printed, m.fact_id) for m in out.meters] == [
            ("M-100", "strom", "M-100", 1)]
        first, second = out.readings
        assert (first.meter_id, first.value, first.unit, first.reading_date, first.role) == (
            "M-100", Decimal("11000.0"), "kWh", date(2024, 1, 1), ROLE_START)
        assert (second.value, second.reading_date, second.role, second.printed, second.fact_id) == (
            Decimal("12345.6"), date(2024, 12, 31), ROLE_END, "12.345,6", 3)

    def test_two_meters_in_one_document_are_kept_apart(self):
        out = parse_meter_facts([
            _number(1, "S-1"),
            _number(2, "W-2"),
            _reading(3, "500", "meter=S-1;reading=500;unit=kWh;role=end;medium=strom"),
            _reading(4, "80", "meter=W-2;reading=80;unit=m3;role=end;medium=wasser"),
            _reading(5, "450", "meter=S-1;reading=450;unit=kWh;role=start;medium=strom"),
        ])
        assert {m.meter_id: m.medium for m in out.meters} == {"S-1": "strom", "W-2": "wasser"}
        by_meter = {}
        for r in out.readings:
            by_meter.setdefault(r.meter_id, []).append(r.value)
        assert by_meter == {"S-1": [Decimal("500"), Decimal("450")], "W-2": [Decimal("80")]}

    def test_reading_without_meter_is_not_attached_to_the_only_meter(self):
        """Negative control: one meter in the document and a reading that names
        none — the link is not invented."""
        out = parse_meter_facts([
            _number(1, "S-1"),
            _reading(2, "500", "reading=500;role=unknown"),
        ])
        assert [r.meter_id for r in out.readings] == [None]
        assert [m.meter_id for m in out.meters] == ["S-1"]

    def test_meter_named_only_by_a_reading_is_listed(self):
        out = parse_meter_facts([_reading(1, "500", "meter=X9;reading=500;role=end")])
        assert [(m.meter_id, m.fact_id, m.printed) for m in out.meters] == [("X9", None, None)]

    def test_meter_spelling_follows_the_number_fact(self):
        out = parse_meter_facts([
            _number(1, "ab 12"),
            _reading(2, "500", "meter=AB12;reading=500;role=end"),
        ])
        assert [m.meter_id for m in out.meters] == ["ab12"]
        assert out.readings[0].meter_id == "ab12"

    def test_disagreeing_media_leave_the_meter_medium_open(self):
        out = parse_meter_facts([
            _reading(1, "1", "meter=M;reading=1;role=start;medium=strom"),
            _reading(2, "2", "meter=M;reading=2;role=end;medium=gas"),
        ])
        assert [m.medium for m in out.meters] == [None]

    @pytest.mark.parametrize("normalized", [
        None,                                        # older fact, no normalized form
        "",
        "12345",                                     # bare number, not the format
        "meter=M;role=end",                          # no reading
        "meter=M;reading=12.345,6;role=end",         # reading not a plain decimal
        "meter=M;reading=-5;role=end",
        "meter=M;reading=5",                         # no role
        "meter=M;reading=5;role=mitte",
        "meter=M;reading=5;role=end;date=31.12.2024",
        "meter=M;reading=5;role=end;date=2024-02-30",
        "meter=M;reading=5;role=end;medium=oel",
        "meter=M;reading=5;role=end;verbrauch=3",    # unknown field
        "meter=M;reading=5;reading=6;role=end",      # field twice
        "meter=;reading=5;role=end",
        "meter=M N;reading=5;role=end",
        "meter=M;reading=5;role=end;unit=k Wh",
        "meter=M;reading=5;role=end;",
    ])
    def test_malformed_reading_is_skipped_not_guessed(self, normalized):
        out = parse_meter_facts([
            _reading(1, "5", normalized),
            _reading(2, "7", "meter=OK;reading=7;role=end"),
        ])
        assert out.skipped == 1
        assert [(r.meter_id, r.value) for r in out.readings] == [("OK", Decimal("7"))]
        assert [m.meter_id for m in out.meters] == ["OK"]

    def test_drifted_labels_are_not_meter_facts(self):
        """Negative control for the vocabulary: the labels the model used to
        invent are ignored, even with a well-formed normalized value."""
        out = parse_meter_facts([
            {"id": 1, "document_id": 7, "kind": "zaehlerstand_neu", "value": "5",
             "normalized_value": "meter=M;reading=5;role=end"},
            {"id": 2, "document_id": 7, "kind": "verbrauch", "value": "3"},
        ])
        assert (out.meters, out.readings, out.skipped) == ([], [], 0)

    def test_unusable_meter_number_is_skipped(self):
        out = parse_meter_facts([
            {"id": 1, "document_id": 7, "kind": METER_NUMBER_KIND, "value": "  ",
             "normalized_value": None},
            {"id": 2, "document_id": 7, "kind": METER_NUMBER_KIND, "value": "A=1;B"},
        ])
        assert (out.meters, out.skipped) == ([], 2)

    def test_older_meter_number_without_normalized_value_is_read(self):
        out = parse_meter_facts([
            {"id": 1, "document_id": 7, "kind": METER_NUMBER_KIND, "value": "1 EMH 00"},
        ])
        assert [(m.meter_id, m.printed) for m in out.meters] == [("1EMH00", "1 EMH 00")]

    def test_repeated_meter_number_is_one_meter(self):
        out = parse_meter_facts([_number(1, "M-1"), _number(2, "M - 1")])
        assert [(m.meter_id, m.fact_id) for m in out.meters] == [("M-1", 1)]

    def test_facts_of_two_documents_are_refused(self):
        with pytest.raises(ValueError):
            parse_meter_facts([_number(1, "M-1", document_id=7),
                               _reading(2, "5", "meter=M-1;reading=5;role=end", document_id=8)])

    def test_empty_and_non_mapping_input(self):
        assert parse_meter_facts([]).meters == []
        out = parse_meter_facts(["garbage", None, 5])
        assert (out.meters, out.readings, out.skipped) == ([], [], 0)


class TestNoLengthRule:
    """A meter id or unit is kept by grounding in the extractor, not by a
    length: a long id printed on the bill is a real id."""

    def test_a_long_meter_id_is_accepted(self):
        long_id = "DE" + "0" * 70 + "4711"
        assert clean_meter_id(long_id) == long_id

    def test_a_long_unit_is_accepted(self):
        assert _clean_unit("Kilowattstunden") == "Kilowattstunden"

    def test_the_format_separators_are_still_refused(self):
        assert clean_meter_id("A;B") is None and clean_meter_id("A=B") is None
