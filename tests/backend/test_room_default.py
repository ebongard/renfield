"""The room of the requesting device is filled in where the call is executed.

A prompt that named the room drew every room-less call into it -- also a
follow-up whose previous turn acted in another room (replay 2026-12-29, 20 of
20 on one model). A prompt that follows the room-default contract does not
name the room: the offered tool says what a call without a room means, and
the parameter the model left open gets the room at execution.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.agent_service import AgentContext
from services.agent_tools import ToolDefinition
from services.conversation_thread import ROOMS_ACTED_KEY
from services.prompt_manager import prompt_manager
from services.room_default import WHOLE_HOUSE, offered_parameters, room_acted_in, same_room, with_room_default
from tests.backend import test_agent_steps_last as steps

pytestmark = pytest.mark.unit

_HA = "mcp.homeassistant.HassTurnOff"
_HA_PARAMS = {"name": "", "area": "", "floor": "", "domain": ""}
_VOLUME = "internal.media_control"
_VOLUME_PARAMS = {"action": "", "room_name": "", "volume_step": ""}


# --- the default itself --------------------------------------------------------

def test_a_call_without_a_target_gets_the_room():
    assert with_room_default(_HA, {"domain": ["light"]}, _HA_PARAMS, "Wohnzimmer") == {
        "domain": ["light"], "area": "Wohnzimmer",
    }


@pytest.mark.parametrize("given", [
    {"area": "Küche"},                 # the model named a room: the previous turn's, or the task's
    {"name": "Stehlampe"},             # a device by name
    {"floor": "Erdgeschoss"},          # a floor
])
def test_a_call_that_says_where_it_acts_is_left_alone(given):
    parameters = {"domain": ["light"], **given}

    assert with_room_default(_HA, parameters, _HA_PARAMS, "Wohnzimmer") == parameters


def test_a_whole_house_call_gets_no_room_and_the_parameter_is_not_sent_on():
    result = with_room_default(_HA, {WHOLE_HOUSE: True, "domain": ["light"]}, _HA_PARAMS, "Wohnzimmer")

    assert result == {"domain": ["light"]}


def test_whole_house_false_is_a_plain_call():
    result = with_room_default(_HA, {WHOLE_HOUSE: False, "domain": ["light"]}, _HA_PARAMS, "Wohnzimmer")

    assert result == {"domain": ["light"], "area": "Wohnzimmer"}


@pytest.mark.parametrize("doubtful", ["false", "False", "nein", "0", 0, 1, [], "yes"])
def test_only_an_explicit_true_asks_for_the_whole_house(doubtful):
    """The step schema does not type a tool's parameters. A value that is not
    plainly true must cost one room at most, never the house."""
    result = with_room_default(_HA, {WHOLE_HOUSE: doubtful, "domain": ["light"]}, _HA_PARAMS, "Wohnzimmer")

    assert result == {"domain": ["light"], "area": "Wohnzimmer"}


@pytest.mark.parametrize("stated", [True, "true", "True", " TRUE "])
def test_true_as_a_boolean_or_as_text_asks_for_the_whole_house(stated):
    result = with_room_default(_HA, {WHOLE_HOUSE: stated, "domain": ["light"]}, _HA_PARAMS, "Wohnzimmer")

    assert result == {"domain": ["light"]}


def test_the_parameter_is_never_sent_on_even_without_a_room():
    assert with_room_default(_HA, {WHOLE_HOUSE: True}, _HA_PARAMS, None) == {}


# --- what the model is offered -------------------------------------------------

def test_the_room_parameter_says_what_leaving_it_out_means():
    offered = offered_parameters(_HA, {"name": "string", "area": "string", "floor": "string", "domain": "array"}, "NOTE", "HOUSE")

    assert offered["area"] == "string (NOTE)"
    assert offered["name"] == "string" and offered["domain"] == "array"
    # Bare, one model set it for a plain command (measured): it says when it applies.
    assert offered[WHOLE_HOUSE] == "boolean (HOUSE)"
    # After the last parameter that names a target, as it was measured.
    assert list(offered) == ["name", "area", "floor", WHOLE_HOUSE, "domain"]


def test_an_internal_room_tool_is_offered_no_whole_house():
    offered = offered_parameters(_VOLUME, {"action": "string", "room_name": "string"}, "NOTE", "HOUSE")

    assert offered == {"action": "string", "room_name": "string (NOTE)"}


_CONTROLS = "internal.device_controls"


def test_the_control_widget_shows_this_room_unless_the_whole_house_is_asked_for():
    """Its call without a room shows every room, so it takes ``whole_house``
    like Home Assistant's tools; "the switches here" gets the room."""
    declared = {"room": "string"}

    assert offered_parameters(_CONTROLS, declared, "NOTE", "HOUSE") == {
        "room": "string (NOTE)", WHOLE_HOUSE: "boolean (HOUSE)",
    }
    assert with_room_default(_CONTROLS, {}, declared, "Wohnzimmer") == {"room": "Wohnzimmer"}
    assert with_room_default(_CONTROLS, {WHOLE_HOUSE: True}, declared, "Wohnzimmer") == {}
    assert with_room_default(_CONTROLS, {"room": "Küche"}, declared, "Wohnzimmer") == {"room": "Küche"}


