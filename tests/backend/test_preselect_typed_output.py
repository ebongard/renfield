"""The tool preselection is bound to a JSON schema on every call.

The occasion, observed live on 2026-10-28: to "scanne nach x-idra" the
preselection model answered in the shape of a tool CALL (`"query": "xidra"`
with a `"reason"`, without closing brackets) instead of with the list. The
answer was unparsable, the `except` branch returned `None`, and so ALL 33 tools
stood in the agent prompt -- the preselection was not imprecise, it had no
effect.

In the measurement run the same input hit 5/5 correct against the same endpoint
and the same model (90/95 overall). So the misfire was not in the prompt but in
the FREE FORM of the answer -- and that is by construction, not by chance.
"""
from __future__ import annotations

import ast
import inspect
import pathlib
import textwrap

import pytest

from services.agent_service import _build_preselect_schema

pytestmark = pytest.mark.unit


def test_the_schema_binds_a_root_array_so_the_prompt_stays_untouched():
    """🛑 A root array, not an object: the prompt already asks for an array and
    the parser expects one. An object would have forced a prompt change -- then
    flag-off and flag-on differ in TWO variables and the comparison on the
    harness is no longer a comparison."""
    s = _build_preselect_schema(["mcp.a.b", "internal.c"])
    assert s["type"] == "array", s
    assert s["items"]["type"] == "string"


def test_only_the_offered_names_are_allowed():
    """`enum` is the stronger half: an invented name cannot come into being at
    all, instead of falling away silently further down at the registry
    filter."""
    names = ["mcp.scanner.scan_document", "internal.knowledge_search"]
    s = _build_preselect_schema(names)
    assert s["items"]["enum"] == names


def test_maxItems_is_present_because_uniqueItems_is_NOT_enforced():
    """🛑 The finding that makes this binding viable in the first place --
    measured against the live endpoint (cuda.local:8081, qwen3.6):

    `uniqueItems` is accepted but NOT enforced. A model that is pushed towards
    a different shape then repeats the same VALID name until `num_predict` is
    used up -- and the answer comes back TRUNCATED. Unparsable as before, only
    for a new reason. Two out of three adversarial prompts did exactly that.

    With `maxItems` the grammar bounds the array and all three came back
    parsable and valid. Without that key the binding MOVES the failure instead
    of removing it.
    """
    s = _build_preselect_schema(["mcp.a.b"])
    assert "maxItems" in s, (
        "without maxItems the binding only moves the failure mode — "
        "see docstring, measured on the live endpoint")
    assert s["maxItems"] >= 5, (
        "the prompt asks for 3-5 tools and `_with_required_companions` "
        f"adds more — {s['maxItems']} leaves no headroom")


def test_an_empty_offer_does_not_produce_a_schema_that_matches_nothing():
    """Without tools the preselection is not called anyway (`<= 6` turns back
    before that). But building it must not raise -- otherwise an edge case
    decides whether the whole path is reachable."""
    s = _build_preselect_schema([])
    assert s["items"]["enum"] == []


def test_there_is_no_switch_for_the_binding():
    """The binding corrects existing behaviour, so it has no switch: where the
    switch was missing, Qwen 4 fenced the free answer in 30 of 50 turns
    (2027-01-01) and every one of them fell back to ALL tools."""
    from utils.config import Settings

    assert "agent_preselect_typed" not in Settings.model_fields


def test_the_binding_does_not_hang_on_a_condition():
    """🛑 Checked on the AST: `format` is set in `_choose_tools` outside any
    `if`. A condition around it is the switch coming back under another name.
    """
    from services import agent_service

    # 🛑 `dedent` is mandatory: `getsource` of a METHOD yields indented code,
    # and `ast.parse` raises `IndentationError` on it.
    source = textwrap.dedent(
        inspect.getsource(agent_service.AgentService._choose_tools))
    tree = ast.parse(source)

    def sets_format(node: ast.AST) -> bool:
        return any(
            isinstance(k, ast.Subscript) and isinstance(k.ctx, ast.Store)
            and ast.unparse(k) == "classification_kwargs['format']"
            for k in ast.walk(node)
        )

    assert sets_format(tree), "`format` is no longer set — test or code is drifting"
    conditional = [
        ast.unparse(n.test) for n in ast.walk(tree)
        if isinstance(n, ast.If | ast.IfExp) and sets_format(n)
    ]
    assert not conditional, f"the binding hangs on a condition: {conditional}"


