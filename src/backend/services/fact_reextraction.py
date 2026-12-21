"""Re-extract the Schicht-A facts of selected documents — the seam for plugins (#1849).

Documents ingested before a new fixed fact kind existed (lease kinds, #1847)
carry none of it until they are extracted again. The only path that does that is
the per-document reindex (``POST /api/knowledge/documents/{id}/reindex``): a
``user_reindex`` task on the document worker, which rebuilds chunks AND re-runs
the post-ingest chain (KG, Schicht A, ...). This module offers the same path for
a list of documents, for code that runs on behalf of a person (a plugin tool, a
plugin route), without going through HTTP:

    result = await request_fact_reextraction(db, user_id, document_ids)

Contract:

- ``user_id`` is the identity of the person the work is done for. The caller
  takes it from the session / the turn (server-side), never from a model or
  request parameter.
- Only documents that person may WRITE are enqueued — the rule of the reindex
  route (``knowledge.check_document_access(..., "write")``: owner, KB owner,
  KB share with write, ``kb.all``; auth off: everybody). Every other id —
  someone else's document, a document only readable, an id that does not exist —
  lands in ``refused``, indistinguishable from each other.
- Writable documents owned by a PDF split (archived original / in the split
  lane) are not rebuilt (the route answers 409, the worker refuses them too):
  ``not_reindexable``.
- Queued work is deduplicated: a document already ``pending`` / ``processing``
  is not enqueued again (``already_queued``), and an id repeated in the input
  counts once. The status check and the flip to ``pending`` happen under a row
  lock (``SELECT ... FOR UPDATE``) held across the enqueue, so two concurrent
  calls enqueue a document once, and the worker's own ``pending`` →
  ``processing`` flip is ordered after our commit.
- Enqueue first, then flip the status — in the same locked transaction: a failed
  enqueue leaves the document as it was (``failed`` in the result, retry later);
  a crash after the enqueue leaves a queued task on a ``completed`` row, which the
  worker processes regardless of the status. Nothing is stranded ``pending``.
- No cap: every id is handled. The input is processed in batches of
  ``BATCH_SIZE`` (one locked transaction each), so a long list neither holds
  hundreds of row locks at once nor builds one giant ``IN`` list.
- 🛑 The function COMMITS ``db`` (once per batch). Call it outside a unit of work
  of your own.
- No worker alive → :class:`DocumentWorkerUnavailableError` before any document
  is looked at (the route answers 503): never queue into a stream nobody reads.
- An error inside a batch rolls that batch back and surfaces as
  :class:`FactReextractionInterrupted` (a ``RuntimeError``) carrying the result
  so far: the earlier batches' ids keep their lists, an id of the failing batch
  already queued counts as ``enqueued`` (the worker runs a queued task whatever
  the row status says), every id not handled yet is ``failed``. The original
  error is its ``__cause__``.
- 🛑 Call it only while the fact flag the re-extraction is FOR is on
  (``SCHICHT_A_LEASE_FACTS_ENABLED`` for lease kinds,
  ``SCHICHT_A_BANK_TRANSACTIONS_ENABLED`` for bookings): the reindex rebuilds
  chunks and re-runs the whole post-ingest chain whatever the flags say, so
  with the flag off it pays a full reindex per document for no new fact. This
  module does not check it -- it cannot know which kind the caller is after.

Logs carry ids and counts only — never a file name or title.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    DOC_SPLIT_OWNED_STATUSES,
    DOC_STATUS_PENDING,
    DOC_STATUS_PROCESSING,
    Document,
    User,
)
from services.document_processing_history import ProcessingTrigger
from services.task_queue import DocumentTaskQueue, document_worker_is_alive
from utils.log_safety import error_text_without_content

# Documents per locked transaction. Not a cap: every id is handled, in batches.
BATCH_SIZE = 100

_IN_FLIGHT = (DOC_STATUS_PENDING, DOC_STATUS_PROCESSING)


class DocumentWorkerUnavailableError(RuntimeError):
    """No document worker refreshed its heartbeat — nothing was enqueued."""


class FactReextractionInterrupted(RuntimeError):
    """A batch failed; ``result`` holds what was done (see the module docstring)."""

    def __init__(self, result: FactReextractionResult) -> None:
        super().__init__("fact re-extraction interrupted; see .result")
        self.result = result


@dataclass
class FactReextractionResult:
    """Outcome per document id (each input id in exactly one list, input order)."""

    enqueued: list[int] = field(default_factory=list)
    already_queued: list[int] = field(default_factory=list)
    not_reindexable: list[int] = field(default_factory=list)
    refused: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)


async def _load_user(db: AsyncSession, user_id: int | None) -> User | None:
    if user_id is None:
        return None
    from services.auth_service import get_user_by_id

    return await get_user_by_id(db, user_id)


async def request_fact_reextraction(
    db: AsyncSession,
    user_id: int | None,
    document_ids: Iterable[int],
) -> FactReextractionResult:
    """Enqueue a ``user_reindex`` (rebuild incl. Schicht A) for every document in
    ``document_ids`` that ``user_id`` may write. See the module docstring."""
    # Lazy: the write rule lives with the routes (and pulls FastAPI in).
    from api.routes.knowledge import check_document_access

    ids = list(dict.fromkeys(int(i) for i in document_ids))
    result = FactReextractionResult()
    if not ids:
        return result

    if not await document_worker_is_alive():
        raise DocumentWorkerUnavailableError("document worker not available")

    user = await _load_user(db, user_id)
    # The user row is read; end that read transaction so the first batch's row
    # locks start in a fresh one.
    await db.commit()

    from services.redis_client import get_redis

    queue = DocumentTaskQueue(redis_client=get_redis())

    for start in range(0, len(ids), BATCH_SIZE):
        batch = ids[start : start + BATCH_SIZE]
        batch_enqueued: list[Document] = []
        queued_ids: list[int] = []      # plain ints: a rollback expires the rows
        try:
            docs = {
                d.id: d
                for d in (
                    await db.execute(
                        select(Document)
                        .where(Document.id.in_(batch))
                        .order_by(Document.id)  # one lock order across callers
                        .with_for_update(of=Document)
                        .execution_options(populate_existing=True)
                    )
                )
                .scalars()
                .all()
            }
            for doc_id in batch:
                doc = docs.get(doc_id)
                if doc is None or not await check_document_access(doc, user, "write", db):
                    result.refused.append(doc_id)
                    continue
                if doc.status in DOC_SPLIT_OWNED_STATUSES:
                    result.not_reindexable.append(doc_id)
                    continue
                if doc.status in _IN_FLIGHT:
                    result.already_queued.append(doc_id)
                    continue
                try:
                    await queue.enqueue(
                        {
                            "document_id": doc_id,
                            "force_ocr": False,
                            "user_id": user.id if user else None,
                            "trigger": ProcessingTrigger.USER_REINDEX.value,
                        }
                    )
                except Exception as e:
                    logger.warning(
                        f"fact_reextraction: enqueue failed for doc {doc_id}: {error_text_without_content(e)}"
                    )
                    result.failed.append(doc_id)
                    continue
                batch_enqueued.append(doc)
                queued_ids.append(doc_id)
            for doc in batch_enqueued:
                doc.status = DOC_STATUS_PENDING
                doc.error_message = None
            await db.commit()
            result.enqueued.extend(queued_ids)
        except Exception as e:
            await db.rollback()
            # Queued is queued: the worker runs the task whatever the row says.
            result.enqueued.extend(queued_ids)
            handled = {*result.enqueued, *result.already_queued, *result.not_reindexable,
                       *result.refused, *result.failed}
            result.failed.extend(i for i in ids if i not in handled)
            logger.warning(
                f"fact_reextraction: user {user_id}: batch from position {start} failed "
                f"({error_text_without_content(e)}); enqueued={len(result.enqueued)} "
                f"failed={len(result.failed)}"
            )
            raise FactReextractionInterrupted(result) from e
        except BaseException:
            await db.rollback()
            raise

    logger.info(
        f"fact_reextraction: user {user_id}: enqueued={len(result.enqueued)} "
        f"already_queued={len(result.already_queued)} "
        f"not_reindexable={len(result.not_reindexable)} "
        f"refused={len(result.refused)} failed={len(result.failed)}"
    )
    return result
