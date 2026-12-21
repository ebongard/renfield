#!/usr/bin/env python3
"""Measures whether a real model honours the LEASE block of the Schicht-A prompt.

With `SCHICHT_A_LEASE_FACTS_ENABLED` on, the prompt carries a conditional block
with nine fixed kinds (`mietvertrag_partei`, `mietobjekt`, `wohnflaeche`,
`mietbeginn`, `mietende`, `personenzahl`, `vorauszahlung`,
`umlage_betriebskosten`, `heizkosten_verbrauchsanteil`) and their extra keys;
the mapping turns them into a normalized form (services/lease_facts.py). Unit
tests prove the mapping. Nothing proves the MODEL does its part -- this does,
on invented documents (`bin/extraction-cases/lease-documents.json`), before the
flag is switched on for an instance.

Per fixture and repetition it runs the REAL extractor (`SchichtAExtractor._extract_llm`:
real prompt, options, parser, windows and merge) twice:

    on    the flag ON  -- the lease block in the prompt
    off   the flag OFF -- the prompt exactly as every document gets it today

and reads the `on` result with the real `parse_lease_facts`. It prints per run

    party area start end persons prepay alloc heat
                found / expected lease records of each class
    extra       lease records nobody expected -- on a fixture marked
                `lease: false` (a utility statement, an invoice) every one is a
                false positive that reached the read end
    gated       lease-kind facts the read end refused because the document's
                facts hold no lease anchor (a start date, or a landlord AND a
                tenant; lease_facts.LeaseFacts.not_a_lease) -- on a control
                these are the MODEL's misses of "only if the document is a
                lease" that the read end caught; on a lease, lost records
    skip        lease-kind facts the read end could not use
    drift       facts under a lease-LIKE label that is none of the nine
    keep        NON-lease fact families found / expected, and in brackets how
                many the `off` run found -- what the block must not cost
    other       non-lease facts of the two runs by kind + value:
                =N the same   -N only off   +N only on  (labels drift between
                two runs of a non-deterministic model: `keep` is what counts)
    sec         model seconds of the `on` run (the `off` run in brackets)

and, once at the top, how many characters the block adds to EVERY call's
prompt (de and en) -- the cost every document pays, lease or not.

What this does NOT touch
------------------------
No database: `_extract_llm` builds the prompt, calls the model and maps the
answer. Storing is the ingest hook's job, which this script never calls, and
`parse_lease_facts` takes facts and queries nothing. No document of any
instance is read -- only the fixture file.

🛑 `--url` and `--model` have NO default
---------------------------------------
Point this ONLY at an endpoint its owner approved for it (see
bin/measure-extraction.py for what `--url` / `--model` mean; this script pins
the endpoint the same way). The calls of one run are strictly sequential.

    docker exec -w /<copy>/src/backend -e PYTHONPATH=/<copy>/src/backend \\
        renfield-backend python /<copy>/bin/measure-lease-facts.py \\
        --url http://<approved-endpoint>/v1 --model <model> --reps 2 \\
        --json-out /tmp/lease-facts-<model>.json

`--dry-run` prints the block's cost, every fixture's length and the `on`
prompt of the first one, and calls nothing.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

LEASE_LIKE = re.compile(r"miet|vermiet|wohnflaech|wohnfläch|vorauszahl|umlage|personen|verbrauchsanteil",
                        re.IGNORECASE)
CLASSES = ("parties", "areas", "starts", "ends", "persons", "prepayments", "allocations", "heating_shares")
COLUMNS = {"parties": "party", "areas": "area", "starts": "start", "ends": "end", "persons": "persons",
           "prepayments": "prepay", "allocations": "alloc", "heating_shares": "heat"}


def build_text(case: dict) -> str:
    return "\n".join(case["text"]) + "\n"


def _squish(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _words(text: Any) -> str:
    """Lowercase words, separators inside a number dropped."""
    text = re.sub(r"(?<=\d)[.,](?=\d)", "", str(text or "").lower())
    return " " + " ".join(re.findall(r"[a-z0-9äöüß]+", text)) + " "


def as_rows(facts: list) -> list[dict]:
    """ExtractedFact -> the dict shape `parse_lease_facts` takes."""
    return [{"id": i, "document_id": 0, "category": f.category, "kind": f.kind, "value": f.value,
             "normalized_value": f.normalized_value} for i, f in enumerate(facts)]


def record_keys(parsed) -> dict[str, list]:
    """Each parsed lease record as a comparable key, per class."""
    return {
        "parties": [[_squish(p.name), p.role] for p in parsed.parties],
        "areas": [format(a.area_sqm.normalize(), "f") for a in parsed.areas],
        "starts": [d.value.isoformat() for d in parsed.starts],
        "ends": [d.value.isoformat() for d in parsed.ends],
        "persons": [p.persons for p in parsed.persons],
        "prepayments": [[format(p.amount, ".2f"), p.art,
                         p.valid_from.isoformat() if p.valid_from else None] for p in parsed.prepayments],
        "allocations": [[a.scope, list(a.items)] for a in parsed.allocations],
        "heating_shares": [[format(h.percent.normalize(), "f"), h.part] for h in parsed.heating_shares],
    }


def _expected_key(cls: str, item: Any) -> Any:
    if cls == "parties":
        return [_squish(item[0]), item[1]]
    if cls == "prepayments":
        return [item[0], item[1], item[2] if len(item) > 2 else None]
    return item


def _matches(cls: str, want: Any, got: Any) -> bool:
    if cls == "prepayments":
        # A prepayment is found by amount and art; a valid_from is checked only
        # where the fixture prints one.
        return got[0] == want[0] and got[1] == want[1] and (want[2] is None or got[2] == want[2])
    return got == want


def score(case: dict, facts: list) -> dict:
    """Found / expected per lease class, plus unexpected records, skipped facts
    and drifted labels."""
    from services.lease_facts import LEASE_KINDS, parse_lease_facts

    parsed = parse_lease_facts(as_rows(facts))
    got = record_keys(parsed)
    expect = case["expect"]
    verdict: dict[str, Any] = {"missing": [], "extra": []}
    for cls in CLASSES:
        wanted = [_expected_key(cls, item) for item in expect.get(cls, [])]
        left = list(got[cls])
        hit = 0
        for want in wanted:
            match = next((g for g in left if _matches(cls, want, g)), None)
            if match is None:
                verdict["missing"].append(f"{cls}: {want}")
                continue
            left.remove(match)
            hit += 1
        verdict[cls] = [hit, len(wanted)]
        verdict["extra"] += [f"{cls}: {g}" for g in left]
    verdict["skipped"] = parsed.skipped
    verdict["not_a_lease"] = parsed.not_a_lease
    verdict["drifted"] = sorted({f.kind for f in facts if LEASE_LIKE.search(f.kind) and f.kind not in LEASE_KINDS})
    return verdict


def score_keep(case: dict, facts: list) -> dict:
    """Which NON-lease fact families a run yielded: any label substring in the
    kind and any value variant as whole words in the value, the normalized
    value or the amount."""
    from services.lease_facts import LEASE_KINDS

    rest = [f for f in facts if f.kind not in LEASE_KINDS]
    missing: list[str] = []
    for family in case.get("keep", []):
        labels = [_squish(label) for label in family["label"]]
        wanted = [_words(value) for value in family["value"]]
        if not any((not labels or any(label in _squish(f.kind) for label in labels))
                   and any(want in _words(part) for want in wanted
                           for part in (f.value, f.normalized_value, getattr(f, "amount_value", None)))
                   for f in rest):
            missing.append(family["family"])
    total = len(case.get("keep", []))
    return {"found": total - len(missing), "expected": total, "missing": missing}


def other_facts(facts: list) -> set[tuple[str, str]]:
    """Non-lease facts as (kind, squished value); obligations by kind + date."""
    from services.lease_facts import LEASE_KINDS

    out = set()
    for f in facts:
        if f.kind in LEASE_KINDS:
            continue
        if f.category == "obligation":
            out.add((f.kind, str(f.obligation_date)))
        else:
            out.add((f.kind, _squish(f.normalized_value or f.value)))
    return out


def block_cost() -> dict[str, int]:
    """Characters the lease block adds to every call's prompt, per language."""
    from services import schicht_a_extractor as S

    def chars(lang: str, lease_facts: bool) -> int:
        return S.SchichtAExtractor._prompt_chars(lang, lease_facts=lease_facts, bank_bookings=False)

    return {lang: chars(lang, True) - chars(lang, False) for lang in ("de", "en")}


