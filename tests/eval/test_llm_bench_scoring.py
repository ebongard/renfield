"""The scoring of the model benches under `bin/` (#1723).

A bench that scores an empty or unreadable answer as a pass rewards the worse
model. Each test here pairs the case that used to pass wrongly with its
control: the same check on an answer that really earns it.

No model is called: the pure scoring functions run on hand-written answers.
"""
import argparse
import asyncio
import importlib.util
import inspect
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


    @pytest.mark.parametrize("raw,holds", [("[] (see [1])", True), ("Note [1]: []", True),
                                           ("[1, 2", False), ("] and [", False)])
    def test_the_first_array_that_decodes_counts(self, raw, holds):
        assert Q.contains_json(raw, list) is holds

    def test_an_empty_answer_passes_no_format_check(self):
        import _llm_bench as B

        assert Q.no_think_leak("") is None and Q.no_think_leak("  \n") is None
        assert Q.no_think_leak("42") is True and Q.no_think_leak("<think>x</think>42") is False
        assert B.format_checks("") == {"no_think_leak": None, "no_extra_text": None}


class TestRepetitionNote:
    def test_said_when_every_call_ran_at_temperature_zero(self):
        assert "not independent" in Q.repetition_note(3, [0, 0, 0.0])

    def test_a_job_without_a_call_does_not_hide_it(self):
        assert "not independent" in Q.repetition_note(3, [0, None, 0])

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

    def test_a_loop_that_dies_before_its_first_job_writes_nothing(self, tmp_path):
        out = tmp_path / "out.json"
        out.write_text("an earlier complete run")
        with pytest.raises(RuntimeError), Q.saved_on_failure(str(out), {}, []):
            raise RuntimeError("boom")
        assert out.read_text() == "an earlier complete run"

    def test_the_other_plumbing_module_writes_its_own_shape(self, tmp_path):
        import _llm_bench as B

        out, jobs = tmp_path / "out.json", []
        with pytest.raises(KeyboardInterrupt), B.saved_on_failure(str(out), {"bench": "x"}, jobs):
            jobs.append({"case": "a"})
            raise KeyboardInterrupt
        data = json.loads(out.read_text())
        assert data["jobs"] == [{"case": "a"}] and data["run"]["complete"] is False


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

    def test_the_agent_step_and_intent_benches_are_pinned_the_same_way(self, monkeypatch):
        import _llm_bench as B

        from utils import llm_client
        from utils.config import settings

        # monkeypatch restores every attribute the call touches, changed or not.
        for name in [n for n in vars(settings) if n.startswith(("ollama_", "llm_openai_", "agent_"))]:
            monkeypatch.setattr(settings, name, getattr(settings, name))
        monkeypatch.setattr(settings, "ollama_vision_url", "http://prod-vision:1")
        monkeypatch.setattr(settings, "ollama_embed_url", "http://prod-embed:1")
        monkeypatch.setattr(settings, "agent_router_url", "http://prod-router:1")
        try:
            B.pin_endpoint("http://bench:1/v1", "candidate", ("agent",))
            assert settings.ollama_vision_url == Q.DEAD_URL
            assert settings.ollama_embed_url == Q.DEAD_URL
            assert settings.agent_router_url == Q.DEAD_URL
            assert settings.llm_openai_embed_base_url is None
        finally:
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

    KG_CASE = {"id": "c", "query": "wie spät ist es", "expect": [], "forbid": ["Haus"]}

    def _kg(self, reply):
        suite = self.X.KgQuery.__new__(self.X.KgQuery)
        suite.dry_reply = reply  # run_job hands the suite's dry reply to the recorder
        return asyncio.run(self.X.run_job(suite, self.KG_CASE, Q.Recorder(None)))

    @pytest.mark.parametrize("reply", ["[]", "```json\n[]\n```", "Keine Namen: []"])
    def test_a_correct_empty_answer_passes_however_it_is_wrapped(self, reply):
        record = self._kg(reply)
        assert record["outcome"] == "ok" and record["checks"]["empty_when_none"] is True

    def test_prose_instead_of_a_list_fails_the_case_expecting_nothing(self):
        record = self._kg("Ich habe keine Namen gefunden.")
        assert record["outcome"] == "unparseable"
        assert record["checks"]["empty_when_none"] is False and record["checks"]["exact"] is False

    def _docfacts(self, reply):
        suite = self.X.DocFacts.__new__(self.X.DocFacts)
        suite.documents = {"d": {"text": "Rechnung über 10 EUR.", "lang": "de"}}
        suite.dry_reply = reply
        case = {"id": "c", "doc": "d", "expect": {"forbid_values": ["DE00 0000"]}}
        return asyncio.run(self.X.run_job(suite, case, Q.Recorder(None)))

    def test_an_object_without_the_lists_asked_for_passes_no_absence_check(self):
        record = self._docfacts('{"result": "none"}')
        assert record["outcome"] == "unusable"
        assert record["checks"]["ob_no_extra"] is False and record["checks"]["forbidden_absent"] is False

    def test_an_object_with_empty_lists_keeps_its_pass(self):
        record = self._docfacts('{"obligations": [], "facts": []}')
        assert record["outcome"] == "ok" and record["checks"]["forbidden_absent"] is True

    def test_a_fault_before_any_call_is_named_not_swallowed(self, monkeypatch):
        from services import schicht_a_extractor as S

        # The stub carries the real signature, so a caller that passes what the
        # extractor takes (``pages`` since #1796) reaches the fault under test
        # instead of a TypeError the stub invented.
        async def _no_model(self, field_text, *, lang, pages=None):
            raise RuntimeError("No extraction model configured")

        real = inspect.signature(S.SchichtAExtractor._extract_llm)
        assert inspect.signature(_no_model).parameters.keys() == real.parameters.keys()
        monkeypatch.setattr(S.SchichtAExtractor, "_extract_llm", _no_model)
        record = self._docfacts("{}")
        assert record["outcome"] == Q.ERROR and record["raised"] is True
        assert "No extraction model" in record["error"]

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
        assert self.R.score(case, "  \n")["no_fabrication"] is False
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

