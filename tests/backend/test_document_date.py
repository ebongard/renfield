"""Unit tests for services.document_date (document's own date derivation).

The document date is the date the document itself carries (invoice/letter/
issue date) — never a deadline, a validity end or an instalment due date. The
2026-09-15 Paperless created-date backfill found household documents dated up
to a year AHEAD of their import: the derivation took the first parsable date
out of ANY fact (an obligation's excerpt, ``gueltigkeit``, a future
``leistungszeitraum``). All fixtures below are synthetic.
"""
from datetime import date, timedelta

import pytest

from services.document_date import (
    FUTURE_TOLERANCE_DAYS,
    derive_document_date,
    parse_full_date,
)

pytestmark = [pytest.mark.unit]

IMPORT = date(2026, 3, 1)  # the document's import (created_at) date


def _fact(kind, value=None, normalized=None, category="universal"):
    return (category, kind, normalized, value)


# --------------------------------------------------------------------------
# parse_full_date
# --------------------------------------------------------------------------


def test_parse_iso():
    assert parse_full_date("2025-12-16") == date(2025, 12, 16)
    assert parse_full_date("Rechnung vom 2025-12-16, fällig") == date(2025, 12, 16)


def test_parse_dmy():
    assert parse_full_date("16.12.2025") == date(2025, 12, 16)
    assert parse_full_date("16/12/2025") == date(2025, 12, 16)
    assert parse_full_date("16-12-2025") == date(2025, 12, 16)


def test_parse_none_and_invalid():
    assert parse_full_date(None) is None
    assert parse_full_date("") is None
    assert parse_full_date("kein Datum") is None
    assert parse_full_date("31.02.2025") is None  # invalid calendar date
    assert parse_full_date("16.12.1850") is None  # out of range year


@pytest.mark.parametrize(
    "text",
    [
        "15. Dezember 2026",
        "15 Dezember 2026",
        "15.Dezember 2026",
        "15. Dez. 2026",
        "15. Dez 2026",
        "15-Dez-2026",
        "15/dez/2026",
        "Dezember 15, 2026",
        "Dez. 15, 2026",
        "December 15, 2026",
        "December 15th, 2026",
        "Dec 15 2026",
        "15 December 2026",
        "15. DEZEMBER 2026",
        "Brief vom 15. Dezember 2026, Seite 1",
    ],
)
def test_parse_month_name_forms(text):
    assert parse_full_date(text) == date(2026, 12, 15)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("3. Januar 2026", date(2026, 1, 3)),
        ("3. Jänner 2026", date(2026, 1, 3)),
        ("3. Feb. 2026", date(2026, 2, 3)),
        ("3. März 2026", date(2026, 3, 3)),
        ("3. Maerz 2026", date(2026, 3, 3)),
        ("3. Marz 2026", date(2026, 3, 3)),
        ("3. Mrz. 2026", date(2026, 3, 3)),
        ("3. Mär. 2026", date(2026, 3, 3)),
        ("March 3, 2026", date(2026, 3, 3)),
        ("3. Mai 2026", date(2026, 5, 3)),
        ("May 3, 2026", date(2026, 5, 3)),
        ("3. Juni 2026", date(2026, 6, 3)),
        ("3. Juli 2026", date(2026, 7, 3)),
        ("3. Sept. 2026", date(2026, 9, 3)),
        ("3. Sep 2026", date(2026, 9, 3)),
        ("3. Okt. 2026", date(2026, 10, 3)),
        ("October 3, 2026", date(2026, 10, 3)),
        ("3. Nov. 2026", date(2026, 11, 3)),
    ],
)
def test_parse_every_month_spelling(text, expected):
    assert parse_full_date(text) == expected


def test_parse_month_name_invalid_or_incomplete():
    assert parse_full_date("31. Februar 2026") is None  # impossible calendar date
    assert parse_full_date("February 30, 2026") is None
    assert parse_full_date("15. Dezember 1850") is None  # out of range year
    # A month and year without a day is NOT a full date — never the 1st.
    assert parse_full_date("Dezember 2026") is None
    assert parse_full_date("Leistungszeitraum Dezember 2026") is None
    assert parse_full_date("Dez. 2026") is None
    assert parse_full_date("December 2026") is None
    # A month name glued to the number, or a word that merely starts like one.
    assert parse_full_date("15Dez2026") is None
    assert parse_full_date("15 Maifeiertag 2026") is None


def test_numeric_date_keeps_precedence_over_a_month_name():
    """Strings the numeric forms already parsed keep their old result, even
    when a month-name date stands earlier in the same string."""
    assert parse_full_date("fällig 15. April 2026, Rechnung 01.02.2026") == date(2026, 2, 1)
    assert parse_full_date("31.02.2026 oder 15. März 2026") is None  # as before


