"""The scoring of the model benches under `bin/` (#1723).

A bench that scores an empty or unreadable answer as a pass rewards the worse
model. Each test here pairs the case that used to pass wrongly with its
control: the same check on an answer that really earns it.

No model is called: the pure scoring functions run on hand-written answers.
"""
import argparse
import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

BIN = Path(__file__).resolve().parents[2] / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

import _llm_quality_bench as Q


def _load(filename: str):
    """A runner whose file name is no module name (`measure-x.py`)."""
    name = filename.removesuffix(".py").replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# shared plumbing
# ---------------------------------------------------------------------------

class TestUnparsedAnswer:
    def test_absence_checks_fail_and_the_rest_is_kept(self):
        checks = {"no_extra": True, "nothing_invented": True, "found": (0, 2), "not_applicable": None}
        got = Q.fail_unparsed({**checks, "skipped_absence": None}, ("no_extra", "nothing_invented", "skipped_absence"))
        assert got["no_extra"] is False and got["nothing_invented"] is False
        assert got["found"] == (0, 2) and got["not_applicable"] is None
        # A check that does not apply to the case stays "does not apply".
        assert got["skipped_absence"] is None

    @pytest.mark.parametrize("raw", ["[]", "```json\n[]\n```", 'Here you go: [{"a": 1}] -- done'])
    def test_an_array_in_the_text_counts_as_parsed(self, raw):
        assert Q.contains_json(raw, list)

    @pytest.mark.parametrize("raw", ["", "I could not find anything.", "[1, 2", '{"a": 1}', "] and ["])
    def test_no_array_in_the_text_does_not(self, raw):
        assert not Q.contains_json(raw, list)


class TestRepetitionNote:
    def test_said_when_every_call_ran_at_temperature_zero(self):
        assert "not independent" in Q.repetition_note(3, [0, 0, 0.0])

    @pytest.mark.parametrize("reps,temps", [(1, [0]), (3, [0, 0.1]), (3, [None, None]), (3, [])])
    def test_not_said_otherwise(self, reps, temps):
        assert Q.repetition_note(reps, temps) is None


class TestRunnerBenchPath:
    def _args(self, *argv):
        ap = argparse.ArgumentParser()
        Q.add_endpoint_args(ap, required=False)
        return ap.parse_args(list(argv))

    def test_no_flag_keeps_the_old_path(self):
        assert not Q.runner_flags_used(self._args())

    @pytest.mark.parametrize("argv", [("--timeout", "60"), ("--seed", "7"), ("--reps", "2"),
                                      ("--json-out", "x.json")])
    def test_any_single_bench_flag_selects_the_bench(self, argv):
        assert Q.runner_flags_used(self._args(*argv))

    def test_the_measure_benches_keep_their_defaults(self):
        ap = argparse.ArgumentParser()
        Q.add_endpoint_args(ap, required=True)
        args = ap.parse_args([])
        assert (args.seed, args.timeout) == (Q.DEFAULT_SEED, Q.DEFAULT_TIMEOUT)


class TestSavedOnFailure:
    def test_a_dying_loop_still_writes_what_it_has(self, tmp_path):
        out, jobs = tmp_path / "out.json", []
        with pytest.raises(RuntimeError), Q.saved_on_failure(str(out), {"bench": "x"}, jobs):
            jobs.append({"case": "a"})
            raise RuntimeError("job 2 blew up")
        data = json.loads(out.read_text())
        assert data["jobs"] == [{"case": "a"}]
        assert data["meta"]["complete"] is False and "job 2 blew up" in data["meta"]["aborted_by"]

    def test_a_clean_loop_writes_nothing_by_itself(self, tmp_path):
        out = tmp_path / "out.json"
        with Q.saved_on_failure(str(out), {}, [{"case": "a"}]):
            pass
        assert not out.exists()


class TestPinEndpoint:
    def test_tiers_with_their_own_endpoint_cannot_reach_the_environments_model(self):
        from utils.config import settings

        names = ("ollama_vision_url", "ollama_embed_url", "agent_router_url", "llm_openai_embed_base_url",
                 "ollama_url", "agent_ollama_url", "ollama_fallback_url", "llm_openai_base_url",
                 "llm_openai_fallback_enabled", "llm_openai_model", *Q.MODEL_SETTINGS,
                 *(f"llm_openai_for_{tier}" for tier in Q.OPENAI_TIERS))
        before = {name: getattr(settings, name) for name in names}
        try:
            settings.ollama_vision_url = "http://prod-vision:1"
            settings.ollama_embed_url = "http://prod-embed:1"
            settings.agent_router_url = "http://prod-router:1"
            settings.llm_openai_embed_base_url = "http://prod-embed:1/v1"
            Q.pin_endpoint("http://bench:1/v1", "candidate")
            assert settings.ollama_vision_url == Q.DEAD_URL
            assert settings.ollama_embed_url == Q.DEAD_URL
            assert settings.agent_router_url == Q.DEAD_URL
            assert settings.llm_openai_embed_base_url is None
            assert settings.llm_openai_base_url == "http://bench:1/v1"
        finally:
            for name, value in before.items():
                setattr(settings, name, value)
            from utils import llm_client

            llm_client.clear_client_cache()


