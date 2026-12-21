"""Lease facts convention (services/lease_facts.py) — write end, read end, round trip.

Pure: no database, no model. All names, addresses and values are invented.
Every reading rule has its negative control: a datum that cannot be read with
certainty is left out, never guessed.
"""
from datetime import date
from decimal import Decimal

import pytest

from services.lease_facts import (
    LEASE_ALLOCATION_KIND,
    LEASE_AREA_KIND,
    LEASE_END_KIND,
    LEASE_HEATING_SHARE_KIND,
    LEASE_KINDS,
    LEASE_OBJECT_KIND,
    LEASE_PARTY_KIND,
    LEASE_PERSONS_KIND,
    LEASE_PREPAYMENT_KIND,
    LEASE_START_KIND,
    PART_DATE_UNGROUNDED,
    PART_TEXT_UNGROUNDED,
    UNREAD_DATE,
    UNREAD_DATE_CONTRADICTION,
    UNREAD_ITEMS,
    UNREAD_NOT_A_COUNT,
    UNREAD_NOT_A_PERCENT,
    UNREAD_NOT_AN_AREA,
    UNREAD_NUMBER,
    UNREAD_TEXT,
    UNREAD_TOKEN,
    compose_lease_fact,
    fold_lease_kind,
    ground_lease_parts,
    parse_lease_facts,
    parse_normalized_lease,
    read_number,
)

pytestmark = [pytest.mark.unit]


def _compose(kind, printed, language="de", amount_hint=None, **entry):
    problems: list[str] = []
    out = compose_lease_fact(kind, printed, entry, amount_hint=amount_hint,
                             language=language, problems=problems)
    return out, problems


# ---------------------------------------------------------------------------
# The kinds
# ---------------------------------------------------------------------------


def test_nine_fixed_kinds_fit_the_kind_column():
    assert LEASE_KINDS == {
        "mietvertrag_partei", "mietobjekt", "wohnflaeche", "mietbeginn", "mietende",
        "personenzahl", "vorauszahlung", "umlage_betriebskosten", "heizkosten_verbrauchsanteil"}
    assert all(len(k) <= 32 for k in LEASE_KINDS)


def test_compose_refuses_a_kind_that_is_not_a_lease_kind():
    with pytest.raises(ValueError):
        compose_lease_fact("aussteller", "Beispiel GmbH", {})


# ---------------------------------------------------------------------------
# Write end, kind by kind
# ---------------------------------------------------------------------------


class TestParty:
    @pytest.mark.parametrize("role,want", [("vermieter", "role=vermieter"), ("Mieter", "role=mieter"),
                                           (" MIETER ", "role=mieter")])
    def test_role_from_the_closed_list(self, role, want):
        assert _compose(LEASE_PARTY_KIND, "Erika Beispiel", role=role) == (want, [])

    @pytest.mark.parametrize("role", ["landlord", "buerge", 1, ["mieter"]])
    def test_role_outside_the_list_is_dropped_and_counted(self, role):
        assert _compose(LEASE_PARTY_KIND, "Erika Beispiel", role=role) == (None, [UNREAD_TOKEN])

    def test_no_role_is_no_normalized_form_and_no_problem(self):
        assert _compose(LEASE_PARTY_KIND, "Erika Beispiel") == (None, [])


class TestObject:
    def test_unit_label_and_floor_as_printed_blanks_collapsed(self):
        assert _compose(LEASE_OBJECT_KIND, "Musterweg 5, 12345 Beispielstadt",
                        unit_label="Whg.  3 ", floor=2) == ("unit_label=Whg. 3;floor=2", [])

    def test_a_separator_of_the_format_refuses_the_part_not_escapes_it(self):
        assert _compose(LEASE_OBJECT_KIND, "Musterweg 5", unit_label="A;3", floor="EG=links") == (
            None, [UNREAD_TEXT, UNREAD_TEXT])

    def test_non_text_part_is_refused(self):
        assert _compose(LEASE_OBJECT_KIND, "Musterweg 5", unit_label={"x": 1}) == (None, [UNREAD_TEXT])


