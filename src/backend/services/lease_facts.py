"""Lease data carried by Schicht-A document facts — one convention, both ends.

Like the meter facts (``services/meter_facts.py``), a lease has no columns of
its own: nine FIXED kinds carry it, and the data the kind needs beyond the
printed value is folded into ``normalized_value`` as ``key=value`` parts joined
by ``;`` in a fixed order per kind:

  ======================================  =================================================
  kind                                    ``normalized_value`` parts (each only when known)
  ======================================  =================================================
  ``mietvertrag_partei``                  ``role=vermieter|mieter``
  ``mietobjekt``                          ``unit_label=<as printed>;floor=<as printed>``
  ``wohnflaeche``                         ``area_sqm=<decimal>;scope=wohnung|nutzflaeche|gesamt``
  ``mietbeginn`` / ``mietende``           ``date=<yyyy-mm-dd>``
  ``personenzahl``                        ``persons=<integer>``
  ``vorauszahlung``                       ``amount=<decimal>;art=betriebskosten|heizkosten|gesamt|pauschale;valid_from=<yyyy-mm-dd>``
  ``umlage_betriebskosten``               ``scope=betrkv_alle|liste|pauschale;items=<n,n,...>``
  ``heizkosten_verbrauchsanteil``         ``percent=<decimal>;part=heizung|warmwasser``
  ======================================  =================================================

A fact with no known part has no normalized form. The value stays the text as
printed. Several parties, prepayments … per document are several rows; no count
is capped. The normalized form is no identity (every tenant is ``role=mieter``):
whoever deduplicates lease facts keys on :func:`identity_text`.

🛑 Lease kinds are not a lease. With the flag on they also appear on documents
that are none — a utility statement (Nebenkostenabrechnung) prints the
prepayment, the area and the persons, and a drifted label (``vermieter``) is
folded whatever the document is. "Has lease kinds" never means "is a lease".
So the read end decides it: :func:`parse_lease_facts` yields records only for
a document whose facts carry a lease's own anchor -- a ``mietbeginn``, a
``mietobjekt`` or a party (any role, or none: an amendment may name only the
tenant) -- the same rule the rental plugin's draft applies, and counts the
lease-kind facts of any other document in ``LeaseFacts.not_a_lease``. A
prepayment, area, persons or cost list alone is what a utility statement
prints too; it never makes a lease.

A lease (Pacht) of commercial premises -- a Gaststaette -- is a lease here too:
``paechter`` / ``verpaechter`` are the roles ``mieter`` / ``vermieter``, and the
Pacht labels fold to the lease kinds.

The write end (:func:`compose_lease_fact`, :func:`fold_lease_kind`,
:func:`ground_lease_parts`) is called by the extractor's payload mapping and
only while ``SCHICHT_A_LEASE_FACTS_ENABLED`` is on; the read end
(:func:`parse_lease_facts`) turns the facts of ONE document into typed records.
All of it is pure: no database, no model call.

🛑 Read rule: :func:`parse_lease_facts` takes facts the CALLER already fetched
with ``DocumentFactRetrieval.facts_for_document(document_id, asker_id=…)``. It
never queries, so it cannot widen what the asker may see; a fact the asker
cannot read is simply not in the input. Do not add a query without the asker.

Nothing is guessed. A number is read only when the printed value holds ONE
number, or when the model's own number equals the reading of exactly one of
them; an ambiguous separator (``1.250``) is read by the document language, as
for meters. A date the model states must agree with the date printed in the
value. A token outside the closed lists (role, scope, art, part) is dropped, an
item list with one unreadable entry is dropped whole (a partial list would read
as the complete one). What cannot be read is left out of the normalized form and
its content-free reason is reported to the caller, which counts it.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from services.fact_grounding import dates_in
from services.meter_facts import read_printed

LEASE_PARTY_KIND = "mietvertrag_partei"
LEASE_OBJECT_KIND = "mietobjekt"
LEASE_AREA_KIND = "wohnflaeche"
LEASE_START_KIND = "mietbeginn"
LEASE_END_KIND = "mietende"
LEASE_PERSONS_KIND = "personenzahl"
LEASE_PREPAYMENT_KIND = "vorauszahlung"
LEASE_ALLOCATION_KIND = "umlage_betriebskosten"
LEASE_HEATING_SHARE_KIND = "heizkosten_verbrauchsanteil"

LEASE_KINDS: frozenset[str] = frozenset({
    LEASE_PARTY_KIND, LEASE_OBJECT_KIND, LEASE_AREA_KIND, LEASE_START_KIND, LEASE_END_KIND,
    LEASE_PERSONS_KIND, LEASE_PREPAYMENT_KIND, LEASE_ALLOCATION_KIND, LEASE_HEATING_SHARE_KIND,
})
# Kinds whose value is a quantity: a money amount the model put on one is dropped.
LEASE_QUANTITY_KINDS: frozenset[str] = frozenset({
    LEASE_AREA_KIND, LEASE_PERSONS_KIND, LEASE_HEATING_SHARE_KIND,
})
# The extra keys of a model entry the write end reads (the prompt names them).
LEASE_ENTRY_KEYS = ("role", "unit_label", "floor", "area_sqm", "scope", "date", "art",
                    "valid_from", "items", "part")

ROLES = ("vermieter", "mieter")
# Role words of a Pachtvertrag (and the feminine forms) read as the lease roles.
_ROLE_ALIASES = {"verpaechter": "vermieter", "verpaechterin": "vermieter", "vermieterin": "vermieter",
                 "paechter": "mieter", "paechterin": "mieter", "mieterin": "mieter"}
AREA_SCOPES = ("wohnung", "nutzflaeche", "gesamt")
PREPAYMENT_ARTS = ("betriebskosten", "heizkosten", "gesamt", "pauschale")
ALLOCATION_SCOPES = ("betrkv_alle", "liste", "pauschale")
HEATING_PARTS = ("heizung", "warmwasser")
# § 2 BetrKV numbers its cost types 1 to 17; anything else is no item of it.
BETRKV_FIRST, BETRKV_LAST = 1, 17

# Why a part is missing from the normalized form (content-free, counted by the caller).
UNREAD_NUMBER = "no_number"              # no single number, or none the model's number picks
UNREAD_NOT_A_COUNT = "not_a_count"       # persons: not a whole number above zero
UNREAD_NOT_AN_AREA = "not_an_area"       # area: zero
UNREAD_NOT_A_PERCENT = "not_a_percent"   # above 100
UNREAD_DATE = "no_date"                  # no date in the value and none stated
UNREAD_DATE_CONTRADICTION = "date_contradiction"  # the stated date is not the printed one
UNREAD_TOKEN = "unknown_token"           # role/scope/art/part outside the closed list
UNREAD_ITEMS = "items_unreadable"        # an item that is no § 2 BetrKV number
UNREAD_TEXT = "text_refused"             # unit_label/floor holding the format's separators

# Why admission dropped a part (the text does not hold it).
PART_TEXT_UNGROUNDED = "lease_text_ungrounded"   # unit_label / floor
PART_DATE_UNGROUNDED = "lease_date_ungrounded"   # date / valid_from

_FIELDS: dict[str, tuple[str, ...]] = {
    LEASE_PARTY_KIND: ("role",),
    LEASE_OBJECT_KIND: ("unit_label", "floor"),
    LEASE_AREA_KIND: ("area_sqm", "scope"),
    LEASE_START_KIND: ("date",),
    LEASE_END_KIND: ("date",),
    LEASE_PERSONS_KIND: ("persons",),
    LEASE_PREPAYMENT_KIND: ("amount", "art", "valid_from"),
    LEASE_ALLOCATION_KIND: ("scope", "items"),
    LEASE_HEATING_SHARE_KIND: ("percent", "part"),
}
_TOKENS: dict[tuple[str, str], tuple[str, ...]] = {
    (LEASE_PARTY_KIND, "role"): ROLES,
    (LEASE_AREA_KIND, "scope"): AREA_SCOPES,
    (LEASE_PREPAYMENT_KIND, "art"): PREPAYMENT_ARTS,
    (LEASE_ALLOCATION_KIND, "scope"): ALLOCATION_SCOPES,
    (LEASE_HEATING_SHARE_KIND, "part"): HEATING_PARTS,
}
_TEXT_FIELDS = ("unit_label", "floor")
_DATE_FIELDS = ("date", "valid_from")

_NUMBER_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)*")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PLAIN_DECIMAL_RE = re.compile(r"^\d+(?:\.\d+)?$")
_PLAIN_INT_RE = re.compile(r"^[1-9]\d*$")
_ITEMS_RE = re.compile(r"^\d{1,2}(?:,\d{1,2})*$")
_ITEM_RE = re.compile(r"^(?:nr\.?\s*)?(\d{1,2})$")
_ITEM_RANGE_RE = re.compile(r"^(?:nr\.?\s*)?(\d{1,2})\s*(?:-|–|bis)\s*(?:nr\.?\s*)?(\d{1,2})$")
_FOUR_DIGIT_YEAR_RE = re.compile(r"(?<!\d)\d{4}(?!\d)")
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


# ---------------------------------------------------------------------------
# Records (read end)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LeaseParty:
    name: str
    role: str | None = None
    fact_id: int | None = None


@dataclass(frozen=True)
class LeaseObject:
    printed: str
    unit_label: str | None = None
    floor: str | None = None
    fact_id: int | None = None


@dataclass(frozen=True)
class LeaseArea:
    area_sqm: Decimal
    printed: str
    scope: str | None = None
    fact_id: int | None = None


@dataclass(frozen=True)
class LeaseDate:
    """A ``mietbeginn`` or ``mietende``."""
    value: date
    printed: str
    fact_id: int | None = None


@dataclass(frozen=True)
class LeasePersons:
    persons: int
    printed: str
    fact_id: int | None = None


@dataclass(frozen=True)
class LeasePrepayment:
    amount: Decimal
    printed: str
    art: str | None = None
    valid_from: date | None = None
    fact_id: int | None = None


@dataclass(frozen=True)
class LeaseAllocation:
    printed: str
    scope: str | None = None
    items: tuple[int, ...] = ()
    fact_id: int | None = None


@dataclass(frozen=True)
class LeaseHeatingShare:
    percent: Decimal
    printed: str
    part: str | None = None
    fact_id: int | None = None


@dataclass
class LeaseFacts:
    """The lease data of one document. Every list keeps every fact -- which of
    two printed start dates applies is the caller's question, never this
    module's guess. ``skipped`` counts lease-kind facts that could not be read
    under the convention (older facts, or the datum the kind needs is missing);
    ``not_a_lease`` the readable ones of a document without a lease's anchor
    (see the module docstring), whose lists then stay empty."""
    parties: list[LeaseParty] = field(default_factory=list)
    objects: list[LeaseObject] = field(default_factory=list)
    areas: list[LeaseArea] = field(default_factory=list)
    starts: list[LeaseDate] = field(default_factory=list)
    ends: list[LeaseDate] = field(default_factory=list)
    persons: list[LeasePersons] = field(default_factory=list)
    prepayments: list[LeasePrepayment] = field(default_factory=list)
    allocations: list[LeaseAllocation] = field(default_factory=list)
    heating_shares: list[LeaseHeatingShare] = field(default_factory=list)
    skipped: int = 0
    not_a_lease: int = 0

    def is_anchored(self) -> bool:
        """The records hold a lease's own anchor: a start date, the leased
        object or a party (any role, or none -- an amendment may name only the
        tenant). The rental plugin's draft uses the same rule. Prepayments,
        areas, persons and cost lists do not count -- a utility statement
        prints them too."""
        return bool(self.starts or self.objects or self.parties)

    def record_count(self) -> int:
        return sum(len(records) for records in (
            self.parties, self.objects, self.areas, self.starts, self.ends, self.persons,
            self.prepayments, self.allocations, self.heating_shares))


# ---------------------------------------------------------------------------
# Label drift
# ---------------------------------------------------------------------------

# A model sometimes answers `vermieter`, `mietbeginn_datum`,
# `betriebskostenvorauszahlung` although the prompt names the fixed kinds.
# Folded back from a CLOSED list (exact labels after lower-casing and umlaut
# transliteration); the label implies an extra key only where it is
# unambiguous -- `nebenkostenvorauszahlung` names no `art` (Nebenkosten may
# include heating). Generic labels (`vertragsbeginn`, `vertragspartei`) are
# left alone: they occur on every kind of contract.
_START = (LEASE_START_KIND, {})
_END = (LEASE_END_KIND, {})
_KIND_ALIASES: dict[str, tuple[str, dict[str, str]]] = {
    "vermieter": (LEASE_PARTY_KIND, {"role": "vermieter"}),
    "vermieterin": (LEASE_PARTY_KIND, {"role": "vermieter"}),
    "mieter": (LEASE_PARTY_KIND, {"role": "mieter"}),
    "mieterin": (LEASE_PARTY_KIND, {"role": "mieter"}),
    "mietvertrag_partei_vermieter": (LEASE_PARTY_KIND, {"role": "vermieter"}),
    "mietvertrag_partei_mieter": (LEASE_PARTY_KIND, {"role": "mieter"}),
    "mietvertragspartei": (LEASE_PARTY_KIND, {}),
    "mietpartei": (LEASE_PARTY_KIND, {}),
    "verpaechter": (LEASE_PARTY_KIND, {"role": "vermieter"}),
    "verpaechterin": (LEASE_PARTY_KIND, {"role": "vermieter"}),
    "paechter": (LEASE_PARTY_KIND, {"role": "mieter"}),
    "paechterin": (LEASE_PARTY_KIND, {"role": "mieter"}),
    "pachtvertrag_partei": (LEASE_PARTY_KIND, {}),
    "pachtvertragspartei": (LEASE_PARTY_KIND, {}),
    "pachtobjekt": (LEASE_OBJECT_KIND, {}),
    "pachtsache": (LEASE_OBJECT_KIND, {}),
    "pachtbeginn": _START,
    "pachtvertragsbeginn": _START,
    "beginn_pachtverhaeltnis": _START,
    "pachtende": _END,
    "pachtvertragsende": _END,
    "ende_pachtverhaeltnis": _END,
    "mietsache": (LEASE_OBJECT_KIND, {}),
    "mietobjekt_adresse": (LEASE_OBJECT_KIND, {}),
    "mietbeginn_datum": _START,
    "beginn_mietverhaeltnis": _START,
    "mietverhaeltnis_beginn": _START,
    "beginn_des_mietverhaeltnisses": _START,
    "mietvertragsbeginn": _START,
    "mietvertrag_beginn": _START,
    "mietende_datum": _END,
    "ende_mietverhaeltnis": _END,
    "mietverhaeltnis_ende": _END,
    "ende_des_mietverhaeltnisses": _END,
    "mietvertragsende": _END,
    "mietvertrag_ende": _END,
    "wohnflaeche_qm": (LEASE_AREA_KIND, {}),
    "wohnflaeche_m2": (LEASE_AREA_KIND, {}),
    "wohnflaeche_sqm": (LEASE_AREA_KIND, {}),
    "anzahl_personen": (LEASE_PERSONS_KIND, {}),
    "personenanzahl": (LEASE_PERSONS_KIND, {}),
    "personen_anzahl": (LEASE_PERSONS_KIND, {}),
    "anzahl_bewohner": (LEASE_PERSONS_KIND, {}),
    "betriebskostenvorauszahlung": (LEASE_PREPAYMENT_KIND, {"art": "betriebskosten"}),
    "vorauszahlung_betriebskosten": (LEASE_PREPAYMENT_KIND, {"art": "betriebskosten"}),
    "heizkostenvorauszahlung": (LEASE_PREPAYMENT_KIND, {"art": "heizkosten"}),
    "vorauszahlung_heizkosten": (LEASE_PREPAYMENT_KIND, {"art": "heizkosten"}),
    "vorauszahlung_gesamt": (LEASE_PREPAYMENT_KIND, {"art": "gesamt"}),
    "betriebskostenpauschale": (LEASE_PREPAYMENT_KIND, {"art": "pauschale"}),
    "nebenkostenpauschale": (LEASE_PREPAYMENT_KIND, {"art": "pauschale"}),
    "nebenkostenvorauszahlung": (LEASE_PREPAYMENT_KIND, {}),
    "vorauszahlung_nebenkosten": (LEASE_PREPAYMENT_KIND, {}),
    "umlagefaehige_betriebskosten": (LEASE_ALLOCATION_KIND, {}),
    "betriebskostenumlage": (LEASE_ALLOCATION_KIND, {}),
    "verbrauchsanteil_heizkosten": (LEASE_HEATING_SHARE_KIND, {}),
    "verbrauchsanteil_heizung": (LEASE_HEATING_SHARE_KIND, {"part": "heizung"}),
    "verbrauchsanteil_warmwasser": (LEASE_HEATING_SHARE_KIND, {"part": "warmwasser"}),
}


def fold_lease_kind(kind: str) -> tuple[str, dict[str, str], bool]:
    """``(kind, extra keys the label implies, whether it was folded)``.

    A fixed kind spelled with umlauts (``wohnfläche``) or a listed variant is
    folded to its fixed kind; anything else comes back unchanged."""
    plain = kind.translate(_UMLAUTS)
    if plain in LEASE_KINDS:
        return plain, {}, plain != kind
    alias = _KIND_ALIASES.get(plain)
    if alias is None:
        return kind, {}, False
    folded, implied = alias
    return folded, dict(implied), True


def identity_text(kind: Any, normalized: Any, value: Any) -> str | None:
    """The text that tells two facts of a lease kind apart, or None for any
    other kind (whose normalized form, or else value, already is the identity).

    A lease kind's normalized form carries no identity of its own: two tenants
    are both ``role=mieter``, two flats both ``unit_label=Nr. 3``. So the
    identity is the normalized form AND the printed value. Used by the window
    merge and by the tier-override carry-over, which must neither collapse two
    parties into one nor carry one party's override to the other. A value the
    model quotes differently on a second reading is a second fact there: a
    duplicate is visible, a lost party is not."""
    if str(kind or "").lower() not in LEASE_KINDS:
        return None
    return f"{normalized or ''}|{value or ''}"


# ---------------------------------------------------------------------------
# Cleaning (write end)
# ---------------------------------------------------------------------------


def _token(kind: str, key: str, raw: Any, problems: list[str]) -> str | None:
    if raw is None or raw == "":
        return None
    allowed = _TOKENS[(kind, key)]
    if isinstance(raw, str):
        folded = raw.strip().lower().translate(_UMLAUTS)
        if key == "role":
            folded = _ROLE_ALIASES.get(folded, folded)
        if folded in allowed:
            return folded
    problems.append(UNREAD_TOKEN)
    return None


def _text(raw: Any, problems: list[str]) -> str | None:
    """A free text part as printed (blanks collapsed); refused when it holds
    the format's own separators rather than escaped."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        raw = str(raw)
    if not isinstance(raw, str):
        problems.append(UNREAD_TEXT)
        return None
    text_ = " ".join(raw.split())
    if not text_:
        return None
    if ";" in text_ or "=" in text_:
        problems.append(UNREAD_TEXT)
        return None
    return text_