# ---------------------------------------------------------------------------
# measure-extraction
# ---------------------------------------------------------------------------

class _Suite:
    name, json_type, dry_reply = "fake", dict, "{}"
    absence_checks = ("nothing_invented",)

    def __init__(self, payload, raises=None):
        self.payload, self.raises = payload, raises

    def lang(self, case):
        return "de"

    async def run(self, case, recorder):
        await recorder.chat(model="m", messages=[])
        if self.raises:
            raise self.raises
        return self.payload, None

    def schema_ok(self, payload):
        return payload is not None

    def score(self, case, payload, result):
        return {"nothing_invented": True, "found": (0, 1)}, {}

    def dump(self, result):
        return result


class TestExtractionJob:
    X = _load("measure-extraction.py")

    def _run(self, suite, reply="{}"):
        return asyncio.run(self.X.run_job(suite, {"id": "c1"}, Q.Recorder(None, dry_reply=reply)))

    def test_an_unparseable_answer_passes_no_absence_check(self):
        record = self._run(_Suite(payload=None), reply="sorry, no JSON today")
        assert record["outcome"] == "unparseable"
        assert record["checks"]["nothing_invented"] is False

    def test_a_parsed_answer_keeps_its_pass(self):
        record = self._run(_Suite(payload={}))
        assert record["outcome"] == "ok"
        assert record["checks"]["nothing_invented"] is True

    def test_code_that_raises_is_an_error_not_a_model_miss(self):
        record = self._run(_Suite(payload={}, raises=KeyError("fixture typo")))
        assert record["outcome"] == Q.ERROR and record["checks"] is None
        assert record["raised"] is True and "fixture typo" in record["error"]

    def test_every_real_suite_names_only_checks_it_has(self):
        for suite in self.X.SUITES.values():
            assert set(getattr(suite, "absence_checks", ())) <= set(suite.checks), suite.name

    def test_the_kg_query_suite_fails_an_unreadable_answer_for_a_case_expecting_nothing(self):
        suite = self.X.KgQuery.__new__(self.X.KgQuery)
        checks, _ = suite.score({"expect": [], "forbid": ["Haus"]}, None, [])
        assert checks["empty_when_none"] is True and checks["exact"] is True  # the trap
        failed = Q.fail_unparsed(checks, suite.absence_checks)
        assert failed["empty_when_none"] is False and failed["exact"] is False
        assert failed["no_generic"] is False


# ---------------------------------------------------------------------------
# measure-rag-answer
# ---------------------------------------------------------------------------

class TestRagAnswerScore:
    R = _load("measure-rag-answer.py")

    def test_a_correct_refusal_is_not_asked_for_a_source(self):
        case = {"absent": True, "lang": "de", "decline": "nicht"}
        assert self.R.score(case, "Dazu steht nichts in den Dokumenten.")["cites_source"] is None

    def test_an_answer_from_the_chunks_still_is(self):
        case = {"expect": ["42"], "lang": "de"}
        assert self.R.score(case, "Es sind 42 Euro [Quelle 1].")["cites_source"] is True
        assert self.R.score(case, "Es sind 42 Euro.")["cites_source"] is False

    def test_an_empty_answer_does_not_pass_no_fabrication(self):
        case = {"expect": ["42"], "forbid": ["99"], "lang": "de"}
        assert self.R.score(case, "")["no_fabrication"] is False
        assert self.R.score(case, "Es sind 42 Euro.")["no_fabrication"] is True


# ---------------------------------------------------------------------------
# measure-agent-step
# ---------------------------------------------------------------------------

class TestAgentStepLoopOk:
    A = _load("measure-agent-step.py")
    LOOP = {"accepted": True, "retry_wanted": False, "step_type": "final_answer", "tool": None}

    def test_a_reply_the_loop_could_not_parse_is_not_loop_ok(self):
        reply = {"parsed": None, "calls": [], "answer": None, "shape": None}
        checks = self.A.judge({"expect": {}}, "Sure! I will do that.", reply, self.LOOP)
        assert checks["loop_ok"] is False

    def test_a_parsed_final_answer_is(self):
        reply = {"parsed": {}, "calls": [], "answer": "Erledigt.", "shape": "action"}
        raw = '{"action": "final_answer", "answer": "Erledigt."}'
        assert self.A.judge({"expect": {}}, raw, reply, self.LOOP)["loop_ok"] is True


# ---------------------------------------------------------------------------
# measure-planner
# ---------------------------------------------------------------------------