class TestArea:
    @pytest.mark.parametrize("printed,want", [
        ("72,5 m²", "area_sqm=72.5"), ("ca. 72,50 qm", "area_sqm=72.50"), ("Wohnfläche: 64 m²", "area_sqm=64"),
    ])
    def test_area_from_the_printed_value(self, printed, want):
        assert _compose(LEASE_AREA_KIND, printed) == (want, [])

    def test_scope_is_kept(self):
        assert _compose(LEASE_AREA_KIND, "72,5 m²", scope="Wohnung") == ("area_sqm=72.5;scope=wohnung", [])

    def test_ambiguous_separator_follows_the_document_language(self):
        assert _compose(LEASE_AREA_KIND, "1.250 m²", language="de")[0] == "area_sqm=1250"
        assert _compose(LEASE_AREA_KIND, "1.250 sqm", language="en")[0] == "area_sqm=1.250"

    def test_ambiguous_separator_without_a_language_is_not_guessed(self):
        assert _compose(LEASE_AREA_KIND, "1.250 m²", language=None) == (None, [UNREAD_NUMBER])

    def test_several_numbers_only_with_the_models_number_picking_exactly_one(self):
        printed = "72,5 m² zzgl. Keller 8 m²"
        assert _compose(LEASE_AREA_KIND, printed, area_sqm=72.5)[0] == "area_sqm=72.5"
        assert _compose(LEASE_AREA_KIND, printed) == (None, [UNREAD_NUMBER])          # control
        assert _compose(LEASE_AREA_KIND, printed, area_sqm=80.5) == (None, [UNREAD_NUMBER])

    def test_zero_is_no_area(self):
        assert _compose(LEASE_AREA_KIND, "0 m²") == (None, [UNREAD_NOT_AN_AREA])

    def test_scope_without_a_number_still_kept(self):
        assert _compose(LEASE_AREA_KIND, "siehe Anlage", scope="gesamt") == ("scope=gesamt", [UNREAD_NUMBER])


class TestDates:
    @pytest.mark.parametrize("kind", [LEASE_START_KIND, LEASE_END_KIND])
    def test_stated_date_agreeing_with_the_print(self, kind):
        assert _compose(kind, "01.03.2019", date="2019-03-01") == ("date=2019-03-01", [])

    def test_stated_date_contradicting_the_print_is_dropped(self):
        assert _compose(LEASE_START_KIND, "01.03.2019", date="2019-04-01") == (
            None, [UNREAD_DATE_CONTRADICTION])

    def test_printed_date_alone_with_a_four_digit_year(self):
        assert _compose(LEASE_START_KIND, "1. März 1998") == ("date=1998-03-01", [])

    def test_two_digit_year_is_not_read_from_the_print(self):
        """`01.03.98` would read as 2098 -- the century is a guess."""
        assert _compose(LEASE_START_KIND, "01.03.98") == (None, [UNREAD_DATE])

    def test_two_dates_in_the_value_are_not_chosen_between(self):
        assert _compose(LEASE_END_KIND, "01.03.2019 bis 28.02.2021") == (None, [UNREAD_DATE])

    def test_stated_date_when_the_print_holds_none(self):
        # Grounding against the whole text decides later (ground_lease_parts).
        assert _compose(LEASE_START_KIND, "mit Schlüsselübergabe", date="2019-03-01")[0] == "date=2019-03-01"

    def test_stated_date_not_iso_and_nothing_printed(self):
        assert _compose(LEASE_START_KIND, "ab sofort", date="März 2019") == (None, [UNREAD_DATE])


class TestPersons:
    def test_whole_number(self):
        assert _compose(LEASE_PERSONS_KIND, "2 Personen") == ("persons=2", [])

    @pytest.mark.parametrize("printed,reason", [
        ("2 Erwachsene, 1 Kind", UNREAD_NUMBER),      # which number? not summed
        ("zwei Personen", UNREAD_NUMBER),
        ("2,5", UNREAD_NOT_A_COUNT),
        ("0 Personen", UNREAD_NOT_A_COUNT),
    ])
    def test_negatives(self, printed, reason):
        assert _compose(LEASE_PERSONS_KIND, printed) == (None, [reason])


