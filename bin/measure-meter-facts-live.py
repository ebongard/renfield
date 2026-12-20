#!/usr/bin/env python3
"""Runs the Schicht-A extractor of THIS checkout over REAL documents of an
instance and prints content-free aggregates. Nothing is stored.

`bin/measure-meter-facts.py` proves the meter block on invented documents. This
is its counterpart for the documents an instance really holds -- run INSIDE a
backend or worker pod, from a scratch copy of this branch's `src/backend` and
`bin`, with the pod's own database and model settings:

    kubectl exec -n <namespace> <backend-pod> -- sh -c \\
        'cd /tmp/<copy>/src/backend && PYTHONPATH=/tmp/<copy>/src/backend \\
         python /tmp/<copy>/bin/measure-meter-facts-live.py --limit 24 --seed 1'

`--dry-run` prints only the group sizes and length buckets and calls no model.

File mode -- documents that were never ingested, no database at all:

    ... measure-meter-facts-live.py --files-dir /tmp/<dir> --filenames-file /tmp/<dir>/names.txt

runs exactly the listed files of DIR in the listed order (group `F`, doc=1 is
the first line). The text is what ingest hands the extractor: the processor
call of the ingest / reindex path (`DocumentProcessor().process_document(path)`,
built as `RAGService` builds it) and its `field_text`; the prompt language is
`detect_document_language(field_text, settings.default_language)` as at
ingest. No session is opened -- the session factory is replaced by one that
raises before anything else runs -- so the `stored` columns are 0. Per file the
report shows whether it was found (`matches` 1/0), the processor's page count,
the `field_text` length bucket and the processing seconds; a processor failure
shows as an exception class or a fixed error code, never as its message.
`--reps N` runs every selected document N times (both arms each time), to tell a
real loss from the noise of a non-deterministic model; `--group A|B|C` runs only
that group of the same selection (same `--seed`, same documents).

🛑 The output rule -- enforced by code, not by care
--------------------------------------------------
The report may hold only: integers, booleans, the fixed strings of this file,
a language code from a fixed list (else `other`), a fact FAMILY from a fixed
list, and the class name of an exception. `Out.line` refuses everything else
(`OutputRuleViolation`), so a raw kind, value, excerpt, title, file name,
document id, meter id, date or amount cannot be printed even by mistake.
Documents appear as running numbers in a shuffled order plus a length bucket.

Everything that does not go through `Out` is discarded: `silence_everything`
points file descriptors 1 and 2 and `sys.stdout` / `sys.stderr` at the null
device, removes every loguru sink, disables `logging` and warnings and replaces
the exception hook. The report is written to a private duplicate of the
original stdout. There is no `--json-out` and no file output.

Read-only -- by construction
----------------------------
`load` is the ONLY place a database session is opened. Its first statement is
`SET TRANSACTION READ ONLY`; it issues SELECTs, ends with a rollback, never
commits. After it the session factory is replaced by one that raises, so no
code that runs later can open a session, and the engine is disposed. The model
is then called through `SchichtAExtractor._extract_llm` -- prompt, windows,
parser, merge -- which opens no session; the ingest hook
(`schicht_a_post_document_ingest_hook`), the only writer of facts, is never
imported into the call path.

The text of a document is what `services.document_contact_points.document_text`
returns: the stored top-level chunks joined. The ingest hook itself receives the
processor's `field_text` (OCR united with the text layer), which is not stored;
the chunks are the closest stored form and what the contact-point backfill
re-reads as well.

Three columns, and why
----------------------
`stored` (facts with `source = 'llm'`) mixes three things: the old prompt, the
processor's text instead of the chunk text, and whatever model and settings ran
at ingest. It cannot say what a prompt change cost. So every document is run
TWICE on the SAME text, same client, same options:

    new   the extractor as it is (windows, meter block, document language)
    old   the system prompt of origin/main (`extraction-cases/meter-baseline-
          prompt.json`), ONE call over the first 12,000 characters

and the verdict (`DECIDES`) compares new against old, not against stored. A
long document legitimately gains facts in `new` (its end is read).

What the numbers mean
---------------------
Per document: group (A = has a stored meter-like fact, B = longest texts over
12,000 characters, C = random others), length bucket, windows, failed windows,
the language the PROMPT was sent in (`detect_document_language`, as at ingest)
and the one the model stated, seconds in total and of the slowest call.

`new` / `old`: facts and obligations after the mapping; per model answer
whether it was JSON as sent, had to be salvaged by the parser, was empty or
unusable; and how many entries the raw answer held (before any cap or mapping).

`meters` (the new arm, by the convention): meters, readings, with / without
normalized form and WHY without (`reading_ambiguous`, `reading_contradiction`,
`reading_split_number`, `reading_several_numbers` and one `reading_malformed_*`
per branch that finds no number -- not_text, no_digit, sign, date_like,
grouping -- from the extractor's own counters); readings that WERE read with
text behind the number that is no unit (`read_with_trailing_text` /
`read_with_trailing_digits`); and from the raw answer: readings without `meter`
(`raw_no_meter`), without `reading` (`raw_no_number`), with `value` as a JSON
number instead of a string (`raw_value_number`) and with `reading` present but
`value` empty (`raw_value_empty`) -- the mapping drops both of the last two.
GROUNDING: meter ids and printed reading values that occur verbatim in the text
(whitespace and case ignored); reading dates as ISO or dd.mm.yyyy only -- a
date printed in words counts as not found, read `dates` as a lower bound.

`like-for-like`: meter numbers and reading-like facts of BOTH arms counted the
same way -- by family, whatever the label -- and how many are grounded. The old
prompt's reading family also holds its `..._datum` facts; compare the meter
numbers first.

`stored-meters`: a stored meter number the new run did not find again -- is the
stored value in today's text at all? If not, the text differs from ingest and
the miss is not the prompt's. A new id that is not stored -- is it grounded, and
does it equal a stored one once everything but letters and digits is dropped?
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

WINDOW = 12_000

# ---------------------------------------------------------------------------
# The output rule
# ---------------------------------------------------------------------------

FAMILIES = ("zaehlernummer", "zaehlerstand", "verbrauch", "preis", "betrag", "datum",
            "aussteller", "frist", "identifier", "other")
NON_METER_FAMILIES = FAMILIES[2:]
LANGUAGES = frozenset({"de", "en", "fr", "it", "es", "nl", "pl", "pt", "tr", "da", "sv", "cs"})
BUCKETS = ("0-12k", "12-24k", "24-60k", "60k+")
GROUPS = ("A", "B", "C", "U", "F")   # U = named by the owner (--filenames-file), F = files (--files-dir)

HEADER = (
    "measure-meter-facts-live: the extractor of this checkout over real documents; nothing is stored",
    "output rule: integers, booleans, fixed strings, language codes, fact families, exception class names",
    "groups: A = has a stored meter-like fact, B = longest texts over 12,000 chars, C = random others",
    "new = this checkout (windows, meter block); old = the origin/main prompt, ONE call over the first "
    "12,000 chars; both on the same text, same client, same options",
    "stored = facts with source llm: old prompt AND the processor's text AND the model of the ingest day; "
    "DECIDES compares new against old, not against stored",
    "grounded = occurs verbatim in the document text (whitespace and case ignored); "
    "dates as ISO or dd.mm.yyyy only, a lower bound",
    "text = the stored top-level chunks joined (document_text); the ingest hook saw the processor's field_text",
)

FILE_HEADER = (
    "file mode: the listed files of --files-dir, processed as at ingest (DocumentProcessor.process_document, "
    "field_text); no database session is opened, so every stored column is 0",
)
# The processor's own failure codes (services/document_processor.py); any other
# `error` it returns may hold a path or a message and is shown as `other`.
PROCESSOR_ERRORS = ("conversion_failed", "ocr_quality_low", "ocr_quality_low_after_forced_ocr",
                    "ocr_retry_conversion_failed")

ANSWER_KEYS = ("calls", "call_failed", "answer_json", "answer_salvaged", "answer_empty", "answer_unparsed",
               "raw_facts", "raw_obligations")
ARM_KEYS = ("facts", "obligations", "stalled", *ANSWER_KEYS)
# The extractor's own `reading_<status>` counters (services/meter_facts.py).
READING_REASONS = (
    "reading_ambiguous", "reading_contradiction", "reading_split_number", "reading_several_numbers",
    "reading_malformed_not_text", "reading_malformed_no_digit", "reading_malformed_sign",
    "reading_malformed_date_like", "reading_malformed_grouping",
)
READING_NOTES = ("read_with_trailing_text", "read_with_trailing_digits", "read_with_meter_is_unit")
RAW_READING_KEYS = ("raw_readings", "raw_no_meter", "raw_no_number", "raw_value_number", "raw_value_empty")
NEW_LINE = tuple(f"new_{key}" for key in ("error", *ARM_KEYS))
OLD_LINE = tuple(f"old_{key}" for key in ("error", *ARM_KEYS))
METER_LINE = (
    "meters", "readings", "norm", "no_norm", "reading_ambiguous", "reading_contradiction",
    *READING_REASONS, "reading_other", *READING_NOTES,
    *RAW_READING_KEYS, "own_meter", "meter_inferred",
    "kind_folded_start", "kind_folded_end", "kind_folded_no_role", "kind_folded_compound",
    "grounded_meters", "ungrounded_meters", "grounded_values", "ungrounded_readings",
    "dates_found", "dates_stated",
)
LIKE_LINE = (
    "old_like_meters", "old_like_meters_grounded", "new_like_meters", "new_like_meters_grounded",
    "old_like_readings", "old_like_readings_grounded", "new_like_readings", "new_like_readings_grounded",
)
STORED_LINE = (
    "stored_meters", "refound", "old_refound", "stored_missed_in_text", "stored_missed_not_in_text",
    "new_ids", "new_ids_grounded", "new_ids_alnum_stored",
)
VERDICT_LINE = ("new_below_old", "new_below_stored", "new_empty_old_not", "new_under_half_old", "lang_mismatch")
RUN_LINE = ("windows", "pages", "page_info_missing", "failed", "window_size_fallback", "sec", "sec_max")
# Grounding (services/fact_grounding.py): model entries of the new arm not kept
# because the text does not hold them, by reason; meter-reading parts removed.
DROP_REASONS = ("ungrounded_value_and_excerpt", "ungrounded_value_no_excerpt")
GROUND_LINE = ("new_kept", *DROP_REASONS, "meter_ungrounded", "unit_ungrounded")
# Page breaks (the extractor's ExtractionRun.window_stats, before the sole-meter
# rule): carried blocks that looked like a table, readings without a meter,
# readings whose meter stands only on the previous page, and of those with a
# meter how many had it in the carried block.
PAGE_LINE = ("overlap_tables", "win_readings_no_meter", "win_readings_meter_prev_page_only",
             "win_readings_meter_in_overlap", "failure_open", "failure_stream", "failure_parse")
WINDOW_KEYS = ("page", "overlap_chars", "overlap_table", "failed", "meters", "readings", "readings_no_meter",
               "readings_meter_prev_page_only", "readings_meter_in_overlap")
FAILURE_KEYS = ("sec", "idle_sec", "chunks", "chars")
STAGES = ("before_call", "open", "stream", "parse")
FAILURE_REASONS = ("no_progress_server", "silence_progress_unknown")
# The progress watch and the no-entry stop (ExtractionRun counters).
PROGRESS_LINE = ("stalled_no_entry", "no_progress_retries", "progress_unknown", "progress_unavailable")
SUMMED = (RUN_LINE + NEW_LINE + OLD_LINE + METER_LINE + LIKE_LINE + STORED_LINE + VERDICT_LINE + GROUND_LINE
          + PAGE_LINE + PROGRESS_LINE)
DECIDES = ("ungrounded_meters", "ungrounded_readings", "new_below_old", "new_empty_old_not",
           "old_like_meters_grounded", "new_like_meters_grounded")

KEYS = (
    "doc", "group", "len", "lang", "prompt_lang", "error", "documents", "selected", "candidates", "not_run",
    "windows_used", "budget", "limit", "seed", "rep", "reps", "runs", "requested", "matches", "pages",
    "proc_sec", "window_chars", *SUMMED, *WINDOW_KEYS, *FAILURE_KEYS, "w", "stage", "reason",
)
WORDS = (
    "none", "other", "total", "overall", "dry-run", "families", "stored-old-new", "DECIDES", "empty-text",
    "window-budget-reached", "model-calls", "selection", "buckets", "run-failed", "|", "per-group",
    "nothing-was-called", "done", "at-load", "at-selection", "at-run", "new", "old", "like-for-like",
    "stored-meters", "verdict", "per-rep", "reps-new-below-old", "reps-new-above-old",
    "file", "file-missing", "processor-ok", "processor-failed", "at-files", *PROCESSOR_ERRORS,
    "grounding", "dropped-by-family", "value_and_excerpt-no_excerpt", "window-size",
    "window", "window-failed", "page-breaks", "progress", *STAGES, *FAILURE_REASONS,
)
FIXED = frozenset(HEADER + FILE_HEADER + KEYS + WORDS + FAMILIES + BUCKETS + GROUPS) | LANGUAGES

_CLASS_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")


class OutputRuleViolation(Exception):
    """Something other than an integer, a boolean or a fixed string was about
    to be printed. Carries NO detail on purpose -- the offending value must not
    travel in a message either."""

    def __init__(self) -> None:
        super().__init__("output rule")


class _ErrorName(str):
    """The class name of an exception; made only by `error_class`."""


def error_class(exc: BaseException) -> _ErrorName:
    return error_name(type(exc).__name__)


def error_name(name: Any) -> _ErrorName:
    """An exception class name the extractor recorded as text (window_failures)."""
    return _ErrorName(name if isinstance(name, str) and _CLASS_NAME.match(name) else "Exception")


def _render(cell: Any) -> str:
    if isinstance(cell, bool):
        return "yes" if cell else "no"
    if isinstance(cell, int):
        return str(cell)
    if isinstance(cell, _ErrorName):
        return str.__str__(cell)
    if isinstance(cell, str) and cell in FIXED:
        return cell
    if isinstance(cell, tuple) and len(cell) >= 2 and isinstance(cell[0], str) and cell[0] in FIXED:
        return cell[0] + "=" + "/".join(_render(part) for part in cell[1:])
    raise OutputRuleViolation


class Out:
    """The only way to the report. A cell is an int, a bool, a string of
    `FIXED`, an `error_class`, or `(fixed key, cell, ...)` -> `key=a/b`."""

    def __init__(self, write) -> None:
        self._write = write

    def line(self, *cells: Any) -> None:
        self._write(" ".join(_render(cell) for cell in cells) + "\n")


def silence_everything() -> Out:
    """Point every other channel at the null device and return the report
    writer, bound to a private duplicate of the original stdout."""
    import logging
    import warnings

    report = os.fdopen(os.dup(1), "w", encoding="ascii", errors="replace", buffering=1)
    null_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null_fd, 1)
    os.dup2(null_fd, 2)
    sys.stdout = sys.stderr = open(os.devnull, "w")  # noqa: SIM115 -- lives as long as the process
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    sys.excepthook = lambda *_: None
    return Out(report.write)


def drop_log_sinks() -> None:
    """After the backend imports: a module may have added a sink of its own."""
    try:
        from loguru import logger
    except ImportError:
        return
    logger.remove()


# ---------------------------------------------------------------------------
# Pure measuring
# ---------------------------------------------------------------------------


def bucket(chars: int) -> str:
    if chars <= 12_000:
        return BUCKETS[0]
    if chars <= 24_000:
        return BUCKETS[1]
    return BUCKETS[2] if chars <= 60_000 else BUCKETS[3]


def language(stated: Any) -> str:
    if not stated:
        return "none"
    code = str(stated).strip().lower()[:2]
    return code if code in LANGUAGES else "other"


def _plain(kind: Any) -> str:
    kind = str(kind or "").lower()
    for umlaut, plain in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        kind = kind.replace(umlaut, plain)
    return re.sub(r"[^a-z0-9]+", "_", kind).strip("_")


_READING_NEEDLES = ("zaehlerstand", "ablesung", "ablesewert", "anfangsstand", "endstand", "reading")
_FAMILY_RULES = (
    ("verbrauch", ("verbrauch", "consumption", "usage")),
    ("preis", ("preis", "price", "tarif")),
    ("betrag", ("betrag", "kosten", "summe", "abschlag", "zahlung", "guthaben", "gebuehr", "amount",
                "total", "cost", "charge")),
    ("datum", ("datum", "zeitraum", "date", "period")),
    ("aussteller", ("aussteller", "absender", "issuer", "lieferant", "versorger")),
    ("frist", ("frist", "faellig", "kuendigung", "deadline")),
    ("identifier", ("nummer", "number", "kennzeichen", "konto", "kennung")),
)
_NR = re.compile(r"(?:^|_)nr(?:_|$)")


def family(category: Any, kind: Any) -> str:
    """A model-produced kind -> one of `FAMILIES`, by fixed substring rules.
    First match wins; the order is the rule: a meter number, a reading, then an
    obligation whatever its kind, then the open facts by their label."""
    kind = _plain(kind)
    category = str(category or "").lower()
    if "zaehler" in kind and ("nummer" in kind or _NR.search(kind)):
        return "zaehlernummer"
    if any(needle in kind for needle in _READING_NEEDLES):
        return "zaehlerstand"
    if category == "obligation":
        return "frist"
    for name, needles in _FAMILY_RULES:
        if any(needle in kind for needle in needles):
            return name
    if category == "identifier" or _NR.search(kind):
        return "identifier"
    return "other"


def _ws(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).casefold()


def _alnum(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").casefold())


def _meter_key(fact: Any) -> str:
    return _ws(getattr(fact, "normalized_value", None) or getattr(fact, "value", None))


def classify_answer(raw: str, parse) -> dict[str, int]:
    """One raw model answer -> counts only. `parse` is the extractor's own
    parser (it strips fences and prose and repairs a truncated object)."""
    counts = dict.fromkeys(ANSWER_KEYS, 0) | dict.fromkeys(RAW_READING_KEYS, 0)
    counts["calls"] = 1
    text = (raw or "").strip()
    if not text:
        counts["answer_empty"] = 1
        return counts
    try:
        strict = json.loads(text)
    except (ValueError, TypeError):
        strict = None
    try:
        payload = strict if isinstance(strict, dict) else parse(raw)
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        counts["answer_unparsed"] = 1
        return counts
    counts["answer_json" if isinstance(strict, dict) else "answer_salvaged"] = 1
    facts = payload.get("facts") if isinstance(payload.get("facts"), list) else []
    obligations = payload.get("obligations") if isinstance(payload.get("obligations"), list) else []
    counts["raw_facts"], counts["raw_obligations"] = len(facts), len(obligations)
    for entry in facts:
        if isinstance(entry, dict) and entry.get("kind") == "zaehlerstand":
            counts["raw_readings"] += 1
            counts["raw_no_meter"] += not entry.get("meter")
            reading_given = entry.get("reading") not in (None, "")
            value = entry.get("value")
            counts["raw_no_number"] += not reading_given
            counts["raw_value_number"] += isinstance(value, (int, float)) and not isinstance(value, bool)
            counts["raw_value_empty"] += reading_given and (
                value is None or (isinstance(value, str) and not value.strip()))
    return counts


class CountingClient:
    """Stands in front of the model client of BOTH arms: per call the seconds
    and `classify_answer` -- numbers only, the answer itself is not kept."""

    def __init__(self, client: Any, *, parse, content) -> None:
        self._client, self._parse, self._content = client, parse, content
        self.calls: list[dict] = []

    async def chat(self, *args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        try:
            response = await self._client.chat(*args, **kwargs)
        except BaseException:
            self._failed(started)
            raise
        if not hasattr(response, "message"):          # a stream: counted when it ends
            return self._watch(response, started)
        counts = classify_answer(self._content(response) or "", self._parse)
        self.calls.append(counts | {"sec": time.perf_counter() - started})
        return response

    def _failed(self, started: float) -> None:
        failed = dict.fromkeys(ANSWER_KEYS, 0) | {"calls": 1, "call_failed": 1}
        self.calls.append(failed | {"sec": time.perf_counter() - started})

    async def _watch(self, stream: Any, started: float):
        """Passes the stream through; classifies what arrived when it ends --
        also when the extractor stops it as a loop (GeneratorExit)."""
        parts: list[str] = []
        failed = False
        try:
            async for chunk in stream:
                message = getattr(chunk, "message", None)
                piece = getattr(message, "content", None) if message is not None else None
                if isinstance(piece, str):
                    parts.append(piece)
                yield chunk
        except Exception:
            failed = True
            raise
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()
            if failed:
                self._failed(started)
            else:
                counts = classify_answer("".join(parts), self._parse)
                self.calls.append(counts | {"sec": time.perf_counter() - started})


@dataclass
class Arm:
    """What one arm yielded for one document."""
    facts: list = field(default_factory=list)
    calls: list = field(default_factory=list)       # CountingClient.calls
    error: Any = None                               # an `error_class` or None
    windows: int = 0
    failed_windows: int = 0
    language: Any = None
    reasons: dict = field(default_factory=dict)     # the extractor's `reading_*` / `read_with_*` counters
    stalled: int = 0                                # windows whose answer looped and was stopped
    window_size_fallback: int = 0                   # 1 = the server stated no context
    pages: int = 0                                  # non-empty pages the extractor was given
    page_info_missing: int = 0                      # 1 = no page info, field_text cut instead
    window_failures: list = field(default_factory=list)   # ExtractionRun.window_failures
    window_stats: list = field(default_factory=list)      # ExtractionRun.window_stats
    progress: dict = field(default_factory=dict)          # PROGRESS_LINE counters
    dropped: list = field(default_factory=list)     # (reason, category, kind) not admitted by grounding
    parts_dropped: dict = field(default_factory=dict)   # meter_ungrounded / unit_ungrounded -> count


def _arm_counts(prefix: str, arm: Arm) -> dict[str, int]:
    out = {f"{prefix}_error": int(arm.error is not None),
           f"{prefix}_facts": len(arm.facts),
           f"{prefix}_stalled": int(arm.stalled),
           f"{prefix}_obligations": sum(1 for f in arm.facts if str(f.category).lower() == "obligation")}
    for key in ANSWER_KEYS:
        out[f"{prefix}_{key}"] = sum(int(call.get(key, 0)) for call in arm.calls)
    return out


def _like(prefix: str, facts: list, haystack: str) -> tuple[dict[str, int], set[str]]:
    """Meter numbers and reading-like facts by FAMILY, whatever the label --
    the same count for the old prompt's drifting labels and the new fixed ones."""
    ids = {_meter_key(f) for f in facts if family(f.category, f.kind) == "zaehlernummer"} - {""}
    readings = [f for f in facts if family(f.category, f.kind) == "zaehlerstand"]
    return {
        f"{prefix}_like_meters": len(ids),
        f"{prefix}_like_meters_grounded": sum(1 for key in ids if key in haystack),
        f"{prefix}_like_readings": len(readings),
        f"{prefix}_like_readings_grounded": sum(1 for f in readings if _ws(f.value) and _ws(f.value) in haystack),
    }, ids


