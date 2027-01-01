#!/usr/bin/env python3
"""Measure Renfield conversation by conversation, through the real chat path.

    # inside the backend container, from an isolated copy of the repo:
    python3 bin/measure-conversation.py run --cases bin/conversation-cases/phase0.json \\
        --out /tmp/conv-main.jsonl --reps 5 --ollama http://<host>:<port>

    # anywhere:
    python3 bin/measure-conversation.py report /tmp/conv-main.jsonl
    python3 bin/measure-conversation.py compare /tmp/conv-main.jsonl /tmp/conv-fix.jsonl

`run` starts `tests/backend/test_conversation_bench.py` through
`bin/run-backend-tests.sh` on a database of its own (`--db-suffix`), which
the script drops afterwards. One JSONL line per turn: role, offered tools,
calls, answer, seconds, prompt tokens per LLM call, budget passes, verdict.
`report` aggregates by area, capability and turn position, and counts misses
by failure class (`_conversation_bench.FAILURE_CLASSES`). `compare` is the
paired comparison the acceptance rule uses: the same turns in both runs,
bootstrap interval over conversations, overall and per area, hold-out
separately.

Case grammar and failure classes: `bin/_conversation_bench.py`.
Plan: `docs/design/agent-optimization-loop.md`.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))

from _conversation_bench import load_conversations, paired_delta, rescore, summarize


def _load(path: str) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def cmd_run(args) -> int:
    env = dict(os.environ)
    env["RENFIELD_CONV_BENCH_CASES"] = ":".join(str(Path(c).resolve()) for c in args.cases)
    env["RENFIELD_CONV_BENCH_OUT"] = str(Path(args.out).resolve())
    env["RENFIELD_CONV_BENCH_REPS"] = str(args.reps)
    env["RENFIELD_CONV_BENCH_MODE"] = args.mode
    env["RENFIELD_CONV_BENCH_EXTRACT"] = args.extract
    env["RENFIELD_CONV_BENCH_SPLIT"] = args.split
    if args.only:
        env["RENFIELD_CONV_BENCH_ONLY"] = args.only
    if args.ollama:
        env["RENFIELD_CONV_BENCH_OLLAMA"] = args.ollama
    if args.configmap:
        env["RENFIELD_CONV_BENCH_CONFIGMAP"] = str(Path(args.configmap).resolve())
    if args.prompts:
        env["RENFIELD_CONV_BENCH_PROMPTS"] = "1"
    if args.set:
        env["RENFIELD_CONV_BENCH_SET"] = ";".join(args.set)
    if args.plugin:
        env["RENFIELD_CONV_BENCH_PLUGINS"] = ";".join(args.plugin)
    if args.workers > 1:
        env["RENFIELD_TEST_WORKERS"] = str(args.workers)
    env["RENFIELD_TEST_DB_SUFFIX"] = args.db_suffix
    if Path(args.out).exists() and Path(args.out).stat().st_size:
        # A second run appended to the same file would be read as more
        # repetitions of the first under the same (conversation, rep) keys.
        print(f"refusing to append to an existing result file: {args.out}", file=sys.stderr)
        return 2
    command = ["sh", str(ROOT / "bin" / "run-backend-tests.sh"), str(ROOT),
               str(ROOT / "tests" / "backend" / "test_conversation_bench.py"),
               "-q", "-p", "no:cacheprovider", "-rN"]
    print("running:", " ".join(command), file=sys.stderr)
    code = subprocess.call(command, env=env)
    if Path(args.out).exists():
        print(json.dumps(summarize(_load(args.out)), indent=2, ensure_ascii=False))
    return code


def cmd_report(args) -> int:
    turns = _load(args.file)
    if args.split != "all":
        turns = [t for t in turns if bool(t.get("holdout")) == (args.split == "holdout")]
    print(json.dumps(summarize(turns), indent=2, ensure_ascii=False))
    if args.misses:
        for t in turns:
            if not t["verdict"]["passed"]:
                print(f"- {t['conversation']} r{t['rep']} t{t['turn']} [{t['verdict']['failure']}] "
                      f"role={t.get('role')} calls={[c['tool'] for c in t.get('calls', [])]} "
                      f"{'; '.join(t['verdict']['detail'])}")
    return 0


def cmd_rescore(args) -> int:
    turns = rescore(_load(args.file), load_conversations(args.cases))
    Path(args.out).write_text("".join(json.dumps(t, ensure_ascii=False, default=str) + "\n" for t in turns),
                              encoding="utf-8")
    print(json.dumps(summarize(turns), indent=2, ensure_ascii=False))
    return 0


def cmd_compare(args) -> int:
    before, after = _load(args.before), _load(args.after)
    result = {}
    for split in ("train", "holdout"):
        b = [t for t in before if bool(t.get("holdout")) == (split == "holdout")]
        a = [t for t in after if bool(t.get("holdout")) == (split == "holdout")]
        result[split] = {"overall": paired_delta(b, a)}
        for area in sorted({t["area"] for t in b} & {t["area"] for t in a}):
            result[split][area] = paired_delta([t for t in b if t["area"] == area],
                                               [t for t in a if t["area"] == area])
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run the bench (inside the backend container)")
    run.add_argument("--cases", nargs="+", required=True)
    run.add_argument("--out", required=True, help="JSONL; must not exist yet")
    run.add_argument("--reps", type=int, default=1)
    run.add_argument("--only")
    run.add_argument("--split", choices=("all", "train", "holdout"), default="all")
    run.add_argument("--mode", choices=("socket", "reconnect", "satellite"), default="socket")
    run.add_argument("--extract", choices=("wait", "nowait"), default="wait")
    run.add_argument("--ollama", help="stands in for http://ollama:11434 (router, embeddings)")
    run.add_argument("--configmap", help="default: k8s/configmap.yaml")
    run.add_argument("--prompts", action="store_true", help="keep every LLM prompt")
    run.add_argument("--set", action="append", metavar="KEY=VALUE",
                     help="setting over the ConfigMap, repeatable (ablation)")
    run.add_argument("--plugin", action="append", metavar="DIR=SPEC",
                     help="load a plugin like PLUGIN_MODULES, repeatable "
                          "(e.g. /plugins/rental=renfield_rental.plugin:register)")
    run.add_argument("--workers", type=int, default=1,
                     help="pytest-xdist workers; each one occupies a model slot")
    run.add_argument("--db-suffix", default="convbench")
    run.set_defaults(func=cmd_run)

    report = sub.add_parser("report", help="aggregate a run")
    report.add_argument("file")
    report.add_argument("--split", choices=("all", "train", "holdout"), default="all")
    report.add_argument("--misses", action="store_true", help="list every missed turn")
    report.set_defaults(func=cmd_report)

    re_ = sub.add_parser("rescore", help="judge a stored run again against the current cases")
    re_.add_argument("file")
    re_.add_argument("--cases", nargs="+", required=True)
    re_.add_argument("--out", required=True)
    re_.set_defaults(func=cmd_rescore)

    compare = sub.add_parser("compare", help="paired comparison of two runs")
    compare.add_argument("before")
    compare.add_argument("after")
    compare.set_defaults(func=cmd_compare)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
