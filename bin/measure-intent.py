#!/usr/bin/env python3
"""Measures the INTENT EXTRACTION of the voice path against a real model.

A satellite turn does not go through the router: `OllamaService.extract_intent`
asks the model which intent a spoken sentence carries and with which
parameters, and the answer is executed. `tests/eval/golden_dataset.json` holds
37 curated sentences, but its test hands the router a mocked model that
returns the expected answer -- it checks the wiring, not a model. This bench
sends the same sentences (and, with a second `--cases`, the colloquial ones in
`bin/intent-cases-voice.json`) through the real `extract_intent` to one model
at one endpoint.

What a case is
--------------
The golden file's own fields: `id`, `input`, `lang`, `expected_role`. A case
may add `expected_intent` (a name or a list of acceptable ones),
`expected_params` (key -> value, list of acceptable values or `re:<pattern>`,
compared loosely; a key `a|b` accepts either parameter), `room` (the room the
satellite stands in) and `history` (earlier turns).

What counts -- every check is reported on its own
-------------------------------------------------
    json_valid     the real parser got an object with an `intent` out of the
                   first reply
    intent_ok      the intent `extract_intent` returned is right. With
                   `expected_intent`: one of those names. Without (the golden
                   file names a ROLE, not an intent): an intent that belongs
                   to the role -- an `mcp.<server>.*` tool of a server the
                   role lists in `config/agent_roles.yaml`, an `internal.*`
                   tool it lists, `knowledge.*` for knowledge,
                   `general.conversation` for conversation, any tool at all
                   for `general` (the cross-domain role)
    ranked_ok      the right intent is anywhere among the up to three ranked
                   intents the prompt asks for
    params_ok      the expected parameters, where the case names some and the
                   intent is right
    no_think_leak  no <think> tag and no prose before the JSON
    no_extra_text  nothing at all outside the JSON object (code fences count)
A case is a hit when intent_ok and params_ok hold, as far as the case asks.

A case whose role has NO intent on offer in the prompt cannot be answered
right by any model. Such cases are marked `n/a` and kept out of the totals:
they say something about the intent list, not about the model.

Nothing is reconstructed
------------------------
The real `extract_intent` builds the prompt from `prompts/intent.yaml` and the
real `IntentRegistry`, sends it with its real options, retries the way it
does and parses the answer itself. The registry is fed as at start-up: from
an `MCPManager` that read the real `config/mcp_servers.yaml`, plus the
presence intents. The MCP servers are stand-ins (their tool lists come from
`bin/agent-step-tools.json`), and so is Home Assistant: the real entity
ranking (`ha_build_entity_context`) runs over the invented entities in
`bin/intent-entities.json` (`--no-entities` leaves the block out).

🛑 `--url` and `--model` have NO default
---------------------------------------
Point this ONLY at an endpoint its owner approved for it. A URL containing
`/v1` is used the way production uses llama-server (OpenAI-compatible);
anything else as an Ollama endpoint. Every fallback is switched off.

    docker exec -w /<copy>/src/backend -e PYTHONPATH=/<copy>/src/backend \\
        renfield-backend python /<copy>/bin/measure-intent.py \\
        --url http://<approved-endpoint>/v1 --model <model> --reps 3 \\
        --cases /<copy>/tests/eval/golden_dataset.json \\
        --cases /<copy>/bin/intent-cases-voice.json --json-out /tmp/intent.json

`--dry-run` prints the prompt of the first case (or of the `--only` cases),
says which cases have no intent on offer, and calls nothing.

🛑 What it does NOT measure
---------------------------
- the five `should_refuse` cases of the golden file: they test the input
  guard, which runs before any model; they are skipped
- what happens after the classification: the keyword override and the
  keyword fallback of the smart-home package (`validate_classified_intent`,
  `intent_fallback_resolve`), the ranked fallback chain and the execution
- learned corrections: they come from the database, which this bench must
  not touch
- the golden file's `expected_keywords`: they describe an answer text, and
  this call returns none

An intent counts only when the MODEL named it in one of its replies. What
`extract_intent` returns after a reply it could not read, or after one that
made it raise, is its own fallback: such a job is a miss, and `got` reads
`unparseable` or `fallback:<intent>`.

A failed call is reported as ERROR and never counted as a hit or a miss --
`extract_intent` swallows a failed call and returns `general.conversation`,
which would read as a hit on every smalltalk case. The jobs are INTERLEAVED
and shuffled across cases and repetitions.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _llm_bench import (
    ERROR,
    ROOT,
    TOOLS_FIXTURE,
    Recorder,
    add_common_arguments,
    forbid_database,
    force_think_off,
    format_checks,
    load_cases,
    params_match,
    pin_endpoint,
    quiet_backend_logs,
    repetition_note,
    saved_on_failure,
    standin_manager,
    write_json_out,
)

HIT_CHECKS = ("intent_ok", "params_ok")
CHECKS = (*HIT_CHECKS, "ranked_ok", "json_valid", "no_think_leak", "no_extra_text")
DRY_ANSWER = json.dumps({"intents": [
    {"intent": "general.conversation", "confidence": 1.0, "parameters": {}}]})


def role_accepts(roles_config: dict, role_name: str, intent: str) -> bool:
    """Does this intent belong to the role the golden file expects?"""
    if not intent:
        return False
    is_tool = intent.startswith(("mcp.", "internal."))
    if role_name == "conversation":
        return intent == "general.conversation"
    if role_name == "knowledge":
        return intent.startswith("knowledge.") or intent == "internal.knowledge_search"
    if role_name == "general":
        return is_tool
    role = roles_config.get("roles", {}).get(role_name) or {}
    if intent.startswith("mcp."):
        return intent.split(".")[1] in (role.get("mcp_servers") or [])
    return intent in (role.get("internal_tools") or [])


def accepts(roles_config: dict, case: dict, intent: str) -> bool:
    wanted = case.get("expected_intent")
    if wanted:
        return intent in ([wanted] if isinstance(wanted, str) else wanted)
    return role_accepts(roles_config, case["expected_role"], intent)


def setup_intent_registry(manager) -> None:
    """Feeds the registry the way `api/lifecycle.py` and the smart-home
    package do at start-up."""
    from ha_glue.services.presence_intents import PRESENCE_INTENTS
    from ha_glue.utils.config import ha_glue_settings
    from services.intent_registry import intent_registry
    from utils.config import settings

    settings.mcp_enabled = True
    settings.rag_enabled = True
    ha_glue_settings.presence_enabled = True
    intent_registry.set_mcp_tools([
        {"intent": tool.namespaced_name, "description": tool.description,
         "server": tool.server_name, "input_schema": tool.input_schema}
        for tool in manager.get_all_tools()
    ])
    intent_registry.set_mcp_examples(manager.get_server_examples())
    intent_registry.set_mcp_prompt_tools(manager.get_prompt_tools_config())
    if PRESENCE_INTENTS not in intent_registry._plugin_integrations:
        intent_registry.add_integration(PRESENCE_INTENTS)


def setup_entities(path: str | None) -> None:
    """The real entity ranking over invented entities: only the fetch from
    Home Assistant is replaced."""
    if not path:
        return
    from ha_glue.integrations.homeassistant import HomeAssistantClient
    from ha_glue.services.intent_context import ha_build_entity_context
    from utils.hooks import _hooks, register_hook

    entities = json.loads(Path(path).read_text(encoding="utf-8"))

    async def _entity_map(_self):
        return entities

    HomeAssistantClient.get_entity_map = _entity_map
    if ha_build_entity_context not in _hooks.get("build_entity_context", []):
        register_hook("build_entity_context", ha_build_entity_context)


def offered_intents(lang: str) -> set[str]:
    from services.intent_registry import intent_registry

    return set(re.findall(r"(?m)^- ([\w.]+):", intent_registry.build_intent_prompt(lang=lang)))


def parse_reply(raw: str) -> dict | None:
    """The reply read with the backend's own parser; None when it holds no
    intent object. The parser is written for an object: on a reply that is
    valid JSON of another kind (`null`, `42`, a list) it raises instead of
    returning None, and that reply is a miss, not the end of the run."""
    from services.ollama_service import OllamaService

    try:
        parsed = OllamaService._parse_intent_json(raw)
    except (TypeError, AttributeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def model_intents(calls: list[dict]) -> set[str]:
    """Every intent the model itself named, over all replies of the job (the
    function retries once): the top one and the ranked ones."""
    named: set[str] = set()
    for call in calls:
        parsed = parse_reply(call.get("raw") or "")
        for entry in [parsed, *((parsed or {}).get("_ranked_intents") or [])]:
            if isinstance(entry, dict) and entry.get("intent"):
                named.add(str(entry["intent"]))
    return named


def got_label(intent: str, named: set[str]) -> str:
    """What the job's `got` column says. An intent the model did not name is
    the function's own fallback -- `general.conversation` after an exception
    in it, `general.unresolved` after a reply it could not read."""
    if intent in named:
        return intent
    return f"fallback:{intent}" if named else "unparseable"


def rate(pair: list[int]) -> str:
    return f"{pair[0]}/{pair[1]}" if pair[1] else "-"


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_common_arguments(ap)
    ap.add_argument("--cases", action="append",
                    help="JSON case file; repeatable (default: tests/eval/golden_dataset.json)")
    ap.add_argument("--roles", default=str(ROOT / "config" / "agent_roles.yaml"))
    ap.add_argument("--tools", default=str(TOOLS_FIXTURE), help="the stand-in MCP tool lists")
    ap.add_argument("--entities", default=str(ROOT / "bin" / "intent-entities.json"),
                    help="the stand-in Home Assistant entities")
    ap.add_argument("--no-entities", action="store_true",
                    help="send the prompt without an entity block")
    args = ap.parse_args()
    if not args.dry_run and not (args.url and args.model):
        ap.error("--url and --model are both required (or use --dry-run)")
    quiet_backend_logs(args.verbose)

    import services.ollama_service as ollama_module
    from services.agent_router import load_roles_config
    from utils.circuit_breaker import llm_circuit_breaker

    openai_style = pin_endpoint(None if args.dry_run else args.url, args.model, ("agent", "chat"))
    forbid_database()
    if args.think == "off":
        force_think_off(ollama_module)
    roles_config = load_roles_config(args.roles)
    manager = standin_manager(Path(args.tools))
    setup_intent_registry(manager)
    setup_entities(None if args.no_entities else args.entities)

    service = ollama_module.OllamaService()
    model = args.model or "dry-run"
    service.model = model
    recorder = Recorder(DRY_ANSWER)
    recorder.client = None if args.dry_run else service.client
    service.client = recorder

    cases = load_cases(args.cases or [str(ROOT / "tests" / "eval" / "golden_dataset.json")],
                       args.only)
    skipped = [case["id"] for case in cases if case.get("should_refuse")]
    cases = [case for case in cases if not case.get("should_refuse")]
    for case in cases:
        if not (case.get("expected_role") or case.get("expected_intent")):
            raise SystemExit(f"case {case['id']}: neither expected_role nor expected_intent")
        offered = offered_intents(case.get("lang", "de")) | {"general.conversation"}
        case["_reachable"] = any(accepts(roles_config, case, name) for name in offered)
    unreachable = [case["id"] for case in cases if not case["_reachable"]]
    chat_kwargs = ollama_module.get_classification_chat_kwargs(model)
    header = {
        "bench": "intent", "model": args.model, "url": args.url,
        "url_style": "openai" if openai_style else "ollama", "reps": args.reps,
        "seed": args.seed, "think": args.think, "chat_kwargs": chat_kwargs,
        "entities": not args.no_entities, "cases": len(cases),
        "skipped_should_refuse": skipped, "no_intent_on_offer": unreachable,
    }

    async def run(case: dict) -> dict:
        recorder.reset()
        return await service.extract_intent(
            case["input"],
            room_context=({"room_name": case["room"], "device_type": "satellite"}
                          if case.get("room") else None),
            conversation_history=case.get("history"),
            lang=case.get("lang", "de"),
        )

    if args.dry_run:
        print(f"{len(cases)} cases, {len(skipped)} should_refuse cases skipped: {skipped}")
        print(f"no intent on offer for the expected role ({len(unreachable)}): {unreachable}")
        print(f"thinking switch for model {model!r}: {chat_kwargs or 'none sent'}\n")
        for case in (cases if args.only else cases[:1]):
            await run(case)
            call = recorder.calls[0]
            print(f"===== {case['id']}  lang={case.get('lang', 'de')} =====")
            print(f"--- options: {call['options']}  kwargs: {call['kwargs']}")
            for message in call["messages"]:
                print(f"--- {message['role']} ---")
                print(message["content"])
            print()
        return 0

    jobs = [(index, rep) for index in range(len(cases)) for rep in range(args.reps)]
    random.Random(args.seed).shuffle(jobs)
    records: list[dict] = []
    with saved_on_failure(args.json_out, header, records):
        for n, (index, rep) in enumerate(jobs, start=1):
            case = cases[index]
            await llm_circuit_breaker.record_success()
            if args.timeout:
                try:
                    result = await asyncio.wait_for(run(case), timeout=args.timeout)
                except TimeoutError:
                    result = None
            else:
                result = await run(case)
            first = recorder.calls[0] if recorder.calls else {}
            record = {
                "case": case["id"], "category": case.get("category"), "rep": rep,
                "lang": case.get("lang", "de"), "reachable": case["_reachable"],
                "messages": first.get("messages"), "options": first.get("options"),
                "chat_kwargs": first.get("kwargs"), "latency_s": first.get("latency_s"),
                "calls": [{k: call.get(k) for k in ("raw", "thinking", "truncated", "latency_s", "error")}
                          for call in recorder.calls],
            }
            if result is None or not recorder.answered or recorder.failed:
                errors = [call["error"] for call in recorder.calls if "error" in call]
                record.update(outcome=ERROR, error=errors[0] if errors else "no answer")
            else:
                raw = first["raw"]
                parsed = parse_reply(raw)
                intent = str(result.get("intent", ""))
                ranked = [str(r.get("intent", "")) for r in result.get("_ranked_intents", [])] or [intent]
                # An intent the model did not name is the function's own
                # fallback -- after a reply it could not read, or after a
                # reply that parsed and then made it raise (`"parameters":
                # null`). It is `general.conversation` in the second case: a
                # hit on every smalltalk case if it counted.
                named = model_intents(recorder.calls)
                from_model = intent in named
                intent_ok = from_model and accepts(roles_config, case, intent)
                params_ok, failed_params = None, []
                if case.get("expected_params") and intent_ok:
                    params_ok, failed_params = params_match(
                        case["expected_params"], result.get("parameters"))
                checks = {
                    "intent_ok": intent_ok,
                    "params_ok": params_ok,
                    "ranked_ok": from_model and any(accepts(roles_config, case, name) for name in ranked),
                    "json_valid": isinstance(parsed, dict) and bool(parsed.get("intent")),
                    **format_checks(raw),
                }
                hit = intent_ok and params_ok is not False
                record.update(
                    outcome="hit" if hit else "miss", raw=raw, thinking=first["thinking"],
                    truncated=first["truncated"], parsed=parsed,
                    result={k: v for k, v in result.items() if k != "_ranked_intents"},
                    ranked=ranked, got=got_label(intent, named), checks=checks,
                    failed_params=failed_params)
            records.append(record)
            print(f"\r{n}/{len(jobs)}", end="", file=sys.stderr)
    print(file=sys.stderr)
    write_json_out(args.json_out, {**header, "complete": True}, records)

    by_case: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        by_case[record["case"]].append(record)
    totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    per_role: dict[str, list[int]] = defaultdict(lambda: [0, 0])

    print(f"model={args.model} url-style={header['url_style']} reps={args.reps} "
          f"think={args.think} chat-kwargs={chat_kwargs or 'none'} "
          f"entities={'yes' if not args.no_entities else 'no'}")
    print("INTENT EXTRACTION ONLY -- the classification as the model gave it: no "
          "keyword override, no fallback chain, nothing executed.\n")
    short = {"intent_ok": "int", "params_ok": "par", "ranked_ok": "rank", "json_valid": "json",
             "no_think_leak": "nothk", "no_extra_text": "noext"}
    print(f"{'case':30} {'expects':13} {'hit':>5} "
          + " ".join(f"{short[c]:>5}" for c in CHECKS) + "  got")
    for case in cases:
        runs = by_case[case["id"]]
        scored = [r for r in runs if r["outcome"] != ERROR]
        hits = sum(r["outcome"] == "hit" for r in scored)
        counted = case["_reachable"]
        role = case.get("expected_role") or "-"
        if counted:
            per_role[role][0] += hits
            per_role[role][1] += len(scored)
        cells = []
        for check in CHECKS:
            applies = [r for r in scored if r["checks"][check] is not None]
            passed = sum(r["checks"][check] for r in applies)
            if counted or check not in ("intent_ok", "params_ok", "ranked_ok"):
                totals[check][0] += passed
                totals[check][1] += len(applies)
            cells.append(f"{rate([passed, len(applies)]):>5}")
        seen: dict[str, int] = defaultdict(int)
        for r in runs:
            seen[ERROR if r["outcome"] == ERROR else r["got"] or "nothing"] += 1
        got = ",".join(f"{label}x{count}" for label, count in sorted(seen.items(), key=lambda kv: -kv[1]))
        hit_cell = rate([hits, len(scored)]) if counted else "n/a"
        print(f"{case['id']:30} {role:13} {hit_cell:>5} " + " ".join(cells) + f"  {got}")

    scored_all = [r for r in records if r["outcome"] != ERROR]
    counted_all = [r for r in scored_all if r["reachable"]]
    print("\nn/a: no intent for the expected role is on offer in the prompt -- "
          "not a model result, kept out of the totals")
    print("per check (passed / jobs the check applies to):")
    for check in CHECKS:
        print(f"  {check:14} {rate(totals[check])}")
    print("per expected role (hits / jobs):  "
          + "  ".join(f"{name} {rate(pair)}" for name, pair in sorted(per_role.items())))
    print(f"all: {sum(r['outcome'] == 'hit' for r in counted_all)}/{len(counted_all)} hits"
          f"   ({len(skipped)} should_refuse cases skipped)")
    latencies = sorted(r["latency_s"] for r in scored_all if r["latency_s"] is not None)
    if latencies:
        print(f"latency of the first call: median {latencies[len(latencies) // 2]:.1f}s  "
              f"max {latencies[-1]:.1f}s")
    print(f"second calls (the function's own retry): {sum(len(r['calls']) > 1 for r in scored_all)}   "
          f"reasoning text returned beside the answer: {sum(bool(r['thinking']) for r in scored_all)}   "
          f"cut off at the token cap: {sum(bool(r['truncated']) for r in scored_all)}")
    note = repetition_note(args.reps, [(r.get("options") or {}).get("temperature") for r in records])
    if note:
        print(note)
    errors = len(records) - len(scored_all)
    if errors:
        print(f"\n🛑 {errors} call(s) did not come back -- those jobs are not a measurement")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
