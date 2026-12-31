# Folder Auto-Ingest

Drop a file into a watched folder → it is ingested into the knowledge base **and**
Paperless automatically, for local, SMB, and NFS shares.

> **Status.** SHIPPED + DEPLOYED. Backend push/health/token routes, completion-aware dedup, owner/tier filing, and
> the **async Paperless reconciler** are live; the dedicated `renfield-mcp-filesystem`
> server that watches the shares and pushes files runs as its own deployment
> (`filesystem-mcp` image). Files also still reach the backend via a manual `POST`.

## Architecture

```
renfield-mcp-filesystem (dedicated, owns share access — NOT the backend)
  • watches roots, acts on a settled NEW file (create-only)
  • on a settled file → HTTP multipart PUSH to the backend (Bearer)
  • moves the file by the 4-state response: ingested|duplicate → processed/ ;
                                            retry → leave in inbox ; failed → failed/
        │  POST /api/folder-ingest/document   [multipart: file + metadata json]
        ▼
backend  services/folder_ingest.py  (shared bridge)
  persist a recovery byte copy → dedup vs the Document row → race-safe create +
  stamp paperless_state='pending' → enqueue on the Redis doc stream → respond 4-state
        ▼
  document worker (async): OCR / chunk / embed + KG / Schicht-A hooks
        + paperless_filing_hook: files the completed doc into Paperless
        ▼
  paperless_reconciler (backend, periodic): re-enqueues pending+completed stragglers
  as `paperless_refile` worker tasks, and links `done` docs still missing their
  Paperless id (MD5 lookup)
```

