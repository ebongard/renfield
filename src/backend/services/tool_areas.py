"""The areas of the tool registry, for the two-stage pre-selection (D5).

The pre-selection of a role without a tool scope (`general`) chose from EVERY
tool, 114 in the household. Measured 2026-12-23: choosing from that flat list
left decisions near a tie (0.08 nats at the deciding token), so close that
prompt caching and concurrent requests on the model server tipped them
between runs; reshaping the list (grouping, shorter descriptions) only moved
the near ties from one turn to the next. Choosing an AREA first is a decision
the model makes with a wide margin (2 to 4 nats on the same turns); the tool
pre-selection then runs over that area's tools, the way it already works for
the scoped roles.

The areas ARE the scoped roles of `agent_roles.yaml` (`mcp_servers` or
`internal_tools` set and non-empty). With an area chosen, the tools on offer
are that area's tools plus the tools no area lists (memories, contacts,
files, parcel tracking). Choosing none of the areas leaves only those
cross-cutting tools on offer.

Since stage 5 the chat path asks the area question itself, before it builds
the agent (`AgentRouter.role_for_turn`): a turn with exactly one area runs
that area's ROLE, with the role's own tool scope and without the
cross-cutting tools, exactly as a routed turn always did. The mapping below
serves the turns that stay unscoped (two areas, none, or a caller without a
role).

Measured 2026-12-23 (D5b): also offering every internal tool that two or more
areas list put about ten foreign tools (media, presence, render widgets)
into every area's choice, and a follow-up turn whose previous turn had used
`internal.render_list` picked it instead of the Paperless search.

Set by the AgentRouter whenever its role set changes; one router per process.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# What each area shows: the role's `area` summary, written for this choice;
# without one, its full description. Measured 2026-12-23 on the nine `general`
# turns of the catalog: the description cut to 160 characters showed only the
# scanner part of `documents` (a manual how-to went to `research`, the
# tenant's own statement tied with `keiner` at 0.04 nats); the full
# descriptions decided better; the summaries put all nine right, the closest
# at about 1 nat.


@dataclass(frozen=True)
class Area:
    name: str
    description: dict[str, str]
    servers: frozenset[str]
    internal: frozenset[str]
    prompt_key: str = "agent_prompt"
    max_steps: int = 8

    def lists(self, tool_name: str) -> bool:
        if tool_name in self.internal:
            return True
        parts = tool_name.split(".")
        return len(parts) >= 3 and parts[0] == "mcp" and parts[1] in self.servers


_AREAS: list[Area] = []


def _text(value: Any) -> dict[str, str]:
    if isinstance(value, str):
        value = {"de": value, "en": value}
    return {k: " ".join(str(v).split()) for k, v in (value or {}).items() if v}


def set_tool_areas(roles: Mapping[str, Any]) -> None:
    """Rebuild the areas from the router's roles (AgentRole objects)."""
    areas = []
    for name, role in roles.items():
        servers = getattr(role, "mcp_servers", None)
        internal = getattr(role, "internal_tools", None)
        if servers is None and internal is None:
            continue  # unscoped: every tool, not an area
        if not servers and not internal:
            continue  # no tools (conversation)
        shown = _text(getattr(role, "area", None)) or _text(getattr(role, "description", None))
        areas.append(Area(
            name, shown, frozenset(servers or ()), frozenset(internal or ()),
            getattr(role, "prompt_key", None) or "agent_prompt",
            getattr(role, "max_steps", None) or 8,
        ))
    _AREAS[:] = areas


def areas() -> list[Area]:
    return list(_AREAS)


def cross_cutting(tool_names: Iterable[str]) -> set[str]:
    """The tools offered whatever area is chosen: those no area lists."""
    return {n for n in tool_names if not any(a.lists(n) for a in _AREAS)}


def internal_tools_without_a_role(tool_names: Iterable[str]) -> list[str]:
    """The `internal.*` tools no role lists, sorted.

    A new internal tool is two steps: its definition, and its name in a
    role's `internal_tools` (agent_roles.yaml, served from a ConfigMap).
    Skip the second and the tool lands here: reachable only on a turn that
    chose no single area. The start-up line and a test over the shipped
    config make that visible instead of silent.
    """
    return sorted(n for n in cross_cutting(tool_names) if n.startswith("internal."))


def tools_of(area_names: Iterable[str], tool_names: Iterable[str]) -> list[str]:
    """*tool_names* (order kept) that the named areas list, plus the
    cross-cutting ones."""
    names = list(tool_names)
    wanted = set(area_names)
    chosen = [a for a in _AREAS if a.name in wanted]
    keep = cross_cutting(names)
    return [n for n in names if n in keep or any(a.lists(n) for a in chosen)]
