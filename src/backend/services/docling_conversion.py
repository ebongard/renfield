"""A hard upper bound on one Docling conversion (#1828).

🛑 Docling has no timeout of its own, and a conversion used to run in a thread
of the default executor with an unbounded ``await``: one pathological PDF held
the document worker -- a single consumer -- for good, while its heartbeat
stayed green. Every conversion now ends within ``rag_conversion_timeout_s``.

Two ways to run it, chosen by ``rag_conversion_subprocess_enabled``:

* **Thread (default).** ``asyncio.wait_for`` around the executor call. On a
  timeout the caller gets ``ConversionTimeout`` and moves on, but the THREAD
  KEEPS RUNNING until Docling returns: Python cannot kill a thread. It keeps
  its CPU and memory, and the next document's conversion runs next to it --
  in the single-consumer worker that is two conversions at once for as long
  as the orphan lives (peak memory of both, slower pages for the next one).
* **Subprocess.** One spawned child process per ``DocumentProcessor`` holds the
  two Docling converters (models loaded once, in its initializer) and returns
  the ``DoclingDocument`` by pickle. On a timeout the child is KILLED and the
  next conversion starts a fresh one. Measured on 2026-12-20 in the shipped
  image at the worker pod's limits (2 CPUs, 10 GiB): spawn + import + model
  load 5.4 s once, 7.7 s again after a kill; 0.01 s IPC per call; a 10-page
  document pickles to 58 kB in 2 ms; the child's RSS equals what the converters
  cost in-process (~1.2-2.3 GB), plus ~0.6 GB for the second interpreter. A
  child killed by the OOM killer fails ONE document (``None``) instead of the
  whole worker.

``ConversionResult`` itself does not pickle (its input backend holds a
``docling_parse`` handle), so both ways hand back the ``DoclingDocument``.
"""
from __future__ import annotations

import asyncio
import multiprocessing
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any

from loguru import logger

STANDARD = "standard"
FULL_PAGE_OCR = "full_page_ocr"


class ConversionTimeout(Exception):
    """A conversion ran past ``rag_conversion_timeout_s``."""

    def __init__(self, timeout_s: float):
        super().__init__(f"conversion exceeded {timeout_s:.0f}s")
        self.timeout_s = timeout_s


# --- the child process -----------------------------------------------------------

_child_processor: Any = None


def _child_init() -> None:
    """Runs once in a fresh child: the app's log sink (no variable values in a
    traceback), then the two converters. The models load on the first convert
    and stay for the child's life."""
    from utils.config import settings
    from utils.log_safety import install_log_sink

    install_log_sink(settings.log_level)
    from services.document_processor import DocumentProcessor

    global _child_processor
    _child_processor = DocumentProcessor()
    _child_processor._build_converters()


def _child_convert(kind: str, file_path: str) -> Any:
    """One conversion in the child; the ``DoclingDocument`` or None."""
    convert = (
        _child_processor._convert_document_ocr
        if kind == FULL_PAGE_OCR
        else _child_processor._convert_document
    )
    result = convert(file_path)
    return None if result is None else result.document


# --- the parent side ---------------------------------------------------------------


class ConversionProcess:
    """One child process, started on first use, killed on a timeout.

    ``max_workers=1``: conversions of one processor run one after the other,
    as they do in the worker anyway. ``initializer`` and ``target`` are
    parameters so a test can run a stub child instead of Docling."""

    def __init__(
        self,
        initializer: Callable[[], None] = _child_init,
        target: Callable[[str, str], Any] = _child_convert,
    ):
        self._initializer = initializer
        self._target = target
        self._pool: ProcessPoolExecutor | None = None

    async def convert(self, kind: str, file_path: str, timeout_s: float) -> Any:
        """The ``DoclingDocument``, None when the conversion failed or the
        child died; ``ConversionTimeout`` after the child was killed."""
        if self._pool is None:
            # spawn, never fork: the parent runs an event loop and torch threads.
            self._pool = ProcessPoolExecutor(
                max_workers=1,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=self._initializer,
            )
        future = self._pool.submit(self._target, kind, file_path)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout_s)
        except TimeoutError:
            self.kill()
            raise ConversionTimeout(timeout_s) from None
        except BrokenProcessPool:
            # The child died mid-conversion (OOM kill, segfault in a native lib).
            logger.error("Docling conversion process died; the next conversion starts a new one")
            self.kill()
            return None

    def kill(self) -> None:
        """Kill the child (a running conversion with it) and forget the pool."""
        pool, self._pool = self._pool, None
        if pool is None:
            return
        # No public API for the processes of a pool; killing them is the point.
        for process in list((getattr(pool, "_processes", None) or {}).values()):
            try:
                process.kill()
            except Exception:
                pass
        pool.shutdown(wait=False, cancel_futures=True)


async def run_in_thread(convert: Callable[[str], Any], file_path: str, timeout_s: float) -> Any:
    """The thread way: bounded wait, no kill (module docstring). Returns the
    ``DoclingDocument`` or None."""
    loop = asyncio.get_running_loop()
    try:
        result = await asyncio.wait_for(loop.run_in_executor(None, convert, file_path), timeout_s)
    except TimeoutError:
        logger.error(
            f"Docling conversion exceeded {timeout_s:.0f}s; its thread cannot be killed and "
            f"keeps running until Docling returns (set RAG_CONVERSION_SUBPROCESS_ENABLED "
            f"to kill it instead)"
        )
        raise ConversionTimeout(timeout_s) from None
    return None if result is None else result.document
