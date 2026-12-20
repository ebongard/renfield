---
paths:
  - "src/backend/services/kg_*.py"
  - "src/backend/services/knowledge_graph_service.py"
  - "src/backend/services/merge_guard.py"
  - "src/backend/services/graph_expansion.py"
---
# Knowledge graph: canonicalization, merge, reconciler, graph expansion

Loaded only when a KG service file is read. Memory extraction/bridge/subsume lives in `memory-extraction.md`.
Long form: `docs/design/structured-memory.md`, `docs/design/kg-cross-user-canonicalization.md`, `docs/CIRCLES.md`.

## Schema (migrations `pc20260604_struct_mem` + `pc20260604b_kgmp`)
- `kg_entities.canonical_id` self-FK: **NULL = canonical/live; non-NULL = merge tombstone → survivor**
  (mirrors `procedural_skills.merged_into_id`). `surface_forms` JSONB = absorbed aliases (GIN `jsonb_path_ops`);
  `entity_types` JSONB = multi-type superset, scalar `entity_type` stays the closed-enum primary.
- `kg_relations.stated_by_user_id` = who asserted the fact, NOT the owner.

## Gültigkeit (`pc20260929_kg_validity`, #875 Stufe 1)
- `kg_relations.valid_from`/`valid_to` (nullable, kein Backfill). **Jede** Lesestelle für lebende Kanten nimmt das
  Prädikat aus `services/kg_validity_sql.py` (`live_clause` für `text()`, `live_conditions` für ORM) — nie selbst
  `valid_to IS NULL` schreiben. `test_kg_validity_sites.py` schlägt an, wenn eine Abfrage `is_active` ohne es filtert.
