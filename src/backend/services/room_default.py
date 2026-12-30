"""The room a request came from, applied where a tool call is executed.

A turn from a room device (a satellite, a wall panel) used to carry the room's
name in its prompt, with rules about when it applies. One model then took the
named room for every call that named none itself -- also for a follow-up
whose previous turn acted in ANOTHER room: the name alone, without any rule,
drew the call there in 20 of 20 replays (2026-12-29,
``docs/design/agent-optimization-loop.md``).

A prompt that follows the room-default contract (``room_default_prompts`` in
``prompts/agent.yaml``) therefore names neither the room nor a rule about it.
The contract is part of the TOOL as the model is offered it:

- the room parameter's description says what a call without it means;
- a tool for which a call without a room means every room (Home Assistant's
  tools, the device-control widget) gets one more parameter, ``whole_house``,
  because such a call would otherwise be both "here" and "everywhere".

And the room is filled in HERE, at the execution boundary -- the way a weather
call without a place gets the installation's place. The message is never
rewritten: what the model decided is executed, and only a parameter it left
open gets the default.

🛑 Where the contract is told matters, and that is measured, not taste. The
same sentence as a rule or as a block of the prompt made one model leave the
room out of a follow-up (10 of 10), and a marker VALUE for the whole house
(``area: "*"``) spread to plain commands on the other (10 of 10). In the
parameter list both models did all three -- follow-up, plain command, whole
house -- in 10 of 10.

🛑 ``whole_house`` needs its own description. Offered bare, one model set it
to true for a plain command whenever the turn's other tools spoke of "all
devices" (20 of 20 replays; the catalog lost the case in 2 of 5) -- a command
for one room would have switched the house. With the description both models
did all three in 10 of 10; a longer one that also said "else leave it out"
made the other model answer the follow-up without a call (10 of 10).

🛑 The room is still told where the ANSWER is written (``final_answer_room``):
a question about "here" is answered from a result that covers every room, and
no parameter carries that. Without it both models read out all rooms for a
question about this one (10 of 10, 2026-12-30). The answer step makes no
calls, so the name cannot draw one.
"""
from __future__ import annotations

#: The parameter Home Assistant's tools are offered with under the contract.
#: Never sent on: the tool itself takes a call without a room as every room.
WHOLE_HOUSE = "whole_house"

#: Home Assistant's intent tools name their target by any of these; a call
#: that sets one of them has said where it acts.
_HA_PREFIX = "mcp.homeassistant."
_HA_ROOM = "area"
_HA_TARGETS = ("area", "name", "floor")

#: Home Assistant's state query. It takes an area too, but a QUESTION gets no
#: default: "is a light still on anywhere?" filled with the device's room was
#: answered for that room alone (one model, 4 of 5, 2026-12-30). Read without
#: an area it returns every room, which costs nothing, and the answer step
#: knows the room (``final_answer_room``).
_HA_QUERIES = frozenset({"mcp.homeassistant.GetLiveContext"})

#: The internal tools that take "the room to act in", and under which
#: parameter. Listed by name on purpose: other tools carry a ``room_name``
#: that is a QUESTION about a room or somebody else's room (presence,
#: announcements), and the requester's room is no default for those.
_INTERNAL_ROOM = {
    "internal.media_control": "room_name",
    "internal.play_in_room": "room_name",
    "internal.resolve_room_player": "room_name",
    "internal.device_controls": "room",
}

#: The internal tools for which a call without a room means EVERY room. Like
#: Home Assistant's tools they are offered ``whole_house``: filling the room
#: would otherwise take "all of them" away.
_INTERNAL_EVERYWHERE_WITHOUT_ROOM = frozenset({"internal.device_controls"})


def _room_parameter(tool: str, declared: dict | None) -> str | None:
    """The parameter of *tool* that takes the room to act in, if it has one."""
    declared = declared or {}
    if tool in _HA_QUERIES:
        return None
    if tool.startswith(_HA_PREFIX) and _HA_ROOM in declared:
        return _HA_ROOM
    room = _INTERNAL_ROOM.get(tool)
    return room if room in declared else None


def _takes_whole_house(tool: str) -> bool:
    """Whether *tool* without a room acts on, or shows, every room."""
    return tool.startswith(_HA_PREFIX) or tool in _INTERNAL_EVERYWHERE_WITHOUT_ROOM


def _targets(tool: str, room: str) -> tuple[str, ...]:
    """The parameters by which a call to *tool* says where it acts."""
    return _HA_TARGETS if tool.startswith(_HA_PREFIX) else (room,)


def _is_set(value: object) -> bool:
    return value is not None and value != "" and value != []


def _is_true(value: object) -> bool:
    """Whether the model asked for the whole house. The step schema does not
    type a tool's parameters, so the flag can arrive as text: only ``true``
    counts. Anything else -- ``"false"``, ``0``, a word -- leaves the room
    default in place, because the wrong reading of a doubtful value must be
    one room, never the house."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True


def offered_parameters(
    tool: str, declared: dict[str, str], room_note: str, whole_house_note: str,
) -> dict[str, str]:
    """*declared* as the model is offered it under the contract: the room
    parameter says what leaving it out means (*room_note*), and a tool for
    which no room means every room also takes ``whole_house``, which says
    when it applies (*whole_house_note*). A tool without a room parameter is returned as it
    is."""
    room = _room_parameter(tool, declared)
    if room is None:
        return declared
    offered: dict[str, str] = {}
    last_target = (
        [key for key in declared if key in _targets(tool, room)][-1]
        if _takes_whole_house(tool) else None
    )
    for key, description in declared.items():
        offered[key] = f"{description} ({room_note})" if key == room else description
        if key == last_target:
            offered[WHOLE_HOUSE] = f"boolean ({whole_house_note})"
    return offered


def with_room_default(
    tool: str, parameters: dict | None, declared: dict | None, room_name: str | None,
) -> dict:
    """*parameters* as they are executed: ``whole_house`` taken out, and the
    room parameter the model left open filled with *room_name* -- unless the
    call said where it acts or asked for the whole house.

    *declared* is the tool's own parameter list. Without a room (a chat from
    a browser) nothing is filled.
    """
    result = dict(parameters or {})
    room = _room_parameter(tool, declared)
    if room is None:
        return result
    whole_house = _is_true(result.pop(WHOLE_HOUSE, False)) if _takes_whole_house(tool) else False
    if room_name and not whole_house and not any(_is_set(result.get(key)) for key in _targets(tool, room)):
        result[room] = room_name
    return result


def room_acted_in(tool: str, executed: dict | None, declared: dict | None) -> str | None:
    """The room a call was aimed at, read from the parameters it is EXECUTED
    with: named by the model or filled by the default. None for a tool without
    a room parameter, for a call that named a device or a floor instead, and
    for the whole house."""
    room = _room_parameter(tool, declared)
    value = (executed or {}).get(room) if room else None
    return value.strip() if isinstance(value, str) and value.strip() else None


_FOLDED = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def same_room(one: str, other: str) -> bool:
    """Whether two room names mean the same room, however a model spelled
    them: case, surrounding blanks and written-out umlauts ("Kueche") are not
    a difference."""
    def folded(name: str) -> str:
        return name.strip().casefold().translate(_FOLDED)
    return folded(one) == folded(other)
