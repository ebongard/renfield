"""The router model, the semantic router and the model planner are switched
off, not removed: no production code may call them. Their removal waits for
the owner's approval; until then this file keeps them unreachable."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

import services.agent_router as agent_router_module

pytestmark = [pytest.mark.unit, pytest.mark.backend]

BACKEND = Path(agent_router_module.__file__).parents[1]
# The modules that hold the switched-off code may refer to it themselves.
_OWN = {"services/agent_router.py", "services/semantic_router.py", "services/orchestrator.py"}
_OLD_CALLS = {"classify", "classify_with_context", "set_semantic_router"}
_OLD_NAMES = {"SemanticRouter"}


def _production_files() -> list[Path]:
    return [
        p for p in BACKEND.rglob("*.py")
        if "tests" not in p.parts and "alembic" not in p.parts
        and p.relative_to(BACKEND).as_posix() not in _OWN
    ]


def _old_uses(tree: ast.AST) -> list[str]:
    uses = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            target = ast.unparse(node.func.value)
            if node.func.attr in _OLD_CALLS and "router" in target.lower():
                uses.append(f"{target}.{node.func.attr}()")
        if isinstance(node, ast.Name) and node.id in _OLD_NAMES:
            uses.append(node.id)
        if isinstance(node, ast.ImportFrom) and any(a.name in _OLD_NAMES for a in node.names):
            uses.append(f"import {node.module}")
    return uses


def test_the_scan_sees_the_files_at_all():
    assert len(_production_files()) > 100


def test_no_production_code_asks_the_old_router():
    found = {}
    for path in _production_files():
        uses = _old_uses(ast.parse(path.read_text(encoding="utf-8")))
        if uses:
            found[path.relative_to(BACKEND).as_posix()] = uses
    assert not found, f"switched-off router code is called again: {found}"


@pytest.mark.parametrize("source", [
    "await agent_router.classify(message, ollama)",
    "role = await router.classify_with_context(m, r)",
    "from services.semantic_router import SemanticRouter",
    "router.set_semantic_router(SemanticRouter())",
])
def test_negative_control_the_scan_finds_a_call(source):
    assert _old_uses(ast.parse(source))
