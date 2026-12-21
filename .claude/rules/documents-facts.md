---
paths:
  - "src/backend/services/schicht_a_extractor.py"
  - "src/backend/services/meter_facts.py"
  - "src/backend/services/document_date*.py"
  - "src/backend/services/document_search.py"
  - "src/backend/services/document_fact_retrieval.py"
  - "src/backend/services/document_dedupe*"
  - "src/backend/services/paperless_visibility.py"
  - "src/backend/api/routes/knowledge.py"
---
# Documents & Schicht-A facts — invariants and traps
Long form + history: `docs/SECOND_BRAIN.md`; access model: `circles.md` / `docs/CIRCLES.md`.

## Visibility
- A fact can be MORE visible than its document: fact-source titles are circle-filtered SEPARATELY
  (`knowledge_tool._visible_document_meta`); a non-visible source shows `Dokument {id}`, no chip, no title/filename.
- 🛑 EVERY surface serving a Paperless id or a link from it goes through `services/paperless_visibility.py`
  (auth off: all; on: `mcp.paperless.read` / `mcp.paperless` / `mcp.*`; no identity denies). `in_paperless` (no id)
  stays. Decide it BEFORE `expire_all()` on the request session — after it the role is a lazy load that denies.
- Document search (`document_search.search_documents`): NAME/FACTS/CHUNKS RRF-fused, then ONE circle gate on the fused
  ids (`documents_circles_filter`). The NAME signal is NOT filtered on its own — safe only through that Postgres-only
  gate (`gate_available = not enforce_circles or postgres`). 🛑 `enforce_circles` has NO default (omitting it =
  `TypeError`; the route passes `settings.auth_enabled`); it means only "apply the filter at all" — peer limits live
  in `circle_sql.PeerScope`.

## Titles and document date
- `generate_document_title(facts)` works from the FACTS, never the OCR text (ingest and backfill must agree);
  `display_name = generated_title → title → filename`.
- `derive_document_date`: explicit document-date kind (`rechnungsdatum` first; trusted even ahead of the import) →
  event/period kind → the title's date; the last two only up to `created_at + FUTURE_TOLERANCE_DAYS` (7). A rejected
  candidate falls through to the next source, NEVER to a clamped date. `parse_full_date`: ISO → D.M.YYYY → day with a
  de/en month name ("15. Dez. 2026"); numeric wins within a string; a month without a day ("Dezember 2026") is NO date.
- NEVER count obligations or unlisted kinds (`faelligkeit*`, `gueltigkeit`, `zahlungsdatum`, bare `stichtag`, `_am`).
- Kinds match via ONE key, `_canonical_kind` (kind and list entry alike): no "contains datum"; 4-digit year tail = other fact.

## Per-fact tier override (`document_facts.tier_overridden`)
- Sticky in BOTH directions: the kb_document cascade re-tiers only `WHERE NOT tier_overridden`; cleared only by
  `reset_fact_tier` (owner-only). A manual cross-owner move resets it (#1460); the addressee rule's move does NOT
  (`rehome_document(reset_fact_overrides=False)`, #1850).
- Re-extraction carries overrides over by `_fact_identity_key`; a drifted fact reverts to the doc tier (never more
  visible than the parent); a reset is not resurrected.
- Write-new-then-purge-old under the per-document advisory lock `_reindex_lock` (NS `0x5341`, own connection, bounded
  wait, degrades to UNLOCKED); the loser skips.

## Ingest hook and storage
- 🛑 No DB session is held while the model runs: read doc/owner/tier, commit + close, extract, then a FRESH session
  that re-checks the document (deleted → nothing stored, counted).
- Every fact goes through `fit_fact_columns` before the INSERT (amount beyond Numeric(14,2) → dropped, fact kept): one
  unstorable fact must never fail the flush of the whole set.

## Meter facts + long texts (`meter_facts.py`, `schicht_a_windowing.py`, `schicht_a_progress.py`)
- Fixed kinds `zaehlernummer` / `zaehlerstand`; `normalized_value` only via `compose_reading`. 🛑 `parse_meter_facts`
  takes facts ALREADY fetched (`asker_id=…`); nothing guessed (`12.345` by document language).
- 🛑 One window PER PAGE (`field_pages` → hook → `extract(pages=)`); a new extractor caller passes pages (without:
  context-size cut, counted `page_info_missing`).
- 🛑 NO fixed limits that cost content: every window read (size from the server's slot context, asked per document);
  no wall-clock bound — stop only on no progress on OUR slot (queue/prefill/growing chunks never count; seen
  then gone with no new chunk = no progress), a loop or no completed entry. No fact count cap: loosen the MATCHER, never add a cap.
- CPU work (page texts, grounding) off the event loop; an early stop closes the stream down to the server.
- A failed window → `llm_extraction_partial` (re-extraction keeps the prior model facts); fail-over pieces count apart.