def test_an_internal_room_tool_does_not_send_a_whole_house_it_was_never_offered():
    # The control for the test above: the volume tool has no "everywhere".
    given = {"action": "mute", WHOLE_HOUSE: True}

    assert with_room_default(_VOLUME, given, _VOLUME_PARAMS, "Wohnzimmer") == {
        "action": "mute", WHOLE_HOUSE: True, "room_name": "Wohnzimmer",
    }


def test_a_tool_without_a_room_parameter_is_offered_as_it_is():
    declared = {"room_name": "string", "text": "string"}

    assert offered_parameters("internal.announce", declared, "NOTE", "HOUSE") is declared


def test_without_a_room_nothing_is_filled():
    assert with_room_default(_HA, {"domain": ["light"]}, _HA_PARAMS, None) == {"domain": ["light"]}


def test_a_tool_that_declares_no_room_parameter_is_left_alone():
    assert with_room_default("mcp.homeassistant.GetDateTime", {}, {}, "Wohnzimmer") == {}


def test_a_state_query_gets_no_room_and_is_offered_as_it_is():
    """A question is not an action: asked whether a light is on ANYWHERE, a
    query filled with the device's room answered for that room alone."""
    query = "mcp.homeassistant.GetLiveContext"
    declared = {"area": "string", "domain": "array"}

    assert with_room_default(query, {"domain": ["light"]}, declared, "Wohnzimmer") == {"domain": ["light"]}
    assert offered_parameters(query, declared, "NOTE", "HOUSE") is declared


def test_an_internal_room_tool_gets_the_room():
    assert with_room_default(_VOLUME, {"action": "mute"}, _VOLUME_PARAMS, "Wohnzimmer") == {
        "action": "mute", "room_name": "Wohnzimmer",
    }
    named = {"action": "mute", "room_name": "Küche"}
    assert with_room_default(_VOLUME, named, _VOLUME_PARAMS, "Wohnzimmer") == named


@pytest.mark.parametrize("tool", [
    "internal.announce",               # the room of the person addressed, not the requester's
    "internal.presence_history",       # a question about a room
    "mcp.jellyfin.search",
])
def test_another_tools_room_name_is_not_the_requesters_room(tool):
    declared = {"room_name": "", "text": ""}

    assert with_room_default(tool, {"text": "x"}, declared, "Wohnzimmer") == {"text": "x"}


def test_the_given_parameters_are_not_changed_in_place():
    given = {"domain": ["light"]}

    with_room_default(_HA, given, _HA_PARAMS, "Wohnzimmer")

    assert given == {"domain": ["light"]}


# --- the agent applies it only where the prompt follows the contract ----------

def _agent(prompt_key: str, room: str | None = "Wohnzimmer"):
    agent = steps._agent()
    agent._prompt_key = prompt_key
    agent._room_name = room
    agent.tool_registry._tools[_HA] = ToolDefinition(
        name=_HA, description="Turns off a device.",
        parameters={"name": "string", "area": "string", "floor": "string", "domain": "array"},
    )
    return agent


def test_a_turn_under_the_contract_fills_the_room():
    assert _agent("agent_prompt_smart_home")._as_executed(_HA, {"domain": ["light"]}) == {
        "domain": ["light"], "area": "Wohnzimmer",
    }