class TestPrepayment:
    def test_amount_art_valid_from(self):
        assert _compose(LEASE_PREPAYMENT_KIND, "150,00 EUR", art="Betriebskosten",
                        valid_from="2024-01-01") == (
            "amount=150.00;art=betriebskosten;valid_from=2024-01-01", [])

    def test_amount_beside_a_date_needs_the_models_amount(self):
        printed = "150,00 EUR ab 01.01.2024"
        assert _compose(LEASE_PREPAYMENT_KIND, printed, amount_hint=150)[0] == "amount=150.00"
        assert _compose(LEASE_PREPAYMENT_KIND, printed) == (None, [UNREAD_NUMBER])     # control

    def test_thousands_by_language_and_contradiction_with_the_model(self):
        assert _compose(LEASE_PREPAYMENT_KIND, "1.250 EUR", amount_hint=1250)[0] == "amount=1250"
        assert _compose(LEASE_PREPAYMENT_KIND, "1.250 EUR", amount_hint=1.25) == (None, [UNREAD_NUMBER])

    def test_unknown_art_and_unreadable_valid_from(self):
        assert _compose(LEASE_PREPAYMENT_KIND, "90 EUR", art="nebenkosten", valid_from="01/2024") == (
            "amount=90", [UNREAD_TOKEN, UNREAD_DATE])


class TestAllocation:
    def test_items_as_numbers_strings_and_ranges(self):
        assert _compose(LEASE_ALLOCATION_KIND, "Nr. 1-3, 5 und 17", scope="liste",
                        items=["Nr. 1-3", 5, "17"]) == ("scope=liste;items=1,2,3,5,17", [])

    def test_a_range_by_word(self):
        assert _compose(LEASE_ALLOCATION_KIND, "§ 2 Nr. 1 bis 17 BetrKV",
                        scope="liste", items="1 bis 17")[0] == "scope=liste;items=" + ",".join(
            map(str, range(1, 18)))

    def test_all_items_need_no_list(self):
        """`betrkv_alle` means every cost type; no list is stored beside it."""
        assert _compose(LEASE_ALLOCATION_KIND, "alle Betriebskosten nach § 2 BetrKV",
                        scope="betrkv_alle", items="1 bis 17") == ("scope=betrkv_alle", [])

    @pytest.mark.parametrize("items", [["1", "Hauswart"], [18], ["3-1"], [True], [0], [{"n": 1}]])
    def test_one_unreadable_item_drops_the_whole_list(self, items):
        assert _compose(LEASE_ALLOCATION_KIND, "Nr. 1", scope="liste", items=items) == (
            "scope=liste", [UNREAD_ITEMS])


class TestHeatingShare:
    def test_percent_and_part(self):
        assert _compose(LEASE_HEATING_SHARE_KIND, "70 %", part="Heizung") == ("percent=70;part=heizung", [])

    def test_above_hundred_is_no_percent(self):
        assert _compose(LEASE_HEATING_SHARE_KIND, "170 %") == (None, [UNREAD_NOT_A_PERCENT])

    def test_split_like_70_30_is_not_chosen_between(self):
        assert _compose(LEASE_HEATING_SHARE_KIND, "70/30") == (None, [UNREAD_NUMBER])


def test_read_number_edges():
    assert read_number(None) is None
    assert read_number("keine Zahl") is None
    assert read_number("1 und 2", hint=True) is None
    assert read_number("1 und 2", hint="x") is None
    assert read_number("1 und 1", hint=1) is None                 # two tokens read the same: no pick


# ---------------------------------------------------------------------------
# Label drift
# ---------------------------------------------------------------------------


