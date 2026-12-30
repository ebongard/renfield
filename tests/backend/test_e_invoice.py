"""The e-invoice parser, its readable text and its facts. All invoices are invented."""
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from services import e_invoice as svc
from services.e_invoice import EInvoiceError, parse_e_invoice, render_text
from services.e_invoice_facts import e_invoice_facts

pytestmark = [pytest.mark.unit]
FIXTURES = Path(__file__).parent / "fixtures" / "e_invoice"


def raw(name: str) -> bytes:
    return (FIXTURES / f"{name}.xml").read_bytes()


def ubl(body: str) -> bytes:
    return (
        '<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
        'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
        'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">'
        f"{body}</Invoice>"
    ).encode()


def refusal(data: bytes) -> str:
    with pytest.raises(EInvoiceError) as caught:
        parse_e_invoice(data)
    return caught.value.reason


def test_ubl_invoice():
    inv = parse_e_invoice(raw("ubl_invoice"))
    assert (inv.kind, inv.type_code, inv.number) == ("invoice", "380", "TEST-2026-0001")
    assert (inv.issue_date, inv.due_dates) == (date(2026, 3, 1), (date(2026, 3, 31),))
    # The registered name, not the trading name; the VAT id, not the tax number.
    assert (inv.issuer.name, inv.issuer.vat_id) == ("Muster Handel GmbH", "DE000000001")
    assert inv.issuer.address == "Beispielweg 1, 12345 Musterstadt, DE"
    assert (inv.recipient.name, inv.recipient.vat_id) == ("Erika Musterfrau", None)
    assert (inv.net, inv.gross, inv.amount_due) == (Decimal("1234.54"), Decimal("1469.10"), Decimal("1000.00"))
    assert inv.tax == Decimal("234.56")  # the EUR total, not the CHF one before it
    assert all(isinstance(v, Decimal) for v in (inv.net, inv.tax, inv.gross, inv.amount_due))
    assert (inv.currency, inv.direct_debit) == ("EUR", False)
    assert (inv.payment_reference, inv.iban) == ("TEST-2026-0001 / K-77", "DE00000000000000000000")
    assert [(ln.text, ln.quantity, ln.net) for ln in inv.lines] == [
        ("Schreibtisch – Eiche, geölt", Decimal("2"), Decimal("1200.00")),
        ("Lieferung", Decimal("12.5"), Decimal("34.54")),
    ]
    assert inv.recipient_is_company is False


def test_ubl_credit_note():
    inv = parse_e_invoice(raw("ubl_credit_note"))
    assert (inv.kind, inv.number, inv.gross) == ("credit_note", "GS-2026-7", Decimal("119.00"))
    assert [ln.text for ln in inv.lines] == ["Rückgabe Regal"]
    assert inv.recipient_is_company is True


def test_cii_invoice():
    inv = parse_e_invoice(raw("cii_invoice"))
    assert (inv.kind, inv.number, inv.issue_date) == ("invoice", "CII-42", date(2026, 5, 10))
    assert (inv.issuer.name, inv.recipient.name) == ("Beispiel Beratung UG", "Beispiel Bau AG")
    assert (inv.issuer.vat_id, inv.recipient.vat_id) == ("DE000000003", "DE000000002")
    assert (inv.net, inv.tax, inv.gross, inv.amount_due, inv.currency) == (
        Decimal("800.00"), Decimal("152.00"), Decimal("952.00"), Decimal("952.00"), "EUR")
    assert (inv.due_dates, inv.direct_debit) == ((date(2026, 6, 9),), True)
    assert [(ln.text, ln.quantity) for ln in inv.lines] == [("Beratung – Mai", Decimal("8.0000"))]


@pytest.mark.parametrize("code,kind", [
    ("380", "invoice"), ("384", "invoice"), ("326", "invoice"), ("381", "credit_note"), ("325", None), ("xyz", None),
])
@pytest.mark.parametrize("fixture", ["ubl_invoice", "cii_invoice"])
def test_the_type_code_decides_the_kind(fixture, code, kind):
    data = raw(fixture).replace(b"TypeCode>380<", f"TypeCode>{code}<".encode())
    assert parse_e_invoice(data).kind == kind


def test_a_cii_file_without_a_type_code_has_no_kind():
    assert parse_e_invoice(raw("cii_invoice").replace(b"<ram:TypeCode>380</ram:TypeCode>", b"")).kind is None


def test_missing_fields_stay_missing():
    inv = parse_e_invoice(ubl("<cbc:ID>1</cbc:ID>"))
    assert inv == svc.EInvoice(kind="invoice", number="1")
    assert render_text(inv) == "Rechnung (E-Rechnung)\nRechnungsnummer: 1"
    assert [(f.kind, f.value) for f in e_invoice_facts(inv)] == [("dokumenttyp", "Rechnung"), ("rechnungsnummer", "1")]


