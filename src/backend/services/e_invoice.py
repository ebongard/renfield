"""Structured e-invoices (EN 16931 / XRechnung): one XML file -> one ``EInvoice``.

Pure: bytes in, dataclass out, no I/O, no settings, no model. Reads the three
document types a German XRechnung may use: UBL ``Invoice``, UBL ``CreditNote``
and UN/CEFACT CII ``CrossIndustryInvoice``. The ROOT ELEMENT'S NAMESPACE decides;
a file name or MIME type proves nothing, and any other XML (a CAMT bank
statement, an order) is refused as ``xml_not_e_invoice``.

🛑 The file is untrusted. It is read with expat directly, and any DOCTYPE stops
the parse: without one there are no entity declarations, so neither external
entities (XXE), external DTDs nor entity expansion can occur. Size, element count
and nesting are bounded.

🛑 Nothing is guessed. A field the XML does not carry, or that cannot be read as
what it should be, is ``None`` -- never a default, never derived from another.
Amounts are ``Decimal``.

``render_text`` is the readable text that search, the knowledge graph and the
preview work on. The facts are built in ``services/e_invoice_facts.py``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.parsers import expat

# Refusal reasons: stable codes, answered to the watcher as ``detail`` and stored
# as the document's ``error_message``.
REASON_NOT_E_INVOICE = "xml_not_e_invoice"      # well-formed XML of another kind
REASON_EMPTY = "xml_e_invoice_empty"            # the right root, no readable field
REASON_MALFORMED = "xml_malformed"              # not XML
REASON_DOCTYPE = "xml_doctype_refused"          # carries a DOCTYPE
REASON_TOO_LARGE = "xml_too_large"              # size, element count or nesting

INVOICE = "invoice"
CREDIT_NOTE = "credit_note"

MAX_BYTES = 50 * 1024 * 1024
MAX_ELEMENTS = 500_000
MAX_DEPTH = 64

_UBL = "urn:oasis:names:specification:ubl:schema:xsd:"
_ROOT_UBL_INVOICE = f"{{{_UBL}Invoice-2}}Invoice"
_ROOT_UBL_CREDIT_NOTE = f"{{{_UBL}CreditNote-2}}CreditNote"
_ROOT_CII = "{urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100}CrossIndustryInvoice"
_ROOTS = (_ROOT_UBL_INVOICE, _ROOT_UBL_CREDIT_NOTE, _ROOT_CII)

_NS = {
    "cac": f"{_UBL}CommonAggregateComponents-2",
    "cbc": f"{_UBL}CommonBasicComponents-2",
    "rsm": "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100",
    "ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100",
    "udt": "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100",
}
# Embedded attachments (base64, up to megabytes) are never read here; the stored
# original keeps them.
_BINARY_ELEMENTS = frozenset({"EmbeddedDocumentBinaryObject", "AttachmentBinaryObject"})

# UNTDID 1001 codes (BT-3). A code in neither set (a pro-forma invoice, say) leaves
# the kind open: a person decides.
_CREDIT_NOTE_CODES = frozenset({"81", "83", "261", "262", "296", "308", "381", "396", "420", "458", "532"})
_INVOICE_CODES = frozenset({
    "80", "82", "84", "326", "380", "383", "384", "385", "386", "388", "389", "390",
    "393", "394", "395", "575", "623", "780", "875", "876", "877",
})
_CORRECTED_INVOICE = "384"
# UNTDID 4461 codes (BT-81).
_DIRECT_DEBIT_CODES = frozenset({"49", "59"})
_TRANSFER_CODES = frozenset({"30", "31", "42", "58"})

_AMOUNT_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:Z|[+-]\d{2}:\d{2})?")
_CURRENCY_RE = re.compile(r"[A-Z]{3}")
_VAT_ID_RE = re.compile(r"[A-Z]{2}[0-9A-Z+*]{2,13}")
_IBAN_RE = re.compile(r"[A-Z]{2}[0-9]{2}[0-9A-Z]{10,30}")

#: Parts of an obligation kind that mean "pay this invoice" (the kind is a free
#: label of the model). A discount date ("skonto...") is a date of its own.
PAYMENT_KIND_PARTS = ("zahl", "faellig", "fällig", "payment", "due", "lastschrift", "abbuchung")
GROSS_KINDS = frozenset({
    "gesamtbetrag", "rechnungsbetrag", "bruttobetrag", "gesamtbetrag_brutto", "gesamtsumme", "endbetrag",
    "rechnungssumme", "summe_brutto", "brutto", "gesamt", "gutschriftsbetrag", "total",
})


class EInvoiceError(ValueError):
    """The bytes are no e-invoice this module reads; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Party:
    name: str | None = None
    address: str | None = None
    vat_id: str | None = None