def test_a_turn_whose_prompt_names_the_room_is_executed_as_decided():
    # The control for the test above: same call, a prompt outside the contract.
    assert _agent("agent_prompt_media")._as_executed(_HA, {"domain": ["light"]}) == {"domain": ["light"]}
    assert _agent("agent_prompt")._as_executed(_HA, None) == {}


def test_native_function_calling_is_outside_the_contract():
    agent = _agent("agent_prompt_smart_home")
    agent.role = SimpleNamespace(native_function_calling=True)

    assert agent._as_executed(_HA, {"domain": ["light"]}) == {"domain": ["light"]}


@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_answer_is_written_knowing_the_room(lang):
    """A question about "here" is answered from a result that covers every
    room; the answer step is where the room is told (measured 2026-12-30:
    without it both models read out all rooms, 10 of 10)."""
    plain = prompt_manager.get("agent", "final_answer_write", lang=lang)

    told = _agent("agent_prompt_smart_home", room="Sonnenzimmer")._answer_instruction(lang)

    assert told.startswith(plain) and "Sonnenzimmer" in told[len(plain):]


def test_the_answer_instruction_is_unchanged_where_the_prompt_names_the_room_or_there_is_none():
    plain = prompt_manager.get("agent", "final_answer_write", lang="de")

    assert _agent("agent_prompt_media", room="Sonnenzimmer")._answer_instruction("de") == plain
    assert _agent("agent_prompt_smart_home", room=None)._answer_instruction("de") == plain


async def _prompt(prompt_key: str, lang: str = "de", room: str | None = "Sonnenzimmer") -> str:
    agent = _agent(prompt_key)
    return await agent._build_agent_prompt(
        "Mach das Licht aus.", AgentContext(original_message="Mach das Licht aus."),
        room_context={"room_name": room} if room else None, lang=lang,
    )


@pytest.mark.parametrize("lang", ["de", "en"])
async def test_the_prompt_under_the_contract_does_not_name_the_room(lang):
    prompt = await _prompt("agent_prompt_smart_home", lang)

    note = prompt_manager.get("agent", "room_default_note", lang=lang).strip()

    assert "Sonnenzimmer" not in prompt
    assert f"area: string ({note})" in prompt
    house = prompt_manager.get("agent", "room_default_whole_house_note", lang=lang).strip()
    assert house and f"{WHOLE_HOUSE}: boolean ({house})" in prompt


async def test_a_prompt_outside_the_contract_still_names_the_room():
    prompt = await _prompt("agent_prompt_media")

    assert "Sonnenzimmer" in prompt
    assert WHOLE_HOUSE not in prompt


async def test_without_a_room_the_tools_are_offered_as_they_are():
    # A chat from a browser: nothing would be filled, so nothing is promised.
    prompt = await _prompt("agent_prompt_smart_home", room=None)

    assert "area: string," in prompt
    assert WHOLE_HOUSE not in prompt


# --- the room a call was aimed at, and what the next turn learns of it ------------

def test_the_room_of_a_call_is_read_from_what_is_executed():
    assert room_acted_in(_HA, {"area": "Küche", "domain": ["light"]}, _HA_PARAMS) == "Küche"
    assert room_acted_in(_VOLUME, {"room_name": " Flur "}, _VOLUME_PARAMS) == "Flur"


@pytest.mark.parametrize("tool, executed, declared", [
    (_HA, {"name": "Stehlampe"}, _HA_PARAMS),              # a device, not a room
    (_HA, {"domain": ["light"]}, _HA_PARAMS),              # the whole house
    ("internal.announce", {"room_name": "Küche"}, {"room_name": ""}),  # somebody else's room
    (_HA, {"area": ["Küche"]}, _HA_PARAMS),                # not a name
])
def test_a_call_that_names_no_room_to_act_in_has_none(tool, executed, declared):
    assert room_acted_in(tool, executed, declared) is None


def test_the_agent_notes_each_room_once_named_or_filled():
    agent = _agent("agent_prompt_smart_home")

    agent._as_executed(_HA, {"area": "Küche"})
    agent._as_executed(_HA, {"domain": ["light"]})         # filled with the device's room
    agent._as_executed(_HA, {"area": "Küche"})

    assert agent.rooms_acted == ["Küche", "Wohnzimmer"]


def test_a_named_room_is_noted_outside_the_contract_too():
    # The media prompt names the room itself; a call that names one is still a record.
    agent = _agent("agent_prompt_media")

    agent._as_executed(_HA, {"area": "Küche"})
    agent._as_executed(_HA, {"domain": ["light"]})         # nothing filled here

    assert agent.rooms_acted == ["Küche"]


