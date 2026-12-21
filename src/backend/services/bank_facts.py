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

The parts of a booking are grounded in its OWN line (the lines its verbatim
excerpt covers), never anywhere in the statement: a statement lists many
bookings, and an amount from one line with a counterparty from the next is a
phantom booking. Dates are taken AS PRINTED; a day and month without a year
(``15.03.``) stay open (``--03-15``) until grounding gives them the year of
the statement period -- only when that period holds the day exactly once --
or drops them. ``amount_value`` is the signed amount read from the print or
None, never the model's number.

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

from services.fact_grounding import GroundingText, dates_in, normalize, squish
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
# A date printed without a year whose year the statement period does not fix
# (no period printed, or it holds that day and month never or more than once).
PART_BOOKING_DATE_YEAR_UNRESOLVED = "booking_date_year_unresolved"
PART_VALUE_DATE_YEAR_UNRESOLVED = "value_date_year_unresolved"
# The excerpt is no verbatim run of lines of the text, so the booking's own line
# is unknown: every part but the amount goes (it could come from another line).
PART_LINE_NOT_FOUND = "line_not_found"

_KEYS = ("amount", "booking_date", "counterparty", "currency", "purpose", "sign", "value_date")
_AMOUNT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A date the print gives without a year, held in the form until grounding fixes
# the year from the statement period (ISO 8601's year-less form): --MM-DD.
_YEARLESS_RE = re.compile(r"^--(\d{2})-(\d{2})$")
_MODEL_FULL_DATE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$")
_MODEL_DAY_MONTH_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.?$")
# A statement period: two full dates joined by "bis" / "-" / "to" / "until"
# (normalized text: lower case, every dash a "-").
# Full dates count with a FOUR-digit year only: on a booking line "30.12. 02.01."
# would otherwise read as 30.12.(20)02.
_FULL_DATE = r"(?<![\d.])(?:\d{1,2}\.\s?\d{1,2}\.\s?\d{4}|\d{4}-\d{2}-\d{2})(?!\d)"
_FULL_DATE_RE = re.compile(_FULL_DATE)
_PERIOD_RE = re.compile(rf"({_FULL_DATE})\s*(?:bis(?:\s+zum)?|-|to|until)\s*({_FULL_DATE})")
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


def read_booking_date(raw: Any) -> str | None:
    """A booking or value date as the model gave it, AS PRINTED: ``yyyy-mm-dd``
    for a date with a year (ISO or ``dd.mm.yyyy``), ``--mm-dd`` for a day and
    month without one (``15.03.``) -- the year is then fixed at grounding from
    the statement period, never here. Anything else is None."""
    if isinstance(raw, date):
        return raw.isoformat()
    if not isinstance(raw, str):
        return None
    v = raw.strip()
    full = None
    if _ISO_DATE_RE.match(v):
        full = (int(v[:4]), int(v[5:7]), int(v[8:10]))
    elif m := _MODEL_FULL_DATE_RE.match(v):
        full = (int(m[3]), int(m[2]), int(m[1]))
    if full is not None:
        try:
            return date(*full).isoformat()
        except ValueError:
            return None
    m = _YEARLESS_RE.match(v) or _MODEL_DAY_MONTH_RE.match(v)
    if m is None:
        return None
    month, day = (int(m[1]), int(m[2])) if v.startswith("--") else (int(m[2]), int(m[1]))
    try:
        date(2000, month, day)              # a leap year: 29.02. is a real day
    except ValueError:
        return None
    return f"--{month:02d}-{day:02d}"


def _encode(fields: Mapping[str, str | None]) -> str:
    return json.dumps({k: v for k, v in sorted(fields.items()) if v},
                      ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def compose_booking(
    printed: Any,
    *,
    amount_hint: Any = None,
    currency: str | None = None,
    booking_date: date | str | None = None,
    value_date: date | str | None = None,
    counterparty: Any = None,
    purpose: Any = None,
    language: Any = None,
    problems: list[str] | None = None,
    notes: list[str] | None = None,
) -> tuple[str | None, Decimal | None]:
    """``(normalized_value, signed amount)`` of a ``buchung`` fact, or
    ``(None, None)`` when the print yields no certain signed amount — the
    reason is then appended to ``problems``. ``currency`` comes already
    cleaned by the caller; the dates are read by :func:`read_booking_date` (a
    year-less one stays year-less until :func:`ground_booking_parts`)."""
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
        "booking_date": read_booking_date(booking_date),
        "value_date": read_booking_date(value_date),
        "counterparty": _clean_text(counterparty),
        "purpose": _clean_text(purpose),
    }
    return _encode(fields), amount


