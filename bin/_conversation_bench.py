"""Conversation bench: cases, scripted tool answers, checks, report.

The pure half of `bin/measure-conversation.py`. The driver
(`tests/backend/test_conversation_bench.py`) runs every conversation through
the real chat WebSocket route; this module decides what a tool call answers,
whether a turn passed, which failure class a miss belongs to, and how a run
aggregates. Nothing here talks to a model or a database, so all of it is
unit-tested (`tests/backend/test_conversation_bench_scoring.py`).

Case file: a JSON list of conversations.

    {"id": "docs-followup-person", "area": "documents",
     "capabilities": ["followup_reference"], "holdout": false,
     "now": "2026-12-22T10:00:00",
     "tools": [{"tool": "mcp.paperless.search_documents",
                "params": {"query": "re:rechnung"},
                "result": {"text": "..."}}],
     "turns": [{"user": "...", "tools": [...],
                "expect": {"role": "documents",
                           "calls": [{"tool": "re:search", "params": {...}}],
                           "no_calls": [...], "max_calls": 4,
                           "answer_has": ["Rechnung", "re:\\b2025\\b"],
                           "answer_lacks": [...], "max_seconds": 45}}]}

A tool script entry answers the first call whose tool name and parameters
match (`tool` and `params` use the matcher grammar below); a turn's own
`tools` are consulted before the conversation's. A `result` is either
`{"text": ...}` (an MCP tool: delivered as the MCP client would deliver it)
or `{"success": ..., "message": ..., "data": ...}` (an internal tool, as its
handler returns it). `"error": true` in a result marks a failed call.

Matcher grammar, shared by tool names, parameters and answer checks:
  - a list is "any of these";
  - `re:<pattern>` is a case-insensitive regular expression search;
  - anything else compares loosely (case, umlauts and separators folded);
  - a parameter key `a|b` is satisfied by either name; the value `null`
    means the parameter must be absent; `not:<x>` means it must not match x.
"""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from pathlib import Path

from _llm_bench import loosely, value_matches

FAILURE_CLASSES = (
    "infrastructure",   # the turn never finished (error frame, timeout, crash)
    "router",           # the outcome failed under a wrong role that ran no tool loop
    "preselect",        # the expected tool was not offered to the agent
    "tool_choice",      # offered, but not called (or a forbidden one called)
    "parameters",       # the right tool with the wrong parameters
    "leak",             # an internal history/prompt marker reached the answer
    "answer",           # the calls were right, the answer is not
    "latency",          # everything right, too slow
)


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

def _key_holds(key: str, want, got: dict) -> bool:
    names = key.split("|")
    if want is None:
        return all(got.get(name) is None for name in names)
    if isinstance(want, str) and want.startswith("not:"):
        inner = want[4:]
        return not any(got.get(name) is not None and value_matches(inner, got.get(name))
                       for name in names)
    return any(value_matches(want, got.get(name)) for name in names)


def params_hold(expected: dict | None, got: dict | None) -> tuple[bool, list[str]]:
    """Every expected key holds; extra parameters are not judged."""
    got = got if isinstance(got, dict) else {}
    failed = [key for key, want in (expected or {}).items() if not _key_holds(key, want, got)]
    return not failed, failed


def name_matches(expected, got: str) -> bool:
    """A tool name: exact (loosely) or `re:`; a list is any of these."""
    if isinstance(expected, list):
        return any(name_matches(option, got) for option in expected)
    if isinstance(expected, str) and expected.startswith("re:"):
        return re.search(expected[3:], got or "", re.I) is not None
    return loosely(expected) == loosely(got or "")


def text_contains(expected, text: str) -> bool:
    """An answer check: `re:` searches, a plain string is a loose substring."""
    if isinstance(expected, list):
        return any(text_contains(option, text) for option in expected)
    if isinstance(expected, str) and expected.startswith("re:"):
        return re.search(expected[3:], text or "", re.I | re.S) is not None
    return loosely(expected) in loosely(text or "")


# --------------------------------------------------------------------------
# Scripted tool answers
# --------------------------------------------------------------------------

def find_script(entries: list[dict], tool: str, params: dict | None) -> dict | None:
    """The first entry whose tool and parameters match the call."""
    for entry in entries:
        if name_matches(entry["tool"], tool) and params_hold(entry.get("params"), params)[0]:
            return entry
    return None


