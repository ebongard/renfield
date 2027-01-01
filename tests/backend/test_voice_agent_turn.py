"""A spoken turn runs through the agent loop (stage 6 of the architecture review).

`run_voice_turn_on_loop` is the seam between the satellite handler and the
loop. These tests pin what the seam promises: no loop means None (the caller
keeps the classic path), the identity the caller resolved reaches the loop
unchanged, a refused request is answered with the refusal, and the answer
passes the output gate.
"""
from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ha_glue.services import voice_agent_turn as vat
from services.agent_router import AgentRole
from services.agent_service import AgentStep

pytestmark = [pytest.mark.unit, pytest.mark.backend]

HANDLER = Path(vat.__file__).parents[1] / "api" / "websocket" / "satellite_handler.py"


def _role(name: str = "smart_home") -> AgentRole:
    return AgentRole(
        name=name, description={"de": name, "en": name},
        mcp_servers=["homeassistant"], internal_tools=["internal.device_controls"],
    )


class _FakeAgent:
    """Stands in for AgentService: replays scripted steps and calls the
    executor once per scripted tool result, like the loop does."""

    seen: dict = {}
    steps: list[AgentStep] = []
    executor_results: list[dict] = []
    rooms_acted: list[str] = []

    def __init__(self, registry, role=None, chosen_areas=None):
        type(self).seen = {"role": role, "chosen_areas": chosen_areas, "registry": registry}
        self.chosen_area = None

    def answer_is_spoken(self):
        _FakeAgent.seen["spoken"] = True

    def set_prompt_asker(self, user_id):
        type(self).seen["prompt_asker"] = user_id

    def knows_corrections(self, corrections, tools=None):
        type(self).seen["corrections"] = corrections
        type(self).seen["corrected_tools"] = tools

    async def run(self, **kwargs):
        from utils.voice_context import voice_originated
        type(self).seen["run"] = kwargs
        type(self).seen["voice_originated"] = voice_originated.get()
        for _ in type(self).executor_results:
            await kwargs["executor"].execute({"intent": "x"})
        for step in type(self).steps:
            yield step


@pytest.fixture
def loop(monkeypatch):
    """A loop made of fakes: router, registry, agent, executor, gate."""
    role = _role()
    router = MagicMock()
    router.role_for_turn = AsyncMock(return_value=(role, None))
    app = SimpleNamespace(state=SimpleNamespace(agent_router=router, mcp_manager=MagicMock()))

    monkeypatch.setattr(vat.settings, "agent_enabled", True)
    registry = MagicMock()
    create = AsyncMock(return_value=registry)
    monkeypatch.setattr("services.agent_tools.AgentToolRegistry.create", create)
    monkeypatch.setattr("services.agent_service.AgentService", _FakeAgent)
    monkeypatch.setattr("utils.hooks.run_hooks", AsyncMock(return_value=[]))

    results: list[dict] = []
    inner = MagicMock()
    inner.execute = AsyncMock(side_effect=lambda *_a, **_k: results.pop(0))
    monkeypatch.setattr("services.action_executor.ActionExecutor", lambda **_k: inner)

    gate = AsyncMock(side_effect=lambda text, **_k: f"gated:{text}")
    monkeypatch.setattr("services.output_gate.apply_check_output_gate", gate)

    _FakeAgent.steps, _FakeAgent.executor_results, _FakeAgent.seen = [], [], {}

    stored = AsyncMock(return_value=[])
    monkeypatch.setattr("services.intent_feedback_service.similar_tool_corrections", stored)

    def script(steps, executor_results=()):
        _FakeAgent.steps = list(steps)
        _FakeAgent.executor_results = list(executor_results)
        results[:] = list(executor_results)

    return SimpleNamespace(app=app, router=router, role=role, create=create, gate=gate, script=script,
                           stored=stored)


