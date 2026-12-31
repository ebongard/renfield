---
paths:
  - "src/backend/services/obligation_*.py"
---
# Obligations — deadline notifier, weekly digest, calendar sync (invariants and traps)
Long form + history: `docs/SECOND_BRAIN.md` (notifier, digest, bundling), `docs/OBLIGATION_CALENDAR_SYNC.md`
(calendar runbook), plugin contract `docs/PLUGIN_UI.md`, routes/pages `docs/CIRCLES.md`.

## All three jobs
- Obligations ARE the scheduling source of truth (`document_facts`, `category='obligation'`) — no `Reminder` rows,
  no chat-reminder loop. The only other source is what plugins RETURN.
- Per-user, idempotent, restart-safe, per-user advisory lock (notifier `0x4F42`, digest `0x4F44`, calendar
  `0x4F43`); Scheduled-Task built-ins, `run_at_boot`, gate re-asserted IN the handler.
- Dark flags: `OBLIGATION_NOTIFIER_ENABLED` / `OBLIGATION_DIGEST_ENABLED` each also need `PROACTIVE_ENABLED`;
  `OBLIGATION_CALENDAR_SYNC_ENABLED` needs the Calendar MCP.
- 🛑 PDF + XML of one invoice (`E_INVOICE_ENABLED`): every query over open payment deadlines or amounts appends
  `e_invoice_pairs.led_by_xml_sql()`; never delete the PDF's facts instead — undo and delete rely on them.

## Deadline notifier — `obligation_deadline_notifier.py`
- `current_milestone` returns the SINGLE current bucket (`14d`/`7d`/`3d`/`1d`/`due`/`overdue`) — no back-fire on
  first enable. Each fires once, ledger `obligation_acknowledgements` `(fact, user, milestone)` UNIQUE.
- The ledger's `"confirmed"` milestone IS the Bestätigt store and stops further milestones.
- Legal-gate kinds: notified, flagged human-gated (`/brain/review`), NEVER auto-acted.
- Window `[today − OBLIGATION_NOTIFIER_OVERDUE_GRACE_DAYS, today + 14d]`; `process_webhook(target_user_id,
  privacy="personal")` — delivery presence-gates WS push AND TTS, fail-closed.
- 🛑 Notifier (both passes) AND digest send `dedup=False`: ledger / week marker + lock are the dedup. The remaining
  `ValueError` (user's feedback suppression) is recorded as handled, not retried.

## Weekly digest — `obligation_digest.py` (the floor under the notifier)
- Once per ISO week ONE summary per owner of every open obligation, NO lower date bound. Dedup: `(user,
  period_key)` in `obligation_digest_log`, never the TTL-reaped `notifications` row. ISO week in the title (two
  weeks' digests stay apart).

## Bundled per document — `obligation_bundles.py` (#1742)
- ONE reminder per document and scan; ledger stays per obligation. Names the next `NAMED_PER_DOCUMENT` (3), then
  "und N weitere Fristen in <name>" — display only, the content-free payload carries ALL ids. ≤3 read as before; one =
  old message + payload byte-identical. TTS: `tts_message` (transient, never stored). Bell link from payload ids only.
- Digest: ONE entry per document, same shape; `_MAX_LISTED` counts entries.
- Calendar: an AUTO-INGESTED document (`AUTO_INGEST_SQL`: `folder_ingest` source or an `ingested` — never `duplicate` — `email_ingest_log` row for it or
  its split parent — email ingest sets no source) gets ONE event on its earliest open deadline's ledger row; the
  next takes over. Self-uploads: one event per obligation.

## Plugin obligations — `obligation_plugin_sources.py` (#1748)
- `collect_obligations(user_id, today)` → the complete open set; NOTHING stored; no handler = byte-identical
  (`plugin_obligations_registered()` gates everything new). Owner-scoped, no circle filter.
- Register ONLY via `register_obligation_source`; ask ONLY through `PluginObligationCollector`, never `run_hooks`.
- Notifier: own pass AFTER all document passes, ledger `obligation_plugin_reminders`, `dedup=False`. Delete a
  vanished item's rows ONLY for a source in `Collected.answered_sources`.
- Commit the session BEFORE asking a handler. Calendar auto-push does NOT take plugin items.

## Calendar auto-push — `obligation_calendar_sync.py`
- Opt-in per user (`obligation_calendar_pref`); clearing tears the events down FIRST.
- Stateless reconciler over `obligation_calendar_events` (fact → event_id), owner-scoped, op-capped. FK `ON DELETE
  SET NULL`: a purged fact's orphan row makes the next pass delete the event. Not-found-on-delete = done.
- MCP failures retry next pass: a failed create writes NO ledger row, a failed delete KEEPS the row.
- Known: at-least-once duplicate on a crash between create and ledger commit (no MCP idempotency key).
