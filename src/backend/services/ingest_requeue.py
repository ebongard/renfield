"""Heal a ``pending`` ingest row whose enqueue was lost (#1836).

``folder_ingest.ingest_document`` commits the Document row and only THEN adds
the worker task. When that enqueue fails (Redis blip), the row stays
``status='pending'`` with no task anywhere, and every re-push meets
``classify_existing`` → RETRY ("the worker owns it") — forever: nothing else
ever enqueues a pending row.

On such a re-push this module re-enqueues the row, under three conditions:

1. it is still ``pending`` and older than ``INGEST_PENDING_REQUEUE_MINUTES``
   (a younger row is most likely just waiting in the queue);
2. this redelivery wins the claim ``renfield:ingest:requeue:<id>``
   (``SET NX`` with the threshold as TTL), so concurrent re-pushes — several
   backend pods, a watcher retry racing the next poll — enqueue it ONCE, and
   at most once per threshold window afterwards;
3. under ``SELECT … FOR UPDATE`` the row is still ``pending``. The document
   worker flips it to ``processing`` before any work; if it already did, the
   row was never orphaned and nothing is added. Holding the row lock across
   the enqueue orders the two: the worker's flip waits until the entry is in
   the stream.

Isolation from the caller. The lock and the enqueue run on a short-lived OWN
session (``services.database.AsyncSessionLocal``), never on the caller's: the
PDF splitter calls ``ingest_document`` with the worker's session, and a
rollback there would expire the worker's ORM instances (a later lazy load then
raises ``MissingGreenlet``). Both waits are bounded — ``lock_timeout`` on the
own transaction and a deadline on the enqueue — so a hung Redis cannot keep
the row lock, and a lock held elsewhere cannot hang the push.

Never an exception. Any failure (Redis down at the claim, the lock or the
enqueue timing out) returns False, so the caller answers RETRY exactly as it
did before this module existed; a failed enqueue releases the claim.

The claim lives in the same Redis as the queue, deliberately: when Redis is
down the enqueue fails anyway, and the next re-push after the outage claims
afresh.

Surplus entries are harmless. The worker's idempotent consumer drops an entry
for a document whose initial ingest already completed, so the worst case is a
no-op task, never a second ingest. Two known sources, both bounded to one entry
per window:
- a row that only sat in a long backlog for longer than the threshold;
- a REINGEST: it flips an old ``failed`` row back to ``pending`` without a
  timestamp of its own (``documents`` has no ``updated_at``; ``created_at`` is
  the import time), so the row counts as stale at once. A re-push meets it only
  when the MCP lost the REINGEST's ``ingested`` answer.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from loguru import logger
from sqlalchemy import text

from models.database import DOC_STATUS_PENDING, Document, _utcnow
from services.task_queue import DocumentTaskQueue
from utils.config import settings
from utils.log_safety import error_text_without_content

REQUEUE_CLAIM_KEY = "renfield:ingest:requeue:{doc_id}"

# Upper bounds while the row lock is held / wanted. Seconds; the push answers
# RETRY when either is exceeded, and the re-push tries again.
LOCK_TIMEOUT_MS = 2_000
ENQUEUE_TIMEOUT_S = 5.0

# Compare-and-delete: free the claim only if it is still this delivery's.
_RELEASE_CLAIM_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


def _is_stale_pending(doc: Document, minutes: int) -> bool:
    if doc.status != DOC_STATUS_PENDING or doc.created_at is None:
        return False
    return doc.created_at <= _utcnow() - timedelta(minutes=minutes)


def _default_session_factory():
    # Looked up at call time, so a test that repoints the factory reaches it.
    import services.database as database

    return database.AsyncSessionLocal


async def requeue_stale_pending(
    doc: Document,
    *,
    get_redis: Callable[[], Any],
    user_id: int | None,
    force_ocr: bool = False,
    session_factory: Callable[[], Any] | None = None,
) -> bool:
    """Re-enqueue ``doc`` when it is a stale orphaned ``pending`` row.

    Returns True only when THIS call added a worker task; False for every
    other outcome, failures included — it never raises. ``doc`` is only read
    (id, status, created_at); the caller's session is never touched."""
    minutes = settings.ingest_pending_requeue_minutes
    if minutes <= 0 or not _is_stale_pending(doc, minutes):
        return False

    doc_id = doc.id
    claim_key = REQUEUE_CLAIM_KEY.format(doc_id=doc_id)
    token = uuid.uuid4().hex
    try:
        redis = get_redis()
        claimed = await redis.set(claim_key, token, nx=True, ex=minutes * 60)
    except Exception as exc:
        logger.warning(
            f"ingest: requeue claim for doc {doc_id} unavailable: {error_text_without_content(exc)}"
        )
        return False
    if not claimed:
        return False  # another redelivery re-enqueued it within this window

    factory = session_factory or _default_session_factory()
    try:
        async with factory() as own:
            # SET LOCAL: bounded to this transaction, gone with its end.
            await own.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT_MS}ms'"))
            still_pending = (
                await own.execute(
                    text("SELECT id FROM documents WHERE id = :id AND status = :pending FOR UPDATE"),
                    {"id": doc_id, "pending": DOC_STATUS_PENDING},
                )
            ).scalar_one_or_none()
            if still_pending is None:
                # The worker picked it up since the classify read: not orphaned.
                await _release_claim(redis, claim_key, token)
                return False
            await asyncio.wait_for(
                DocumentTaskQueue(redis_client=redis).enqueue(
                    {"document_id": doc_id, "force_ocr": force_ocr, "user_id": user_id}
                ),
                timeout=ENQUEUE_TIMEOUT_S,
            )
            await own.commit()  # releases the row lock; the entry is in the stream
    except Exception as exc:
        # Leaving the `async with` rolls the own session back (lock released).
        await _release_claim(redis, claim_key, token)
        logger.warning(
            f"ingest: re-enqueue of stale pending doc {doc_id} failed: "
            f"{type(exc).__name__}: {error_text_without_content(exc)}"
        )
        return False

    logger.warning(
        f"ingest: doc {doc_id} was pending for over {minutes} min with no task — "
        f"re-enqueued (lost enqueue, #1836)"
    )
    return True


async def _release_claim(redis: Any, claim_key: str, token: str) -> None:
    """Best-effort: the TTL frees the claim anyway."""
    try:
        await redis.eval(_RELEASE_CLAIM_LUA, 1, claim_key, token)
    except Exception as exc:
        logger.warning(f"ingest: could not release requeue claim {claim_key}: {exc}")