def _iso(raw: Any) -> date | None:
    if not isinstance(raw, str) or not _ISO_DATE_RE.match(raw.strip()):
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


def read_number(printed: Any, hint: Any = None, language: Any = None) -> Decimal | None:
    """The one number a printed value means, or None.

    One number in the value: read as a meter reading is read
    (``meter_facts.read_printed``: a sign in front, a blank inside the number,
    a date-shaped number refuse it; the document language decides ``1.250``).
    Several numbers ("2 Erwachsene, 1 Kind", "150 EUR ab 01.01.2024"): only the
    one whose reading equals the model's own number ``hint`` -- and only when
    exactly one does."""
    if not isinstance(printed, str):
        return None
    tokens = _NUMBER_TOKEN_RE.findall(printed)
    if len(tokens) == 1:
        value, _unit, _status = read_printed(printed, hint, language)
        return value
    if len(tokens) < 2 or hint is None or isinstance(hint, bool):
        return None
    try:
        wanted = Decimal(str(hint).strip())
    except ArithmeticError:
        return None
    readings = [read_printed(token, hint, language)[0] for token in tokens]
    matches = [r for r in readings if r is not None and r == wanted]
    return matches[0] if len(matches) == 1 else None


def _printed_date(printed: Any, stated: Any, problems: list[str]) -> date | None:
    """The date of a start/end fact: the stated ISO date when the printed value
    holds no date or holds that one; the printed date (four-digit year, ONE
    date) when nothing is stated; nothing when the two disagree."""
    in_print = dates_in(printed) if isinstance(printed, str) else set()
    stated_date = _iso(stated)
    if stated_date is not None:
        if in_print and stated_date not in in_print:
            problems.append(UNREAD_DATE_CONTRADICTION)
            return None
        return stated_date
    if len(in_print) == 1 and _FOUR_DIGIT_YEAR_RE.search(printed or ""):
        return next(iter(in_print))
    problems.append(UNREAD_DATE)
    return None


