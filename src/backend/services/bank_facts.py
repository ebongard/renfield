"""Bank bookings carried by Schicht-A document facts — one convention, both ends.

A PDF bank statement (Kontoauszug) lists bookings: a date, often a value date,
a signed amount, the other party and the purpose (Verwendungszweck). With the
bank-statement block of the extraction prompt switched on
(``SCHICHT_A_BANK_TRANSACTIONS_ENABLED``) the model answers ONE fact per
booking under the fixed kind ``buchung``; this module fixes the convention
WITHOUT a schema change:

  * kind ``buchung`` (category ``universal``): ``value`` is the amount as
    printed (with its sign or S/H mark), ``amount_value`` the SIGNED amount,
    ``normalized_value`` the linkable form built by :func:`compose_booking` —
    a compact JSON object with sorted keys::

        {"amount":"-850.00","booking_date":"2024-03-01","counterparty":"…",
         "currency":"EUR","purpose":"…","sign":"printed","value_date":"2024-03-01"}

    ``amount`` (plain signed decimal) and ``sign`` (where the sign came from:
    ``printed`` — a sign, ``S``/``H`` or ``Soll``/``Haben`` in the print — or
    ``model`` — the model's signed number, for statements that print debit
    and credit in separate columns) are always present; every other key only
    when the document states it. JSON and not ``key=value;…`` like the meter
    convention, because a counterparty or a purpose is free text that may hold
    any separator.

No counterparty IBAN is asked for or stored here (the rental plugin never keeps
a tenant's bank details); the deterministic IBAN pass of the extractor is a
separate, unchanged thing.

The write end (:func:`compose_booking`) is called by the extractor's payload
mapping, :func:`ground_booking_parts` by its grounding step; the read end
(:func:`parse_bank_facts`) turns the facts of ONE document into typed records.
All are pure: no database, no model call, no settings.

🛑 Read rule: :func:`parse_bank_facts` takes facts the CALLER already fetched
with ``DocumentFactRetrieval.facts_for_document(document_id, asker_id=…)``. It
never queries, so it cannot widen what the asker may see. Do not add a query
without the asker.

Nothing is guessed. A printed amount whose single separator could be a decimal
or a thousands mark (``1.234``) is read by the DOCUMENT's language exactly as a
meter reading is (:func:`services.meter_facts.read_printed`). An amount without
a sign in the print and without a signed number from the model has no
normalized form (:data:`SIGN_UNKNOWN`); so has a print carrying two
contradicting marks. A sign in the print wins over the model's number — the
print is the document — and the disagreement is counted. No count cap: a
statement with hundreds of bookings yields hundreds of facts; when recall is
poor the matcher is loosened, never a cap added.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from services.meter_facts import READ_OK, read_printed

BOOKING_KIND = "buchung"

SIGN_PRINTED = "printed"
SIGN_MODEL = "model"
_SIGN_SOURCES = (SIGN_PRINTED, SIGN_MODEL)

# Why a booking has no normalized form (besides the meter_facts READ_* reasons
# for the number itself). Content-free, counted by the extractor.
SIGN_UNKNOWN = "sign_unknown"              # no sign printed, no signed number from the model
SIGN_CONTRADICTION = "sign_contradiction"  # the print carries a debit AND a credit mark
AMOUNT_ZERO = "amount_zero"                # a booking of 0: no direction, nothing to book
# The model's signed number says the other direction than the print (print wins).
NOTE_SIGN_MODEL_DISAGREED = "sign_model_disagreed"

# Parts removed from the normalized form because the text does not hold them.
PART_AMOUNT_UNGROUNDED = "amount_ungrounded"        # the whole form goes: no amount, no booking
PART_BOOKING_DATE_UNGROUNDED = "booking_date_ungrounded"
PART_VALUE_DATE_UNGROUNDED = "value_date_ungrounded"
PART_COUNTERPARTY_UNGROUNDED = "counterparty_ungrounded"
PART_PURPOSE_UNGROUNDED = "purpose_ungrounded"

_KEYS = ("amount", "booking_date", "counterparty", "currency", "purpose", "sign", "value_date")
_AMOUNT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")

# Sign marks in a printed amount. A sign right in front of the number (after an
# optional currency) or right behind it ("850,00-", the German bank style);
# a debit/credit word as the last token.
_SIGNS_NEGATIVE = ("-", "−", "–")
_LEADING_SIGN_RE = re.compile(r"^(?P<head>\s*(?:[A-Za-z]{3}|[€$£])?\s*)(?P<sign>[-+−–])\s*(?=\d)")
_TRAILING_SIGN_RE = re.compile(r"(?<=\d)\s*(?P<sign>[-+−–])(?P<tail>\s*(?:[A-Za-z]{3}|[€$£])?\s*)$")
_TRAILING_WORD_RE = re.compile(r"\s+(?P<word>S|H|Soll|Haben|SOLL|HABEN|DR|CR|Dr|Cr)\.?\s*$")
_DEBIT_WORDS = frozenset({"s", "soll", "dr"})


@dataclass(frozen=True)
class Booking:
    """One booking of a statement. ``amount`` is signed: a debit is negative."""
    amount: Decimal
    printed: str
    sign: str
    currency: str | None = None
    booking_date: date | None = None
    value_date: date | None = None
    counterparty: str | None = None
    purpose: str | None = None
    fact_id: int | None = None
    excerpt: str | None = None


@dataclass
class BankFacts:
    """The bookings of one document. ``skipped`` counts ``buchung`` facts that
    could not be read under the convention (older or malformed facts)."""
    bookings: list[Booking] = field(default_factory=list)
    skipped: int = 0


# ---------------------------------------------------------------------------
# Label drift
# ---------------------------------------------------------------------------

# A model sometimes numbers or qualifies the label although the prompt names
# only `buchung`. Folded back, anchored, from CLOSED lists -- `buchungsdatum`,
# `buchungstext`, `umsatz`, `saldo` are other things and stay as they are.
FOLD_NUMBERED = "numbered"   # buchung_1, buchung_17
FOLD_SUFFIX = "suffix"       # buchung_soll, buchung_gutschrift, ...
FOLD_SYNONYM = "synonym"     # kontobewegung, kontoumsatz, bank_booking, bank_transaction
_FOLD_SUFFIXES = ("soll", "haben", "gutschrift", "lastschrift", "eingang", "ausgang",
                  "ueberweisung", "dauerauftrag")
_FOLD_NUMBERED_RE = re.compile(r"^buchung_?\d{1,4}$")
_FOLD_SUFFIX_RE = re.compile(r"^buchung_(?:" + "|".join(_FOLD_SUFFIXES) + r")$")
_FOLD_SYNONYMS = frozenset({"kontobewegung", "kontoumsatz", "bank_booking", "bank_transaction"})


def fold_bank_kind(kind: str) -> tuple[str, str | None]:
    """``(kind, fold class or None)``: a variant of ``buchung`` folded to it;
    anything else unchanged."""
    if _FOLD_NUMBERED_RE.match(kind):
        return BOOKING_KIND, FOLD_NUMBERED
    if _FOLD_SUFFIX_RE.match(kind):
        return BOOKING_KIND, FOLD_SUFFIX
    if kind in _FOLD_SYNONYMS:
        return BOOKING_KIND, FOLD_SYNONYM
    return kind, None


# ---------------------------------------------------------------------------
# The signed amount
# ---------------------------------------------------------------------------


def _hint(raw: Any) -> Decimal | None:
    """The model's signed number, read plainly, or None."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        raw = str(raw)
    if not isinstance(raw, str):
        return None
    try:
        value = Decimal(raw.strip())
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _printed_marks(printed: str) -> tuple[str, list[int]]:
    """The print without its sign marks, and the direction of every mark found
    (-1 debit, +1 credit)."""
    marks: list[int] = []
    rest = printed
    word = _TRAILING_WORD_RE.search(rest)
    if word:
        marks.append(-1 if word.group("word").lower() in _DEBIT_WORDS else 1)
        rest = rest[:word.start()]
    lead = _LEADING_SIGN_RE.match(rest)
    if lead:
        marks.append(-1 if lead.group("sign") in _SIGNS_NEGATIVE else 1)
        rest = lead.group("head") + rest[lead.end():]
    trail = _TRAILING_SIGN_RE.search(rest)
    if trail:
        marks.append(-1 if trail.group("sign") in _SIGNS_NEGATIVE else 1)
        rest = rest[:trail.start()] + trail.group("tail")
    return rest, marks