@pytest.mark.parametrize("one, other", [("Küche", "kueche"), (" Wohnzimmer", "WOHNZIMMER"), ("Straße", "strasse")])
def test_a_room_spelled_differently_is_the_same_room(one, other):
    assert same_room(one, other)


def test_two_rooms_are_two_rooms():
    assert not same_room("Küche", "Kuche") and not same_room("Bad", "Bad oben")


def test_no_line_when_the_previous_turn_spelled_this_room_out():
    agent = _agent("agent_prompt_smart_home", room="Küche")

    assert agent._previous_turn_elsewhere(_after(["Kueche"]), "de") == ""


def test_the_rooms_of_one_agent_do_not_reach_another():
    first = _agent("agent_prompt_smart_home")
    first._as_executed(_HA, {"area": "Küche"})

    assert _agent("agent_prompt_smart_home").rooms_acted == []


def _after(rooms: list[str] | None) -> list[dict]:
    metadata = {ROOMS_ACTED_KEY: rooms} if rooms is not None else {}
    return [
        {"role": "user", "content": "Mach das Licht in der Küche aus."},
        {"role": "assistant", "content": "Erledigt.", "metadata": metadata},
    ]


@pytest.mark.parametrize("lang", ["de", "en"])
def test_a_follow_up_learns_that_the_previous_turn_acted_elsewhere(lang):
    """Without the line both models answered "the same here too" as done,
    with no call (10 of 10): nothing told them that "here" is not where the
    previous turn acted. The device's room stays unnamed."""
    line = _agent("agent_prompt_smart_home", room="Sonnenzimmer")._previous_turn_elsewhere(_after(["Küche"]), lang)

    assert line == prompt_manager.get("agent", "previous_turn_other_room", lang=lang)
    assert line.strip() and "Sonnenzimmer" not in line and "Küche" not in line


@pytest.mark.parametrize("history", [
    _after(["Sonnenzimmer"]),          # the previous turn acted here
    _after(["sonnenzimmer "]),         # the same room, as a model may spell it
    _after(["Küche", "Sonnenzimmer"]), # here among others
    _after([]),                        # it named no room
    _after(None),                      # an old row, or another member's turn
    [],                                # no previous turn
])
def test_no_line_when_the_previous_turn_was_here_or_named_no_room(history):
    agent = _agent("agent_prompt_smart_home", room="Sonnenzimmer")

    assert agent._previous_turn_elsewhere(history, "de") == ""


def test_no_line_without_a_room_or_outside_the_contract():
    elsewhere = _after(["Küche"])

    assert _agent("agent_prompt_smart_home", room=None)._previous_turn_elsewhere(elsewhere, "de") == ""
    assert _agent("agent_prompt_media", room="Sonnenzimmer")._previous_turn_elsewhere(elsewhere, "de") == ""


async def test_the_line_stands_under_the_previous_exchange_in_the_prompt():
    agent = _agent("agent_prompt_smart_home", room="Sonnenzimmer")
    line = prompt_manager.get("agent", "previous_turn_other_room", lang="de")

    prompt = await agent._build_agent_prompt(
        "Und hier auch.", AgentContext(original_message="Und hier auch."),
        conversation_history=_after(["Küche"]), room_context={"room_name": "Sonnenzimmer"}, lang="de",
    )

    assert "Assistant: Erledigt.\n" + line in prompt


# --- the shipped prompts keep the contract -------------------------------------

def test_every_prompt_under_the_contract_exists_and_never_asks_for_the_current_room():
    listed = prompt_manager.get_config("agent", "room_default_prompts")
    assert listed, "no prompt follows the contract: the tests above check nothing"
    for key in listed:
        for lang in ("de", "en"):
            text = prompt_manager.get(
                "agent", key, lang=lang, message="", room_context="", conv_context="",
                memory_context="", document_context="", personality_context="", time_context="",
                tools_prompt="", self_learning_blocks="", history_prompt="", step_directive="",
            )
            assert text, f"{key} ({lang}) is missing"
            for placeholder in ("<aktueller_raum>", "<current_room>"):
                assert placeholder not in text, f"{key} ({lang}) tells the model to pass the current room"
