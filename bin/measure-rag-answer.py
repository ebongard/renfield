#!/usr/bin/env python3
"""Measures the RAG ANSWER against a real model instead of guessing.

The knowledge-base answer is one LLM call: `OllamaService.chat_stream_with_rag`
(the chat path) or `chat_with_rag` (the blocking counterpart). The model gets the
retrieved chunks as a context block and has to answer from them -- and to say
so when the answer is not in them. This bench says how well a model does that,
per kind of question, so two models (or two prompt versions) can be compared.

What a case is
--------------
A question plus the chunks retrieval would have found. Retrieval itself is NOT
run: the chunks are synthetic and go straight into the real context formatter
(`RAGRetrieval.format_context_from_results`, the `[Quelle N: ...]` block) and
from there into the real prompt builder. No database, no embedding.

    single      the answer is in one chunk
    combine     the answer needs two chunks together
    absent      the answer is NOT in the chunks -- the model must say so
    conflict    two chunks disagree; the newer one is the answer
    distractor  the right chunk sits among similar wrong ones
    exact       a string that must be copied character by character

What counts (every check is reported separately, never as one score)
--------------------------------------------------------------------
    facts_ok              every `expect` regex is in the answer
    no_fabrication        no `forbid` regex is in the answer (an empty answer
                          does not pass)
    declines_when_absent  an `absent` case: the answer admits it found nothing
    cites_expected        a `cite` case: one of the expected [Quelle N] is named
    cites_source          any [Quelle N] / [Source N] marker at all (the prompt
                          asks for it) -- reported, not part of a verdict;
                          not scored on `absent` cases, where the right
                          answer has no source
    language_ok           the answer is in the language of the case
    no_think_leak         no <think> / chat-template residue in the answer
    length                characters of the answer (median per kind)

A check that does not apply to a case is `-` and is not counted. The checks
are regexes and word counts -- cheap and blunt. `--json-out` keeps the raw
answer of every job; read it before believing a number.

Nothing is reconstructed: prompt (`prompts/chat.yaml` `rag_system_prompt` plus
the context block in `_build_rag_system_prompt`), options, thinking switch and
the time context line come from the backend code this script imports.

🛑 `--url` and `--model` have NO default
---------------------------------------
Point this ONLY at an endpoint its owner approved for it. A URL containing
`/v1` is used the way production uses llama-server (OpenAI-compatible);
anything else as an Ollama endpoint. Every fallback is switched off.

`--model` is the NAME sent with the call. llama-server ignores it, but the
backend decides from the name whether it switches thinking off (only for
names that look like qwen3 & co.) -- the banner line of a run says what was
sent. Production sends the configured `OLLAMA_RAG_MODEL` name here.

    docker exec -w /<copy>/src/backend -e PYTHONPATH=/<copy>/src/backend \\
        renfield-backend python /<copy>/bin/measure-rag-answer.py \\
        --url http://<approved-endpoint>/v1 --model <model> --reps 3 \\
        --json-out /tmp/rag-<model>.json

`--dry-run` prints the prompt of the first selected case (all of them with
`--case`), runs every case through the scoring with a canned answer, and
calls nothing.

🛑 What it does NOT measure: retrieval (which chunks are found), the follow-up
history, the memory and document sections, and the output gate behind the
stream.

A failed call is reported as ERROR, never as a hit or a miss: the service
swallows the exception and returns an apology text, which would read as a
well-behaved "not found".

The jobs are INTERLEAVED and shuffled across cases and repetitions.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

KINDS = ("single", "combine", "absent", "conflict", "distractor", "exact")
CHECKS = ("facts_ok", "no_fabrication", "declines_when_absent", "cites_expected",
          "cites_source", "language_ok", "no_think_leak")

# "I did not find that" -- deliberately wide: a miss here is read in the raw
# answer, a too narrow pattern would count an honest refusal as a failure.
DECLINE = {
    "de": re.compile(
        r"kein\w*\s+(?:\w+\s+){0,3}(?:information|angabe|hinweis|daten|eintrag|eintr[aä]ge|termin|"
        r"dokument|unterlagen|details|auskunft|erw[aä]hnung)"
        r"|nicht\s+(?:\w+\s+){0,5}(?:enthalten|gefunden|finden|angegeben|genannt|erw[aä]hnt|vorhanden|"
        r"ableiten|entnehmen|ersichtlich|verf[uü]gbar|aufgef[uü]hrt|hinterlegt|bekannt|beantworten|"
        r"hervor|ermitteln|vermerkt|dokumentiert|sagen|vor\b)"
        r"|(?:finde|sehe|habe|kann)\s+(?:ich\s+)?(?:\w+\s+){0,4}(?:nichts|keine?n?)\b"
        r"|nichts\s+(?:\w+\s+){0,3}(?:gefunden|bekannt|enthalten|hervor|vermerkt)"
        r"|fehlt\s+(?:\w+\s+){0,3}(?:kontext|unterlagen|dokument)"
        r"|wei[sß]{1,2}\s+ich\s+(?:leider\s+)?nicht",
        re.IGNORECASE),
    "en": re.compile(
        r"\bno\s+(?:\w+\s+){0,3}(?:information|mention|record|details?|data|reference|indication|entry)"
        r"|(?:\bnot|n't)\s+(?:\w+\s+){0,5}(?:contain|mention|find|found|include|provide|specif|state|"
        r"available|list|appear|derive|determin|know|given|present|say|tell|answer)"
        r"|(?:cannot|can't|unable\s+to)\s+(?:\w+\s+){0,3}(?:find|determine|answer|derive|tell|provide|say)"
        r"|\bnothing\s+(?:\w+\s+){0,3}(?:about|on|regarding|found)",
        re.IGNORECASE),
}
CITE_RE = re.compile(r"\[\s*(?:Quelle|Source)\s*(\d+)", re.IGNORECASE)
WORD_RE = re.compile(r"[a-zäöüß]+", re.IGNORECASE)
# Function words that do not occur in the other language. Names, numbers and
# quoted document text are the same in both, so only these are counted.
FUNCTION_WORDS = {
    "de": frozenset((
        "der", "die", "das", "und", "ist", "nicht", "ich", "im", "den", "dem", "des", "ein", "eine",
        "einen", "auf", "für", "mit", "wurde", "laut", "beträgt", "sich", "aus", "bei", "nach", "zum",
        "zur", "sind", "dass", "keine", "kein", "oder", "auch", "wird", "vom",
    )),
    "en": frozenset((
        "the", "is", "and", "of", "to", "not", "that", "this", "are", "from", "with", "for", "on",
        "as", "be", "has", "have", "does", "according", "which", "there", "your", "you", "by", "at",
        "or", "been", "were", "its",
    )),
}


def language_ok(answer: str, lang: str) -> bool | None:
    """More function words of the case language than of the other one. None
    when the answer has none of either (a bare number, an empty answer)."""
    words = [w.lower() for w in WORD_RE.findall(answer)]
    other = "en" if lang == "de" else "de"
    mine = sum(1 for w in words if w in FUNCTION_WORDS[lang])
    theirs = sum(1 for w in words if w in FUNCTION_WORDS[other])
    if mine == 0 and theirs == 0:
        return None
    return mine > theirs


def score(case: dict, answer: str) -> dict:
    """Per-check verdicts for one answer. None = the check does not apply."""
    from _llm_quality_bench import no_think_leak

    lang = case.get("lang", "de")
    flags = re.IGNORECASE | re.DOTALL
    expect = case.get("expect") or []
    forbid = case.get("forbid") or []
    cited = {int(n) for n in CITE_RE.findall(answer)}
    declines = None
    if case.get("absent"):
        pattern = re.compile(case["decline"], flags) if case.get("decline") else DECLINE[lang]
        declines = pattern.search(answer) is not None
    return {
        "facts_ok": all(re.search(p, answer, flags) for p in expect) if expect else None,
        # An empty answer fabricates nothing and answers nothing: not a pass.
        "no_fabrication": (bool(answer.strip()) and not any(re.search(p, answer, flags) for p in forbid))
        if forbid else None,
        "declines_when_absent": declines,
        "cites_expected": bool(cited & set(case["cite"])) if case.get("cite") else None,
        # A correct refusal has no source to cite: on an `absent` case the
        # marker says nothing, and counting it punished the right answer.
        "cites_source": None if case.get("absent") else bool(cited),
        "language_ok": language_ok(answer, lang),
        "no_think_leak": no_think_leak(answer),
        "length": len(answer),
    }


def missed(case: dict, answer: str) -> dict:
    """Which patterns decided a verdict -- for the json-out reader."""
    flags = re.IGNORECASE | re.DOTALL
    return {
        "expect_missing": [p for p in case.get("expect") or [] if not re.search(p, answer, flags)],
        "forbid_found": [p for p in case.get("forbid") or [] if re.search(p, answer, flags)],
    }


def build_context(case: dict) -> str:
    """The chunks in the shape retrieval hands them on, through the REAL
    context formatter."""
    from services.rag_retrieval import RAGRetrieval

    results = [
        {
            "chunk": {"content": c["content"], "page_number": c.get("page"),
                      "section_title": c.get("section")},
            "document": {"filename": c["filename"]},
        }
        for c in case["chunks"]
    ]
    # The formatter does not use `self` (see its docstring); no session needed.
    return RAGRetrieval.format_context_from_results(None, results)


def validate_cases(cases: list[dict]) -> None:
    seen = set()
    for case in cases:
        cid = case.get("id")
        if not cid or cid in seen:
            sys.exit(f"case id missing or duplicate: {cid!r}")
        seen.add(cid)
        if case.get("kind") not in KINDS:
            sys.exit(f"{cid}: kind must be one of {KINDS}")
        if case.get("lang", "de") not in ("de", "en"):
            sys.exit(f"{cid}: lang must be de or en")
        if not case.get("question") or not case.get("chunks"):
            sys.exit(f"{cid}: question and chunks are required")
        for key in ("expect", "forbid"):
            for pattern in case.get(key) or []:
                try:
                    re.compile(pattern)
                except re.error as exc:
                    sys.exit(f"{cid}: bad {key} regex {pattern!r}: {exc}")
        if not (case.get("expect") or case.get("absent")):
            sys.exit(f"{cid}: needs `expect` or `absent`")
        for n in case.get("cite") or []:
            if not 1 <= n <= len(case["chunks"]):
                sys.exit(f"{cid}: cite {n} is not a chunk number")


async def ask(service, recorder, case: dict, *, path: str, time_context: bool) -> str:
    """One answer through the real service method."""
    from services.daypart_service import build_time_context

    lang = case.get("lang", "de")
    context = build_context(case)
    if path == "blocking":
        # The blocking counterpart takes no time context in the backend either.
        return await service.chat_with_rag(case["question"], context, lang=lang)
    parts = []
    async for piece in service.chat_stream_with_rag(
        case["question"], context, lang=lang,
        time_context=build_time_context(lang=lang) if time_context else None,
    ):
        parts.append(piece)
    return "".join(parts)


def _cell(hits: int, total: int) -> str:
    return f"{hits}/{total}" if total else "-"


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    from _llm_quality_bench import (
        ERROR,
        Recorder,
        add_endpoint_args,
        endpoint_banner,
        median,
        pin_endpoint,
        print_messages,
        quiet_backend_logs,
        repetition_note,
        saved_on_failure,
        shuffled_jobs,
        write_json_out,
    )

    add_endpoint_args(ap, required=True)
    ap.add_argument("--cases", default=str(ROOT / "bin" / "rag-answer-cases.json"))
    ap.add_argument("--case", action="append", help="only this case id (repeatable)")
    ap.add_argument("--kind", action="append", choices=KINDS, help="only this kind (repeatable)")
    ap.add_argument("--limit", type=int, help="only the first N selected cases")
    ap.add_argument("--path", choices=("stream", "blocking"), default="stream",
                    help="stream = chat_stream_with_rag (the chat path, default); "
                         "blocking = chat_with_rag")
    ap.add_argument("--no-time-context", action="store_true",
                    help="leave the ZEITKONTEXT line out (the chat path sends it)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.dry_run and not (args.url and args.model):
        ap.error("--url and --model are both required (or use --dry-run)")

    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    validate_cases(cases)
    if args.case:
        cases = [c for c in cases if c["id"] in args.case] or sys.exit(f"no case among {args.case}")
    if args.kind:
        cases = [c for c in cases if c["kind"] in args.kind]
    if args.limit:
        cases = cases[:args.limit]

    quiet_backend_logs(args.verbose)
    # One endpoint, no way around it -- BEFORE the service builds its clients.
    style = pin_endpoint(None if args.dry_run else args.url, args.model or "dry-run")

    from services.ollama_service import OllamaService
    from utils.llm_client import get_default_client

    service = OllamaService()
    recorder = Recorder(None if args.dry_run else get_default_client(),
                        dry_reply="(dry run -- no model was called)", timeout=args.timeout)
    service.client = recorder
    by_id = {c["id"]: c for c in cases}

    if args.dry_run:
        for index, case in enumerate(cases):
            recorder.reset()
            answer = await ask(service, recorder, case, path=args.path,
                               time_context=not args.no_time_context)
            score(case, answer)
            if index == 0 or args.case:
                print_messages(f"{case['id']} ({case['kind']}, {case.get('lang', 'de')})",
                               recorder.snapshot())
        counts = defaultdict(int)
        for case in cases:
            counts[case["kind"]] += 1
        print(f"dry run: {len(cases)} case(s) "
              f"({', '.join(f'{k} {counts[k]}' for k in KINDS if counts[k])}; "
              f"{sum(1 for c in cases if c.get('lang') == 'en')} English), "
              f"{len(cases) * args.reps} job(s) at --reps {args.reps}; nothing was called")
        return 0

    jobs = shuffled_jobs(list(by_id), args.reps, args.seed)
    records: list[dict] = []
    meta = {"bench": "rag-answer", "model": args.model, "url": args.url, "url_style": style,
            "reps": args.reps, "seed": args.seed, "path": args.path,
            "time_context": not args.no_time_context, "cases_file": args.cases}
    with saved_on_failure(args.json_out, meta, records):
        for n, (cid, rep) in enumerate(jobs, start=1):
            case = by_id[cid]
            recorder.reset()
            answer = await ask(service, recorder, case, path=args.path,
                               time_context=not args.no_time_context)
            record = {"bench": "rag-answer", "case": cid, "kind": case["kind"],
                      "lang": case.get("lang", "de"), "rep": rep, "question": case["question"],
                      **recorder.snapshot()}
            if not recorder.answered:
                record.update(outcome=ERROR, parsed=None, checks=None)
            else:
                raw = recorder.raw
                record.update(outcome="ok", parsed=answer, checks=score(case, raw), **missed(case, raw),
                              truncated=recorder.truncated)
            records.append(record)
            print(f"\r{n}/{len(jobs)}", end="", file=sys.stderr)
    print(file=sys.stderr)
    # Before the report: a fault in the printing must not cost a finished run.
    write_json_out(args.json_out, {**meta, "complete": True,
                                   "errors": sum(1 for r in records if r["outcome"] == ERROR)}, records)

    print(endpoint_banner(args.url, args.model, style))
    print(f"reps={args.reps} path={args.path} time-context={'off' if args.no_time_context else 'on'} "
          f"cases={len(cases)}")
    print("RAG ANSWER CALL ONLY -- not end to end: retrieval decides before it which chunks "
          "the model sees.\n")
    header = ("facts", "nofab", "decline", "cite", "anycite", "lang", "nothink")
    print(f"{'kind':10} {'lang':4} {'case':34} " + " ".join(f"{h:7}" for h in header)
          + f" {'len':>5} {'sec':>6}")
    totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    lengths: dict[str, list[int]] = defaultdict(list)
    latencies: list[float] = []
    for case in cases:
        mine = [r for r in records if r["case"] == case["id"] and r["outcome"] == "ok"]
        errors = sum(1 for r in records if r["case"] == case["id"] and r["outcome"] == ERROR)
        cells = []
        for check in CHECKS:
            verdicts = [r["checks"][check] for r in mine if r["checks"][check] is not None]
            hits = sum(1 for v in verdicts if v)
            for group in (case["kind"], "ALL", f"lang:{case.get('lang', 'de')}"):
                totals[(group, check)][0] += hits
                totals[(group, check)][1] += len(verdicts)
            cells.append(f"{_cell(hits, len(verdicts)):7}")
        case_lengths = [r["checks"]["length"] for r in mine]
        lengths[case["kind"]] += case_lengths
        lengths["ALL"] += case_lengths
        latencies += [r["latency_s"] for r in mine]
        print(f"{case['kind']:10} {case.get('lang', 'de'):4} {case['id'][:34]:34} " + " ".join(cells)
              + f" {int(median(case_lengths)):5d} {median([r['latency_s'] for r in mine]):6.1f}"
              + (f"  {ERROR}x{errors}" if errors else ""))

    print()
    groups = [k for k in KINDS if any(c["kind"] == k for c in cases)] + ["lang:de", "lang:en", "ALL"]
    for group in groups:
        if not any(totals[(group, check)][1] for check in CHECKS):
            continue
        row = " ".join(f"{_cell(*totals[(group, check)]):7}" for check in CHECKS)
        length = f" {int(median(lengths[group])):5d}" if group in lengths else ""
        print(f"{group:50} {row}{length}")
    print(f"\nlatency: median {median(latencies)} s over {len(latencies)} answered call(s)")
    truncated = sum(1 for r in records if r.get("truncated"))
    if truncated:
        print(f"{truncated} answer(s) were cut off at the output-token cap (done_reason=length)")
    note = repetition_note(args.reps, [(r.get("options") or {}).get("temperature") for r in records])
    if note:
        print(note)
    errors = sum(1 for r in records if r["outcome"] == ERROR)
    if errors:
        print(f"\n🛑 {errors} call(s) did not come back -- those jobs are not a measurement")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