def _families(facts: list) -> dict[str, int]:
    counts = dict.fromkeys(FAMILIES, 0)
    for f in facts:
        counts[family(f.category, f.kind)] += 1
    return counts


def _dropped_by_family(dropped: list) -> dict[str, tuple[int, int]]:
    """family -> (value_and_excerpt, no_excerpt): what grounding did not keep."""
    out = {}
    for name in FAMILIES:
        reasons = [r for r, category, kind in dropped if family(category, kind) == name]
        out[name] = tuple(reasons.count(reason) for reason in DROP_REASONS)
    return out


def measure(text: str, new: Arm, old: Arm, stored: list) -> dict[str, Any]:
    """Counts only. Facts are duck-typed on category / kind / value /
    normalized_value; `stored` = the LLM facts the document holds today."""
    from services.meter_facts import METER_NUMBER_KIND, METER_READING_KIND, parse_meter_facts

    haystack = _ws(text)
    facts = list(new.facts)
    rows = [{"id": i, "document_id": 0, "category": f.category, "kind": f.kind, "value": f.value,
             "normalized_value": f.normalized_value} for i, f in enumerate(facts)]
    parsed = parse_meter_facts(rows)
    reading_facts = [f for f in facts if f.kind == METER_READING_KIND]
    meter_ids = {_meter_key(f) for f in facts if f.kind == METER_NUMBER_KIND} - {""}
    dated = [r for r in parsed.readings if r.reading_date is not None]
    stored_ids = {_meter_key(f) for f in stored if family(f.category, f.kind) == "zaehlernummer"} - {""}
    stored_alnum = {_alnum(key) for key in stored_ids}
    missed = stored_ids - meter_ids
    fresh = meter_ids - stored_ids

    new_like, _new_ids = _like("new", facts, haystack)
    old_like, old_ids = _like("old", list(old.facts), haystack)
    fam_new, fam_old, fam_stored = _families(facts), _families(list(old.facts)), _families(stored)
    grounded_meters = sum(1 for key in meter_ids if key in haystack)
    grounded_values = sum(1 for f in reading_facts if _ws(f.value) and _ws(f.value) in haystack)
    seconds = [float(call.get("sec", 0.0)) for call in [*new.calls, *old.calls]]

    row: dict[str, Any] = {
        "windows": int(new.windows), "failed": int(new.failed_windows),
        "window_size_fallback": int(new.window_size_fallback),
        "pages": int(new.pages), "page_info_missing": int(new.page_info_missing),
        "overlap_tables": sum(1 for w in new.window_stats if w.get("overlap_table") is True),
        **{f"win_{key}": sum(_count(w.get(key)) for w in new.window_stats)
           for key in ("readings_no_meter", "readings_meter_prev_page_only", "readings_meter_in_overlap")},
        **{f"failure_{stage}": sum(1 for f in new.window_failures if f.get("stage") == stage)
           for stage in ("open", "stream", "parse")},
        **{key: _count(new.progress.get(key)) for key in PROGRESS_LINE},
        "sec": round(sum(seconds)), "sec_max": round(max(seconds, default=0.0)),
        "meters": len(meter_ids),
        "readings": len(reading_facts),
        "norm": len(parsed.readings),
        "no_norm": len(reading_facts) - len(parsed.readings),
        **{key: int(new.reasons.get(key, 0)) for key in (*READING_REASONS, *READING_NOTES)},
        "reading_other": sum(int(n) for key, n in new.reasons.items()
                             if key.startswith("reading_") and key not in READING_REASONS),
        **{key: sum(int(call.get(key, 0)) for call in new.calls) for key in RAW_READING_KEYS},
        "own_meter": sum(1 for r in parsed.readings if r.meter_id and _ws(r.meter_id) in meter_ids),
        "meter_inferred": int(new.reasons.get("meter_inferred", 0)),
        **{f"kind_folded_{c}": int(new.reasons.get(f"kind_folded_{c}", 0)) for c in ("start", "end", "no_role", "compound")},
        "grounded_meters": grounded_meters,
        "ungrounded_meters": len(meter_ids) - grounded_meters,
        "grounded_values": grounded_values,
        "ungrounded_readings": len(reading_facts) - grounded_values,
        "dates_found": sum(1 for r in dated if r.reading_date.isoformat() in haystack
                           or r.reading_date.strftime("%d.%m.%Y") in haystack),
        "dates_stated": len(dated),
        "stored_meters": len(stored_ids),
        "refound": len(stored_ids & meter_ids),
        "old_refound": len(stored_ids & old_ids),
        "stored_missed_in_text": sum(1 for key in missed if key in haystack),
        "stored_missed_not_in_text": sum(1 for key in missed if key not in haystack),
        "new_ids": len(fresh),
        "new_ids_grounded": sum(1 for key in fresh if key in haystack),
        "new_ids_alnum_stored": sum(1 for key in fresh if _alnum(key) in stored_alnum),
        "new_below_old": sum(1 for name in NON_METER_FAMILIES if fam_new[name] < fam_old[name]),
        "new_below_stored": sum(1 for name in NON_METER_FAMILIES if fam_new[name] < fam_stored[name]),
        "new_empty_old_not": int(not facts and bool(old.facts)),
        "new_under_half_old": int(len(facts) * 2 < len(old.facts)),
        **new_like, **old_like, **_arm_counts("new", new), **_arm_counts("old", old),
        "fam_new": fam_new, "fam_old": fam_old, "fam_stored": fam_stored,
        "new_kept": len(facts),
        **{reason: sum(1 for r, _c, _k in new.dropped if r == reason) for reason in DROP_REASONS},
        **{key: int(new.parts_dropped.get(key, 0)) for key in ("meter_ungrounded", "unit_ungrounded")},
        "fam_dropped": _dropped_by_family(new.dropped),
    }
    return row


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    document_id: int          # never printed
    chars: int
    has_meter_fact: bool