@dataclass(frozen=True)
class Line:
    text: str
    quantity: Decimal | None = None
    net: Decimal | None = None


@dataclass(frozen=True)
class EInvoice:
    #: INVOICE, CREDIT_NOTE, or None when the XML's type code leaves it open.
    kind: str | None = None
    type_code: str | None = None
    number: str | None = None
    issue_date: date | None = None
    #: Every distinct due date. EN 16931 allows one; an extension may list several.
    due_dates: tuple[date, ...] = ()
    issuer: Party = Party()
    recipient: Party = Party()
    currency: str | None = None
    net: Decimal | None = None
    tax: Decimal | None = None
    gross: Decimal | None = None
    amount_due: Decimal | None = None
    payment_reference: str | None = None
    iban: str | None = None
    direct_debit: bool | None = None
    notes: tuple[str, ...] = ()
    lines: tuple[Line, ...] = ()
    #: UN/CEFACT CII, the only syntax ZUGFeRD / Factur-X embeds in a PDF.
    is_cii: bool = False

    @property
    def label(self) -> str:
        if self.type_code == _CORRECTED_INVOICE:
            return "Rechnungskorrektur"
        return {INVOICE: "Rechnung", CREDIT_NOTE: "Gutschrift"}.get(self.kind or "", "Beleg")

    @property
    def recipient_is_company(self) -> bool:
        """Certain only with a VAT id of the recipient's own: private persons have
        none. False means "not known from the XML", never "a person"."""
        vat = self.recipient.vat_id
        return bool(vat) and vat != self.issuer.vat_id


def is_xml_name(filename: str | None) -> bool:
    return Path(filename or "").suffix.lower() == ".xml"


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _parse_tree(data: bytes) -> ET.Element:
    """The element tree, or :class:`EInvoiceError`. Stops at a DOCTYPE, at a root
    that is no e-invoice and at the bounds, i.e. before the rest is built."""
    if len(data) > MAX_BYTES:
        raise EInvoiceError(REASON_TOO_LARGE)
    builder = ET.TreeBuilder()
    open_names: list[str] = []
    count = 0

    def name(raw: str) -> str:
        return "{" + raw if "}" in raw else raw

    def start(tag: str, attrs: dict[str, str]) -> None:
        nonlocal count
        count += 1
        if count > MAX_ELEMENTS or len(open_names) >= MAX_DEPTH:
            raise EInvoiceError(REASON_TOO_LARGE)
        tag = name(tag)
        if not open_names and tag not in _ROOTS:
            raise EInvoiceError(REASON_NOT_E_INVOICE)
        open_names.append(tag.rpartition("}")[2])
        builder.start(tag, {name(k): v for k, v in attrs.items()})

    def end(tag: str) -> None:
        open_names.pop()
        builder.end(name(tag))

    def text(value: str) -> None:
        if open_names and open_names[-1] not in _BINARY_ELEMENTS:
            builder.data(value)

    def doctype(*_args) -> None:
        raise EInvoiceError(REASON_DOCTYPE)

    parser = expat.ParserCreate(namespace_separator="}")
    parser.buffer_text = True
    parser.StartDoctypeDeclHandler = doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    try:
        parser.Parse(data, True)
        return builder.close()
    except EInvoiceError:
        raise
    except (expat.ExpatError, LookupError, ValueError, AssertionError):
        # LookupError / ValueError: an encoding declaration nobody can decode.
        # 🛑 `from None`: the parser's message may quote the document.
        raise EInvoiceError(REASON_MALFORMED) from None


def _clean(value: str | None) -> str | None:
    """One line: a line break inside a field must not start a line of its own in
    the rendered text ("Muster\\nEmpfänger: ...")."""
    return " ".join((value or "").split()) or None


def _text(node: ET.Element | None, path: str) -> str | None:
    return _clean(node.findtext(path, namespaces=_NS)) if node is not None else None


def _first(node: ET.Element | None, *paths: str) -> str | None:
    return next((t for p in paths if (t := _text(node, p))), None)


def _texts(node: ET.Element, path: str) -> tuple[str, ...]:
    return tuple(t for e in node.findall(path, _NS) if (t := _clean(e.text)))


