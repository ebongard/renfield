"""Documents that are not done after N hours — reported, never failed (#1825 review).

The document worker no longer gives up on a document: a retryable failure
(embedding endpoint down, the shared model server saturated) pauses the queue
until the endpoint is back, and the catch-up sweep keeps re-running a lost
post-ingest chain. What replaces giving up is VISIBILITY: this check, run by
the scheduled task ``document_ingest_health``, RAISES when a document is still
not done after ``DOCUMENT_STUCK_AFTER_HOURS``, so the engine's failure-streak
alert (``ops_alert``) tells the admin. Ids only — no file names, no text.

"Not done" is three things:

* **queued** — its task is in the document stream longer than that: delivered
  but not acknowledged (the PEL; the worker is waiting on a retryable error),
  or not even read yet (the worker is paused or gone);
* **stuck** — ``pending``/``processing`` since its creation and never
  processed, without any task (an inline ingest that died, an enqueue that
  failed);
* **chain missing** — ``completed`` but the post-ingest chain (KG, facts,
  title, date) never finished: ``post_ingest_completed_at`` is still NULL. This
  includes documents the worker's sweep left out after repeated failures.
"""
from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

from redis.exceptions import ResponseError
from sqlalchemy import text

from services.database import AsyncSessionLocal
from services.task_queue import DocumentTaskQueue
from utils.config import settings

#: Ids per category in the alert text; the count is always complete.
MAX_IDS_SHOWN = 20


def _entry_ms(entry_id: str) -> int:
    return int(entry_id.split("-", 1)[0])


def _doc_id(fields: dict) -> int | None:
    try:
        value = json.loads(fields.get("payload", "{}")).get("document_id")
        return int(value) if value is not None else None
    except (ValueError, TypeError, AttributeError):
        return None


async def queued_document_ids(redis, cutoff_ms: int) -> set[int]:
    """Documents whose stream task is older than ``cutoff_ms`` and not acked."""
    stream, group = DocumentTaskQueue.DEFAULT_STREAM, DocumentTaskQueue.DEFAULT_GROUP
    try:
        groups = await redis.xinfo_groups(stream)
    except ResponseError:
        return set()  # no stream yet: nothing was ever queued
    last_delivered = None
    for info in groups:
        if info.get("name") == group:
            last_delivered = info.get("last-delivered-id") or "0-0"
    if last_delivered is None:
        return set()  # no worker ever created the group
    entry_ids = [
        pending["message_id"]
        for pending in await redis.xpending_range(stream, group, min="-", max=str(cutoff_ms), count=10_000)
    ]
    ids: set[int] = set()
    # Unread backlog: after the group's cursor, up to the cutoff.
    if _entry_ms(last_delivered) < cutoff_ms:
        for _eid, fields in await redis.xrange(stream, min=f"({last_delivered}", max=str(cutoff_ms)):
            doc_id = _doc_id(fields)
            if doc_id is not None:
                ids.add(doc_id)
    for eid in entry_ids:
        for _eid, fields in await redis.xrange(stream, min=eid, max=eid):
            doc_id = _doc_id(fields)
            if doc_id is not None:
                ids.add(doc_id)
    return ids


async def find_unfinished_documents(hours: int, redis=None) -> dict[str, list[int]]:
    """The three categories (module docstring), each a sorted id list."""
    cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=hours)
    async with AsyncSessionLocal() as db:
        stuck = (await db.execute(text(
            "SELECT id FROM documents WHERE status IN ('pending', 'processing') "
            "AND processed_at IS NULL AND created_at < :cutoff ORDER BY id"
        ), {"cutoff": cutoff})).scalars().all()
        chain = (await db.execute(text(
            "SELECT id FROM documents WHERE status = 'completed' "
            "AND post_ingest_completed_at IS NULL AND processed_at < :cutoff ORDER BY id"
        ), {"cutoff": cutoff})).scalars().all()
    queued: set[int] = set()
    if redis is not None:
        cutoff_ms = int((time.time() - hours * 3600) * 1000)
        queued = await queued_document_ids(redis, cutoff_ms)
    return {
        "queued": sorted(queued),
        "stuck": [i for i in stuck if i not in queued],
        "chain_missing": list(chain),
    }


def _describe(found: dict[str, list[int]], hours: int) -> str:
    parts = []
    labels = {
        "queued": "in der Warteschlange",
        "stuck": "haengen in pending/processing",
        "chain_missing": "ohne abgeschlossene Nachverarbeitung (Fakten/Titel/Datum/KG)",
    }
    for key, label in labels.items():
        ids = found[key]
        if ids:
            shown = ", ".join(str(i) for i in ids[:MAX_IDS_SHOWN])
            more = f" (+{len(ids) - MAX_IDS_SHOWN})" if len(ids) > MAX_IDS_SHOWN else ""
            parts.append(f"{len(ids)} {label}: {shown}{more}")
    return f"Dokumente nach {hours} h nicht fertig — " + "; ".join(parts)


async def check_document_ingest_health() -> str:
    """Raise when a document is not done after the configured hours."""
    hours = settings.document_stuck_after_hours
    if hours <= 0:
        return "skipped: document_stuck_after_hours is 0"
    from services.redis_client import get_redis

    found = await find_unfinished_documents(hours, redis=get_redis())
    if any(found.values()):
        raise RuntimeError(_describe(found, hours))
    return f"alle Dokumente innerhalb von {hours} h fertig"
