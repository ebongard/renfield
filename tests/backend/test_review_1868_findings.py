"""Findings of the review of the single-loop branch chain (2026-12-28).

Each test names the behaviour the finding was about; the negative controls
show that the test would fail on the state before the fix.
"""
from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from services import telephony_call_list as cl
from services.agent_service import AgentStep, _compress_history_message
from services.conversation_thread import TOOLS_USED_KEY
from tests.backend import test_agent_answer_free_text as free_text
from tests.backend import test_preselect_areas as areas
from tests.backend import test_voice_agent_turn as voice

pytestmark = pytest.mark.unit

BERLIN = ZoneInfo("Europe/Berlin")
loop = voice.loop
_patch_client = free_text._patch_client

@pytest.fixture
def household_areas():
    """The areas of the shipped role file, for the tests that ask for them."""
    saved = list(areas.tool_areas._AREAS)
    areas.tool_areas.set_tool_areas(areas._parse_roles(areas.load_roles_config(str(areas.ROLES_YAML))))
    yield
    areas.tool_areas._AREAS[:] = saved


def _block(*sections: tuple[str, int]) -> str:
    lines = ["Aktionsergebnis — Daten des vorherigen Zugs:"]
    for tool, items in sections:
        lines.append(f"{tool} → {items} Ergebnisse:")
        lines.extend(f"  - id={tool}-{i}, title=T{i}" for i in range(items))
    return "[" + "\n".join(lines) + "]\n\nAntwort."


class TestHistoryKeepsItemsOfEveryResult:
    def test_the_second_tool_keeps_its_first_items(self):
        out = _compress_history_message(_block(("paperless", 5), ("kb", 4)))

        assert "id=kb-0" in out and "id=kb-2" in out
        assert "id=kb-3" not in out and "id=paperless-3" not in out
        assert out.count("weitere Ergebnisse gekürzt") == 2

    def test_negative_control_one_result_is_capped_as_before(self):
        out = _compress_history_message(_block(("paperless", 5)))

        assert "id=paperless-2" in out and "id=paperless-3" not in out
        assert out.count("weitere Ergebnisse gekürzt") == 1


class TestAnEmptyWrittenAnswer:
    @pytest.fixture(autouse=True)
    def no_areas(self, monkeypatch):
        # The scripted turn has one bound call; an area question left over by
        # another test's areas would take it.
        monkeypatch.setattr(areas.tool_areas, "_AREAS", [])

    async def test_it_ends_in_the_summary_not_in_an_empty_answer(self, monkeypatch):
        monkeypatch.setattr(free_text, "_QUOTED", "   ")

        steps, _ = await free_text._run(['{"action": "final_answer"}'])

        final = [s for s in steps if s.step_type == "final_answer"]
        assert len(final) == 1 and final[0].content.strip()

    async def test_the_writing_call_is_dumped_like_every_call_of_the_loop(self, monkeypatch):
        dumped = []

        async def dump(_settings, session_id, _step, kind, call):
            dumped.append((session_id, kind, call))

        monkeypatch.setattr("services.agent_service._maybe_dump_prompt", dump)

        _, calls = await free_text._run(['{"action": "final_answer"}'])

        answer = [d for d in dumped if d[1] == "answer"]
        assert len(answer) == 1 and answer[0][0] == "s"
        # the very dict the client got, minus nothing
        assert answer[0][2]["messages"] == calls[-1]["messages"]


class TestCallListWindow:
    @pytest.mark.parametrize("edge", ["0001-01-01", "9999-12-31"])
    def test_a_date_at_the_edge_of_the_calendar_gets_the_default_window(self, edge):
        today = date(2026, 12, 25)

        assert cl.window({"date_to": edge}, BERLIN, today) == cl.window({}, BERLIN, today)

    def test_negative_control_an_ordinary_date_moves_the_window(self):
        today = date(2026, 12, 25)

        assert cl.window({"date_to": "2026-12-01"}, BERLIN, today) != cl.window({}, BERLIN, today)