def _items(raw: Any, problems: list[str]) -> tuple[int, ...] | None:
    """§ 2 BetrKV numbers as printed: numbers, ``Nr. 3``, a range ``1-17``.
    One unreadable entry drops the list (never a partial list)."""
    if raw is None or raw == "" or raw == []:
        return None
    elements = raw if isinstance(raw, list) else [raw]
    out: set[int] = set()
    for element in elements:
        if isinstance(element, bool):
            problems.append(UNREAD_ITEMS)
            return None
        if isinstance(element, int):
            first = last = element
        elif isinstance(element, str):
            cleaned = element.strip().lower()
            single = _ITEM_RE.match(cleaned)
            span = None if single else _ITEM_RANGE_RE.match(cleaned)
            if single:
                first = last = int(single.group(1))
            elif span:
                first, last = int(span.group(1)), int(span.group(2))
            else:
                problems.append(UNREAD_ITEMS)
                return None
        else:
            problems.append(UNREAD_ITEMS)
            return None
        if not BETRKV_FIRST <= first <= last <= BETRKV_LAST:
            problems.append(UNREAD_ITEMS)
            return None
        out.update(range(first, last + 1))
    return tuple(sorted(out))


def _decimal_text(value: Decimal) -> str:
    return format(value.normalize() if value == value.to_integral() else value, "f")


