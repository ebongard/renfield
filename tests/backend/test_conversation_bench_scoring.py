"""The judging half of the conversation bench (`bin/_conversation_bench.py`).

A bench whose verdicts are wrong steers the optimisation loop the wrong way,
so the matcher, the scripted tool answers, the failure classes and the
report are pinned here, without a model or a database.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bin"))

from _conversation_bench import (
    find_script,
    judge_turn,
    load_conversations,
    mcp_result,
    paired_delta,
    params_hold,
    rescore,
    scripted_answer,
    summarize,
    text_contains,
)

pytestmark = pytest.mark.unit


class TestMatching:
    def test_null_means_absent_for_every_name_of_the_key(self):
        assert params_hold({"date_from|created_after": None}, {"query": "x"})[0]
        assert not params_hold({"date_from|created_after": None}, {"created_after": "2025-01-01"})[0]

    def test_not_form_refuses_a_matching_value(self):
        assert params_hold({"query": "not:re:\\b2025\\b"}, {"query": "Versicherung"})[0]
        assert not params_hold({"query": "not:re:\\b2025\\b"}, {"query": "Versicherung 2025"})[0]

    def test_either_name_of_a_key_satisfies_it(self):
        assert params_hold({"area|name": "re:wohnzimmer"}, {"name": "Wohnzimmer Decke"})[0]

    def test_answer_check_folds_umlauts_and_case(self):
        assert text_contains("Küche", "das licht in der KUECHE ist aus")
        assert text_contains("re:14\\.? ?März", "am 14. März")
        assert not text_contains("Sonntag", "Samstag")


class TestScriptedAnswers:
    def test_first_matching_entry_wins(self):
        entries = [
            {"tool": "mcp.paperless.search_documents", "params": {"correspondent": "re:kranich"},
             "result": {"text": "eins"}},
            {"tool": "mcp.paperless.search_documents", "result": {"text": "alle"}},
        ]
        assert find_script(entries, "mcp.paperless.search_documents",
                           {"correspondent": "Malerbetrieb Kranich"})["result"]["text"] == "eins"
        assert find_script(entries, "mcp.paperless.search_documents",
                           {"query": "Rechnung"})["result"]["text"] == "alle"
        assert find_script(entries, "mcp.paperless.get_document", {}) is None

    def test_an_mcp_answer_has_the_shape_execute_tool_returns(self):
        result = mcp_result({"text": {"results": [{"id": 1}]}})
        assert result["success"] is True
        assert json.loads(result["message"]) == {"results": [{"id": 1}]}
        assert result["data"] == [{"type": "text", "text": result["message"]}]

    def test_an_error_result_is_a_failed_call(self):
        assert mcp_result({"text": "Zeitüberschreitung", "error": True})["success"] is False

    def test_an_internal_answer_passes_its_data_through(self):
        entry = {"tool": "internal.knowledge_search",
                 "result": {"success": True, "message": "1 Treffer", "data": {"results_count": 1}}}
        assert scripted_answer(entry, "internal.knowledge_search") == {
            "success": True, "message": "1 Treffer", "data": {"results_count": 1}}


def _observed(**kw):
    base = {"role": "documents", "offered_tools": None, "calls": [], "answer": "", "seconds": 5,
            "error": None}
    base.update(kw)
    return base


class TestJudgeTurn:
    def test_the_role_alone_does_not_fail_a_right_outcome(self):
        verdict = judge_turn(
            {"role": "documents", "calls": [{"tool": "mcp.paperless.search_documents"}]},
            _observed(role="general", calls=[{"tool": "mcp.paperless.search_documents",
                                              "parameters": {}}]),
        )
        assert verdict["passed"] is True
        assert verdict["role_ok"] is False

    def test_a_failed_outcome_under_a_toolless_wrong_role_is_a_router_miss(self):
        verdict = judge_turn({"role": "documents", "calls": [{"tool": "mcp.paperless.get_document"}]},
                             _observed(role="conversation", agent_ran=False))
        assert verdict["failure"] == "router"

    def test_a_wrong_role_whose_tool_loop_ran_blames_the_stage_that_failed(self):
        verdict = judge_turn(
            {"role": "documents", "calls": [{"tool": "mcp.paperless.get_document"}]},
            _observed(role="general", agent_ran=True, offered_tools=["mcp.paperless.search_documents"]),
        )
        assert verdict["failure"] == "preselect"

    def test_a_tool_the_agent_was_not_offered_is_a_preselect_miss(self):
        verdict = judge_turn(
            {"calls": [{"tool": "mcp.paperless.get_document"}]},
            _observed(offered_tools=["mcp.paperless.search_documents"],
                      calls=[{"tool": "mcp.paperless.search_documents", "parameters": {}}]),
        )
        assert verdict["failure"] == "preselect"

    def test_an_offered_tool_not_called_is_a_tool_choice_miss(self):
        verdict = judge_turn({"calls": [{"tool": "mcp.paperless.get_document"}]},
                             _observed(offered_tools=["mcp.paperless.get_document"]))
        assert verdict["failure"] == "tool_choice"

    def test_a_forbidden_call_is_a_tool_choice_miss(self):
        verdict = judge_turn(
            {"no_calls": [{"tool": "mcp.homeassistant.HassTurnOn", "params": {"area": "re:esszimmer"}}]},
            _observed(calls=[{"tool": "mcp.homeassistant.HassTurnOn", "parameters": {"area": "Esszimmer"}}]),
        )
        assert verdict["failure"] == "tool_choice"

    def test_the_right_tool_with_wrong_parameters(self):
        verdict = judge_turn(
            {"calls": [{"tool": "mcp.paperless.get_document", "params": {"document_id": 412}}]},
            _observed(calls=[{"tool": "mcp.paperless.get_document", "parameters": {"document_id": 401}}]),
        )
        assert verdict["failure"] == "parameters"

    def test_an_internal_marker_in_the_answer_always_fails(self):
        verdict = judge_turn({}, _observed(answer="[Aktionsergebnis — Verwende diese Daten …] Erledigt."))
        assert verdict["passed"] is False
        assert verdict["failure"] == "leak"

    def test_answer_and_latency(self):
        assert judge_turn({"answer_has": ["684"]}, _observed(answer="kostet 99"))["failure"] == "answer"
        assert judge_turn({"answer_lacks": ["re:\\d+,\\d\\d ?€"]},
                          _observed(answer="12,50 €"))["failure"] == "answer"
        assert judge_turn({"max_seconds": 10}, _observed(seconds=11))["failure"] == "latency"

    def test_an_unfinished_turn_is_infrastructure(self):
        assert judge_turn({}, _observed(error="boom"))["failure"] == "infrastructure"


def _turn(conv, turn, passed, area="documents", rep=0, holdout=False):
    return {"conversation": conv, "turn": turn, "rep": rep, "area": area, "holdout": holdout,
            "capabilities": ["followup_reference"] if turn else [], "seconds": 3.0,
            "verdict": {"passed": passed, "failure": None if passed else "answer", "role_ok": True}}


class TestRescore:
    def test_a_stored_turn_is_judged_against_the_current_expectation(self):
        stored = [{"conversation": "a", "turn": 0, "rep": 0, "area": "documents", "role": "general",
                   "offered_tools": None, "calls": [], "answer": "Sonntag", "seconds": 2, "error": None,
                   "log": ["I agent_service: 🤖 Agent [general] using …"], "verdict": {"passed": False}}]
        cases = [{"id": "a", "area": "documents", "turns": [{"user": "x", "expect": {"answer_has": ["Sonntag"]}}]}]
        [turn] = rescore(stored, cases)
        assert turn["verdict"]["passed"] is True


class TestReport:
    def test_summary_counts_turns_conversations_and_classes(self):
        turns = [_turn("a", 0, True), _turn("a", 1, False), _turn("b", 0, True, area="general")]
        summary = summarize(turns)
        assert summary["turns"]["passed"] == 2
        assert summary["conversations"] == {"passed": 1, "total": 2}
        assert summary["by_position"]["follow-up"]["passed"] == 0
        assert summary["misses_by_class"] == {"answer": 1}

    def test_identical_runs_have_no_delta(self):
        turns = [_turn("a", 0, True), _turn("a", 1, False), _turn("b", 0, True)]
        assert paired_delta(turns, turns)["delta"] == 0

    def test_a_fixed_turn_shows_up_as_a_positive_delta(self):
        before = [_turn("a", 0, True), _turn("a", 1, False), _turn("b", 0, True)]
        after = [_turn("a", 0, True), _turn("a", 1, True), _turn("b", 0, True)]
        assert paired_delta(before, after)["delta"] > 0


class TestTurnsThatDidNotRun:
    CONV = {"id": "a", "area": "documents", "capabilities": ["followup_reference"], "holdout": True}

    def test_a_turn_after_a_hung_one_counts_as_failed(self):
        from _conversation_bench import not_run_line

        ran = [_turn("a", 0, True, holdout=True)]
        with_rest = [*ran, not_run_line(self.CONV, 0, 1, "und dann?")]

        summary = summarize(with_rest)
        assert summary["turns"] == {**summary["turns"], "passed": 1, "total": 2}
        assert summary["misses_by_class"] == {"infrastructure": 1}
        assert with_rest[1]["holdout"] is True

    def test_a_comparison_sees_the_turn_the_change_never_reached(self):
        from _conversation_bench import not_run_line

        before = [_turn("a", 0, True), _turn("a", 1, True)]
        after = [_turn("a", 0, True), not_run_line(self.CONV, 0, 1, "und dann?")]

        assert paired_delta(before, after)["delta"] < 0
        # negative control: without the line the lost turn is invisible
        assert paired_delta(before, after[:1])["delta"] == 0


class TestLatency:
    def test_a_turn_without_a_measured_time_is_not_within_the_budget(self):
        from _conversation_bench import judge_turn

        observed = {"answer": "ok", "calls": [], "error": None, "agent_ran": True, "seconds": None}
        assert judge_turn({"max_seconds": 5}, observed)["checks"]["latency"] is False
        assert judge_turn({"max_seconds": 5}, {**observed, "seconds": 2})["checks"]["latency"] is True


class TestCases:
    def _write(self, tmp_path, cases):
        path = tmp_path / "cases.json"
        path.write_text(json.dumps(cases), encoding="utf-8")
        return str(path)

    def test_split_keeps_the_holdout_apart(self, tmp_path):
        path = self._write(tmp_path, [
            {"id": "a", "turns": [{"user": "x"}]},
            {"id": "b", "holdout": True, "turns": [{"user": "y"}]},
        ])
        assert [c["id"] for c in load_conversations([path], split="train")] == ["a"]
        assert [c["id"] for c in load_conversations([path], split="holdout")] == ["b"]

    def test_a_holdout_sentence_that_is_also_trained_on_is_refused(self, tmp_path):
        path = self._write(tmp_path, [
            {"id": "a", "turns": [{"user": "Wie spät ist es?"}]},
            {"id": "b", "holdout": True, "turns": [{"user": "x"}, {"user": " wie spät ist es? "}]},
        ])
        with pytest.raises(ValueError, match="hold-out conversations with a training sentence: \\['b'\\]"):
            load_conversations([path])

    def test_a_script_entry_without_a_result_is_refused(self, tmp_path):
        path = self._write(tmp_path, [{"id": "a", "tools": [{"tool": "x"}], "turns": [{"user": "x"}]}])
        with pytest.raises(ValueError):
            load_conversations([path])

    def test_the_shipped_catalog_loads(self):
        root = Path(__file__).resolve().parents[2] / "bin" / "conversation-cases"
        conversations = load_conversations([str(p) for p in sorted(root.glob("*.json"))])
        assert conversations
        assert all(c.get("area") for c in conversations)