class TestFold:
    @pytest.mark.parametrize("label,kind,implied", [
        ("vermieter", LEASE_PARTY_KIND, {"role": "vermieter"}),
        ("mieterin", LEASE_PARTY_KIND, {"role": "mieter"}),
        ("mietbeginn_datum", LEASE_START_KIND, {}),
        ("beginn_mietverhältnis", LEASE_START_KIND, {}),
        ("ende_des_mietverhaeltnisses", LEASE_END_KIND, {}),
        ("wohnfläche", LEASE_AREA_KIND, {}),
        ("anzahl_personen", LEASE_PERSONS_KIND, {}),
        ("betriebskostenvorauszahlung", LEASE_PREPAYMENT_KIND, {"art": "betriebskosten"}),
        ("nebenkostenvorauszahlung", LEASE_PREPAYMENT_KIND, {}),   # Nebenkosten: art unknown
        ("verbrauchsanteil_warmwasser", LEASE_HEATING_SHARE_KIND, {"part": "warmwasser"}),
    ])
    def test_listed_variants_fold(self, label, kind, implied):
        assert fold_lease_kind(label) == (kind, implied, True)

    @pytest.mark.parametrize("label", sorted(LEASE_KINDS))
    def test_fixed_kinds_are_not_counted_as_folded(self, label):
        assert fold_lease_kind(label) == (label, {}, False)

    @pytest.mark.parametrize("label", ["vertragsbeginn", "vertragspartei", "aussteller", "mietbeginnx",
                                       "wohnflaeche_balkon", "vorauszahlung_strom", "zaehlerstand"])
    def test_everything_else_stays(self, label):
        assert fold_lease_kind(label) == (label, {}, False)

    def test_implied_extras_are_a_copy(self):
        _kind, implied, _ = fold_lease_kind("vermieter")
        implied["role"] = "mieter"
        assert fold_lease_kind("vermieter")[1] == {"role": "vermieter"}


# ---------------------------------------------------------------------------
# Grounding of parts
# ---------------------------------------------------------------------------


class TestGroundParts:
    TEXT = "Wohnung Nr. 3 im 2. OG, Beginn 01.03.2019"

    def _holds(self, snippet):
        return snippet.replace(" ", "").lower() in self.TEXT.replace(" ", "").lower()

    def test_held_parts_stay(self):
        assert ground_lease_parts(LEASE_OBJECT_KIND, "unit_label=Nr. 3;floor=2. OG", self._holds, set()) == (
            "unit_label=Nr. 3;floor=2. OG", [])

    def test_phantom_text_part_dropped(self):
        assert ground_lease_parts(LEASE_OBJECT_KIND, "unit_label=Nr. 7;floor=2. OG", self._holds, set()) == (
            "floor=2. OG", [PART_TEXT_UNGROUNDED])

    def test_date_must_be_printed_in_the_text(self):
        dates = {date(2019, 3, 1)}
        assert ground_lease_parts(LEASE_START_KIND, "date=2019-03-01", self._holds, dates) == (
            "date=2019-03-01", [])
        assert ground_lease_parts(LEASE_START_KIND, "date=2019-04-01", self._holds, dates) == (
            None, [PART_DATE_UNGROUNDED])
        assert ground_lease_parts(LEASE_PREPAYMENT_KIND, "amount=90;valid_from=2020-01-01",
                                  self._holds, dates) == ("amount=90", [PART_DATE_UNGROUNDED])

    def test_numbers_and_tokens_are_not_checked_and_off_forms_pass_through(self):
        assert ground_lease_parts(LEASE_AREA_KIND, "area_sqm=99;scope=gesamt", self._holds, set()) == (
            "area_sqm=99;scope=gesamt", [])
        assert ground_lease_parts(LEASE_AREA_KIND, "garbage", self._holds, set()) == ("garbage", [])
        assert ground_lease_parts(LEASE_AREA_KIND, None, self._holds, set()) == (None, [])


# ---------------------------------------------------------------------------
# Read end
# ---------------------------------------------------------------------------