@dataclass
class Doc:
    group: str
    chars: int
    text: str = ""
    stored: list = field(default_factory=list)
    lang: str = "de"          # the language the PROMPT is sent in, as at ingest
    # file mode: a fixed word when there is nothing to run (file-missing,
    # processor-failed); the file line has already been printed then.
    note: str | None = None
    error: Any = None         # an `error_class` or a word of PROCESSOR_ERRORS / "other"
    pages: int | None = None
    proc_sec: int = 0
    # file mode: the processor's `field_pages` (field_text page by page), passed
    # to the extractor exactly as the ingest hook does; None = no page info.
    page_texts: list | None = None


def select_named(rows: list[tuple[Candidate, str]], names: list[str]) -> tuple[list[tuple[Candidate, str]], list[int]]:
    """The documents the owner named, in the order named (doc=1 is the first
    name). Returns the selection and, per name, how many documents matched --
    counts only; a name or a filename is never printed."""
    chosen: list[tuple[Candidate, str]] = []
    matches: list[int] = []
    for name in names:
        hits = sorted((c for c, filename in rows if filename == name), key=lambda c: c.document_id)
        matches.append(len(hits))
        chosen.extend((c, "U") for c in hits)
    return chosen, matches


def select(candidates: list[Candidate], *, limit: int, seed: int,
           cap_a: int = 12, cap_b: int = 6) -> list[tuple[Candidate, str]]:
    """A: documents with a stored meter-like fact (at most `cap_a`, drawn at
    random beyond it). B: the longest texts over 12,000 chars not in A (at most
    `cap_b`). C: random others up to `limit`. A document with a meter-like fact
    that did not fit into A is left out, so B and C stay free of them. The
    result is shuffled: a running number says nothing about the group."""
    rng = random.Random(seed)
    ordered = sorted(candidates, key=lambda c: c.document_id)
    with_meter = [c for c in ordered if c.has_meter_fact]
    rng.shuffle(with_meter)
    group_a = with_meter[:max(0, min(cap_a, limit))]
    others = [c for c in ordered if not c.has_meter_fact]
    longest = sorted((c for c in others if c.chars > WINDOW), key=lambda c: (-c.chars, c.document_id))
    group_b = longest[:max(0, min(cap_b, limit - len(group_a)))]
    taken = {c.document_id for c in group_b}
    rest = [c for c in others if c.document_id not in taken and c.chars > 0]
    rng.shuffle(rest)
    group_c = rest[:max(0, limit - len(group_a) - len(group_b))]
    chosen = [(c, "A") for c in group_a] + [(c, "B") for c in group_b] + [(c, "C") for c in group_c]
    rng.shuffle(chosen)
    return chosen


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def print_selection(out: Out, chosen: list[tuple[Any, str]], *, candidates: int, limit: int, seed: int) -> None:
    out.line("selection", ("candidates", candidates), ("selected", len(chosen)), ("limit", limit), ("seed", seed))
    for group in GROUPS:
        sizes = [c.chars for c, g in chosen if g == group]
        out.line("group", group, ("documents", len(sizes)), "buckets",
                 *[(name, sum(1 for chars in sizes if bucket(chars) == name)) for name in BUCKETS])