- `KG_VALIDITY_FILTER_ENABLED=false` (Default) = SQL byte-identisch zu vorher. Nichts setzt `valid_to` bis Stufe 2;
  die braucht vorher eine Belegstrecke (Herkunft je Kante, siehe #875-Kommentar / #1374).

## `KnowledgeGraphService.resolve_entity` — cascade order is the contract
exact name → surface-form (jsonb `@>`) → embedding (**SAME-TIER only** + high threshold, `::halfvec`) → create new.
- Never fold across tiers or on a weak signal inline — that is a reconciler proposal. The embedding step also REFUSES a
  match whose name differs only in digit-bearing tokens (`kg_name_signals.names_differ_only_in_digit_tokens`, #1329:
  "… 1.2.5" is not "… 1.2.4") → create new; digit-free OCR salvage ("Bnn"→"Bonn") is unaffected.
- **PERSON entities SKIP the inline embedding match.** The gate is keyed on the multi-type `seed_types`, so a person
  carried as a SECONDARY type counts. Reason: a generic meta-description turns a row into a generic-person centroid
  that any bare name folds into (magnet hub). The embedding is still computed + stored (retrieval, reconciler).
- Generic person descriptions are stripped (`is_generic_person_description`, whole-string match) BEFORE embed/store.
  `prompts/knowledge_graph.yaml` must ask for an entity-specific description or empty. Repair: `services/kg_demagnetize.py`.
- Bridge params `create_tier` (tier for create + same-tier search) and `match_entity_type` are additive; notes resolve
  with `match_entity_type=True`, `use_embedding=False`.
- 🛑 **`source_tier` (#1747):** an EXISTING entity with `circle_tier > source_tier` gets no description and no extra
  types from the mention (count + `last_seen_at` still move). Document = `tier_cap`, turn = `TURN_EDGE_CAP`, bridge =
  memory tier, note = note tier; omitted = 0 (fail closed). A new caller or a new content write in `_bump` goes
  through the same gate. Create follows the same rule: a row minted at a `create_tier` wider than the source gets no
  description, no extra types, and an embedding from the name only. Bridge, backfill and notes pass neither description
  nor types today — the gate is future-proofing there.
- 🛑 **The source OWNER owns the graph (#1752).** Tier numbers compare only within one owner's circles. The ingest
  hook's `user_id` is the ACTOR (uploader, an admin reindexing); with auth on it extracts as the document's owner,
  read by itself (`_source_owner`: KB owner, atom owner only where the KB names none — the `circle_sql` order). No
  owner / document gone / upload without identity = SKIP (logged), never the actor. A document in an OWNERLESS KB
  resolves through its atom, whose owner has been the fallback account (first user) since creation — that is its
  owner, not a fallback of the hook. A legacy KB-less document without an atom is skipped. The owner is read ONCE at
  the start: a move during extraction keeps the old owner for that run. Auth off = unchanged.
  `extract_from_*`'s `user_id` therefore means the source owner. With the addressee rule on (#1850) the chain runs
  Schicht A → addressee → KG → contact points, so this read sees the owner the rule decided; a document with a
  PENDING addressee review is deferred (`document_addressee.addressee_review_pending`) and derived on resolution.
  Rows already in a previous owner's graph are never re-owned (no per-document provenance) — `docs/CIRCLES.md`. Second bar in `resolve_entity` (`source_owner_id`):
  an entity of another owner, or of nobody, takes no content, and a row created under another account carries none.
  A gated create (either bar) keeps a secondary `person` type: a safety marker for the person guard, not content.
- NOT checked: an explicit grant on the entity's atom (a self-tier entity granted to one person still takes content
  from a self-tier source). Unreachable today — no code INSERTs `atom_explicit_grants` at all (only two migrations,
  for document atoms). Whoever adds a grant writer for `kg_node` atoms adds `NOT EXISTS (grant on ent.atom_id)` to
  `_bump` in `resolve_entity` in the same change.

## Description proposals (`kg_description_proposals`, #1753, `KG_DESCRIPTION_PROPOSALS_ENABLED` dark)
Design: `docs/design/kg-description-proposals.md`. What `_bump` refuses (ONE predicate, `_content_refused`) is kept
for the owner of the SOURCE to approve or reject on `/brain/review`.
- 🛑 **Not an atom**: no tier, no embedding. `services/kg_description_proposals.py` is the ONLY reader/writer
  (`test_kg_description_proposals_boundary.py` greps). No count, notification, user-event, kiosk tile, admin route.
- Only the two extraction callers pass `proposal_source` (turn, document). The entity must be the source owner's or
  ownerless; another user's entity never gets one. No resolvable source row (no `conversations` row OF THE SPEAKER,
  no document; auth on: no identity) = no proposal — every source reference is an FK with ON DELETE CASCADE.
- One pending row per (owner, entity) (partial UNIQUE, `ON CONFLICT`): a candidate WITH a description replaces it,
  types alone join it ONLY from the same source (one row = one delete anchor), capped. 🛑 Never auto-applied, whatever the tiers become.
- Every closing transition sets text and types empty. A rejection keeps a keyed digest (HMAC, key derived from
  `SECRET_KEY` with its own purpose label — a bare hash is a confirmation oracle); the digest is bound to the owner,
  not the entity, because `merge_entities` re-points ALL rows of the loser (older of two pending = `superseded`).
- Dead / tombstoned / foreign-owned entity, or a description that arrived elsewhere: lazily `superseded` on list,
  approve and in the sweep — no hook in the delete paths.
- Approve: embedding BEFORE the lock, entity FOR UPDATE, description still empty else 409 `description_present`,
  generic person text refused, types a subset of the proposed ones. 🛑 The locked SELECTs need
  `populate_existing` — without it the re-check tests the pre-embedding snapshot. 🛑 EDITED text onto an entity
  that is not the caller's own needs `KG_MANAGE` (403 `edit_not_allowed`); as proposed it needs none. Refusals are CODES. Log lines carry ids only.
- Retention is code constants (90 / 365 / 30 days), task `kg_description_proposal_retention`, NOT flag-gated; the
  merge re-point is not flag-gated either. Routes `KG_VIEW`, flag off = 404, foreign id = the same 404.

## `merge_entities(loser, winner)`
- **A merge never raises visibility: survivor tier = MIN.** Relations recompute `circle_tier=LEAST(subject,object,tier_cap)`;
  a collapsed duplicate hands its lowest `tier_cap` to the survivor.

## Edge tier = LEAST(subject, object, tier_cap) (#1625)
- `tier_cap` = tier of the most private source document, or 0 for an edge a CONVERSATION TURN created (#1688);
  NULL = neither. It only goes DOWN. The rule lives
  ONCE in `services/kg_edge_tier.py`; every recompute calls it — a cap-blind `LEAST(s.circle_tier, o.circle_tier)`
  anywhere else silently lifts the cap on the next entity tier change (`test_kg_edge_tier.py` greps for it).
- The ingest hook READS the document tier (`_source_tier_cap`), it is not passed in; no document = cap 0 (fail-closed).
  It re-caps at its END (`_reconcile_document_edges`): extraction takes minutes, the document may be lowered meanwhile.
- A direct `update_tier` on a `kg_edge` atom is CLAMPED (`clamp_edge_tier`): lowering is free, lifting above the rule is not.
- 🛑 A turn caps only the edge it CREATES (`save_relation(new_edge_cap=TURN_EDGE_CAP)`); re-asserting an existing edge
  leaves tier and cap alone — the extraction reads the assistant's answer, which repeats shared facts, and lowering on
  each repetition would empty the shared graph. Documents keep `tier_cap` (lowers). Never pass both. A turn edge is
  shared by an explicit grant on its atom (a tier lift is clamped); a merge onto an identical shared edge keeps the
  lowest cap (over-restricted on purpose). Pre-#1688 turn edges stay uncapped.
- Entity tier is NOT capped by a document — the private part is the edge (and no content: `source_tier` above). Pre-cutover document edges stay uncapped (D-2a).
- FOR UPDATE + `services/merge_guard.is_already_merged`; reparent `kg_relations`, re-dedup, follow
  `conversation_memories.subject_entity_id`, tombstone the loser. Cross-user pairs are refused.

## Reconciler (`KG_RECONCILER_ENABLED`, dark)
- Same-tier high-confidence → auto-merge. **Cross-tier / gray-zone → `kg_merge_proposals`, never a silent merge.**
- **Person-guard:** a person-involving pair (primary OR `entity_types`) with UNRELATED names is dropped entirely — no
  merge, no proposal (`_names_related` = equal or whitespace-token-subset). The auto-merge gate RE-CHECKS it.
  ONE exception (#876 field data): a **typo pair** — same tokens except one, that one differing by a single in-token
  edit (`_names_near_typo`, both spellings ≥ 4 chars) — survives as a **review proposal** (`reason=name_typo`), never
  an auto-merge. Short tokens stay excluded on purpose (numbered test accounts "…01"/"…02" are distinct people).
- **Type-guard (#1330):** differing PRIMARY types (`_types_compatible`) drop the pair — UNLESS the names are related
  (the mis-TYPED-duplicate shape), which survives as a review proposal (`cross_type`), never an auto-merge. Embedding
  cannot see the difference: a town and the company seated in it are described out of the same documents (0.895
  measured). **Never the `entity_types` superset** — it only grows (merge unions it, re-mention folds into it), so an
  overlap test disarms itself; the scalar type is written only by an explicit owner edit. `thing` is a WILDCARD
  (`_UNTYPED`, the extraction's no-type bucket) and an absent type likewise; and the drop is conditioned on
  `not typo`, else it cancels the #876 exception. Both find-time guards count what they eat
  (`dropped_cross_type` / `dropped_person_guard`) — `candidates` counts survivors. The leniency (no type = no
  mismatch) belongs to the DROP only: an AUTO-merge additionally requires `types_known`, else a corrupt empty
  `entity_type` would be compatible with everything at the silent-merge gate.
- **Low-signal gate (`_embedding_match_low_signal`, #1329):** never auto-merges → review when EITHER a description is
  empty or both are identical (normalized) — whatever the names (`gray_zone`) — OR the names differ only in
  digit-bearing tokens (multiset difference of `_norm().split()`; "1.2.3" is one token): a different number is a
  different thing (`name_identifier`, weak — see #1333 below). Field case: "Product A - 1.2.4" folded into "… 1.2.3", same generic description.
  The same predicate guards EVERY name-similarity fold, incl. the admin string cleanup (`kg_cleanup_service`, ratio
  0.82 scores the field pair 0.94): never a cluster edge, and a cluster holding such a pair via a third spelling is
  `identifier_conflict` → refused whole (`clusters_refused`). A new merge path must call it too.
  The admin cleanup also clusters only within `(entity_type, user_id, circle_tier)` (#1499), skips notes and tombstones
  like the reconciler, and needs `KG_MANAGE` for
  the scan too — it reads every user's entities; skipped merges land in `entities_skipped`, never in `entities_merged`.
- Per-user non-blocking advisory lock `_RECONCILER_LOCK_NS`; an overlapping run is a no-op. Each pass first re-embeds
  up to `KG_RECONCILER_EMBED_BACKFILL_PER_RUN` null-embedding entities (else invisible to the self-join) — so a
  dry-run estimate over `embedding IS NOT NULL` undercounts the run's candidates.
- Approving a proposal whose counterpart was already merged closes it as `superseded`, not `approved`.
- **A rejection is final for the reconciler.** The self-join AND `_propose` exclude pairs with a `pending` OR
  `rejected` proposal; a rejected pair never comes back on its own. The only way back is an explicit admin merge
  (`POST /entities/merge`, `KG_MANAGE`). Label precedence: `cross_tier` > `cross_type` > `name_typo` > `name_identifier` > `gray_zone`;
  the card keys its warning on `cross_tier` and DERIVES the label from the live types when they differ (rows pending
  from before the guard carry `gray_zone` and would otherwise read "similar but uncertain").
- Routes are `KG_VIEW`, own graph only, per-proposal ownership 404. Scheduler `_schedule_kg_reconciler`.
- **The queue's unit is the CLUSTER, not the pair** (`resolve_cluster`, `POST /merge-proposals/cluster`). Measured
  2026-09-24: 1 391 pending, 2 ever resolved — 1 365 pairs over 952 entities in 199 name clusters, and every pair
  above the auto bar had identical names + no description (the low-signal gate above, working as designed). Two
  invariants make a bulk decision safe: **only same-tier pairs take part** (a cross-tier pair changes reach and is
  reported back in `skipped_cross_tier`, never swept — which also makes `tier = MIN` a no-op), and **the fold set is
  derived from the PROPOSALS, not from the request** (else the route merges two arbitrary entities on demand). #1330
  added a third: **only type-compatible pairs take part** (`skipped_cross_type`) — that bar is for the ROUTE, since
  the UI builds components on primary-type EQUALITY and can never submit such a pair. Pairs that clear both filters
  but do not reach the survivor are `skipped_unreachable`, NOT `skipped_cross_tier` — they sit at the survivor's own
  tier, so calling them a visibility skip was a lie. The frontend groups by connected components over the pairs, NOT
  by name (a pair can hold two spellings), and does not chain across differing primary types either.
- **#1333, the fourth bar: a WEAK pair never takes part** (`skipped_weak_edge`). `name_typo` = "maybe two different
  PEOPLE, one edit apart", `name_identifier` (#1329) = names differ only in a number (a release series) — a bulk fold
  hands that judgement to a click showing a count, not the names. `KG_MERGE_WEAK_REASONS` and the frontend
  `WEAK_REASONS` list both. Pairs pending from before #1329 keep `gray_zone`, so the
  bar ALSO derives it from the live names (backend `resolve_cluster`, frontend `isWeak` + card label via
  `utils/nameSignals.ts` — keep both copies of the rule in step). **NOT
  everything the reconciler refuses to auto-merge**: a `gray_zone` pair carries `block_auto_merge` from
  `_embedding_match_low_signal` too, and folding those is the whole point (243 pending on the household). The bar reads
  the persisted `reason`, not `block_auto_merge` (a find-time flag that never reaches the queue).
  🛑 Refusing the EDGE is not enough, and this holds for BOTH pairwise bars — weak AND cross-type. Neither relation
  is transitive (`thing` is a wildcard: `organization`~`thing` and `place`~`thing` pass, `organization`~`place` does
  not), so both endpoints can still arrive in the survivor via a third entity, and `_repoint_after_fold` then closes
  the refused pair as `superseded` — executed, while the response calls it skipped. Any pairwise-refused pair with
  BOTH endpoints in the component therefore refuses the **whole fold**. The type bar exists FOR the route, which is
  exactly why leaving it out of this check left the route-only bar with a route-reachable bypass (#1334).
  **EVERY refusal of `resolve_cluster` returns a CODE**, never a sentence (`refusal_code`, eight of them) — the UI
  cannot translate an English `notes` string, and translating only the one somebody complained about leaves its six
  siblings in German-UI English. `cluster_has_undecidable_pair` additionally carries the pairs plus an **uncapped**
  total, because a capped list without the total truncates in silence. `notes` rides along for the log.
  The code also rides on the SUCCESS response (`ClusterResolveResponse.refusal_code`): the route's guard only throws
  while nothing was written, so a future PARTIAL refusal would otherwise drop its reason on the floor — a 200 with no
  explanation, the very failure the codes exist against. An UNKNOWN code renders a translated generic sentence and
  logs the backend `notes` to the console: throwing the reason away left the owner one bare word while a precise
  sentence sat in the payload. This fires whenever the backend is ahead of the bundle (cached service worker).
  Measured 2026-09-24: 11 `name_typo` pending on the household, six inside a foldable cluster.
  🛑 `_repoint_after_fold` rewrites a pair's endpoints but NOT its `reason` — since #1333 that reason is a GATE, so a
  re-pointed pair can carry a stale one in either direction. Known, not fixed: the self-join excludes pending pairs,
  so nothing re-evaluates it.
- The proposal list carries what the embedding does not — description, edge count, first/last seen — because the owner
  facing two bare identical names is in exactly the position the reconciler refused to decide from.
- **Review-queue focus (#1349):** no DOM `autoFocus` on a card — one card per proposal let the LAST cautious card win
  and every remount pulled the focus again. `MergeProposalsSection` focuses the Ablehnen of the TOPMOST cautious single
  ONCE, on the first loaded queue (`preventScroll`); `isCautiousProposal` (`mergeClusters.ts`) is the one predicate the
  card's button emphasis and that focus decision share.

## Kontaktpunkte (`kg_entity_contact_points`, #1240, `CONTACT_POINTS_ENABLED` dunkel)
- Eine Nummer ist eine EIGENSCHAFT einer Entität, nie ein Knoten und nie eine Kante: sie nimmt an Graph-Expansion,
  Reconciler und `_is_valid_entity` nicht teil. Eine geteilte Nummer (Zentrale, Familienfestnetz) ist legitim und
  **nie** ein Merge-Signal.
- Tier = `LEAST(Entität, source_tier)`, eine Regel in `services/contact_point_tier.py`. `source_tier` einer
  automatischen Quelle geht nur RUNTER (Dokument privater → mit, auch ein PATCH hebt sie nicht); nur ein von Hand
  eingetragener Wert darf wieder geöffnet werden. 🛑 Jeder `recompute_incident_edge_tiers`-Aufruf braucht ein
  `recompute_entity_contact_point_tiers` daneben — `test_kg_contact_points.py` zählt beide je Datei.
- Lesen immer durch BEIDE Filter: `contact_points_circles_filter` (Grants an der Entität) UND
  `kg_entities_circles_filter`; dazu `valid_to IS NULL`, `is_active`, `canonical_id IS NULL`.
  🛑 Ein Grant an der Entität erreicht nur Werte mit `source_tier >= Entitäts-Tier` (`grant_guard_expr`) — eine
  Nummer, die privater ist als ihre Person, bleibt dem Grant-Empfänger verborgen.
- `merge_entities` hängt um; eine Kollision endet auf der Verliererseite (`superseded_by_id`) und gibt die
  niedrigere `source_tier` weiter. JEDER Soft-Delete einer Entität LÖSCHT ihre Kontaktpunkte (`delete_entity` und
  `KGCleanupService.cleanup_invalid_entities`); `document_id` ist ein echter FK (ON DELETE CASCADE).
- Dokumentquelle (`services/document_contact_points.py`, `CONTACT_POINTS_FROM_DOCUMENTS_ENABLED` dunkel): nur
  Stichwort + Ausstellerblock + genau EINE Entität des Eigentümers (Zählabfrage, nie `resolve_entity`, nie anlegen).
  🛑 Mehrdeutig wird beim LESEN entschieden (`DOCUMENT_AMBIGUITY_SQL` in `_hits`): jede neue Lesestelle muss es
  mitnehmen, sonst nennt die Nummer des Steuerberaters jeden Mandanten. Ein Sync lässt noch abgeleitete Werte
  UNBERÜHRT (Bearbeitungen des Eigentümers); `delete` BEENDET einen Nicht-Handwert = Grabstein, nie neu
  einfügen. Design §14.

## Conflation tripwire (`KG_CONFLATION_MONITOR_ENABLED`, dark, read-only)
`services/kg_conflation_monitor.py` flags distinct-name same-type same-tier NON-person pairs only. Persons are excluded
on purpose (names cluster ≥ threshold by themselves → permanent noise). Expected 0; it never mutates.

## Graph expansion (`GRAPH_EXPANSION_ENABLED`, dark; off = `query` byte-identical)
- `graph_expansion.py::expand_fused` runs **POST-RRF** in `PolymorphicAtomStore.query` — the single seam.
- Level-synchronous BFS (min-hop distance), `kg_entities_circles_filter` **PER HOP**, per-hop frontier cap,
  decay = pivot/(1+hop), caps `GRAPH_EXPANSION_MAX_HOPS` / `GRAPH_EXPANSION_MAX_EXPANDED`.
- A `kg_edge` is emitted only when **BOTH endpoints are accessible** (leak-safe). Mark `payload.expanded` + `hop`.

## Endpoint names
`get_relevant_atoms` / `get_relevant_context` resolve endpoint names ONLY through `KGRetrieval._resolve_entity_names`
→ `kg_entities_circles_filter`, "?" on miss. Never build an unfiltered `name_map`.
