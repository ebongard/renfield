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

The claim lives in the same Redis as the queue, deliberately: when Redis is
down the enqueue fails anyway, and the next re-push after the outage claims
afresh. A row that only sat in a long backlog can still receive one surplus
entry per window; the worker's idempotent consumer drops it
(``initial ingest already completed``), so the worst case is a no-op task,
never a second ingest.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import DOC_STATUS_PENDING, Document, _utcnow
from services.task_queue import DocumentTaskQueue
from utils.config import settings
from utils.log_safety import error_text_without_content

REQUEUE_CLAIM_KEY = "renfield:ingest:requeue:{doc_id}"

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


async def requeue_stale_pending(
    db: AsyncSession,
    doc: Document,
    *,
    redis: Any,
    user_id: int | None,
    force_ocr: bool = False,
) -> bool:
    """Re-enqueue ``doc`` when it is a stale orphaned ``pending`` row.

    Returns True only when THIS call added a worker task. Never raises for a
    queue failure: the row stays as it was, the claim is released, and the
    caller answers RETRY as before."""
    minutes = settings.ingest_pending_requeue_minutes
    if minutes <= 0 or not _is_stale_pending(doc, minutes):
        return False

    doc_id = doc.id
    claim_key = REQUEUE_CLAIM_KEY.format(doc_id=doc_id)
    token = uuid.uuid4().hex
    if not await redis.set(claim_key, token, nx=True, ex=minutes * 60):
        return False  # another redelivery re-enqueued it within this window

    try:
        still_pending = (
            await db.execute(
                text("SELECT id FROM documents WHERE id = :id AND status = :pending FOR UPDATE"),
                {"id": doc_id, "pending": DOC_STATUS_PENDING},
            )
        ).scalar_one_or_none()
        if still_pending is None:
            # The worker picked it up since the classify read: not orphaned.
            await db.rollback()
            await _release_claim(redis, claim_key, token)
            return False
        await DocumentTaskQueue(redis_client=redis).enqueue(
            {"document_id": doc_id, "force_ocr": force_ocr, "user_id": user_id}
        )
        await db.commit()  # releases the row lock; the entry is in the stream
    except Exception as exc:
        await db.rollback()
        await _release_claim(redis, claim_key, token)
        logger.warning(
            f"ingest: re-enqueue of stale pending doc {doc_id} failed: "
            f"{error_text_without_content(exc)}"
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
