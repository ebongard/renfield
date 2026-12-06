#!/usr/bin/env python3
"""Measures the cross-MCP PLANNER against a real model instead of guessing.

The planner (`QueryOrchestrator.detect_multi_domain`) decides whether a turn
is split into sub-queries for several roles. Since the router sends a
question addressed to a paired instance to the federation role, such a turn
reaches the planner -- and a planner that splits "frag <Instanz>, welche
Termine anstehen und wer zuhause ist" by topic hands the presence half to a
role that answers from THIS house. The planner prompt carries a rule against
that. This bench says whether the model follows it, and whether the rule
stops the planner from splitting what it should split.

What it compares
----------------
    BEFORE  no pairing registered -- the planner prompt from before the rule
    AFTER   a pairing, no name in the routing prompts (`orchestrator_peer_rule`)
    NAMED   a pairing, names allowed (`orchestrator_peer_rule_named`,
            --instances; FEDERATION_PEER_NAME_IN_ROUTER_PROMPT_ENABLED)

What counts
-----------
    peer    a multi-topic question to an instance. Right: NOT spread over
            roles that cannot ask -- no plan at all, or every sub-task for
            the federation role.
    split   an ordinary request for two domains. Right: still a plan with at
            least two roles, the expected ones among them.
    single  one domain. Right: no plan.

Nothing is reconstructed: the real `detect_multi_domain` builds the prompt
from `prompts/agent.yaml` and `config/agent_roles.yaml`, sends it with its
real options (typed plan schema on an OpenAI-compatible endpoint, as in
production) and parses the answer with its real parser.

🛑 `--url` and `--model` have NO default
---------------------------------------
The planner runs on the agent tier -- in production the MAIN model. Point
this ONLY at an endpoint its owner approved for it. A URL containing `/v1`
is used the way production uses llama-server (OpenAI-compatible, typed
plan); anything else as an Ollama endpoint. Every fallback is switched off:
a bench that silently measured the fallback model would be worse than none.

    docker exec -w /<copy>/src/backend -e PYTHONPATH=/<copy>/src/backend \\
        renfield-backend python /<copy>/bin/measure-planner.py \\
        --url http://<approved-endpoint>/v1 --model <model> --reps 3

`--dry-run` prints the three planner prompts and calls nothing.

`--json-out FILE` additionally writes every job to FILE: variant, case, rep,
the messages and options sent, the RAW model text, the parsed plan, the
verdict and the latency. The printed report is the same with or without it.

🛑 What it does NOT measure: the planner call alone. Whether the turn got to
the planner (router), and what the sub-agents then do, is not in it.

A failed call is reported as ERROR, never as "no plan": the planner swallows
timeouts and connection errors and returns None, which would read as a hit.
The same goes for an answer the planner could not read (empty, or no JSON in
it): the planner returns None for it too, so it is reported as `unparsable`
and is a miss for every kind of case.

`--planner typed|free` pins `ORCHESTRATOR_TYPED_PLANNER` (default `typed`, the
shipped default) instead of taking whatever the container's environment says.
Typed needs an OpenAI-compatible endpoint; on an Ollama endpoint the planner
uses the free-text prompt either way, and the report says which one ran.

The jobs are INTERLEAVED and shuffled across variants and repetitions.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).resolve().parent.parent
NO_PLAN = "none"
ERROR = "ERROR"
UNPARSED = "unparsable"


def plan_parsed(raw: str | None) -> bool:
    """Did the planner get a plan (or the explicit "one domain" answer) out of
    the model text? Read with the planner's own parser. An empty answer is not
    one: the planner treats "" like `null`, but a model that sent nothing has
    not decided anything."""
    from services.orchestrator import _parse_plan

    text = (raw or "").strip()
    if not text:
        return False
    return text.lower() in ("null", "none") or _parse_plan(text) is not None


class _Recorder:
    """Stands between the planner and its client: keeps the prompt, and knows
    whether an answer really came back. With no client it answers "one
    domain" itself -- the dry run."""

    def __init__(self, client=None):
        self.client = client
        self.prompt = ""
        self.answered = False
        self.sent: dict = {}
        self.raw: str | None = None

    async def chat(self, **kwargs):
        self.answered = False
        self.raw = None
        self.prompt = kwargs["messages"][0]["content"]
        # Kept for --json-out: the request as sent (the typed plan schema
        # travels as `format`) and the model text before the parser saw it.
        self.sent = kwargs
        if self.client is None:
            response = SimpleNamespace(message=SimpleNamespace(content="null"))
        else:
            response = await self.client.chat(**kwargs)
        self.answered = True
        self.raw = response.message.content
        return response