def read_signed_amount(
    printed: Any, hint: Any = None, language: Any = None,
) -> tuple[Decimal | None, str | None, str, list[str]]:
    """``(signed amount, sign source, status, notes)`` for an amount as printed.

    ``status`` is ``ok`` or why there is no amount (a meter_facts ``READ_*``
    reason for the number, :data:`SIGN_UNKNOWN`, :data:`SIGN_CONTRADICTION`,
    :data:`AMOUNT_ZERO`). The magnitude comes from the PRINT (the model's
    number only decides an ambiguous separator, as for a meter reading); the
    sign from the print where it carries one, else from the model's number."""
    if not isinstance(printed, str):
        _value, _unit, status = read_printed(printed)
        return None, None, status, []
    rest, marks = _printed_marks(printed)
    hinted = _hint(hint)
    magnitude, _unit, status = read_printed(
        rest, format(abs(hinted), "f") if hinted is not None else None, language)
    if magnitude is None:
        return None, None, status, []
    if set(marks) == {-1, 1}:
        return None, None, SIGN_CONTRADICTION, []
    if magnitude == 0:
        return None, None, AMOUNT_ZERO, []
    notes: list[str] = []
    if marks:
        direction, source = marks[0], SIGN_PRINTED
        if hinted is not None and hinted != 0 and (hinted < 0) != (direction < 0):
            notes.append(NOTE_SIGN_MODEL_DISAGREED)
    elif hinted is not None and hinted != 0:
        direction, source = (-1 if hinted < 0 else 1), SIGN_MODEL
    else:
        return None, None, SIGN_UNKNOWN, []
    return magnitude.copy_negate() if direction < 0 else magnitude, source, READ_OK, notes