class TestVoiceTurn:
    async def test_the_tools_the_turn_called_are_handed_back_once_each(self, loop):
        tool = "mcp.homeassistant.HassTurnOn"
        loop.script([
            AgentStep(step_number=1, step_type="tool_result", tool=tool, success=True, data={"ok": 1}),
            AgentStep(step_number=2, step_type="tool_result", tool=tool, success=True, data={"ok": 1}),
            AgentStep(step_number=3, step_type="final_answer", content="Licht ist an."),
        ])

        turn = await voice._turn(loop)

        assert turn.tools_used == (tool,)

    async def test_a_turn_without_a_tool_names_none(self, loop):
        loop.script([AgentStep(step_number=1, step_type="final_answer", content="Hallo.")])

        assert (await voice._turn(loop)).tools_used == ()

    async def test_a_missing_answer_after_a_tool_that_worked_does_not_ask_to_try_again(self, loop):
        loop.script([
            AgentStep(step_number=1, step_type="tool_result", tool="internal.broadcast_announcement",
                      success=True, data={"sent": 1}),
            AgentStep(step_number=2, step_type="final_answer", content=""),
        ])

        turn = await voice._turn(loop)

        assert turn.answer == voice.vat.spoken_done_unworded("de")
        assert turn.answer != voice.vat.spoken_failure("de")
        assert turn.action_result["success"] is True

    async def test_a_break_after_a_tool_that_worked_keeps_the_result(self, loop, monkeypatch):
        class _Breaks(voice._FakeAgent):
            async def run(self, **kwargs):
                yield AgentStep(step_number=1, step_type="tool_result", tool="phone_call",
                                success=True, data={"ok": 1})
                raise RuntimeError("boom")

        monkeypatch.setattr("services.agent_service.AgentService", _Breaks)

        turn = await voice._turn(loop)

        assert turn.answer == voice.vat.spoken_done_unworded("de")
        assert turn.action_result["success"] is True

    async def test_negative_control_a_break_with_no_tool_still_says_try_again(self, loop, monkeypatch):
        class _Breaks(voice._FakeAgent):
            async def run(self, **kwargs):
                raise RuntimeError("boom")
                yield  # pragma: no cover

        monkeypatch.setattr("services.agent_service.AgentService", _Breaks)

        assert (await voice._turn(loop)).answer == voice.vat.spoken_failure("de")


class TestSatelliteMetadata:
    def test_the_tool_names_go_into_the_turn_metadata(self):
        from ha_glue.api.websocket.satellite_handler import _build_assistant_metadata

        metadata = _build_assistant_metadata({"intent": "agent.smart_home"}, {"success": True}, ("a", "b"))

        assert metadata[TOOLS_USED_KEY] == ["a", "b"]

    def test_no_tool_no_key(self):
        from ha_glue.api.websocket.satellite_handler import _build_assistant_metadata

        assert TOOLS_USED_KEY not in _build_assistant_metadata({"intent": "x"}, None)

    def test_another_asker_does_not_get_the_tool_names(self):
        from services.conversation_service import _ASKER_PRIVATE_KEYS

        assert TOOLS_USED_KEY in _ASKER_PRIVATE_KEYS


class TestAreaQuestionIsDumped:
    async def test_the_area_question_goes_through_the_dump(self, monkeypatch, household_areas):
        from services import agent_service as svc

        dumped = []

        async def dump(_settings, session_id, _step, kind, call):
            dumped.append((session_id, kind, call))

        monkeypatch.setattr(svc, "_maybe_dump_prompt", dump)
        sent = []

        async def chat(**kwargs):
            sent.append(kwargs)
            raise TimeoutError

        client = MagicMock()
        client.chat = chat

        assert await svc.choose_areas("Licht an", client, "m", "de", None, session_id="s1") is None
        assert len(sent) == 1, "no area question was asked: the test checks nothing"
        assert dumped[0][:2] == ("s1", "areas")
        assert dumped[0][2] == sent[0]
