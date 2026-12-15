"""Windows over a long document text, and the merge of what each window yields.

The Schicht-A extractor used to hand the model the first 12,000 characters of a
document and nothing else; the meter table of a long supplier statement sits
behind that. A long text is now read in overlapping windows, one model call
each, strictly one after the other (the model server is shared — no fan-out).

Pure on purpose (no database, no model, no settings): the extractor passes the
sizes and caps in, and the facts are duck-typed on the attributes of
``ExtractedFact`` (``category``, ``kind``, ``value``, ``normalized_value``,
``obligation_date``, ``amount_value``, ``legal_gate``).
"""
from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from services.meter_facts import METER_READING_KIND, ROLE_UNKNOWN, parse_normalized_reading

# The stored category of an obligation (models.database.DOC_FACT_CATEGORY_OBLIGATION).
_OBLIGATION = "obligation"


# ---------------------------------------------------------------------------
# Splitting
# ---------------------------------------------------------------------------


def _cut_back(text: str, start: int, hard_end: int, slack: int) -> int:
    """The end of a window: the last paragraph break, else line break, else
    blank within ``slack`` characters before ``hard_end``; else ``hard_end``."""
    floor = max(start + 1, hard_end - slack)
    for mark in ("\n\n", "\n", " "):
        found = text.rfind(mark, floor, hard_end)
        if found >= 0:
            return found + len(mark)
    return hard_end


def _line_start(text: str, lo: int, hi: int) -> int:
    """The first line start in ``[lo, hi)``; ``lo`` when there is none."""
    found = text.find("\n", lo, hi)
    return found + 1 if found >= 0 and found + 1 < hi else lo


def split_windows(
    text: str, *, size: int, overlap: int, max_windows: int,
) -> tuple[list[str], int]:
    """``(windows, characters covered)``.

    A text of at most ``size`` characters is ONE window: the text itself. A
    longer one is cut into windows of at most ``size`` characters; each ends at
    a paragraph or line boundary where one lies in its last ``size // 8``
    characters, and the next one starts about ``overlap`` characters before
    that end, at a line start. Consecutive windows never leave a gap. At most
    ``max_windows`` are returned; ``characters covered`` is then smaller than
    ``len(text)`` and the caller says so — the rest is not read.

    Guaranteed reach of ``n`` windows: the first ends no earlier than
    ``size - size // 8``, every further one adds more than
    ``size - size // 8 - overlap`` — see :func:`min_chars_covered`.
    """
    slack = size // 8
    if size <= 0 or max_windows <= 0 or overlap < 0 or overlap + slack >= size:
        raise ValueError("window size must exceed overlap plus the boundary slack")
    if len(text) <= size:
        return [text], len(text)
    windows: list[str] = []
    start = end = 0
    while len(windows) < max_windows:
        hard_end = min(start + size, len(text))
        end = hard_end if hard_end == len(text) else _cut_back(text, start, hard_end, slack)
        windows.append(text[start:end])
        if end >= len(text):
            break
        start = _line_start(text, end - overlap, end)
    return windows, end


def min_chars_covered(*, size: int, overlap: int, max_windows: int) -> int:
    """What ``max_windows`` windows read at the very least — when every boundary
    search gives up its whole slack and every overlap is the full one."""
    slack = size // 8
    return (size - slack + 1) + (max_windows - 1) * (size - slack - overlap + 1)


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------


@dataclass
class MergeStats:
    """What the merge removed — every number is logged by the caller."""
    duplicates: int = 0             # the same fact seen again in a LATER window
    dropped_obligations: int = 0    # over the obligation cap
    dropped_facts: int = 0          # over the open-facts cap


@dataclass
class _Entry:
    window: int
    index: int
    fact: Any
    # Later windows whose copy of this fact was already removed: one kept fact
    # absorbs at most ONE fact per later window, so a window stating the same
    # fact twice keeps the second one, as a single answer does.
    absorbed: set[int] = field(default_factory=set)