class TestParseNormalized:
    @pytest.mark.parametrize("kind,normalized", [
        (LEASE_AREA_KIND, "scope=wohnung;area_sqm=7"),        # order
        (LEASE_AREA_KIND, "area_sqm=7;area_sqm=8"),           # duplicate
        (LEASE_AREA_KIND, "area_sqm=7,5"),                    # not a plain decimal
        (LEASE_AREA_KIND, "area_sqm="),                       # empty
        (LEASE_AREA_KIND, "persons=2"),                       # key of another kind
        (LEASE_PARTY_KIND, "role=buerge"),
        (LEASE_START_KIND, "date=2019-3-1"),
        (LEASE_START_KIND, "date=2019-02-30"),
        (LEASE_PERSONS_KIND, "persons=0"),
        (LEASE_ALLOCATION_KIND, "items=1,18"),
        (LEASE_ALLOCATION_KIND, "items=1,,2"),
        (LEASE_OBJECT_KIND, "unit_label=a  b"),
        (LEASE_OBJECT_KIND, "unit_label"),
        ("aussteller", "x=1"),
    ])
    def test_off_forms_are_none(self, kind, normalized):
        assert parse_normalized_lease(kind, normalized) is None

    def test_absent_form_is_empty_for_a_lease_kind_only(self):
        assert parse_normalized_lease(LEASE_PARTY_KIND, None) == {}
        assert parse_normalized_lease("aussteller", None) is None

    @pytest.mark.parametrize("kind,printed,entry,hint", [
        (LEASE_PARTY_KIND, "Erika Beispiel", {"role": "mieter"}, None),
        (LEASE_OBJECT_KIND, "Musterweg 5", {"unit_label": "Whg. 3", "floor": "EG"}, None),
        (LEASE_AREA_KIND, "72,5 m²", {"scope": "wohnung"}, None),
        (LEASE_START_KIND, "01.03.2019", {}, None),
        (LEASE_END_KIND, "28.02.2021", {"date": "2021-02-28"}, None),
        (LEASE_PERSONS_KIND, "3 Personen", {}, None),
        (LEASE_PREPAYMENT_KIND, "85,50 EUR", {"art": "heizkosten", "valid_from": "2023-07-01"}, 85.5),
        (LEASE_ALLOCATION_KIND, "Nr. 1 bis 4", {"scope": "liste", "items": "1-4"}, None),
        (LEASE_HEATING_SHARE_KIND, "50 %", {"part": "warmwasser"}, None),
    ])
    def test_round_trip(self, kind, printed, entry, hint):
        normalized = compose_lease_fact(kind, printed, entry, amount_hint=hint, language="de")
        assert normalized
        assert parse_normalized_lease(kind, normalized) is not None


def _row(i, kind, value, normalized, document_id=7):
    return {"id": i, "document_id": document_id, "kind": kind, "value": value,
            "normalized_value": normalized}