_SECTIONS = (("new", NEW_LINE), ("old", OLD_LINE), ("meters", METER_LINE), ("like-for-like", LIKE_LINE),
             ("stored-meters", STORED_LINE), ("verdict", VERDICT_LINE), ("grounding", GROUND_LINE),
             ("page-breaks", PAGE_LINE), ("progress", PROGRESS_LINE))


def _count(value: Any) -> int:
    """A counter from the extractor's run: an int, else 0 (a bool is not one)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def print_windows(out: Out, lead: tuple, arm: Arm) -> None:
    """Per window of the new arm: its page and carried block, the meter facts
    it yielded; per failed call WHY: class, stage, seconds, chunks, chars."""
    for number, stats in enumerate(arm.window_stats, start=1):
        out.line(*lead, "window", ("w", number),
                 *[(key, stats.get(key) is True) if key == "overlap_table" else (key, _count(stats.get(key)))
                   for key in WINDOW_KEYS])
    for failure in arm.window_failures:
        stage, reason = failure.get("stage"), failure.get("reason")
        out.line(*lead, "window-failed", ("error", error_name(failure.get("error"))),
                 ("stage", stage if stage in STAGES else "other"),
                 ("reason", reason if reason in FAILURE_REASONS else ("none" if reason is None else "other")),
                 *[(key, _count(failure.get(key))) for key in FAILURE_KEYS])


def _print_sections(out: Out, lead: tuple, rows: list[dict], *, errors: dict | None = None) -> None:
    for title, keys in _SECTIONS:
        cells = [(key, sum(row[key] for row in rows)) for key in keys]
        if errors and title in errors:        # one document: the class name instead of the 0/1
            cells[0] = ("error", errors[title] if errors[title] is not None else "none")
        out.line(*lead, title, *cells)
    out.line(*lead, "families", "stored-old-new",
             *[(name, sum(row["fam_stored"][name] for row in rows), sum(row["fam_old"][name] for row in rows),
                sum(row["fam_new"][name] for row in rows)) for name in FAMILIES])
    out.line(*lead, "dropped-by-family", "value_and_excerpt-no_excerpt",
             *[(name, *(sum(row["fam_dropped"][name][i] for row in rows) for i in range(len(DROP_REASONS))))
               for name in FAMILIES])


def _jobs(docs: list[Doc], reps: int) -> list[tuple[int, int, Doc]]:
    """(rep, running number, document): every document once per repetition,
    repetition after repetition -- a stop on the budget cuts whole reps last."""
    return [(rep, number, doc) for rep in range(1, reps + 1) for number, doc in enumerate(docs, start=1)]


def print_reps(out: Out, rows: list[tuple[str, int, dict]], reps: int) -> None:
    """Per repetition the facts of both arms; per family in how many reps the
    new arm had fewer (and more) facts than the old one, summed over the
    documents of that rep. A loss in every rep is real, one in some is noise."""
    by_rep = {rep: [row for _g, r, row in rows if r == rep] for rep in range(1, reps + 1)}
    for rep, chosen in by_rep.items():
        out.line("per-rep", ("rep", rep), ("documents", len(chosen)),
                 *[(key, sum(row[key] for row in chosen)) for key in ("new_facts", "old_facts", "new_below_old")])
    ran = [chosen for chosen in by_rep.values() if chosen]
    for label, below in (("reps-new-below-old", True), ("reps-new-above-old", False)):
        cells = []
        for name in FAMILIES:
            hits = 0
            for chosen in ran:
                new = sum(row["fam_new"][name] for row in chosen)
                old = sum(row["fam_old"][name] for row in chosen)
                hits += (new < old) if below else (new > old)
            cells.append((name, hits))
        out.line(label, ("runs", len(ran)), *cells)


async def run(docs: list[Doc], extract, baseline, out: Out, *, max_windows_total: int, count_windows,
              reps: int = 1) -> None:
    """One document after the other, one model call after the other: first the
    new arm, then the old one on the same text. `extract(text, lang)` and
    `baseline(text, lang)` return an `Arm`. With `reps` > 1 the whole selection
    runs again, both arms each time."""
    rows: list[tuple[str, int, dict]] = []
    used = 0
    jobs = _jobs(docs, reps)
    for index, (rep, number, doc) in enumerate(jobs):
        if doc.note:                                   # file mode: reported on its file line
            continue
        if not doc.text.strip():
            if rep == 1:
                out.line(("doc", number), ("group", doc.group), ("len", bucket(doc.chars)), "empty-text")
            continue
        needed = count_windows(doc.text, doc.page_texts) + 1   # + the one call of the old arm
        if used + needed > max_windows_total:
            out.line("window-budget-reached", ("windows_used", used), ("budget", max_windows_total),
                     ("not_run", len(jobs) - index))
            break
        used += needed
        try:
            new = await extract(doc.text, doc.lang, doc.page_texts)
            old = await baseline(doc.text, doc.lang)
            row = measure(doc.text, new, old, doc.stored)
        except Exception as exc:
            out.line(("doc", number), ("rep", rep), ("group", doc.group), ("len", bucket(doc.chars)),
                     "run-failed", ("error", error_class(exc)))
            continue
        sent, stated = language(doc.lang), language(new.language)
        row["lang_mismatch"] = int(stated != "none" and stated != sent)
        rows.append((doc.group, rep, row))
        out.line(("doc", number), ("rep", rep), ("group", doc.group), ("len", bucket(len(doc.text))),
                 ("prompt_lang", sent), ("lang", stated), *[(key, row[key]) for key in RUN_LINE])
        _print_sections(out, ("|",), [row], errors={"new": new.error, "old": old.error})
        print_windows(out, ("|",), new)
    out.line("per-group", ("reps", reps))
    for group in GROUPS:
        chosen = [row for g, _r, row in rows if g == group]
        out.line("total", ("group", group), ("documents", len(chosen)),
                 *[(key, sum(row[key] for row in chosen)) for key in RUN_LINE])
        _print_sections(out, ("total", ("group", group)), chosen)
    everything = [row for _g, _r, row in rows]
    print_reps(out, rows, reps)
    out.line("total", "overall", ("documents", len(everything)),
             *[(key, sum(row[key] for row in everything)) for key in RUN_LINE])
    _print_sections(out, ("total", "overall"), everything)
    out.line("model-calls", ("windows_used", used), ("budget", max_windows_total))
    out.line("DECIDES", *[(key, sum(row[key] for row in everything)) for key in DECIDES])
    out.line("done")


# ---------------------------------------------------------------------------
# The pod: database (read-only) and model
# ---------------------------------------------------------------------------

_CANDIDATES_SQL = """
SELECT d.id,
       COALESCE(SUM(length(c.content)), 0) AS chars,
       EXISTS (SELECT 1 FROM document_facts f
                WHERE f.document_id = d.id
                  AND (lower(f.kind) LIKE '%zaehler%' OR lower(f.kind) LIKE '%zähler%'
                       OR lower(f.kind) LIKE '%ablesung%' OR lower(f.kind) LIKE '%verbrauch%'
                       OR lower(f.kind) LIKE '%marktlokation%')) AS has_meter_fact
  FROM documents d
  JOIN document_chunks c ON c.document_id = d.id AND c.parent_chunk_id IS NULL
 WHERE d.status = 'completed' AND d.source IS DISTINCT FROM 'meeting_transcript'
 GROUP BY d.id
