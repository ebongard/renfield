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

What the numbers mean
---------------------
Per document: group (A = has a stored meter-like fact, B = longest texts over
12,000 characters, C = random others), length bucket, windows, failed windows,
stated language, seconds; meters, readings, readings with / without normalized
form, readings whose meter is one of the document's meter-number facts.

GROUNDING is the correctness proxy: meter ids and printed reading values that
occur verbatim in the document text (whitespace and case ignored), and reading
dates that occur as ISO or dd.mm.yyyy. A date printed any other way ("1 March
2024") counts as not found -- read `dates` as a lower bound.

AGREEMENT: stored meter-number facts, how many the new run found again, how
many new meter ids are not stored; and per family the number of stored facts
against new ones. Stored facts are those with `source = 'llm'`: produced by the
OLD prompt at ingest over the first 12,000 characters, so a long document
legitimately gains facts now.
"""
from __future__ import annotations

import argparse
import asyncio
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
GROUPS = ("A", "B", "C")

HEADER = (
    "measure-meter-facts-live: the extractor of this checkout over real documents; nothing is stored",
    "output rule: integers, booleans, fixed strings, language codes, fact families, exception class names",
    "groups: A = has a stored meter-like fact, B = longest texts over 12,000 chars, C = random others",
    "stored = facts with source llm: the OLD prompt at ingest over the first 12,000 chars; "
    "a long document gains facts now",
    "grounded = occurs verbatim in the document text (whitespace and case ignored); "
    "dates as ISO or dd.mm.yyyy only, a lower bound",
    "text = the stored top-level chunks joined (document_text); the ingest hook saw the processor's field_text",
)
KEYS = (
    "doc", "group", "len", "windows", "failed", "lang", "sec", "error", "meters", "readings", "norm",
    "no_norm", "own_meter", "grounded_meters", "grounded_values", "dates_found", "dates_stated",
    "stored_meters", "refound", "new_ids", "families_new_below_stored", "documents", "selected",
    "candidates", "not_run", "windows_used", "budget", "limit", "seed",
    "ungrounded_meters", "ungrounded_readings",
)
WORDS = (
    "none", "other", "total", "overall", "dry-run", "families", "stored-new", "DECIDES", "empty-text",
    "window-budget-reached", "model-calls", "selection", "buckets", "run-failed", "|", "per-group",
    "nothing-was-called", "done", "at-load", "at-selection", "at-run",
)
FIXED = frozenset(HEADER + KEYS + WORDS + FAMILIES + BUCKETS + GROUPS) | LANGUAGES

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
    name = type(exc).__name__
    return _ErrorName(name if _CLASS_NAME.match(name) else "Exception")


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


def _meter_key(fact: Any) -> str:
    return _ws(getattr(fact, "normalized_value", None) or getattr(fact, "value", None))


def measure(text: str, facts: list, stored: list) -> dict[str, Any]:
    """Counts only. `facts` = what the run yielded, `stored` = the LLM facts the
    document holds today; both duck-typed on category / kind / value /
    normalized_value."""
    from services.meter_facts import METER_NUMBER_KIND, METER_READING_KIND, parse_meter_facts

    haystack = _ws(text)
    rows = [{"id": i, "document_id": 0, "category": f.category, "kind": f.kind, "value": f.value,
             "normalized_value": f.normalized_value} for i, f in enumerate(facts)]
    parsed = parse_meter_facts(rows)
    number_facts = [f for f in facts if f.kind == METER_NUMBER_KIND]
    reading_facts = [f for f in facts if f.kind == METER_READING_KIND]
    meter_ids = {_meter_key(f) for f in number_facts} - {""}
    dated = [r for r in parsed.readings if r.reading_date is not None]
    stored_ids = {_meter_key(f) for f in stored if family(f.category, f.kind) == "zaehlernummer"} - {""}

    new_families = dict.fromkeys(FAMILIES, 0)
    old_families = dict.fromkeys(FAMILIES, 0)
    for f in facts:
        new_families[family(f.category, f.kind)] += 1
    for f in stored:
        old_families[family(f.category, f.kind)] += 1

    grounded_meters = sum(1 for key in meter_ids if key in haystack)
    grounded_values = sum(1 for f in reading_facts if _ws(f.value) and _ws(f.value) in haystack)
    return {
        "meters": len(meter_ids),
        "readings": len(reading_facts),
        "norm": len(parsed.readings),
        "no_norm": len(reading_facts) - len(parsed.readings),
        "own_meter": sum(1 for r in parsed.readings if r.meter_id and _ws(r.meter_id) in meter_ids),
        "grounded_meters": grounded_meters,
        "grounded_values": grounded_values,
        "dates_found": sum(1 for r in dated if r.reading_date.isoformat() in haystack
                           or r.reading_date.strftime("%d.%m.%Y") in haystack),
        "dates_stated": len(dated),
        "stored_meters": len(stored_ids),
        "refound": len(stored_ids & meter_ids),
        "new_ids": len(meter_ids - stored_ids),
        "ungrounded_meters": len(meter_ids) - grounded_meters,
        "ungrounded_readings": len(reading_facts) - grounded_values,
        "families_new_below_stored": sum(1 for name in NON_METER_FAMILIES
                                         if new_families[name] < old_families[name]),
        "new_families": new_families,
        "old_families": old_families,
    }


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
    lang: str = "de"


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

SUMMED = ("windows", "failed", "sec", "meters", "readings", "norm", "no_norm", "own_meter",
          "grounded_meters", "grounded_values", "dates_found", "dates_stated", "stored_meters",
          "refound", "new_ids", "ungrounded_meters", "ungrounded_readings", "families_new_below_stored")


def print_selection(out: Out, chosen: list[tuple[Any, str]], *, candidates: int, limit: int, seed: int) -> None:
    out.line("selection", ("candidates", candidates), ("selected", len(chosen)), ("limit", limit), ("seed", seed))
    for group in GROUPS:
        sizes = [c.chars for c, g in chosen if g == group]
        out.line("group", group, ("documents", len(sizes)), "buckets",
                 *[(name, sum(1 for chars in sizes if bucket(chars) == name)) for name in BUCKETS])


def _print_totals(out: Out, label: tuple, rows: list[dict]) -> None:
    out.line("total", *label, ("documents", len(rows)),
             *[(key, sum(row[key] for row in rows)) for key in SUMMED])
    out.line("total", *label, "families", "stored-new",
             *[(name, sum(row["old_families"][name] for row in rows),
                sum(row["new_families"][name] for row in rows)) for name in FAMILIES])


async def run(docs: list[Doc], extract, out: Out, *, max_windows_total: int, count_windows) -> None:
    """One document after the other, one model call after the other.
    `extract(text, lang)` -> object with facts, windows, failed_windows,
    language, seconds, error (an `error_class` or None)."""
    rows: list[tuple[str, dict]] = []
    used = 0
    for number, doc in enumerate(docs, start=1):
        if not doc.text.strip():
            out.line(("doc", number), ("group", doc.group), ("len", bucket(doc.chars)), "empty-text")
            continue
        needed = count_windows(doc.text)
        if used + needed > max_windows_total:
            out.line("window-budget-reached", ("windows_used", used), ("budget", max_windows_total),
                     ("not_run", len(docs) - number + 1))
            break
        used += needed
        try:
            result = await extract(doc.text, doc.lang)
            row = measure(doc.text, list(result.facts), doc.stored)
        except Exception as exc:
            out.line(("doc", number), ("group", doc.group), ("len", bucket(doc.chars)),
                     "run-failed", ("error", error_class(exc)))
            continue
        row.update(windows=int(result.windows), failed=int(result.failed_windows),
                   sec=round(result.seconds))
        rows.append((doc.group, row))
        out.line(("doc", number), ("group", doc.group), ("len", bucket(len(doc.text))),
                 ("windows", row["windows"]), ("failed", row["failed"]),
                 ("lang", language(result.language)), ("sec", row["sec"]),
                 ("error", result.error if result.error is not None else "none"))
        out.line("|", *[(key, row[key]) for key in SUMMED[3:]])
        out.line("|", "families", "stored-new",
                 *[(name, row["old_families"][name], row["new_families"][name]) for name in FAMILIES])
    out.line("per-group")
    for group in GROUPS:
        _print_totals(out, (("group", group),), [row for g, row in rows if g == group])
    everything = [row for _g, row in rows]
    _print_totals(out, ("overall",), everything)
    out.line("model-calls", ("windows_used", used), ("budget", max_windows_total))
    out.line("DECIDES", *[(key, sum(row[key] for row in everything))
                          for key in ("ungrounded_meters", "ungrounded_readings", "families_new_below_stored")])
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


async def load(*, limit: int, seed: int, with_text: bool) -> tuple[int, list[tuple[Candidate, str]], list[Doc]]:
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
    return len(candidates), chosen, docs


async def _extract(text_: str, lang: str):
    from services.schicht_a_extractor import SchichtAExtractor

    extractor = SchichtAExtractor()
    started = time.perf_counter()
    error = None
    try:
        facts = await extractor._extract_llm(text_, lang=lang)
    except Exception as exc:
        facts, error = [], error_class(exc)
    last = extractor.last_run
    return SimpleNamespace(facts=facts, windows=last.windows, failed_windows=last.failed_windows,
                           language=last.document_language, seconds=time.perf_counter() - started, error=error)


def _count_windows(text_: str) -> int:
    from services import schicht_a_extractor as S
    from services.schicht_a_windowing import split_windows

    return len(split_windows(text_, size=S._MAX_DOC_CHARS, overlap=S._WINDOW_OVERLAP_CHARS,
                             max_windows=S._MAX_WINDOWS)[0])


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--limit", type=int, default=24, help="documents to run (default 24)")
    ap.add_argument("--seed", type=int, default=20261215)
    ap.add_argument("--max-windows-total", type=int, default=60,
                    help="stop before the document that would exceed this many model calls (default 60)")
    ap.add_argument("--dry-run", action="store_true", help="group sizes and length buckets only; no model call")
    args = ap.parse_args()

    out = silence_everything()
    stage = "at-load"           # where a failure happened: a fixed word, since its message is never printed
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "backend"))
        drop_log_sinks()
        for header_line in HEADER:
            out.line(header_line)
        total, chosen, docs = await load(limit=args.limit, seed=args.seed, with_text=not args.dry_run)
        drop_log_sinks()
        stage = "at-selection"
        print_selection(out, chosen, candidates=total, limit=args.limit, seed=args.seed)
        if args.dry_run:
            out.line("dry-run", "nothing-was-called")
            return 0
        stage = "at-run"
        await run(docs, _extract, out, max_windows_total=args.max_windows_total, count_windows=_count_windows)
        return 0
    except BaseException as exc:
        out.line("run-failed", stage, ("error", error_class(exc)))
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
