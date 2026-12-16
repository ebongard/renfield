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
# Documents & Schicht-A facts (titles, dates, search, per-fact tier)

Loaded only when a Schicht-A / document-date / document-search / dedupe service is read. Long form:
`docs/SECOND_BRAIN.md` (incl. backfill tooling + frontend wiring); access model in `circles.md` / `docs/CIRCLES.md`.

## Fact reads never leak the parent document
`services/document_fact_retrieval.py` (keyword FTS + identifier-ILIKE + obligations) is circle-filtered, but a fact can
be MORE visible than its document. Fact-source document titles are therefore circle-filtered **separately**
(`_visible_document_meta` in `services/knowledge_tool.py`): a non-visible source falls back to a generic
`Dokument {id}` label with no chip, so a tier-overridden-public fact on a private doc never leaks title/filename.

## The Paperless id is the Paperless permission's to give, not the circles'
🛑 EVERY surface that serves a Paperless id or a link built from it goes through `services/paperless_visibility.py`
(`paperless_visible(perms)` / `paperless_visible_to(user)`; auth off: all; auth on: `mcp.paperless.read`, `mcp.paperless`
or `mcp.*`; no identity denies): the document API (`paperless_url`, `paperless_link_withheld`), duplicate proposals,
`internal.list_unfiled_documents`, the chat sources. `in_paperless` (status, no id) stays. Decide it BEFORE an
`expire_all()` on the request session — after it the user's role is a lazy load that silently denies.

## Generated titles (`documents.generated_title`, migration `pc20260611`)
`services/schicht_a_extractor.generate_document_title(facts)` synthesizes the title **from the facts, not the OCR
text** — that is what keeps ingest and `bin/backfill_document_titles.py` in agreement. Best-effort after the facts
commit, gated by `schicht_a_extraction_enabled`. `display_name = generated_title → title → filename`.

## Document date (`documents.document_date`, migration `pc20260831`) — `services/document_date.derive_document_date`
- Order: **explicit document-date kind** (`rechnungsdatum` first, then `belegdatum`/`dokumentdatum`/
  `ausstellungsdatum` — trusted even AHEAD of the import, a pre-dated invoice) → **event/period kind**
  (`leistungsdatum`/`transaktionsdatum`/`leistungszeitraum` …) → the generated title's date. The last two count only
  up to `created_at` + `FUTURE_TOLERANCE_DAYS` (7, below the shortest common payment term).
- A rejected candidate **falls through to the next source, never to a clamped date**.
- NEVER count: obligations (`category='obligation'`) and every unlisted kind (`faelligkeit*`, `gueltigkeit`,
  `naechster_abschlag` …). "First parsable date of ANY fact" dated documents up to a year ahead.
- Kinds are free LLM labels → match through ONE canonical key, `_canonical_kind`, applied to the extracted kind and
  every list entry alike: separators dropped; a trailing 1–2 digit enumeration stripped (a 4-digit year tail like
  `rechnungsdatum_2024` stays a different fact); `datum_X`→`Xdatum`; `X_vom`→`Xdatum`; a linking `s` before `datum`
  folded. So `Rechnungs-Datum`/`rechnung_datum`/`datum_rechnung`/`rechnung_vom` keep their rank — with no blanket
  "contains datum" rule.
- Deliberately NOT folded / unlisted: `_am` (`faellig_am` is a deadline; document-date `_am` forms are explicit
  entries); `zahlungsdatum`/`payment_date` and bare `stichtag` (the import-relative limit cannot tell an old document's
  due/debit date from a real date).
- Shared by `simba_ingest_review._document_period` and `services/document_date_backfill.py` (`--rederive`).

## Document search (`GET /api/knowledge/documents?q=`, always-on) — `services/document_search.py::search_documents`
Three signals — NAME (`documents.search_vector` FTS + ILIKE), FACTS, CHUNKS — RRF-fused (`rag_hybrid_rrf_k`), then
**ONE circle gate on the fused ids** (`documents_circles_filter`, the document-level form of the chunk filter). **The NAME signal is NOT circle-filtered on
its own**: its safety rests on that gate, which is Postgres-only — hence `gate_available = not enforce_circles or
postgres`. FACTS/CHUNKS are filtered in-service. A failing signal degrades to the others; blank `q` → the recency
list. Migration `pc20260829_documents_fts` (GENERATED `search_vector`, GIN `CONCURRENTLY`).
🛑 `enforce_circles` hat **keine Vorgabe** (Weglassen = `TypeError`); die Route übergibt `settings.auth_enabled`. Es
gab eine, F-ID-3 riss das Argument mit, sie erbte still `True` — bei Anmeldung AUS ist der Fragende `None`, also blieb
nur Stufe 4 und jedes eigentümergebundene Dokument fiel heraus. Es heißt NUR „Filter überhaupt anwenden", NICHT der
gleichnamige Föderationsschalter: Peer-Begrenzung lebt allein in `circle_sql.PeerScope`.

## Per-fact tier override (`document_facts.tier_overridden`)
- A per-fact tier PATCH sets it; `AtomService.update_tier`'s kb_document cascade re-tiers only
  `WHERE NOT tier_overridden` — **sticky in BOTH directions** (a public issuer stays public after the doc is privatized).
  Cleared by `AtomService.reset_fact_tier` / `POST /api/atoms/documents/facts/{id}/reset-tier` (owner-only).
- Carry-over across re-extraction: the ingest hook snapshots prior overridden facts by `_fact_identity_key`
  (`category` + `kind` + a `_squish`-ed value signature) BEFORE writing the fresh set. A fact that drifted enough not
  to match **reverts to the doc tier** (fail-safe: never more visible than the parent); a reset is not resurrected.
- Write-then-purge is serialized by a per-document advisory lock on a dedicated connection (`_reindex_lock`, NS
  `0x5341`); the loser skips. Acquisition is bounded-timeout and degrades to UNLOCKED under pool pressure — a
  best-effort guard that never blocks ingest.

## Meter facts + long texts (`meter_facts.py`, `schicht_a_windowing.py`, `fact_grounding.py`) — `docs/SECOND_BRAIN.md`
- Fixed kinds `zaehlernummer` / `zaehlerstand`; `normalized_value` only via `compose_reading`, never by the model.
  🛑 `parse_meter_facts` takes facts ALREADY fetched (`asker_id=…`); nothing is guessed (`12.345` by document language).
- 🛑 One window PER PAGE (`field_pages` from the processor → hook `field_pages=` → `extract(pages=)`; a caller
  without pages falls back to the context-size cut, counted `page_info_missing`). A new extractor caller passes pages.
- 🛑 NO fixed limits that cost content: every window is read (size from the server's slot context, fallback counted),
  no wall-clock bound: a call stops only when llama-server reports no progress on OUR slot (`schicht_a_progress.py`,
  queue/prefill never count; unidentified → today's 600 s, counted) or the answer loops / completes no entry.
  No fact/obligation count cap — a model entry is kept when the text holds it, drops counted by reason; a looping
  answer is stopped by `schicht_a_stream.py`, never cut by length. Loosen the MATCHER, never reintroduce a cap.
  A failed window → `llm_extraction_partial` (a re-extraction then keeps the prior model facts).
