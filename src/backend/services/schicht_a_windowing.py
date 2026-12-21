"""Windows over a long document text, and the merge of what each window yields.

The Schicht-A extractor used to hand the model the first 12,000 characters of a
document and nothing else; the meter table of a long supplier statement sits
behind that. A long text is now read in overlapping windows, one model call
each, strictly one after the other (the model server is shared — no fan-out).

Pure on purpose (no database, no model, no settings): the extractor passes the
window size in (derived here from the model server's context, which the
extractor asks for), and the facts are duck-typed on the attributes of
``ExtractedFact`` (``category``, ``kind``, ``value``, ``normalized_value``,
``obligation_date``, ``amount_value``, ``legal_gate``).
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from services.lease_facts import identity_text
from services.meter_facts import METER_READING_KIND, ROLE_UNKNOWN, parse_normalized_reading

# The stored category of an obligation (models.database.DOC_FACT_CATEGORY_OBLIGATION).
_OBLIGATION = "obligation"


# ---------------------------------------------------------------------------
# Window size from the model's context
# ---------------------------------------------------------------------------

# Characters per token, on the LOW side (OCR text, numbers, tables tokenize
# densely): a low value overestimates the prompt and underestimates the window,
# so a window always fits the slot.
CHARS_PER_TOKEN = 2.5
# The answer gets half of what the prompt leaves, and never less than this: a
# rich bill's answer (hundreds of entries) must fit without a length cap.
MIN_ANSWER_TOKENS = 8_192
# A context too small for even this much text still reads the whole document,
# in windows of this size (and the operator sees the size in the log).
MIN_WINDOW_CHARS = 2_000


def window_chars_for_context(context_tokens: int, prompt_chars: int) -> int:
    """Window size in characters for one model slot of ``context_tokens``,
    after the prompt without the document (``prompt_chars``) and room for the
    answer."""
    available = context_tokens - math.ceil(prompt_chars / CHARS_PER_TOKEN)
    answer = max(MIN_ANSWER_TOKENS, available // 2)
    return max(MIN_WINDOW_CHARS, int((available - answer) * CHARS_PER_TOKEN))


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def slot_context_from_props(props: Any) -> int | None:
    """The context of ONE slot from llama-server's ``/props``: the per-slot
    ``default_generation_settings.n_ctx``, else the server's ``n_ctx`` divided
    by ``total_slots``; None when it says neither."""
    if not isinstance(props, dict):
        return None
    settings = props.get("default_generation_settings")
    if isinstance(settings, dict):
        per_slot = _positive_int(settings.get("n_ctx"))
        if per_slot:
            return per_slot
    total = _positive_int(props.get("n_ctx"))
    if total is None:
        return None
    return total // (_positive_int(props.get("total_slots")) or 1)


def num_ctx_from_show(show: Any) -> int | None:
    """The ``num_ctx`` an Ollama model runs with, from ``/api/show``'s
    ``parameters`` (``num_ctx 32768`` on a line); None when it sets none."""
    if not isinstance(show, dict) or not isinstance(show.get("parameters"), str):
        return None
    for line in show["parameters"].splitlines():
        key, _, value = line.strip().partition(" ")
        if key == "num_ctx":
            return _positive_int(value.strip())
    return None


# ---------------------------------------------------------------------------
# Splitting
# ---------------------------------------------------------------------------


def _window_end(text: str, start: int, size: int) -> int:
    """Where a window starting at ``start`` ends: at the last paragraph break
    in its second half, else at its last line break, else at the last blank
    in its second half; only a single line longer than the window is cut
    inside a word. A line is never split while a line break is in reach."""
    hard_end = start + size
    if hard_end >= len(text):
        return len(text)
    half = start + size // 2
    found = text.rfind("\n\n", half, hard_end)
    if found >= 0:
        return found + 2
    found = text.rfind("\n", start + 1, hard_end)
    if found >= 0:
        return found + 1
    found = text.rfind(" ", half, hard_end)
    if found >= 0:
        return found + 1
    return hard_end


def _next_start(text: str, start: int, end: int) -> int:
    """Where the next window starts: at the beginning of the LAST complete
    paragraph (a table block, a heading with its row) of this window, so it
    is read again with what follows; a paragraph longer than half the window
    gives way to the last line; a window without any line break overlaps
    nothing. Always after ``start``, so the windows progress."""
    floor = start + (end - start) // 2
    found = text.rfind("\n\n", floor, end - 2)
    if found >= 0:
        return found + 2
    found = text.rfind("\n", floor, end - 1)
    if found >= 0:
        return found + 1
    return end


def split_windows(text: str, *, size: int) -> list[str]:
    """The windows of a text, which together cover ALL of it.

    A text of at most ``size`` characters is ONE window: the text itself. A
    longer one is cut into windows of at most ``size`` characters, each ending
    at a paragraph or line boundary (:func:`_window_end`); the next one starts
    at the beginning of the last paragraph or line of the previous one
    (:func:`_next_start`) — the overlap is that boundary context, not a fixed
    number of characters. There is no bound on the number of windows: the whole
    text is read, one window after the other.
    """
    if size <= 0:
        raise ValueError("window size must be positive")
    if len(text) <= size:
        return [text]
    windows: list[str] = []
    start = 0
    while True:
        end = _window_end(text, start, size)
        windows.append(text[start:end])
        if end >= len(text):
            return windows
        start = _next_start(text, start, end)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

# How the processor joins the OCR/Docling text and the raw PDF text layer in
# ``field_text`` (services/document_processor.py) -- and every page of
# ``field_pages`` the same way, so a page has the same two parts.
TEXT_LAYER_MARKER = "\n\n===TEXT-LAYER (raw)===\n"


def compose_pages(main: Mapping[int, str], layer: Mapping[int, str]) -> list[str]:
    """One string per page number, in page order: the main text of the page
    and, when the document has a text layer, ``TEXT_LAYER_MARKER`` and the text
    layer of that page -- the shape of ``field_text``, page by page."""
    pages = []
    for number in sorted(set(main) | set(layer)):
        if main and layer:
            pages.append(main.get(number, "") + TEXT_LAYER_MARKER + layer.get(number, ""))
        else:
            pages.append((main or layer).get(number, ""))
    return pages


def _last_block(part: str, *, size: int) -> str:
    """The last complete paragraph (a table block, a heading with its rows) of
    a page part -- the whole part when it is one paragraph. Longer than half a
    window (as ``_next_start`` bounds its overlap): its last line; "" when even
    that is longer."""
    text = part.strip("\n")
    block = text[text.rfind("\n\n") + 2:] if "\n\n" in text else text
    if len(block) > size // 2:
        block = block[block.rfind("\n") + 1:]
    return block if len(block) <= size // 2 else ""


@dataclass(frozen=True)
class PageWindow:
    """One window of :func:`page_window_plan`: its text, the index of its page
    in the page list, the index of the previous non-empty page (-1: none) and
    the block(s) carried over from it ("" for none, and for every piece of a
    cut page after the first)."""
    text: str
    page: int
    previous: int
    overlap: str


_LAYOUT_GAP_RE = re.compile(r"\S(?= {3,}\S)")


def looks_like_table(block: str) -> bool:
    """At least two table rows: Markdown rows (two or more ``|``) or layout
    columns (two or more gaps of three blanks between words, pdftotext
    ``-layout``). A measuring signal, not a parser."""
    lines = block.splitlines()
    markdown = sum(1 for line in lines if line.count("|") >= 2)
    layout = sum(1 for line in lines if len(_LAYOUT_GAP_RE.findall(line)) >= 2)
    return markdown >= 2 or layout >= 2


def page_window_plan(pages: Sequence[str], *, size: int) -> list[PageWindow]:
    """One window per page, in page order. Each window opens with the last
    complete paragraph of the previous page (per part: Docling/OCR text and
    text layer each get their own), so a table split by a page break is read
    whole once. A whitespace-only page is skipped; a page longer than ``size``
    is cut further by :func:`split_windows`. Short pages are NOT merged: the
    page is the unit."""
    plan: list[PageWindow] = []
    previous: list[str] | None = None
    previous_index = -1
    for index, page in enumerate(pages):
        if not page.strip():
            continue
        parts = page.split(TEXT_LAYER_MARKER)
        blocks: list[str] = []
        if previous is not None and len(previous) == len(parts):
            opened = []
            for before, part in zip(previous, parts, strict=True):
                block = _last_block(before, size=size)
                opened.append(f"{block}\n\n{part}" if block else part)
                if block:
                    blocks.append(block)
        else:
            opened = parts
        for number, text in enumerate(split_windows(TEXT_LAYER_MARKER.join(opened), size=size)):
            plan.append(PageWindow(text=text, page=index, previous=previous_index,
                                   overlap="\n\n".join(blocks) if number == 0 else ""))
        previous, previous_index = parts, index
    return plan


def page_windows(pages: Sequence[str], *, size: int) -> list[str]:
    """The texts of :func:`page_window_plan`."""
    return [window.text for window in page_window_plan(pages, size=size)]


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------


@dataclass
class MergeStats:
    """What the merge removed — every number is logged by the caller."""
    duplicates: int = 0             # the same fact seen again in a LATER window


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
    for a lease kind category + kind + normalized form + value (the form alone
    is ``role=mieter`` for every tenant, lease_facts.identity_text); for
    everything else category + kind + normalized value (the value where there
    is none), which already is the identity."""
    category = str(getattr(fact, "category", "") or "").lower()
    kind = str(getattr(fact, "kind", "") or "").lower()
    due = getattr(fact, "obligation_date", None)
    if category == _OBLIGATION and due is not None:
        return (category, kind, due, getattr(fact, "amount_value", None))
    normalized = getattr(fact, "normalized_value", None)
    value = getattr(fact, "value", None)
    signature = identity_text(kind, normalized, value)
    if signature is None:
        signature = normalized if normalized not in (None, "") else value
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


def merge_window_facts(per_window: list[list[Any]]) -> tuple[list[Any], MergeStats]:
    """One fact list from the lists of the windows, in window order.

    Only what the OVERLAP duplicated is removed: a fact is a duplicate when an
    EARLIER window already yielded the same one. Two equal facts in one
    window's answer both stay, exactly as a single call keeps them, and one
    kept fact absorbs at most one fact per later window. The first occurrence
    stays; for an obligation seen again ``legal_gate`` is kept if EITHER states
    it; for a meter reading seen again the one stating more (meter, date, role,
    unit, medium) stays. Nothing else is removed: there is no cap on how
    many facts a document keeps (the extractor admits facts by grounding).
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

    merged = sorted(kept, key=lambda e: (e.window, e.index))
    return [e.fact for e in merged], stats