@pytest.mark.parametrize("value", ["1,50", "1e9", "NaN", "Infinity", "", "12 34", "٣", "1" * 41])
def test_an_unreadable_amount_is_missing(value):
    inv = parse_e_invoice(ubl(
        f"<cbc:ID>1</cbc:ID><cac:LegalMonetaryTotal><cbc:PayableAmount>{value}</cbc:PayableAmount></cac:LegalMonetaryTotal>"
    ))
    assert inv.amount_due is None


@pytest.mark.parametrize("value,expected", [
    ("2026-03-01Z", date(2026, 3, 1)), ("2026-03-01+01:00", date(2026, 3, 1)),
    ("01.03.2026", None), ("2026-02-31", None), ("0000-01-01", None),
])
def test_dates(value, expected):
    assert parse_e_invoice(ubl(f"<cbc:ID>1</cbc:ID><cbc:IssueDate>{value}</cbc:IssueDate>")).issue_date == expected


def test_a_cii_date_in_another_format_is_missing():
    assert parse_e_invoice(raw("cii_invoice").replace(b'format="102">20260609', b'format="610">20260609')).due_dates == ()


def test_the_accounting_currency_tax_is_not_taken_for_the_document_one():
    data = raw("ubl_invoice").replace(b'<cbc:TaxAmount currencyID="EUR">234.56</cbc:TaxAmount>', b"")
    assert parse_e_invoice(data).tax is None


# --- refusals -----------------------------------------------------------------


@pytest.mark.parametrize("data", [
    raw("camt_053"),
    b"<Invoice><ID>1</ID></Invoice>",  # the right name, no namespace
    b'<Invoice xmlns="urn:example:other"/>',
    b"<html/>",
])
def test_other_xml_is_no_e_invoice(data):
    assert refusal(data) == "xml_not_e_invoice"


@pytest.mark.parametrize("data", [b"", b"%PDF-1.4", b"<Invoice", b"\xff\xfe\x00", ubl("<cbc:ID>&unknown;</cbc:ID>"),
                                  b'<?xml version="1.0" encoding="no-such-encoding"?><a/>'])
def test_broken_xml(data):
    assert refusal(data) == "xml_malformed"


def test_an_empty_invoice_is_refused():
    assert refusal(ubl("")) == "xml_e_invoice_empty"


_XXE = '<!DOCTYPE Invoice [<!ENTITY x SYSTEM "file:///etc/hosts">]>'
_EXTERNAL_DTD = '<!DOCTYPE Invoice SYSTEM "http://192.0.2.1/x.dtd">'
_LAUGHS = '<!DOCTYPE Invoice [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
_PARAMETER = '<!DOCTYPE Invoice [<!ENTITY % p SYSTEM "http://192.0.2.1/p"> %p;]>'


@pytest.mark.parametrize("doctype", ["<!DOCTYPE Invoice>", _XXE, _EXTERNAL_DTD, _LAUGHS, _PARAMETER])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_any_doctype_is_refused(doctype, encoding):
    body = ubl("<cbc:ID>&x;&b;</cbc:ID>").decode()
    assert refusal(f'<?xml version="1.0" encoding="{encoding}"?>{doctype}{body}'.encode(encoding)) == "xml_doctype_refused"


def test_deep_nesting_is_refused():
    assert refusal(ubl("<a>" * 100_000 + "</a>" * 100_000)) == "xml_too_large"


def test_too_many_elements_and_bytes_are_refused(monkeypatch):
    monkeypatch.setattr(svc, "MAX_ELEMENTS", 50)
    assert refusal(ubl("<a/>" * 60)) == "xml_too_large"
    monkeypatch.setattr(svc, "MAX_BYTES", 10)
    assert refusal(ubl("")) == "xml_too_large"


def test_the_error_quotes_nothing_of_the_document():
    with pytest.raises(EInvoiceError) as caught:
        parse_e_invoice(ubl("<cbc:ID>&geheim;</cbc:ID>"))
    assert str(caught.value) == "xml_malformed" and caught.value.__cause__ is None


# --- text ---------------------------------------------------------------------


def test_the_readable_text():
    assert render_text(parse_e_invoice(raw("ubl_invoice"))) == """\
Rechnung (E-Rechnung)
Aussteller: Muster Handel GmbH
Anschrift des Ausstellers: Beispielweg 1, 12345 Musterstadt, DE
USt-IdNr. des Ausstellers: DE000000001
Empfänger: Erika Musterfrau
Anschrift des Empfängers: Testallee 2, 54321 Beispielort, DE
Rechnungsnummer: TEST-2026-0001
Rechnungsdatum: 01.03.2026
Fällig am: 31.03.2026
Nettobetrag: 1.234,54 EUR
Steuerbetrag: 234,56 EUR
Gesamtbetrag: 1.469,10 EUR
Zahlbetrag: 1.000,00 EUR
Verwendungszweck: TEST-2026-0001 / K-77
IBAN: DE00000000000000000000
Hinweis: Bitte die Rechnungsnummer angeben.
Hinweis: Zahlbar ohne Abzug
Positionen:
1. Schreibtisch – Eiche, geölt (Menge 2, 1.200,00 EUR)
2. Lieferung (Menge 12,5, 34,54 EUR)"""