async def _turn(loop, **over):
    kwargs = dict(
        app=loop.app, text="Mach das Licht an.", lang="de", ollama=MagicMock(),
        conversation_history=[{"role": "user", "content": "Hallo"}],
        room_context={"room_name": "Küche"}, time_context="Es ist 10:00.",
        user_permissions=["mcp.homeassistant"], user_id=7, session_id="room-1",
        learn_from_turn=False, prompt_user_id=None,
    )
    kwargs.update(over)
    return await vat.run_voice_turn_on_loop(**kwargs)


class TestStoredCorrections:
    """A correction is personal: looked up for the person the handler vouches
    for, and handed to the agent."""

    @pytest.mark.parametrize("vouched", [7, None])
    async def test_they_are_looked_up_for_the_vouched_person(self, loop, vouched):
        found = [{"message_text": "m", "corrected_value": "internal.device_controls"}]
        loop.stored.return_value = found
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="Ok.")])

        await _turn(loop, user_id=3, prompt_user_id=vouched)

        loop.stored.assert_awaited_once_with("Mach das Licht an.", vouched)
        assert _FakeAgent.seen["corrections"] == found

    async def test_a_turn_in_an_area_gets_the_corrected_tools_from_beyond_it(self, loop, monkeypatch):
        found = [{"message_text": "m", "corrected_value": "mcp.calendar.list_events"}]
        loop.stored.return_value = found
        loop.role.route_layer = "area"
        beyond = AsyncMock(return_value={"mcp.calendar.list_events": object()})
        monkeypatch.setattr("services.agent_service.tools_a_stored_correction_names", beyond)
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="Ok.")])

        await _turn(loop, prompt_user_id=7)

        assert beyond.await_args.args[:2] == (found, loop.role)
        assert list(_FakeAgent.seen["corrected_tools"]) == ["mcp.calendar.list_events"]

    async def test_the_unscoped_role_needs_none(self, loop):
        # It already holds every tool.
        loop.stored.return_value = [{"message_text": "m", "corrected_value": "mcp.calendar.list_events"}]
        assert loop.role.route_layer != "area", "the fixture role became an area: the test checks nothing"
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="Ok.")])

        await _turn(loop, prompt_user_id=7)

        assert _FakeAgent.seen["corrected_tools"] is None


class TestNoLoop:
    async def test_agent_switched_off_means_the_classic_path(self, loop, monkeypatch):
        monkeypatch.setattr(vat.settings, "agent_enabled", False)
        assert await _turn(loop) is None
        loop.router.role_for_turn.assert_not_awaited()

    async def test_no_router_means_the_classic_path(self, loop):
        loop.app.state.agent_router = None
        assert await _turn(loop) is None