class TestParseLeaseFacts:
    def test_a_whole_lease(self):
        out = parse_lease_facts([
            _row(1, LEASE_PARTY_KIND, "Erika Beispiel", "role=vermieter"),
            _row(2, LEASE_PARTY_KIND, "Max Muster", "role=mieter"),
            _row(3, LEASE_PARTY_KIND, "Moritz Muster", None),
            _row(4, LEASE_OBJECT_KIND, "Musterweg 5", "unit_label=Whg. 3"),
            _row(5, LEASE_AREA_KIND, "72,5 m²", "area_sqm=72.5;scope=wohnung"),
            _row(6, LEASE_START_KIND, "01.03.2019", "date=2019-03-01"),
            _row(7, LEASE_END_KIND, "28.02.2021", "date=2021-02-28"),
            _row(8, LEASE_PERSONS_KIND, "2 Personen", "persons=2"),
            _row(9, LEASE_PREPAYMENT_KIND, "150,00 EUR", "amount=150.00;art=betriebskosten"),
            _row(10, LEASE_PREPAYMENT_KIND, "80,00 EUR", "amount=80.00;art=heizkosten;valid_from=2019-03-01"),
            _row(11, LEASE_ALLOCATION_KIND, "§ 2 BetrKV", "scope=betrkv_alle"),
            _row(12, LEASE_HEATING_SHARE_KIND, "70 %", "percent=70;part=heizung"),
            _row(13, "aussteller", "Beispiel Hausverwaltung", None),
        ])
        assert [(p.name, p.role, p.fact_id) for p in out.parties] == [
            ("Erika Beispiel", "vermieter", 1), ("Max Muster", "mieter", 2), ("Moritz Muster", None, 3)]
        assert out.objects[0].unit_label == "Whg. 3" and out.objects[0].floor is None
        assert out.areas[0].area_sqm == Decimal("72.5") and out.areas[0].scope == "wohnung"
        assert out.starts[0].value == date(2019, 3, 1) and out.ends[0].value == date(2021, 2, 28)
        assert out.persons[0].persons == 2
        assert [(p.amount, p.art, p.valid_from) for p in out.prepayments] == [
            (Decimal("150.00"), "betriebskosten", None), (Decimal("80.00"), "heizkosten", date(2019, 3, 1))]
        assert out.allocations[0].scope == "betrkv_alle" and out.allocations[0].items == ()
        assert out.heating_shares[0].percent == Decimal("70") and out.heating_shares[0].part == "heizung"
        assert out.skipped == 0

    def test_two_start_dates_both_kept_none_chosen(self):
        out = parse_lease_facts([_row(1, LEASE_START_KIND, "01.03.2019", "date=2019-03-01"),
                                 _row(2, LEASE_START_KIND, "01.04.2019", "date=2019-04-01")])
        assert [s.value for s in out.starts] == [date(2019, 3, 1), date(2019, 4, 1)]

    @pytest.mark.parametrize("row", [
        _row(1, LEASE_AREA_KIND, "siehe Anlage", "scope=gesamt"),      # area without the number
        _row(1, LEASE_START_KIND, "ab sofort", None),                   # start without a date
        _row(1, LEASE_PERSONS_KIND, "zwei", None),
        _row(1, LEASE_PREPAYMENT_KIND, "siehe Anlage", "art=betriebskosten"),
        _row(1, LEASE_ALLOCATION_KIND, "siehe § 4", None),
        _row(1, LEASE_HEATING_SHARE_KIND, "70/30", "part=heizung"),
        _row(1, LEASE_AREA_KIND, "72 m²", "area_sqm=72,0"),             # off form
        _row(1, LEASE_PARTY_KIND, "", "role=mieter"),                   # no printed value
        _row(1, LEASE_PARTY_KIND, None, "role=mieter"),
    ])
    def test_unusable_lease_facts_are_skipped_never_guessed(self, row):
        out = parse_lease_facts([row])
        assert out.skipped == 1
        assert not (out.parties or out.areas or out.starts or out.persons or out.prepayments
                    or out.allocations or out.heating_shares)

    def test_facts_of_two_documents_are_refused(self):
        with pytest.raises(ValueError):
            parse_lease_facts([_row(1, LEASE_PARTY_KIND, "A", None, document_id=7),
                               _row(2, LEASE_PARTY_KIND, "B", None, document_id=8)])

    def test_garbage_rows_are_ignored(self):
        assert parse_lease_facts(["garbage", None, 5]).skipped == 0
        assert parse_lease_facts([]).parties == []


class TestOnlyALeaseYieldsLeaseRecords:
    """Lease kinds are not a lease: a utility statement prints the prepayment,
    the area and the cost list too. Records come only with a lease's anchor --
    a start date, the leased object or a party (any role, or none), the rule
    the rental plugin's draft applies as well."""

    UTILITY_STATEMENT = [
        _row(1, LEASE_PREPAYMENT_KIND, "1.800,00 EUR", "amount=1800.00;art=gesamt"),
        _row(2, LEASE_ALLOCATION_KIND, "Grundsteuer, Müllabfuhr", "scope=liste"),
        _row(3, LEASE_AREA_KIND, "72,5 m²", "area_sqm=72.5;scope=wohnung"),
        _row(4, LEASE_PERSONS_KIND, "2 Personen", "persons=2"),
        _row(5, "nachzahlung", "112,40 EUR", None),
    ]
    PREPAYMENT = _row(9, LEASE_PREPAYMENT_KIND, "175,00 EUR", "amount=175.00;art=betriebskosten;valid_from=2024-07-01")

    def test_prepayment_area_persons_and_cost_list_alone_are_no_lease(self):
        out = parse_lease_facts(self.UTILITY_STATEMENT)
        assert out.not_a_lease == 4 and out.skipped == 0
        assert not (out.prepayments or out.allocations or out.areas or out.persons)

    def test_an_amendment_naming_only_the_tenant_is_a_lease(self):
        out = parse_lease_facts([_row(1, LEASE_PARTY_KIND, "Max Muster", "role=mieter"), self.PREPAYMENT])
        assert out.not_a_lease == 0 and len(out.parties) == 1 and len(out.prepayments) == 1

    def test_tenant_and_object_without_a_start_are_a_lease(self):
        out = parse_lease_facts([_row(1, LEASE_OBJECT_KIND, "Musterweg 5, Wohnung Nr. 3", None),
                                 _row(2, LEASE_PARTY_KIND, "Max Muster", "role=mieter"), self.PREPAYMENT])
        assert out.not_a_lease == 0 and len(out.objects) == 1 and len(out.prepayments) == 1

    def test_the_object_alone_anchors(self):
        out = parse_lease_facts([_row(1, LEASE_OBJECT_KIND, "Musterweg 5", None), self.PREPAYMENT])
        assert out.not_a_lease == 0 and len(out.prepayments) == 1

    def test_a_party_without_a_role_anchors(self):
        """A generic label (`mietvertragspartei`) folds to a party with no role."""
        kind, implied, _ = fold_lease_kind("mietvertragspartei")
        assert (kind, implied) == (LEASE_PARTY_KIND, {})
        out = parse_lease_facts([_row(1, LEASE_PARTY_KIND, "Erika Beispiel", None), self.PREPAYMENT])
        assert out.not_a_lease == 0 and out.parties[0].role is None and len(out.prepayments) == 1

    def test_a_start_date_anchors_a_lease(self):
        out = parse_lease_facts([_row(1, LEASE_START_KIND, "01.03.2019", "date=2019-03-01"),
                                 *self.UTILITY_STATEMENT])
        assert out.not_a_lease == 0 and len(out.prepayments) == 1 and len(out.starts) == 1

    def test_skipped_facts_still_count_on_a_non_lease(self):
        out = parse_lease_facts([*self.UTILITY_STATEMENT, _row(9, LEASE_START_KIND, "ab sofort", None)])
        assert out.skipped == 1 and out.not_a_lease == 4


