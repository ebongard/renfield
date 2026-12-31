"""Schicht A facts of an e-invoice, read from the parsed XML instead of the model.

Uses the kinds the extractor already emits, so every reader works unchanged: the
addressee rule finds ``empfaenger``, the document date comes from
``rechnungsdatum`` / ``gutschriftsdatum``, and the due date is a ``zahlung``
obligation like any other deadline.

``value`` and ``excerpt`` are taken from the line of ``e_invoice.render_text``, the
text the document is searched by.
"""
from __future__ import annotations

import re
from decimal import Decimal

from models.database import (
    DOC_FACT_CATEGORY_IDENTIFIER,
    DOC_FACT_CATEGORY_OBLIGATION,
    DOC_FACT_CATEGORY_UNIVERSAL,
    DOC_FACT_SOURCE_DETERMINISTIC,
)
from services.e_invoice import (
    CREDIT_NOTE,
    GROSS_KINDS,
    PAYMENT_KIND_PARTS,
    EInvoice,
    format_amount,
    format_date,
)
from services.schicht_a_extractor import ExtractedFact

_MAX_VALUE = 500  # as the model's facts

#: The model's labels for what the XML says under one fixed kind.
_SAME_AS = {
    "aussteller": frozenset({"aussteller", "issuer", "absender", "rechnungssteller"}),
    "rechnungsnummer": frozenset({"rechnungsnummer", "rechnungsnr", "rechnung_nr", "invoice_number"}),
    "gutschriftsnummer": frozenset({"gutschriftsnummer", "gutschriftnummer", "credit_note_number"}),
    "rechnungsdatum": frozenset({"rechnungsdatum", "invoice_date", "ausstellungsdatum", "belegdatum"}),
    "gutschriftsdatum": frozenset({"gutschriftsdatum", "gutschriftdatum", "ausstellungsdatum", "belegdatum"}),
    "gesamtbetrag": GROSS_KINDS,
    "nettobetrag": frozenset({"nettobetrag", "netto", "summe_netto", "gesamtbetrag_netto", "nettosumme"}),
    "steuerbetrag": frozenset({
        "steuerbetrag", "umsatzsteuer", "umsatzsteuerbetrag", "mehrwertsteuer", "mwst", "mwst_betrag", "ust",
    }),
    "zahlbetrag": frozenset({"zahlbetrag", "zu_zahlen", "zu_zahlender_betrag", "restbetrag", "offener_betrag"}),
    "dokumenttyp": frozenset({"dokumenttyp", "belegart", "dokumentart", "document_type"}),
    "verwendungszweck": frozenset({"verwendungszweck"}),
}
_RECIPIENT_RE = re.compile(r"^(rechnungs)?(empf|recipient|adressat)")


def is_payment(fact: ExtractedFact) -> bool:
    return (
        fact.category == DOC_FACT_CATEGORY_OBLIGATION and not fact.legal_gate
        and any(part in fact.kind for part in PAYMENT_KIND_PARTS)
    )


def overlay(xml: list[ExtractedFact], text: list[ExtractedFact]) -> list[ExtractedFact]:
    """The facts of a PDF with an embedded e-invoice: the XML's, plus every fact of
    the text the XML does not state. A field missing in the XML (the small ZUGFeRD
    profiles have no due date, for one) therefore never costs a fact."""
    kinds = {f.kind for f in xml}
    replaced = {label for kind in kinds for label in _SAME_AS.get(kind, ())}
    ibans = {f.normalized_value for f in xml if f.kind == "iban"}
    settled = (
        any(f.category == DOC_FACT_CATEGORY_OBLIGATION for f in xml) or "gutschriftsnummer" in kinds
        or any(f.kind == "zahlbetrag" and f.amount_value <= 0 for f in xml)
    )

    def stated(fact: ExtractedFact) -> bool:
        if fact.category == DOC_FACT_CATEGORY_OBLIGATION:
            return settled and is_payment(fact)
        return (
            fact.kind in replaced
            or ("empfaenger" in kinds and _RECIPIENT_RE.match(fact.kind) is not None)
            # A footer may print further accounts: only the same one is stated.
            or (fact.kind == "iban" and fact.normalized_value in ibans)
        )

    return [*xml, *(f for f in text if not stated(f))]