def test_the_harness_measures_the_SAME_schema_as_production():
    """🛑 A harness that sends something other than production measures
    something else. `bin/measure-preselect.py` carries the schema as a literal
    so it runs without importing the backend -- and that is exactly why it can
    drift.

    What is compared are the keys that carry the guarantee: `type`, `maxItems`
    and the shape of `items`. The `enum` values themselves come from the prompt
    at runtime in the harness and cannot be equal here.
    """
    script = pathlib.Path(__file__).resolve().parents[2] / "bin" / "measure-preselect.py"
    tree = ast.parse(script.read_text(encoding="utf-8"))

    candidates = [
        d for d in ast.walk(tree)
        if isinstance(d, ast.Dict)
        and {ast.unparse(k).strip("'\"") for k in d.keys if isinstance(k, ast.Constant)}
        >= {"type", "maxItems", "items"}
    ]
    assert candidates, "the harness holds no schema with type/maxItems/items"

    production = _build_preselect_schema(["x"])
    for d in candidates:
        pairs = {
            k.value: v for k, v in zip(d.keys, d.values, strict=False)
            if isinstance(k, ast.Constant)
        }
        assert pairs["type"].value == production["type"]
        assert pairs["maxItems"].value == production["maxItems"], (
            f"maxItems drifts: harness {pairs['maxItems'].value} "
            f"versus production {production['maxItems']}")


class TestTheEnumMatchesTheOffer:
    """🛑 The offer and the permitted answer have to be the SAME set.

    `get_tool_names()` can carry names whose registry entry is `None`. Those
    drop out when the prompt lines are built and then do not stand in the
    prompt -- so building the `enum` from `tool_names` permitted a name the
    model never saw. And `filtered` below only checks `name in _tools`, not the
    VALUE: a `None` tool would get through. Found in the `/review` of my own
    diff, before the flag went on.
    """

    @pytest.mark.unit
    async def test_a_None_tool_is_in_neither_the_prompt_nor_the_enum(self):
        from unittest.mock import AsyncMock, MagicMock

        from services.agent_service import AgentService
        from services.agent_tools import AgentToolRegistry

        registry = MagicMock(spec=AgentToolRegistry)
        tools: dict = {}
        for i in range(8):
            w = MagicMock()
            w.description = f"Beschreibung {i}"
            tools[f"mcp.server.tool_{i}"] = w
        tools["mcp.server.kaputt"] = None          # exactly the case
        registry._tools = tools
        registry.get_tool_names.return_value = list(tools.keys())

        fake_role = MagicMock()
        fake_role.max_steps, fake_role.prompt_key = 5, "agent_prompt"
        fake_role.model = fake_role.ollama_url = None
        fake_role.name = "general"
        agent = AgentService(registry, role=fake_role)

        response = MagicMock()
        response.message.content = '["mcp.server.tool_0"]'
        client = AsyncMock()
        client.chat = AsyncMock(return_value=response)

        await agent._preselect_tools("Test", client, "qwen3.6")

        kwargs = client.chat.await_args.kwargs
        prompt = kwargs["messages"][0]["content"]
        enum = kwargs["format"]["items"]["enum"]

        # The call itself carries the schema of exactly the offered names. The
        # AST check above only sees an `if`; this sees every other way of
        # leaving the binding out (early return, ternary, a later `pop`).
        from services.agent_service import _build_preselect_schema
        assert kwargs["format"] == _build_preselect_schema(
            [f"mcp.server.tool_{i}" for i in range(8)])

        assert "mcp.server.kaputt" not in prompt, "the broken name stands in the prompt"
        assert "mcp.server.kaputt" not in enum, (
            "the enum permits a name the model never saw")
        # Negative control: the check is not trivially true -- the HEALTHY
        # names do stand in both.
        assert "mcp.server.tool_0" in enum and "mcp.server.tool_0" in prompt