"""
_STORED_SQL = ("SELECT category, kind, value, normalized_value FROM document_facts "
               "WHERE document_id = :d AND source = 'llm'")


def _refuse_session(*_args: Any, **_kwargs: Any):
    raise RuntimeError("no database session after the read")


async def load(*, limit: int, seed: int, with_text: bool,
               names: list[str] | None = None) -> tuple[int, list[tuple[Candidate, str]], list[Doc], list[int]]:
    """The ONLY database access of the script: one read-only transaction,
    SELECTs, rollback. Afterwards no session can be opened any more."""
    from sqlalchemy import text

    from services import database
    from services.document_contact_points import document_text

    docs: list[Doc] = []
    async with database.AsyncSessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        candidates = [Candidate(int(row[0]), int(row[1]), bool(row[2]))
                      for row in (await db.execute(text(_CANDIDATES_SQL))).all()]
        matches: list[int] = []
        if names:
            filenames = dict((await db.execute(text("SELECT id, filename FROM documents"))).all())
            chosen, matches = select_named([(c, filenames.get(c.document_id) or "") for c in candidates], names)
        else:
            chosen = select(candidates, limit=limit, seed=seed)
        if with_text:
            from services.rag_service import detect_document_language
            from utils.config import settings

            for candidate, group in chosen:
                body = await document_text(db, candidate.document_id)
                stored = [SimpleNamespace(category=row[0], kind=row[1], value=row[2], normalized_value=row[3])
                          for row in (await db.execute(text(_STORED_SQL), {"d": candidate.document_id})).all()]
                docs.append(Doc(group=group, chars=len(body), text=body, stored=stored,
                                lang=detect_document_language(body, settings.default_language)))
        await db.rollback()
    database.AsyncSessionLocal = _refuse_session
    await database.engine.dispose()
    return len(candidates), chosen, docs, matches


def forbid_sessions() -> None:
    """File mode: replace the session factory BEFORE anything runs, so no code
    on the path -- processor, extractor, model client -- can open a session."""
    from services import database

    database.AsyncSessionLocal = _refuse_session


async def load_files(files_dir: Path, names: list[str], process, detect) -> tuple[list[Doc], list[int]]:
    """The listed files of `files_dir`, in the listed order. `process(path)` is
    the processor call of the ingest path (None = only check that the files are
    there, for --dry-run); `detect(field_text)` the prompt language as at
    ingest. A name that is not a plain file name directly in `files_dir`, or is
    missing, matches 0 and is not processed. Per name the match count (1/0)."""
    docs: list[Doc] = []
    matches: list[int] = []
    for name in names:
        path = files_dir / name
        found = bool(name) and Path(name).name == name and name not in (".", "..") and path.is_file()
        matches.append(int(found))
        if not found:
            docs.append(Doc(group="F", chars=0, note="file-missing"))
            continue
        if process is None:
            docs.append(Doc(group="F", chars=0))
            continue
        started = time.perf_counter()
        try:
            result = await process(str(path))
        except Exception as exc:
            docs.append(Doc(group="F", chars=0, note="processor-failed", error=error_class(exc),
                            proc_sec=round(time.perf_counter() - started)))
            continue
        seconds = round(time.perf_counter() - started)
        result = result if isinstance(result, dict) else {}
        metadata = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
        pages = metadata.get("page_count")
        pages = pages if isinstance(pages, int) and not isinstance(pages, bool) else None
        if result.get("status") != "completed":
            code = result.get("error")
            docs.append(Doc(group="F", chars=0, note="processor-failed", pages=pages, proc_sec=seconds,
                            error=code if code in PROCESSOR_ERRORS else "other"))
            continue
        body = result.get("field_text") or ""
        body = body if isinstance(body, str) else ""
        page_texts = result.get("field_pages")
        page_texts = (page_texts if isinstance(page_texts, list)
                      and all(isinstance(t, str) for t in page_texts) else None)
        docs.append(Doc(group="F", chars=len(body), text=body, lang=detect(body), pages=pages,
                        proc_sec=seconds, page_texts=page_texts))
    return docs, matches


def print_files(out: Out, docs: list[Doc], matches: list[int]) -> None:
    for number, (doc, matched) in enumerate(zip(docs, matches, strict=True), start=1):
        out.line("file", ("doc", number), ("group", doc.group), ("matches", matched),
                 ("pages", doc.pages if doc.pages is not None else "none"), ("len", bucket(len(doc.text))),
                 ("proc_sec", doc.proc_sec), doc.note or "processor-ok",
                 ("error", doc.error if doc.error is not None else "none"))
    out.line("selection", ("requested", len(matches)), ("matches", sum(matches)))


async def run_files(out: Out, files_dir: Path, names: list[str], *, process, detect, extract, baseline,
                    max_windows_total: int, count_windows, reps: int, dry_run: bool) -> None:
    """File mode end to end: process the files, then both arms as for stored
    documents, grounded against the processor's field_text."""
    for header_line in FILE_HEADER:
        out.line(header_line)
    docs, matches = await load_files(files_dir, names, None if dry_run else process, detect)
    print_files(out, docs, matches)
    if dry_run:
        out.line("dry-run", "nothing-was-called")
        return
    await run(docs, extract, baseline, out, max_windows_total=max_windows_total,
              count_windows=count_windows, reps=reps)