# ---------------------------------------------------------------------------
# Write end — called by the extractor's payload mapping
# ---------------------------------------------------------------------------


def compose_lease_fact(
    kind: str,
    printed: Any,
    entry: Mapping[str, Any],
    *,
    amount_hint: Any = None,
    language: Any = None,
    problems: list[str] | None = None,
) -> str | None:
    """The ``normalized_value`` of a lease-kind fact, or None when no part is
    known. ``entry`` holds the model's extra keys (:data:`LEASE_ENTRY_KEYS`)
    plus any the label implied (:func:`fold_lease_kind`, the model's own key
    winning). Each part that cannot be read is left out and its reason
    (``UNREAD_*``) appended to ``problems``."""
    if kind not in LEASE_KINDS:
        raise ValueError("not a lease kind")
    found = problems if problems is not None else []
    parts: dict[str, str | None] = {}
    if kind == LEASE_PARTY_KIND:
        parts["role"] = _token(kind, "role", entry.get("role"), found)
    elif kind == LEASE_OBJECT_KIND:
        parts["unit_label"] = _text(entry.get("unit_label"), found)
        parts["floor"] = _text(entry.get("floor"), found)
    elif kind == LEASE_AREA_KIND:
        area = read_number(printed, entry.get("area_sqm"), language)
        if area is None:
            found.append(UNREAD_NUMBER)
        elif area == 0:
            found.append(UNREAD_NOT_AN_AREA)
            area = None
        parts["area_sqm"] = None if area is None else _decimal_text(area)
        parts["scope"] = _token(kind, "scope", entry.get("scope"), found)
    elif kind in (LEASE_START_KIND, LEASE_END_KIND):
        when = _printed_date(printed, entry.get("date"), found)
        parts["date"] = when.isoformat() if when else None
    elif kind == LEASE_PERSONS_KIND:
        count = read_number(printed, None, language)
        if count is None:
            found.append(UNREAD_NUMBER)
        elif count != count.to_integral() or count < 1:
            found.append(UNREAD_NOT_A_COUNT)
            count = None
        parts["persons"] = None if count is None else str(int(count))
    elif kind == LEASE_PREPAYMENT_KIND:
        amount = read_number(printed, amount_hint, language)
        if amount is None:
            found.append(UNREAD_NUMBER)
        parts["amount"] = None if amount is None else format(amount, "f")
        parts["art"] = _token(kind, "art", entry.get("art"), found)
        valid_from = entry.get("valid_from")
        parts["valid_from"] = None
        if valid_from not in (None, ""):
            stated = _iso(valid_from)
            if stated is None:
                found.append(UNREAD_DATE)
            parts["valid_from"] = stated.isoformat() if stated else None
    elif kind == LEASE_ALLOCATION_KIND:
        parts["scope"] = _token(kind, "scope", entry.get("scope"), found)
        # "All cost types of § 2 BetrKV" is complete by itself; a list next to it
        # is what the model makes up when none is printed (qwen3.6 added 1-7 to
        # a Pachtvertrag that prints no number, 3 of 3 reps).
        items = None if parts["scope"] == "betrkv_alle" else _items(entry.get("items"), found)
        parts["items"] = ",".join(map(str, items)) if items else None
    else:  # LEASE_HEATING_SHARE_KIND
        percent = read_number(printed, None, language)
        if percent is None:
            found.append(UNREAD_NUMBER)
        elif percent > 100:
            found.append(UNREAD_NOT_A_PERCENT)
            percent = None
        parts["percent"] = None if percent is None else _decimal_text(percent)
        parts["part"] = _token(kind, "part", entry.get("part"), found)
    joined = ";".join(f"{k}={parts[k]}" for k in _FIELDS[kind] if parts.get(k))
    return joined or None


