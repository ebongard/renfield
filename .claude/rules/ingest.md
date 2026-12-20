---
paths:
  - "src/backend/services/folder_ingest*.py"
  - "src/backend/services/paperless_reconciler.py"
  - "src/backend/services/folder_ingest_paperless.py"
  - "src/backend/services/email_ingest*"
  - "src/backend/api/routes/email_ingest*.py"
  - "src/backend/api/routes/folder_ingest*.py"
---
# Folder + email auto-ingest, Paperless filing

Loaded only when a folder/email-ingest or Paperless-filing file is read.
Long form: `docs/FOLDER_INGEST.md`, `docs/EMAIL_INGEST.md`.

## Shape (both producers)
- The MCP **PUSHES** over REST: filesystem MCP → `POST /api/folder-ingest/document` (`FOLDER_INGEST_ENABLED`),
  `renfield-mcp-email-ingest` → `POST /api/email-ingest/document` (`EMAIL_INGEST_ENABLED`). **No backend mounts, no
  polling** (mail is detected via IMAP IDLE). SMB/local and IMAP credentials live in the dedicated MCP deployments,
  never in the backend.
- Both routes converge on the `folder_ingest.ingest_document` bridge (dedup / owner+tier / Paperless / enqueue). The
  scanner, PDF-split children and meeting transcripts re-enter through the same seam — do not
  add a second ingest path.
- The push route uses the higher `API_RATE_LIMIT_INGEST`. The filesystem MCP bounds its own fan-out
  (`FILES_MAX_CONCURRENT_PUSHES`) and re-reconciles on backend recovery (`FILES_HEALTH_POLL_SECONDS`).
- 🛑 A pushed file's name is content: log it only via `logged_content`, an exception only via
  `error_text_without_content` (it cuts an `OSError` to errno + reason, its `str()` ends in the path) — #1835.

## Paperless filing is decoupled (Design Z)
- The push only stamps `documents.paperless_state='pending'` and returns; `services/paperless_reconciler.py` files
  pending+completed docs out of band. **The push NEVER awaits the Paperless round-trip on a pooled DB connection** —
  a watch-folder backlog exhausts the pool that way.
- **The filing leg is idempotent.** The Paperless consume `task_id` is persisted on `documents.paperless_task_id`
  (migration `pc20260825`) **BEFORE** the await; a retry **RE-POLLS** that task (`await_consume_result`) and never
  re-uploads — a consume that outlives the await window must not create a duplicate copy.
- Only success / duplicate / failure are terminal. A pending/error re-poll keeps the `task_id` and never re-uploads.
  Never clear a live `pending` task_id.
- Two timeouts, not interchangeable: the initial fire-and-forget hook keeps the full `paperless_consume_timeout_s`
  (300 s); the sequential-worker refile uses the short `paperless_refile_poll_timeout_s` (30 s) so it cannot
  head-of-line-block ingest.
- Re-polled docs skip the post-consume `created_date` PATCH → repaired by
  `bin/backfill_paperless_metadata.py --mode created-date` (dry run unless `--commit`; source
  `documents.document_date`; patches ONLY where Paperless `created` still equals `added`; paced below the MCP's
  60/min, capped, resumable via `--after-pid`; prints counts/ids only).

## One inbox per person
- The KB owner reaches EVERY document in the KB (`circle_sql` owner branch), and all clients default to `Eingang`.
  So ingest resolves its KB by (name, owner) via `ingest_common.get_or_create_owned_kb` and creates it for exactly
  the document's owner — never file into a KB owned by someone else.
- `knowledge_bases` is unique on (name, owner_id) NULLS NOT DISTINCT (`pc20261031_kb_name_per_owner`): a name can
  repeat, so a by-name lookup with `scalar_one_or_none()` now raises — scope it by owner, never "take the oldest".
- The helper is race-safe: INSERT in a SAVEPOINT, a violation of exactly `uq_knowledge_bases_name_owner` → re-select
  the winner's row; any other IntegrityError propagates. Never wrap it in a bare `except IntegrityError`.
- 🛑 Chat uploads and meeting transcripts too: KB per uploader / meeting owner. An OWNERLESS shared KB is no fix — the
  tier-reach branch keys on `kb.owner_id` (NULL → nobody). Pre-deploy SQL + consequences: `docs/CIRCLES.md`.

- 🛑 A configured owner that is no user fails CLOSED (`UnknownOwnerError` → `failed`/`unknown_owner`, #1832); "" =
  ownerless ONLY with auth off. Auth on (`resolve_ingest_owner`, #1850): addressee rule on → the admin account is
  the PROVISIONAL owner + admin grant at creation (`grant_admins=True`); rule off or no admin → `NoOwnerError` →
  `failed`/`no_owner`. Never an admin fallback without the rule. Report `refused.detail`, never a hard-coded string.
  `INGEST_ADDRESSEE_OWNERSHIP_ENABLED`: code default off, ON in BOTH instances' ConfigMaps since #1850.
- The credential owner is PROVISIONAL with `INGEST_ADDRESSEE_OWNERSHIP_ENABLED` (#1850): after Schicht A,
  `services/document_addressee.py` gives the document to its addressee (exact first+last name OR an admin-maintained
  `users.addressee_aliases` entry; "Familie X" ONLY as an alias, never from a surname). No match / ambiguous: an
  EXPLICIT credential/mailbox owner keeps it, only an ownerless credential's → the admin account (a person, never a
  device account); every admin via `atom_permission_grants`. Ambiguous also opens a `document_addressee_reviews` row
  resolved on `/brain/review` (the decision is what a re-run follows; a resolution always re-derives). 🛑 A document
  the rule never placed (`addressee_owner_id` NULL) moves only while still in an ingest inbox, else `kept_manual`.
  With the rule on both bridges dedup a re-delivery across inboxes (`auto_ingested_duplicate`); mail rows carry
  `source='email_ingest'`. `target_duplicate` → stays, addressee granted,
  `addressee_hold` stops retries. Owner changes only via `AtomService.rehome_document`. 🛑 Never log a matched name.
- 🛑 With the rule on, the hook ORDER is the guarantee that derived data lands with the right owner: Schicht A →
  addressee → KG → contact points (own hook). A move outside the chain re-derives (`rederive_document`). PDF-split
  children get the admin grant at creation (`split_children_get_admin_grant`). Long form: `docs/CIRCLES.md`.
- A stale `pending` row (lost enqueue) is re-enqueued on RETRY: Redis claim + `FOR UPDATE` re-check (#1836, `ingest_requeue`).

## Email sphere routing is SERVER-authoritative
- The backend maps `mailbox_id` → owner/tier/kb. Never accept owner, tier or KB from the push payload — a leaked push
  token must not be able to escalate tier.
- Watcher (separate repo): two IMAP connections (IDLE + command); on a disconnect reset **BOTH** (`v0.1.1`+) —
  resetting only the IDLE one wedges it after a server `BYE timeout` and mail detection stops silently.