async def run_once(case: dict, text: str, recorder, *, lease_on: bool) -> dict:
    """The extractor as it is, with the flag set for this run only."""
    from services.schicht_a_extractor import SchichtAExtractor
    from utils.config import settings

    saved = settings.schicht_a_lease_facts_enabled
    settings.schicht_a_lease_facts_enabled = lease_on
    recorder.reset()
    extractor = SchichtAExtractor(llm_client=recorder)
    try:
        facts = await extractor._extract_llm(text, lang=case["prompt_lang"], pages=None)
        error = None
    except Exception as exc:
        facts, error = [], f"{type(exc).__name__}: {exc}"
    finally:
        settings.schicht_a_lease_facts_enabled = saved
    run = extractor.last_run
    return {"facts": facts, "error": error, "calls": len(recorder.calls), "seconds": recorder.latency,
            "language": run.document_language, "failed_windows": run.failed_windows,
            "lease_folded": dict(run.lease_folded), "lease_unread": dict(run.lease_unread),
            "lease_parts_dropped": dict(run.lease_parts_dropped),
            "dropped_ungrounded": dict(run.dropped_ungrounded),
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
    ap.add_argument("--cases", default=str(ROOT / "bin" / "extraction-cases" / "lease-documents.json"))
    ap.add_argument("--case", action="append", help="only this fixture id (repeatable)")
    ap.add_argument("--no-baseline", action="store_true", help="skip the flag-off comparison run")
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
    cost = block_cost()
    print(f"the lease block adds {cost['de']} characters (de) / {cost['en']} (en) to EVERY call's prompt")

    if args.dry_run:
        for index, case in enumerate(cases):
            text = build_text(case)
            run = await run_once(case, text, recorder, lease_on=True)
            expect = case["expect"]
            records = sum(len(expect.get(cls, [])) for cls in CLASSES)
            print(f"{case['id']}: {len(text)} chars, {run['calls']} call(s) -- "
                  f"{'expects ' + str(records) + ' lease record(s)' if expect.get('lease') else 'NO lease (control)'}, "
                  f"{len(case.get('keep', []))} non-lease famil(ies) to keep")
            if index == 0:
                print_messages(f"{case['id']} (prompt language {case['prompt_lang']})", recorder.snapshot())
        print("nothing was called")
        return 0

    print(endpoint_banner(args.url, args.model, style))
    print("EXTRACT ONLY -- real prompt, options, parser, windows and merge; nothing is stored, "
          "no database is opened, every document is invented.\n")
    header = (f"{'fixture':38} {'rep':>3} " + " ".join(f"{COLUMNS[c]:>7}" for c in CLASSES)
              + f" {'extra':>5} {'gated':>5} {'skip':>4} {'drift':>5} {'keep':>10} {'sec':>13}  other")
    print(header)
    jobs: list[dict] = []
    notes: list[str] = []
    for case in cases:
        text = build_text(case)
        for rep in range(1, args.reps + 1):
            on = await run_once(case, text, recorder, lease_on=True)
            verdict = score(case, on["facts"])
            kept = score_keep(case, on["facts"])
            verdict["keep"] = kept
            keep = f"{kept['found']}/{kept['expected']}"
            seconds = f"{on['seconds']:.1f}"
            other = "-"
            off = None
            if not args.no_baseline:
                off = await run_once(case, text, recorder, lease_on=False)
                kept_off = score_keep(case, off["facts"])
                verdict["keep_off"] = kept_off
                keep += f" ({kept_off['found']})"
                seconds += f" ({off['seconds']:.1f})"
                now, before = other_facts(on["facts"]), other_facts(off["facts"])
                other = f"={len(now & before)} -{len(before - now)} +{len(now - before)}"
                if before - now:
                    notes.append(f"{case['id']} rep {rep}: only with the flag OFF: "
                                 f"{sorted(k for k, _ in before - now)}")
                if off["error"]:
                    notes.append(f"{case['id']} rep {rep}: the flag-off run failed: {off['error']}")
            if kept["missing"]:
                notes.append(f"{case['id']} rep {rep}: 🛑 NON-lease family NOT found: {kept['missing']}")
            if verdict["extra"]:
                label = "🛑 lease records on a document that is no lease" if not case["expect"].get("lease") \
                    else "lease records nobody expected"
                notes.append(f"{case['id']} rep {rep}: {label}: {verdict['extra']}")
            if verdict["not_a_lease"]:
                label = "lease kinds the model emitted on a document that is no lease, refused by the read end" \
                    if not case["expect"].get("lease") else "🛑 lease records refused for want of a lease anchor"
                notes.append(f"{case['id']} rep {rep}: {label}: {verdict['not_a_lease']}")
            for key, label in (("missing", "lease record NOT found"), ("drifted", "drifted label")):
                if verdict[key]:
                    notes.append(f"{case['id']} rep {rep}: {label}: {verdict[key]}")
            if on["lease_unread"] or on["lease_parts_dropped"]:
                notes.append(f"{case['id']} rep {rep}: parts unread {on['lease_unread']}, "
                             f"not in the text {on['lease_parts_dropped']}")
            if on["error"]:
                notes.append(f"{case['id']} rep {rep}: 🛑 run failed: {on['error']}")
            print(f"{case['id'][:38]:38} {rep:>3} " + " ".join(f"{_pair(verdict[c]):>7}" for c in CLASSES)
                  + f" {len(verdict['extra']):>5} {verdict['not_a_lease']:>5} {verdict['skipped']:>4}"
                  f" {len(verdict['drifted']):>5}"
                  f" {keep:>10} {seconds:>13}  {other}")
            jobs.append({
                "case": case["id"], "rep": rep, "chars": len(text), "verdict": verdict,
                "on": {**{k: v for k, v in on.items() if k != "facts"}, "facts": _dump(on["facts"])},
                "off": None if off is None else {
                    **{k: v for k, v in off.items() if k != "facts"}, "facts": _dump(off["facts"])},
            })
    write_json_out(args.json_out, {"bench": "lease-facts", "model": args.model, "url": args.url,
                                   "url_style": style, "reps": args.reps, "block_cost": cost,
                                   "complete": True}, jobs)
    if notes:
        print("\nnotes:")
        for note in notes:
            print(f"  {note}")
    print("\nNot measured here: anything about real documents, and the cost on documents "
          "longer than one window.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