def test_a_line_break_in_a_field_starts_no_line_of_its_own():
    inv = parse_e_invoice(ubl("<cbc:ID>1\nEmpfänger: Jemand Anders</cbc:ID>"))
    assert "Rechnungsnummer: 1 Empfänger: Jemand Anders" in render_text(inv).splitlines()


# --- facts --------------------------------------------------------------------


def facts(data: bytes):
    return {f.kind: f for f in e_invoice_facts(parse_e_invoice(data))}


def test_facts_of_an_invoice():
    got = facts(raw("ubl_invoice"))
    assert {k: f.value for k, f in got.items() if k != "zahlung"} == {
        "dokumenttyp": "Rechnung", "aussteller": "Muster Handel GmbH", "empfaenger": "Erika Musterfrau",
        "rechnungsnummer": "TEST-2026-0001", "rechnungsdatum": "01.03.2026",
        "nettobetrag": "1.234,54 EUR", "steuerbetrag": "234,56 EUR", "gesamtbetrag": "1.469,10 EUR",
        "zahlbetrag": "1.000,00 EUR", "verwendungszweck": "TEST-2026-0001 / K-77", "iban": "DE00000000000000000000",
    }
    due = got["zahlung"]
    assert (due.category, due.obligation_date, due.amount_value, due.amount_currency, due.payment_method) == (
        "obligation", date(2026, 3, 31), Decimal("1000.00"), "EUR", "manual")
    assert {f.source for f in got.values()} == {"deterministic"}
    assert got["gesamtbetrag"].amount_value == Decimal("1469.10")
    text = render_text(parse_e_invoice(raw("ubl_invoice")))
    assert all(f.excerpt in text for k, f in got.items() if k not in ("zahlung", "dokumenttyp"))


def test_the_recipient_fact_is_seen_by_the_addressee_rule():
    from services.document_contact_points import ISSUER_KINDS, RECIPIENT_KIND_PREFIXES

    got = facts(raw("cii_invoice"))
    assert [f.value for k, f in got.items() if k.startswith(RECIPIENT_KIND_PREFIXES)] == ["Beispiel Bau AG"]
    assert [f.value for k, f in got.items() if k in ISSUER_KINDS] == ["Beispiel Beratung UG"]


@pytest.mark.parametrize("fixture,expected", [
    ("ubl_invoice", date(2026, 3, 1)), ("ubl_credit_note", date(2026, 4, 2)), ("cii_invoice", date(2026, 5, 10)),
])
def test_the_document_date_comes_from_the_facts(fixture, expected):
    from services.document_date import derive_document_date

    rows = [(f.category, f.kind, f.normalized_value, f.value) for f in e_invoice_facts(parse_e_invoice(raw(fixture)))]
    assert derive_document_date(rows, reference_date=date(2026, 1, 1)) == expected


def test_a_credit_note_is_nothing_to_pay():
    got = facts(raw("ubl_credit_note"))
    assert got["gutschriftsnummer"].value == "GS-2026-7" and got["dokumenttyp"].value == "Gutschrift"
    assert "zahlung" not in got and "rechnungsnummer" not in got


@pytest.mark.parametrize("amount", [b"0.00", b"-5.00"])
def test_nothing_left_to_pay_is_no_deadline(amount):
    data = raw("ubl_invoice").replace(b">1000.00</cbc:PayableAmount>", b">" + amount + b"</cbc:PayableAmount>")
    assert "zahlung" not in facts(data)


def test_a_missing_amount_does_not_hide_the_deadline():
    data = raw("ubl_invoice").replace(b'<cbc:PayableAmount currencyID="EUR">1000.00</cbc:PayableAmount>', b"")
    due = facts(data)["zahlung"]
    assert (due.obligation_date, due.amount_value) == (date(2026, 3, 31), None)


def test_direct_debit():
    assert facts(raw("cii_invoice"))["zahlung"].payment_method == "lastschrift"


def test_several_due_dates_carry_no_amount_each():
    data = raw("ubl_invoice").replace(b"</cbc:PaymentID>", b"</cbc:PaymentID><cbc:PaymentDueDate>2026-04-30</cbc:PaymentDueDate>")
    dues = [f for f in e_invoice_facts(parse_e_invoice(data)) if f.kind == "zahlung"]
    assert [(f.obligation_date, f.amount_value) for f in dues] == [(date(2026, 3, 31), None), (date(2026, 4, 30), None)]


def test_a_recipient_carrying_the_issuers_vat_id_is_not_certain():
    data = raw("cii_invoice").replace(b"DE000000002", b"DE000000003")
    assert parse_e_invoice(data).recipient_is_company is False