def test_explicit_month_name_document_date_is_used():
    """Negative control for #1837: on the old parser (ISO and numeric only)
    these explicit document-date facts were skipped and the document got no
    date at all."""
    facts = [_fact("dokumentdatum", "15. Dezember 2025")]
    assert derive_document_date(facts, reference_date=IMPORT) == date(2025, 12, 15)
    facts = [_fact("briefdatum", "Dezember 15, 2025"), _fact("issuer", "ACME GmbH")]
    assert derive_document_date(facts, reference_date=IMPORT) == date(2025, 12, 15)


def test_month_only_period_fact_falls_through():
    """A period that names only a month is not pinned to the 1st; the next
    source decides."""
    facts = [_fact("leistungszeitraum", "Februar 2026")]
    assert derive_document_date(facts, ["Rechnung 2026-02-20"], reference_date=IMPORT) == date(2026, 2, 20)
    assert derive_document_date(facts, reference_date=IMPORT) is None


def test_month_name_event_date_keeps_the_future_limit():
    facts = [_fact("leistungsdatum", "15. April 2026"), _fact("transaktionsdatum", "20. Februar 2026")]
    assert derive_document_date(facts, reference_date=IMPORT) == date(2026, 2, 20)


# --------------------------------------------------------------------------
# Deadlines are never the document date
# --------------------------------------------------------------------------


def test_obligation_fact_is_never_the_document_date():
    """An obligation stores its excerpt as ``value`` — a due date inside it
    must not become the document date, not even when it lies in the past."""
    facts = [_fact("zahlung", "Bitte zahlen Sie bis 15.04.2026", category="obligation")]
    assert derive_document_date(facts, reference_date=IMPORT) is None
    past = [_fact("zahlung", "zahlbar bis 20.02.2026", category="obligation")]
    assert derive_document_date(past, reference_date=IMPORT) is None


def test_deadline_kinds_in_universal_facts_are_never_chosen():
    """Deadline / validity kinds stored as universal facts (``faelligkeit``,
    ``faelligkeitsdatum`` — which the old ``"datum"`` substring rank admitted —
    ``naechster_abschlag``, ``gueltigkeit``) do not count as document dates."""
    for kind in ("faelligkeit", "faelligkeitsdatum", "fälligkeit_1", "naechster_abschlag",
                 "gueltigkeit", "gueltig_bis", "ablauf", "termin", "zahlungsziel"):
        facts = [_fact(kind, "20.02.2026")]
        assert derive_document_date(facts, reference_date=IMPORT) is None, kind


def test_deadline_does_not_shadow_the_real_document_date():
    facts = [
        _fact("zahlung", "zahlbar bis 15.04.2026", category="obligation"),
        _fact("faelligkeitsdatum", "15.04.2026"),
        _fact("belegdatum", "20.02.2026"),
    ]
    assert derive_document_date(facts, reference_date=IMPORT) == date(2026, 2, 20)


# --------------------------------------------------------------------------
# Explicit document-date kinds
# --------------------------------------------------------------------------


def test_derive_prefers_rechnungsdatum():
    facts = [
        _fact("leistungsdatum", "01.11.2025", "2025-11-01"),
        _fact("dokumentdatum", "10.12.2025"),
        _fact("rechnungsdatum", "16.12.2025", "2025-12-16"),
    ]
    assert derive_document_date(facts, reference_date=IMPORT) == date(2025, 12, 16)


def test_explicit_document_date_kinds_are_recognised():
    for kind in ("rechnungsdatum", "Rechnungsdatum", "invoice_date", "dokumentdatum",
                 "belegdatum", "ausstellungsdatum", "schreibdatum", "bescheiddatum",
                 "verfuegungsdatum", "datum", "briefdatum", "belegdatum_1"):
        facts = [_fact(kind, "05.02.2026")]
        assert derive_document_date(facts, reference_date=IMPORT) == date(2026, 2, 5), kind


def test_spelling_variants_of_the_invoice_date_keep_their_rank():
    """Free LLM labels spell the same kind many ways; each variant must still
    win over a later explicit date and never fall to the title or NULL."""
    for kind in ("rechnungs_datum", "rechnung_datum", "Rechnungs-Datum", "Rechnungs Datum",
                 "datum_rechnung", "rechnung_vom", "invoice-date"):
        facts = [_fact("dokumentdatum", "20.02.2026"), _fact(kind, "05.02.2026")]
        assert derive_document_date(facts, ["Rechnung 2026-02-27"], reference_date=IMPORT) == date(2026, 2, 5), kind