# ---------------------------------------------------------------------------
# Grounding — the parts the text does not hold are dropped
# ---------------------------------------------------------------------------


def _full_dates(text: str) -> set[date]:
    """The dates the text prints in full, with a four-digit year."""
    return {d for m in _FULL_DATE_RE.finditer(normalize(text)) for d in dates_in(m.group())}


def statement_period(grounding: GroundingText) -> tuple[date, date] | None:
    """The period the statement covers: the printed period(s) (``01.03.2024
    bis 31.03.2024``, several -> from the first start to the last end); with
    none printed, the span of all full dates the text prints; None when it
    prints no full date. Only ever used to fix the year of a year-less date."""
    starts, ends = [], []
    for first, second in _PERIOD_RE.findall(normalize(grounding.text)):
        a, b = dates_in(first), dates_in(second)
        if len(a) == 1 and len(b) == 1 and min(a) <= min(b):
            starts.append(min(a))
            ends.append(min(b))
    if starts:
        return min(starts), max(ends)
    printed = _full_dates(grounding.text)
    return (min(printed), max(printed)) if printed else None


def resolve_year(day: int, month: int, period: tuple[date, date] | None) -> date | None:
    """The one date with this day and month inside the period, or None when the
    period holds it never or more than once (or there is no period)."""
    if period is None:
        return None
    start, end = period
    found = []
    for year in range(start.year, end.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if start <= candidate <= end:
            found.append(candidate)
    return found[0] if len(found) == 1 else None


def _line_spans(grounding: GroundingText, excerpt: Any) -> list[tuple[int, int]]:
    """Every smallest run of consecutive lines whose text holds the excerpt
    verbatim (blanks, punctuation, case ignored) -- the booking's own line(s).
    Empty when the excerpt is no verbatim run of the text (shortened with an
    ellipsis, paraphrased, missing)."""
    target = squish(excerpt)
    if not target or target not in grounding.squished:
        return []
    lines = grounding.squished_lines
    spans: list[tuple[int, int]] = []
    for first in range(len(lines)):
        acc = ""
        for last in range(first, len(lines)):
            acc += lines[last]
            if target in acc:
                spans.append((first, last))
                break
            # An occurrence that starts in line `first` ends within this length.
            if len(acc) >= len(lines[first]) + len(target):
                break
    # Keep the smallest: drop a run that contains another found run.
    return [s for s in spans
            if not any(o != s and s[0] <= o[0] and o[1] <= s[1] for o in spans)]


def amount_grounded(amount: Decimal, grounding: GroundingText, printed: Any = None) -> bool:
    """The text prints the amount's magnitude as a number, or the booking's
    ``printed`` value verbatim -- a column layout such as ``Ref 03      180,00 H``
    collapses to ``03 180,00``, which the number matcher reads as one
    blank-grouped number."""
    return grounding.holds_number(abs(amount)) or (isinstance(printed, str) and grounding.holds(printed))


def _ground_date(stored: str, line: GroundingText, period: tuple[date, date] | None) -> tuple[str | None, bool]:
    """``(the date this line prints for the stored one, year unresolved)``.

    A date printed in full in the line stands as printed. A day and month the
    line prints without a year take the year from the statement period -- only
    when the period holds that day and month exactly once; the model's year
    never decides (a ``30.12.`` carry-over on a January statement is not dated
    a year off). Not printed in the line at all: ``(None, False)``."""
    yearless = _YEARLESS_RE.match(stored)
    if yearless:
        full, month, day = None, int(yearless[1]), int(yearless[2])
    else:
        full = date.fromisoformat(stored)
        month, day = full.month, full.day
    in_line = _full_dates(line.text)
    if full is not None and full in in_line:
        return stored, False
    printed_full = {d for d in in_line if (d.month, d.day) == (month, day)}
    if full is None and len(printed_full) == 1:
        return min(printed_full).isoformat(), False
    if (day, month) not in line.day_months:
        return None, False
    resolved = resolve_year(day, month, period)
    return (resolved.isoformat(), False) if resolved else (None, True)


_COMPUTE = object()


def ground_booking_parts(
    normalized: str,
    grounding: GroundingText,
    printed: Any = None,
    excerpt: Any = None,
    *,
    period: Any = _COMPUTE,
) -> tuple[str | None, list[str]]:
    """``(normalized form with only what the booking's OWN line holds, dropped
    part labels)``.

    ``grounding`` is the whole text the model read. A statement lists many
    bookings, so a part found ANYWHERE in it may belong to another booking: the
    amount, the dates, the counterparty and the purpose must stand in the
    booking's own line(s) -- the lines the verbatim ``excerpt`` covers (see
    :func:`_line_spans`; of several such runs the one holding the amount and
    most parts). An amount not in that line takes the whole form with it (a
    booking without its amount links nothing). When the excerpt is no verbatim
    run of the text the line is unknown: the amount is grounded against the
    whole text and every other part goes (:data:`PART_LINE_NOT_FOUND`).

    A year-less date (``--mm-dd``, as the model answered a ``15.03.``) gets
    its year from ``period`` (default: :func:`statement_period` of the text)
    or is dropped; after grounding the form holds full dates only. A form that
    is not this convention is returned unchanged."""
    parsed = _decode(normalized, yearless=True)
    if parsed is None:
        return normalized, []
    amount = Decimal(parsed["amount"])
    spans = _line_spans(grounding, excerpt)
    if not spans:
        if not amount_grounded(amount, grounding, printed):
            return None, [PART_AMOUNT_UNGROUNDED]
        extra = [k for k in ("booking_date", "value_date", "counterparty", "purpose") if k in parsed]
        if not extra:
            return normalized, []
        for key in extra:
            del parsed[key]
        return _encode(parsed), [PART_LINE_NOT_FOUND]
    if period is _COMPUTE:
        period = statement_period(grounding)
    best: tuple[int, str | None, list[str]] | None = None
    for first, last in spans:
        line = GroundingText("\n".join(grounding.lines[first:last + 1]))
        if not amount_grounded(amount, line, printed):
            continue
        out, dropped = dict(parsed), []
        for key, label, unresolved in (
                ("booking_date", PART_BOOKING_DATE_UNGROUNDED, PART_BOOKING_DATE_YEAR_UNRESOLVED),
                ("value_date", PART_VALUE_DATE_UNGROUNDED, PART_VALUE_DATE_YEAR_UNRESOLVED)):
            if key in out:
                fixed, year_open = _ground_date(out[key], line, period)
                if fixed is None:
                    del out[key]
                    dropped.append(unresolved if year_open else label)
                else:
                    out[key] = fixed
        if "counterparty" in out and not line.holds(out["counterparty"]):
            del out["counterparty"]
            dropped.append(PART_COUNTERPARTY_UNGROUNDED)
        if "purpose" in out and not line.holds_excerpt(out["purpose"]):
            del out["purpose"]
            dropped.append(PART_PURPOSE_UNGROUNDED)
        if best is None or len(dropped) < best[0]:
            encoded = _encode(out)
            best = (len(dropped), normalized if encoded == normalized else encoded, dropped)
    if best is None:
        return None, [PART_AMOUNT_UNGROUNDED]
    return best[1], best[2]


# ---------------------------------------------------------------------------
# Read end
# ---------------------------------------------------------------------------


def _decode(normalized: Any, *, yearless: bool = False) -> dict[str, str] | None:
    """Strict inverse of the encoding; anything off returns None. ``yearless``
    (grounding only) also accepts a ``--mm-dd`` date the write end left open;
    a stored form never holds one."""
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
            if yearless and _YEARLESS_RE.match(raw[key]):
                continue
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
