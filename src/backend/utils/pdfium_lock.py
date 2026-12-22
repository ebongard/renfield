"""One pdfium call at a time, process-wide.

🛑 pdfium is not thread-safe: two calls in two threads can take the whole
process down, also on different files. Every function that opens a PDF with
``pypdfium2`` therefore carries ``@one_pdfium_call_at_a_time``. The lock is
docling's own, so its conversions wait for ours and ours for its.

The lock is not reentrant: a decorated function must not call another one.
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from functools import wraps
from typing import ParamSpec, TypeVar

try:
    from docling.utils.locks import pypdfium2_lock as PDFIUM_LOCK
except ImportError:  # an environment without docling has nobody to share it with
    PDFIUM_LOCK = threading.Lock()


P = ParamSpec("P")
R = TypeVar("R")


def one_pdfium_call_at_a_time(func: Callable[P, R]) -> Callable[P, R]:
    """Hold the lock for the whole (blocking) function: page and bitmap handles
    are freed when its locals go, which is a pdfium call as well."""

    @wraps(func)
    def locked(*args: P.args, **kwargs: P.kwargs) -> R:
        with PDFIUM_LOCK:
            return func(*args, **kwargs)

    return locked
