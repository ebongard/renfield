"""A spoken turn runs through the same agent loop as a typed one.

Until stage 6 of the architecture review a satellite turn went another way:
one intent classification, one `ActionExecutor` call, one plain chat answer.
That way reached no reminder, no shutter position and no call list, and it
confirmed actions it never ran (8 of 55 spoken catalog turns against 50 of
55 over the loop, 2026-12-27, `docs/design/agent-optimization-loop.md`).

`run_voice_turn_on_loop` is the one seam: the area question, the role's
tool registry, the loop, the output gate. It returns None when the loop is
not available (`AGENT_ENABLED=false`, no router) -- the caller then keeps
the classic path.

Identity is NOT decided here. The caller passes the permissions and the user
id it resolved for the voice (a recognised speaker's account, else the device
account); the loop runs with exactly those, like `ActionExecutor` did.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger

from utils.config import settings
from utils.log_safety import error_text_without_content

_REFUSAL = {
    "de": (
        "Das darf ich nur für eine erkannte Stimme tun. "
        "Sag es mir bitte noch einmal, wenn ich dich erkannt habe."
    ),
    "en": (
        "I can only do that for a recognised voice. "
        "Please ask again once I know who you are."
    ),
}


_FAILED = {
    "de": "Entschuldigung, das hat gerade nicht geklappt. Bitte versuch es noch einmal.",
    "en": "Sorry, that did not work just now. Please try again.",
}


_DONE_UNWORDED = {
    "de": "Das ist erledigt, ich kann dir das Ergebnis aber gerade nicht nennen.",
    "en": "That is done, but I cannot tell you the result just now.",
}


def spoken_done_unworded(lang: str) -> str:
    """What a voice hears when a tool worked and the answer is missing: not
    "try again" -- repeating a call or an announcement runs it twice."""
    return _DONE_UNWORDED["de" if lang == "de" else "en"]


def spoken_failure(lang: str) -> str:
    """What a voice hears when the turn broke or produced no answer: a
    sentence, never silence and never the exception's text."""
    return _FAILED["de" if lang == "de" else "en"]


def spoken_refusal(lang: str) -> str:
    """What a voice hears when the permission gate declined its request --
    never the gate's technical message."""
    return _REFUSAL["de" if lang == "de" else "en"]


@dataclass(frozen=True)
class VoiceTurn:
    """What the loop made of one spoken turn."""

    answer: str
    intent: dict
    #: None when no tool ran; else the turn's outcome in the shape the
    #: history metadata and the kiosk pulse read.
    action_result: dict | None
    #: (tool, result data) of every tool that succeeded, for the kiosk pulse.
    tool_results: list
    #: The gate refused and nothing else succeeded: the answer IS the refusal.
    refused: bool
    #: The tools the turn called, for the next turn's pre-selection.
    tools_used: tuple[str, ...] = ()
    #: The rooms the turn's calls were aimed at, for the next turn's prompt.
    rooms_acted: tuple[str, ...] = ()


