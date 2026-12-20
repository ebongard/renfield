---
paths:
  - "src/backend/services/rag_service.py"
  - "src/backend/services/post_ingest_chain.py"
  - "src/backend/workers/document_processor_worker.py"
---
# Document ingest pipeline (parse → chunks → embeddings → post-ingest chain)

Loaded when the ingest pipeline or the document worker is read. Long form: `docs/DOCUMENT_WORKER_SPLIT.md` →
"Ingest completeness".

## A document is `completed` only when it is complete
- 🛑 A failed chunk embedding FAILS the run (#1825): `_raise_embedding_failures` re-raises the first error after
  the gather (`return_exceptions=True`), so the worker's EXISTING classifier decides — retryable (timeout,
  connection, Ollama 5xx) → entry stays in the PEL; terminal → `failed`. Never catch-and-drop a chunk again: the
  completed-ingest guard then blocks every retry and the document stays half-indexed for good.
- A failed run ROLLS BACK before writing `failed` (`_record_processing_failure`): the parents of the parent/child
  layout are flushed early and must not be committed with the failure.
- Transient retries are unbounded by design (an outage must not fail healthy documents); only crash redeliveries
  count against `WORKER_MAX_DELIVERIES`.

## Reindex swaps, never deletes first (#1831)
- `reindex_document` → `process_existing_document(replace_chunks=True)`: new chunks are flushed, then every OTHER
  chunk of the document is deleted, both in the commit that sets `completed`. Another connection sees the old set
  until then.
- On failure the old chunks are intact and `settle_failed_reindex` puts the row back to `completed` (`failed` only
  without chunks). The worker uses the SAME helper for a terminal or quarantined `user_reindex` entry — never
  `_mark_document_failed`, which would hide a findable document.

## The post-ingest chain (`post_document_ingest`: KG → Schicht A → Paperless filing → Simba)
- Fires whenever there is field text OR KG chunks (#1826). KG chunks exclude table/code/formula (`_KG_SKIP_TYPES`);
  the KG hook returns on an empty list. A table-only invoice still gets facts, title and date.
- 🛑 Only through `services/post_ingest_chain.schedule` (#1827) — never a bare `asyncio.create_task`. It bounds
  concurrency (`POST_INGEST_MAX_CONCURRENT`, shared LLM slots), and the chain's end writes
  `documents.post_ingest_completed_at`, conditioned on `processed_at` (an older run never marks a newer one).
- "Finished" = the hooks ran to the end, not each succeeded: hooks own their failures; a whole-chain re-run per
  failed hook would repeat every other hook's LLM work.
- The marker is reset to NULL in the commit that sets `completed`. A synchronous "nothing to read" mark goes
  through the caller's session (`_mark_post_ingest_done`), never a new `AsyncSessionLocal` — tests and callers on
  another database would write to the wrong one.
- Shutdown: `main()` awaits in-flight chains up to `POST_INGEST_DRAIN_TIMEOUT_S` (60 s, below the 120 s grace).
- Catch-up: the worker sweep (`WORKER_POST_INGEST_SWEEP_INTERVAL_SECONDS`, 0 = off) re-runs at most 2 completed
  documents per sweep whose marker is NULL and whose run is > 30 min old, none while a backlog is queued. It parses
  the file again (field_text is not stored); an unparsable file is marked done with a warning, or it would head
  every sweep forever.
- Migration `pc20261220_post_ingest_marker` backfilled the marker for every document already `completed`: which of
  them lost a chain cannot be told from the data, and a NULL backfill would re-parse the whole corpus.

## Logs
- No chunk text in a log line: `logged_content(...)` for previews, `error_text_without_content(e)` for errors (#1835).