def _processor_and_detect():
    """The processor exactly as `RAGService.__init__` builds it, and the
    prompt language exactly as the ingest path derives it."""
    from services.document_processor import DocumentProcessor
    from services.rag_service import detect_document_language
    from utils.config import settings

    processor = DocumentProcessor()
    return processor.process_document, lambda body: detect_document_language(body, settings.default_language)


def _counting_extractor():
    from services import schicht_a_extractor as S
    from utils.llm_client import get_default_client

    client = CountingClient(get_default_client(), parse=S._parse_llm_json, content=S.extract_response_content)
    return S, client, S.SchichtAExtractor(llm_client=client)


async def _extract(text_: str, lang: str, pages: list | None = None) -> Arm:
    """The new arm: the extractor as it is, with the page texts as at ingest."""
    _S, client, extractor = _counting_extractor()
    facts, error = [], None
    try:
        facts = await extractor._extract_llm(text_, lang=lang, pages=pages)
    except Exception as exc:
        error = error_class(exc)
    last = extractor.last_run
    return Arm(facts=facts, calls=client.calls, error=error, windows=last.windows,
               failed_windows=last.failed_windows, language=last.document_language,
               stalled=getattr(last, "stalled_windows", 0),
               window_size_fallback=int(getattr(last, "window_size_fallback", 0)),
               pages=int(getattr(last, "pages", 0)),
               page_info_missing=int(getattr(last, "page_info_missing", 0)),
               window_failures=list(getattr(last, "window_failures", []) or []),
               window_stats=list(getattr(last, "window_stats", []) or []),
               progress={key: getattr(last, key, 0) for key in PROGRESS_LINE},
               dropped=list(getattr(last, "dropped_entries", []) or []),
               parts_dropped=dict(getattr(last, "reading_parts_dropped", {}) or {}),
               reasons={**(getattr(last, "unreadable_readings", {}) or {}),
                        **(getattr(last, "reading_notes", {}) or {}),
                        "meter_inferred": int(getattr(last, "reading_meter_inferred", 0)),
                        **{f"kind_folded_{c}": int(n)
                           for c, n in (getattr(last, "kind_folded", {}) or {}).items()}})


