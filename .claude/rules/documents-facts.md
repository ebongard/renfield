---
paths:
  - "src/backend/services/schicht_a_extractor.py"
  - "src/backend/services/meter_facts.py"
  - "src/backend/services/lease_facts.py"
  - "src/backend/services/bank_facts.py"
  - "src/backend/services/fact_reextraction.py"
  - "src/backend/services/document_date*.py"
  - "src/backend/services/document_search.py"
  - "src/backend/services/document_fact_retrieval.py"
  - "src/backend/services/document_dedupe*"
  - "src/backend/services/paperless_visibility.py"
  - "src/backend/api/routes/knowledge.py"
---
# Documents & Schicht-A facts — invariants and traps
Long form + history: `docs/SECOND_BRAIN.md`; access: `circles.md` / `docs/CIRCLES.md`.
## Visibility
- A fact can be MORE visible than its document: fact-source titles are circle-filtered SEPARATELY
  (`knowledge_tool._visible_document_meta`); a non-visible source shows `Dokument {id}`, no chip, no title/filename.
- 🛑 EVERY surface serving a Paperless id or a link from it goes through `services/paperless_visibility.py`
  (auth off: all; on: `mcp.paperless.read` / `mcp.paperless` / `mcp.*`; no identity denies). `in_paperless` (no id)
  stays. Decide it BEFORE `expire_all()` on the request session — after it the role is a lazy load that denies.
- Document search (`document_search.search_documents`): NAME/FACTS/CHUNKS RRF-fused, then ONE circle gate on the fused
  ids (`documents_circles_filter`); NAME is NOT filtered on its own — safe only through that Postgres-only gate
  (`gate_available = not enforce_circles or postgres`). 🛑 `enforce_circles` has NO default (`TypeError`; the route
  passes `settings.auth_enabled`) and means only "apply the filter at all"; peer limits: `circle_sql.PeerScope`.

## Titles and document date
- `generate_document_title(facts)` works from the FACTS, never the OCR text (ingest and backfill must agree);
  `display_name = generated_title → title → filename`.
- `derive_document_date`: explicit document-date kind (`rechnungsdatum` first; trusted even ahead of the import) →
  event/period kind → the title's date; the last two only up to `created_at + FUTURE_TOLERANCE_DAYS` (7). A rejected
  candidate falls through to the next source, NEVER to a clamped date. `parse_full_date`: ISO → D.M.YYYY → day with a
  de/en month name ("15. Dez. 2026"); numeric wins within a string; a month without a day ("Dezember 2026") is NO date.
- NEVER count obligations or unlisted kinds (`faelligkeit*`, `gueltigkeit`, `zahlungsdatum`, bare `stichtag`, `_am`);
  kinds match via ONE key, `_canonical_kind` (kind and list entry alike): no "contains datum"; 4-digit year tail = other fact.
- 🛑 A period in a search = `document_date` (`DocumentDateWindow`: chunks dense+BM25, facts both paths); undated stays IN,
  marked „Datum unbekannt"; upload = `created_at` as the LOCAL day; no window = no extra SQL (other callers unchanged).

## Per-fact tier override (`document_facts.tier_overridden`)
- Sticky in BOTH directions: the kb_document cascade re-tiers only `WHERE NOT tier_overridden`; cleared only by
  `reset_fact_tier` (owner-only). A manual cross-owner move resets it (#1460); the addressee rule's move does NOT
  (`rehome_document(reset_fact_overrides=False)`, #1850).
- Re-extraction carries overrides over by `_fact_identity_key` (lease kinds: form + value); a drifted fact reverts
  to the doc tier; a reset is not resurrected. Write-new-then-purge-old under the per-document advisory lock
  `_reindex_lock` (NS `0x5341`, own connection, bounded wait, degrades to UNLOCKED); the loser skips.

## Ingest hook and storage
- 🛑 No session while the model runs: read, commit + close, extract, a FRESH session re-checks (deleted → none, counted).
- Every fact goes through `fit_fact_columns` before the INSERT (too big an amount dropped, fact kept): never fail the set.
- Re-extracting a LIST (`fact_reextraction`): reindex write rule; refused = no access OR missing; lock across the XADD.

## Fixed kinds + long texts (`meter_facts.py`, `lease_facts.py`, `bank_facts.py`, `schicht_a_windowing.py`)
- Meter kinds always; 9 lease kinds only with `SCHICHT_A_LEASE_FACTS_ENABLED`, `buchung` only with
  `SCHICHT_A_BANK_TRANSACTIONS_ENABLED`; off = prompt + mapping byte-identical (ONE `_system_prompt` for all blocks).
- `normalized_value` only via `compose_*`, nothing guessed; booking parts in ITS line (slash date: `slash_day_first`).
  🛑 `parse_*_facts` take facts ALREADY fetched. Lease records only with an anchor (start, object or party).
- 🛑 One window PER PAGE (`field_pages` → `extract(pages=)`; none = counted cut); a failed one → `llm_extraction_partial`.
- 🛑 NO fixed limits that cost content: every window read (size from the slot context, per document); no wall-clock
  bound, no fact cap — stop only on no progress on OUR slot, a loop or no completed entry (closes the stream). CPU off the loop.
