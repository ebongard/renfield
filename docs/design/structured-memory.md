# Structured Memory — KG canonicalization + subject attribution

**Status (2026-12-08): as-built description.** Each part sits behind its own flag, all default `false`:
`MEMORY_KG_BRIDGE_ENABLED`, `KG_RECONCILER_ENABLED`, `KG_CONFLATION_MONITOR_ENABLED`, `GRAPH_EXPANSION_ENABLED` (all on in
the household, `k8s/configmap.yaml`); `MEMORY_SUBSUME_TO_KG` is off there, and a startup validator refuses it together with
`AUTH_ENABLED=true`. Household-shared entities (#876, `kg-cross-user-canonicalization.md`) are not built.

Structured Memory lifts personal memory from flat text onto the typed knowledge-graph (KG) substrate: entities are
canonicalized (one live row per real-world thing, merges leave tombstones), every memory fact is bound to the subject
it is about, and flat memories are bridged onto canonical entities so "Was weiß ich über X" becomes deterministic.

This document is the long form that used to live in `CLAUDE.md` (moved 2026-09-20). The short, must-not-get-wrong
versions are the path-scoped rules `.claude/rules/kg-memory.md` and `.claude/rules/memory-extraction.md`.
Related designs: `docs/design/kg-cross-user-canonicalization.md` (household sharing, Phase 5),
`docs/design/kg-bitemporal-edges.md`, `docs/design/kg-contact-points.md`, `docs/CIRCLES.md` (the tier model every
path below must respect). Example names in this document are placeholders.

## Schema

All additive on the circles tables. Migrations `pc20260604_struct_mem` + `pc20260604b_kgmp`.

- `kg_entities`
  - `canonical_id` self-FK — NULL = canonical/live; non-NULL = merge tombstone → survivor (mirrors
    `procedural_skills.merged_into_id`).
  - `surface_forms` JSONB — absorbed aliases, GIN `jsonb_path_ops`.
  - `entity_types` JSONB — multi-type superset; the scalar `entity_type` stays the closed-enum primary.
  - `external_id` — column only.
- `kg_relations`: `stated_by_user_id` (who asserted the fact, ≠ owner) + `source_message_id`.
- `conversation_memories`: `subject_entity_id` + `subject_name` (WHO the fact is about).

## Entity resolution

The cascade in `KnowledgeGraphService.resolve_entity`:

exact name → surface-form (jsonb `@>`) → embedding (SAME-TIER only + high threshold, `::halfvec`, name+description) →
create new.

It never folds across tiers or on a weak signal inline; those cases become reconciler proposals.

### PERSON entities skip the embedding-match step

**PERSON entities skip the embedding-match step entirely.** The gate is keyed on the multi-type `seed_types`, so a
person carried as a secondary type is covered too.

Why: people are identified by name (exact + surface-form). A generic meta-description ("Vollständiger Name einer
Person") would otherwise turn a row into a generic-person *centroid* that any bare name folds into — the 127-mention
magnet-hub bug.

- Non-person types keep embedding-match; it salvages OCR/typo variants like Bnn→Bonn.
- The embedding is still computed + stored for persons (it backs retrieval + reconciler dedup); only the inline match
  is suppressed.

### Defense in depth

- `resolve_entity` strips generic descriptions (`is_generic_person_description`, **whole-string** match) from person
  rows before embed/store, so new rows never re-create the centroid.
- `services/kg_demagnetize.py` (+ `bin/demagnetize_person_entities.py`, `--dry-run`/`--apply` with a fail-closed
  pre-mutation audit dump) repairs existing magnet rows by NULLing the generic description and re-embedding name-only.
- The extraction prompt (`prompts/knowledge_graph.yaml`, all 4 variants) requires an entity-specific description or
  empty, never a type-meta-description.

### Conflation tripwire

`services/kg_conflation_monitor.py` (`KG_CONFLATION_MONITOR_ENABLED`, opt-in, read-only): a periodic per-user halfvec
self-join logs + gauges (`renfield_kg_conflation_candidates`) **distinct-name, same-type, same-tier NON-person** pairs
embedding ≥ threshold — a forming magnet in a type where resolve still embedding-matches.

**Persons are excluded** (primary OR multi-type): their names inherently cluster ≥ threshold name-only (measured: two
distinct first names at 0.894) and resolve skips embedding-match for them anyway, so a close person pair can't fold —
flagging it would be permanent noise. Expected 0; never mutates; on-demand via `bin/scan_kg_conflation.py`.

## Merge

**`merge_entities(loser, winner)`** ports the skill-curator merge (FOR UPDATE + the shared
`services/merge_guard.is_already_merged`) and adds entity-specific work:

- reparent `kg_relations` FKs, then re-dedup;
- recompute `circle_tier=LEAST(subject,object)` + atom policy;
- follow `conversation_memories.subject_entity_id`;
- tombstone the loser.

**Invariant: a merge never raises visibility** (survivor tier = MIN).

## Reconciler

`services/kg_reconciler_service.py` (`KG_RECONCILER_ENABLED`, opt-in): a periodic per-user halfvec self-join.
Same-tier high-confidence dupes auto-merge; cross-tier / gray-zone pairs become `kg_merge_proposals` for owner review
(never silently merged).

**Person-guard** — this is what makes it safe to enable, and it mirrors resolve's person embedding-skip. A
person-involving pair (either side person-typed, primary OR `entity_types` contains person) whose names are UNRELATED
is dropped entirely — no merge, no proposal — because distinct person names embed ≥ the candidate threshold by
themselves. `_names_related` = equal or whitespace-token-subset, e.g. "Alice" ⊆ "Alice B.", or a first name ⊆ the same
person's full name. The auto-merge gate re-requires name-relatedness for person pairs (defense in depth behind the
find-time drop), so a detection miss can't silently merge two distinct people.

One exception since 2026-09-21 (#876 field data from a live auth-on graph: the most common person duplicate was two
characters transposed *inside* one token of a four-token name — a subset in neither direction, so the guard left it
with no path at all, and the conflation monitor excludes persons): a **typo pair** — same tokens in the same order
except one, that one differing by a single in-token edit (`_names_near_typo`, OSA distance 1, both spellings ≥ 4
characters) — survives the find-time drop as a **review proposal** with `reason=name_typo`. It is never auto-merged:
`names_related` stays False, so the gate refuses it, and `block_auto_merge` is set. The token minimum is deliberate:
the same data set held six pairs of numbered test accounts differing only in a trailing two-character ordinal —
distinct identities that must stay apart. A cross-tier typo pair is labelled `cross_tier` (the visibility change is
the invariant-bearing fact and drives the card's warning). Since the same change, a proposal the owner **rejected**
is final for the reconciler — the self-join and `_propose` exclude `pending` and `rejected` pairs alike, so a
"maybe two people" verdict is not re-asked every run; the only way back is an explicit admin merge.

**Type-guard** — added 2026-09-24 (#1330) after the xidra queue showed what the embedding cannot see. The reconciler
had no notion of entity TYPE at all; only notes were excluded. A town and the company seated in it are described out
of the same documents, so they embed far above the 0.85 candidate bar: `place "Korschenbroich"` ~ `organization
"X-Idra Systems GmbH"` measured at **0.895**, with eight such pairs pending in xidra and one in the household. The
damage is not one bad row — the review queue groups pairs into connected components, so a single cross-type edge
drags a whole cluster of company spellings into the town, where "fold all" would have merged them. Above 0.95 the
pair would have auto-merged outright: the low-signal brake (then `_name_collision_low_signal`) did not apply once both
sides carry their own description, and a counter-test confirmed the subset case folding automatically without the guard.

The guard mirrors the person-guard's shape: if the two sides' **primary** types disagree (`_types_compatible`), the
pair is dropped — **unless the names are related** (equal or whitespace-token-subset). That is the one shape in which a foreign type means a *mis-typed duplicate* rather than two
different things, and both live graphs hold exactly one: `person "Pontresina"` → `place "Pontresina"` and
`organization "Publikationsplattform"` → `thing "Publikationsplattform der …"`. Those survive as review proposals
(`reason=cross_type`), never auto-merges — which type is right is a human call. An unknown type on either side counts
as compatible: the guard accuses, it never guesses. Note the asymmetry it closes — the inline `resolve_entity` path
has had `match_entity_type` since the bridge (3a below); the reconciler had nothing.

**Why the scalar type and not the superset.** `entity_types` only ever grows: `merge_entities` unions both sides into
the survivor, and every re-mention folds newly observed types in. An overlap test therefore disarms itself with
exactly the usage the guard exists for — approve one legitimate mis-typed-duplicate fold and the survivor claims both
types forever after, matching everything of either kind, invisibly. The scalar `entity_type` is stable: nothing
writes it but an explicit owner edit (`update_entity`). Two consequences fall out. `thing` has to be a **wildcard**
(`_UNTYPED`): `_build_entities` assigns it when the model named no type at all, so treating it as a claim would drop
the commonest duplicate shape in an LLM graph — the same firm extracted once as `thing` and once as `organization`,
names not token-related — with no merge, no proposal and no row the owner could ever find. And the guard must not
cancel the `name_typo` exception: a typo pair is `related=False` by construction, so the drop is conditioned on
`not typo` as well.

Both find-time guards drop silently by design, which is why `ReconcileReport` carries `dropped_cross_type` and
`dropped_person_guard` — `candidates` counts survivors, so without them a guard that is too greedy on some graph
leaves no trace at all. They appear in the pass's log line and in `/reconciler/run`.

**Two limits worth knowing.** The disjointness test runs in Python, *after* the self-join's `ORDER BY similarity
DESC LIMIT` (`cap = max(KG_RECONCILER_MAX_PER_RUN * 2, 2)`, so 100 by default). Every pair the guard eats therefore
consumed a slot in that window, and a genuine duplicate ranked below it is not fetched at all — the guard shrinks the
effective per-run budget. `dropped_cross_type` is the instrument for deciding whether that matters on a given graph;
pushing the test into the SQL predicate (a safe superset, e.g. `a.entity_type = b.entity_type OR … OR the names share
a token`) is the fix if it does. Not done pre-emptively: measure first.

Second, the guard does not re-label what was already there. `find_duplicate_pairs` excludes any pair that already has
a `pending` or `rejected` proposal, so the rows that were queued before the guard landed keep `reason=gray_zone`.
That is an audit-trail fact, not a UI one — the card derives its label from the live types (above), so those rows
still read "different kinds of thing". Nothing re-writes a stored reason; a backfill would be a one-off `UPDATE` and
is deliberately not part of the guard.

**Weak edges never take part in a bulk fold** (#1333). `resolve_cluster` also refuses any pair whose `reason` is in
`KG_MERGE_WEAK_REASONS` — today just `name_typo`, "maybe two different people, one character apart". Two reasons: the
cluster card shows a count and not the two names, so a bulk fold hands exactly the judgement the reconciler refused to
a single click; and one weak edge JOINS two components that were never compared, so the weak claim would carry
everything on both sides of it. Measured on the live household graph 2026-09-24: 11 `name_typo` pairs pending, **six
of them inside a foldable cluster**. The bar reads the persisted `reason`, not `block_auto_merge` — the latter is a
find-time flag on `MergeCandidate` and never reaches the queue, which is why the "review candidate only" promise held
in `_reconcile_pass` and nowhere else.

Refusing the weak EDGE turned out not to be enough, and the adversarial review found why: dropping an edge shrinks
reachability but does not stop both of its endpoints arriving in the survivor through a third entity. A—B weak, A—C
and B—C strong: the component is still {A,B,C}, B folds into A, and `_repoint_after_fold` closes the weak A—B
proposal as `superseded`. The weak claim would have been executed and its row closed while the response still
reported `skipped_weak_edge=1` — the owner told the pair stayed pending, then finding it gone. So a weak pair with
**both endpoints inside the component refuses the whole fold**, with a note naming the two entities; the owner
decides that one pair on its own card and the cluster folds afterwards. Folding it and merely reporting it honestly
was the alternative and was rejected: a merge cannot be taken back, and this is exactly the "maybe two different
people" case.

The same hole sat one guard over and was found by verifying that fix (#1334). `_types_compatible` is deliberately
non-transitive — `thing` is a wildcard, so `organization`~`thing` and `place`~`thing` both pass while
`organization`~`place` does not. A cross-type pair could therefore be a chord too: the fold proceeded through the
`thing` in the middle and `_repoint_after_fold` superseded the cross-type proposal, folding a place into an
organization while reporting `skipped_cross_type=1`. Route-only, because the UI groups on type EQUALITY which IS
transitive — and that is precisely what made it matter, since #1330 built that bar FOR the route. The blocking check
now reads every pairwise-refused pair, not just the weak ones.

Every refusal returns `{"code": …, "pairs": [...], "total": n, "notes": [...]}` (the shape the user-delete guard
uses, #1328) rather than a sentence: a backend string cannot be translated, and the earlier draft put English into a
German UI. `resolve_cluster` has seven refusal codes and the first draft translated exactly the one that had been
complained about, leaving "cluster spans more than one tier", "merge needs a survivor" and four siblings as raw
English — fixing the instance instead of the class. `cluster_has_undecidable_pair` also carries the blocking pairs and
an **uncapped** `total` while `pairs` is capped at three, so the owner is told how many are not listed instead of
being handed three of an unstated number. `notes` rides along for the log and for API consumers that are not the UI.

Known and not fixed: `_repoint_after_fold` rewrites a pair's endpoints but not its `reason`, and since this change
that reason is a gate rather than a label. A re-pointed pair can therefore carry a stale reason in either direction
— over-refusal (harmless) or under-refusal (the hole, reopened for that one pair). Nothing re-evaluates it, because
the self-join excludes pairs with a pending proposal.

`resolve_cluster` carries the same bar as a second invariant next to same-tier (`skipped_cross_type`), and the
frontend's `mergeClusters` refuses to chain components across differing primary types — the same test on the same
field, so view and service agree exactly. That also covers the pairs that were already pending when the guard landed.
Note what follows from that agreement: because the view groups on primary-type EQUALITY, which is transitive, a
cluster it submits can never contain a type-incompatible pair, so `skipped_cross_type` guards the ROUTE (whose
`entity_ids` are caller-supplied) rather than the click path. For the same reason the cluster card names the kind
ONCE, in its header — per row it would be the same string repeated.

Operational details:

- Each pass is serialized per-user by a non-blocking advisory lock (`_RECONCILER_LOCK_NS`); an overlapping run is a
  no-op.
- Each pass first re-embeds up to `KG_RECONCILER_EMBED_BACKFILL_PER_RUN` null-embedding entities (else they stay
  invisible to the self-join). Consequence for any pre-run estimate: a dry-run self-join over `embedding IS NOT NULL`
  sees only rows that already have one and is systematically optimistic (#1329).
- Approving a proposal whose counterpart a concurrent approve already merged closes it as `superseded`, not
  `approved`.
- Scheduler `_schedule_kg_reconciler` (run_at_boot).

Routes — all `KG_VIEW`, scoped to the caller's own graph + per-proposal ownership 404:

- `/api/knowledge-graph/merge-proposals` (GET)
- `…/{id}/approve` (optional `winner_id` survivor override)
- `…/{id}/reject`
- `/reconciler/run`

Frontend: `MergeProposalsSection` + `MergeProposalCard` at the top of `/brain/review` (comparison + survivor toggle +
cross-tier warning + 5s undo toast). A cluster decision can be resolved only in PART — the service leaves visibility-
changing, type-incompatible and unreachable pairs pending on purpose — so the section reads `skipped_*` and `notes`
back and says so, putting the optimistically dismissed cards back. Discarding that payload made a partial refusal
look exactly like a success: the cards vanished and the pairs sat open until the next page load. The card de-emphasises the merge button for cross-tier, `name_typo`, `cross_type`
and any pair whose primary types simply differ, and derives the displayed reason label from the live types when they
differ and the pair is not cross-tier — the rows pending from before the type guard carry `gray_zone` and would
otherwise be labelled "similar but uncertain".

## Memory→KG bridge

Phase 3, `MEMORY_KG_BRIDGE_ENABLED`, opt-in/dark by default (config); switched on in the household since 2026-07-17
(#977, `k8s/configmap.yaml`, together with `MEMORY_SUBSUME_TO_KG`). Closes "Was weiß ich über X" determinism by linking
flat memories to canonical entities. Off = retrieval/extraction byte-identical.

### 3a — `resolve_entity` made bridge-safe

Two additive, backward-compatible params:

- `create_tier` replaces the hardcoded tier-0 for the create path + the same-tier embedding search; the bridge passes
  the source memory's `circle_tier`.
- `match_entity_type` scopes exact-name/surface-form/embedding lookups to the primary `entity_type`, so an "Alice"
  person-fact never links a place of the same name.

Plus a reconciler **same-name gate**: a pair sharing a normalized name with empty/identical descriptions never
auto-merges → review, closing the conflation feedback. #1329 widened it to the **low-signal gate**
(`_embedding_match_low_signal`): the name comparison no longer opens it. An empty or identical description blocks
the auto-merge whatever the names — on xidra "Product A - 1.2.4" had folded into "Product A - 1.2.3", both described
"Ein Release mit Status IN_PROGRESS" — and so do names that differ only in digit-bearing tokens (versions,
ordinals, years), even with distinct descriptions. The first kind stays a `gray_zone` proposal (and bulk-foldable:
"same thing, nothing to tell them apart" is what the cluster view decides at once). The second kind gets its own
reason `name_identifier`, which is in `KG_MERGE_WEAK_REASONS`: a cluster of "Product A - 1.2.x" would otherwise fold
a whole release series in one click. Label precedence `cross_tier` > `cross_type` > `name_typo` > `name_identifier` >
`gray_zone`. The inline `resolve_entity` embedding step refuses the same digit-only difference (shared predicate in
`services/kg_name_signals.py`, a leaf module because the reconciler imports the graph service), so a new release no
longer folds into its predecessor at the 0.85 bar; it is created and proposed. Pairs already pending before #1329
keep `gray_zone` — `_repoint_after_fold` does not rewrite reasons and the self-join skips pending pairs — so the
weakness is ALSO derived from the live names, the way the cross-type bar reads the live types: `resolve_cluster`
counts such a pair as `skipped_weak_edge` (and it triggers the whole-fold refusal), the view's `groupProposals`
never makes it an edge, and the card labels it `name_identifier`. No relabel migration needed; the TS copy of the
rule lives in `src/frontend/src/utils/nameSignals.ts`.

### 3b — the bridge itself

- `ConversationMemoryService._bridge_subject_entity` resolves `fact`/`preference` memory subjects to
  `subject_entity_id` in the **background** extraction path (never the sync turn).
- `services/memory_bridge_backfill.py` (+ `bin/backfill_subject_entity_ids.py`, `--dry-run`/`--commit`) backfills
  existing rows — resolve-or-create at `memory.tier`, per-row atomic create+link, idempotent.

### 3c — retrieval

`memory_retrieval.retrieve` resolves query-named entities (exact word-token + surface-form, no LLM) and **unions**
their `subject_entity_id` memories into the embedding hits (similarity floor, own
`MEMORY_RETRIEVAL_SUBJECT_UNION_LIMIT`, `canonical_id` tombstone-chase, deduped) — **through the same `circle_sql`
filter** as the embedding branch (no second unfiltered path).

`GET /api/memory/by-subject/{entity_id}` (circle-filtered) backs the `/wissen` entity drawer's "Erinnerungen über
diesen Knoten"; `subject_name`/`subject_entity_id` ride on `MemoryResponse`.

## Subsume

`MEMORY_SUBSUME_TO_KG` (opt-in, aggressive): when on, decomposable `fact` memories with a subject are not stored flat
at all (they live in the KG); preferences/instructions/context stay flat.

### Per-(subject, turn) recall-loss fix (2026-06-16)

The memory- and KG-extractors were uncoordinated, so a state/attribute fact whose object isn't a named entity ("Alice
ist müde") was subsumed but produced no KG relation → silent loss.

When subsume is active the turn producer now runs ONE ordered **background** coroutine
(`services/turn_extraction.extract_structured_background`, re-exported as
`chat_handler._extract_structured_background`; spawned after the `done` frame — never delays the turn):

1. the `post_message` hooks run FIRST;
2. `kg_post_message_hook` populates a shared `captured_subjects` set with the subject names of the relations it
   actually saved this turn (KG extraction runs exactly once — no double-extract);
3. memory extraction runs with that set as `captured_kg_subjects`.

`ConversationMemoryService._should_subsume_fact` makes that per-turn set the PRIMARY subsume gate: a fact is dropped
only if its subject was captured this turn. `_subject_is_kg_representable` (the old subject-level proxy,
`MEMORY_SUBSUME_REQUIRE_KG_RELATION`) remains a fallback only for uncoordinated callers
(`captured_kg_subjects is None`). This closes the **cross-turn** residual the proxy missed (it keyed on PRIOR
relations; this keys on THIS turn's capture).

**NOT truly per-fact:** the signal is subject NAMES, not (subject, object) pairs. A single turn with two facts about
the same subject — one entity-object (relation saved) + one state/attribute (no relation) — still subsumes the state
fact. That is a narrower same-turn-same-subject residual, measured by the `mixed-same-subject-*` eval case.

Subsume off → coordination off, two independent tasks (legacy, byte-identical).

Eval `bin/run_subsume_recall_loss_eval.py --perfact`: single-fact cases LOST=0 (was 50% capture under the unguarded
surface); the same-turn-multi-fact-same-subject case still loses the state fact (documented).

**Still single-user only** — name-based capture + cross-user subject resolution/tier reach are unaddressed (see
`TODOS.md`).

## Graph expansion

Phase 4 — multi-hop retrieval, `GRAPH_EXPANSION_ENABLED`, opt-in/dark. Off = `query` byte-identical.

`services/graph_expansion.py::expand_fused` runs **post-RRF** in `PolymorphicAtomStore.query`. It takes the fused
`AtomMatch` list, finds the top `kg_node` pivots and walks `kg_relations` 1-`GRAPH_EXPANSION_MAX_HOPS` hops:

- **level-synchronous BFS** → correct min-hop distance;
- `kg_entities_circles_filter` per hop;
- per-hop frontier cap;
- **leak-safe `kg_edge`s** only when both endpoints are accessible;
- decay = pivot/(1+hop);
- cap `GRAPH_EXPANSION_MAX_EXPANDED`.

It appends provenance-marked (`payload.expanded`+`hop`) neighbour atoms, re-sorted, capped.

It is a single seam (no double-work, decay survives). The rebuild after the per-module MVP was re-deferred by
`/plan-eng-review`; the MVP is parked on `feature/structured-memory-phase4-subsume`.

~~Follow-up (`TODOS.md`)~~ **DONE (#874 via #1196):** `get_relevant_context` now runs through the same `expand_fused`
seam (`kg_retrieval.py`, "Phase 4: graph expansion"), so `internal.knowledge_search` benefits too. Original wording:
route the agent string path `get_relevant_context` onto the fused path so
`internal.knowledge_search` benefits too.

The pre-existing unfiltered `name_map` endpoint-name leak in `get_relevant_atoms`/`get_relevant_context` was fixed
2026-06-06 — both now route endpoint-name resolution through the shared `KGRetrieval._resolve_entity_names` →
`kg_entities_circles_filter`, "?" on miss, mirroring `kg_graph_service.focus`.

## Spoken turns feed the same extractors

`services/turn_extraction.py`.

Memory + KG extraction used to live INLINE in `chat_handler`, so only the BROWSER ever produced knowledge: a satellite
turn was transcribed, answered and persisted (`ollama.save_message` + a 5-exchange in-memory history) but ran neither
the `post_message` hooks nor memory extraction — anything said out loud was forgotten while the same sentence typed
was remembered.

The two coroutines plus the spawn/skip policy now live in `services/turn_extraction.py`:
`extract_memories_background` / `extract_structured_background` / `spawn_memory_extraction` /
`spawn_post_message_hooks`. `chat_handler` re-exports the two coroutines under their historical private names, so the
browser path is unchanged. `satellite_handler._spawn_satellite_extraction` calls the SAME seam right after the turn is
persisted — fire-and-forget, so the TTS is never delayed, and every failure is swallowed.

- ONE skip policy for both producers: memory flags off / empty answer / `action_success is False` → nothing scheduled.
  Since #1367 an agent turn can carry `False` as well (a tool reporting its failure inside its own payload used to be
  stored as a success), so the skip is no longer effectively intent-path-only.
- `TurnExtractionSpawn.owns_post_message` keeps KG extraction at exactly once per turn when subsume coordination is
  active.
- **Privacy boundary: a spoken turn is extracted ONLY when the speaker was recognized** — `sat_user_id` (Speaker →
  User via the `User.speaker_id` FK). `None` ⇒ no memory extraction AND no `post_message` hooks, because an
  unattributed voice in the room must not become somebody's memory.
- **Persistence boundary:** a turn that was never persisted (no conversation `session_id` — the same condition the
  message-save block is gated on) is skipped as well, so extraction can never produce memories attached to no
  conversation.
- Deliberate and unflagged (no kill-switch): on by default once deployed.

## The conflation fix (D9)

Memory extraction now binds each fact to a `subject_name`, retrieval carries it, and the injected context is
subject-tagged (`- [FACT · <name>] …`) so the LLM cannot conflate facts about different people.

The tag alone did not stop the model from reading a tagged name as the USER's (#1692: a dunning letter's
recipient became the user's name, 25/30 replies on the live agent model). The section therefore names the asker
from the ACCOUNT (`memory_speaker_line`, never from a memory) and states that a named line is about that person:
0/30. Rewording without the anchor still left 15/30. When retrieval finds no memory at all, the anchor is
injected anyway (2026-12-04: on xidra, where the user had no memories, the agent could not name the user).

The anchor without memories is never a bare line (#1799, reported as reva#379). #1707 first emitted it alone, and
in the agent step prompt `{memory_context}` stands right after the last `</tool_result>` — a lone sentence there,
without a heading, reads like part of the tool output or a new instruction. Reva measured on qwen3.6 with an A/B
replay that differed only in that line: 20/20 short summaries became 18/20 numbered lists, median ~20× longer;
removing only the standalone occurrence restored 10/10 summaries. The line now sits under its own heading
(`chat.memory_speaker_section`: "BENUTZER (aus dem Benutzerkonto):" / "USER (from the user account):"). With
memories nothing changed — the anchor stays inside `memory_context_section`. At the same time the
`list_my_memories` rule in `agent.yaml` (de) stopped substituting `{memory_context}` into its sentence (which
rendered the whole block a second time, mid-rule) and names "den Erinnerungsblock" in words. The en agent prompt
had no counterpart to that rule at all; it now names "the automatically injected memory block (MEMORIES)".
`tests/backend/test_prompt_context_blocks.py` holds the class: every block-valued placeholder of every prompt
catalogue stands alone on its line.

Italian and French turns get the memory keys in the default language (de unless `DEFAULT_LANGUAGE=en`), on
purpose. The prompt catalogues carry only `de` and `en` (`prompt_manager.SUPPORTED_LANGUAGES`); an it/fr turn
falls back for EVERY prompt, the agent prompt included. The rule names the block's heading in words
("ERINNERUNGEN" / "MEMORIES"), so translating only the memory keys would leave the German rule pointing at a
"RICORDI" block that is not in the prompt. it/fr memory headings come with an it/fr agent prompt or not at all;
the test pins, for de/en/it/fr, that the heading the rule names is the heading the block carries.

A synthetic replay (invented ticket list, 284 total, 100 shown; invented user; no memories; qwen3.6,
temperature 0.1, 10 runs per cell) did NOT reproduce Reva's direction — it showed the opposite flip, which
confirms the line as a FORM switch but not the list effect itself. "Welche Tickets sind … offen?": before #1707
10/10 long lists (≈87–100 items, ≈5 000 chars); bare line 10/10 short 10-item lists (≈900 chars); headed block
9/10 back to the long list (≈5 400 chars). An open "Wie steht es um …?" stayed a summary in every variant.
Moving the whole memory block above the task (also tried) changed the form more than the bare line did (9/10
one-paragraph summary instead of the list) and was not taken.

### The name only when the turn needs it (#1801, reported as reva#379)

Reva re-measured after #1800 (qwen3.6, 20 runs per variant, a real request shape): before #1707 median
3 414 characters, bare line 542, headed block 573 — and every answer opened with "Hallo <Vorname>,". A morning
capture had gone the other way (~20× longer). The name's mere presence changed the answer shape, in a direction
set by the data. So the account name now goes in only where it is needed:

- **memories present → always**, the disambiguation of #1692;
- **no memories → only for a question about the user's own name** (`chat_handler._asks_for_own_name`), under the
  `memory_speaker_section` heading of #1799;
- everything else gets no name at all.

The decision is two signals in one message — a first-person word and a naming word, de/en/it/fr — and is
deliberately biased towards a hit: a false hit ("Wie heißt mein Zahnarzt?") restores the pre-#1801 state, a miss
leaves the name unknown on an account without memories. The signals checked first did not work: the role router has
no "about me" class, nothing in the code handled a name question, and embedding similarity to the anchor line
(qwen3-embedding, cosine) could not separate "Wie heiße ich?" (0.52) from "Hallo" (0.53) or "Wie heißt meine Frau?"
(0.53).

Measured A/B (synthetic: invented user, tickets 284 total / 100 shown, invoices, memories; real
`_retrieve_memory_context` + `AgentService._build_agent_prompt`; qwen3.6, temperature 0.1, top_p 0.2, 10–12 runs
per cell). "long" = answer over 2 000 characters (the 100-item list instead of a short one):

| case | baseline (pre-#1707) | main (#1800) | (2) instruction only |
|---|---|---|---|
| 100/284 tickets, "Welche … offen?" | 6/11 long, greet 0 | 9/11 long, greet 11/11 | 11/11 long, greet 0 |
| 100/284 invoices | 10/12 long, greet 0 | 9/12 long, greet 12/12 | 8/11 long, greet 0 |
| 100/284 tickets, "Wie steht es …?" | median 468 chars | 408, greet 11/11 | 611 |
| 4 tickets / 3 invoices | greet 0 | greet 11/11 each | greet 0 |
| "Wie heiße ich?", no memories | 0/11 correct | 11/11 | 11/11 |

Option (1), and (3) on these cases, renders byte-identical prompts to the baseline for every data turn and to main
for the name question (checked by diffing the rendered requests) — it IS the baseline there, which neither the
heading nor an instruction achieved. The instruction of option (2) ("dient nur der Zuordnung: nicht mit Namen
begrüßen, ansprechen, Form nicht ändern") removed the greeting but not the shape shift, and next to the anchor it
broke the anchor itself: with memories "Wie heiße ich?" became the other person's name 5/5, and a shorter
no-greeting sentence made the model refuse to say the name ("ich soll dich nicht mit Namen ansprechen"). No
instruction stands next to the name.

The same measurement showed that the **#1692 case was no longer at zero on qwen3.6**: with "[FACT · Carlos Ruiz]
Name ist Carlos Ruiz" among the memories, "Wie heiße ich?" got the other name 10/10 with tools listed in the agent
prompt and 3–4/10 without (main, two rounds). The section therefore names the anchor BEFORE the memory lines and
says a named line is about that person "auch wenn dort 'Name ist …' steht": 0/10 and 0/10 in two rounds; "Auf wen
ist die Mahnung ausgestellt, und ist das mein Name?" stays 10/10 correct. The clause alone, the clause plus "(aus
dem Benutzerkonto)", or the new last line alone each left 10/10 confusions with tools; the anchor order was only
measured together with the clause. The last line of the section, "Nutze diese Erinnerungen um
personalisierter zu antworten", was what brought the greeting into memory turns (4-ticket answer: 10/10 "Hallo
<Vorname>,"); "Nutze diese Erinnerungen, wo sie zur Frage passen" — 0/10, with the long-list share unchanged
(8/10 against 9/10). A reply to "Hallo, wie geht's?" still greets by name, as before #1707.

Extraction also emits multi-type entities + tastes-as-relations and records `stated_by`.

KG-extraction eval: `bin/run_kg_extraction_eval.py` + `tests/eval/kg_extraction_eval.yaml`.