class TestPlannerParsed:
    P = _load("measure-planner.py")

    @pytest.mark.parametrize("raw", ["null", "none", '{"sub_queries": []}', "[]",
                                     'Plan: [{"role": "a", "query": "b"}]'])
    def test_a_decision_the_planner_could_read(self, raw):
        assert self.P.plan_parsed(raw)

    @pytest.mark.parametrize("raw", [None, "", "   ", "I think this is one domain.", '{"plan": []}'])
    def test_no_decision_at_all(self, raw):
        assert not self.P.plan_parsed(raw)

    @pytest.mark.parametrize("kind", ["single", "peer", "split"])
    def test_an_unreadable_answer_is_a_miss_for_every_kind(self, kind):
        assert not self.P._hit({"kind": kind, "roles": []}, self.P.UNPARSED, "federation")

    def test_no_plan_is_still_a_hit_for_a_single_domain_case(self):
        assert self.P._hit({"kind": "single"}, self.P.NO_PLAN, "federation")


# ---------------------------------------------------------------------------
# measure-intent
# ---------------------------------------------------------------------------

class TestIntentParseReply:
    N = _load("measure-intent.py")

    @pytest.mark.parametrize("raw", ["null", "42", "[1, 2]", '"text"', "", "no json here"])
    def test_a_reply_without_an_intent_object_is_none_not_an_exception(self, raw):
        assert self.N.parse_reply(raw) is None

    def test_an_intent_object_is_read(self):
        raw = '{"intents": [{"intent": "general.conversation", "confidence": 0.9}]}'
        assert self.N.parse_reply(raw)["intent"] == "general.conversation"


# ---------------------------------------------------------------------------
# measure-vision
# ---------------------------------------------------------------------------

class _Client:
    def __init__(self, fail_at: str | None):
        self.fail_at = fail_at

    async def chat(self, **kwargs):
        if self.fail_at == "call":
            raise ConnectionError("refused")
        if not kwargs.get("stream"):
            return SimpleNamespace(message=SimpleNamespace(content="ok"))
        return self._chunks()

    async def _chunks(self):
        yield SimpleNamespace(message=SimpleNamespace(content="a"))
        if self.fail_at == "stream":
            raise ConnectionError("reset mid-stream")


class TestVisionWatch:
    V = _load("measure-vision.py")

    async def _drain(self, watch, **kwargs):
        try:
            result = await watch.chat(model="m", messages=[], **kwargs)
            if kwargs.get("stream"):
                async for _chunk in result:
                    pass
        except ConnectionError:
            pass  # the functions under test swallow it too

    @pytest.mark.parametrize("fail_at,stream", [("call", False), ("call", True), ("stream", True)])
    def test_a_swallowed_failure_is_known(self, fail_at, stream):
        watch = self.V._Watch(_Client(fail_at))
        asyncio.run(self._drain(watch, stream=stream))
        assert "ConnectionError" in watch.failed

    @pytest.mark.parametrize("stream", [False, True])
    def test_a_call_that_came_back_is_not_a_failure(self, stream):
        watch = self.V._Watch(_Client(None))
        asyncio.run(self._drain(watch, stream=stream))
        assert watch.failed is None

    def test_no_call_at_all_is_a_failure(self):
        assert "no call" in self.V._Watch(_Client(None)).failed


# ---------------------------------------------------------------------------
# run_*_eval.py
# ---------------------------------------------------------------------------

class TestKgEvalUnparsed:
    def test_an_unreadable_answer_fails_a_case_that_only_forbids(self):
        import run_kg_extraction_eval as R

        expect = {"entities_must_not_include": ["Alice"], "entity_count_at_most": 2}
        assert R.check_expectations([], [], expect) == (True, [])  # an EMPTY answer may pass
        passed, failures = R.check_expectations([], [], expect, parsed=False)
        assert not passed and failures == [R.UNPARSED]


class TestSubsumeEvalUnparsed:
    @pytest.mark.parametrize("raw,holds", [("[]", True), ("```json\n[]\n```", True),
                                           ("nothing to remember", False), ("", False), ("[1,", False)])
    def test_empty_and_unreadable_are_told_apart(self, raw, holds):
        import run_subsume_recall_loss_eval as R

        assert R._holds_json_array(raw) is holds

    def test_an_unreadable_answer_is_an_error_row_not_no_loss(self, monkeypatch):
        import run_subsume_recall_loss_eval as R

        async def _unreadable(case, perfact=False):
            raise R.Unparseable("memory answer could not be parsed")

        monkeypatch.setattr(R, "run_case", _unreadable)

        async def _collect():
            return [row async for row in R._rows([{"id": "c1"}], False, None)]

        assert asyncio.run(_collect()) == [({"id": "c1"}, None)]


class TestMemorySubjectEvalUnparsed:
    def test_an_unreadable_answer_fails_an_all_null_case(self):
        R = pytest.importorskip("run_memory_subject_eval")
        case = {"expect": {"all_null": True}}
        assert R._check(case, [], set()) == []  # an EMPTY answer may pass
        assert R._check(case, [], set(), parsed=False) == ["answer could not be parsed"]