class TestTheTurn:
    async def test_the_answer_of_the_loop_passes_the_output_gate(self, loop):
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="Ein Witz.")])

        turn = await _turn(loop)

        assert turn.answer == "gated:Ein Witz."
        assert turn.action_result is None
        assert turn.refused is False
        assert turn.intent["intent"] == "agent.smart_home"
        assert loop.gate.await_args.kwargs["user_id"] == 7
        assert loop.gate.await_args.kwargs["role_name"] == "smart_home"

    async def test_the_identity_the_caller_resolved_reaches_the_loop_unchanged(self, loop):
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])

        await _turn(loop, user_permissions=["a", "b"], user_id=42)

        run = _FakeAgent.seen["run"]
        assert run["user_permissions"] == ["a", "b"]
        assert run["user_id"] == 42
        assert run["session_id"] == "room-1"
        assert run["room_context"] == {"room_name": "Küche"}
        assert run["time_context"] == "Es ist 10:00."

    async def test_the_registry_is_the_one_of_the_role(self, loop):
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])

        await _turn(loop)

        kwargs = loop.create.await_args.kwargs
        assert kwargs["server_filter"] == ["homeassistant"]
        assert kwargs["internal_filter"] == ["internal.device_controls"]
        assert _FakeAgent.seen["role"] is loop.role

    async def test_the_areas_the_router_chose_are_handed_to_the_agent(self, loop):
        general = replace(_role("general"), mcp_servers=None, internal_tools=None)
        loop.router.role_for_turn = AsyncMock(return_value=(general, ["smart_home", "reminders"]))
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])

        await _turn(loop)

        assert _FakeAgent.seen["chosen_areas"] == ["smart_home", "reminders"]

    async def test_the_turn_hands_on_the_rooms_its_calls_were_aimed_at(self, loop, monkeypatch):
        """The next turn's prompt reads them: a follow-up from a room device
        must know when the previous turn acted somewhere else."""
        monkeypatch.setattr(_FakeAgent, "rooms_acted", ["Küche"])
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])

        turn = await _turn(loop)

        assert turn.rooms_acted == ("Küche",)

    async def test_a_turn_without_a_room_call_hands_on_none(self, loop):
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])

        assert (await _turn(loop)).rooms_acted == ()

    async def test_a_spoken_turn_brings_no_role_hint_and_no_knowledge_switch(self, loop):
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])

        await _turn(loop)

        kwargs = loop.router.role_for_turn.await_args.kwargs
        assert kwargs["role_hint"] is None
        assert "knowledge_requested" not in kwargs
        assert kwargs["known_context"] == ""

    async def test_the_seam_says_that_the_answer_is_spoken(self, loop):
        """The form of a spoken answer is set by the caller that speaks it,
        not inferred from a room context a reconnecting satellite lacks."""
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])

        await _turn(loop)

        assert _FakeAgent.seen["spoken"] is True

    async def test_a_tool_that_ran_becomes_the_outcome_of_the_turn(self, loop):
        loop.script([
            AgentStep(step_number=1, step_type="tool_call", tool="mcp.homeassistant.HassTurnOn"),
            AgentStep(step_number=1, step_type="tool_result", tool="mcp.homeassistant.HassTurnOn",
                      success=True, data={"ok": True}),
            AgentStep(step_number=2, step_type="final_answer", content="Licht ist an."),
        ])

        turn = await _turn(loop)

        assert turn.action_result["success"] is True
        assert turn.tool_results == [("mcp.homeassistant.HassTurnOn", {"ok": True})]

    async def test_a_tool_that_failed_makes_the_turn_a_failure(self, loop):
        loop.script([
            AgentStep(step_number=1, step_type="tool_call", tool="mcp.homeassistant.HassTurnOn"),
            AgentStep(step_number=1, step_type="tool_result", tool="mcp.homeassistant.HassTurnOn",
                      success=False, content="unavailable"),
            AgentStep(step_number=2, step_type="final_answer", content="Das ging nicht."),
        ])

        turn = await _turn(loop)

        assert turn.action_result["success"] is False
        assert turn.refused is False

    async def test_the_first_action_is_announced_once(self, loop):
        announced = AsyncMock()
        loop.script([
            AgentStep(step_number=1, step_type="tool_call", tool="a"),
            AgentStep(step_number=1, step_type="tool_result", tool="a", success=True, data={"x": 1}),
            AgentStep(step_number=2, step_type="tool_call", tool="b"),
            AgentStep(step_number=2, step_type="tool_result", tool="b", success=True, data={"x": 2}),
            AgentStep(step_number=3, step_type="final_answer", content="ok"),
        ])

        await _turn(loop, on_first_action=announced)

        assert announced.await_count == 1

    async def test_a_turn_without_a_tool_announces_nothing(self, loop):
        announced = AsyncMock()
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])

        await _turn(loop, on_first_action=announced)

        announced.assert_not_awaited()


