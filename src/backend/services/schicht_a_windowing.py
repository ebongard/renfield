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
from dataclasses import dataclass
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


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------


@dataclass
class MergeStats:
    """What the merge removed — every number is logged by the caller."""
    duplicates: int = 0             # the same fact seen in more than one window
    dropped_obligations: int = 0    # over the obligation cap
    dropped_facts: int = 0          # over the open-facts cap


@dataclass
class _Entry:
    window: int
    index: int
    fact: Any


def _squish(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _generic_key(fact: Any) -> tuple:
    """Same fact = same category, kind and normalized value (the value where
    there is none). An obligation's value is its excerpt, which the model cuts
    differently in every window, so a dated obligation is identified by kind,
    date and amount instead."""
    category = str(getattr(fact, "category", "") or "").lower()
    kind = str(getattr(fact, "kind", "") or "").lower()
    due = getattr(fact, "obligation_date", None)
    if category == _OBLIGATION and due is not None:
        return (category, kind, due, getattr(fact, "amount_value", None))
    normalized = getattr(fact, "normalized_value", None)
    signature = normalized if normalized not in (None, "") else getattr(fact, "value", None)
    return (category, kind, _squish(signature))


def _same_reading(a: dict, b: dict) -> bool:
    """Two readings of one meter with one value are the same reading unless
    they state different dates or different roles (start vs end)."""
    if a.get("reading_date") and b.get("reading_date") and a["reading_date"] != b["reading_date"]:
        return False
    roles = {a["role"], b["role"]} - {ROLE_UNKNOWN}
    return len(roles) <= 1


def _richness(reading: dict) -> int:
    return (sum(1 for key in ("meter_id", "unit", "reading_date", "medium") if reading.get(key))
            + (reading["role"] != ROLE_UNKNOWN))


def _take(entries: list[_Entry], cap: int, priority_kinds: Collection[str]) -> list[_Entry]:
    """At most ``cap`` entries: the priority kinds first, the rest window by
    window in turn — so a cap never costs exactly the last pages."""
    if len(entries) <= cap:
        return entries
    first = [e for e in entries if e.fact.kind in priority_kinds]
    chosen = first[:cap]
    queues: dict[int, list[_Entry]] = {}
    for e in entries:
        if e.fact.kind not in priority_kinds:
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

    Duplicates (the overlap is read twice, a header repeats on every page) are
    removed: the first occurrence stays. For an obligation seen twice
    ``legal_gate`` is kept if EITHER states it; for a meter reading seen twice
    the one stating more (meter, date, role, unit, medium) stays. Then the
    caps apply ACROSS the windows, see :func:`_take`.
    """
    stats = MergeStats()
    kept: list[_Entry] = []
    by_key: dict[tuple, _Entry] = {}
    readings: dict[tuple, list[tuple[_Entry, dict]]] = {}
    for window, facts in enumerate(per_window):
        for index, fact in enumerate(facts):
            entry = _Entry(window, index, fact)
            reading = None
            if getattr(fact, "kind", None) == METER_READING_KIND:
                reading = parse_normalized_reading(getattr(fact, "normalized_value", None))
            if reading is not None:
                bucket = readings.setdefault(
                    ((reading.get("meter_id") or "").casefold(), reading["value"]), [])
                match = next((pair for pair in bucket if _same_reading(pair[1], reading)), None)
                if match is None:
                    bucket.append((entry, reading))
                    kept.append(entry)
                    continue
                stats.duplicates += 1
                if _richness(reading) > _richness(match[1]):
                    match[0].fact = fact            # keeps the first one's position
                    bucket[bucket.index(match)] = (match[0], reading)
                continue
            key = _generic_key(fact)
            seen = by_key.get(key)
            if seen is None:
                by_key[key] = entry
                kept.append(entry)
                continue
            stats.duplicates += 1
            if key[0] == _OBLIGATION and getattr(fact, "legal_gate", False):
                seen.fact.legal_gate = True

    obligations = [e for e in kept if str(getattr(e.fact, "category", "")).lower() == _OBLIGATION]
    others = [e for e in kept if str(getattr(e.fact, "category", "")).lower() != _OBLIGATION]
    kept_obligations = _take(obligations, max_obligations, priority_kinds)
    kept_others = _take(others, max_open_facts, priority_kinds)
    stats.dropped_obligations = len(obligations) - len(kept_obligations)
    stats.dropped_facts = len(others) - len(kept_others)
    merged = sorted(kept_obligations + kept_others, key=lambda e: (e.window, e.index))
    return [e.fact for e in merged], stats