def make_baseline(prompts: dict):
    """The old arm: the system prompt of origin/main, swapped in for ONE call
    over the first 12,000 characters; same client, same options, same parser."""

    async def baseline(text_: str, lang: str) -> Arm:
        from services.prompt_manager import prompt_manager
        from utils.config import settings

        S, client, extractor = _counting_extractor()
        original = prompt_manager.get

        def old_prompt(file, key, default="", lang=None, **kwargs):
            if file == "schicht_a_extraction" and key == "system":
                return (prompts.get(lang or "de") or prompts["de"])["system"]
            return original(file, key, default=default, lang=lang, **kwargs)

        model = settings.schicht_a_extraction_model or settings.ollama_chat_model or settings.ollama_model
        facts, error = [], None
        prompt_manager.get = old_prompt
        try:
            payload = await extractor._call_llm(text_[:S._FALLBACK_WINDOW_CHARS], lang=lang, model=model)
            facts = S._facts_from_payload(payload)
        except Exception as exc:
            error = error_class(exc)
        finally:
            prompt_manager.get = original
        return Arm(facts=facts, calls=client.calls, error=error, windows=1,
                   stalled=getattr(extractor.last_run, "stalled_windows", 0))

    return baseline


async def window_counter(out: Out, *, probe: bool):
    """`count_windows(text, pages)` for the script's own call budget, at the window
    size the extractor will use (asked once; the extractor asks again per
    document and counts a fallback itself). Prints the size: an integer."""
    from services import schicht_a_extractor as S
    from services.schicht_a_windowing import page_windows, split_windows

    size, fallback = S._FALLBACK_WINDOW_CHARS, True
    if probe:
        _S, _client, extractor = _counting_extractor()
        size, fallback = await extractor._window_chars(
            _model_name(), lang="de", lease_facts=False, bank_bookings=False)
    out.line("window-size", ("window_chars", size), ("window_size_fallback", int(fallback)))

    def count(text_: str, pages: list | None = None) -> int:
        if pages and any(p.strip() for p in pages):
            return len(page_windows(pages, size=size))
        return len(split_windows(text_, size=size))

    return count