class TestPromptIdentity:
    @pytest.mark.parametrize("vouched", [None, 42])
    async def test_the_prompt_draws_only_on_the_person_the_handler_vouches_for(self, loop, vouched):
        """The tools run as user 7 either way; whose corrections and skills
        the prompt may carry is the handler's narrower answer."""
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])

        await _turn(loop, user_id=7, prompt_user_id=vouched)

        assert _FakeAgent.seen["prompt_asker"] == vouched
        assert _FakeAgent.seen["run"]["user_id"] == 7

    async def test_the_prompt_builder_uses_the_vouched_identity(self, monkeypatch):
        from services import intent_feedback_service
        from services.agent_service import AgentContext, AgentService

        asked: list = []

        class _Feedback:
            def __init__(self, _db):
                pass

            async def find_similar_corrections(self, _message, feedback_type=None, user_id=None):
                asked.append(user_id)
                return []

        monkeypatch.setattr(intent_feedback_service, "IntentFeedbackService", _Feedback)
        registry = MagicMock()
        registry.build_tools_prompt.return_value = ""
        registry.get_tool_names.return_value = []

        for vouched, expected in ((None, None), (42, 42)):
            agent = AgentService(registry)
            agent.set_prompt_asker(vouched)
            await agent._build_agent_prompt("hi", AgentContext(original_message="hi"), user_id=7)
            assert asked[-1] == expected

        plain = AgentService(registry)  # negative control: no override, the tools' identity
        await plain._build_agent_prompt("hi", AgentContext(original_message="hi"), user_id=7)
        assert asked[-1] == 7


class TestVoiceMarker:
    async def test_the_loop_runs_marked_as_voice_and_the_marker_is_reset(self, loop):
        from utils.voice_context import voice_originated
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])
        assert voice_originated.get() is False

        await _turn(loop)

        assert _FakeAgent.seen["voice_originated"] is True
        assert voice_originated.get() is False


class TestLearning:
    @pytest.mark.parametrize("learn", [True, False])
    async def test_the_caller_decides_whether_the_loop_learns_from_the_turn(self, loop, learn):
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="ok")])

        await _turn(loop, learn_from_turn=learn)

        assert _FakeAgent.seen["run"]["learn_from_turn"] is learn


class TestFailure:
    async def test_a_failure_before_the_loop_started_leaves_the_classic_path(self, loop):
        loop.create.side_effect = RuntimeError("registry down")

        assert await _turn(loop) is None

    async def test_a_failure_inside_the_loop_is_spoken_not_silent(self, loop, monkeypatch):
        class _Breaks(_FakeAgent):
            async def run(self, **kwargs):
                yield AgentStep(step_number=1, step_type="tool_call", tool="a")
                raise RuntimeError("host 192.0.2.9 refused")

        monkeypatch.setattr("services.agent_service.AgentService", _Breaks)

        turn = await _turn(loop)

        assert turn.answer == vat.spoken_failure("de")
        assert "192.0.2.9" not in turn.answer
        assert turn.action_result == {"success": False, "message": vat.spoken_failure("de")}
        loop.gate.assert_not_awaited()

    async def test_a_loop_without_an_answer_is_spoken_not_silent(self, loop):
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="")])

        turn = await _turn(loop)

        assert turn.answer == vat.spoken_failure("de")
        assert turn.action_result is None