def _amount(value: str | None) -> Decimal | None:
    value = (value or "").strip()
    if len(value) > 40 or not _AMOUNT_RE.fullmatch(value) or not value.isascii():
        return None
    return Decimal(value)


def _iso_date(value: str | None) -> date | None:
    match = _ISO_DATE_RE.fullmatch((value or "").strip())
    try:
        return date.fromisoformat(match.group(1)) if match else None
    except ValueError:
        return None


def _cii_date(node: ET.Element | None) -> date | None:
    """``udt:DateTimeString`` in format 102 (YYYYMMDD), the only one EN 16931 allows."""
    value = (node.text or "").strip() if node is not None else ""
    if node is None or node.get("format", "102") != "102" or not re.fullmatch(r"[0-9]{8}", value):
        return None
    return _iso_date(f"{value[:4]}-{value[4:6]}-{value[6:]}")


def _currency(value: str | None) -> str | None:
    value = (value or "").strip()
    return value if _CURRENCY_RE.fullmatch(value) else None


def _vat_id(value: str | None) -> str | None:
    value = re.sub(r"[\s.\-]", "", value or "").upper()
    return value if _VAT_ID_RE.fullmatch(value) else None


def _iban(value: str | None) -> str | None:
    """The account id only where it is an IBAN; UBL also allows other schemes."""
    value = "".join((value or "").split()).upper()
    return value if _IBAN_RE.fullmatch(value) else None


def _kind(code: str | None, by_root: str | None) -> str | None:
    if code is None or by_root == CREDIT_NOTE:
        return by_root
    if code in _CREDIT_NOTE_CODES:
        return CREDIT_NOTE
    return INVOICE if code in _INVOICE_CODES else None


def _direct_debit(code: str | None) -> bool | None:
    if code in _DIRECT_DEBIT_CODES:
        return True
    return False if code in _TRANSFER_CODES else None


def _tax_in(amounts: list[ET.Element], currency: str | None) -> Decimal | None:
    """The tax total in the document's currency. A second one, in the seller's
    accounting currency (BT-111), is a different figure."""
    for node in amounts:
        if currency and node.get("currencyID") == currency:
            return _amount(node.text)
    return _amount(amounts[0].text) if len(amounts) == 1 and amounts[0].get("currencyID") is None else None


def _join(*parts: str | None) -> str | None:
    return ", ".join(p for p in parts if p) or None


def _line_text(name: str | None, description: str | None) -> str | None:
    if name and description and description != name:
        return f"{name} – {description}"
    return name or description


def _ubl_party(party: ET.Element | None) -> Party:
    if party is None:
        return Party()
    address = party.find("cac:PostalAddress", _NS)
    vat = next(
        (v for scheme in party.findall("cac:PartyTaxScheme", _NS)
         if (_text(scheme, "cac:TaxScheme/cbc:ID") or "").upper() == "VAT"
         and (v := _vat_id(_text(scheme, "cbc:CompanyID")))),
        None,
    )
    return Party(
        name=_first(party, "cac:PartyLegalEntity/cbc:RegistrationName", "cac:PartyName/cbc:Name"),
        address=_join(
            _text(address, "cbc:StreetName"), _text(address, "cbc:AdditionalStreetName"),
            _text(address, "cac:AddressLine/cbc:Line"),
            _clean(f"{_text(address, 'cbc:PostalZone') or ''} {_text(address, 'cbc:CityName') or ''}"),
            _text(address, "cac:Country/cbc:IdentificationCode"),
        ),
        vat_id=vat,
    )


