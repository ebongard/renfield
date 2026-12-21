#!/usr/bin/env python3
"""Measures whether a real model honours the BANK-STATEMENT block of the Schicht-A prompt.

With `SCHICHT_A_BANK_TRANSACTIONS_ENABLED` the prompt asks, only for a bank
statement, for ONE fact of the fixed kind `buchung` per booking (signed amount,
booking/value date, counterparty, purpose); the mapping turns that into a
linkable `normalized_value` (services/bank_facts.py). Unit tests prove the
mapping. Nothing proves the MODEL does its part -- this does, on invented
statements (`bin/extraction-cases/bank-statements.json`), before the flag is
switched on anywhere.

Per fixture it runs the REAL extractor (`SchichtAExtractor._extract_llm`: real
prompt with the block, real options, real parser, one window per page, real
grounding and merge), reads the result with the real `parse_bank_facts`, and
prints

    bookings  expected bookings found (matched by booking date + signed amount) / expected
    sign      expected bookings found only with the OTHER sign (a debit read as a credit)
    party     of the bookings found: how many carry the expected counterparty
    extra     bookings nobody expected (on the negative fixture: any booking at all)
    no_norm   `buchung` facts stored without a normalized form
    drifted   facts under a booking-LIKE label that is not `buchung`
    calls     model calls of the run (= pages) and their total seconds
    keep      NON-booking fact families found / expected, and in brackets what
              the run WITHOUT the block found -- what the block must not cost

and, as a second run per fixture, the same extractor with the flag OFF: that
prompt is byte-identical to the one in production, so it is the baseline. The
non-booking facts of the two runs are compared by kind + value:

    other  =N  the same in both     -N  only without the block     +N  only with it

`-N` is a reading aid, not a verdict (labels drift between two runs of a
non-deterministic model); the number that counts is `keep`.

What this does NOT touch
------------------------
No database: `_extract_llm` builds the prompt, calls the model and maps the
answer; storing is the ingest hook's job, which this script never calls. No
document of any instance is read -- only the fixture file. Only PDF statements
are in scope (owner decision 2026-12-20); a CAMT/CSV export is not measured.

🛑 `--url` and `--model` have NO default
---------------------------------------
Point this ONLY at an endpoint its owner approved for it (see
bin/measure-extraction.py for what `--url` / `--model` mean; this script pins
the endpoint the same way). The calls of one run are strictly sequential.

    docker exec -w /<copy>/src/backend -e PYTHONPATH=/<copy>/src/backend \\
        renfield-backend python /<copy>/bin/measure-bank-facts.py \\
        --url http://<approved-endpoint>/v1 --model <model> --reps 2 \\
        --json-out /tmp/bank-facts-<model>.json

`--dry-run` builds every fixture, prints its pages and expectations and the
prompt of the first one, and calls nothing.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

PAGE_MARK = "{{PAGE}}"
BOOKING_LIKE = re.compile(r"buchung|kontobeweg|kontoumsatz|transaction|booking|umsatz", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _generated(case: dict) -> tuple[list[str], list[dict]]:
    """Pages and expected bookings of a `generate` fixture: deterministic,
    credits from the `credit` names, debits from the `debit` names."""
    gen = case["generate"]
    pages: list[str] = []
    expected: list[dict] = []
    n = 0
    for page in range(1, gen["pages"] + 1):
        lines = [gen["header"].format(page=page, pages=gen["pages"]), "",
                 "Bu-Tag  Wert    Vorgang                                        Betrag EUR"]
        for _ in range(gen["per_page"]):
            n += 1
            day = 1 + (n * 7) % 28
            credit = n % 3 != 0
            names = gen["credit"] if credit else gen["debit"]
            party = names[n % len(names)]
            euros, cents = 10 + (n * 37) % 1900, (n * 13) % 100
            printed = f"{euros:,}".replace(",", ".") + f",{cents:02d} {'H' if credit else 'S'}"
            what = "Gutschrift" if credit else "Lastschrift"
            lines.append(f"{day:02d}.{gen['month']:02d}.  {day:02d}.{gen['month']:02d}.  "
                         f"{what} {party} Ref {n:04d}".ljust(64) + printed)
            amount = Decimal(f"{euros}.{cents:02d}")
            expected.append({"date": f"{gen['year']}-{gen['month']:02d}-{day:02d}",
                             "amount": str(amount if credit else -amount), "counterparty": party})
        pages.append("\n".join(lines) + "\n")
    return pages, expected


def build_pages(case: dict) -> list[str]:
    """The fixture's page texts (a `{{PAGE}}` line starts a new page)."""
    if "generate" in case:
        return _generated(case)[0]
    pages, current = [], []
    for line in case["text"]:
        if line == PAGE_MARK:
            pages.append("\n".join(current) + "\n")
            current = []
        else:
            current.append(line)
    pages.append("\n".join(current) + "\n")
    return pages