class TestRefusal:
    async def test_a_refused_request_is_answered_with_the_refusal(self, loop):
        """The model must not answer the very question the gate declined."""
        loop.script(
            [
                AgentStep(step_number=1, step_type="tool_call", tool="internal.list_calls"),
                AgentStep(step_number=1, step_type="tool_result", tool="internal.list_calls",
                          success=False, content="denied"),
                AgentStep(step_number=2, step_type="final_answer", content="Es rief Person A an."),
            ],
            executor_results=[{"success": False, "permission_denied": True, "message": "technical"}],
        )

        turn = await _turn(loop)

        assert turn.refused is True
        assert turn.answer == vat.spoken_refusal("de")
        assert "technical" not in turn.answer
        assert turn.action_result == {
            "success": False, "permission_denied": True, "message": vat.spoken_refusal("de"),
        }
        loop.gate.assert_not_awaited()

    async def test_a_refusal_next_to_a_tool_that_worked_keeps_the_answer(self, loop):
        """Two requests in one sentence: what was allowed is answered."""
        loop.script(
            [
                AgentStep(step_number=1, step_type="tool_result", tool="a", success=False, content="denied"),
                AgentStep(step_number=2, step_type="tool_result", tool="b", success=True, data={"x": 1}),
                AgentStep(step_number=3, step_type="final_answer", content="Licht ist an."),
            ],
            executor_results=[{"success": False, "permission_denied": True}, {"success": True}],
        )

        turn = await _turn(loop)

        assert turn.refused is False
        assert turn.answer == "gated:Licht ist an."

    async def test_an_action_that_worked_without_data_still_counts(self, loop):
        """`tool_results` keeps only results with data; the light that went
        on without any must not turn the sentence into a refusal."""
        loop.script(
            [
                AgentStep(step_number=1, step_type="tool_result", tool="light", success=True, data=None),
                AgentStep(step_number=2, step_type="tool_result", tool="calls", success=False, content="denied"),
                AgentStep(step_number=3, step_type="final_answer", content="Licht ist an."),
            ],
            executor_results=[{"success": True}, {"success": False, "permission_denied": True}],
        )

        turn = await _turn(loop)

        assert turn.refused is False
        assert turn.answer == "gated:Licht ist an."

    async def test_negative_control_a_plain_failure_is_no_refusal(self, loop):
        loop.script(
            [
                AgentStep(step_number=1, step_type="tool_result", tool="a", success=False, content="down"),
                AgentStep(step_number=2, step_type="final_answer", content="Das ging nicht."),
            ],
            executor_results=[{"success": False, "message": "down"}],
        )

        turn = await _turn(loop)

        assert turn.refused is False
        assert turn.answer == "gated:Das ging nicht."

    def test_the_refusal_is_spoken_in_the_language_of_the_turn(self):
        assert "erkannte Stimme" in vat.spoken_refusal("de")
        assert "recognised voice" in vat.spoken_refusal("en")
        assert vat.spoken_refusal("it") == vat.spoken_refusal("en")


class TestTheHandlerCallsTheSeam:
    """Read from the handler's syntax tree, not from its text."""

    @pytest.fixture(scope="class")
    def call(self):
        tree = ast.parse(HANDLER.read_text(encoding="utf-8"))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_voice_turn_on_loop"
        ]
        assert len(calls) == 1
        return {kw.arg: ast.unparse(kw.value) for kw in calls[0].keywords}

    def test_the_voice_runs_with_the_identity_the_handler_resolved(self, call):
        """Never a wider one: the device account's permissions for an
        unrecognised voice, the person's for a recognised one."""
        assert call["user_permissions"] == "sat_user_permissions"
        assert call["user_id"] == "sat_user_id"

    def test_session_scoped_tools_reach_the_room_conversation(self, call):
        assert call["session_id"] == "satellite_db_session_id"

    def test_the_prompt_identity_is_the_vouched_speaker(self, call):
        assert call["prompt_user_id"] == "speaker_user_id"

    def test_only_a_recognised_person_is_learned_from(self, call):
        """Never the device account: its turns are any voice in the house."""
        assert call["learn_from_turn"] == "speaker_user_id is not None and (not sat_is_device_account)"

    def test_the_filler_opens_with_the_first_action(self, call):
        assert call["on_first_action"] == "_start_filler"


class TestNoLearningSwitchInTheLoop:
    """`learn_from_turn=False` really keeps the post-turn task from starting."""

    @pytest.mark.parametrize(("learn", "spawned"), [(True, 1), (False, 0)])
    async def test_the_post_turn_task_follows_the_argument(self, monkeypatch, learn, spawned):
        from services import agent_service
        from services.agent_service import AgentService

        tasks: list = []

        def _spawn(coro):
            tasks.append(coro)
            coro.close()

        async def _impl(self, *_a, **_k):
            yield AgentStep(step_number=1, step_type="final_answer", content="ok")

        monkeypatch.setattr(agent_service, "_spawn_skill_task", _spawn)
        monkeypatch.setattr(AgentService, "_run_impl", _impl)
        monkeypatch.setattr(agent_service.settings, "trajectory_capture_enabled", True)

        registry = MagicMock()
        registry.get_tool_names.return_value = []
        agent = AgentService(registry)
        async for _ in agent.run("hi", MagicMock(), MagicMock(), user_id=7, learn_from_turn=learn):
            pass

        assert len(tasks) == spawned
