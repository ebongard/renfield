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

Invariants and traps only. Long form + history: `docs/FOLDER_INGEST.md`, `docs/EMAIL_INGEST.md`,
addressee rule `docs/CIRCLES.md` → *Addressee ownership*.

## Shape (both producers)
- The MCPs **PUSH** over REST (`POST /api/folder-ingest/document`, `POST /api/email-ingest/document`). **No backend
  mounts, no polling**; SMB/IMAP credentials live in the dedicated MCP deployments, never in the backend.
- Everything converges on the `folder_ingest.ingest_document` bridge (dedup / owner+tier / Paperless / enqueue),
  also the scanner, PDF-split children, fax and meeting transcripts — never add a second ingest path.
- 🛑 XML (`E_INVOICE_ENABLED`): only by CONTENT (`e_invoice.py`), never via `ALLOWED_EXTENSIONS`, never to Paperless.
- 🛑 A pushed file's name is content: `logged_content`; exceptions: `error_text_without_content` (#1835).
- A stale `pending` row (lost enqueue) is re-enqueued on RETRY: Redis claim + `FOR UPDATE` re-check (#1836).

## Paperless filing is decoupled (Design Z)
- The push only stamps `paperless_state='pending'`; `paperless_reconciler` files out of band. **The push NEVER
  awaits the Paperless round-trip on a pooled DB connection** — a backlog exhausts the pool.
- **The leg is idempotent:** the consume `task_id` is persisted BEFORE the await; a retry RE-POLLS it and never
  re-uploads. Only success / duplicate / failure are terminal; never clear a live `pending` task_id.
- Two timeouts: initial hook `paperless_consume_timeout_s` (300 s), refile `paperless_refile_poll_timeout_s` (30 s).
- 🛑 Paperless `checksum` = MD5 of the stored file (`_resolve_paperless_id_by_file`), never the SHA-256 `file_hash`.

## One inbox per person
- Ingest resolves its KB by (name, owner) via `ingest_common.get_or_create_owned_kb`, created for exactly the
  document's owner — never file into someone else's KB (the KB owner reaches every document in it).
- `knowledge_bases` is unique on (name, owner_id) NULLS NOT DISTINCT: a by-name lookup must be scoped by owner.
  The helper is race-safe (SAVEPOINT, re-select on exactly `uq_knowledge_bases_name_owner`); never wrap it in a
  bare `except IntegrityError`.
- 🛑 An OWNERLESS shared KB is no fix for chat uploads / meeting transcripts — the tier branch keys on `kb.owner_id`.

## Owner (#1832, #1850)
- 🛑 A configured owner that is no user fails CLOSED (`failed`/`unknown_owner`). "" = ownerless ONLY with auth off.
  Auth on: rule on → the admin account is the PROVISIONAL owner + admin grant at creation; rule off → `no_owner`.
  Never an admin fallback without the rule. Report `refused.detail`, never a hard-coded string.
- `INGEST_ADDRESSEE_OWNERSHIP_ENABLED` (code default off, ON in both ConfigMaps): after Schicht A the addressee
  (exact name or admin alias, never fuzzy, "Familie X" only as alias) owns it. No match / ambiguous → the
  DELIVERING owner (`documents.ingest_owner_id`) keeps it if configured explicitly, else the admin account (a
  person, never a device); ambiguous also opens a review. Every admin via `atom_permission_grants`.
- 🛑 Owner changes only via `AtomService.rehome_document`; a move drops `origin IS NULL` grants. A row the rule
  never placed moves only while still in an ingest inbox, else `kept_manual`. Never log a matched name.
  Addressee already holds the file → it stays, she gets a grant, `addressee_hold` stops retries.
- 🛑 Cross-inbox dedup (`auto_ingested_duplicate`, rule on) answers DUPLICATE only for a document the DELIVERING
  owner already reaches or delivered before (`ingest_owner_id`) — anyone else's copy stays a CREATE. Auth off: any.
- 🛑 With the rule on, the hook ORDER puts derived data with the right owner: Schicht A → addressee → KG → contact
  points. A move outside the chain re-derives (`rederive_document`); a review resolution always does.
- Mailed documents carry `source='email_ingest'` from creation (also with the rule off; PDF-split children inherit
  it). Readers of `source` compare to `folder_ingest` only, plus `AUTO_INGEST_SQL`.

## Email sphere routing is SERVER-authoritative
- The backend maps `mailbox_id` → owner/tier/kb. Never accept owner, tier or KB from the push payload.
- Watcher: two IMAP connections; on a disconnect reset **BOTH** (`v0.1.1`+), else it wedges silently.
