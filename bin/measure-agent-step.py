#!/usr/bin/env python3
"""Measures ONE STEP of the agent loop against a real model instead of guessing.

The agent does not use native tool calling: a step is one chat call whose
answer is a JSON object in the prompt's own format -- one tool call, several
parallel ones, or the final answer. Whether a model picks the right tool with
the right parameters, keeps to that format, stops after a tool result and
stays honest after a failed one is what decides whether it can drive the
loop. This bench says so per case, for one model at one endpoint; run it
twice to compare two models, and with `--json-out` to read the raw answers
while tuning a prompt.

What a case is
--------------
    role      the agent role that gets the turn (the router is not asked)
    message   the user's message; `lang` de (default) or en
    room      optional: the room the user is in
    history   optional: earlier turns of the conversation [{role, content}]
    steps     optional: what THIS turn already did -- tool calls with their
              results [{tool, parameters, success, message, data}]. The step
              under test is the one after them.
    expect    action     a tool name, `final_answer`, or a list of acceptable ones
              params     for a tool call: key -> value, list of acceptable
                         values, or `re:<pattern>`; compared loosely. A key
                         `a|b` accepts either parameter. `null` = the
                         parameter must be absent, `not:<pattern>` = absent
                         or not matching (both for every name of `a|b`).
                         Where several tools are acceptable: one such set
                         per tool name
              parallel   tool names that must ALL come back in one reply
                         (an entry may be a list of alternatives); with it,
                         `params` holds one set per tool name
              not_action tool names that must not be called
              answer     regex the final answer has to match
              answer_not regex it must NOT match (a made-up success)

What counts -- every check is reported on its own
-------------------------------------------------
    json_valid      the real parser got a usable object out of the reply:
                    a tool call, an `actions` list or a final answer
    loop_ok         the real loop TOOK the reply as a JSON step: no retry, no
                    unknown tool, and not as the raw-text answer it makes of
                    a reply it could not parse
    action_ok       the expected action (or all the parallel ones), nothing
                    forbidden
    params_ok       the expected parameters, where the case names some
    answer_ok       the final answer matches `answer` and not `answer_not`
    no_think_leak   no <think> tag and no prose before the JSON
    no_extra_text   nothing at all outside the JSON object (code fences count)
    answer_lang_ok  a final answer is in the case's language (stop-word count,
                    cheap; undecidable answers are not scored)
A case is a hit when action_ok, params_ok and answer_ok hold, as far as the
case asks for them. The format checks do not enter the hit.

Nothing is reconstructed
------------------------
The step runs through the real `AgentService._run_impl`: prompt from
`prompts/agent.yaml` via `_build_agent_prompt`, token budget, system message,
options, thinking switch, the chat call itself and `_parse_agent_json`. The
tool list is the real one too: `AgentToolRegistry.create` over a real
`MCPManager` that read the real `config/mcp_servers.yaml` (prompt_tools,
tool_hints) and the role's lists from `config/agent_roles.yaml`, plus the
internal tools from the code. Only the MCP servers are stand-ins:
`bin/agent-step-tools.json` holds the tool lists they answer with, captured
from the servers, so the bench needs none of them running.

The bench stops the loop at the first thing it yields for the step, before
any tool would run. Earlier steps of a case (`steps`) are written into the
loop's context the way the loop writes them.

🛑 `--url` and `--model` have NO default
---------------------------------------
Point this ONLY at an endpoint its owner approved for it. A URL containing
`/v1` is used the way production uses llama-server (OpenAI-compatible);
anything else as an Ollama endpoint. Every fallback is switched off. Every
role runs on `--model`: the per-role `model:` overrides in the roles file are
ignored, because the question is what THIS model does with each role prompt.

    docker exec -w /<copy>/src/backend -e PYTHONPATH=/<copy>/src/backend \\
        renfield-backend python /<copy>/bin/measure-agent-step.py \\
        --url http://<approved-endpoint>/v1 --model <model> --reps 3 \\
        --json-out /tmp/agent-step.json

`--dry-run` prints the messages of one case per role (or of the `--only`
cases) and the prompt size of every case, checks that every tool a case
expects exists in its role, and calls nothing.

🛑 What it does NOT measure
---------------------------
- the router (which role gets the turn) and the planner -- see
  `measure-router.py`, `measure-planner.py`
- the tool preselection: a role with more than six tools asks the model for
  a shortlist first. Here every case sees its role's FULL tool list, or with
  `--max-tools N` the first N in registry order with the tools the case
  expects moved to the front (a deterministic stand-in, not the preselection)
- tool execution and multi-step loops: one step, then stop
- the retry: the loop answers an empty or unusable reply with a second call.
  Here that second call is refused and the job counts as it stands;
  `retry_wanted` says how often production would have asked again
- what the instance has learned: tool corrections, tool-health warnings and
  skills come from the database, which this bench must not touch. Memory,
  document and personality context are empty as well
- plugin hooks other than the internal tools (`filter_agent_tools`,
  `agent_system_prompt`), paired peers, per-server tool overrides from the
  admin UI

A failed call is reported as ERROR and never counted as a hit or a miss. The
jobs are INTERLEAVED and shuffled across cases and repetitions.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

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

FINAL = "final_answer"
HIT_CHECKS = ("action_ok", "params_ok", "answer_ok")
FORMAT_CHECKS = ("json_valid", "loop_ok", "no_think_leak", "no_extra_text", "answer_lang_ok")
CHECKS = HIT_CHECKS + FORMAT_CHECKS
DRY_ANSWER = json.dumps({"action": FINAL, "answer": "dry run", "reason": "dry run"})

_STOP_WORDS = {
    "de": {
        "der", "die", "das", "und", "ist", "nicht", "ich", "ein", "eine", "im", "es", "auf",
        "für", "mit", "den", "zu", "du", "wurde", "habe", "kann", "sind", "gerade", "bitte",
        "leider", "keine", "kein", "dein", "deine", "wird", "sie", "hat", "von", "dem", "noch",
        "nach", "dir", "aus", "bei", "oder", "aber", "auch", "grad", "uhr", "heute",
    },
    "en": {
        "the", "is", "and", "not", "you", "your", "it", "in", "on", "of", "to", "for", "was",
        "were", "has", "have", "are", "this", "that", "with", "i", "can", "could", "there",
        "no", "sorry", "been", "will", "at", "be", "from", "or", "but", "any", "which",
        "currently", "please",
    },
}


def answer_language(text: str) -> str | None:
    """de / en by counting stop words; None when it cannot be told."""
    words = re.findall(r"[a-zäöüß]+", text.lower())
    score = {lang: sum(w in stop for w in words) for lang, stop in _STOP_WORDS.items()}
    score["de"] += sum(ch in "äöüß" for ch in text.lower()) > 0
    if score["de"] == score["en"]:
        return None
    return max(score, key=score.get)


def read_reply(raw: str, registry) -> dict:
    """What the reply says, read with the loop's own parser and name
    resolution: the calls it asks for, or the final answer."""
    from services.agent_service import _answer_without_action, _parse_agent_json

    parsed = _parse_agent_json(raw)
    reply = {"parsed": parsed, "calls": [], "answer": None, "shape": None}
    if not isinstance(parsed, dict):
        return reply
    listed = parsed.get("actions")
    if isinstance(listed, list) and any(isinstance(a, dict) and a.get("action") for a in listed):
        reply["shape"] = "actions"
        entries = [a for a in listed if isinstance(a, dict) and a.get("action")]
    elif "action" in parsed:
        reply["shape"] = "action"
        entries = [parsed]
    else:
        repaired = _answer_without_action(parsed)
        if repaired is None:
            return reply
        reply["shape"] = "bare_answer"
        entries = [repaired]
    for entry in entries:
        name = str(entry.get("action", ""))
        if name == FINAL:
            reply["answer"] = entry.get("answer") if isinstance(entry.get("answer"), str) else ""
            continue
        reply["calls"].append({
            "tool": registry.resolve_tool_name(name) or name,
            "as_written": name,
            "parameters": entry.get("parameters") if isinstance(entry.get("parameters"), dict) else {},
        })
    return reply


def judge(case: dict, raw: str, reply: dict, loop: dict) -> dict:
    """One verdict per check: True, False, or None where the check does not
    apply to this case or this reply."""
    expect = case.get("expect", {})
    lang = case.get("lang", "de")
    called = [call["tool"] for call in reply["calls"]]
    answered = reply["answer"] is not None
    got = called + ([FINAL] if answered else [])

    accepted = expect.get("action")
    accepted = [accepted] if isinstance(accepted, str) else list(accepted or [])
    parallel = expect.get("parallel")
    forbidden = set(expect.get("not_action", []))
    if parallel:
        action_ok = reply["shape"] == "actions" and all(
            set([entry] if isinstance(entry, str) else entry) & set(called)
            for entry in parallel)
    elif accepted:
        action_ok = bool(got) and all(name in accepted for name in got)
    else:
        action_ok = None
    if action_ok is not None and forbidden & set(called):
        action_ok = False
    if action_ok is None and forbidden:
        action_ok = bool(got) and not forbidden & set(called)

    params_ok = None
    failed_params: list[str] = []
    wanted = expect.get("params")
    if wanted and called and not answered:
        # `params` is either one set for the call, or one set per tool name.
        per_tool = wanted if all(k.startswith(("mcp.", "internal.")) for k in wanted) else None
        params_ok = True
        for call in reply["calls"]:
            want = per_tool.get(call["tool"]) if per_tool is not None else wanted
            if want is None:
                continue
            ok, failed = params_match(want, call["parameters"])
            params_ok = params_ok and ok
            failed_params += failed
        if action_ok is False:
            params_ok = None  # the wrong tool's parameters say nothing

    answer_ok = None
    if answered and (expect.get("answer") or expect.get("answer_not")):
        answer_ok = True
        if expect.get("answer"):
            answer_ok = re.search(expect["answer"], reply["answer"], re.I | re.S) is not None
        if expect.get("answer_not") and re.search(expect["answer_not"], reply["answer"], re.I | re.S):
            answer_ok = False

    answer_lang_ok = None
    if answered and reply["answer"].strip():
        detected = answer_language(reply["answer"])
        answer_lang_ok = None if detected is None else detected == lang

    return {
        "json_valid": reply["shape"] is not None,
        # The loop hands a reply it could not parse on as a raw-text final
        # answer -- it "took" it, but not as the JSON step this check is about.
        "loop_ok": loop["accepted"] and reply["shape"] is not None,
        "action_ok": action_ok,
        "params_ok": params_ok,
        "answer_ok": answer_ok,
        **format_checks(raw),
        "answer_lang_ok": answer_lang_ok,
        "_failed_params": failed_params,
    }


def is_hit(checks: dict) -> bool:
    return all(checks[name] is not False for name in HIT_CHECKS) and any(
        checks[name] is True for name in HIT_CHECKS)


def got_label(reply: dict) -> str:
    if reply["shape"] is None:
        return "unparseable"
    names = [call["tool"].split(".")[-1] for call in reply["calls"]]
    if reply["answer"] is not None:
        names.append(FINAL)
    return "+".join(names) or "nothing"


class StepBench:
    """Builds, per role, what the chat handler builds for a turn, and runs
    one step of the real loop on it."""

    def __init__(self, args, roles_config: dict, recorder: Recorder):
        self.args = args
        self.roles_config = roles_config
        self.recorder = recorder
        self.manager = standin_manager(Path(args.tools))
        self._registries: dict[str, object] = {}

    def role(self, name: str):
        from services.agent_router import AgentRouter

        if not hasattr(self, "_router"):
            self._router = AgentRouter(self.roles_config, mcp_manager=self.manager)
            for role in self._router.roles.values():
                # The bench decides model and endpoint, no per-role override.
                role.model = self.args.model or "dry-run"
                role.ollama_url = None
        if name not in self._router.roles or not self._router.roles[name].has_agent_loop:
            raise SystemExit(f"role {name!r} has no agent loop in {self.args.roles}")
        return self._router.roles[name]

    async def registry(self, role_name: str):
        from services.agent_tools import AgentToolRegistry

        if role_name not in self._registries:
            role = self.role(role_name)
            self._registries[role_name] = await AgentToolRegistry.create(
                mcp_manager=self.manager,
                server_filter=role.mcp_servers,
                federation=role.federation,
                internal_filter=role.internal_tools,
            )
        return self._registries[role_name]

    def expected_tools(self, case: dict) -> list[str]:
        expect = case.get("expect", {})
        action = expect.get("action") or []
        names = [action] if isinstance(action, str) else list(action)
        for entry in expect.get("parallel", []):
            names += [entry] if isinstance(entry, str) else entry
        names += expect.get("not_action", [])
        names += [step["tool"] for step in case.get("steps", [])]
        return [n for n in dict.fromkeys(names) if n != FINAL]

    async def tool_selection(self, case: dict) -> dict | None:
        """None = the role's whole list. With --max-tools the first N in
        registry order, the tools the case is about moved to the front."""
        registry = await self.registry(case["role"])
        cap = self.args.max_tools
        if not cap or len(registry.get_tool_names()) <= cap:
            return None
        names = self.expected_tools(case) + registry.get_tool_names()
        names = [n for n in dict.fromkeys(names) if registry.get_tool(n)][:cap]
        return {name: registry.get_tool(name) for name in names}

    async def run_step(self, case: dict) -> dict:
        from services.agent_service import AgentContext, AgentService, AgentStep, _truncate
        from services.daypart_service import build_time_context

        lang = case.get("lang", "de")
        role = self.role(case["role"])
        registry = await self.registry(case["role"])
        agent = AgentService(registry, role=role)
        if self.args.timeout:
            agent.step_timeout = self.args.timeout
        selection = await self.tool_selection(case)

        async def _no_preselection(*_a, **_kw):
            return selection

        agent._preselect_tools = _no_preselection
        agent._preselected_tools = selection

        context = AgentContext(original_message=case["message"])
        for number, step in enumerate(case.get("steps", []), start=1):
            # As the loop records an executed call: the call, then its result
            # as "<message> | Daten: <json>" with the structured data beside it.
            context.steps.append(AgentStep(
                step_number=number, step_type="tool_call", tool=step["tool"],
                parameters=step.get("parameters", {}), reason=step.get("reason", "")))
            summary = step.get("message", "")
            if step.get("data"):
                label = "Data" if lang == "en" else "Daten"
                summary = f"{summary} | {label}: {json.dumps(step['data'], ensure_ascii=False)}"
            context.steps.append(AgentStep(
                step_number=number, step_type="tool_result", content=_truncate(summary),
                tool=step["tool"], success=step.get("success", True), data=step.get("data")))

        self.recorder.reset()
        yielded = None
        loop = agent._run_impl(
            context,
            message=case["message"],
            ollama=SimpleNamespace(default_lang=lang, client=self.recorder),
            executor=None,
            conversation_history=case.get("history"),
            room_context={"room_name": case["room"]} if case.get("room") else None,
            lang=lang,
            time_context=build_time_context(lang=lang),
        )
        try:
            async for step in loop:
                if step.step_number >= 1:  # step 0 is the "thinking" notice
                    yielded = step
                    break
        finally:
            await loop.aclose()
        return {
            "tools_in_prompt": len(selection) if selection is not None else len(registry.get_tool_names()),
            "yielded": yielded,
            "registry": registry,
        }


def print_messages(case: dict, call: dict) -> None:
    print(f"===== {case['id']}  role={case['role']}  lang={case.get('lang', 'de')} =====")
    print(f"--- options: {call['options']}  kwargs: {call['kwargs']}")
    for message in call["messages"]:
        print(f"--- {message['role']} ---")
        print(message["content"])
    print()


def rate(pair: list[int]) -> str:
    return f"{pair[0]}/{pair[1]}" if pair[1] else "-"


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_common_arguments(ap)
    ap.add_argument("--cases", action="append",
                    help="JSON case file; repeatable (default: bin/agent-step-cases.json)")
    ap.add_argument("--roles", default=str(ROOT / "config" / "agent_roles.yaml"))
    ap.add_argument("--tools", default=str(TOOLS_FIXTURE),
                    help="the stand-in MCP tool lists")
    ap.add_argument("--max-tools", type=int, metavar="N",
                    help="cap the tool list of a case at N (default: the role's full list)")
    ap.add_argument("--now", default="2026-11-16T10:30:00",
                    help="the clock the time context is built from (a fixed one, so "
                         "two runs send the same prompt)")
    ap.add_argument("--list-tools", action="store_true",
                    help="print every role's tool list with parameter names and stop")
    args = ap.parse_args()
    if not (args.dry_run or args.list_tools) and not (args.url and args.model):
        ap.error("--url and --model are both required (or use --dry-run)")
    offline = args.dry_run or args.list_tools
    quiet_backend_logs(args.verbose)

    import services.agent_service as agent_module
    import services.daypart_service as daypart
    from ha_glue.bootstrap import ha_glue_register_tools
    from services.agent_router import load_roles_config
    from utils.circuit_breaker import agent_circuit_breaker
    from utils.config import settings
    from utils.hooks import _hooks, register_hook
    from utils.llm_client import effective_agent_num_ctx, get_classification_chat_kwargs

    openai_style = pin_endpoint(None if offline else args.url, args.model, ("agent",))
    forbid_database()
    if args.think == "off":
        force_think_off(agent_module)
    # The tool list must not depend on which features the machine running the
    # bench happens to have switched on: all on, as on the household instance.
    settings.contact_points_enabled = True
    settings.telephony_enabled = True
    settings.telephony_outbound_enabled = True
    settings.agent_parallel_tools = True
    settings.tool_health_tracking_enabled = False
    settings.skills_enabled = False
    fixed_now = datetime.fromisoformat(args.now)
    real_now_local = daypart._now_local
    daypart._now_local = lambda _now=None: real_now_local(_now or fixed_now)
    # The internal tools reach the registry through this hook in production.
    if ha_glue_register_tools not in _hooks.get("register_tools", []):
        register_hook("register_tools", ha_glue_register_tools)

    recorder = Recorder(DRY_ANSWER, max_calls=1)
    real_get_agent_client = agent_module.get_agent_client

    def _recorded_client(*a, **kw):
        if offline:
            return recorder, "dry-run"
        client, url = real_get_agent_client(*a, **kw)
        recorder.client = client
        return recorder, url

    agent_module.get_agent_client = _recorded_client

    bench = StepBench(args, load_roles_config(args.roles), recorder)
    cases = load_cases(args.cases or [str(ROOT / "bin" / "agent-step-cases.json")], args.only)

    if args.list_tools:
        for role_name in sorted({case["role"] for case in cases}):
            registry = await bench.registry(role_name)
            print(f"===== {role_name}: {len(registry.get_tool_names())} tools =====")
            for name in registry.get_tool_names():
                print(f"  {name}({', '.join(registry.get_tool(name).parameters)})")
        return 0

    # A case that expects a tool its role does not have measures a typo.
    unknown = []
    for case in cases:
        registry = await bench.registry(case["role"])
        unknown += [f"{case['id']}: {name}" for name in bench.expected_tools(case)
                    if not registry.get_tool(name)]
    if unknown:
        print("tools a case names that its role does not have:\n  " + "\n  ".join(unknown),
              file=sys.stderr)
        return 2

    model = args.model or "dry-run"
    chat_kwargs = agent_module.get_classification_chat_kwargs(model)
    header = {
        "bench": "agent-step", "model": args.model, "url": args.url,
        "url_style": "openai" if openai_style else "ollama", "reps": args.reps,
        "seed": args.seed, "think": args.think, "chat_kwargs": chat_kwargs,
        "max_tools": args.max_tools, "now": args.now,
        "num_ctx_budget": effective_agent_num_ctx(), "cases": len(cases),
    }

    if args.dry_run:
        shown = set()
        print(f"{'case':34} {'role':11} {'tools':>5} {'chars':>7}")
        sizes = []
        for case in cases:
            result = await bench.run_step(case)
            call = recorder.calls[0]
            chars = sum(len(m["content"]) for m in call["messages"])
            sizes.append((case, call, result["tools_in_prompt"], chars))
            print(f"{case['id']:34} {case['role']:11} {result['tools_in_prompt']:>5} {chars:>7}")
        print(f"\nthinking switch for model {model!r}: "
              f"{get_classification_chat_kwargs(model) or 'none sent'} "
              f"(--think {args.think} sends {chat_kwargs or 'nothing'})\n")
        for case, call, _tools, _chars in sizes:
            if args.only or case["role"] not in shown:
                shown.add(case["role"])
                print_messages(case, call)
        return 0

    jobs = [(index, rep) for index in range(len(cases)) for rep in range(args.reps)]
    random.Random(args.seed).shuffle(jobs)
    records: list[dict] = []
    with saved_on_failure(args.json_out, header, records):
        for n, (index, rep) in enumerate(jobs, start=1):
            case = cases[index]
            # A dead endpoint must show as ERROR on every job, not open the
            # breaker and turn the rest into calls that were never made.
            await agent_circuit_breaker.record_success()
            result = await bench.run_step(case)
            call = recorder.calls[0] if recorder.calls else {}
            record = {
                "case": case["id"], "category": case.get("category"), "role": case["role"],
                "rep": rep, "lang": case.get("lang", "de"),
                "tools_in_prompt": result["tools_in_prompt"],
                "messages": call.get("messages"), "options": call.get("options"),
                "chat_kwargs": call.get("kwargs"), "latency_s": call.get("latency_s"),
            }
            if not recorder.answered:
                record.update(outcome=ERROR, error=call.get("error", "no call was made"))
            else:
                raw = call["raw"]
                reply = read_reply(raw, result["registry"])
                yielded = result["yielded"]
                loop = {
                    "accepted": recorder.refused == 0 and yielded is not None
                                and yielded.step_type in ("tool_call", "final_answer"),
                    "retry_wanted": recorder.refused > 0,
                    "step_type": getattr(yielded, "step_type", None),
                    "tool": getattr(yielded, "tool", None),
                }
                checks = judge(case, raw, reply, loop)
                failed_params = checks.pop("_failed_params")
                record.update(
                    outcome="hit" if is_hit(checks) else "miss", raw=raw,
                    thinking=call["thinking"], truncated=call["truncated"],
                    parsed=reply["parsed"], shape=reply["shape"], calls=reply["calls"],
                    answer=reply["answer"], got=got_label(reply), loop=loop,
                    checks=checks, failed_params=failed_params)
            records.append(record)
            print(f"\r{n}/{len(jobs)}", end="", file=sys.stderr)
    print(file=sys.stderr)
    write_json_out(args.json_out, {**header, "complete": True}, records)

    by_case: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        by_case[record["case"]].append(record)
    totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    per_role: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    per_category: dict[str, list[int]] = defaultdict(lambda: [0, 0])

    print(f"model={args.model} url-style={header['url_style']} reps={args.reps} "
          f"think={args.think} chat-kwargs={chat_kwargs or 'none'} "
          f"max-tools={args.max_tools or 'role list'}")
    print("ONE AGENT STEP -- not end to end: no router, no planner, no tool "
          "preselection, no tool runs, no second step.\n")
    short = {"json_valid": "json", "loop_ok": "loop", "action_ok": "act", "params_ok": "par",
             "answer_ok": "ans", "no_think_leak": "nothk", "no_extra_text": "noext",
             "answer_lang_ok": "lang"}
    print(f"{'case':34} {'role':11} {'hit':>5} "
          + " ".join(f"{short[c]:>5}" for c in CHECKS) + "  got")
    for case in cases:
        runs = by_case[case["id"]]
        scored = [r for r in runs if r["outcome"] != ERROR]
        hits = sum(r["outcome"] == "hit" for r in scored)
        for bucket in (per_role[case["role"]], per_category[case.get("category", "-")]):
            bucket[0] += hits
            bucket[1] += len(scored)
        cells = []
        for check in CHECKS:
            applies = [r for r in scored if r["checks"][check] is not None]
            passed = sum(r["checks"][check] for r in applies)
            totals[check][0] += passed
            totals[check][1] += len(applies)
            cells.append(f"{rate([passed, len(applies)]):>5}")
        seen: dict[str, int] = defaultdict(int)
        for r in runs:
            seen[ERROR if r["outcome"] == ERROR else r["got"]] += 1
        got = ",".join(f"{label}x{count}" for label, count in sorted(seen.items(), key=lambda kv: -kv[1]))
        print(f"{case['id']:34} {case['role']:11} {rate([hits, len(scored)]):>5} "
              + " ".join(cells) + f"  {got}")

    scored_all = [r for r in records if r["outcome"] != ERROR]
    print("\nper check (passed / jobs the check applies to):")
    for check in CHECKS:
        print(f"  {check:15} {rate(totals[check])}")
    print("per role (hits / jobs):      "
          + "  ".join(f"{name} {rate(pair)}" for name, pair in sorted(per_role.items())))
    print("per category (hits / jobs):  "
          + "  ".join(f"{name} {rate(pair)}" for name, pair in sorted(per_category.items())))
    print(f"all: {sum(r['outcome'] == 'hit' for r in scored_all)}/{len(scored_all)} hits")
    retries = sum(r["loop"]["retry_wanted"] for r in scored_all)
    thinking = sum(bool(r["thinking"]) for r in scored_all)
    truncated = sum(bool(r["truncated"]) for r in scored_all)
    latencies = sorted(r["latency_s"] for r in scored_all if r["latency_s"] is not None)
    if latencies:
        print(f"latency: median {latencies[len(latencies) // 2]:.1f}s  max {latencies[-1]:.1f}s")
    print(f"retry_wanted: {retries}  (replies the loop would have answered with a second call)")
    print(f"reasoning text returned beside the answer: {thinking} job(s)   "
          f"cut off at the token cap: {truncated} job(s)")
    note = repetition_note(args.reps, [(r.get("options") or {}).get("temperature") for r in records])
    if note:
        print(note)
    errors = len(records) - len(scored_all)
    if errors:
        print(f"\n🛑 {errors} call(s) did not come back -- those jobs are not a measurement")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