async def _planner(roles_config: dict, *, paired: bool, names: list[str], model: str | None):
    """A real planner over a real router and manager; only the pairing rows
    are stand-ins."""
    from services.agent_router import AgentRouter
    from services.mcp_client import MCPManager, MCPServerConfig, MCPServerState
    from services.orchestrator import QueryOrchestrator
    from services.peer_mcp_registry import sync_peers
    from utils.config import settings

    manager = MCPManager()
    # Every server a role names counts as connected, as on a healthy instance.
    for role in roles_config.get("roles", {}).values():
        for server in (role.get("mcp_servers") or []):
            state = MCPServerState(config=MCPServerConfig(name=server))
            state.connected = True
            manager._servers[server] = state
    rows = []
    if paired:
        rows = [
            SimpleNamespace(id=i, remote_pubkey=f"{i:02x}" * 32,
                            remote_display_name="alex", remote_instance_name=name)
            for i, name in enumerate(names or [None], start=1)
        ]
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    settings.federation_peer_name_in_router_prompt_enabled = bool(names)
    await sync_peers(manager, db)
    router = AgentRouter(roles_config, mcp_manager=manager)
    # The planner takes model and URL from the FIRST role with an agent loop.
    # The bench decides both, so no per-role override may win.
    for role in router.roles.values():
        role.model = model
        role.ollama_url = None
    return QueryOrchestrator(router, manager)