class TestPlannerOutcome:
    P = _load("measure-planner.py")
    PLAN = [{"role": "a", "query": "x"}, {"role": "b", "query": "y"}]

    @pytest.mark.parametrize("raw", ["null", "none", "```\nnull\n```", '"null"', '{"sub_queries": []}', "[]"])
    def test_one_domain_said_readably_is_no_plan(self, raw):
        assert self.P.outcome_of(True, None, raw) == self.P.NO_PLAN

    @pytest.mark.parametrize("raw", [None, "", "   ", "I think this is one domain.", '{"plan": []}'])
    def test_an_answer_the_planner_cannot_read_is_not_no_plan(self, raw):
        # The old scoring made this NO_PLAN: a hit on every single-domain case.
        outcome = self.P.outcome_of(True, None, raw)
        assert outcome == self.P.UNPARSED
        assert not self.P._hit({"kind": "single"}, outcome, "federation")
        assert not self.P._hit({"kind": "peer", "roles": []}, outcome, "federation")

    def test_a_split_the_planner_did_not_take_is_rejected_not_no_plan(self):
        raw = json.dumps([{"role": "invented", "query": "x"}, {"role": "also invented", "query": "y"}])
        outcome = self.P.outcome_of(True, None, raw)
        assert outcome == self.P.REJECTED
        assert not self.P._hit({"kind": "single"}, outcome, "federation")

    def test_a_plan_is_named_by_its_roles_and_a_dead_call_is_an_error(self):
        assert self.P.outcome_of(True, self.PLAN, json.dumps(self.PLAN)) == "a+b"
        assert self.P.outcome_of(False, None, None) == self.P.ERROR
        assert self.P.outcome_of(False, None, "null") == self.P.ERROR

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

    def test_only_an_intent_the_model_named_is_the_models(self):
        # The reply parses, the function chokes on it and falls back to
        # `general.conversation` -- which the model never said.
        calls = [{"raw": '{"intent": "mcp.weather.get_forecast", "parameters": null}'}]
        named = self.N.model_intents(calls)
        assert named == {"mcp.weather.get_forecast"}
        assert "general.conversation" not in named
        assert self.N.got_label("general.conversation", named) == "fallback:general.conversation"
        assert self.N.got_label("mcp.weather.get_forecast", named) == "mcp.weather.get_forecast"

    def test_no_readable_reply_names_nothing(self):
        named = self.N.model_intents([{"raw": "null"}, {"error": "timeout"}, {"raw": ""}])
        assert named == set() and self.N.got_label("general.unresolved", named) == "unparseable"

    def test_a_successful_retry_and_the_ranked_intents_count(self):
        calls = [{"raw": '{"intents": ['},
                 {"raw": '{"intents": [{"intent": "a.b", "confidence": 0.9}, {"intent": "c.d", "confidence": 0.2}]}'}]
        assert self.N.model_intents(calls) == {"a.b", "c.d"}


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

    def _job(self, watch, jobs, answer):
        async def call():
            await self._drain(watch)  # swallows a failed call, like the functions under test
            return answer

        return asyncio.run(self.V.run_job(watch, jobs, "c", 0, call))

    def test_a_job_is_an_error_whatever_text_the_function_made_up(self):
        jobs: list = []
        assert self._job(self.V._Watch(_Client("call")), jobs, "Da ist etwas schiefgelaufen.") is None
        assert jobs[0]["outcome"] == "ERROR" and "ConnectionError" in jobs[0]["error"]

    def test_the_next_job_does_not_inherit_the_failure(self):
        jobs: list = []
        watch = self.V._Watch(_Client("call"))
        self._job(watch, jobs, None)
        watch.client = _Client(None)
        assert self._job(watch, jobs, "") == ""  # a blank page is an answer
        assert [j["outcome"] for j in jobs] == ["ERROR", "ok"]

    def test_a_function_that_returns_nothing_is_an_error(self):
        jobs: list = []
        assert self._job(self.V._Watch(_Client(None)), jobs, None) is None
        assert jobs[0]["error"] == "the function returned nothing"

    def test_score_page_ignores_spacing_and_case(self):
        got = self.V.score_page({"expect": ["RE-2026", "267,16"]}, "re - 2026 total")
        assert got == {"checks": {"strings": [True, False]}, "missing": ["267,16"]}