def expected_bookings(case: dict) -> list[dict]:
    if "generate" in case:
        return _generated(case)[1]
    return list(case["expect"]["bookings"])


def _squish(text: Any) -> str:
    return re.sub(r"[^a-z0-9äöüß]", "", str(text or "").lower())


def _words(text: Any) -> str:
    """Lowercase words, separators inside a number dropped."""
    text = re.sub(r"(?<=\d)[.,](?=\d)", "", str(text or "").lower())
    return " " + " ".join(re.findall(r"[a-z0-9äöüß]+", text)) + " "


def as_rows(facts: list) -> list[dict]:
    """ExtractedFact -> the dict shape `parse_bank_facts` takes."""
    return [{"id": i, "document_id": 0, "category": f.category, "kind": f.kind, "value": f.value,
             "normalized_value": f.normalized_value, "excerpt": f.excerpt} for i, f in enumerate(facts)]


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def score(case: dict, facts: list) -> dict:
    from services.bank_facts import BOOKING_KIND, parse_bank_facts

    parsed = parse_bank_facts(as_rows(facts))
    found = list(parsed.bookings)
    hit = party_ok = wrong_sign = 0
    missing: list[str] = []
    for exp in expected_bookings(case):
        amount = Decimal(exp["amount"])
        match = next((b for b in found if str(b.booking_date) == exp["date"] and b.amount == amount), None)
        if match is None:
            if any(str(b.booking_date) == exp["date"] and b.amount == -amount for b in found):
                wrong_sign += 1
            missing.append(f"{exp['date']} {exp['amount']}")
            continue
        found.remove(match)
        hit += 1
        party_ok += _squish(exp.get("counterparty")) in _squish(match.counterparty)
    return {
        "bookings": [hit, len(expected_bookings(case))],
        "wrong_sign": wrong_sign,
        "party": party_ok,
        "missing": missing,
        "extra": [f"{b.booking_date} {b.amount}" for b in found],
        "no_norm": sum(1 for f in facts if f.kind == BOOKING_KIND and not f.normalized_value),
        "skipped": parsed.skipped,
        "drifted": sorted({f.kind for f in facts if BOOKING_LIKE.search(f.kind) and f.kind != BOOKING_KIND}),
    }


def score_keep(case: dict, facts: list) -> dict:
    """Which NON-booking fact families a run yielded (any value variant as
    whole words in the value, the normalized value or the amount)."""
    from services.bank_facts import BOOKING_KIND

    rest = [f for f in facts if f.kind != BOOKING_KIND]
    missing = []
    for family in case.get("keep", []):
        labels = [_squish(label) for label in family["label"]]
        wanted = [_words(v) for v in family["value"]]
        if not any((not labels or any(label in _squish(f.kind) for label in labels))
                   and any(w in _words(part) for w in wanted
                           for part in (f.value, f.normalized_value, getattr(f, "amount_value", None)))
                   for f in rest):
            missing.append(family["family"])
    total = len(case.get("keep", []))
    return {"found": total - len(missing), "expected": total, "missing": missing}


def other_facts(facts: list) -> set[tuple[str, str]]:
    """Non-booking facts as (kind, squished value); obligations by kind + date."""
    out = set()
    for f in facts:
        if BOOKING_LIKE.search(f.kind):
            continue
        if f.category == "obligation":
            out.add((f.kind, str(f.obligation_date)))
        else:
            out.add((f.kind, _squish(f.normalized_value or f.value)))
    return out


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