def _hit(case: dict, plan: str, rule_role: str | None) -> bool:
    if plan in (ERROR, UNPARSED):
        return False
    roles = set() if plan == NO_PLAN else set(plan.split("+"))
    if case["kind"] == "peer":
        return roles <= {rule_role}
    if case["kind"] == "split":
        return len(roles) >= 2 and set(case.get("roles", [])) <= roles
    return plan == NO_PLAN


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", help="APPROVED endpoint serving the planner model (no default)")
    ap.add_argument("--model", help="planner model name (no default)")
    ap.add_argument("--cases", default=str(ROOT / "bin" / "planner-cases-peer.json"))
    ap.add_argument("--roles", default=str(ROOT / "config" / "agent_roles.yaml"))
    ap.add_argument("--instances", default="Nordhaus,Suedhaus",
                    help="names the NAMED variant lists; must match the cases")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--seed", type=int, default=20261115)
    ap.add_argument("--timeout", type=float,
                    help="seconds per call (default: the configured router timeout)")
    ap.add_argument("--planner", choices=("typed", "free"), default="typed",
                    help="typed: the JSON-schema planner (needs a /v1 endpoint); free: the "
                         "free-text prompt. Pinned, never taken from the environment")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json-out", metavar="FILE",
                    help="also write every job (messages sent, RAW model text, parsed plan, "
                         "verdict, latency) to FILE")
    args = ap.parse_args()
    if not args.dry_run and not (args.url and args.model):
        ap.error("--url and --model are both required (or use --dry-run)")

    import services.orchestrator as orchestrator_module
    from services.agent_router import load_roles_config
    from utils import llm_client
    from utils.config import settings

    # One endpoint, no way around it.
    settings.ollama_fallback_url = ""
    settings.llm_openai_fallback_enabled = False
    openai_style = bool(args.url) and "/v1" in args.url
    settings.llm_openai_base_url = args.url if openai_style else None
    if openai_style:
        settings.llm_openai_model = args.model
        settings.llm_openai_for_agent = True
    # Truthy in both modes: without a planner URL the planner would use the
    # `ollama` object it is handed instead of resolving its own client.
    settings.agent_ollama_url = args.url or "http://dry-run.invalid"
    settings.orchestrator_typed_planner = args.planner == "typed"
    typed_ran = settings.orchestrator_typed_planner and openai_style
    if args.timeout:
        settings.agent_router_timeout = args.timeout
    llm_client.clear_client_cache()

    real_get_agent_client = orchestrator_module.get_agent_client
    recorder = _Recorder()

    def _recorded_client(*a, **kw):
        if args.dry_run:
            return recorder, "dry-run"
        client, url = real_get_agent_client(*a, **kw)
        recorder.client = client
        return recorder, url

    orchestrator_module.get_agent_client = _recorded_client

    roles_config = load_roles_config(args.roles)
    names = [n.strip() for n in args.instances.split(",") if n.strip()]
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    model = args.model or "dry-run"
    planners = {
        "BEFORE": await _planner(roles_config, paired=False, names=[], model=model),
        "AFTER": await _planner(roles_config, paired=True, names=[], model=model),
        "NAMED": await _planner(roles_config, paired=True, names=names, model=model),
    }
    rule_role = planners["NAMED"].router.federation_role_name()
    ollama = SimpleNamespace(client=recorder)

    if args.dry_run:
        for label, planner in planners.items():
            await planner.detect_multi_domain(cases[0]["task"], ollama, lang="de")
            print(f"===== {label} (de) =====")
            print(recorder.prompt)
        return 0

    jobs = [
        (label, index, rep)
        for label in planners for index in range(len(cases)) for rep in range(args.reps)
    ]
    random.Random(args.seed).shuffle(jobs)
    seen: dict[tuple[str, int], Counter] = defaultdict(Counter)
    records: list[dict] = []
    def _write(**extra) -> None:
        if not args.json_out:
            return
        Path(args.json_out).write_text(json.dumps({
            "meta": {"bench": "planner", "model": args.model, "url": args.url,
                     "url_style": "openai" if openai_style else "ollama", "reps": args.reps,
                     "seed": args.seed, "cases_file": args.cases, "federation_role": rule_role,
                     "orchestrator_typed_planner": settings.orchestrator_typed_planner,
                     "typed_planner_ran": typed_ran, **extra},
            "jobs": records,
        }, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        print(f"json-out: {len(records)} job(s) -> {args.json_out}", file=sys.stderr)

    try:
        for n, (label, index, rep) in enumerate(jobs, start=1):
            case = cases[index]
            recorder.answered = False
            recorder.raw = None
            started = time.perf_counter()
            plan = await planners[label].detect_multi_domain(
                case["task"], ollama, lang=case.get("lang", "de"))
            latency = round(time.perf_counter() - started, 3)
            if not recorder.answered:
                outcome = ERROR
            elif not plan and not plan_parsed(recorder.raw):
                outcome = UNPARSED
            elif not plan:
                outcome = NO_PLAN
            else:
                outcome = "+".join(sq["role"] for sq in plan)
            seen[(label, index)][outcome] += 1
            if args.json_out:
                sent = recorder.sent
                records.append({
                    "bench": "planner", "variant": label, "case": index, "kind": case["kind"],
                    "task": case["task"], "lang": case.get("lang", "de"), "rep": rep,
                    "model": sent.get("model"), "messages": sent.get("messages"),
                    "options": sent.get("options"),
                    "chat_kwargs": {k: v for k, v in sent.items()
                                    if k not in ("model", "messages", "options")},
                    "raw": recorder.raw, "parsed": plan, "outcome": outcome,
                    "plan_parsed": outcome not in (ERROR, UNPARSED),
                    "checks": None if outcome == ERROR else {
                        "hit": _hit(case, outcome, rule_role),
                        # The name-free rule cannot know a bare instance name.
                        "scored": not (label == "AFTER" and case.get("needs_name")),
                    },
                    "latency_s": latency,
                })
            print(f"\r{n}/{len(jobs)}", end="", file=sys.stderr)
    except BaseException as exc:
        # A run that dies still writes what it collected.
        _write(complete=False, aborted_by=f"{type(exc).__name__}: {exc}")
        raise
    print(file=sys.stderr)

    totals: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    print(f"model={args.model} url-style={'openai' if openai_style else 'ollama'} "
          f"reps={args.reps} federation role={rule_role} "
          f"planner={'typed (JSON schema)' if typed_ran else 'free text'}"
          + ("" if typed_ran or args.planner == "free" else " -- typed was asked for, but needs a /v1 endpoint"))
    print("PLANNER CALL ONLY -- not end to end: the router decides before it "
          "whether a turn gets here, the sub-agents act after it.\n")
    print(f"{'kind':7} " + " ".join(f"{label:34}" for label in planners) + " task")
    for index, case in enumerate(cases):
        cells = []
        for label in planners:
            counts = seen[(label, index)]
            hits = sum(c for plan, c in counts.items() if _hit(case, plan, rule_role))
            # The name-free rule cannot know a bare instance name.
            scored = not (label == "AFTER" and case.get("needs_name"))
            if scored:
                totals[(label, case["kind"])][0] += hits
                totals[(label, case["kind"])][1] += args.reps
            got = ",".join(f"{plan}x{c}" for plan, c in counts.most_common())
            cells.append(f"{hits}/{args.reps}{'' if scored else '*'} {got}"[:34].ljust(34))
        print(f"{case['kind']:7} " + " ".join(cells) + f" {case['task']}")
    print("\n* not scored: the name-free rule cannot know a bare instance name")
    for kind in ("peer", "split", "single"):
        print(f"{kind:7} " + "  ".join(
            f"{label} {totals[(label, kind)][0]}/{totals[(label, kind)][1]}"
            for label in planners))
    unparsed = sum(c[UNPARSED] for c in seen.values())
    if unparsed:
        print(f"\n{unparsed} answer(s) the planner could not read -- counted as misses")
    if args.reps > 1:
        # The planner always sends temperature 0.
        print(f"every call ran at temperature 0: the {args.reps} repetitions of a case are the "
              "same sample asked again (they show stability), not independent trials")
    errors = sum(c[ERROR] for c in seen.values())
    if errors:
        print(f"\n🛑 {errors} call(s) did not come back -- those rows are not a measurement")
    _write(complete=True, unparsed=unparsed, errors=errors)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