def mcp_result(result: dict) -> dict:
    """An MCP tool's scripted answer in the shape `MCPManager.execute_tool`
    returns after `_finalize_call_result` (message = the text, data = the
    content items)."""
    text = result["text"] if isinstance(result["text"], str) else json.dumps(
        result["text"], ensure_ascii=False)
    return {
        "success": not result.get("error", False),
        "message": text,
        "data": [{"type": "text", "text": text}],
    }


def internal_result(result: dict) -> dict:
    return {
        "success": result.get("success", not result.get("error", False)),
        "message": result.get("message", ""),
        "data": result.get("data"),
    }


def scripted_answer(entry: dict, tool: str) -> dict:
    result = entry["result"]
    if "text" in result:
        return mcp_result(result)
    return internal_result(result)


UNSCRIPTED_MCP = {"success": True, "message": "Keine Ergebnisse.",
                  "data": [{"type": "text", "text": "Keine Ergebnisse."}]}


# --------------------------------------------------------------------------
# Judging a turn
# --------------------------------------------------------------------------

def _call_found(want: dict, calls: list[dict]) -> tuple[bool, bool]:
    """(the tool was called, it was called with matching parameters)."""
    named = [c for c in calls if name_matches(want["tool"], c["tool"])]
    if not named:
        return False, False
    return True, any(params_hold(want.get("params"), c.get("parameters"))[0] for c in named)


# Internal markers of the history and prompt that must never reach the user.
# The history re-prefixes a stored action summary with "[Aktionsergebnis — …]"
# (conversation_service); a model that copies it into its answer shows the
# user internal state, often invented.
LEAK_PATTERNS = (r"\[Aktionsergebnis", r"\[Action result", r"Verwende diese Daten f(ü|ue)r Folgeanfragen")


def judge_turn(expect: dict, observed: dict) -> dict:
    """Checks for one turn and, when it failed, the failure class.

    A turn passes on its OUTCOME: it finished, the expected calls happened
    with matching parameters, no forbidden call, the answer holds, no internal
    marker leaked, within the time budget. The expected role is not an
    outcome -- a right answer from another role still helps the user -- but
    it is the first suspect when the outcome failed, so it names the class.

    `observed`: role, agent_ran (the tool loop ran), offered_tools (None =
    all offered), calls [{tool, parameters}], answer, seconds, error. A wrong
    role whose tool loop still ran (general holds every tool) is not blamed:
    the stage that then failed is.
    """
    checks: dict[str, bool] = {}
    detail: list[str] = []
    if observed.get("error"):
        checks["finished"] = False
        detail.append(f"error: {observed['error']}")
    role_ok = name_matches(expect["role"], observed.get("role") or "") if "role" in expect else None
    if role_ok is False:
        detail.append(f"role: {observed.get('role')}")
    calls = observed.get("calls") or []
    offered = observed.get("offered_tools")
    missing_offer = missing_call = bad_params = False
    for want in expect.get("calls", []):
        called, matched = _call_found(want, calls)
        if not called:
            if offered is not None and not any(name_matches(want["tool"], t) for t in offered):
                missing_offer = True
                detail.append(f"not offered: {want['tool']}")
            else:
                missing_call = True
                detail.append(f"not called: {want['tool']}")
        elif not matched:
            bad_params = True
            detail.append(f"parameters: {want['tool']}")
    if expect.get("calls"):
        checks["calls"] = not (missing_offer or missing_call or bad_params)
    forbidden = [w for w in expect.get("no_calls", [])
                 if any(name_matches(w["tool"], c["tool"])
                        and params_hold(w.get("params"), c.get("parameters"))[0] for c in calls)]
    if expect.get("no_calls"):
        checks["no_calls"] = not forbidden
        detail.extend(f"forbidden call: {w['tool']}" for w in forbidden)
    if "max_calls" in expect:
        checks["max_calls"] = len(calls) <= expect["max_calls"]
        if not checks["max_calls"]:
            detail.append(f"calls: {len(calls)} > {expect['max_calls']}")
    answer = observed.get("answer") or ""
    leaked = [p for p in LEAK_PATTERNS if re.search(p, answer, re.I)]
    checks["no_leak"] = not leaked
    if leaked:
        detail.append("internal marker in the answer")
    has = [p for p in expect.get("answer_has", []) if not text_contains(p, answer)]
    lacks = [p for p in expect.get("answer_lacks", []) if text_contains(p, answer)]
    if expect.get("answer_has") or expect.get("answer_lacks"):
        checks["answer"] = not has and not lacks
        detail.extend(f"answer lacks: {p}" for p in has)
        detail.extend(f"answer has: {p}" for p in lacks)
    if "max_seconds" in expect:
        seconds = observed.get("seconds")
        # No measured time is no proof of being within the budget.
        checks["latency"] = seconds is not None and seconds <= expect["max_seconds"]

    passed = all(checks.values())
    if passed:
        failure = None
    elif checks.get("finished") is False:
        failure = "infrastructure"
    elif role_ok is False and not observed.get("agent_ran", True):
        # The wrong role, and it ran no tool loop at all (conversation, a
        # shortcut): no later stage ever had a chance.
        failure = "router"
    elif missing_offer:
        failure = "preselect"
    elif missing_call or forbidden or checks.get("max_calls") is False:
        failure = "tool_choice"
    elif bad_params:
        failure = "parameters"
    elif leaked:
        failure = "leak"
    elif checks.get("answer") is False:
        failure = "answer"
    else:
        failure = "latency"
    return {"passed": passed, "failure": failure, "role_ok": role_ok,
            "checks": checks, "detail": detail}


