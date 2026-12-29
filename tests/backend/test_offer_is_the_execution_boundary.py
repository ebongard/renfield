"""What a turn offers is what its steps may run.

The pre-selection narrows the prompt and the step schema to a few tools. The
step itself used to resolve the model's tool name against the whole registry:
a name outside the offer ran if the registry knew it. With one role per
subject that leak was bounded by the role's scope; a turn that starts from the
unscoped role has the whole registry behind it. So the offer is the boundary
at execution too, on the single path and on the parallel one.
"""
import ast
from pathlib import Path

import pytest

from services.agent_service import AgentService, _split_parallel_actions
from services.agent_tools import AgentToolRegistry, ToolDefinition

pytestmark = [pytest.mark.unit, pytest.mark.backend]

REGISTERED = [
    "internal.knowledge_search",
    "mcp.paperless.search_documents",
    "mcp.email.send",
    "mcp.homeassistant.turn_on",
]


def _service(offer) -> AgentService:
    svc = AgentService.__new__(AgentService)
    registry = AgentToolRegistry.__new__(AgentToolRegistry)
    registry._tools = {n: ToolDefinition(name=n, description=f"does {n}") for n in REGISTERED}
    svc.tool_registry = registry
    svc._preselected_tools = (
        None if offer is None else {n: registry._tools[n] for n in offer}
    )
    return svc


def test_an_offered_tool_resolves_by_full_and_by_short_name():
    svc = _service(["internal.knowledge_search", "mcp.paperless.search_documents"])
    assert svc._resolve_offered("internal.knowledge_search") == "internal.knowledge_search"
    assert svc._resolve_offered("search_documents") == "mcp.paperless.search_documents"


def test_a_registered_tool_outside_the_offer_does_not_resolve():
    svc = _service(["internal.knowledge_search"])
    assert svc._resolve_offered("mcp.email.send") is None
    assert svc._resolve_offered("send") is None
    assert svc._resolve_offered("turn_on") is None


def test_an_empty_offer_resolves_nothing():
    """`{}` is "this turn needs no tool" -- not "no pre-selection"."""
    svc = _service([])
    for name in REGISTERED:
        assert svc._resolve_offered(name) is None


def test_no_pre_selection_offers_the_whole_registry():
    svc = _service(None)
    for name in REGISTERED:
        assert svc._resolve_offered(name) == name
    assert svc._resolve_offered("no.such.tool") is None


def test_the_parallel_path_reports_an_entry_outside_the_offer_as_not_callable():
    svc = _service(["internal.knowledge_search"])
    calls, unknown, final = _split_parallel_actions(
        [
            {"action": "internal.knowledge_search", "parameters": {"query": "x"}},
            {"action": "mcp.email.send", "parameters": {"to": "a@example.org"}},
        ],
        svc._resolve_offered,
    )
    assert [c["action"] for c in calls] == ["internal.knowledge_search"]
    assert unknown == ["mcp.email.send"]
    assert final is None


def test_no_step_resolves_a_name_past_the_offer():
    """Every resolve of a model-emitted name goes through `_resolve_offered`.

    Checked on the syntax tree, not on the text: a comment naming the registry
    method must not count, a new call site must.
    """
    source = Path(__import__("services.agent_service").agent_service.__file__).read_text()
    tree = ast.parse(source)
    outside: list[int] = []

    def walk(node, inside):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inside = node.name == "_resolve_offered"
        if isinstance(node, ast.Attribute) and node.attr == "resolve_tool_name" and not inside:
            outside.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            walk(child, inside)

    walk(tree, False)
    assert outside == [], f"registry resolve past the offer at lines {outside}"