class TestPachtvertrag:
    """A commercial lease (Pacht, e.g. a Gaststaette) is a lease: Verpaechter
    and Paechter are the landlord and the tenant."""

    @pytest.mark.parametrize("word,role", [
        ("Verpächter", "vermieter"), ("verpaechterin", "vermieter"), ("Pächter", "mieter"),
        ("paechterin", "mieter"), ("Vermieterin", "vermieter"), ("mieter", "mieter")])
    def test_pacht_roles_read_as_lease_roles(self, word, role):
        assert compose_lease_fact(LEASE_PARTY_KIND, "Paul Platzhalter", {"role": word}) == f"role={role}"

    def test_an_unknown_role_is_still_refused(self):
        problems: list[str] = []
        assert compose_lease_fact(LEASE_PARTY_KIND, "Paul Platzhalter", {"role": "buerge"}, problems=problems) is None
        assert problems == [UNREAD_TOKEN]

    @pytest.mark.parametrize("label,kind,implied", [
        ("verpächter", LEASE_PARTY_KIND, {"role": "vermieter"}),
        ("paechter", LEASE_PARTY_KIND, {"role": "mieter"}),
        ("pachtbeginn", LEASE_START_KIND, {}), ("pachtende", LEASE_END_KIND, {}),
        ("pachtobjekt", LEASE_OBJECT_KIND, {}), ("pachtsache", LEASE_OBJECT_KIND, {})])
    def test_pacht_labels_fold_to_the_lease_kinds(self, label, kind, implied):
        assert fold_lease_kind(label)[:2] == (kind, implied)

    def test_pachtzins_is_no_lease_kind(self):
        assert fold_lease_kind("pachtzins") == ("pachtzins", {}, False)


class TestAllCostTypes:
    def test_all_cost_types_carry_no_item_list(self):
        """`betrkv_alle` is complete; an item list beside it is dropped (a model
        invented 1-7 on a lease that prints no number)."""
        out = compose_lease_fact(LEASE_ALLOCATION_KIND, "alle Betriebskosten nach § 2 BetrKV",
                                 {"scope": "betrkv_alle", "items": [1, 2, 3, 4, 5, 6, 7]})
        assert out == "scope=betrkv_alle"

    def test_a_printed_list_keeps_its_items(self):
        """Negative control: scope `liste` keeps the printed numbers."""
        out = compose_lease_fact(LEASE_ALLOCATION_KIND, "§ 2 Nr. 1 bis 3 BetrKV",
                                 {"scope": "liste", "items": "1-3"})
        assert out == "scope=liste;items=1,2,3"
