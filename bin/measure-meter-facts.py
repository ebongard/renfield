#!/usr/bin/env python3
"""Measures whether a real model honours the METER block of the Schicht-A prompt.

The prompt asks for two fixed kinds (`zaehlernummer`, `zaehlerstand`), extra
keys on a reading and the language of the document; the mapping turns that into
a linkable `normalized_value` (services/meter_facts.py), and a text longer than
one window is read in several calls (services/schicht_a_windowing.py). Unit
tests prove the mapping and the windows. Nothing proves the MODEL does its
part -- this does, on invented documents (`bin/extraction-cases/meter-documents.json`).

Per fixture it runs the REAL extractor (`SchichtAExtractor._extract_llm`: real
prompt, real options and thinking switch, real parser, real windows, real
merge), reads the result with the real `parse_meter_facts`, and prints

    meters      expected meters found / expected, and meters nobody expected
    readings    expected readings found (matched by meter + value)
    date role unit   of the readings found: how many carry the expected one
    extra       readings nobody expected
    no_norm     `zaehlerstand` facts stored without a normalized form
    drifted     facts under a meter-LIKE label that is not one of the two
    lang        the document language the model stated (expected in brackets)
    calls       model calls of the run (= windows) and their total seconds
    keep        NON-meter fact families found / expected (the fixture's `keep`:
                consumption per medium and per meter on a meter exchange,
                unit and base price where printed,
                total amount, date, issuer), and in brackets how many the OLD
                prompt found in its run -- what the meter block must not cost;
                a trailing `!` when a family that names its convention label
                (`kind`) was found only under another label (listed below)

and, as a second run per fixture, what `origin/main` did: the OLD system prompt
(a copy kept for this comparison only, `bin/extraction-cases/meter-baseline-prompt.json`),
ONE call over the first 12,000 characters. The non-meter facts of the two runs
are compared by kind + value:

    other  =N  the same in both     -N  only with the old prompt    +N  only now

`-N` is a reading aid, not a verdict: labels drift between two runs of a
non-deterministic model (`kosten_strom` / `gesamtbetrag_strom`), so the number
that counts is `keep`. A first run lost every consumption fact while `other`
looked like noise. A long fixture gains facts simply because its end is read
now (the old prompt cannot find a family printed behind 12,000 characters).

What this does NOT touch
------------------------
No database: `_extract_llm` builds the prompt, calls the model and maps the
answer. Storing is the ingest hook's job (`schicht_a_post_document_ingest_hook`),
which this script never calls, and `parse_meter_facts` takes facts and queries
nothing. No document of any instance is read -- only the fixture file.

🛑 `--url` and `--model` have NO default
---------------------------------------
Point this ONLY at an endpoint its owner approved for it (see
bin/measure-extraction.py for what `--url` / `--model` mean; this script pins
the endpoint the same way). The calls of one run are strictly sequential.

    docker exec -w /<copy>/src/backend -e PYTHONPATH=/<copy>/src/backend \\
        renfield-backend python /<copy>/bin/measure-meter-facts.py \\
        --url http://<approved-endpoint>/v1 --model <model> --reps 2 \\
        --json-out /tmp/meter-facts-<model>.json

`--dry-run` builds every fixture, prints its length, the windows it is cut
into and the prompt of the first one, and calls nothing.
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

FILLER_MARK = "{{FILLER}}"
METER_LIKE = re.compile(r"zaehler|zähler|ablesung|meter|marktlokation", re.IGNORECASE)


def build_text(case: dict) -> str:
    """The fixture text; `{{FILLER}}` becomes numbered sections until the text
    in front of it has the length the fixture asks for."""
    lines: list[str] = []
    for line in case["text"]:
        if line != FILLER_MARK:
            lines.append(line)
            continue
        filler = case["filler"]
        sentences, number = filler["sentences"], 0
        while len("\n".join(lines)) < filler["min_chars_before"]:
            number += 1
            body = " ".join(sentences[(number + k) % len(sentences)] for k in range(3))
            lines += [f"{number}. Erläuterung", body, ""]
    return "\n".join(lines) + "\n"


def _squish(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def as_rows(facts: list) -> list[dict]:
    """ExtractedFact -> the dict shape `parse_meter_facts` takes."""
    return [{"id": i, "document_id": 0, "category": f.category, "kind": f.kind, "value": f.value,
             "normalized_value": f.normalized_value} for i, f in enumerate(facts)]


def other_facts(facts: list) -> set[tuple[str, str]]:
    """Non-meter facts as (kind, squished value). Obligations by kind + date,
    because their value is an excerpt the model cuts differently every time."""
    out = set()
    for f in facts:
        if METER_LIKE.search(f.kind):
            continue
        if f.category == "obligation":
            out.add((f.kind, str(f.obligation_date)))
        else:
            out.add((f.kind, _squish(f.normalized_value or f.value)))
    return out


def _words(text: Any) -> str:
    """Lowercase words, separators inside a number dropped: `3.432,0 kWh` and
    `3432,0kWh` both read ` 34320 kwh `."""
    text = re.sub(r"(?<=\d)[.,](?=\d)", "", str(text or "").lower())
    text = re.sub(r"(?<=\d)(?=[a-zäöüß])", " ", text)
    return " " + " ".join(re.findall(r"[a-z0-9äöüß]+", text)) + " "


def score_keep(case: dict, facts: list) -> dict:
    """Which of the fixture's NON-meter fact families a run yielded. Lenient on
    purpose: any of the label substrings in the kind, any of the value variants
    as whole words in the value, the normalized value or the amount.

    A family that names an exact ``kind`` (the prompt's convention label) is
    also checked strictly: found, but under none of the facts carrying that
    kind, it lands in ``misnamed`` with the kinds it came under -- a swapped
    `_alt` / `_neu` or a `gesamtverbrauch` still counts as found, so values
    and labels are reported apart."""
    from services.meter_facts import METER_NUMBER_KIND, METER_READING_KIND

    rest = [f for f in facts if f.kind not in (METER_NUMBER_KIND, METER_READING_KIND)]
    missing: list[str] = []
    misnamed: list[str] = []
    for family in case.get("keep", []):
        labels = [_squish(label) for label in family["label"]]
        wanted = [_words(value) for value in family["value"]]
        hits = [
            f for f in rest
            if (not labels or any(label in _squish(f.kind) for label in labels))
            and any(want in _words(part) for want in wanted
                    for part in (f.value, f.normalized_value, getattr(f, "amount_value", None)))]
        if not hits:
            missing.append(family["family"])
        elif family.get("kind") and all(f.kind != family["kind"] for f in hits):
            misnamed.append(f"{family['family']}: {', '.join(sorted({f.kind for f in hits}))}"
                            f" (expected {family['kind']})")
    total = len(case.get("keep", []))
    return {"found": total - len(missing), "expected": total, "missing": missing,
            "misnamed": misnamed}


def score(case: dict, facts: list) -> dict:
    from services.meter_facts import METER_NUMBER_KIND, METER_READING_KIND, parse_meter_facts

    expect = case["expect"]
    parsed = parse_meter_facts(as_rows(facts))
    found_meters = {m.meter_id.casefold() for m in parsed.meters}
    want_meters = {m.casefold() for m in expect["meters"]}
    readings = list(parsed.readings)
    hit = date_ok = role_ok = unit_ok = 0
    missing: list[str] = []
    for exp in expect["readings"]:
        match = next((r for r in readings
                      if (r.meter_id or "").casefold() == exp["meter"].casefold()
                      and r.value == Decimal(exp["value"])), None)
        if match is None:
            missing.append(f"{exp['meter']} {exp['value']}")
            continue
        readings.remove(match)
        hit += 1
        date_ok += str(match.reading_date) == exp["date"]
        role_ok += match.role == exp["role"]
        unit_ok += (match.unit or "").casefold() == exp["unit"].casefold()
    return {
        "meters": [len(found_meters & want_meters), len(want_meters)],
        "meters_unexpected": sorted(found_meters - want_meters),
        "readings": [hit, len(expect["readings"])],
        "date": date_ok, "role": role_ok, "unit": unit_ok,
        "missing": missing,
        "extra": [f"{r.meter_id} {r.value} {r.role} {r.reading_date}" for r in readings],
        "no_norm": sum(1 for f in facts if f.kind == METER_READING_KIND and not f.normalized_value),
        "skipped": parsed.skipped,
        "drifted": sorted({f.kind for f in facts if METER_LIKE.search(f.kind)
                           and f.kind not in (METER_NUMBER_KIND, METER_READING_KIND)}),
    }


async def run_current(case: dict, text: str, recorder) -> dict:
    """The extractor as it is: windows, meter block, document language."""
    from services.schicht_a_extractor import SchichtAExtractor

    recorder.reset()
    extractor = SchichtAExtractor(llm_client=recorder)
    try:
        # Fixtures carry no page info: the counted fallback cut (page_info_missing).
        facts = await extractor._extract_llm(text, lang=case["prompt_lang"], pages=None)
        error = None
    except Exception as exc:
        facts, error = [], f"{type(exc).__name__}: {exc}"
    run = extractor.last_run
    return {"facts": facts, "error": error, "calls": len(recorder.calls),
            "seconds": recorder.latency, "language": run.document_language,
            "failed_windows": run.failed_windows, "stalled_windows": run.stalled_windows,
            "window_chars": run.window_chars, "window_size_fallback": run.window_size_fallback,
            "reading_meter_inferred": run.reading_meter_inferred,
            "kind_folded": dict(run.kind_folded),
            "fallback_resplit_windows": run.fallback_resplit_windows,
            "duplicates": run.duplicates, "kept": len(facts),
            "dropped_ungrounded": dict(run.dropped_ungrounded),
            "reading_parts_dropped": dict(run.reading_parts_dropped),
            "raw": [c["raw"] for c in recorder.calls]}


async def run_baseline(case: dict, text: str, recorder, baseline: dict) -> dict:
    """What origin/main did: the old system prompt, one call, the first 12,000
    characters. The old prompt is swapped in for this call only."""
    from services import schicht_a_extractor as S
    from services.prompt_manager import prompt_manager
    from utils.config import settings

    original = prompt_manager.get

    def old_prompt(file, key, default="", lang=None, **kwargs):
        if file == "schicht_a_extraction" and key == "system":
            return baseline[lang or "de"]["system"]
        return original(file, key, default=default, lang=lang, **kwargs)

    recorder.reset()
    extractor = S.SchichtAExtractor(llm_client=recorder)
    model = settings.schicht_a_extraction_model or settings.ollama_chat_model or settings.ollama_model
    prompt_manager.get = old_prompt
    try:
        payload = await extractor._call_llm(text[:S._FALLBACK_WINDOW_CHARS], lang=case["prompt_lang"], model=model)
        facts, error = S._facts_from_payload(payload), None
    except Exception as exc:
        facts, error = [], f"{type(exc).__name__}: {exc}"
    finally:
        prompt_manager.get = original
    return {"facts": facts, "error": error, "seconds": recorder.latency,
            "raw": [c["raw"] for c in recorder.calls]}


def _dump(facts: list) -> list[dict]:
    return [{"category": f.category, "kind": f.kind, "value": f.value,
             "normalized_value": f.normalized_value,
             "obligation_date": str(f.obligation_date) if f.obligation_date else None,
             "amount_value": str(f.amount_value) if f.amount_value is not None else None}
            for f in facts]


def _pair(pair: list[int]) -> str:
    return f"{pair[0]}/{pair[1]}"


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
    ap.add_argument("--cases", default=str(ROOT / "bin" / "extraction-cases" / "meter-documents.json"))
    ap.add_argument("--baseline", default=str(ROOT / "bin" / "extraction-cases" / "meter-baseline-prompt.json"),
                    help="the old system prompt, for the comparison run only")
    ap.add_argument("--case", action="append", help="only this fixture id (repeatable)")
    ap.add_argument("--no-baseline", action="store_true", help="skip the comparison run with the old prompt")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.dry_run and not (args.url and args.model):
        ap.error("--url and --model are both required (or use --dry-run)")

    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]
    if args.case:
        cases = [c for c in cases if c["id"] in args.case]
    if not cases:
        sys.exit("no case selected")
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))

    quiet_backend_logs(args.verbose)
    style = pin_endpoint(None if args.dry_run else args.url, args.model or "dry-run")
    from services import schicht_a_extractor as S
    from services.schicht_a_windowing import split_windows
    from utils.llm_client import get_default_client

    recorder = Recorder(None if args.dry_run else get_default_client(),
                        dry_reply='{"obligations": [], "facts": []}', timeout=args.timeout)

    if args.dry_run:
        for index, case in enumerate(cases):
            text = build_text(case)
            windows = split_windows(text, size=S._FALLBACK_WINDOW_CHARS)
            run = await run_current(case, text, recorder)
            print(f"{case['id']}: {len(text)} chars, {len(windows)} window(s) "
                  f"{[len(w) for w in windows]} at the fallback size, {run['calls']} call(s) "
                  f"-- expects {len(case['expect']['meters'])} meter(s), "
                  f"{len(case['expect']['readings'])} reading(s), "
                  f"{len(case.get('keep', []))} non-meter famil(ies) to keep")
            if index == 0:
                print_messages(f"{case['id']} (prompt language {case['prompt_lang']})", recorder.snapshot())
        print("nothing was called")
        return 0

    print(endpoint_banner(args.url, args.model, style))
    print("EXTRACT ONLY -- real prompt, options, parser, windows and merge; nothing is stored, "
          "no database is opened, every document is invented.\n")
    header = (f"{'fixture':34} {'rep':>3} {'meters':>6} {'readings':>8} {'date':>4} {'role':>4} {'unit':>4} "
              f"{'extra':>5} {'no_norm':>7} {'drifted':>7} {'lang':>8} {'calls':>5} {'sec':>6} {'keep':>11}  other")
    print(header)
    jobs: list[dict] = []
    notes: list[str] = []
    for case in cases:
        text = build_text(case)
        for rep in range(1, args.reps + 1):
            current = await run_current(case, text, recorder)
            verdict = score(case, current["facts"])
            kept = score_keep(case, current["facts"])
            verdict["keep"] = kept
            keep = f"{kept['found']}/{kept['expected']}"
            if kept["missing"]:
                notes.append(f"{case['id']} rep {rep}: 🛑 NON-meter family NOT found: {kept['missing']}")
            if kept["misnamed"]:
                keep += " !"
                notes.append(f"{case['id']} rep {rep}: found, but NOT under the convention label: "
                             f"{kept['misnamed']}")
            other = "-"
            base = None
            if not args.no_baseline:
                base = await run_baseline(case, text, recorder, baseline)
                kept_before = score_keep(case, base["facts"])
                verdict["keep_baseline"] = kept_before
                keep += f" (old {kept_before['found']})"
                if kept_before["missing"]:
                    notes.append(f"{case['id']} rep {rep}: the OLD prompt did not find: {kept_before['missing']}")
                now, before = other_facts(current["facts"]), other_facts(base["facts"])
                other = f"={len(now & before)} -{len(before - now)} +{len(now - before)}"
                if before - now:
                    notes.append(f"{case['id']} rep {rep}: only with the OLD prompt: "
                                 f"{sorted(k for k, _ in before - now)}")
                if now - before:
                    notes.append(f"{case['id']} rep {rep}: only NOW: {sorted(k for k, _ in now - before)}")
                if base["error"]:
                    notes.append(f"{case['id']} rep {rep}: baseline run failed: {base['error']}")
            stated = current["language"] or "-"
            print(f"{case['id'][:34]:34} {rep:>3} {_pair(verdict['meters']):>6} "
                  f"{_pair(verdict['readings']):>8} {verdict['date']:>4} {verdict['role']:>4} "
                  f"{verdict['unit']:>4} {len(verdict['extra']):>5} {verdict['no_norm']:>7} "
                  f"{len(verdict['drifted']):>7} {stated + '(' + case['expect']['document_language'] + ')':>8} "
                  f"{current['calls']:>5} {current['seconds']:6.1f} {keep:>11}  {other}")
            for key, label in (("missing", "reading NOT found"), ("extra", "reading nobody expected"),
                               ("meters_unexpected", "meter nobody expected"), ("drifted", "drifted label")):
                if verdict[key]:
                    notes.append(f"{case['id']} rep {rep}: {label}: {verdict[key]}")
            if current["error"]:
                notes.append(f"{case['id']} rep {rep}: 🛑 run failed: {current['error']}")
            if current["failed_windows"]:
                notes.append(f"{case['id']} rep {rep}: {current['failed_windows']} window(s) failed")
            if current["stalled_windows"]:
                notes.append(f"{case['id']} rep {rep}: {current['stalled_windows']} window answer(s) looped "
                             f"and were stopped (entries before the loop kept)")
            if current["dropped_ungrounded"] or current["reading_parts_dropped"]:
                notes.append(f"{case['id']} rep {rep}: not in the text, dropped: "
                             f"{current['dropped_ungrounded']} entries, "
                             f"{current['reading_parts_dropped']} reading parts "
                             f"(kept {current['kept']})")
            if current["window_size_fallback"]:
                notes.append(f"{case['id']} rep {rep}: the server stated no context; windows of "
                             f"{current['window_chars']} chars (fallback)")
            jobs.append({
                "case": case["id"], "rep": rep, "chars": len(text), "verdict": verdict,
                "current": {**{k: v for k, v in current.items() if k != "facts"},
                            "facts": _dump(current["facts"])},
                "baseline": None if base is None else {
                    **{k: v for k, v in base.items() if k != "facts"}, "facts": _dump(base["facts"])},
            })
    write_json_out(args.json_out, {"bench": "meter-facts", "model": args.model, "url": args.url,
                                   "url_style": style, "reps": args.reps, "complete": True}, jobs)
    if notes:
        print("\nnotes:")
        for note in notes:
            print(f"  {note}")
    print("\nNot measured here: whether a reading was ESTIMATED (no field carries it), and "
          "anything about real documents.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