def ground_lease_parts(
    kind: str, normalized: str | None, holds: Callable[[str], bool], dates: set[date],
) -> tuple[str | None, list[str]]:
    """The normalized form without the parts the document text does not hold,
    and the labels of what was dropped (``PART_*``).

    The fact itself is admitted on its value or excerpt; its parts are checked
    on their own -- a ``unit_label`` / ``floor`` must occur in the text, a
    ``date`` / ``valid_from`` must be a date printed in it -- so a lease is
    never tied to a phantom flat or a computed date. Numbers were read from
    the printed value and tokens are interpretations; neither is checked."""
    parsed = _split(kind, normalized)
    if parsed is None:
        return normalized, []
    dropped: list[str] = []
    kept: list[str] = []
    for key, val in parsed.items():
        if key in _TEXT_FIELDS and not holds(val):
            dropped.append(PART_TEXT_UNGROUNDED)
            continue
        if key in _DATE_FIELDS and date.fromisoformat(val) not in dates:
            dropped.append(PART_DATE_UNGROUNDED)
            continue
        kept.append(f"{key}={val}")
    return (";".join(kept) or None), dropped


# ---------------------------------------------------------------------------
# Read end
# ---------------------------------------------------------------------------


def _split(kind: str, normalized: Any) -> dict[str, str] | None:
    """The parts of a normalized form, checked for shape; anything off is None."""
    if kind not in LEASE_KINDS or not isinstance(normalized, str) or not normalized:
        return None
    allowed = _FIELDS[kind]
    raw: dict[str, str] = {}
    for part in normalized.split(";"):
        key, sep, val = part.partition("=")
        if not sep or key not in allowed or key in raw or not val:
            return None
        raw[key] = val
    order = [k for k in allowed if k in raw]
    if list(raw) != order:
        return None
    for key, val in raw.items():
        if (kind, key) in _TOKENS:
            ok = val in _TOKENS[(kind, key)]
        elif key in _DATE_FIELDS:
            ok = _iso(val) is not None and _iso(val).isoformat() == val
        elif key in ("area_sqm", "amount", "percent"):
            ok = bool(_PLAIN_DECIMAL_RE.match(val))
        elif key == "persons":
            ok = bool(_PLAIN_INT_RE.match(val))
        elif key == "items":
            ok = bool(_ITEMS_RE.match(val)) and all(
                BETRKV_FIRST <= int(n) <= BETRKV_LAST for n in val.split(","))
        else:  # unit_label / floor
            ok = val == " ".join(val.split())
        if not ok:
            return None
    return raw