class _RefusalNotingExecutor:
    """Passes every call through and remembers a permission refusal.

    The agent step carries success and text, not the gate's verdict; the
    spoken path must know it, because a refused question is answered with the
    refusal and not with whatever the model says instead.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.refused = False

    async def execute(self, *args: Any, **kwargs: Any) -> dict:
        result = await self._inner.execute(*args, **kwargs)
        if isinstance(result, dict) and result.get("permission_denied"):
            self.refused = True
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def run_voice_turn_on_loop(
    *,
    app: Any,
    text: str,
    lang: str,
    ollama: Any,
    conversation_history: list[dict] | None,
    room_context: dict | None,
    time_context: str,
    user_permissions: list[str] | None,
    user_id: int | None,
    prompt_user_id: int | None,
    session_id: str | None,
    learn_from_turn: bool,
    on_first_action: Callable[[], Awaitable[None]] | None = None,
) -> VoiceTurn | None:
    """Run one spoken turn through the agent loop, or None if there is none.

    ``prompt_user_id``: the person the handler vouches for (recognised above
    the identity floor), or None. Only that person's corrections, tool
    warnings and skills may enter the prompt; ``user_id`` runs the tools.

    ``learn_from_turn``: whether the loop may store and learn from this turn
    (trajectory, skills). The caller says False unless a person was
    recognised -- never for the device account.

    A failure BEFORE the loop started also returns None: nothing ran, the
    classic path may still answer. Once the loop runs, a failure is answered
    with a spoken sentence -- falling back then could run an action twice.
    """
    agent_router = getattr(app.state, "agent_router", None)
    if not settings.agent_enabled or agent_router is None:
        return None

    from api.websocket.chat_handler import (
        _build_agent_action_result,
        _failed_agent_actions,
        _note_agent_step,
    )
    from services.action_executor import ActionExecutor
    from services.agent_service import AgentService, tools_a_stored_correction_names
    from services.agent_tools import AgentToolRegistry
    from services.conversation_thread import tools_used
    from services.intent_feedback_service import similar_tool_corrections
    from services.output_gate import apply_check_output_gate
    from utils.hooks import run_hooks

    try:
        resolved = None
        try:
            from services.reference_resolver import _compiled, resolve_references
            if _compiled:
                resolved = resolve_references(text)
        except Exception as e:
            logger.debug(f"Entity resolution skipped: {error_text_without_content(e)}")

        # Corrections are personal: only those of the person the handler
        # vouches for, like everything else personal in the prompt.
        stored_corrections = await similar_tool_corrections(text, prompt_user_id)
        role, chosen_areas = await agent_router.role_for_turn(
            text, resolved, lang=lang, role_hint=None,
            conversation_history=conversation_history or None, known_context="",
            session_id=session_id,
        )

        mcp_manager = getattr(app.state, "mcp_manager", None)
        registry = await AgentToolRegistry.create(
            mcp_manager=mcp_manager,
            server_filter=role.mcp_servers,
            federation=role.federation,
            internal_filter=role.internal_tools,
        )
        await run_hooks("filter_agent_tools", registry=registry, role=role, message=text)

        agent = AgentService(registry, role=role, chosen_areas=chosen_areas)
        agent.set_prompt_asker(prompt_user_id)
        agent.knows_corrections(
            stored_corrections,
            await tools_a_stored_correction_names(
                stored_corrections, role, agent_router.get_role("general"), mcp_manager, text,
            ) if role.route_layer == "area" else None,
        )
        agent.answer_is_spoken()
        executor = _RefusalNotingExecutor(
            ActionExecutor(mcp_manager=mcp_manager, session_id=session_id)
        )

    except Exception as e:
        logger.error(
            f"❌ Voice turn could not start on the loop, classic path instead: "
            f"{type(e).__name__}: {error_text_without_content(e)}"
        )
        return None

    answer = ""
    outcomes: list = []
    aborted_tools: set = set()
    tool_results: list = []
    announced = False
    broke = False
    # A satellite turn IS voice: the tool-verification hook reads this marker
    # to judge a call a voice asked for. Reset on every exit.
    from utils.voice_context import voice_originated
    voice_token = voice_originated.set(True)
    try:
        async for step in agent.run(
            message=text,
            ollama=ollama,
            lang=lang,
            executor=executor,
            conversation_history=conversation_history or None,
            room_context=room_context,
            time_context=time_context,
            user_permissions=user_permissions,
            user_id=user_id,
            session_id=session_id,
            learn_from_turn=learn_from_turn,
        ):
            if step.step_type == "tool_call" and not announced:
                announced = True
                if on_first_action is not None:
                    await on_first_action()
            if step.step_type == "final_answer":
                answer = step.content or ""
            _note_agent_step(step, outcomes, aborted_tools, tool_results)
    except Exception as e:
        broke = True
        logger.error(
            f"❌ Voice turn broke inside the loop: {type(e).__name__}: {error_text_without_content(e)}"
        )
    finally:
        voice_originated.reset(voice_token)

    shown_role = agent.chosen_area or role.name
    failed = _failed_agent_actions(outcomes, aborted_tools)
    action_result = (
        _build_agent_action_result(tool_results, failed)
        if tool_results or failed else None
    )
    # A refusal stands alone only if NO tool worked. Read from the outcomes,
    # not from `tool_results`: that list keeps only results that carry data,
    # and an action that succeeded without data is still an action.
    worked = any(success for _tool, success in outcomes)
    refused = executor.refused and not worked
    if refused:
        answer = spoken_refusal(lang)
        action_result = {"success": False, "permission_denied": True, "message": answer}
    elif (broke or not answer) and worked:
        # The action ran: its result stays as it is, and the voice is not
        # told to try again.
        answer = spoken_done_unworded(lang)
    elif broke or not answer:
        answer = spoken_failure(lang)
        if broke:
            action_result = {"success": False, "message": answer}
    else:
        answer = await apply_check_output_gate(
            answer, role_name=role.name, user_id=user_id, lang=lang,
        )
    logger.info(f"🤖 Voice turn on the loop [{shown_role}]: {len(outcomes)} tool results")
    return VoiceTurn(
        answer=answer,
        intent={"intent": f"agent.{shown_role}", "confidence": 1.0, "parameters": {}},
        action_result=action_result,
        tool_results=tool_results,
        refused=refused,
        tools_used=tuple(tools_used(outcomes)),
        rooms_acted=tuple(agent.rooms_acted),
    )
