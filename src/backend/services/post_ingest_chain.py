"""The post-ingest chain: bounded, traced, drained on shutdown (#1827).

After a document reaches ``completed``, ``RAGService`` fires the
``post_document_ingest`` hooks (KG -> Schicht A facts/title/date -> Paperless
filing -> Simba review). They take minutes and share the LLM slots, so they run
in the background. Until #1827 that was a bare ``asyncio.create_task``:
unbounded (a backlog ran N chains against the LLM at once), without a trace in
the database, and cut off by every rollout -- the document stayed ``completed``
without facts, title or date, and nothing noticed.

Now:

* at most ``settings.post_ingest_max_concurrent`` chains run at once per process
  (a semaphore; the others wait in line);
* a chain that finishes sets ``documents.post_ingest_completed_at``. The UPDATE
  is conditioned on ``processed_at`` still being the value of the run the chain
  belongs to, so a chain of an older run never marks a newer run done;
* ``drain()`` lets the worker await in-flight chains on SIGTERM;
* a completed document whose marker is still NULL is re-run by the worker's
  catch-up sweep (``workers.document_processor_worker._post_ingest_catchup``).

"Finished" means the hooks ran to the end, not that each one succeeded:
``run_hooks`` isolates and logs a failing hook, and the hooks own their failure
modes (the Paperless leg has its own reconciler). Re-running a whole chain
because one hook failed would repeat every other hook's LLM work.

The exception: a document moved here from a paired instance. The other side
deletes its copy once this one is complete, so a hook that could not build its
part says so (``note_incomplete``), the marker stays NULL and the sweep runs the
chain again, up to ``MAX_INCOMPLETE_RUNS`` times.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from loguru import logger
from sqlalchemy import text

from models.database import PEER_TRANSFER_SOURCE
from utils.config import settings
from utils.log_safety import error_text_without_content

_EVENT = "post_document_ingest"

#: Strong references to the running chains (asyncio keeps only weak ones),
#: keyed by task; the value is the document id.
_tasks: dict[asyncio.Task, int] = {}

MAX_INCOMPLETE_RUNS = 5

_incomplete: ContextVar[set[str] | None] = ContextVar("post_ingest_incomplete", default=None)


def note_incomplete(part: str) -> None:
    """Called by a hook that could not build all of its part. No-op outside a chain."""
    parts = _incomplete.get()
    if parts is not None:
        parts.add(part)


_semaphore: asyncio.Semaphore | None = None
_semaphore_loop: asyncio.AbstractEventLoop | None = None


def _get_semaphore() -> asyncio.Semaphore:
    """One semaphore per event loop (tests run several loops in one process)."""
    global _semaphore, _semaphore_loop
    loop = asyncio.get_running_loop()
    if _semaphore is None or _semaphore_loop is not loop:
        _semaphore = asyncio.Semaphore(settings.post_ingest_max_concurrent)
        _semaphore_loop = loop
    return _semaphore


def in_flight_document_ids() -> set[int]:
    """Documents whose chain is queued or running in this process."""
    return {doc_id for task, doc_id in _tasks.items() if not task.done()}


async def mark_done(document_id: int, processed_at: datetime | None, *, incomplete: bool = False) -> bool:
    """Record that the chain of the run stamped ``processed_at`` finished.

    Own session: the chain outlives the ingest session. Returns False when the
    row is gone or a newer run has replaced this one.
    """
    from services.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            text(
                "UPDATE documents SET "
                "post_ingest_failures = CASE WHEN :incomplete THEN COALESCE(post_ingest_failures, 0) + 1 END, "
                "post_ingest_completed_at = CASE WHEN :incomplete AND source = :moved "
                "AND COALESCE(post_ingest_failures, 0) + 1 < :max THEN NULL ELSE CAST(:now AS timestamp) END "
                "WHERE id = :id AND processed_at IS NOT DISTINCT FROM :processed_at"
            ),
            {
                "now": datetime.now(UTC).replace(tzinfo=None),
                "incomplete": incomplete, "moved": PEER_TRANSFER_SOURCE, "max": MAX_INCOMPLETE_RUNS,
                "id": document_id,
                "processed_at": processed_at,
            },
        )
        await db.commit()
        return (result.rowcount or 0) > 0


async def _run(document_id: int, processed_at: datetime | None, hook_kwargs: dict[str, Any]) -> None:
    from utils.hooks import run_hooks

    parts: set[str] = set()
    _incomplete.set(parts)  # this task's own context; the hooks share the set
    async with _get_semaphore():
        await run_hooks(_EVENT, document_id=document_id, **hook_kwargs)
    if parts:
        logger.warning(f"post-ingest chain for doc {document_id} incomplete: {', '.join(sorted(parts))}")
    try:
        await mark_done(document_id, processed_at, incomplete=bool(parts))
    except Exception as e:
        # The sweep re-runs the chain; nothing else to do here.
        logger.warning(
            f"post-ingest chain for doc {document_id} finished, marker not written: "
            f"{type(e).__name__}: {error_text_without_content(e)}"
        )


def schedule(document_id: int, processed_at: datetime | None, **hook_kwargs: Any) -> asyncio.Task:
    """Start the chain for one document in the background (bounded)."""
    task = asyncio.create_task(
        _run(document_id, processed_at, hook_kwargs),
        name=f"post-ingest-{document_id}",
    )
    _tasks[task] = document_id
    task.add_done_callback(lambda t: _tasks.pop(t, None))
    return task


async def drain(timeout: float) -> int:
    """Await the chains in flight, at most ``timeout`` seconds; cancel the rest.

    Returns how many were cancelled. A cancelled chain leaves its marker NULL,
    so the catch-up sweep of the next worker re-runs it.
    """
    pending = [t for t in _tasks if not t.done()]
    if not pending:
        return 0
    logger.info(f"waiting up to {timeout:.0f}s for {len(pending)} post-ingest chain(s)")
    _done, still = await asyncio.wait(pending, timeout=timeout)
    for task in still:
        task.cancel()
    if still:
        await asyncio.gather(*still, return_exceptions=True)
        logger.warning(
            f"{len(still)} post-ingest chain(s) cancelled at shutdown — "
            f"the catch-up sweep re-runs them"
        )
    return len(still)