def parse_normalized_lease(kind: str, normalized: Any) -> dict[str, Any] | None:
    """Strict inverse of :func:`compose_lease_fact`: typed parts, or None when
    the form is off. An absent form is an empty dict (a fact with no part)."""
    if normalized is None or normalized == "":
        return {} if kind in LEASE_KINDS else None
    raw = _split(kind, normalized)
    if raw is None:
        return None
    out: dict[str, Any] = {}
    for key, val in raw.items():
        if key in _DATE_FIELDS:
            out[key] = date.fromisoformat(val)
        elif key in ("area_sqm", "amount", "percent"):
            out[key] = Decimal(val)
        elif key == "persons":
            out[key] = int(val)
        elif key == "items":
            out[key] = tuple(int(n) for n in val.split(","))
        else:
            out[key] = val
    return out


def parse_lease_facts(facts: Iterable[Mapping[str, Any]]) -> LeaseFacts:
    """Typed lease records from the facts of ONE document.

    ``facts`` are the dicts returned by
    ``DocumentFactRetrieval.facts_for_document(document_id, asker_id=…)`` — see
    the read rule in the module docstring. Facts of other kinds are ignored; a
    lease-kind fact whose normalized form is off, or that lacks the datum its
    kind needs (an area without ``area_sqm``, a start without ``date``, a
    prepayment without ``amount`` …), is counted in ``skipped``. A document
    whose records hold no lease anchor (:meth:`LeaseFacts.is_anchored`) is no
    lease: every list comes back empty and its records are counted in
    ``not_a_lease``. Raises ``ValueError`` when the facts span several
    documents: a prepayment must never be attached to another document's lease.
    """
    rows = [f for f in facts if isinstance(f, Mapping)]
    document_ids = {f.get("document_id") for f in rows if f.get("document_id") is not None}
    if len(document_ids) > 1:
        raise ValueError("parse_lease_facts takes the facts of one document")

    out = LeaseFacts()
    for f in rows:
        kind = f.get("kind")
        if kind not in LEASE_KINDS:
            continue
        printed = f.get("value")
        parts = parse_normalized_lease(kind, f.get("normalized_value"))
        if parts is None or not isinstance(printed, str) or not printed.strip():
            out.skipped += 1
            continue
        fact_id = f.get("id")
        if kind == LEASE_PARTY_KIND:
            out.parties.append(LeaseParty(name=printed, role=parts.get("role"), fact_id=fact_id))
        elif kind == LEASE_OBJECT_KIND:
            out.objects.append(LeaseObject(printed=printed, unit_label=parts.get("unit_label"),
                                           floor=parts.get("floor"), fact_id=fact_id))
        elif kind == LEASE_AREA_KIND and "area_sqm" in parts:
            out.areas.append(LeaseArea(area_sqm=parts["area_sqm"], printed=printed,
                                       scope=parts.get("scope"), fact_id=fact_id))
        elif kind in (LEASE_START_KIND, LEASE_END_KIND) and "date" in parts:
            target = out.starts if kind == LEASE_START_KIND else out.ends
            target.append(LeaseDate(value=parts["date"], printed=printed, fact_id=fact_id))
        elif kind == LEASE_PERSONS_KIND and "persons" in parts:
            out.persons.append(LeasePersons(persons=parts["persons"], printed=printed, fact_id=fact_id))
        elif kind == LEASE_PREPAYMENT_KIND and "amount" in parts:
            out.prepayments.append(LeasePrepayment(
                amount=parts["amount"], printed=printed, art=parts.get("art"),
                valid_from=parts.get("valid_from"), fact_id=fact_id))
        elif kind == LEASE_ALLOCATION_KIND and ("scope" in parts or "items" in parts):
            out.allocations.append(LeaseAllocation(printed=printed, scope=parts.get("scope"),
                                                   items=parts.get("items", ()), fact_id=fact_id))
        elif kind == LEASE_HEATING_SHARE_KIND and "percent" in parts:
            out.heating_shares.append(LeaseHeatingShare(percent=parts["percent"], printed=printed,
                                                        part=parts.get("part"), fact_id=fact_id))
        else:
            out.skipped += 1
    if not out.is_anchored():
        return LeaseFacts(skipped=out.skipped, not_a_lease=out.record_count())
    return out