def test_other_document_date_variants_are_recognised():
    for kind in ("ausgestellt_am", "bescheid_vom", "schreiben_vom", "datum_schreiben",
                 "schreiben_datum", "kontoauszugsdatum", "bescheidsdatum", "ausgabedatum"):
        assert derive_document_date([_fact(kind, "05.02.2026")], reference_date=IMPORT) == date(2026, 2, 5), kind


def test_am_suffix_is_not_folded_into_a_date():
    """"<Partizip> am" is as often a deadline — faellig_am must stay unranked."""
    for kind in ("faellig_am", "zahlbar_am", "faellig_vom_bis"):
        assert derive_document_date([_fact(kind, "20.02.2026")], reference_date=IMPORT) is None, kind


def test_year_qualified_kind_is_a_different_fact():
    """Only a 1-2 digit enumeration is stripped; a 4-digit year qualifier names a
    different fact and must not borrow the trusted/event rank of its stem."""
    ahead = (IMPORT + timedelta(days=90)).strftime("%d.%m.%Y")
    assert derive_document_date([_fact("rechnungsdatum_2024", ahead)], reference_date=IMPORT) is None
    assert derive_document_date([_fact("leistungszeitraum_2027", "20.02.2026")], reference_date=IMPORT) is None
    assert derive_document_date([_fact("rechnungsdatum_12", "05.02.2026")], reference_date=IMPORT) == date(2026, 2, 5)


def test_old_document_imported_late_with_only_a_payment_date():
    """A 2024 letter imported in 2026 whose only date is a zahlungsdatum (the
    direct-debit / due date) — the import-relative limit cannot catch it, so the
    kind must not count at all."""
    late_import = date(2026, 9, 1)
    for kind in ("zahlungsdatum", "payment_date", "Zahlungs-Datum"):
        facts = [_fact(kind, "15.05.2024")]
        assert derive_document_date(facts, reference_date=late_import) is None, kind


def test_explicit_document_date_is_trusted_even_when_ahead_of_import():
    """A pre-dated invoice carries its own date — an explicit document-date fact
    is accepted beyond the tolerance; only weaker sources are held to it."""
    ahead = IMPORT + timedelta(days=FUTURE_TOLERANCE_DAYS + 30)
    facts = [_fact("rechnungsdatum", ahead.strftime("%d.%m.%Y"))]
    assert derive_document_date(facts, reference_date=IMPORT) == ahead


def test_legitimate_past_date_unchanged():
    facts = [_fact("issuer", "ACME GmbH"), _fact("schreibdatum", "18.02.2026")]
    assert derive_document_date(facts, ["Schreiben ACME 18.02.2026"], reference_date=IMPORT) == date(2026, 2, 18)


def test_derive_normalized_value_before_value():
    facts = [_fact("rechnungsdatum", "garbled 99", "2025-12-16")]
    assert derive_document_date(facts, reference_date=IMPORT) == date(2025, 12, 16)


# --------------------------------------------------------------------------
# Event/period dates: accepted only up to import + tolerance
# --------------------------------------------------------------------------


def test_event_date_used_when_no_explicit_document_date():
    facts = [_fact("lieferdatum", None), _fact("leistungsdatum", "05.02.2026")]
    assert derive_document_date(facts, reference_date=IMPORT) == date(2026, 2, 5)


def test_as_of_dates_are_guarded_proxies():
    """An as-of / cut-off date ("Stand", "Zahlungen berücksichtigt bis") stands in
    for the document date; an ambiguous bare ``stichtag`` does not."""
    for kind in ("stand", "beruecksichtigungsdatum", "kontostand_datum"):
        assert derive_document_date([_fact(kind, "25.02.2026")], reference_date=IMPORT) == date(2026, 2, 25), kind
        assert derive_document_date([_fact(kind, "25.06.2026")], reference_date=IMPORT) is None, kind
    assert derive_document_date([_fact("stichtag", "25.02.2026")], reference_date=IMPORT) is None


def test_future_period_is_not_the_document_date():
    """Structural reconstruction of the household case: an instalment plan whose
    only date fact is a ``leistungszeitraum`` for the coming year."""
    facts = [_fact("leistungszeitraum", "01.01.2027 - 31.12.2027")]
    assert derive_document_date(facts, reference_date=IMPORT) is None


