"""Schicht A facts of an e-invoice, read from the parsed XML instead of the model.

Uses the kinds the extractor already emits, so every reader works unchanged: the
addressee rule finds ``empfaenger``, the document date comes from
``rechnungsdatum`` / ``gutschriftsdatum``, and the due date is a ``zahlung``
obligation like any other deadline.

``value`` and ``excerpt`` are taken from the line of ``e_invoice.render_text``, the
text the document is searched by.
"""
from __future__ import annotations

from decimal import Decimal

from models.database import (
    DOC_FACT_CATEGORY_IDENTIFIER,
    DOC_FACT_CATEGORY_OBLIGATION,
    DOC_FACT_CATEGORY_UNIVERSAL,
    DOC_FACT_SOURCE_DETERMINISTIC,
)
from services.e_invoice import CREDIT_NOTE, EInvoice, format_amount, format_date
from services.schicht_a_extractor import ExtractedFact

_MAX_VALUE = 500  # as the model's facts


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