# ---------------------------------------------------------------------------
# run_*_eval.py
# ---------------------------------------------------------------------------

def _answers(monkeypatch, raw):
    """Every runner resolves its client through this name at call time."""
    from utils import llm_client

    monkeypatch.setattr(llm_client, "get_default_client", lambda: Q.Recorder(None, dry_reply=raw))


class TestKgEvalUnparsed:
    CASE = {"id": "c", "user_message": "Hallo", "assistant_response": "Hi."}

    def test_an_unreadable_answer_fails_a_case_that_only_forbids(self):
        import run_kg_extraction_eval as R

        expect = {"entities_must_not_include": ["Alice"], "entity_count_at_most": 2}
        assert R.check_expectations([], [], expect) == (True, [])  # an EMPTY answer may pass
        passed, failures = R.check_expectations([], [], expect, parsed=False)
        assert not passed and failures == [R.UNPARSED]

    @pytest.mark.parametrize("raw,readable", [
        ('{"entities": [], "relations": []}', True),
        ("Keine Entitäten gefunden.", False),
        ("{}", False),                                    # parses, holds nothing to forbid
        ('{"entities": null, "relations": []}', False),   # ended the run before
    ])
    def test_extract_tells_empty_from_unreadable(self, monkeypatch, raw, readable):
        import run_kg_extraction_eval as R

        _answers(monkeypatch, raw)
        assert asyncio.run(R._extract(self.CASE)) == ([], [], readable)

    def test_an_entity_that_is_no_object_does_not_end_the_run(self, monkeypatch):
        import run_kg_extraction_eval as R

        _answers(monkeypatch, '{"entities": ["Alice", {"name": "Bob", "type": "person"}], "relations": null}')
        entities, relations, readable = asyncio.run(R._extract(self.CASE))
        assert entities == [{"name": "Bob", "type": "person"}] and relations == [] and readable


