#!/usr/bin/env python3
"""
Memory subject-extraction eval (Phase 3 bridge feeder).

Runs the v1 extraction path (prompt + live model + parse) per gold case and
asserts the `subject` field: named-subject recall + no pronoun/role leak. The
bridge/subsume are useless if `subject` is wrong, so this guards the upstream.

NOT a CI test — needs the prod extraction model. Run in a backend pod:
    kubectl -n renfield exec deploy/backend -c backend -- \\
      python bin/run_memory_subject_eval.py /tests/eval/memory_subject_extraction_eval.yaml

Exit 0 = all cases pass; exit 1 = any failure (use as a gate before enabling
the bridge in a new deployment).

Bench mode (optional; without these flags the runner behaves as before):
  --url URL --model NAME   use this endpoint and model instead of the configured
                           ones (a /v1 URL means OpenAI-compatible); every
                           fallback is switched off
  --reps N                 N repetitions per case, interleaved and shuffled
  --json-out FILE          every job: messages sent, RAW model text, parsed
                           result, verdict, latency
In bench mode a call that did not come back is ERROR -- never a pass or a
fail -- and makes the exit code 1.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import yaml

_BACKEND = Path(__file__).resolve().parent.parent / "src" / "backend"
sys.path.insert(0, str(_BACKEND))

from services.conversation_memory_service import ConversationMemoryService  # noqa: E402
from services.database import AsyncSessionLocal  # noqa: E402
from services.prompt_manager import prompt_manager  # noqa: E402
from utils.config import settings  # noqa: E402
from utils.llm_client import extract_response_content, get_classification_chat_kwargs  # noqa: E402


UNPARSED = "answer could not be parsed"


def _holds_json_array(raw: str) -> bool:
    """Is there a JSON array in the answer at all? The memory parser returns
    [] for "nothing to remember" AND for "could not read it".

    The first position from which an array decodes counts, the way the parser
    takes the first balanced bracket. A copy of `contains_json` in
    `_llm_quality_bench.py` (and of its twin in `run_subsume_recall_loss_eval.py`): this runner
    must work when copied without that file, so it cannot import it."""
    import json

    text = (raw or "").strip()
    decoder = json.JSONDecoder()
    start = text.find("[")
    while start >= 0:
        try:
            value, _end = decoder.raw_decode(text, start)
        except ValueError:
            value = None
        if isinstance(value, list):
            return True
        start = text.find("[", start + 1)
    return False


async def _subjects_for(svc, client, model, lang, user, assistant) -> tuple[list, bool]:
    """The subjects of the extracted items, and whether the answer could be
    parsed at all."""
    prompt = prompt_manager.get("memory", "extraction_prompt", lang=lang,
                                user_message=user, assistant_response=assistant)
    system = prompt_manager.get("memory", "extraction_system", lang=lang)
    resp = await client.chat(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        options={}, **get_classification_chat_kwargs(model),
    )
    raw = extract_response_content(resp)
    items = svc._parse_extraction_response(raw)
    # An item that is no object has no subject; it must not end the run.
    subjects = [i.get("subject") if isinstance(i, dict) else None for i in items]
    return subjects, bool(items) or _holds_json_array(raw)


def _check(case: dict, subjects: list, forbidden: set, *, parsed: bool = True) -> list[str]:
    """`parsed=False` FAILS the case whatever it expects: an unreadable answer
    has no subject, so the leak guard and `all_null` would pass on it."""
    fails = [] if parsed else [UNPARSED]
    # A subject the model sent as a list or a number is still a subject (and
    # not null); `.strip()` on it would end the run.
    norm = [str(s or "").strip() for s in subjects]
    # leak guard (always on unless explicitly disabled)
    if case.get("expect", {}).get("forbid_role_pronoun", True):
        for s in norm:
            if s and s.lower() in forbidden:
                fails.append(f"role/pronoun leak: subject={s!r}")
    exp = case.get("expect", {})
    if exp.get("all_null"):
        if any(s for s in norm):
            fails.append(f"expected all-null subjects, got {subjects}")
    for name in exp.get("subjects_any", []):
        if not any(s.lower() == name.lower() for s in norm if s):
            fails.append(f"missing expected subject {name!r} (got {subjects})")
    return fails


async def main(path: str) -> int:
    spec = yaml.safe_load(Path(path).read_text())
    forbidden = {x.lower() for x in spec.get("forbidden_subjects", [])}
    cases = spec.get("cases", [])
    async with AsyncSessionLocal() as db:
        svc = ConversationMemoryService(db)
        client = await svc._get_chat_client()
        model = settings.memory_extraction_model or settings.ollama_model
        passed = 0
        for c in cases:
            subs, readable = await _subjects_for(svc, client, model, c.get("lang", "de"),
                                                 c["user"], c.get("assistant", "Ok."))
            fails = _check(c, subs, forbidden, parsed=readable)
            status = "PASS" if not fails else "FAIL"
            if not fails:
                passed += 1
            print(f"[{status}] {c['id']:24s} subjects={subs}")
            for f in fails:
                print(f"         - {f}")
        print(f"--- {passed}/{len(cases)} cases passed (model={model}) ---")
        return 0 if passed == len(cases) else 1


def _bench_flags(parser) -> bool:
    """Add the bench flags when the shared plumbing sits next to this file. A
    runner copied somewhere on its own keeps working without them."""
    try:
        from _llm_quality_bench import add_endpoint_args
    except ImportError:
        return False
    add_endpoint_args(parser, required=False)
    return True


def _bench_wanted(args) -> bool:
    from _llm_quality_bench import runner_flags_used

    return runner_flags_used(args)


async def _bench(path: str, args) -> int:
    """Bench mode: the same prompt, parser and check, with the endpoint
    pinned, the calls recorded and the cases repeated."""
    from _llm_quality_bench import ERROR, runner_jobs, setup_runner, write_json_out

    recorder = setup_runner(args)
    spec = yaml.safe_load(Path(path).read_text())
    forbidden = {x.lower() for x in spec.get("forbidden_subjects", [])}
    cases = spec.get("cases", [])
    reps = args.reps or 1
    by_id = {c["id"]: c for c in cases}
    records: list[dict] = []
    async with AsyncSessionLocal() as db:
        svc = ConversationMemoryService(db)
        client = await svc._get_chat_client()
        model = settings.memory_extraction_model or settings.ollama_model
        for cid, rep in runner_jobs(list(by_id), args.reps, args.seed):
            c = by_id[cid]
            recorder.reset()
            problem, subs, fails = None, [], []
            try:
                subs, readable = await _subjects_for(svc, client, model, c.get("lang", "de"),
                                                     c["user"], c.get("assistant", "Ok."))
                fails = _check(c, subs, forbidden, parsed=readable)
            except Exception as exc:
                problem = f"{type(exc).__name__}: {exc}"
            record = {"runner": "memory_subject", "case": cid, "rep": rep, **recorder.snapshot()}
            if recorder.failed or not recorder.calls:
                record.update(outcome=ERROR, parsed=None, checks=None, error=record.get("error") or problem)
            else:
                if problem:
                    fails = [*fails, f"unhandled exception: {problem}"]
                record.update(outcome="FAIL" if fails else "PASS", parsed=subs,
                              checks={"passed": not fails, "failures": fails})
            records.append(record)

    passed = errors = 0
    for c in cases:
        mine = [r for r in records if r["case"] == c["id"]]
        n_error = sum(1 for r in mine if r["outcome"] == ERROR)
        n_pass = sum(1 for r in mine if r["outcome"] == "PASS")
        errors += n_error
        status = ERROR if n_error == len(mine) else ("PASS" if n_pass == len(mine) else "FAIL")
        passed += status == "PASS"
        tally = f" {n_pass}/{len(mine)}" + (f" ({n_error} {ERROR})" if n_error else "") if reps > 1 else ""
        seen = sorted({str(r["parsed"]) for r in mine if r["outcome"] != ERROR})
        print(f"[{status}]{tally} {c['id']:24s} subjects={' | '.join(seen)}")
        for f in sorted({f for r in mine if r["checks"] for f in r["checks"]["failures"]}):
            print(f"         - {f}")
    print(f"--- {passed}/{len(cases)} cases passed (model={model}"
          + (f", a case passes only if all {reps} repetitions pass" if reps > 1 else "") + ") ---")
    if errors:
        print(f"{errors} call(s) did not come back -- those jobs are not a measurement")
    write_json_out(args.json_out, {"runner": "memory_subject", "model": model, "url": args.url,
                                   "reps": reps, "seed": args.seed, "fixture": path,
                                   "errors": errors}, records)
    return 0 if passed == len(cases) and not errors else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("fixture", nargs="?", default="tests/eval/memory_subject_extraction_eval.yaml")
    bench = _bench_flags(parser)
    cli = parser.parse_args()
    if bench and _bench_wanted(cli):
        raise SystemExit(asyncio.run(_bench(cli.fixture, cli)))
    raise SystemExit(asyncio.run(main(cli.fixture)))
