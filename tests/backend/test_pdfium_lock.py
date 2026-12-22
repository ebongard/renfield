"""pdfium is not thread-safe: every function that opens a PDF takes the one lock."""
from __future__ import annotations

import ast
import threading
from pathlib import Path

import pytest

from utils.pdfium_lock import PDFIUM_LOCK, one_pdfium_call_at_a_time

pytestmark = [pytest.mark.backend, pytest.mark.unit]

BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
DECORATOR = "one_pdfium_call_at_a_time"


def _functions_opening_a_pdf(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            isinstance(n, ast.Attribute) and n.attr == "PdfDocument" for n in ast.walk(node)
        ):
            yield node


def _is_locked(node) -> bool:
    return any(isinstance(d, ast.Name) and d.id == DECORATOR for d in node.decorator_list)


def test_every_function_that_opens_a_pdf_takes_the_lock():
    found, unlocked = 0, []
    for folder in ("api", "services", "utils", "ha_glue", "workers"):
        for path in (BACKEND / folder).rglob("*.py"):
            for node in _functions_opening_a_pdf(ast.parse(path.read_text(encoding="utf-8"))):
                found += 1
                if not _is_locked(node):
                    unlocked.append(f"{path.relative_to(BACKEND)}:{node.name}")
    assert found >= 8  # the walk sees the known readers
    assert unlocked == []


def test_the_walk_notices_an_unlocked_reader():
    node = next(_functions_opening_a_pdf(ast.parse("def f(p):\n    return pdfium.PdfDocument(p)\n")))
    assert not _is_locked(node)


def test_the_lock_is_the_one_docling_takes():
    locks = pytest.importorskip("docling.utils.locks")
    assert PDFIUM_LOCK is locks.pypdfium2_lock


def test_a_second_call_waits_and_an_error_frees_the_lock():
    entered, release, second = threading.Event(), threading.Event(), threading.Event()

    @one_pdfium_call_at_a_time
    def first():
        entered.set()
        release.wait(5)
        raise ValueError("bad file")

    def run_first():
        with pytest.raises(ValueError):
            first()

    a = threading.Thread(target=run_first)
    b = threading.Thread(target=one_pdfium_call_at_a_time(second.set))
    a.start()
    assert entered.wait(5)
    b.start()
    assert not second.wait(0.2)
    release.set()
    assert second.wait(5)
    a.join(5)
    b.join(5)