async def run_extractor(case: dict, pages: list[str], recorder, *, block: bool) -> dict:
    """The real extractor over the fixture's pages, the block on or off."""
    from services.schicht_a_extractor import SchichtAExtractor
    from utils.config import settings

    recorder.reset()
    before = settings.schicht_a_bank_transactions_enabled
    settings.schicht_a_bank_transactions_enabled = block
    extractor = SchichtAExtractor(llm_client=recorder)
    try:
        facts = await extractor._extract_llm("\n".join(pages), lang=case["prompt_lang"], pages=pages)
        error = None
    except Exception as exc:
        facts, error = [], f"{type(exc).__name__}: {exc}"
    finally:
        settings.schicht_a_bank_transactions_enabled = before
    run = extractor.last_run
    return {"facts": facts, "error": error, "calls": len(recorder.calls), "seconds": recorder.latency,
            "language": run.document_language if run else None,
            "failed_windows": run.failed_windows if run else 0,
            "stalled_windows": run.stalled_windows if run else 0,
            "bookings": run.bookings if run else 0,
            "unreadable_bookings": dict(run.unreadable_bookings) if run else {},
            "booking_parts_dropped": dict(run.booking_parts_dropped) if run else {},
            "booking_notes": dict(run.booking_notes) if run else {},
            "booking_kind_folded": dict(run.booking_kind_folded) if run else {},
            "dropped_ungrounded": dict(run.dropped_ungrounded) if run else {},
            "raw": [c["raw"] for c in recorder.calls]}


def _dump(facts: list) -> list[dict]:
    return [{"category": f.category, "kind": f.kind, "value": f.value,
             "normalized_value": f.normalized_value,
             "amount_value": str(f.amount_value) if f.amount_value is not None else None}
            for f in facts]


def _pair(pair: list[int]) -> str:
    return f"{pair[0]}/{pair[1]}"


def _notes_for(case: dict, rep: int, verdict: dict, current: dict) -> list[str]:
    notes = []
    tag = f"{case['id']} rep {rep}"
    if case.get("negative") and verdict["extra"]:
        notes.append(f"{tag}: 🛑 NOT a statement, yet {len(verdict['extra'])} booking(s) came back")
    for key, label in (("missing", "booking NOT found"), ("drifted", "drifted label")):
        if verdict[key]:
            notes.append(f"{tag}: {label}: {verdict[key][:12]}"
                         + (f" (+{len(verdict[key]) - 12} more)" if len(verdict[key]) > 12 else ""))
    if verdict["wrong_sign"]:
        notes.append(f"{tag}: 🛑 {verdict['wrong_sign']} booking(s) found with the WRONG sign")
    if verdict["extra"] and not case.get("negative"):
        notes.append(f"{tag}: booking(s) nobody expected: {verdict['extra'][:12]}")
    if current["error"]:
        notes.append(f"{tag}: 🛑 run failed: {current['error']}")
    if current["failed_windows"]:
        notes.append(f"{tag}: {current['failed_windows']} page(s) failed")
    if current["stalled_windows"]:
        notes.append(f"{tag}: {current['stalled_windows']} page answer(s) looped and were stopped")
    for key in ("unreadable_bookings", "booking_parts_dropped", "booking_notes", "booking_kind_folded"):
        if current[key]:
            notes.append(f"{tag}: {key}: {current[key]}")
    return notes