# ---------------------------------------------------------------------------
# Write end — called by the extractor's payload mapping
# ---------------------------------------------------------------------------


def _clean_text(raw: Any) -> str | None:
    """Whitespace-collapsed text, or None. Not clipped: the grounding step keeps
    it only when the document text holds it, whatever its length."""
    if not isinstance(raw, str):
        return None
    text = " ".join(raw.split())
    return text or None


def _encode(fields: Mapping[str, str | None]) -> str:
    return json.dumps({k: v for k, v in sorted(fields.items()) if v},
                      ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def compose_booking(
    printed: Any,
    *,
    amount_hint: Any = None,
    currency: str | None = None,
    booking_date: date | None = None,
    value_date: date | None = None,
    counterparty: Any = None,
    purpose: Any = None,
    language: Any = None,
    problems: list[str] | None = None,
    notes: list[str] | None = None,
) -> tuple[str | None, Decimal | None]:
    """``(normalized_value, signed amount)`` of a ``buchung`` fact, or
    ``(None, None)`` when the print yields no certain signed amount — the
    reason is then appended to ``problems``. ``currency`` and the dates come
    already cleaned by the caller (the extractor's own helpers)."""
    amount, sign, status, amount_notes = read_signed_amount(printed, amount_hint, language)
    if notes is not None:
        notes.extend(amount_notes)
    if amount is None:
        if problems is not None:
            problems.append(status)
        return None, None
    fields: dict[str, str | None] = {
        "amount": format(amount, "f"),
        "sign": sign,
        "currency": currency if isinstance(currency, str) and _CURRENCY_RE.match(currency) else None,
        "booking_date": booking_date.isoformat() if isinstance(booking_date, date) else None,
        "value_date": value_date.isoformat() if isinstance(value_date, date) else None,
        "counterparty": _clean_text(counterparty),
        "purpose": _clean_text(purpose),
    }
    return _encode(fields), amount


# ---------------------------------------------------------------------------
# Grounding — the parts the text does not hold are dropped
# ---------------------------------------------------------------------------


def _date_grounded(day: date, grounding: Any) -> bool:
    """The text prints this date — in full, or as day and month without a year
    ("15.03.", the usual booking line) with the year printed elsewhere (as a
    number or inside a full date, e.g. the statement period)."""
    if day in grounding.dates:
        return True
    if (day.day, day.month) not in grounding.day_months:
        return False
    return grounding.holds_number(day.year) or any(d.year == day.year for d in grounding.dates)


def ground_booking_parts(
    normalized: str, grounding: Any, printed: Any = None,
) -> tuple[str | None, list[str]]:
    """``(normalized form with only what the text holds, dropped part labels)``.

    ``grounding`` is a :class:`services.fact_grounding.GroundingText`. The
    amount is grounded when the text prints its magnitude as a number, or
    prints the booking's ``printed`` value verbatim -- a column layout such as
    ``Ref 03      180,00 H`` collapses to ``03 180,00``, which the number
    matcher reads as one blank-grouped number. An amount grounded neither way
    takes the whole form with it (a booking without its amount links nothing).
    A form that is not this convention is returned unchanged."""
    parsed = _decode(normalized)
    if parsed is None:
        return normalized, []
    dropped: list[str] = []
    if not (grounding.holds_number(abs(Decimal(parsed["amount"])))
            or (isinstance(printed, str) and grounding.holds(printed))):
        return None, [PART_AMOUNT_UNGROUNDED]
    for key, label in (("booking_date", PART_BOOKING_DATE_UNGROUNDED),
                       ("value_date", PART_VALUE_DATE_UNGROUNDED)):
        if key in parsed and not _date_grounded(date.fromisoformat(parsed[key]), grounding):
            del parsed[key]
            dropped.append(label)
    if "counterparty" in parsed and not (
            grounding.holds(parsed["counterparty"]) or grounding.holds_excerpt(parsed["counterparty"])):
        del parsed["counterparty"]
        dropped.append(PART_COUNTERPARTY_UNGROUNDED)
    if "purpose" in parsed and not grounding.holds_excerpt(parsed["purpose"]):
        del parsed["purpose"]
        dropped.append(PART_PURPOSE_UNGROUNDED)
    return (_encode(parsed) if dropped else normalized), dropped


# ---------------------------------------------------------------------------
# Read end
# ---------------------------------------------------------------------------


def _decode(normalized: Any) -> dict[str, str] | None:
    """Strict inverse of the encoding; anything off returns None."""
    if not isinstance(normalized, str) or not normalized.startswith("{"):
        return None
    try:
        raw = json.loads(normalized)
    except ValueError:
        return None
    if not isinstance(raw, dict) or not raw or set(raw) - set(_KEYS):
        return None
    if not all(isinstance(v, str) and v for v in raw.values()):
        return None
    if not _AMOUNT_RE.match(raw.get("amount", "")) or raw.get("sign") not in _SIGN_SOURCES:
        return None
    if Decimal(raw["amount"]) == 0:
        return None
    if "currency" in raw and not _CURRENCY_RE.match(raw["currency"]):
        return None
    for key in ("booking_date", "value_date"):
        if key in raw:
            if not _ISO_DATE_RE.match(raw[key]):
                return None
            try:
                date.fromisoformat(raw[key])
            except ValueError:
                return None
    return raw


def parse_normalized_booking(normalized: Any) -> dict[str, Any] | None:
    """The typed fields of a normalized ``buchung`` form, or None."""
    raw = _decode(normalized)
    if raw is None:
        return None
    out: dict[str, Any] = {"amount": Decimal(raw["amount"]), "sign": raw["sign"]}
    for key in ("booking_date", "value_date"):
        if key in raw:
            out[key] = date.fromisoformat(raw[key])
    for key in ("currency", "counterparty", "purpose"):
        if key in raw:
            out[key] = raw[key]
    return out


def parse_bank_facts(facts: Iterable[Mapping[str, Any]]) -> BankFacts:
    """Typed bookings from the facts of ONE document, in fact order.

    ``facts`` are the dicts returned by
    ``DocumentFactRetrieval.facts_for_document(document_id, asker_id=…)`` — see
    the read rule in the module docstring. Facts of other kinds are ignored; a
    ``buchung`` fact that does not follow the convention is counted in
    ``skipped``. Two equal bookings stay two bookings (a statement may list
    the same transfer twice). Raises ``ValueError`` when the facts span several
    documents."""
    rows = [f for f in facts if isinstance(f, Mapping)]
    document_ids = {f.get("document_id") for f in rows if f.get("document_id") is not None}
    if len(document_ids) > 1:
        raise ValueError("parse_bank_facts takes the facts of one document")
    result = BankFacts()
    for f in rows:
        if f.get("kind") != BOOKING_KIND:
            continue
        parsed = parse_normalized_booking(f.get("normalized_value"))
        printed = f.get("value")
        if parsed is None or not isinstance(printed, str):
            result.skipped += 1
            continue
        excerpt = f.get("excerpt")
        result.bookings.append(Booking(
            amount=parsed["amount"],
            printed=printed,
            sign=parsed["sign"],
            currency=parsed.get("currency"),
            booking_date=parsed.get("booking_date"),
            value_date=parsed.get("value_date"),
            counterparty=parsed.get("counterparty"),
            purpose=parsed.get("purpose"),
            fact_id=f.get("id"),
            excerpt=excerpt if isinstance(excerpt, str) else None,
        ))
    return result