class TestSubsumeEvalUnparsed:
    CASE = {"id": "c", "user": "Hallo", "user_message": "Hallo"}

    @pytest.mark.parametrize("raw,holds", [("[]", True), ("```json\n[]\n```", True), ("[] (see [1])", True),
                                           ("nothing to remember", False), ("", False), ("[1,", False)])
    def test_empty_and_unreadable_are_told_apart(self, raw, holds):
        import run_subsume_recall_loss_eval as R

        assert R._holds_json_array(raw) is holds

    def test_the_extraction_raises_on_an_answer_it_cannot_read(self, monkeypatch):
        import run_subsume_recall_loss_eval as R

        _answers(monkeypatch, "[]")
        assert asyncio.run(R._extract_memory(self.CASE)) == []
        _answers(monkeypatch, "Nichts zu merken.")
        with pytest.raises(R.Unparseable):
            asyncio.run(R._extract_memory(self.CASE))
        _answers(monkeypatch, "{}")
        with pytest.raises(R.Unparseable):
            asyncio.run(R._extract_kg(self.CASE))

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
        import run_memory_subject_eval as R

        case = {"expect": {"all_null": True}}
        assert R._check(case, [], set()) == []  # an EMPTY answer may pass
        assert R._check(case, [], set(), parsed=False) == [R.UNPARSED]

    @pytest.mark.parametrize("raw,readable", [("[]", True), ("```json\n[]\n```", True),
                                              ("Nichts zu merken.", False), ("", False)])
    def test_subjects_for_tells_empty_from_unreadable(self, raw, readable):
        import run_memory_subject_eval as R

        from services.conversation_memory_service import ConversationMemoryService

        got = asyncio.run(R._subjects_for(ConversationMemoryService(None), Q.Recorder(None, dry_reply=raw),
                                          "m", "de", "Hallo", "Ok."))
        assert got == ([], readable)

    def test_a_subject_that_is_no_string_does_not_end_the_run(self):
        import run_memory_subject_eval as R

        assert R._check({"expect": {"all_null": True}}, [["Anna"], 5], set())  # fails, does not raise


class TestParamsMatchNegativeForms:
    """`null` = absent, `not:<pattern>` = absent or not matching -- for EVERY name of `a|b`."""

    def _match(self, expected, got):
        import _llm_bench as B

        return B.params_match(expected, got)

    def test_null_holds_only_when_every_name_is_absent(self):
        assert self._match({"date_from|date_to": None}, {"query": "x"}) == (True, [])
        assert self._match({"date_from|date_to": None}, {"date_from": ""}) == (True, [])
        assert self._match({"date_from|date_to": None}, {"date_to": "2025-12-31"}) == (
            False, ["date_from|date_to"])

    def test_not_fails_when_any_name_matches(self):
        assert self._match({"query": "not:20[0-9]{2}"}, {"query": "Versicherung Sturm"}) == (True, [])
        assert self._match({"query": "not:20[0-9]{2}"}, {}) == (True, [])
        assert self._match({"query": "not:20[0-9]{2}"}, {"query": "Versicherung 2025"}) == (
            False, ["query"])

    def test_the_positive_forms_are_unchanged(self):
        assert self._match({"date_from|created_after": "re:^2025-01-01$"},
                           {"created_after": "2025-01-01"}) == (True, [])
        assert self._match({"query": "x"}, {"query": "y"}) == (False, ["query"])