def _squish(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _is_obligation(fact: Any) -> bool:
    return str(getattr(fact, "category", "") or "").lower() == _OBLIGATION


def _generic_key(fact: Any) -> tuple:
    """Bucket of facts that MAY be the same one. For a dated obligation that is
    kind + date + amount (its value is an excerpt, see :func:`_same_excerpt`);
    for everything else category + kind + normalized value (the value where
    there is none), which already is the identity."""
    category = str(getattr(fact, "category", "") or "").lower()
    kind = str(getattr(fact, "kind", "") or "").lower()
    due = getattr(fact, "obligation_date", None)
    if category == _OBLIGATION and due is not None:
        return (category, kind, due, getattr(fact, "amount_value", None))
    normalized = getattr(fact, "normalized_value", None)
    signature = normalized if normalized not in (None, "") else getattr(fact, "value", None)
    return (category, kind, _squish(signature))


def _same_excerpt(a: Any, b: Any) -> bool:
    """Do two excerpts quote the SAME passage? The overlap is read twice and
    the model cuts its excerpt differently each time, so equality is too
    strict; but two appointments on one day are two facts, so kind + date
    alone is too loose. Same passage = one contains the other, or they share
    one run of at least 8 characters that is at least half of the shorter."""
    a, b = _squish(a), _squish(b)
    if not a or not b:
        return a == b
    if a in b or b in a:
        return True
    run = SequenceMatcher(None, a, b, autojunk=False).find_longest_match().size
    return run >= 8 and run * 2 >= min(len(a), len(b))


def _same_reading(a: dict, b: dict) -> bool:
    """Two readings of one meter with one value are the same reading unless
    they state different dates, different roles (start vs end), different
    units or different media. What only one of them states does not separate
    them — a window edge loses context, it does not invent any."""
    for key in ("reading_date", "medium"):
        if a.get(key) and b.get(key) and a[key] != b[key]:
            return False
    if a.get("unit") and b.get("unit") and a["unit"].casefold() != b["unit"].casefold():
        return False
    roles = {a["role"], b["role"]} - {ROLE_UNKNOWN}
    return len(roles) <= 1


def _richness(reading: dict) -> int:
    return (sum(1 for key in ("meter_id", "unit", "reading_date", "medium") if reading.get(key))
            + (reading["role"] != ROLE_UNKNOWN))


def _take(entries: list[_Entry], cap: int, priority_kinds: Collection[str]) -> list[_Entry]:
    """At most ``cap`` entries.

    The priority kinds get a RESERVE of half the cap, not the whole of it: with
    more of them than that, the rest compete like every other fact. The
    remaining places are filled window by window in turn, each window in its
    own answer order — so a cap never costs exactly the last pages, and the
    priority kinds can never crowd out the facts a document's title and date
    are derived from (60 readings used to leave no room for anything else).
    """
    if len(entries) <= cap:
        return entries
    reserved = [e for e in entries if e.fact.kind in priority_kinds][:cap // 2]
    taken = {id(e) for e in reserved}
    chosen = list(reserved)
    queues: dict[int, list[_Entry]] = {}
    for e in entries:
        if id(e) not in taken:
            queues.setdefault(e.window, []).append(e)
    while len(chosen) < cap and queues:
        for window in sorted(queues):
            if len(chosen) >= cap:
                break
            chosen.append(queues[window].pop(0))
            if not queues[window]:
                del queues[window]
    return chosen


def merge_window_facts(
    per_window: list[list[Any]],
    *,
    max_obligations: int,
    max_open_facts: int,
    priority_kinds: Collection[str] = (),
) -> tuple[list[Any], MergeStats]:
    """One fact list from the lists of the windows, in window order.

    Only what the OVERLAP duplicated is removed: a fact is a duplicate when an
    EARLIER window already yielded the same one. Two equal facts in one
    window's answer both stay, exactly as a single call keeps them, and one
    kept fact absorbs at most one fact per later window. The first occurrence
    stays; for an obligation seen again ``legal_gate`` is kept if EITHER states
    it; for a meter reading seen again the one stating more (meter, date, role,
    unit, medium) stays. Then the caps apply ACROSS the windows, see
    :func:`_take`.
    """
    stats = MergeStats()
    kept: list[_Entry] = []
    by_key: dict[tuple, list[_Entry]] = {}
    readings: dict[tuple, list[tuple[_Entry, dict]]] = {}

    def _free(entry: _Entry, window: int) -> bool:
        return entry.window < window and window not in entry.absorbed

    for window, facts in enumerate(per_window):
        for index, fact in enumerate(facts):
            entry = _Entry(window, index, fact)
            reading = None
            if getattr(fact, "kind", None) == METER_READING_KIND:
                reading = parse_normalized_reading(getattr(fact, "normalized_value", None))
            if reading is not None:
                bucket = readings.setdefault(
                    ((reading.get("meter_id") or "").casefold(), reading["value"]), [])
                at = next((i for i, (seen, known) in enumerate(bucket)
                           if _free(seen, window) and _same_reading(known, reading)), None)
                if at is None:
                    bucket.append((entry, reading))
                    kept.append(entry)
                    continue
                seen, known = bucket[at]
                seen.absorbed.add(window)
                stats.duplicates += 1
                if _richness(reading) > _richness(known):
                    seen.fact = fact                # keeps the first one's position
                    bucket[at] = (seen, reading)
                continue
            key = _generic_key(fact)
            dated_obligation = (
                _is_obligation(fact) and getattr(fact, "obligation_date", None) is not None
            )
            seen = next(
                (e for e in by_key.get(key, [])
                 if _free(e, window) and (
                     not dated_obligation
                     or _same_excerpt(getattr(e.fact, "value", None), getattr(fact, "value", None)))),
                None)
            if seen is None:
                by_key.setdefault(key, []).append(entry)
                kept.append(entry)
                continue
            seen.absorbed.add(window)
            stats.duplicates += 1
            if _is_obligation(fact) and getattr(fact, "legal_gate", False):
                seen.fact.legal_gate = True

    obligations = [e for e in kept if _is_obligation(e.fact)]
    others = [e for e in kept if not _is_obligation(e.fact)]
    kept_obligations = _take(obligations, max_obligations, priority_kinds)
    kept_others = _take(others, max_open_facts, priority_kinds)
    stats.dropped_obligations = len(obligations) - len(kept_obligations)
    stats.dropped_facts = len(others) - len(kept_others)
    merged = sorted(kept_obligations + kept_others, key=lambda e: (e.window, e.index))
    return [e.fact for e in merged], stats