async def main() -> int:
    from _llm_quality_bench import (
        Recorder,
        add_endpoint_args,
        endpoint_banner,
        pin_endpoint,
        print_messages,
        quiet_backend_logs,
        write_json_out,
    )

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_endpoint_args(ap, required=True)
    ap.add_argument("--cases", default=str(ROOT / "bin" / "extraction-cases" / "bank-statements.json"))
    ap.add_argument("--case", action="append", help="only this fixture id (repeatable)")
    ap.add_argument("--no-baseline", action="store_true", help="skip the run with the block switched off")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.dry_run and not (args.url and args.model):
        ap.error("--url and --model are both required (or use --dry-run)")

    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]
    if args.case:
        cases = [c for c in cases if c["id"] in args.case]
    if not cases:
        sys.exit("no case selected")

    quiet_backend_logs(args.verbose)
    style = pin_endpoint(None if args.dry_run else args.url, args.model or "dry-run")
    from utils.llm_client import get_default_client

    recorder = Recorder(None if args.dry_run else get_default_client(),
                        dry_reply='{"obligations": [], "facts": []}', timeout=args.timeout)

    if args.dry_run:
        for index, case in enumerate(cases):
            pages = build_pages(case)
            run = await run_extractor(case, pages, recorder, block=True)
            print(f"{case['id']}: {len(pages)} page(s) {[len(p) for p in pages]} chars, {run['calls']} call(s) "
                  f"-- expects {len(expected_bookings(case))} booking(s), "
                  f"{len(case.get('keep', []))} non-booking famil(ies) to keep"
                  + (" (NOT a statement)" if case.get("negative") else ""))
            if index == 0:
                print_messages(f"{case['id']} (prompt language {case['prompt_lang']})", recorder.snapshot())
        print("nothing was called")
        return 0

    print(endpoint_banner(args.url, args.model, style))
    print("EXTRACT ONLY -- real prompt with the bank-statement block, options, parser, one window per "
          "page, grounding and merge; nothing is stored, no database is opened, every statement is "
          "invented.\n")
    print(f"{'fixture':26} {'rep':>3} {'bookings':>9} {'sign':>4} {'party':>5} {'extra':>5} {'no_norm':>7} "
          f"{'drifted':>7} {'calls':>5} {'sec':>6} {'keep':>10}  other")
    jobs: list[dict] = []
    notes: list[str] = []
    for case in cases:
        pages = build_pages(case)
        for rep in range(1, args.reps + 1):
            current = await run_extractor(case, pages, recorder, block=True)
            verdict = score(case, current["facts"])
            kept = score_keep(case, current["facts"])
            verdict["keep"] = kept
            keep = f"{kept['found']}/{kept['expected']}"
            if kept["missing"]:
                notes.append(f"{case['id']} rep {rep}: 🛑 NON-booking family NOT found: {kept['missing']}")
            other, base = "-", None
            if not args.no_baseline:
                base = await run_extractor(case, pages, recorder, block=False)
                kept_before = score_keep(case, base["facts"])
                verdict["keep_baseline"] = kept_before
                keep += f" (off {kept_before['found']})"
                now, before = other_facts(current["facts"]), other_facts(base["facts"])
                other = f"={len(now & before)} -{len(before - now)} +{len(now - before)}"
                if before - now:
                    notes.append(f"{case['id']} rep {rep}: only WITHOUT the block: "
                                 f"{sorted(k for k, _ in before - now)}")
                if base["error"]:
                    notes.append(f"{case['id']} rep {rep}: run without the block failed: {base['error']}")
            print(f"{case['id'][:26]:26} {rep:>3} {_pair(verdict['bookings']):>9} {verdict['wrong_sign']:>4} "
                  f"{verdict['party']:>5} {len(verdict['extra']):>5} {verdict['no_norm']:>7} "
                  f"{len(verdict['drifted']):>7} {current['calls']:>5} {current['seconds']:6.1f} "
                  f"{keep:>10}  {other}")
            notes.extend(_notes_for(case, rep, verdict, current))
            jobs.append({
                "case": case["id"], "rep": rep, "pages": len(pages), "verdict": verdict,
                "current": {**{k: v for k, v in current.items() if k != "facts"},
                            "facts": _dump(current["facts"])},
                "baseline": None if base is None else {
                    **{k: v for k, v in base.items() if k != "facts"}, "facts": _dump(base["facts"])},
            })
    write_json_out(args.json_out, {"bench": "bank-facts", "model": args.model, "url": args.url,
                                   "url_style": style, "reps": args.reps, "complete": True}, jobs)
    if notes:
        print("\nnotes:")
        for note in notes:
            print(f"  {note}")
    print("\nNot measured here: real statements, scanned (OCR) statements, CAMT/CSV exports (out of scope).")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
