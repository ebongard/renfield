"""The conversation thread as later turns see it.

A stored assistant turn has two parts: the ANSWER the user read, and the DATA
its tools returned (``message_metadata["action_summary"]``, built by
``chat_handler._build_action_summary``). Until 2026-12 both travelled as one
string: the data block was written in FRONT of the answer
(``[Aktionsergebnis — …]\\n\\n<answer>``) into the history entry's content, and
every consumer of the history got it:

- the router saw the last three messages cut to 200 characters -- of an
  assistant turn that was the marker and raw data, not the answer;
- the tool-less ``conversation`` role (a different model, no tools) read the
  blocks as its OWN earlier replies and imitated them: it wrote the marker
  into answers and invented actions it never ran (conversation bench,
  2026-12-22: "Ich habe das Licht im Esszimmer ausgeschaltet", no call).

Now the content is the answer only, and the data stays in the metadata. The
two readers that resolve references render it (``with_tool_data``), in the
exact shape they always saw: the agent prompt and the intent extraction
(``ollama_service.extract_intent``, the satellite's ranked path). The router
gets the answer plus which role and tools handled the turn (``turn_header``);
a plain chat answer (``chat_stream``) gets the answer only. The privacy gate
of the history load (#1568) removes ``action_summary`` AND ``tools_used`` from
the metadata of a turn the caller did not ask, and with them the data and the
tool names.
"""
from __future__ import annotations

ACTION_SUMMARY_KEY = "action_summary"
TOOLS_USED_KEY = "tools_used"
#: The rooms a turn's tool calls were aimed at, as executed (after the room
#: default, services/room_default.py). Names only; kept from another asker
#: like the tool names.
ROOMS_ACTED_KEY = "rooms_acted"

# The block head the agent prompt has always carried. Kept byte for byte: the
# agent's history compression (`agent_service._compress_history_message`) and
# its prompt rules read this shape.
ACTION_BLOCK_HEAD = "[Aktionsergebnis — Verwende diese Daten für Folgeanfragen (IDs, Titel, etc.):\n"


def _metadata(entry: dict) -> dict:
    metadata = entry.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def answer_of(entry: dict) -> str:
    """What the user read. A legacy entry that still carries the data block in
    front of the answer (a socket opened before the change) is cut back to
    the answer."""
    content = entry.get("content") or ""
    if content.startswith(ACTION_BLOCK_HEAD):
        end = content.find("]\n\n")
        if end > 0:
            return content[end + 3:]
    return content


def tool_data_of(entry: dict) -> str | None:
    """The tool data of an assistant turn, if it may be shown to the caller
    (the history load already removed it otherwise)."""
    if entry.get("role") != "assistant":
        return None
    summary = _metadata(entry).get(ACTION_SUMMARY_KEY)
    return summary if isinstance(summary, str) and summary else None


def with_tool_data(entry: dict) -> str:
    """The entry as the agent prompt and the intent extraction show it: the data block, then the
    answer -- the shape the agent prompt carried before the split."""
    answer = answer_of(entry)
    summary = tool_data_of(entry)
    if not summary:
        return answer
    return f"{ACTION_BLOCK_HEAD}{summary}]\n\n{answer}"


def tools_used(outcomes: list[tuple[str, bool]]) -> list[str]:
    """The tools a turn called, in first-call order, without repeats."""
    seen: list[str] = []
    for tool, _success in outcomes:
        if tool and tool not in seen:
            seen.append(tool)
    return seen


def turn_header(entry: dict) -> str:
    """For the router: which role answered a turn and which tools it called,
    e.g. ``documents; paperless.search_documents, paperless.get_document``.
    Empty for a user turn or a turn without either."""
    if entry.get("role") != "assistant":
        return ""
    metadata = _metadata(entry)
    parts = []
    role = metadata.get("agent_role")
    if role:
        parts.append(str(role))
    tools = [t.removeprefix("mcp.") for t in metadata.get(TOOLS_USED_KEY) or [] if isinstance(t, str)]
    if tools:
        parts.append(", ".join(tools[:4]))
    return "; ".join(parts)


def last_exchange(history: list[dict] | None) -> tuple[str, dict] | None:
    """The previous user message and the assistant entry that answered it --
    what a follow-up ("Doch nur halb", "Was hat sie geschrieben?") refers to.
    None when the history holds no answered exchange."""
    if not history:
        return None
    # The current message may or may not already stand at the end (callers
    # differ); the last answered exchange is the reference either way.
    for i in range(len(history) - 1, 0, -1):
        entry, before = history[i], history[i - 1]
        if entry.get("role") == "assistant" and before.get("role") == "user":
            return (before.get("content") or ""), entry
    return None


def role_of(entry: dict) -> str | None:
    """The role or area an assistant turn ran in, as the turn itself recorded
    it: ``agent_role`` on the chat path, the ``agent.<name>`` intent on the
    satellite path, which stores no ``agent_role``. None for a turn that
    recorded neither (a shortcut path, an old row)."""
    metadata = _metadata(entry)
    role = metadata.get("agent_role")
    if isinstance(role, str) and role:
        return role
    intent = metadata.get("intent")
    if isinstance(intent, str) and intent.startswith("agent."):
        return intent.removeprefix("agent.") or None
    return None


def tools_of(entry: dict) -> list[str]:
    """The full names of the tools an assistant turn called (as offered to
    the agent, e.g. ``mcp.homeassistant.HassTurnOff``)."""
    return [t for t in _metadata(entry).get(TOOLS_USED_KEY) or [] if isinstance(t, str)]


def rooms_of(entry: dict) -> list[str]:
    """The rooms an assistant turn's calls were aimed at; empty for a turn
    that named none, an old row, or a turn the caller did not ask."""
    return [r for r in _metadata(entry).get(ROOMS_ACTED_KEY) or [] if isinstance(r, str) and r]