**Paperless is decoupled from the request (Design Z).** The push never performs the
Paperless upload/consume round-trip — it only stamps `paperless_state='pending'` and
returns. The document worker files the doc after processing (`services/paperless_filing_hook.py`,
reusing its own Docling OCR); a periodic backend reconciler (`services/paperless_reconciler.py`)
re-enqueues docs still `pending` after `completed` as `paperless_refile` worker tasks
(`PAPERLESS_RECONCILER_BATCH` per tick, after a grace window) — the backend itself runs no
Docling (the earlier in-backend leg exceeded the pod's memory limit). This
avoids holding a pooled DB connection across a multi-second external wait — the
inline leg did, and a watch-folder backlog exhausted the pool and stalled the API
(the 2026-07-01 outage). `'pending'` doubles as the provenance marker: interactive
KB uploads stay `NULL` and are never filed.

**Hard constraints:** the network shares are **never mounted into the backend** (the
MCP is the sole access boundary), and there is **no polling and no WebSocket** — the
MCP pushes over REST the instant it detects a settled new file.

## Enable it

1. Set the config (see `docs/ENVIRONMENT_VARIABLES.md` → *Folder Auto-Ingest*):

   ```bash
   FOLDER_INGEST_ENABLED=true
   FOLDER_INGEST_KB_NAME=Eingang          # target inbox name (auto-created per owner)
   FOLDER_INGEST_TARGET_USER=             # owner of auto-filed docs (empty → admin/first user)
   FOLDER_INGEST_DEFAULT_TIER=0           # circle tier at create (0=self … 4=public)
   FOLDER_INGEST_TO_PAPERLESS=true
   ```

2. Mint the Bearer token (admin, `settings.manage`). The token lives in `SystemSetting`,
   not `.env`, so it is revocable without a redeploy:

   ```bash
   curl -X POST https://<host>/api/folder-ingest/token \
        -H "Authorization: Bearer <your-admin-jwt>"
   # → {"token": "…"}   # store this in the filesystem MCP's secret
   ```

3. Point the filesystem MCP at the backend (`RENFIELD_URL` + the token) and at the
   shares to watch. (MCP setup ships with that server.)

## The 4-state response contract

The push response body's `status` is load-bearing — the MCP moves the source file by
it. **`ingested` means *enqueued*, not OCR'd.** All four are HTTP 200.

| `status`    | meaning                                                        | MCP action               |
|-------------|----------------------------------------------------------------|--------------------------|
| `ingested`  | new row created + enqueued (+ stamped `paperless_state='pending'`) | move → `processed/`      |
| `duplicate` | row exists + completed (Paperless filed out of band by the reconciler) | move → `processed/`      |
| `retry`     | worker down, or row pending/processing (`detail: requeued` when a stale `pending` row was re-enqueued, #1836) | **leave in inbox**, re-push |
| `failed`    | terminal reject (bad ext, empty, oversize, malformed metadata, `unknown_owner`, `xml_*`) | move → `failed/`         |

Transport-level outcomes use status codes the MCP maps separately:

| code      | meaning                                              | MCP action                       |
|-----------|------------------------------------------------------|----------------------------------|
| `401`/`403` | missing / wrong token                              | **fatal config error** — stop, don't move |
| `503`     | feature disabled (`reason: feature_disabled`) or worker down (`reason: worker_unavailable`) | retry |

Every response (and 4-state body) carries `contract_version`; the MCP sends its own
version in the `X-Folder-Ingest-Contract` request header. A mismatch is logged as a
skew WARNING but processed leniently (the request shape is backward-compatible).

## Health handshake

The MCP pings `GET /api/folder-ingest/health` (same Bearer token) on startup and
periodically to catch config drift before it silently misroutes files:

```json
{ "enabled": true, "kb_name": "Eingang", "kb_resolved": true, "token_ok": true,
  "max_file_size_mb": 50, "allowed_extensions": ["pdf", "docx", …],
  "contract_version": "1" }
```

A wrong token → `401`/`403` (the MCP knows its token is bad = fatal). When the feature
is **disabled** health still returns `200` with `enabled: false` (definitive "feature
off" — distinct from the push route's transient `503`).

### Failure reporting (MCP self-detection)

The MCP already fires an `OPERATOR-NOTIFY` on its own failures (SMB-auth, share
down, retry-exhausted). Point `FILES_NOTIFY_WEBHOOK_URL` at
`POST /api/mcp-health/report` (same folder-ingest Bearer token via
`FILES_NOTIFY_WEBHOOK_TOKEN`) so those surface as a proactive admin alert +
`internal.system_health` entry instead of dead-ending in container logs. Backend
side is gated `MCP_HEALTH_MONITOR_ENABLED`; unset URL = legacy log-only.
See `docs/design/mcp-self-detection.md`.

## No interactive path

An agent tool `internal.ingest_file({path})` existed from #743 until 2026-12 but was never registered with the agent
or any role, so nothing could call it; it was removed. A file the watcher skipped is taken in with a manual `POST` or
repaired with `internal.reindex_documents`.

## Chat maintenance tools (`internal.ingest_status` / `internal.reindex_documents`)

Two platform-owned agent tools let the household admin operate the pipeline from
the Renfield chat (both live on the `documents` + `general` roles;
`services/kb_maintenance_tool.py`):

- **`internal.ingest_status`** (read-only): "wie ist der Verarbeitungsstatus?",
  "sind alle Dokumente in Paperless?" → documents by status, count of completed
  docs with **no chunks**, worker liveness + queue depth, and the `paperless_state`
  filing breakdown (done / pending / failed / unfiled).
- **`internal.reindex_documents`** (write): "Dokumente ohne Chunks neu indexieren"
  → finds `completed` docs with 0 chunks and enqueues a `user_reindex` worker task
  (purge + rebuild) for each (batch-capped 200 / max 500; skips in-flight docs).
  **Gated on `Permission.RAG_MANAGE`** when auth is on — a low-privilege user and a
  turn without an identified person are refused (#1728); auth off: allowed.
- **`internal.list_chunkless_documents`** (read-only): "welche Dokumente haben keine
  Chunks?" / "nenne mir die Titel der leeren Dokumente" → lists the chunkless
  `completed` docs by name (`generated_title → title → filename`), newest first,
  capped (default 50 / max 200). The by-name complement to the count + reindex.

Router note: these processing-status/reindex questions are routed to the
`documents` agent role (not `knowledge`, which is a no-agent-loop RAG path) — see
the role descriptions in `config/agent_roles.yaml`.

## Behavior notes

- **A pushed file name is content (#1835).** Log it only through `logged_content`, and an
  exception only through `error_text_without_content`: an `OSError`'s `str()` ends with the
  file path, so a plain `{exc}` writes the name into the log.
- **Dedup (completion-aware).** A re-pushed file is a `duplicate` once the row is
  `completed` — Paperless filing is decoupled (the async reconciler owns it), so the
  file moves to `processed/` without waiting on filing. A previously `failed` document
  is re-ingested (`REINGEST`, with the fresh bytes). Self-heal: a re-push re-stamps
  `paperless_state='pending'` if a filing-wanted doc reached `completed` with a NULL
  state (e.g. a stamp commit lost to a crash) so the reconciler still picks it up.
- **Owner / tier.** Auto-filed documents are owned by `FOLDER_INGEST_TARGET_USER` at
  `FOLDER_INGEST_DEFAULT_TIER` (default 0 = self/private), regardless of the KB.
- **An unknown owner fails closed (#1832).** A configured owner (credential owner or
  `FOLDER_INGEST_TARGET_USER`) that names no user refuses every push with `failed` /
  `unknown_owner`: no KB, no row, no atom. Before, it only warned and filed the document
  ownerless — and the atom owner of an ownerless document falls back to the smallest
  `users.id`, the admin. The health probe then reports `kb_resolved: false`. EMPTY stays
  the deliberate "ownerless" configuration ONLY with auth off (`ingest_common.resolve_user_id`
  raises `UnknownOwnerError` only for a non-empty value). The scanner's token is a folder-ingest
  credential like any other; its button-recipient check answers `refused` for such a client.
- **A credential WITHOUT an owner while auth is on (#1850)** — empty credential owner AND empty
  `FOLDER_INGEST_TARGET_USER` (`ingest_common.resolve_ingest_owner`):
  - addressee rule ON: the PROVISIONAL owner is the admin account (lowest-id active user whose role
    holds `admin` — whom the rule gives an unmatched document anyway); the bridge writes the
    role-following admin grant at creation (`ingest_document(grant_admins=True)`), so every admin
    reaches it before the hook re-homes it to the addressee. No admin account → `failed`/`no_owner`;
  - addressee rule OFF: `failed` / `no_owner` (`NoOwnerError`, a subclass of `UnknownOwnerError`) —
    never a silent admin fallback without the rule that grants every admin and re-homes.
  An explicitly configured owner always wins as the provisional owner. Auth off: unchanged.
  🛑 Household AND xidra set `INGEST_ADDRESSEE_OWNERSHIP_ENABLED=true` in their ConfigMaps — otherwise every push of a credential without an owner is refused `no_owner` (the household scanner's credential has none).
- **The addressee owns the document (#1850, `INGEST_ADDRESSEE_OWNERSHIP_ENABLED`: code default off, on in every instance; aliases per person in the admin user dialog, an ambiguous addressee on `/brain/review`).** The
  credential owner is only PROVISIONAL. After Schicht A, `services/document_addressee.py`
  matches the recipient facts (`empf*`/`recipient*`/`adressat*`) against the people's first +
  last name or an admin-maintained alias, normalised and exact (case, punctuation, salutations
  folded; both name orders; "Familie X" only as an alias). First addressee = owner (the document moves into
  HER `Eingang` via `AtomService.rehome_document`, tier unchanged, per-fact overrides kept), the
  others get an explicit grant (`origin='addressee'`); no match = the explicitly configured
  credential owner keeps it (an ownerless credential: the admin account); a recipient naming two
  people = the same, plus a review on `/brain/review`. The addressee already
  holding the same file: it stays, she gets a grant on it. Every `admin` always reaches it through
  `atom_permission_grants`. The KG and the issuer's contact points are derived AFTER the rule.
  Scope = watch folder / scanner / mailbox and their PDF-split children (`AUTO_INGEST_SQL`);
  hand uploads, fax and meeting transcripts are not touched. A document moved by hand after the
  rule ran keeps its owner on a re-run (`documents.addressee_owner_id`); an older document moved out
  of the inbox by hand before the rule existed is not touched at all. A re-push of the same file
  after the move answers `duplicate` with the moved document's id (no new row) when the
  delivering owner already reaches it (or delivered it before — `ingest_owner_id`); otherwise it
  is a new document of its own. With auth off (one trust domain) any auto-ingested copy counts. Existing documents:
  `bin/backfill_document_addressee_ownership.py --dry-run` (counts only), then `--commit` after
  approval. Design: `docs/CIRCLES.md` → *Addressee ownership*.
- **A lost enqueue heals on the re-push (#1836).** The bridge commits the row, then
  enqueues; a failed enqueue used to leave the row `pending` with no task, and every
  re-push answered `retry` forever. Now a re-push that finds the row still `pending` and
  older than `INGEST_PENDING_REQUEUE_MINUTES` (default 30, 0 = off) re-enqueues it
  (`services/ingest_requeue.py`): one task per window under the Redis claim
  `renfield:ingest:requeue:<id>` (`SET NX`, TTL = the window, released on a failed
  enqueue), and only if `SELECT … FOR UPDATE` still finds it `pending` — the row lock spans
  the enqueue, so the worker's `pending → processing` flip cannot slip in between. Lock
  and enqueue run on a short-lived OWN session (the PDF splitter passes the worker's
  session; a rollback there would expire its instances), both waits are bounded
  (`lock_timeout` 2 s, enqueue deadline 5 s), and any failure — Redis down included —
  only means `retry` as before, never an exception. A row that merely sat in a long
  backlog, or a REINGEST (an old `failed` row flipped back to `pending` keeps its old
  `created_at`; `documents` has no `updated_at`), can get one surplus entry per window;
  the worker's idempotent consumer drops it (`initial ingest already completed`).
- **One inbox per person.** The circle filter grants the KB owner access to EVERY
  document in the KB (`circle_sql` owner branch on `kb.owner_id`), and every client
  defaults to the same name `Eingang`. So the target KB is resolved by **(name, owner)**
  and created for exactly the document's owner (`ingest_common.get_or_create_owned_kb`):
  credential owner → `FOLDER_INGEST_TARGET_USER`. No resolvable
  owner → the shared ownerless KB of that name. Invariant: an ingest path never files
  into a KB whose owner differs from the document's owner. A pre-existing shared
  `Eingang` is left as it is (not moved, not re-owned); new documents go to the
  per-owner inbox. Schema: `knowledge_bases` is unique on `(name, owner_id) NULLS NOT
  DISTINCT` (migration `pc20261031_kb_name_per_owner`, replaced the global
  `UNIQUE(name)`; its downgrade refuses while a name is shared). Two concurrent first pushes of one
  owner both miss the lookup; the helper inserts inside a SAVEPOINT and, on a violation of
  exactly that index, re-selects the winner's row instead of failing the push. Because a name
  repeats across owners, a KB lookup by name alone with `scalar_one_or_none()` raises
  `MultipleResultsFound` — always scope it by owner (`owned_kb_filter`), never "take the oldest". Chat uploads and
  meeting transcripts follow the same rule: one `Chat Uploads` / `Meetings` KB per
  uploader / meeting owner (see `docs/CIRCLES.md` → "System KBs are per owner"). The health
  `kb_resolved` reports whether the configured target user's inbox exists.
- **Paperless filing (async, Design Z).** The push stamps `paperless_state='pending'`
  and returns; the worker's filing hook files the doc after processing, and
  `services/paperless_reconciler.py` (periodic, `run_at_boot`, `PAPERLESS_RECONCILER_BATCH`
  docs per tick) re-enqueues stragglers as worker refile tasks via the Paperless
  MCP — upload non-blocking, then await the consume verdict. A Paperless **duplicate**
  counts as terminal success. Filing never fails the KB ingest; a doc whose recovery
  bytes are gone is marked `paperless_state='failed'` (terminal, so it can't poison the
  batch). The filed Paperless id is persisted on `documents.paperless_document_id`
  (migration `pc20260613`). The push itself never performs the external round-trip on a
  pooled DB connection — that inline leg was the 2026-07-01 pool-exhaustion outage.
- **Paperless-id link via checksum (#1166).** The consume task frequently settles
  `success`/`duplicate` with **no `related_document`** even though Paperless created/holds
  the document, so the id came back NULL corpus-wide. `_resolve_paperless_id_by_file`
  falls back to a read-only Paperless `?checksum__iexact=<md5>` lookup, with the MD5 computed
  from the stored original (`documents.file_path`) — Paperless's `checksum` is the MD5 of the
  original file, NOT renfield's SHA-256 `documents.file_hash` (that comparison never matched
  until 2026-12-21) — so the KB row still links to the real Paperless doc. A missing or
  unreadable stored file → no lookup, the id stays NULL. The deferred created_date/OCR PATCH stays guarded to the
  TASK-reported id (never a checksum-resolved one, which may be a pre-existing doc).
  `internal.ingest_status` reports `paperless_done_linked`/`paperless_done_unlinked` (the
  *verified* filing count, not just `state='done'`). **The reconciler heals unlinked rows
  itself:** each tick of the `paperless_reconciler` built-in (every
  `PAPERLESS_RECONCILER_INTERVAL` s, also at boot) runs `heal_unlinked_paperless_ids` after the
  re-enqueue — up to `PAPERLESS_RECONCILER_BATCH` rows with `paperless_state='done'`, no id,
  `status='completed'` (so never a `split_archived` original — only its children are filed),
  in id order. It reads the ids, closes the session, resolves each by the same MD5 lookup with
  no DB connection held, and writes a hit in a short session guarded by
  `paperless_document_id IS NULL` (a concurrent filing is never overwritten). Each row is
  claimed with a Redis key `paperless:heal:checked:<id>` (SET NX, TTL one day), so a row with
  no Paperless match is asked again only after a day and never starves the rows behind it.
  Logs carry counts only. `bin/backfill_paperless_document_ids.py` (`--dry-run`/`--commit`)
  stays as the manual tool for the same job (e.g. a one-off sweep without waiting for the
  ticks). Needs `PAPERLESS_API_URL` +
  `PAPERLESS_API_TOKEN` in the backend env (already provisioned for the MCP).
- **Idempotent refile (no re-upload loop).** The leg persists the Paperless consume
  `task_id` on `documents.paperless_task_id` (migration `pc20260825`) BEFORE awaiting the
  verdict; on a retry it RE-POLLS that task (`await_consume_result`) instead of
  re-uploading. So a consume that outlives the await window (a slow Paperless) settles
  from the same task next cycle rather than creating a fresh copy — the fix for a 2026-08
  re-ingest loop that reached 2289 identical copies of one file on xidra. Only
  success/duplicate/failure are terminal; a pending/transport-error re-poll keeps the
  task_id and never re-uploads. The initial (fire-and-forget) filing hook awaits the full
  `paperless_consume_timeout_s` (raised to 300s; it yields the loop, so long is free);
  the retry runs in the sequential document worker and uses a short
  `paperless_refile_poll_timeout_s` (30s) so it can't head-of-line-block ingest —
  relying on the cheap re-poll. Docs that settle via the re-poll skip the post-consume
  `created_date`/OCR patch — the date is fixable via
  `bin/backfill_paperless_metadata.py --mode created-date` (see *Backfill* below); the
  OCR content transport is not backfilled (renfield keeps no full text outside the
  chunks, and re-deriving it needs Docling in the worker).
- **Search-index self-heal (Fix B, `PAPERLESS_INDEX_CHECK_ENABLED` /
  `PAPERLESS_INDEX_HEAL_ENABLED`, both dark).** The re-ingest loop also left a Paperless
  whose full-text index held far fewer documents than its database — documents existed
  but full-text search could not find them. Paperless has **no REST reindex**: a full
  rebuild is only the `document_index reindex` management command on the Paperless
  host, `POST /api/tasks/run/` accepts only `train_classifier`/`sanity_check`, and
  `/api/status/` `index_status` only says whether the index can be *opened*. A document
  PATCH, however, re-indexes that one document. The built-in scheduled task
  **"Paperless-Suchindex prüfen"** (`paperless_index_health`, hourly) calls
  `mcp.paperless.search_index_health` (**requires renfield-mcp-paperless ≥ 1.13.0**; an
  older MCP makes the task raise "nicht verfügbar"): one page of document ids from the
  **database** (index-independent, newest first) is probed id by id against the index
  (`query=id:<n>`), skipping docs added in the last `PAPERLESS_INDEX_CHECK_MIN_AGE_SECONDS`.
  A miss only counts once the probe is **proven** to work on this Paperless — a document
  on the same page was found, OR a **positive control** (a recent document from page 1)
  was found in the same call, OR an earlier run proved it (remembered in Redis for 7
  days). The control and the remembered proof are what make check mode see an index that
  lost its OLD documents: there, every page below the boundary is entirely missing and
  contains no same-page hit. Verdicts:
  - `degraded` — proven misses. With healing on, each missing doc gets an **empty partial
    update** and is re-probed, at most `PAPERLESS_INDEX_HEAL_MAX_TOUCH` per run.
    paperless-ngx re-indexes on every document update, so no field is sent: nothing can be
    overwritten (not even a title edited meanwhile), nothing is deleted or re-OCR'd.
  - `inconclusive` — misses with an unproven probe, a probe Paperless rejects, or a sample
    cut short. Only logged; with healing on, **one** canary doc is re-saved, and only if it
    then appears is the verdict upgraded to `degraded`.
  - `index_error` — Paperless reports the index cannot be opened; a re-save cannot fix
    that, the operator must run `document_index reindex`.

  **A heal is not free of side effects.** Every document update — including the empty one
  — bumps `modified` and fires Paperless's `document_updated` signal, which runs **every
  enabled workflow with a "Document Updated" trigger** once per healed document. Such a
  workflow may assign tags, owner or permissions, send e-mail or call a webhook. So the
  MCP reads `/api/workflows/` before touching anything and **refuses to heal** while such
  workflows are enabled (or when the list cannot be read — fail closed); the task then
  raises "Selbstheilung blockiert". Set `PAPERLESS_INDEX_HEAL_ALLOW_WORKFLOWS=true` only
  after checking that those workflows are harmless when run for already-filed documents.

  **Documents that cannot be healed.** A document that is still missing after its re-save
  counts one failed attempt (Redis ledger, 30-day TTL). Below
  `PAPERLESS_INDEX_HEAL_MAX_ATTEMPTS` the task raises "wirkungslos" and re-checks the page
  next run. At the limit the document is **given up**: it is never re-saved again, it is
  reported in a direct, rate-limited `ops_alert` ("nicht heilbar", listing the Paperless
  ids), and the walk moves on — one unindexable document can no longer freeze the walk or
  make its neighbours be re-saved every hour. A document that is later found in the index
  leaves the ledger again. A document deleted between listing and re-save is **skipped**,
  not counted as a failed heal.

  Alerting otherwise follows the watchdog pattern: the task **raises** on a proven
  degradation with healing off, on a blocked heal, on an ineffective heal with attempts
  left, and on `index_error`, and in those cases keeps its Redis page cursor on the same
  page — so the next run re-checks it and the scheduled-task engine's failure streak turns
  it into one `ops_alert` to the owner admin. A handled page, an `inconclusive` or
  `healthy` page advance the cursor (wrapping at the end of the archive); a page with
  unfinished work (touch or time budget) is kept without raising. Rollout: enable the
  check first (detect + alert), review Paperless workflows, then heal.
- **Correspondent auto-create (Option A + guardrail).** Metadata extraction (`services/
  paperless_metadata_extractor.py`) only matches a correspondent against the *recency-
  pruned* taxonomy window, so a new sender would otherwise be filed blank. The leg now
  resolves-or-creates via `resolve_correspondent_from_metadata` →
  `resolve_or_create_correspondent`: it re-checks the extracted sender against the
  **full** correspondent list — a strong fuzzy match reuses the existing entry (recovers
  a pruned-window miss, never duplicates); a loose fuzzy-near match is left unset
  (the "no fuzzy-near existing match" guardrail); a genuinely-new sender is **created**
  and assigned. Document-type and tags stay existing-match-only (no auto-create). Note:
  the Paperless MCP's `create_*` pre-check treats any containment match (e.g. "Telekom" ⊂
  "Telekom Deutschland GmbH") as `already_exists`, so it is reused rather than duplicated —
  intended, and correct for recurring senders. Resolving a name for a filter or a write
  is stricter since `renfield-mcp-paperless` #19: a substring counts only when it is
  unique (two candidates → an `Ambiguous …` error naming them), and **tags match exactly**
  (case-insensitive) — "Auto" is never filed as "Autoversicherung". The MCP reloads a
  taxonomy dimension when a name or an id misses, so an entry created in the Paperless UI
  is found without a backend restart.
- **Document date (Ausstellungsdatum).** The extracted `created_date` is submitted on
  the (non-blocking) upload **and reapplied post-consume** via `update_document` once the
  consume task yields a document id — Paperless can't set `created` before the doc exists,
  so with `wait_for_consume=False` the MCP hands it back in `deferred_patch` for the caller
  to apply (mirrors the chat-upload `_finalize_paperless_commit`; the reapply is merged into
  the same post-consume PATCH that transports Renfield's OCR content). Without the reapply
  Paperless kept the consume-time date while the OCR-derived **title** showed the correct one
  (the pre-2026-07 Jet-receipt date drift, fixed). No extracted date → left unset (Paperless
  default).
- **Backfill.** `bin/backfill_paperless_metadata.py --mode {created-date,correspondent}`
  — every run is a dry run unless `--commit` is given; `--mode` is required.
  - `--mode created-date` repairs the Paperless `created` date of filed docs whose
    post-consume PATCH never ran (the task_id re-poll / checksum-resolved settles). No
    column records which path settled a doc, so it targets the *symptom*: source is
    `documents.document_date`; only `paperless_state='done'` docs with a linked
    `paperless_document_id`; PATCHes **only** where Paperless `created` still equals its
    `added` date (the consume-date fallback — any other value may be a human edit and is
    left alone); a Paperless doc linked from KB rows that disagree on the date is skipped.
    Idempotent, paced below the 60/min MCP limit with backoff on a rejection, capped
    (`--limit`, default 200, max 1000) and resumable (`--after-pid` = the printed
    `last_pid`); prints counts and Paperless ids only. Core:
    `services/paperless_metadata_backfill.py`.
  - `--mode correspondent` gap-fills the correspondent on already-filed folder-ingest
    docs that lack one (the Docling-outage + new-sender cohorts): it re-extracts, runs
    the same resolve-or-create path, and PATCHes via `update_document`.
    Correspondent-only (never touches title/type/tags), locates the Paperless doc by the
    stored id else a filename match over recently-added docs, and skips any doc that
    already has a correspondent.

  Neither is in the backend image (the build context is `src/backend`): copy the script
  into the backend pod (any path, e.g. `kubectl cp bin/backfill_paperless_metadata.py
  <ns>/<backend-pod>:/tmp/`) and run `python /tmp/backfill_paperless_metadata.py --mode …`
  — no `PYTHONPATH`, any cwd. Every `bin/backfill_*.py` finds the backend itself:
  `$RENFIELD_BACKEND_DIR` if set (exclusive), else the repo layout `bin/../src/backend`,
  else the image layout `/app`; if none holds the backend it exits 2 with the paths it
  tried. The metadata backfill starts only the `paperless` MCP server.

  **Exit codes** (`backfill_paperless_metadata.py`): `0` success; `1` error — the
  Paperless MCP is not configured or does not connect (previously every document
  silently showed as `unreachable`), a write failed in `--commit` (created-date PATCH or
  correspondent `update_document`), created-date found candidates but *all* were
  unreachable (Paperless effectively down), or `--commit` could not reach *any*
  document (404 / trash / HTTP error — re-run, it is idempotent, or continue with
  `--after-pid <last_pid>`, which the warning prints); `2` backend not found. A **dry
  run** with only *some* unreachable documents exits `0` with a warning: it writes
  nothing, and a document deleted or trashed in Paperless is a data condition that would
  otherwise fail every preview and hide a real outage behind the same code.

  **Termination:** the teardown is time-bounded — MCP shutdown, leftover transport tasks
  and async generators each get a deadline, and the default executor is shut down
  without waiting (queued jobs cancelled; `loop.shutdown_default_executor()` is avoided
  because on Python 3.11 it joins its helper thread on the loop without a limit). A job
  still *running* there — e.g. Docling OCR stuck on a PDF in correspondent mode — lives
  in a non-daemon thread the interpreter would join without a limit; after a short
  grace the script flushes its output and leaves via `os._exit` with the same exit code.
  Without such a thread it exits normally.

## E-invoices as XML (`E_INVOICE_ENABLED`, dark)

An XRechnung is a bare XML file. With the flag on, every auto-ingest path (folder, mail, a
document handed over by a connected instance) takes a `.xml` whose **content** is an
e-invoice. The root element decides, never the file name: UBL `Invoice`, UBL `CreditNote`, or
UN/CEFACT `CrossIndustryInvoice` (CII). Everything else is `failed` with a reason:

| `detail` | meaning |
|---|---|
| `xml_not_e_invoice` | well-formed XML of another kind, e.g. a CAMT bank statement |
| `xml_e_invoice_empty` | the right root element, but none of the fields we read |
| `xml_malformed` | not readable as XML |
| `xml_doctype_refused` | carries a DOCTYPE; none is accepted, so no entity or external DTD is ever resolved |
| `xml_too_large` | too many bytes or elements, or nested too deeply |

- **Text and facts come from the XML.** Neither Docling nor OCR nor the model reads the invoice.
  The parser (`services/e_invoice.py`) leaves a field it cannot read empty. `services/e_invoice_facts.py`
  writes the usual fact kinds with `source='deterministic'`, and one `zahlung` obligation per due
  date, not for a credit note and not when nothing is left to pay. A reindex and the
  post-ingest catch-up parse the file again and get the same facts. The model may still
  suggest the document's title.
- **Not in Paperless.** Paperless-ngx has no parser for XML and rejects the upload. Such a document is
  never marked for filing (`paperless_state` stays NULL), so nothing is retried or counted as
  failed; the filing status says why. The original stays in Renfield, byte for byte.
- **Readable, never as XML.** `GET /api/knowledge/documents/{id}/e-invoice` returns the rendered
  text as JSON under the read rule of the document; the Knowledge page shows it in a dialog. No route
  returns the stored file, and it has no page preview.
- **Uploads are unchanged.** The knowledge-base and chat uploads check only the extension, so
  `xml` must not go into `ALLOWED_EXTENSIONS`.
- **PDF and XML of one invoice count as one** (next section).
- **XML inside a PDF (ZUGFeRD / Factur-X):** an attached CII invoice is read with `pdfdetach`
  (`services/pdf_e_invoice.py`, first 20 attachments, 10 MB each, 30 s in all) and leads for the facts;
  the PDF file is not changed. What the XML does not state still comes from the PDF's text, so the small
  profiles (MINIMUM, BASIC WL) cost no fact. The PDF is processed as usual when the attachment is broken or
  foreign, when there are several, or when the XML's invoice number is not printed in the PDF. The mail
  triage still judges such a PDF by its text.

### PDF and XML as a pair

`services/e_invoice_pairs.py` runs at the end of the post-ingest chain of either document, so the
order and the mail they came in do not matter. It pairs them when the invoice number, the issuer (name
without legal form, or the same IBAN), the document date and the gross amount agree, both have the same owner and the
same circle, and there is exactly **one** candidate on each side. Anything else stays unpaired and is
only logged (ids).

- **Stored** as a settled row of `document_duplicate_proposals` with the signal `e_invoice_pair`:
  `suggested_survivor_id` = the XML, `approved` = paired, `rejected` = separated. No own table.
- **The XML leads.** The payment deadline of the PDF is left out of the agenda, the reminders, the weekly digest
  and the calendar, and amounts the XML states too are left out of the fact search. The filter is part of the
  query (`led_by_xml_sql`); **nothing is deleted from the PDF**, which stays readable and searchable. Other
  deadlines of the PDF stay. If the XML has no due date, the PDF's deadline stays.
- **Undo:** "Separate" in the dialog, or `DELETE /api/knowledge/documents/{id}/e-invoice/pair` (write access to
  both). Those two are never paired again. Deleting one document ends the pair as well. Either way the other
  one counts with its own deadline at once.
- **Confirmed stays confirmed:** acknowledgements are copied to the other side when a pair is made or
  separated, not when a document is deleted.
- **Not duplicates:** the duplicate search never proposes an XML together with another format, paired or not.
- Somebody who may see the PDF but not the XML keeps the PDF's deadline. If the two get different owners, the
  pair has no effect.
- Documents already stored are paired when either is processed again.

Rollout order, because each step relies on the one before:

1. Deploy the image to every instance that receives handed-over documents and set the flag
   there: a receiver without it answers `extension_not_allowed` and the move fails.
2. Set the flag on the backend **and** the document worker of the sending instance.
   A worker without it cannot read what the backend took.
3. Only then add `xml` to the watchers' own extension lists (`FILES_ALLOWED_EXTENSIONS`,
   `EMAIL_ALLOWED_EXTENSIONS`). A watcher that sends `.xml` earlier gets `failed`.

Switching off goes the other way round. Documents already taken keep their text and facts, but
cannot be reindexed while the flag is off, and a pair counts as two invoices again.

## Processed-file rename (#881, `FOLDER_INGEST_RENAME_PROCESSED_ENABLED`, dark)

The MCP moves the source file to `processed/` under its **original** filename at
push time — but the human-readable `documents.generated_title` (issuer + type +
date) does not exist yet; it's synthesized later in the worker, after the
Schicht-A facts commit. So a **decoupled post-ingest step** renames the already-moved
file once the title is known.

- After the worker sets `generated_title` (`schicht_a_extractor.post_document_ingest`),
  `services/folder_ingest_rename.py::rename_processed_to_title` — gated on
  `FOLDER_INGEST_RENAME_PROCESSED_ENABLED` **+** `source == 'folder_ingest'` **+** a
  non-empty title — calls the filesystem MCP `mcp.files.rename_processed(original_name,
  new_base)`. The worker uses a lazy single-server (`files`) client
  (`services/files_worker_client.py`), mirroring the Paperless worker client.
- The MCP tool renames `processed/<original_name>` → `processed/<sanitized title><ext>`:
  **idempotent** (missing source → success no-op), **collision-safe** (` (2)`, ` (3)`
  suffix), **traversal-safe** (`original_name` must be a bare filename; separators are
  scrubbed from `new_base`), keeping the original extension.
- **Best-effort:** a rename failure (MCP down, tool absent, file gone) is swallowed +
  logged — the ingest never breaks. It does NOT touch the 4-state move contract or the
  `paperless_state` dedup (a purely post-move step). **Rollout:** deploy the MCP tool
  first, then the backend, then flip the flag (dark until both are live).

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| MCP logs `401`/`403` on every push | token missing / wrong | re-mint via `POST /api/folder-ingest/token`, update the MCP secret |
| Nothing ingests, push gets `503 feature_disabled` | `FOLDER_INGEST_ENABLED=false` | enable the flag + restart the backend |
| Push gets `503 worker_unavailable` | document worker pod down | check the worker pod; it self-heals when back (the file stays in the inbox) |
| An `.xml` lands in `failed/` | `extension_not_allowed`: the flag is off; `xml_*`: see *E-invoices as XML* | set `E_INVOICE_ENABLED`, or file it another way |
| File lands in `failed/` | bad extension / empty / oversize / malformed metadata | check `ALLOWED_EXTENSIONS` + `MAX_FILE_SIZE_MB`; inspect the file |
| Every file lands in `failed/` with `detail: no_owner` | auth is on, neither the credential nor `FOLDER_INGEST_TARGET_USER` names an owner, and the addressee rule is off (or no admin account exists) (#1850) | set `INGEST_ADDRESSEE_OWNERSHIP_ENABLED=true` (or give the credential an owner), then move the files from `failed/` back into the inbox |
| Every file lands in `failed/` with `detail: unknown_owner` | the credential owner or `FOLDER_INGEST_TARGET_USER` names no user (typo, renamed/deleted user) | fix the owner, then move the files from `failed/` back into the inbox |
| Document is in the KB but **not** in Paperless | a transient Paperless outage during the first ingest | the doc stays `paperless_state='pending'`; the reconciler re-enqueues it as a worker refile once its grace window has passed. Check `internal.ingest_status` for the filing breakdown |
| Paperless `created` (Ausstellungsdatum) is the ingest date, not the document's | pre-fix: the extracted date was submitted on upload but never reapplied post-consume | fixed 2026-07 (submit + post-consume `deferred_patch` reapply); correct already-filed docs via the ADMIN Paperless audit flow (`/api/admin/paperless-audit`, it PATCHes `created`) |
| Document exists in Paperless but its full-text search does not find it | the Paperless search index is incomplete (re-ingest loop aftermath) | enable `PAPERLESS_INDEX_CHECK_ENABLED` (detect + alert), then `PAPERLESS_INDEX_HEAL_ENABLED` (per-document re-save); an `index_error` alert needs `document_index reindex` on the Paperless host |
| Document re-fails on every worker restart | poison document (terminal pipeline error) | the worker marks it `status=failed` + acks (it stops looping); fix or remove the file, then re-push |

## Where it lives

- Bridge: `services/folder_ingest.py` (dedup, 4-state, owner/tier, token helpers, resolvers)
- Paperless leg: `services/folder_ingest_paperless.py`
- Processed-file rename (#881): `services/folder_ingest_rename.py` + `services/files_worker_client.py` + the `rename_processed` tool in `renfield-mcp-filesystem`
- Routes: `api/routes/folder_ingest.py` (`POST /document`, `GET /health`, `POST /token`)
- Worker terminal-failure handling: `workers/document_processor_worker.py`
- Metadata backfill (created-date / correspondent): `bin/backfill_paperless_metadata.py` + `services/paperless_metadata_backfill.py`
- Search-index self-heal: `services/paperless_index_health.py` (built-in `paperless_index_health`) + `search_index_health` in `renfield-mcp-paperless`
- Paperless MCP consume-poll: `renfield-mcp-paperless` `await_consume_result` (v1.8.0+)

## Background moved from CLAUDE.md (2026-09-20)

Everything else from the former CLAUDE.md "Folder Auto-Ingest" item (Design Z, the 2026-07-01 pool-exhaustion outage,
the idempotent filing leg with `documents.paperless_task_id` / `pc20260825`, the two consume timeouts, the
created-date backfill) is already described above. Only the push-side load controls were missing here:

- The push route `POST /api/folder-ingest/document` runs under the higher `API_RATE_LIMIT_INGEST` instead of the
  general API rate limit, so a watch-folder backlog is not throttled like interactive traffic.
- The filesystem MCP bounds its own push fan-out with `FILES_MAX_CONCURRENT_PUSHES`.
- The filesystem MCP re-reconciles its watch folders when the backend recovers (`FILES_HEALTH_POLL_SECONDS`) — files
  that could not be pushed during a backend outage are picked up again without a restart.
- Both controls came out of the 2026-07-01 outage, together with the push no longer awaiting the Paperless
  round-trip: the push stamps `documents.paperless_state='pending'` and returns.

The editing invariants now live in `.claude/rules/ingest.md` (loaded when an ingest/Paperless file is read).
