"""Meter data carried by Schicht-A document facts — one convention, both ends.

The fact table has no column that ties a meter reading to its meter and its
date, and the extraction prompt used to leave the label to the model, so the
same datum arrived as ``zaehlerstand_neu``, ``zaehlerstand_ende``,
``ablesung_beginn`` … This module fixes the convention WITHOUT a schema change:

  * kind ``zaehlernummer`` (category ``identifier``): ``value`` is the meter
    number as printed, ``normalized_value`` the whitespace-collapsed number.
  * kind ``zaehlerstand`` (category ``universal``): ``value`` is the reading as
    printed; ``normalized_value`` is the linkable form built by
    :func:`compose_reading`::

        meter=<number>;reading=<decimal>;unit=<unit>;date=<yyyy-mm-dd>;role=<start|end|unknown>;medium=<medium>

    ``reading`` and ``role`` are always present; every other field only when
    the document states it. One fact per reading, so several meters and several
    readings per document are just several rows.

The write end (:func:`compose_reading`) is called by the extractor's payload
mapping; the read end (:func:`parse_meter_facts`) turns the facts of ONE
document into typed records. Both are pure: no database, no model call.

🛑 Read rule: :func:`parse_meter_facts` takes facts the CALLER already fetched
with ``DocumentFactRetrieval.facts_for_document(document_id, asker_id=…)``. It
never queries, so it cannot widen what the asker may see; a fact the asker
cannot read is simply not in the input. Do not add a query without the asker.

Nothing is guessed: a value that does not parse, an unknown field — the reading
is left without a normalized form on the write end and skipped on the read end.
A number whose single separator could be a decimal or a thousands mark
(``12.345``) is read by the conventions of the DOCUMENT's language, which the
model states (``document_language``): German ``.`` groups and ``,`` is the
decimal sign, English the reverse. For any other or no language it is read
only when the model's numeric ``reading`` equals one of the two readings of
it. Where the language rule and that number contradict each other, there is no
normalized form either (:data:`READ_CONTRADICTION`).
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

METER_NUMBER_KIND = "zaehlernummer"
METER_READING_KIND = "zaehlerstand"

ROLE_START = "start"
ROLE_END = "end"
ROLE_UNKNOWN = "unknown"

# What a model may answer for the role, folded to the stored token. Anything
# else is ROLE_UNKNOWN — the reading is still kept, only its role is not known.
_ROLE_ALIASES: dict[str, str] = {
    "start": ROLE_START, "anfang": ROLE_START, "anfangsstand": ROLE_START,
    "alt": ROLE_START, "beginn": ROLE_START,
    "end": ROLE_END, "ende": ROLE_END, "endstand": ROLE_END, "neu": ROLE_END,
}

# Stored medium tokens (German, like the kinds) and the spellings folded to them.
_MEDIUM_ALIASES: dict[str, str] = {
    "strom": "strom", "electricity": "strom",
    "gas": "gas", "erdgas": "gas",
    "wasser": "wasser", "water": "wasser",
    "waerme": "waerme", "wärme": "waerme", "fernwaerme": "waerme",
    "fernwärme": "waerme", "heat": "waerme",
}
MEDIA: frozenset[str] = frozenset(_MEDIUM_ALIASES.values())

# Text behind a number that WAS read, but is no unit (a note, not a reason:
# the value stands). Counted to see what the model sends along with a reading.
NOTE_TRAILING_TEXT = "trailing_text"      # "4567 laut Ablesung"
NOTE_TRAILING_DIGITS = "trailing_digits"  # "4567 am 31.12.2024", "2024-12-31"
# `meter` held only a unit ("m3"): no meter, and the unit if none was given.
NOTE_METER_IS_UNIT = "meter_is_unit"
_UNIT_TOKENS = frozenset({"m3", "kwh", "mwh", "wh", "l", "liter", "cbm", "gj"})

# How a printed reading could be read (third element of :func:`read_printed`).
READ_OK = "ok"
# No number could be taken from the value -- one reason per branch, content-free:
READ_MALFORMED_NOT_TEXT = "malformed_not_text"    # the value is not a string
READ_MALFORMED_NO_DIGIT = "malformed_no_digit"    # not a single digit in it
READ_MALFORMED_SIGN = "malformed_sign"            # a sign in front of the only number
READ_MALFORMED_DATE = "malformed_date_like"       # the number is shaped like d.m.yyyy
READ_MALFORMED_GROUPING = "malformed_grouping"    # separators no number convention allows
MALFORMED_REASONS = (READ_MALFORMED_NOT_TEXT, READ_MALFORMED_NO_DIGIT, READ_MALFORMED_SIGN,
                     READ_MALFORMED_DATE, READ_MALFORMED_GROUPING)
READ_SPLIT_NUMBER = "split_number"    # a blank inside the number ("12 345,6"): which part is it?
READ_SEVERAL_NUMBERS = "several_numbers"  # a label in front and more than one number behind it
READ_AMBIGUOUS = "ambiguous"          # decimal or thousands, and nothing decides
READ_CONTRADICTION = "contradiction"  # the language rule and the model's number disagree

# Languages whose number convention is fixed here. Everything else (and no
# language) falls back to the strict rule — a wrong convention is worse than
# no normalized form.
_COMMA_DECIMAL_LANGUAGES = frozenset({"de"})   # 12.345,6 — incl. de-AT / de-CH documents
_DOT_DECIMAL_LANGUAGES = frozenset({"en"})     # 12,345.6
_LANGUAGE_RE = re.compile(r"^([a-z]{2,3})(?:[-_][a-z0-9]{2,8})*$")

_FIELD_ORDER = ("meter", "reading", "unit", "date", "role", "medium")
# No length rule for a meter id or a unit: the extractor keeps one only when the
# document text holds it (services/fact_grounding.py), whatever its length.

_LEADING_NUMBER_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)*)\s*(.*)$", re.DOTALL)
# A label in front of the number ("Stand: 4567", "Zählerstand neu 12.345,6"):
# no digit and no sign in it. Taken only when the value holds ONE number.
_LABELLED_NUMBER_RE = re.compile(r"^([^\d]*?)(\d+(?:[.,]\d+)*)\s*(.*)$", re.DOTALL)
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)*")
_SIGNS = ("-", "+", "\u2212", "\u2013")
# "12 345,6": a blank as the thousands mark -- 1-3 digits, a blank, exactly 3 digits.
_BLANK_GROUP_HEAD_RE = re.compile(r"^\d{1,3}$")
_BLANK_GROUP_TAIL_RE = re.compile(r"^\d{3}(?!\d)")
_DATE_LIKE_RE = re.compile(r"^(?:0?[1-9]|[12]\d|3[01])\.(?:0?[1-9]|1[0-2])\.(?:\d{2}|\d{4})$")
_PLAIN_DECIMAL_RE = re.compile(r"^\d+(?:\.\d+)?$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_GROUPED_RE = re.compile(r"^\d{1,3}(?:[.,]\d{3})+$")
_UNIT_RE = re.compile(r"^[^\W\d_][^\s;=]*$")


@dataclass(frozen=True)
class Meter:
    """One meter a document names — by a ``zaehlernummer`` fact, a reading, or both."""
    meter_id: str
    medium: str | None = None        # only when its readings agree on one
    printed: str | None = None       # the number as printed (zaehlernummer fact)
    fact_id: int | None = None       # the zaehlernummer fact, if there is one


@dataclass(frozen=True)
class MeterReading:
    """One reading. ``meter_id`` is None when the document did not tie it to a meter."""
    value: Decimal
    printed: str
    role: str = ROLE_UNKNOWN
    meter_id: str | None = None
    unit: str | None = None
    reading_date: date | None = None
    medium: str | None = None
    fact_id: int | None = None


@dataclass
class MeterFacts:
    """The meter data of one document. ``skipped`` counts meter-kind facts that
    could not be read under the convention (older or malformed facts)."""
    meters: list[Meter] = field(default_factory=list)
    readings: list[MeterReading] = field(default_factory=list)
    skipped: int = 0


# ---------------------------------------------------------------------------
# Field cleaning
# ---------------------------------------------------------------------------


def clean_meter_id(raw: Any) -> str | None:
    """Whitespace-collapsed meter number, or None. A number containing the
    format's own separators is refused rather than escaped."""
    if not isinstance(raw, str):
        return None
    collapsed = re.sub(r"\s+", "", raw)
    if not collapsed or re.search(r"[;=]", collapsed):
        return None
    return collapsed