def _from_ubl(root: ET.Element) -> EInvoice:
    credit = root.tag == _ROOT_UBL_CREDIT_NOTE
    line_tag, quantity_tag = (
        ("cac:CreditNoteLine", "cbc:CreditedQuantity") if credit else ("cac:InvoiceLine", "cbc:InvoicedQuantity")
    )
    totals = root.find("cac:LegalMonetaryTotal", _NS)
    payable = totals.find("cbc:PayableAmount", _NS) if totals is not None else None
    currency = _currency(_text(root, "cbc:DocumentCurrencyCode")) or (
        _currency(payable.get("currencyID")) if payable is not None else None
    )
    code = _text(root, "cbc:CreditNoteTypeCode" if credit else "cbc:InvoiceTypeCode")
    due = {
        d for path in ("cbc:DueDate", "cac:PaymentMeans/cbc:PaymentDueDate")
        for t in _texts(root, path) if (d := _iso_date(t))
    }
    lines = []
    for node in root.findall(line_tag, _NS):
        text = _line_text(_text(node, "cac:Item/cbc:Name"), _text(node, "cac:Item/cbc:Description"))
        if text:
            lines.append(Line(
                text, _amount(_text(node, quantity_tag)), _amount(_text(node, "cbc:LineExtensionAmount")),
            ))
    return EInvoice(
        kind=_kind(code, CREDIT_NOTE if credit else INVOICE),
        type_code=code,
        number=_text(root, "cbc:ID"),
        issue_date=_iso_date(_text(root, "cbc:IssueDate")),
        due_dates=tuple(sorted(due)),
        issuer=_ubl_party(root.find("cac:AccountingSupplierParty/cac:Party", _NS)),
        recipient=_ubl_party(root.find("cac:AccountingCustomerParty/cac:Party", _NS)),
        currency=currency,
        net=_amount(_text(totals, "cbc:TaxExclusiveAmount")),
        tax=_tax_in(root.findall("cac:TaxTotal/cbc:TaxAmount", _NS), currency),
        gross=_amount(_text(totals, "cbc:TaxInclusiveAmount")),
        amount_due=_amount(_text(totals, "cbc:PayableAmount")),
        payment_reference=_text(root, "cac:PaymentMeans/cbc:PaymentID"),
        iban=_iban(_text(root, "cac:PaymentMeans/cac:PayeeFinancialAccount/cbc:ID")),
        direct_debit=_direct_debit(_text(root, "cac:PaymentMeans/cbc:PaymentMeansCode")),
        notes=_texts(root, "cbc:Note") + _texts(root, "cac:PaymentTerms/cbc:Note"),
        lines=tuple(lines),
    )


def _cii_party(party: ET.Element | None) -> Party:
    if party is None:
        return Party()
    address = party.find("ram:PostalTradeAddress", _NS)
    vat = next(
        (v for node in party.findall("ram:SpecifiedTaxRegistration/ram:ID", _NS)
         if node.get("schemeID") == "VA" and (v := _vat_id(node.text))),
        None,
    )
    return Party(
        name=_text(party, "ram:Name"),
        address=_join(
            _text(address, "ram:LineOne"), _text(address, "ram:LineTwo"), _text(address, "ram:LineThree"),
            _clean(f"{_text(address, 'ram:PostcodeCode') or ''} {_text(address, 'ram:CityName') or ''}"),
            _text(address, "ram:CountryID"),
        ),
        vat_id=vat,
    )


def _from_cii(root: ET.Element) -> EInvoice:
    document = root.find("rsm:ExchangedDocument", _NS)
    trade = root.find("rsm:SupplyChainTradeTransaction", _NS)
    trade = trade if trade is not None else ET.Element("none")
    agreement = trade.find("ram:ApplicableHeaderTradeAgreement", _NS)
    settlement = trade.find("ram:ApplicableHeaderTradeSettlement", _NS)
    settlement = settlement if settlement is not None else ET.Element("none")
    totals = settlement.find("ram:SpecifiedTradeSettlementHeaderMonetarySummation", _NS)
    means = "ram:SpecifiedTradeSettlementPaymentMeans/"
    currency = _currency(_text(settlement, "ram:InvoiceCurrencyCode"))
    code = _text(document, "ram:TypeCode")
    due = {
        d for node in settlement.findall(
            "ram:SpecifiedTradePaymentTerms/ram:DueDateDateTime/udt:DateTimeString", _NS)
        if (d := _cii_date(node))
    }
    lines = []
    for node in trade.findall("ram:IncludedSupplyChainTradeLineItem", _NS):
        text = _line_text(
            _text(node, "ram:SpecifiedTradeProduct/ram:Name"),
            _text(node, "ram:SpecifiedTradeProduct/ram:Description"),
        )
        if text:
            lines.append(Line(
                text,
                _amount(_text(node, "ram:SpecifiedLineTradeDelivery/ram:BilledQuantity")),
                _amount(_text(
                    node, "ram:SpecifiedLineTradeSettlement/"
                    "ram:SpecifiedTradeSettlementLineMonetarySummation/ram:LineTotalAmount")),
            ))
    return EInvoice(
        is_cii=True,
        kind=_kind(code, None),
        type_code=code,
        number=_text(document, "ram:ID"),
        issue_date=_cii_date(
            document.find("ram:IssueDateTime/udt:DateTimeString", _NS) if document is not None else None
        ),
        due_dates=tuple(sorted(due)),
        issuer=_cii_party(agreement.find("ram:SellerTradeParty", _NS) if agreement is not None else None),
        recipient=_cii_party(agreement.find("ram:BuyerTradeParty", _NS) if agreement is not None else None),
        currency=currency,
        net=_amount(_text(totals, "ram:TaxBasisTotalAmount")),
        tax=_tax_in(totals.findall("ram:TaxTotalAmount", _NS) if totals is not None else [], currency),
        gross=_amount(_text(totals, "ram:GrandTotalAmount")),
        amount_due=_amount(_text(totals, "ram:DuePayableAmount")),
        payment_reference=_text(settlement, "ram:PaymentReference"),
        iban=_iban(_text(settlement, means + "ram:PayeePartyCreditorFinancialAccount/ram:IBANID")),
        direct_debit=_direct_debit(_text(settlement, means + "ram:TypeCode")),
        notes=(_texts(document, "ram:IncludedNote/ram:Content") if document is not None else ())
        + _texts(settlement, "ram:SpecifiedTradePaymentTerms/ram:Description"),
        lines=tuple(lines),
    )