def e_invoice_facts(invoice: EInvoice) -> list[ExtractedFact]:
    facts: list[ExtractedFact] = []

    def add(category: str, kind: str, label: str, value: str | None, **more) -> None:
        if not value:
            return
        facts.append(ExtractedFact(
            category=category, kind=kind, value=value[:_MAX_VALUE],
            normalized_value="".join(value.split()) if category == DOC_FACT_CATEGORY_IDENTIFIER else None,
            excerpt=f"{label}: {value}"[:_MAX_VALUE],
            confidence=1.0, source=DOC_FACT_SOURCE_DETERMINISTIC, **more,
        ))

    def add_amount(kind: str, label: str, value: Decimal | None) -> None:
        if value is not None:
            add(DOC_FACT_CATEGORY_UNIVERSAL, kind, label, format_amount(value, invoice.currency),
                amount_value=value, amount_currency=invoice.currency)

    credit = invoice.kind == CREDIT_NOTE
    issued = format_date(invoice.issue_date) if invoice.issue_date else None
    if invoice.kind is not None:
        add(DOC_FACT_CATEGORY_UNIVERSAL, "dokumenttyp", "Dokumenttyp", invoice.label)
    add(DOC_FACT_CATEGORY_UNIVERSAL, "aussteller", "Aussteller", invoice.issuer.name)
    add(DOC_FACT_CATEGORY_UNIVERSAL, "empfaenger", "Empfänger", invoice.recipient.name)
    if credit:
        add(DOC_FACT_CATEGORY_IDENTIFIER, "gutschriftsnummer", "Gutschriftsnummer", invoice.number)
        add(DOC_FACT_CATEGORY_UNIVERSAL, "gutschriftsdatum", "Gutschriftsdatum", issued)
    else:
        add(DOC_FACT_CATEGORY_IDENTIFIER, "rechnungsnummer", "Rechnungsnummer", invoice.number)
        add(DOC_FACT_CATEGORY_UNIVERSAL, "rechnungsdatum", "Rechnungsdatum", issued)
    add_amount("nettobetrag", "Nettobetrag", invoice.net)
    add_amount("steuerbetrag", "Steuerbetrag", invoice.tax)
    add_amount("gesamtbetrag", "Gesamtbetrag", invoice.gross)
    add_amount("zahlbetrag", "Zahlbetrag", invoice.amount_due)
    add(DOC_FACT_CATEGORY_IDENTIFIER, "verwendungszweck", "Verwendungszweck", invoice.payment_reference)
    add(DOC_FACT_CATEGORY_IDENTIFIER, "iban", "IBAN", invoice.iban)

    # Something to pay: never on a credit note, nor when the XML says nothing is
    # left. A missing amount does not hide the deadline.
    if not credit and (invoice.amount_due is None or invoice.amount_due > 0):
        # Several dates (instalments): the total belongs to none of them alone.
        amount = invoice.amount_due if len(invoice.due_dates) == 1 else None
        for due in invoice.due_dates:
            text = f"Fällig am: {format_date(due)}"
            if amount is not None:
                text += f", Zahlbetrag: {format_amount(amount, invoice.currency)}"
            facts.append(ExtractedFact(
                category=DOC_FACT_CATEGORY_OBLIGATION, kind="zahlung", value=text, excerpt=text,
                obligation_date=due, amount_value=amount,
                amount_currency=invoice.currency if amount is not None else None,
                payment_method=(
                    None if invoice.direct_debit is None else "lastschrift" if invoice.direct_debit else "manual"
                ),
                confidence=1.0, source=DOC_FACT_SOURCE_DETERMINISTIC,
            ))
    return facts