def _model_name() -> str:
    from utils.config import settings

    return settings.schicht_a_extraction_model or settings.ollama_chat_model or settings.ollama_model


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--limit", type=int, default=24, help="documents to run (default 24)")
    ap.add_argument("--seed", type=int, default=20261215)
    ap.add_argument("--max-windows-total", type=int, default=120,
                    help="stop before the document that would exceed this many model calls, "
                         "both arms counted (default 120)")
    ap.add_argument("--reps", type=int, default=1,
                    help="run every selected document this many times, both arms each time (default 1)")
    ap.add_argument("--group", choices=GROUPS, help="run only this group of the selection")
    ap.add_argument("--filenames-file", type=Path,
                    help="run exactly the documents with these filenames (one per line, in this order; "
                         "doc=1 is the first line). Names are read, never printed: only match counts")
    ap.add_argument("--files-dir", type=Path,
                    help="with --filenames-file: run exactly these files of this directory (not ingested), "
                         "processed as at ingest, WITHOUT the database")
    ap.add_argument("--dry-run", action="store_true", help="group sizes and length buckets only; no model call")
    args = ap.parse_args()
    if args.reps < 1:
        ap.error("--reps must be at least 1")
    if args.files_dir and not args.filenames_file:
        ap.error("--files-dir needs --filenames-file")

    out = silence_everything()
    stage = "at-load"           # where a failure happened: a fixed word, since its message is never printed
    try:
        here = Path(__file__).resolve().parent
        sys.path.insert(0, str(here.parent / "src" / "backend"))
        drop_log_sinks()
        for header_line in HEADER:
            out.line(header_line)
        prompts = json.loads((here / "extraction-cases" / "meter-baseline-prompt.json").read_text(encoding="utf-8"))
        names = None
        if args.filenames_file:
            names = [line.strip() for line in args.filenames_file.read_text(encoding="utf-8").splitlines()
                     if line.strip()]
        if args.files_dir:
            stage = "at-files"
            forbid_sessions()
            process, detect = _processor_and_detect()
            drop_log_sinks()
            count_windows = await window_counter(out, probe=not args.dry_run)
            await run_files(out, args.files_dir, names or [], process=process, detect=detect,
                            extract=_extract, baseline=make_baseline(prompts),
                            max_windows_total=args.max_windows_total, count_windows=count_windows,
                            reps=args.reps, dry_run=args.dry_run)
            return 0
        total, chosen, docs, matches = await load(limit=args.limit, seed=args.seed,
                                                  with_text=not args.dry_run, names=names)
        drop_log_sinks()
        stage = "at-selection"
        print_selection(out, chosen, candidates=total, limit=args.limit, seed=args.seed)
        if names:
            out.line("selection", ("requested", len(names)), ("matches", *matches) if matches else ("matches", 0))
        if args.group:
            docs = [doc for doc in docs if doc.group == args.group]
            out.line("group", args.group, ("documents", len(docs)), ("reps", args.reps))
        if args.dry_run:
            out.line("dry-run", "nothing-was-called")
            return 0
        stage = "at-run"
        count_windows = await window_counter(out, probe=True)
        await run(docs, _extract, make_baseline(prompts), out,
                  max_windows_total=args.max_windows_total, count_windows=count_windows, reps=args.reps)
        return 0
    except BaseException as exc:
        out.line("run-failed", stage, ("error", error_class(exc)))
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