def parse_e_invoice(data: bytes) -> EInvoice:
    """Read one e-invoice. Raises :class:`EInvoiceError` with a stable reason."""
    root = _parse_tree(data)
    invoice = _from_cii(root) if root.tag == _ROOT_CII else _from_ubl(root)
    if not (invoice.number or invoice.issuer.name or invoice.gross is not None or invoice.amount_due is not None):
        raise EInvoiceError(REASON_EMPTY)
    return invoice


# ---------------------------------------------------------------------------
# Readable text
# ---------------------------------------------------------------------------


def format_number(value: Decimal, min_decimals: int = 2) -> str:
    """German notation: ``1.234,56``; more decimals only where the XML has them."""
    decimals = max(min_decimals, -int(value.normalize().as_tuple().exponent))
    return f"{value:,.{decimals}f}".translate(str.maketrans(",.", ".,"))


def format_amount(value: Decimal, currency: str | None) -> str:
    return f"{format_number(value)} {currency}" if currency else format_number(value)


def format_date(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def title(invoice: EInvoice) -> str:
    head = f"{invoice.label} {invoice.number}" if invoice.number else invoice.label
    return f"{head} – {invoice.issuer.name}" if invoice.issuer.name else head


def refusal_reason(data: bytes) -> str | None:
    """Why ``data`` is no e-invoice we take, or None when it is one."""
    try:
        parse_e_invoice(data)
    except EInvoiceError as refused:
        return refused.reason
    return None


def render_text(invoice: EInvoice) -> str:
    """The invoice as labelled lines, parties first. A missing field has no line."""
    def money(value: Decimal | None) -> str | None:
        return None if value is None else format_amount(value, invoice.currency)

    number_label = "Gutschriftsnummer" if invoice.kind == CREDIT_NOTE else "Rechnungsnummer"
    date_label = "Gutschriftsdatum" if invoice.kind == CREDIT_NOTE else "Rechnungsdatum"
    head = [
        ("Aussteller", invoice.issuer.name),
        ("Anschrift des Ausstellers", invoice.issuer.address),
        ("USt-IdNr. des Ausstellers", invoice.issuer.vat_id),
        ("Empfänger", invoice.recipient.name),
        ("Anschrift des Empfängers", invoice.recipient.address),
        ("USt-IdNr. des Empfängers", invoice.recipient.vat_id),
        (number_label, invoice.number),
        (date_label, format_date(invoice.issue_date) if invoice.issue_date else None),
        *(("Fällig am", format_date(d)) for d in invoice.due_dates),
        ("Nettobetrag", money(invoice.net)),
        ("Steuerbetrag", money(invoice.tax)),
        ("Gesamtbetrag", money(invoice.gross)),
        ("Zahlbetrag", money(invoice.amount_due)),
        ("Verwendungszweck", invoice.payment_reference),
        ("IBAN", invoice.iban),
    ]
    out = [f"{invoice.label} (E-Rechnung)", *(f"{label}: {value}" for label, value in head if value)]
    out.extend(f"Hinweis: {note}" for note in invoice.notes)
    if invoice.lines:
        out.append("Positionen:")
        for number, line in enumerate(invoice.lines, start=1):
            extra = _join(
                f"Menge {format_number(line.quantity, 0)}" if line.quantity is not None else None, money(line.net),
            )
            out.append(f"{number}. {line.text}" + (f" ({extra})" if extra else ""))
    return "\n".join(out)
