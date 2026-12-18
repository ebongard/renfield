---
paths:
  - "src/backend/services/conversation_memory_service.py"
  - "src/backend/services/turn_extraction.py"
  - "src/backend/services/memory_*.py"
---
# Memory extraction, Memory→KG bridge, subsume, spoken turns

Loaded only when a memory service file is read. Entity resolution/merge/reconciler lives in `kg-memory.md`.
Long form: `docs/design/structured-memory.md`, `docs/CIRCLES.md`.

## Subject attribution (D9)
Each extracted fact is bound to a `subject_name` (`conversation_memories.subject_entity_id` + `subject_name`);
retrieval carries it and the injected context is subject-tagged (`- [FACT · <name>] …`) so facts about different
people cannot conflate. Do not drop the tag from the context builder. `subject_name`/`subject_entity_id` ride on
`MemoryResponse`.
🛑 The tag alone does not stop the model from taking a tagged name as the USER's: the section names the asker from
the ACCOUNT (`memory_speaker_line`, `chat_handler._memory_speaker_name`, sanitised) and says a named line is about
that person. 2026-11-30 a dunning letter's recipient became the user's name — old header 25/30 replies, wording
alone still 15/30, wording + anchor 0/30 (live agent model). Never derive the anchor from a memory.
🛑 The name goes in ONLY when the turn needs it (#1801): with memories always, and BEFORE the memory lines (after
them qwen3.6 took the named line again, 10/10 with tools); without memories only for a question about the user's own
name (`_asks_for_own_name`, biased towards a hit), then under `memory_speaker_section` (#1799), never bare.
Anywhere else the name changed the answer — greeting by name, list length in a data-set direction (reva#379).
🛑 No instruction next to the anchor ("nur zur Zuordnung", "nicht mit Namen ansprechen"): it broke the anchor
(other name 5/5) or the name question (refused). Design + A/B numbers: `docs/design/structured-memory.md`.
🛑 The `list_my_memories` rule (agent.yaml, de AND en) names the block heading in words. No it/fr variant of the
memory keys alone: it/fr fall back to the default language for every prompt, so the heading must too.

## Memory→KG bridge (`MEMORY_KG_BRIDGE_ENABLED`, dark; off = byte-identical)
- `ConversationMemoryService._bridge_subject_entity` runs in the **BACKGROUND** extraction path, never the sync turn.
  Only `fact`/`preference` subjects are bridged.
- It calls `resolve_entity` with `create_tier` = the memory's `circle_tier` (never the hardcoded tier 0) and
  `match_entity_type` (a person-fact must not link a same-named place).
- Backfill `services/memory_bridge_backfill.py` / `bin/backfill_subject_entity_ids.py` (`--dry-run`/`--commit`):
  resolve-or-create at `memory.tier`, per-row atomic create+link, idempotent.
- **Subject-union retrieval** (`memory_retrieval.retrieve`): query-named entities (exact word-token + surface-form, no
  LLM) → their `subject_entity_id` memories are unioned into the embedding hits **through the SAME `circle_sql`
  filter** — no second unfiltered path. Chase `canonical_id` tombstones; own cap
  `MEMORY_RETRIEVAL_SUBJECT_UNION_LIMIT`. `GET /api/memory/by-subject/{entity_id}` is circle-filtered too.

## Subsume (`MEMORY_SUBSUME_TO_KG`, dark, aggressive)
Decomposable `fact` memories with a subject are NOT stored flat; preferences/instructions/context stay flat.
- Coordination: ONE ordered background coroutine `services/turn_extraction.extract_structured_background` (after the
  `done` frame). The `post_message` hooks run **FIRST**; `kg_post_message_hook` fills `captured_subjects` with the
  subjects of relations it actually saved; KG extraction runs **exactly once**; then memory extraction gets the set
  as `captured_kg_subjects`.
- `_should_subsume_fact`: the per-turn `captured_kg_subjects` set is the **PRIMARY** gate. `_subject_is_kg_representable`
  (`MEMORY_SUBSUME_REQUIRE_KG_RELATION`, default on) is ONLY a fallback for uncoordinated callers
  (`captured_kg_subjects is None`).
- **NOT truly per-fact** — the signal is the subject, not (subject, object). Two facts about one subject in one turn
  (one relation saved, one state/attribute) still lose the state fact: the documented residual
  (`mixed-same-subject-*` case in `bin/run_subsume_recall_loss_eval.py --perfact`). No per-fact guarantee.
- **Per ASKER since auth-on §8.2 (P0 Nr. 7).** Subsume DROPS a memory, and memories have no second copy, so the
  "the KG already holds it" claim must be about the ASKER's graph:
  - the captured set is keyed `(name, entity_id, owner_user_id)` — a NAME cannot say which same-named person a
    relation was about, so `_should_subsume_fact` resolves its own subject and compares **entity ids**;
  - `_resolve_subject_entity_id` is the ONE resolver for both gates: per asker through `kg_entities_circles_filter`.
    It replaced `user_id == asker OR user_id IS NULL`, whose ownerless half matched the auth-off era's legacy
    entities for everyone — one user's relation dropped another user's fact;
  - **resolution follows REACH, the relation proof stays OWNER-bound.** A housemate's tier-2 entity is the node the
    asker means, but only the asker's own relation may retire their memory: otherwise the housemate narrowing their
    tier becomes this user's data loss. Auth off keeps the legacy predicate exactly.
  - the **v2 path has the same gate** (it had none, BL-0421): `MemoryOp.subject` is optional — no subject means keep
    flat, so a model that omits it costs a duplicate, never a memory.
- **A startup validator refuses `MEMORY_SUBSUME_TO_KG=true` together with `AUTH_ENABLED=true`** (`assert_subsume_is_single_user`).
  Dated gate, not an invariant: the household turns subsume OFF at the cutover and back on deliberately afterwards.
  Remove it then.
- Subsume off → coordination off, two independent tasks (legacy).

## Spoken turns (`services/turn_extraction.py`) — deliberately UNFLAGGED, no kill-switch
- Both producers (browser `chat_handler`, `satellite_handler._spawn_satellite_extraction`) go through the same seam:
  `spawn_memory_extraction` / `spawn_post_message_hooks`. **ONE skip policy:** memory flags off / empty answer /
  `action_success is False` → nothing scheduled. Do not fork a second policy per producer. Since #1367 an AGENT turn
  can be `False` too (a tool that reported its failure in its own payload), so this skip now really fires there.
- `TurnExtractionSpawn.owns_post_message` keeps KG extraction at exactly once per turn under subsume coordination.
- **Privacy boundary:** a spoken turn is extracted ONLY when the speaker was recognized (`sat_user_id`). `None` ⇒ no
  memory extraction AND no `post_message` hooks — an unattributed voice must not become somebody's memory.
- **Never extract an unpersisted turn** (no conversation `session_id`, same gate as `ollama.save_message`).
- Fire-and-forget after the turn is persisted: TTS is never delayed, every failure is swallowed.
- `chat_handler` re-exports `extract_memories_background` / `extract_structured_background` under their historical
  private names — keep the re-exports when moving code.

## Writes are ownership-gated (long form in `circles.md`)
UPDATE/DELETE targets come from an LLM-supplied `target_id`; `validate_against_candidates` checks MEMBERSHIP only.
The apply layer scopes by `user_id == asker_id` (`_extraction_target_owned`) and REFUSES a turn with no identity
while auth is on (`_identity_scoped_write_denied`). Test: `tests/backend/test_memory_ownership_guard.py`.