# --------------------------------------------------------------------------
# Cases
# --------------------------------------------------------------------------

def load_conversations(paths: list[str], only: str | None = None,
                       split: str = "all") -> list[dict]:
    """`split`: all, train (holdout false) or holdout."""
    conversations: list[dict] = []
    for path in paths:
        conversations.extend(json.loads(Path(path).read_text(encoding="utf-8")))
    ids = [c["id"] for c in conversations]
    doubled = sorted({i for i in ids if ids.count(i) > 1})
    if doubled:
        raise ValueError(f"conversation ids used twice: {doubled}")
    for c in conversations:
        if not c.get("turns"):
            raise ValueError(f"{c['id']}: no turns")
        for entry in c.get("tools", []) + [e for t in c["turns"] for e in t.get("tools", [])]:
            if "tool" not in entry or "result" not in entry:
                raise ValueError(f"{c['id']}: tool script entry without tool/result")
        for entry in c.get("corrections", []):
            if not all(entry.get(k) for k in ("message", "original", "corrected")):
                raise ValueError(f"{c['id']}: correction without message/original/corrected")
    # A hold-out sentence that is also a training sentence measures nothing
    # held out: prompts are tuned on the training turns.
    trained = {t["user"].strip().lower() for c in conversations if not c.get("holdout")
               for t in c["turns"]}
    leaked = sorted({c["id"] for c in conversations if c.get("holdout")
                     for t in c["turns"] if t["user"].strip().lower() in trained})
    if leaked:
        raise ValueError(f"hold-out conversations with a training sentence: {leaked}")
    if split == "train":
        conversations = [c for c in conversations if not c.get("holdout")]
    elif split == "holdout":
        conversations = [c for c in conversations if c.get("holdout")]
    if only:
        conversations = [c for c in conversations if re.search(only, c["id"])]
    return conversations


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def wilson(passed: int, total: int, z: float = 1.96) -> tuple[float, float]:
    if total == 0:
        return 0.0, 0.0
    p = passed / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def not_run_line(conversation: dict, rep: int, index: int, user: str) -> dict:
    """The result line of a turn that never ran because an earlier turn of
    its conversation hung: failed, class `infrastructure`."""
    return {
        "conversation": conversation["id"], "rep": rep, "turn": index,
        "area": conversation.get("area"),
        "capabilities": sorted(set(conversation.get("capabilities", []))),
        "holdout": bool(conversation.get("holdout")),
        "user": user, "answer": "", "calls": [], "seconds": None,
        "error": "not run: an earlier turn of this conversation hung",
        "verdict": {"passed": False, "failure": "infrastructure", "role_ok": None,
                    "checks": {"finished": False}, "detail": ["not run"]},
    }