def _clean_unit(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    unit = raw.strip()
    if not unit or not _UNIT_RE.match(unit):
        return None
    return unit


def _clean_role(raw: Any) -> str:
    if not isinstance(raw, str):
        return ROLE_UNKNOWN
    return _ROLE_ALIASES.get(raw.strip().lower(), ROLE_UNKNOWN)


def _clean_medium(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    return _MEDIUM_ALIASES.get(raw.strip().lower())


def clean_language(raw: Any) -> str | None:
    """Primary subtag of a stated language (``de``, ``de-AT`` -> ``de``), or None."""
    if not isinstance(raw, str):
        return None
    m = _LANGUAGE_RE.match(raw.strip().lower())
    return m.group(1) if m else None


def _hint_decimal(hint: Any) -> Decimal | None:
    """A model-supplied number, read plainly (no separator interpretation)."""
    if isinstance(hint, bool) or hint is None:
        return None
    if isinstance(hint, (int, float)):
        hint = str(hint)
    if not isinstance(hint, str):
        return None
    try:
        value = Decimal(hint.strip())
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() and value >= 0 else None


def _candidates(token: str) -> list[Decimal]:
    """Every value a printed number can mean. One entry = unambiguous, two =
    the separator could be a decimal point or a thousands mark, none = malformed."""
    dots, commas = token.count("."), token.count(",")
    if not dots and not commas:
        return [Decimal(token)]
    if dots and commas:
        # The LAST separator is the decimal mark; the other one must group by 3.
        decimal_mark = "." if token.rfind(".") > token.rfind(",") else ","
        integer_part, _, fraction = token.rpartition(decimal_mark)
        if decimal_mark in integer_part or not _GROUPED_RE.match(integer_part):
            return []
        return [Decimal(re.sub(r"[.,]", "", integer_part) + "." + fraction)]
    separator = "." if dots else ","
    if token.count(separator) > 1:
        # Several identical separators can only be thousands marks.
        return [Decimal(token.replace(separator, ""))] if _GROUPED_RE.match(token) else []
    as_decimal = Decimal(token.replace(separator, "."))
    if _GROUPED_RE.match(token):
        # "12.345" / "1,234": decimal or thousands — the print alone cannot tell.
        return [as_decimal, Decimal(token.replace(separator, ""))]
    return [as_decimal]


def read_printed(
    printed: Any, hint: Any = None, language: Any = None,
) -> tuple[Decimal | None, str | None, str]:
    """``(value, unit printed behind it, how it was read)`` for a reading as printed.

    The value starts with the number, or with a label ("Stand: 4567") followed
    by the ONLY number in it -- with a label and several numbers ("Stand 2024:
    12.345") nothing says which one is the reading. A blank inside the number
    ("12 345,6") is refused, not read as its first part. A sign in front makes
    it no reading. An unambiguous print is read as it stands, whatever the
    language. An ambiguous separator is decided by the
    document language where its convention is fixed here; a numeric ``hint``
    that says otherwise makes it a contradiction, not a choice between the
    two. Without such a language the ``hint`` decides, and only when it equals
    one of the two readings.
    """
    value, unit, status, _rest = _read(printed, hint, language)
    return value, unit, status


def _read(
    printed: Any, hint: Any, language: Any,
) -> tuple[Decimal | None, str | None, str, str]:
    """:func:`read_printed` plus the text behind the number (for the notes)."""
    if not isinstance(printed, str):
        return None, None, READ_MALFORMED_NOT_TEXT, ""
    m = _LEADING_NUMBER_RE.match(printed)
    # Matches whenever the value holds a digit at all (the label has none).
    labelled = None if m else _LABELLED_NUMBER_RE.match(printed)
    if m:
        token, rest = m.group(1), m.group(2)
    elif not labelled:
        return None, None, READ_MALFORMED_NO_DIGIT, ""
    elif labelled.group(1).rstrip().endswith(_SIGNS):
        return None, None, READ_MALFORMED_SIGN, ""
    else:
        token, rest = labelled.group(2), labelled.group(3)
    if _BLANK_GROUP_HEAD_RE.match(token) and _BLANK_GROUP_TAIL_RE.match(rest):
        return None, None, READ_SPLIT_NUMBER, ""
    if labelled and len(_NUMBER_TOKEN_RE.findall(printed)) > 1:
        return None, None, READ_SEVERAL_NUMBERS, ""
    candidates = _candidates(token)
    if not candidates:
        reason = READ_MALFORMED_DATE if _DATE_LIKE_RE.match(token) else READ_MALFORMED_GROUPING
        return None, None, reason, ""
    unit = _clean_unit(rest)
    value, status = _decide(token, candidates, hint, language)
    return value, unit, status, rest


def _decide(
    token: str, candidates: list[Decimal], hint: Any, language: Any,
) -> tuple[Decimal | None, str]:
    if len(candidates) == 1:
        return candidates[0], READ_OK
    as_decimal, as_thousands = candidates
    dot = "." in token
    lang = clean_language(language)
    hinted = _hint_decimal(hint)
    if lang in _COMMA_DECIMAL_LANGUAGES:
        by_language = as_thousands if dot else as_decimal
    elif lang in _DOT_DECIMAL_LANGUAGES:
        by_language = as_decimal if dot else as_thousands
    else:
        if hinted is None or hinted not in candidates:
            return None, READ_AMBIGUOUS
        return hinted, READ_OK
    if hinted is not None and hinted != by_language:
        return None, READ_CONTRADICTION
    return by_language, READ_OK


def _meter_as_unit(raw: Any) -> str | None:
    """The unit, when the model put ONLY a unit token into `meter` (case,
    blanks and a superscript three ignored); else None. A real id that merely
    starts like a unit ("M3-4471") is not one."""
    if not isinstance(raw, str):
        return None
    collapsed = re.sub(r"\s+", "", raw)
    return collapsed if collapsed.lower().replace("\u00b3", "3") in _UNIT_TOKENS else None


def _notes(rest: str, unit: str | None) -> list[str]:
    """What stands behind a READ number when it is not the unit."""
    if not rest.strip() or unit is not None:
        return []
    return [NOTE_TRAILING_DIGITS if any(c.isdigit() for c in rest) else NOTE_TRAILING_TEXT]


def parse_printed_reading(
    printed: Any, hint: Any = None, language: Any = None,
) -> tuple[Decimal, str | None] | None:
    """``(value, unit)`` of :func:`read_printed`, or None when it yields no value."""
    value, unit, _status = read_printed(printed, hint, language)
    return None if value is None else (value, unit)


# ---------------------------------------------------------------------------
# Write end — called by the extractor's payload mapping
# ---------------------------------------------------------------------------


def compose_reading(
    printed: Any,
    *,
    meter: Any = None,
    unit: Any = None,
    reading_date: date | None = None,
    role: Any = None,
    medium: Any = None,
    hint: Any = None,
    language: Any = None,
    problems: list[str] | None = None,
    notes: list[str] | None = None,
) -> str | None:
    """The ``normalized_value`` of a ``zaehlerstand`` fact, or None when the
    printed value yields no certain number — the reason (a ``READ_*`` value) is
    then appended to ``problems`` so the caller can count it. A number that was
    read with text behind it that is no unit appends a ``NOTE_*`` to ``notes``
    (the value stands); so does a ``meter`` that is only a unit token, which
    then counts as no meter and as the unit when no other unit is known. Unusable optional fields are dropped, never repaired."""
    value, printed_unit, status, rest = _read(printed, hint, language)
    meter_unit = _meter_as_unit(meter)
    if meter_unit is not None:
        meter = None
        if notes is not None:
            notes.append(NOTE_METER_IS_UNIT)
    if value is None:
        if problems is not None:
            problems.append(status)
        return None
    if notes is not None:
        notes.extend(_notes(rest, printed_unit))
    fields: dict[str, str | None] = {
        "meter": clean_meter_id(meter),
        "reading": format(value, "f"),
        "unit": _clean_unit(unit) or printed_unit or _clean_unit(meter_unit),
        "date": reading_date.isoformat() if isinstance(reading_date, date) else None,
        "role": _clean_role(role),
        "medium": _clean_medium(medium),
    }
    return ";".join(f"{k}={fields[k]}" for k in _FIELD_ORDER if fields[k])


# ---------------------------------------------------------------------------
# Read end
# ---------------------------------------------------------------------------


def parse_normalized_reading(normalized: Any) -> dict[str, Any] | None:
    """Strict inverse of :func:`compose_reading`; anything off returns None."""
    if not isinstance(normalized, str) or not normalized:
        return None
    raw: dict[str, str] = {}
    for part in normalized.split(";"):
        key, sep, val = part.partition("=")
        if not sep or key not in _FIELD_ORDER or key in raw or not val:
            return None
        raw[key] = val
    if "reading" not in raw or not _PLAIN_DECIMAL_RE.match(raw["reading"]):
        return None
    if raw.get("role") not in (ROLE_START, ROLE_END, ROLE_UNKNOWN):
        return None
    out: dict[str, Any] = {"value": Decimal(raw["reading"]), "role": raw["role"]}
    if "meter" in raw:
        if clean_meter_id(raw["meter"]) != raw["meter"]:
            return None
        out["meter_id"] = raw["meter"]
    if "unit" in raw:
        if _clean_unit(raw["unit"]) != raw["unit"]:
            return None
        out["unit"] = raw["unit"]
    if "date" in raw:
        if not _ISO_DATE_RE.match(raw["date"]):
            return None
        try:
            out["reading_date"] = date.fromisoformat(raw["date"])
        except ValueError:
            return None
    if "medium" in raw:
        if raw["medium"] not in MEDIA:
            return None
        out["medium"] = raw["medium"]
    return out


# Which media a unit can measure: a reading's unit contradicts a meter whose
# medium is known when that medium is not among them. Unknown units contradict
# nothing.
_UNIT_MEDIA: dict[str, frozenset[str]] = {
    "m3": frozenset({"wasser", "gas"}), "cbm": frozenset({"wasser", "gas"}),
    "l": frozenset({"wasser"}), "liter": frozenset({"wasser"}),
    "kwh": frozenset({"strom", "gas", "waerme"}), "mwh": frozenset({"strom", "gas", "waerme"}),
    "wh": frozenset({"strom"}), "gj": frozenset({"waerme"}),
}


# Label drift: a model sometimes answers `zaehlerstand_neu`, `zaehlernummer_alt`
# although the prompt (de and en alike) names only the two fixed kinds. Folded
# back, anchored, from a CLOSED suffix list -- `zaehlerstandsdifferenz`,
# `zaehlernummer_xyz`, `verbrauch` are other things and stay as they are. The
# suffix gives the role only where it is unambiguous: on a meter exchange
# `zaehlerstand_alt` is usually the OLD meter's final reading, an END, so
# alt/neu/vorjahr/aktuell decide no role.
FOLD_START = "start"
FOLD_END = "end"
FOLD_NO_ROLE = "no_role"
FOLD_COMPOUND = "compound"
_FOLD_SUFFIXES: dict[str, str] = {
    "start": FOLD_START, "anfang": FOLD_START, "anfangsstand": FOLD_START,
    "ende": FOLD_END, "end": FOLD_END, "endstand": FOLD_END,
    "alt": FOLD_NO_ROLE, "neu": FOLD_NO_ROLE, "vorjahr": FOLD_NO_ROLE, "aktuell": FOLD_NO_ROLE,
}
_FOLD_RE = re.compile(r"^(zaehlernummer|zaehlerstand)_(" + "|".join(_FOLD_SUFFIXES) + r")$")
# Compound drift (`zaehlerstand_alt_ende`, also `zaehlerstand_ende_alt`): one
# era part (alt/neu/vorjahr/aktuell) and one boundary part (start/ende ...),
# in either order. The boundary decides the role (unambiguous); the era is only
# counted (class `compound`). Two eras (`zaehlerstand_alt_neu`), two boundaries
# or anything else outside the closed lists stays as it is.
_FOLD_ERAS = "|".join(k for k, c in _FOLD_SUFFIXES.items() if c == FOLD_NO_ROLE)
_FOLD_BOUNDS = "|".join(k for k, c in _FOLD_SUFFIXES.items() if c != FOLD_NO_ROLE)
_FOLD_COMPOUND_RE = re.compile(
    rf"^(zaehlernummer|zaehlerstand)_(?:(?:{_FOLD_ERAS})_({_FOLD_BOUNDS})|({_FOLD_BOUNDS})_(?:{_FOLD_ERAS}))$")
_ROLE_OF_CLASS = {FOLD_START: ROLE_START, FOLD_END: ROLE_END}


# Kinds that are a quantity, never money: the two fixed meter kinds and any
# consumption label (the prompt's `verbrauch_strom`, drift such as
# `gesamtverbrauch_kwh` / `stromverbrauch`, English `consumption` / `usage`)
# unless the label also names money (`verbrauchskosten`, `consumption_charge`).
# The model sometimes attaches {"currency": "EUR"} to a consumption, and EUR is
# a valid code -- kWh would be stored as euros (#1812). The extractor adds a
# second guard on the printed value (a value naming a currency is money).
_CONSUMPTION_WORD_RE = re.compile(r"verbrauch|consumption|usage")
_MONEY_WORD_RE = re.compile(
    r"kosten|betrag|preis|gebuehr|gebühr|abschlag|zahlung|rechnung|guthaben|erstattung"
    r"|cost|charge|price|fee|payment|refund")


def is_quantity_kind(kind: str) -> bool:
    """True for a kind whose value is a quantity and never a money amount."""
    if kind in (METER_NUMBER_KIND, METER_READING_KIND):
        return True
    return _CONSUMPTION_WORD_RE.search(kind) is not None and _MONEY_WORD_RE.search(kind) is None


def fold_meter_kind(kind: str) -> tuple[str, str | None, str | None]:
    """``(kind, role from the suffix or None, suffix class or None)``: a
    variant of a fixed meter kind folded to it; anything else unchanged. A
    compound variant reports the class ``compound`` with the role of its
    boundary part."""
    match = _FOLD_RE.match(kind)
    if match is not None:
        base, suffix = match.groups()
        suffix_class = _FOLD_SUFFIXES[suffix]
        role = _ROLE_OF_CLASS.get(suffix_class)
    else:
        match = _FOLD_COMPOUND_RE.match(kind)
        if match is None:
            return kind, None, None
        base, bound_first, bound_last = match.groups()
        role = _ROLE_OF_CLASS[_FOLD_SUFFIXES[bound_first or bound_last]]
        suffix_class = FOLD_COMPOUND
    folded = METER_NUMBER_KIND if base == "zaehlernummer" else METER_READING_KIND
    return folded, role, suffix_class


def assign_sole_meter(facts: list[Any]) -> int:
    """Give readings WITHOUT a meter the document's only meter; how many.

    Only when the document names exactly ONE distinct meter -- over its
    ``zaehlernummer`` facts and every meter a reading names -- and the reading's
    medium and unit do not contradict that meter's medium (known when the
    readings that name the meter agree on one). With no meter or with two
    nothing is assigned: a guess between meters is worse than no meter.
    Facts are duck-typed (``kind``, ``value``, ``normalized_value``); the
    ``normalized_value`` of an assigned reading is rewritten in place. The
    facts were admitted by grounding, so the meter occurs in the text."""
    meters: dict[str, str] = {}
    readings: list[tuple[Any, dict[str, Any]]] = []
    for f in facts:
        kind = getattr(f, "kind", None)
        if kind == METER_NUMBER_KIND:
            meter_id = clean_meter_id(getattr(f, "normalized_value", None)) or clean_meter_id(
                getattr(f, "value", None))
            if meter_id:
                meters.setdefault(meter_id.casefold(), meter_id)
        elif kind == METER_READING_KIND:
            parsed = parse_normalized_reading(getattr(f, "normalized_value", None))
            if parsed is not None:
                readings.append((f, parsed))
                if parsed.get("meter_id"):
                    meters.setdefault(parsed["meter_id"].casefold(), parsed["meter_id"])
    if len(meters) != 1:
        return 0
    key, meter_id = next(iter(meters.items()))
    media = {p["medium"] for _f, p in readings
             if (p.get("meter_id") or "").casefold() == key and p.get("medium")}
    known = next(iter(media)) if len(media) == 1 else None
    assigned = 0
    for f, parsed in readings:
        if parsed.get("meter_id"):
            continue
        if known is not None:
            if parsed.get("medium") and parsed["medium"] != known:
                continue
            unit_media = _UNIT_MEDIA.get(str(parsed.get("unit") or "").casefold())
            if unit_media is not None and known not in unit_media:
                continue
        f.normalized_value = f"meter={meter_id};{f.normalized_value}"
        assigned += 1
    return assigned


def parse_meter_facts(facts: Iterable[Mapping[str, Any]]) -> MeterFacts:
    """Typed meter records from the facts of ONE document.

    ``facts`` are the dicts returned by
    ``DocumentFactRetrieval.facts_for_document(document_id, asker_id=…)`` — see
    the read rule in the module docstring. Facts of other kinds are ignored;
    a meter-kind fact that does not follow the convention is counted in
    ``skipped``. Raises ``ValueError`` when the facts span several documents:
    a reading must never be attached to another document's meter.
    """
    rows = [f for f in facts if isinstance(f, Mapping)]
    document_ids = {f.get("document_id") for f in rows if f.get("document_id") is not None}
    if len(document_ids) > 1:
        raise ValueError("parse_meter_facts takes the facts of one document")

    result = MeterFacts()
    numbered: dict[str, Meter] = {}          # casefolded id -> meter with a number fact
    for f in rows:
        if f.get("kind") != METER_NUMBER_KIND:
            continue
        meter_id = clean_meter_id(f.get("normalized_value")) or clean_meter_id(f.get("value"))
        if meter_id is None:
            result.skipped += 1
            continue
        numbered.setdefault(meter_id.casefold(), Meter(
            meter_id=meter_id,
            printed=f.get("value") if isinstance(f.get("value"), str) else None,
            fact_id=f.get("id"),
        ))

    for f in rows:
        if f.get("kind") != METER_READING_KIND:
            continue
        parsed = parse_normalized_reading(f.get("normalized_value"))
        printed = f.get("value")
        if parsed is None or not isinstance(printed, str):
            result.skipped += 1
            continue
        meter_id = parsed.get("meter_id")
        if meter_id is not None and meter_id.casefold() in numbered:
            meter_id = numbered[meter_id.casefold()].meter_id   # one spelling per meter
        result.readings.append(MeterReading(
            value=parsed["value"],
            printed=printed,
            role=parsed["role"],
            meter_id=meter_id,
            unit=parsed.get("unit"),
            reading_date=parsed.get("reading_date"),
            medium=parsed.get("medium"),
            fact_id=f.get("id"),
        ))

    # Meters: every numbered one, plus those only a reading names. A meter's
    # medium is taken from its readings only when they agree.
    meters: dict[str, Meter] = dict(numbered)
    media: dict[str, set[str]] = {}
    for r in result.readings:
        if r.meter_id is None:
            continue
        key = r.meter_id.casefold()
        meters.setdefault(key, Meter(meter_id=r.meter_id))
        if r.medium:
            media.setdefault(key, set()).add(r.medium)
    for key, meter in meters.items():
        stated = media.get(key, set())
        result.meters.append(Meter(
            meter_id=meter.meter_id,
            medium=next(iter(stated)) if len(stated) == 1 else None,
            printed=meter.printed,
            fact_id=meter.fact_id,
        ))
    return result