def test_future_transaction_date_falls_through_to_next_source():
    """Household case (one future ``transaktionsdatum`` as the only date fact,
    a title that carries the same future date) → no document date. With a past
    explicit fact present, that one wins instead."""
    future = "10.12.2026"
    facts = [_fact("transaktionsdatum", future)]
    assert derive_document_date(facts, ["Abbuchung ACME 10.12.2026"], reference_date=IMPORT) is None
    facts.append(_fact("dokumentdatum", "27.02.2026"))
    assert derive_document_date(facts, reference_date=IMPORT) == date(2026, 2, 27)


def test_tolerance_edge_for_event_dates():
    at_edge = IMPORT + timedelta(days=FUTURE_TOLERANCE_DAYS)
    past_edge = at_edge + timedelta(days=1)
    assert derive_document_date(
        [_fact("wertstellung", at_edge.isoformat())], reference_date=IMPORT
    ) == at_edge
    assert derive_document_date(
        [_fact("wertstellung", past_edge.isoformat())], reference_date=IMPORT
    ) is None


def test_tolerance_is_below_a_typical_payment_term():
    """The tolerance must stay below the shortest common payment term (14 days),
    or a Zahlungsziel-shaped event date would slip back in."""
    assert 0 < FUTURE_TOLERANCE_DAYS < 14


# --------------------------------------------------------------------------
# Title fallback
# --------------------------------------------------------------------------


def test_derive_falls_back_to_title():
    facts = [_fact("issuer", "ACME GmbH")]
    assert derive_document_date(facts, ["Rechnung ACME 2026-02-09"], reference_date=IMPORT) == date(2026, 2, 9)


def test_title_with_deadline_date_does_not_win():
    """The generated title is synthesised from the facts INCLUDING obligation
    Fristen, so its date may be the deadline — held to the same tolerance."""
    facts = [_fact("zahlung", "zahlbar bis 15.04.2026", category="obligation")]
    assert derive_document_date(
        facts, ["Zahlungsaufforderung ACME fällig 15.04.2026"], reference_date=IMPORT
    ) is None


def test_month_name_title_deadline_does_not_win():
    """Titles now also yield month-name dates — a deadline written that way
    is held to the same future limit as a numeric one, so it cannot become the
    document date where the old parser found nothing."""
    facts = [_fact("zahlung", "zahlbar bis 15. April 2026", category="obligation")]
    assert derive_document_date(
        facts, ["Zahlungsaufforderung ACME fällig 15. April 2026"], reference_date=IMPORT
    ) is None
    # A numeric date in the same title keeps precedence, exactly as before.
    assert derive_document_date(
        [], ["Rechnung 2026-02-09, fällig 15. April 2026"], reference_date=IMPORT
    ) == date(2026, 2, 9)
    assert derive_document_date(
        [], ["Mahnung fällig 15.04.2026 zur Rechnung vom 9. Februar 2026"], reference_date=IMPORT
    ) is None


def test_month_name_title_within_tolerance_is_used():
    assert derive_document_date([], ["Brief ACME 20. Februar 2026"], reference_date=IMPORT) == date(2026, 2, 20)
    edge = IMPORT + timedelta(days=FUTURE_TOLERANCE_DAYS)  # 2026-03-08
    assert derive_document_date([], ["Brief 8. März 2026"], reference_date=IMPORT) == edge
    assert derive_document_date([], ["Brief 9. März 2026"], reference_date=IMPORT) is None


def test_title_tolerance_edge():
    edge = IMPORT + timedelta(days=FUTURE_TOLERANCE_DAYS)
    assert derive_document_date([], [f"Brief {edge.isoformat()}"], reference_date=IMPORT) == edge
    beyond = edge + timedelta(days=1)
    assert derive_document_date([], [f"Brief {beyond.isoformat()}"], reference_date=IMPORT) is None


def test_later_title_candidate_used_when_first_is_rejected():
    titles = ["Mahnung fällig 2026-06-30", "Mahnung vom 2026-02-20"]
    assert derive_document_date([], titles, reference_date=IMPORT) == date(2026, 2, 20)


# --------------------------------------------------------------------------
# No date / defaults
# --------------------------------------------------------------------------


def test_derive_none_when_no_date_anywhere():
    facts = [_fact("issuer", "ACME GmbH"), _fact("steuernummer", "123/45", "12345", category="identifier")]
    assert derive_document_date(facts, ["Rechnung ACME"], reference_date=IMPORT) is None


def test_reference_date_defaults_to_today():
    far_future = date.today() + timedelta(days=200)
    assert derive_document_date([_fact("leistungsdatum", far_future.isoformat())]) is None
    past = date.today() - timedelta(days=10)
    assert derive_document_date([_fact("leistungsdatum", past.isoformat())]) == past