def summarize(turns: list[dict]) -> dict:
    """Pass rates by area, capability and turn position; misses by class."""
    def bucket():
        return {"passed": 0, "total": 0}

    by_area: dict = defaultdict(bucket)
    by_cap: dict = defaultdict(bucket)
    by_pos: dict = defaultdict(bucket)
    classes: dict = defaultdict(int)
    roles = {"right": 0, "wrong": 0}
    conversations: dict = defaultdict(lambda: True)
    seconds: list[float] = []
    for t in turns:
        ok = t["verdict"]["passed"]
        for key, table in ((t["area"], by_area), ("first" if t["turn"] == 0 else "follow-up", by_pos)):
            table[key]["total"] += 1
            table[key]["passed"] += ok
        for cap in t.get("capabilities", []):
            by_cap[cap]["total"] += 1
            by_cap[cap]["passed"] += ok
        if not ok:
            classes[t["verdict"]["failure"]] += 1
        role_ok = t["verdict"].get("role_ok")
        if role_ok is not None:
            roles["right" if role_ok else "wrong"] += 1
        conversations[(t["conversation"], t["rep"])] &= ok
        if t.get("seconds") is not None:
            seconds.append(t["seconds"])

    def rates(table):
        return {k: {**v, "rate": round(v["passed"] / v["total"], 3) if v["total"] else None,
                    "ci95": [round(x, 3) for x in wilson(v["passed"], v["total"])]}
                for k, v in sorted(table.items())}

    seconds.sort()
    total = len(turns)
    passed = sum(t["verdict"]["passed"] for t in turns)
    return {
        "turns": {"passed": passed, "total": total,
                  "rate": round(passed / total, 3) if total else None,
                  "ci95": [round(x, 3) for x in wilson(passed, total)]},
        "conversations": {"passed": sum(conversations.values()), "total": len(conversations)},
        "by_area": rates(by_area),
        "by_capability": rates(by_cap),
        "by_position": rates(by_pos),
        "misses_by_class": dict(sorted(classes.items(), key=lambda kv: -kv[1])),
        "role_diagnostic": roles,
        "seconds": {"p50": seconds[len(seconds) // 2] if seconds else None,
                    "p90": seconds[int(len(seconds) * 0.9)] if seconds else None,
                    "max": seconds[-1] if seconds else None},
    }


def paired_delta(before: list[dict], after: list[dict], reps: int = 2000,
                 seed: int = 7) -> dict:
    """Pass-rate change on the turns both runs share, with a bootstrap 95 %
    interval over conversations (turns of one conversation move together)."""
    import random

    def per_conv(turns):
        table: dict = defaultdict(lambda: [0, 0])
        for t in turns:
            key = (t["conversation"], t["turn"])
            table[key][0] += t["verdict"]["passed"]
            table[key][1] += 1
        return {k: v[0] / v[1] for k, v in table.items()}

    a, b = per_conv(before), per_conv(after)
    keys = sorted(set(a) & set(b))
    if not keys:
        return {"shared_turns": 0}
    convs = sorted({k[0] for k in keys})
    by_conv = {c: [k for k in keys if k[0] == c] for c in convs}
    delta = sum(b[k] - a[k] for k in keys) / len(keys)
    rng = random.Random(seed)
    samples = []
    for _ in range(reps):
        pick = [k for c in (rng.choice(convs) for _ in convs) for k in by_conv[c]]
        samples.append(sum(b[k] - a[k] for k in pick) / len(pick))
    samples.sort()
    return {"shared_turns": len(keys), "delta": round(delta, 3),
            "ci95": [round(samples[int(reps * 0.025)], 3), round(samples[int(reps * 0.975)], 3)]}


AGENT_STARTED = "🤖 Agent ["   # agent_service logs it when the tool loop starts


def agent_ran(turn: dict) -> bool:
    """Whether the turn's tool loop ran: its start line in the log, or a tool
    call. (Not the LLM calls: a task the agent spawned in an earlier turn can
    carry the agent tag into this one.)"""
    return bool(turn.get("calls")) or any(AGENT_STARTED in line for line in turn.get("log") or [])


def rescore(turns: list[dict], conversations: list[dict]) -> list[dict]:
    """Judge stored turns again against the current case file (new checks,
    corrected expectations) without calling a model."""
    by_id = {c["id"]: c for c in conversations}
    out = []
    for t in turns:
        conv = by_id.get(t["conversation"])
        if conv is None or t["turn"] >= len(conv["turns"]):
            continue
        observed = {k: t.get(k) for k in ("role", "offered_tools", "calls", "answer", "seconds", "error")}
        observed["agent_ran"] = agent_ran(t)
        out.append({**t, "holdout": bool(conv.get("holdout")),
                    "verdict": judge_turn(conv["turns"][t["turn"]].get("expect", {}), observed)})
    return out
