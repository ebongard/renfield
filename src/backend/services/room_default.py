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
- Home Assistant's tools get one more parameter, ``whole_house``, because a
  call without an area would otherwise be both "here" and "everywhere".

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
"""
from __future__ import annotations

#: The parameter Home Assistant's tools are offered with under the contract.
#: Never sent on: Home Assistant takes a call without an area as the house.
WHOLE_HOUSE = "whole_house"

#: Home Assistant's intent tools name their target by any of these; a call
#: that sets one of them has said where it acts.
_HA_PREFIX = "mcp.homeassistant."
_HA_ROOM = "area"
_HA_TARGETS = ("area", "name", "floor")

#: The internal tools whose ``room_name`` means "the room to act in". Listed
#: by name on purpose: other tools carry a ``room_name`` that is a QUESTION
#: about a room or somebody else's room (presence, announcements), and the
#: requester's room is no default for those.
_INTERNAL_ROOM = "room_name"
_INTERNAL_ROOM_TOOLS = frozenset({
    "internal.media_control",
    "internal.play_in_room",
    "internal.resolve_room_player",
})


def _room_parameter(tool: str, declared: dict | None) -> str | None:
    """The parameter of *tool* that takes the room to act in, if it has one."""
    declared = declared or {}
    if tool.startswith(_HA_PREFIX) and _HA_ROOM in declared:
        return _HA_ROOM
    if tool in _INTERNAL_ROOM_TOOLS and _INTERNAL_ROOM in declared:
        return _INTERNAL_ROOM
    return None


def _is_set(value: object) -> bool:
    return value is not None and value != "" and value != []


def offered_parameters(
    tool: str, declared: dict[str, str], room_note: str, whole_house_note: str,
) -> dict[str, str]:
    """*declared* as the model is offered it under the contract: the room
    parameter says what leaving it out means (*room_note*), and a Home
    Assistant tool also takes ``whole_house``, which says when it applies
    (*whole_house_note*). A tool without a room parameter is returned as it
    is."""
    room = _room_parameter(tool, declared)
    if room is None:
        return declared
    offered: dict[str, str] = {}
    last_target = [key for key in declared if key in _HA_TARGETS][-1] if room == _HA_ROOM else None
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
    whole_house = bool(result.pop(WHOLE_HOUSE, False)) if room == _HA_ROOM else False
    targets = _HA_TARGETS if room == _HA_ROOM else (room,)
    if room_name and not whole_house and not any(_is_set(result.get(key)) for key in targets):
        result[room] = room_name
    return result
