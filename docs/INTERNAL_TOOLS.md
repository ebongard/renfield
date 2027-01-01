# Platform-owned internal agent tools

The agent loop sees a mix of MCP tools (`mcp.<server>.<tool>`) and `internal.*` tools. Internal tools are
platform-level wrappers that bundle multi-step workflows or chain MCP calls with real server-side state.

This page is the reference for the platform-core tools (moved out of `CLAUDE.md` on 2026-09-20); further
`internal.*` tools live in `ha_glue` (`src/backend/ha_glue/services/internal_tools.py`). The editing rules for this
code are in `.claude/rules/internal-tools.md`.

Related docs: `docs/FEATURES.md` (user-facing description, incl. "Duplikate selbst finden und löschen
(`internal.paperless_dedupe`)" and "Duplikat-Erkennung"), `docs/design/scheduled-tasks.md` (the autonomous dedupe built-ins), `docs/MESSAGE_RELAY.md` (the announce tools),
`docs/ENVIRONMENT_VARIABLES.md` (all flags named here).

## Index

Source paths are relative to `src/backend/`.

| Tool | One-line purpose | Source | Gate (permission / flag) |
|---|---|---|---|
| `internal.knowledge_search` | RAG chunk search PLUS circle-filtered Schicht A facts; returns provenance `data.sources` | `services/knowledge_tool.py` | circle filter (asker `user_id`) |
| `internal.list_my_memories` | Enumerate the asker's own memories without the vector threshold | `services/memory_list_tool.py` | own memories only |
| `internal.create_reminder` | Create a time-based reminder | `services/reminder_tool.py` | re-asserts `settings.proactive_reminders_enabled` (H4) |
| `internal.list_reminders` / `internal.cancel_reminder` | List / cancel the asker's own pending reminders through the agent loop, in the chat and for a spoken turn (#264); the device socket does not reach them, see the paths without the agent loop below | `services/reminder_tool.py` | own reminders only (admins too); H4 like create |
| `internal.phone_call` | Call the asker on their OWN confirmed number and speak a message (#1683) | `services/phone_call_tool.py` | `TELEPHONY_OUTBOUND_ENABLED` (registered only while on, H4); `telephony.call`; unidentified turn DENIED |
| `internal.list_calls` | Incoming calls, metadata only: caller number, line, time, duration, outcome, voicemail yes/no | `services/telephony_call_list.py` | `TELEPHONY_CALL_LIST_ENABLED` (registered only while on, H4); active human account, auth on; unidentified turn DENIED |
| `internal.forward_attachment_to_paperless` | Forward a chat attachment to Paperless from server-stored bytes | `services/chat_upload_tool.py` | — |
| `internal.paperless_commit_upload` | Second half of the cold-start confirm flow: finalise the upload after the user's answer | `services/paperless_commit_tool.py` | pending row session-scoped; under auth also the uploader's |
| `internal.render_table` / `internal.render_list` | Gen-UI: render an answer as a typed `table`/`list` widget | `services/widget_tools.py` | `ARTIFACTS_TYPED_ENABLED` (widget emit) |
| `internal.weather_widget` | Gen-UI: weather MCP → `weather` artifact | `services/widget_tools.py` | `WEATHER_ENABLED` |
| `internal.device_controls` | Gen-UI INTERACTIVE: `device_control` widget from fresh HA states | `ha_glue/services/internal_tools.py` | interactions gated on `HA_CONTROL` |
| `internal.presence_map` | Gen-UI read-only: present users by room | `ha_glue/services/internal_tools.py` | — |
| `internal.ingest_status` | Read-only ingest pipeline status | `services/kb_maintenance_tool.py` | — |
| `internal.reindex_documents` | Re-enqueue completed docs with no searchable chunk | `services/kb_maintenance_tool.py` | `Permission.RAG_MANAGE` |
| `internal.list_chunkless_documents` | List chunkless docs by name, REPAIRABLE vs UNINDEXABLE | `services/kb_maintenance_tool.py` | — |
| `internal.list_unfiled_documents` | Paperless filing status by name | `services/kb_maintenance_tool.py` | owner-scoped when auth is on |
| `internal.refile_to_paperless` | Re-file `failed` documents to Paperless | `services/kb_maintenance_tool.py` | `Permission.RAG_MANAGE` |
| `internal.reextract_paperless_metadata` | Gap-fill Paperless metadata of filed documents from the stored text | `services/paperless_reextract_tool.py` | `Permission.RAG_MANAGE` |
| `internal.system_health` | Read-only self-diagnosis: config↔state, Paperless backlog, MCP fleet, subsystems, worker, DB/Redis, failing scheduled tasks | `services/system_health_tool.py` | `Permission.ADMIN` |
| `internal.paperless_dedupe` | Destructive: find + delete duplicate Paperless documents | `services/paperless_dedupe_tool.py` | `Permission.ADMIN` |
| `internal.find_duplicate_documents` | KB near-duplicate detection, propose-only | `services/document_dedupe_tool.py` | `DOCUMENT_DEDUPE_ENABLED` (dark) |
| `internal.find_contact` | Phone/mobile/fax of a KG person or organization, or whose number it is (read-only) | `services/contact_point_tool.py` | `CONTACT_POINTS_ENABLED` (dark) |
| `internal.scan_document_contacts` | Write: add the issuers' numbers from the asker's own documents to the KG (counts only) | `services/contact_point_tool.py` | `CONTACT_POINTS_ENABLED` + `Permission.KG_MANAGE`, unidentified turn denied |

The ha_glue tools in `InternalToolService.TOOLS` (registered through the `register_tools` hook): `resolve_room_player`,
`play_in_room`, `get_user_location`, `announce_in_room`, `broadcast_announcement`, `get_all_presence`, `media_control`,
`play_album_on_dlna`, `play_video_on_dlna`, `play_from_server`, `play_radio`, `save_radio_favorite`,
`list_radio_favorites`, `remove_radio_favorite`, `bluetooth_scan`, `device_controls`, `presence_map`,
`smart_home_overview`, `presence_history` (all `internal.*`); `internal.device_action` is in `_HANDLERS` only.

`AUTH_ENABLED=false` skips every permission gate, and with auth on an authenticated low-privilege user is always
refused. An UNIDENTIFIED turn (`user_permissions=None` — a device/satellite token or an unrecognized voice) is handled
per tool: the `HA_CONTROL` tools (announce, broadcast, `device_action` through the tool hook) ALLOW it (so spoken
commands keep working). Every `ADMIN` / `RAG_MANAGE` tool DENIES it — an unidentified person is not an administrator
(`services/tool_gate.lacks()`): `system_health`, `reindex_documents`, `refile_to_paperless`,
`reextract_paperless_metadata`, `paperless_dedupe`; so does the `device_action` frame. Tools that read the caller's
own data (`list_my_memories`, `list_chunkless_documents`, an attachment without a session) refuse a
turn without a user under auth instead of falling back to an owner; so do `list_unfiled_documents` and
`find_duplicate_documents`. Known asymmetry: a non-admin lists only their OWN chunkless documents, while
`reindex_documents` (`RAG_MANAGE`) still acts on all of them.
On the paths without the agent loop (device socket, REST chat, the legacy path in the chat, the satellite without
a loop) the intent
name is model output: those paths execute an intent only if it was offered to the classifier
(`intent_registry.is_offered`: the intent registry or `mcp.*`). On `/ws/device` each turn runs with the user of the
handshake token and that user's role permissions; under auth a turn without an active user runs no tool.
(The former CLAUDE.md claimed "`None` allowed" for `paperless_dedupe` too; the code — `paperless_dedupe_tool.py`,
"an unidentified turn is DENIED" — says otherwise, and the code is right.)

## Tools

### `internal.knowledge_search`

Source: `services/knowledge_tool.py`

- Semantic RAG search over the user's knowledge base (chunks) **PLUS circle-filtered Schicht A document facts**.
- When `schicht_a_extraction_enabled`, `DocumentFactRetrieval` runs alongside `rag.search` and folds precise
  extracted values (Steuernummer/IBAN/issuer/obligation Fristen) into a `FAKTEN` block in `data.context` plus a
  `data.facts` list, so "what's my Steuernummer" answers from the normalized fact, not the chunk.
- Fact-source-document titles are **separately** circle-filtered (`_visible_document_meta`), so a
  tier-overridden-public fact on a private document never leaks that document's title/filename; a non-visible source
  falls back to a generic `Dokument {id}` label with no chip.
- Flag-off = chunk-only (byte-identical context/message).
- Also returns structured `data.sources` (deduped per document) that `chat_handler._extract_agent_sources` surfaces
  as chat **provenance chips**. With `CHAT_DOCUMENT_LINKS_ENABLED` each chip also gets a server-built open target
  (`api/websocket/document_sources.py`) and the fields of a document card (date, page count — from the
  circle-filtered lookup, not from this tool); the tool's own result is unchanged.
- The documents agent must call it beside `mcp.paperless.search_documents` for every content search. The rule
  stands in the REGELN AND, word for word, as a reminder directly before the step directive of `agent_prompt_documents`
  (de + en): measured 2026-12-22, a long conversation pushed the rule out of reach and the agent searched only
  Paperless (0/62 replays of the captured prompt); the reminder there brought both tools back (16/16). Rule `agent-loop.md`.
- **Date window** (`services/document_date_window.py`): `date_from` / `date_to` filter on the DOCUMENT date
  (`documents.document_date`), `added_after` / `added_before` on the upload day (`created_at`, compared as the
  household's local day). Bounds inclusive, each optional; an invalid day or a reversed window is an error, not
  ignored. The window applies to the dense AND the BM25 chunk search and to the fact search, beside the unchanged
  circle filter. An undated document (10–13 % of the archive, 2026-12-22) is KEPT by a document-date window: with a
  window every passage is labelled `[file · Dokumentdatum YYYY-MM-DD]` or `[file · Datum unbekannt]`, facts carry
  the same suffix, and `data.date_window` echoes the window. Without a window the call, the SQL and the output are
  unchanged. Paperless uses the same names (`renfield-mcp-paperless` ≥ the date-window commit; `created_after` /
  `created_before` remain aliases there). The documents prompt teaches: a period = document date, in BOTH tools,
  never as words in the query; upload names only for an explicit upload question.
  A FACT whose own due date (`document_facts.obligation_date`) lies inside the document-date window matches it too,
  whatever its document's date: "what is due in 2027?" stands on an invoice dated the December before, and whether
  the model sets the window for such a question is a coin flip (measured 2027-01-01). Passages stay filtered by the
  document date. `created_after` / `created_before` are read as `date_from` / `date_to` (a contradiction between the
  two is an error); an empty result echoes `data.date_window` as well. A fact visible on a document the asker may
  not see carries no date label: a hidden date is not an unknown one.


Mit dem Wissensbasis-Schalter der Chat-Eingabe (`use_rag`) steht das Werkzeug im Register jeder Rolle, die den Zug führt (`internal_filter_for_turn`), und im Angebot. Die neben dem Schalter gewählte Wissensbasis setzt der Server am `ActionExecutor` (`knowledge_base_id`); ein gleichnamiger Parameter des Modells wird nicht gelesen.

### `internal.list_my_memories`

Source: `services/memory_list_tool.py`

- Enumerates the asker's own conversation memories (preferences/facts/instructions) WITHOUT the per-turn
  `{memory_context}` vector threshold.
- Backs broad self-knowledge queries ("Was weißt du über mich?") the small auto-injected snapshot can't answer.
- Reads only the authenticated user's own memories.

### `internal.create_reminder`

Source: `services/reminder_tool.py`

- Creates a time-based reminder ("erinnere mich in 30 Minuten daran …", "remind me at 18:00") that the reminder
  checker fires as a proactive notification.
- The `message` contract asks for the subject itself, readable without the conversation: a request that only
  refers back takes its subject from the conversation context (the reminder is delivered out of context).
- Thin wrapper over `ReminderService.create_reminder`; the authenticated `user_id`/`session_id` are injected (never
  from LLM params).
- **Re-asserts `settings.proactive_reminders_enabled` in-handler** (H4 — refuses rather than persist a row the
  checker will never fire).
- Closes the #1146 gap where the chat agent had no create path and hallucinated a confirmation (the only prior caller
  was `POST /api/reminders`).
- Routed via the `reminders` role (with `list_reminders`, `cancel_reminder`, `phone_call`; the router sends
  „erinnere mich …“ and „ruf mich um 7 an …“ there) and the `general` fallback (null = all).
- **By call (#1683, part 2):** only while `TELEPHONY_OUTBOUND_ENABLED` the definition carries `by_call`
  (`reminder_tool.with_call_option`, swapped in by `agent_tools`; dark = byte-identical text, a stray `by_call` is
  ignored). `by_call=true` passes the same gate as `internal.phone_call` (`phone_call_tool.own_number`: auth, identified
  turn, `telephony.call`, confirmed number) or is refused, and stores `reminders.delivery_channel="call"`. At FIRING
  time `reminder_service._fire_by_call` re-checks that gate and rings („Hier ist Renfield. Erinnerung: …“, purpose
  `reminder`); any doubt (flag, role, number, rate, lock, gateway) = the ordinary notification. A placed call keeps its
  claim (never a second ring); not answered → notice „Erinnerung (Anruf nicht angenommen)“ via `call_result`.
- Confirms the firing time in LOCAL time (`reminder_service.naive_utc_to_local`); the row stores naive UTC. Before
  #264 the confirmation printed the stored UTC, so "um 18:00" came back as "16:00" for a CEST user.

### `internal.list_reminders` / `internal.cancel_reminder`

Source: `services/reminder_tool.py` (#264)

- Answer "welche Erinnerungen/Timer laufen?" and "brich den Nudel-Timer ab" in the chat and, since a spoken turn runs the agent loop, at a satellite (the device socket runs no agent loop and is not offered these tools). Before, listing and cancelling
  existed only as `GET`/`DELETE /api/reminders` for the web UI.
- **Owner-scoped on the injected `user_id`, admins included** — unlike `GET /api/reminders`, where an admin sees
  all: a spoken question about "my timers" means one's own. An unidentified turn (`user_id=None`: unrecognised
  voice, device token) reaches only OWNERLESS reminders. Deliberately not refused like the radio favorites: a
  reminder set by an unrecognised speaker is ownerless and fires publicly anyway, and refusing would break the
  common voice case where the speaker is not recognised.
- Cancel takes `reminder_id` (from the list) or `match` (a word from the text, case-insensitive), resolved against
  the asker's OWN pending list — one ownership rule for both paths. More than one hit cancels nothing and returns
  the candidates; the agent asks which one.
- Times are local, like the create confirmation. Both re-assert `settings.proactive_reminders_enabled` (H4).
- Routed via the `reminders` role (with `create_reminder` and `phone_call`) and the `general` fallback
  (`internal_tools: null`).
- Not yet: named timers ("Nudel-Timer" as a name, not a text match) — the open rest of #264.

### `internal.list_calls`

„Wer hat gestern angerufen?“, „Hat jemand auf den Anrufbeantworter gesprochen?“. Role `reminders` (and `general` as the
fallback). A wish to call a caller back is routed there too (the number is only in the call list); the
agent cannot dial third parties and names the number instead. Renfield stores no call list: every call asks the telephony gateway (`GET /v1/calls?from&to&limit`, the
instance token, the pinned CA), which reads Asterisk's call detail records and returns only the calls to this
instance's numbers.

- **Metadata only.** `time` (local), `caller`, `line`, `duration_seconds` (ring to hang-up), `talk_seconds` (a
  phone of the house picked up), `outcome` (`angenommen` · `Anrufbeantworter oder Renfield` · `von Renfield
  angenommen` · `verpasst` · `unbekannt`), `voicemail_left`. What a caller SAID is never in the result: no note, no
  transcript, no name. The tool description says so and tells the agent to point to the calls page and the
  notifications. This keeps invariant 3 of `docs/design/telephony-inbound-agent.md`: the agent has household
  rights, a caller's words would be instructions from a stranger.
- **No name beside the number either.** `caller_lookup` names stay out of a model prompt by its own design.
- **The gateway is not trusted** (DMZ): `clean()` re-validates every field (a number must be a plain number, a
  count a bounded integer, a status one of three) and passes nothing else on. The gateway for its part never
  sends the caller-ID display name, which the caller sets.
- `voicemail_left` and „von Renfield angenommen“ are flags joined by `call_id` from `telephony_voicemails` and
  `telephony_calls`; the `call_id` itself is not returned.
- Window: whole local days, default the last 7, at most 62 back (the gateway keeps 30 to 60 days).
  `voicemail_only` filters here, so it asks the gateway for the whole window.
- An unreachable gateway is a FAILURE („nicht erreichbar“), never an empty list: „nobody called“ and „I could
  not ask“ must not look the same.
- Refused before any request: flag or telephony off, auth off, `user_id`/`user_permissions` None, an inactive or
  device account. Any active human account may read, as with the call notifications, which go to all of them.
- Not covered: outgoing and internal calls (the gateway returns incoming ones only).

### `internal.phone_call`

The contract also says what to do when asked to call somebody else ("ruf ihn zurück"): no call, the answer names
that person's number from the conversation or the call list.

„Ruf mich an und sag mir …“ (#1683, Telefonie Phase 4). Rings NOW; a later time is `internal.create_reminder` with
`by_call` (both in role `reminders`, the router sends „ruf mich an“ there; `general` sees it too as the
fallback). Deliberately NOT in `presence`: „ruf alle zum Essen“ is one word away and this rings a real phone
(measured with `bin/measure-router.py --cases bin/router-cases-reminders.json`). 🛑 The cases must include the BARE „ruf mich an“ / „ruf mich bitte an“ / „kannst du mich anrufen?“: #1683 measured only „ruf mich an und sag mir …“, and moving `phone_call` out of `presence` left the bare forms in `presence` 10/10 without a call (#1694; fixed by naming them in the `reminders` description and an exception in `presence`, 90–96/105 → 105/105 on both instances). Rings `users.call_number` of the injected `user_id` --
the number is never a tool argument and is set only after a code call to it was confirmed
(`/api/preferences/call-number`). Piper speaks „Hier ist Renfield. <message>“ (8 kHz WAV, repeated when short,
≤ 58 s), sent as gateway command `place_call`; `call_result` other than `answered` falls back to a personal
notification with the message. Refused: auth off, `user_id`/`user_permissions` None, no `telephony.call`
(Admin + Familie by default), no confirmed number, over `TELEPHONY_CALL_PER_HOUR` (Redis, code calls included),
a call of the same user still running (lock, released by its `call_result`). Code call: 6 digits, attempts counted
atomically (5), at most 3 code calls per target number and day. The fallback notice is never spoken (`tts=False`)
and the pending entry is deleted only after it went out.
The gateway enforces its own limits (German targets only, fixed sender, one call at a time, per hour/day).

### `internal.forward_attachment_to_paperless`

Source: `services/chat_upload_tool.py`

- Forwards a chat-attached file to Paperless using real server-stored bytes — prevents the LLM from handling base64
  payloads it can't actually see.

### `internal.render_table` / `internal.render_list`

Source: `services/widget_tools.py`

- **Gen-UI** (item 10): the agent renders any answer (incl. RAG-backed) as a typed Lane-A `table`/`list` widget.
- It passes the structured `columns`/`rows` or `items` it computed; the tool validates them via
  `artifact_service.validate_artifact` (typed JSON from the agent, NEVER free-text parsing) and returns
  `data={"artifacts":[…]}`.

### `internal.weather_widget`

Source: `services/widget_tools.py`

- **Gen-UI**: wraps `mcp.weather.get_weather` (Open-Meteo MCP, `WEATHER_ENABLED`) and maps it to the `weather`
  artifact (current conditions + a daily forecast).
- Returns the raw data too so the agent can add a one-line spoken summary.
- `location` is optional. Without it the tool uses the installation's own place (`HOME_LOCATION`, else
  `KIOSK_WEATHER_LOCATION`); with neither set it declines and the agent asks. The agent passes a place only when
  the message or the conversation names one — a voice without a memory context has no other source, and a model
  left to fill a required field made one up.

### `internal.device_controls`

Source: `ha_glue/services/internal_tools.py`

- **Gen-UI INTERACTIVE**: reads fresh HA `get_states()`, filters to controllable light/switch/scene/climate (optional
  `room`), emits a `device_control` widget of toggles + brightness slider + scene-buttons + thermostat stepper.
- Interactions are NOT agent-mediated — a `device_action` WS frame gated on `HA_CONTROL` → `internal.device_action`
  (in `ha_glue`, `_HANDLERS`-only / not agent-advertised; allowlist incl. set_brightness/set_temperature with value
  clamping).

### `internal.presence_map`

Source: `ha_glue/services/internal_tools.py`

- **Gen-UI read-only**: groups currently-present users by room (presence service) → a `presence_map` widget.

### `internal.ingest_status`

Source: `services/kb_maintenance_tool.py`

- **Read-only pipeline status**: documents by status (pending/processing/completed/failed).
- Count of completed docs with **no searchable (embedded) chunk** — zero chunks OR only unembedded `parent` chunks
  (`_searchable_chunk_subquery`) — **split into `chunkless_reindexable` vs `chunkless_unindexable`**.
- Worker liveness + Redis queue depth, and the `paperless_state` filing breakdown (done/pending/failed/unfiled).
- Backs "wie ist der Verarbeitungsstatus?" / "sind alle Dokumente in Paperless?".

### `internal.reindex_documents`

Source: `services/kb_maintenance_tool.py`

- **Write/maintenance**: finds `completed` documents with **no searchable (embedded) chunk** (zero chunks OR only
  unembedded `parent` chunks — the 2026-07 parent-only blind spot) and enqueues a `user_reindex` worker task (purge +
  rebuild) for each.
- Same path as `POST /api/knowledge/documents/{id}/reindex`, batch-capped (default 200 / max 500), skips in-flight
  docs.
- **Skips genuinely-unindexable docs by default**, classified via `_unindexable_exists()` over
  `document_processing_history`: a completed run that produced 0 usable chunks AND either dropped everything at the
  quality gate or was an already-retried re-derivation. The `chunks_produced=0` guard keeps a doc that once produced
  chunks but lost them out-of-band REPAIRABLE.
- Reports `skipped_unindexable`; `force=true` reindexes them anyway.
- Filters unindexable in SQL so the cap applies to repairable docs (no cap-starvation).
- **Gated on `Permission.RAG_MANAGE`** when auth is on (auth off allowed; an authenticated low-privilege user and an
  unidentified turn are refused).
- Backs "Dokumente ohne Chunks neu indexieren".

### `internal.list_chunkless_documents`

Source: `services/kb_maintenance_tool.py`

- **Read-only**: lists the `completed` documents with **no searchable (embedded) chunk** (zero-chunk OR parent-only)
  **by name** (`generated_title → title → filename`), newest first, capped (default 50 / max 200).
- Each is **labelled REPAIRABLE vs UNINDEXABLE** (grouped in the output, same `_unindexable_exists()`
  classification).
- Backs "welche Dokumente haben keine Chunks?" / "nenne mir die Titel der leeren Dokumente" — the by-name complement
  to `ingest_status` (count) and `reindex_documents` (fix).

### `internal.list_unfiled_documents`

Source: `services/kb_maintenance_tool.py`

- **Read-only Paperless filing status BY NAME**, two modes:
  - (no query) lists the `completed` documents NOT successfully filed (`paperless_state` failed/pending) by name;
  - (with a `query`) reports a specific document's filing status — filed (+Paperless id) /
    in-Paperless-as-duplicate (done but unlinked) / failed / pending / not-intended (NULL, e.g. interactive uploads).
- **Owner-scoped** when auth is on: admin/single-user sees all; a non-admin only their OWN docs via the atom owner,
  INNER-joined fail-closed — the query mode is a corpus-wide name search that must not leak other users' document
  names.
- LIKE wildcards escaped.
- The Paperless id (in `data` and in the label of the answer text) only for a caller with `mcp.paperless.read`
  under auth (`services/paperless_visibility.py`; `None` denies); the filing status stays.
- Backs "welche Dokumente sind nicht in Paperless?" / "ist die Rechnung X abgelegt?".

### `internal.refile_to_paperless`

Source: `services/kb_maintenance_tool.py`

- **Write/maintenance**: re-files `failed` documents to Paperless — resets `failed→pending` + clears the terminal
  `paperless_task_id`, then enqueues a `paperless_refile` worker task.
- The backend NEVER OCRs — Docling stays in the worker. Flip-then-enqueue is crash-safe via the periodic reconciler's
  `pending` backstop; a Redis lease (same key as `paperless_reconciler`) prevents double-enqueue.
- Targets ONLY `failed`: pending are already reconciled, and clearing a live `pending` task_id would risk the
  duplicate-upload loop.
- Optional `query` to re-file one specific failed doc.
- **Gated on `Permission.RAG_MANAGE`**.
- Backs "lege die fehlgeschlagenen Dokumente in Paperless ab".

### `internal.paperless_dedupe`

Source: `services/paperless_dedupe_tool.py`. User-facing description: `docs/FEATURES.md`, "Duplikate selbst finden
und löschen (`internal.paperless_dedupe`)".

**Destructive maintenance**: finds duplicate Paperless documents and deletes the extras itself (keeps the
**lowest-id / oldest** copy).

What counts as a duplicate:

- PASS 1 — its file **checksum is identical** (byte-identical original — the exact primary signal, catches
  re-ingest-loop copies even when their title/date/page_count drifted), OR
- PASS 2 — **ALL its metadata is identical** (correspondent, document_type, creation date, title, **page_count**) OR
  its OCR is byte-identical. PASS 2 is for **re-scans** (differing OCR bytes, same metadata), which byte-identical
  matching never did.
- `paperless_dedupe_metadata_match_enabled` (default on) gates the metadata pass; OFF = byte-identical-only.
- The checksum + metadata identity come straight from `mcp.paperless.list_all_documents` (checksum + page_count, no
  per-document fetch); only the byte-identical OCR fallback calls `get_document`.
- Metadata delete requires a **non-empty title AND a present page_count** on every group member; if either is missing
  (empty title / older MCP with no page_count) the group falls back to byte-identical. An absent field isn't
  "identical" — never delete on a weak signal.

Enumeration:

- **Enumerates the FULL archive INDEX-INDEPENDENTLY** via `mcp.paperless.list_all_documents` (DB-ordered by id, fully
  paginated, carries checksum — renfield-mcp-paperless ≥1.11.0).
- A stale/partial Paperless search index can no longer hide copies, and a duplicate group whose >500 copies share ONE
  creation date is now reachable. The old `created_before` day-window sweep stalled there.
- That sweep is kept only as a fallback when the enumeration response lacks the `total_count` contract marker (e.g.
  an older MCP whose fuzzy-fallback returns a search result); the guard never accepts that as a complete sweep →
  never false-cleans.

Deletion:

- **Rate-limit-safe batched delete**: the Paperless MCP is 60/min rate-limited, so each call deletes up to
  `paperless_dedupe_delete_batch` (default 50) extras with **retry/backoff** on a rate-limit rejection, then reports
  how many **remain** so the caller re-runs to continue.
- It NEVER claims the archive is clean while copies remain. The 2026-07-27 bug: an unthrottled bulk delete had ~226
  of 317 rate-limit-rejected, yet the agent reported "316 deleted, clean".
- Deletion goes via `mcp.paperless.delete_document` (Paperless 2.x → recoverable **trash**).
- `dry_run=true` reports the full duplicate scope without deleting.

Gate: **`Permission.ADMIN`**, fail-closed: with auth on an unidentified turn (`user_permissions=None`) is DENIED — a bulk archive delete has a larger blast radius than the reversible tools. Auth off (single-user household) skips the gate.

Backs "finde und lösche die Duplikate in Paperless" / "räum die doppelten Dokumente auf".

### `internal.find_contact`

Source: `services/contact_point_tool.py` (#1240, `CONTACT_POINTS_ENABLED`, dark; design `docs/design/kg-contact-points.md`).

- `name`: the contact points of the entities with that exact name or alias (case-insensitive), optional `kind`
  (`phone` / `mobile` / `fax`). `number`: reverse lookup, "whose number is this?" (normalized to E.164).
- Read-only. Circle-filtered for the injected `user_id`, through BOTH `contact_points_circles_filter` and the entity
  filter: a value is never more visible than its entity or its source. A `user_id` in the arguments is ignored.
- Permission gate like the REST read: with auth on, an identified user without `kg.view` is refused
  (`user_permissions` injected by `action_executor`); an unidentified turn (`None`) reaches public values only.
- Role: `general` (`internal_tools: null`) carries it; `knowledge` has no agent loop (RAG path) and cannot call it.
  While the flag is on, `AgentRouter._build_role_descriptions` appends one sentence (`CONTACT_LOOKUP_ROUTE`) to the
  role that can run the tool (`contact_lookup_role_name`), so a phone question is routed there; flag off = the router
  prompt byte for byte as before. Measured 2026-11-26 (`bin/measure-router.py --cases bin/router-cases-contact.json`,
  `qwen3:8b`): phone questions to `general` 3/10 → 10/10, controls 39/60 → 57/60.
- Registered only while the flag is on (a dark instance's agent never offers it); the handler re-checks the flag (H4).
- Contact points never enter the general RAG context, only an answer that asks for them.

### `internal.scan_document_contacts`

Source: `services/contact_point_tool.py` → `services/document_contact_points.scan_documents` (#1240 stage 4).

- Backs "durchsuche meine Dokumente nach Telefonnummern" / "ergänze die Kontaktdaten aus den Dokumenten" — the same
  deterministic derivation as the ingest hook and `bin/backfill_document_contact_points.py`, over the stored chunk
  text of the asker's OWN documents (document atom owner = injected `user_id`; auth off = all documents). Idempotent;
  owner edits and removals survive (design §14).
- A WRITE: with auth on it needs `kg.manage` AND an identified user — an unidentified turn (`user_permissions=None`)
  is DENIED. Needs only `CONTACT_POINTS_ENABLED`, not the ingest flag.
- Answers with COUNTS only (added, already known, unresolved because the name is on several entities or missing,
  failed) — never a number, a name or a title. All documents failed = `success: false`.
- Time budget `SCAN_TIME_BUDGET_S` (60 s): the turn waits for it, so it stops between documents and reports
  `remaining`; idempotent, a second run finishes.
- Routing: the same `CONTACT_LOOKUP_ROUTE` sentence names it. Measured 2026-11-26 (`qwen3:8b`, 26 cases × 3, flag
  on): the five scan phrasings 15/15 → `general` without a pairing; with a pairing the English one went to
  `documents` 2/3. Controls 78/78 (no pairing).

### `internal.find_duplicate_documents`

Source: `services/document_dedupe_tool.py`. User-facing description: `docs/FEATURES.md`, "Duplikat-Erkennung".

**KB near-duplicate detection** (#1170, `DOCUMENT_DEDUPE_ENABLED`, dark).

Identifier pass:

- Finds two KNOWLEDGE-BASE documents that byte-hash ingest dedup misses (different `file_hash` — a re-scan /
  re-export / same invoice from two sources) yet share a **document-unique identifier**: a `document_facts`
  `category='identifier'` row with the same `(kind, normalized_value)`, e.g. the same invoice number.
- Gated by a **recurring-identifier frequency cap** so a Steuernummer/IBAN/Kundennummer on many docs never emits N²
  pairs.
- **Propose-only — never deletes**: each pair lands in `document_duplicate_proposals` for owner review (mirrors the
  KG-merge / PDF-split queues). The detector's idempotency guard skips a pair proposed under ANY status (durable
  reject).
- Per-user advisory lock `0x4444` on a dedicated connection; survivor = Paperless-linked > more facts > lower id.
- Distinct SCOPE from `paperless_dedupe` (which only dedupes Paperless) — the tool description disambiguates so
  "Duplikate in der Wissensbasis" routes here.

**Phase 2 SHIPPED** — owner review:

- `/brain/review` `DocumentDuplicatesSection`/`DocumentDuplicateCard` (survivor radio + per-pair
  **supersede-vs-delete** choice + 5s undo, mirrors `MergeProposalsSection`).
- Backed by owner-gated `POST /api/document-duplicates/{id}/{approve,reject}` →
  `DocumentDedupeService.resolve_proposal`/`reject_proposal`.
- **supersede** = recoverable: sets `documents.superseded_by_document_id` on the loser, which is then EXCLUDED from
  retrieval (`superseded_by_document_id IS NULL` added to `rag_service.list_documents`, `document_search` final
  fetch, `rag_retrieval` dense+bm25, `document_fact_retrieval` search/sqlite/obligations/is_visible).
- **delete** routes the loser through `RAGService.delete_document` (CASCADE-removes the proposal).
- Both claim the proposal `pending→approved` conditionally (double-resolve → no-op).

**Phase 3 SHIPPED**:

- (a) A **text-similarity signal** (`DOCUMENT_DEDUPE_TEXT_SIMILARITY_ENABLED`, separately dark):
  - a per-user **per-anchor HNSW top-k** neighbour search — a
    `CROSS JOIN LATERAL … ORDER BY content_embedding <=> anchor LIMIT k` that the
    `idx_documents_content_embedding_hnsw` index ACCELERATES: O(N·k·log N), NOT the O(N²) all-pairs cross-join a
    naive self-join would be. kNN is asymmetric so the caller dedups min/max.
  - It runs on `documents.content_embedding` (= mean of the doc's chunk embeddings, populated best-effort at ingest
    via `np.mean`, migration `pc20260901` + HNSW index, backfill `bin/backfill_document_content_embeddings.py`),
    catching re-scans/re-exports that share NO identifier.
  - High threshold `document_dedupe_text_threshold` (0.97) + propose-only keeps distinct-but-similar docs (two
    invoices from one vendor) apart.
  - Runs AFTER the identifier pass so it skips already-proposed pairs (`find_text_similar_pairs`, signal
    `text_similarity`).
- (b) An **autonomous scan** — the `document_dedupe` **Scheduled-Task built-in**
  (`services/scheduled_tasks/builtins.py`, mirrors `kg_reconciler`: per-user `run_for_user`, self-gates on
  `document_dedupe_enabled`, `list_owner_ids` enumerates `kb_document` atom owners), so detection runs daily without
  a chat prompt.

`_Pair` carries `signal`/`shared_key`/`similarity` for both passes. Migrations `pc20260830` + `pc20260901`, model
`DocumentDuplicateProposal` + `documents.superseded_by_document_id` + `documents.content_embedding`.

## Dispatch and dependency injection

Dispatch for these tools is a special case in `services/action_executor.py` that injects dependencies the generic
`intent.startswith("internal.")` hook path cannot provide:

- `mcp_manager`, `session_id`, and the authenticated `user_id` for `knowledge_search` / `list_my_memories` /
  `ingest_status` / `reindex_documents` / `list_chunkless_documents` / `list_unfiled_documents` /
  `refile_to_paperless` / `find_duplicate_documents` / `find_contact` / `create_reminder`;
- `session_id` for `create_reminder`;
- `user_permissions` for `reindex_documents`'s + `refile_to_paperless`'s `RAG_MANAGE` gate,
  `list_unfiled_documents`'s owner-scope admin check, `paperless_dedupe`'s and `system_health`'s `ADMIN` gate,
  `reextract_paperless_metadata`'s `RAG_MANAGE` gate and the `find_contact` / `scan_document_contacts` gates;
- `mcp_manager` for `weather_widget` / `paperless_dedupe`.

**Identity never comes from the parameter dict.** For every `internal.*` / `knowledge.*` intent the executor drops
`user_id` / `session_id` / `user_permissions` from the LLM-built parameters (`strip_server_injected_keys`) and hands
the authenticated values on as keyword arguments. ha_glue's tools get the caller through the `execute_tool` hook:
`ha_glue_execute_tool` builds `InternalToolService(caller_user_id=user_id)`, and the radio-favorite tools plus the Media
Follow Me session owner read `self._caller_user_id`. Until 2026-10-31 `knowledge_search` was dispatched WITHOUT
`user_id` and read it from the params instead (a stale comment claimed FastMCP injected it): with auth on the agent's
search ran as nobody and reached the public tier only, so a user's own documents were never found. The radio
favorites read it from the params too, i.e. were stored owner-less. With auth on, an UNIDENTIFIED turn (device token,
unrecognised voice) is refused by the three favorite tools rather than sharing the owner-less bucket; auth off keeps
the single shared list. Every `run_hooks("execute_tool", …)` call carries `user_id=` (the chat handler's
media-transport shortcut once passed none). Guarded by `tests/backend/test_internal_tool_identity.py`
(dispatch on real Postgres + an AST check of the executor body and of every handler module).

The render/weather tools' `data["artifacts"]` is collected by `chat_handler._collect_tool_artifacts` from
`agent_tool_results` and fed to `_emit_turn_artifacts` (both the single-agent and orchestration paths), the same
validate→emit→persist path as the sub-intent producers.

## Registering a NEW `internal.*` tool is two steps, not one

1. Add it to `InternalToolService.TOOLS` + `_HANDLERS` (it auto-registers in the tool registry).
2. Add the tool name to the relevant role's `internal_tools` list in **`config/agent_roles.yaml`**. This file is
   **ConfigMap-served** (`renfield-mcp-config`), NOT baked into the image, so prod needs the live ConfigMap patched
   too.

Two guards make a skipped step 2 visible. At start-up the backend logs one warning naming the `internal.*` tools no
role lists (after the plugins have registered theirs). And `tests/backend/test_internal_tools_without_a_role.py`
pins the core tools that are meant to stand outside every role; a new tool that lands there by omission fails it.

Skip step 2 and the agent reports "no tool available" even though the tool is registered — the router picks a role
and the role filters tools (e.g. `internal.bluetooth_scan` → `smart_home`, `internal.presence_history` →
`presence`). The `general` role has `internal_tools: null` = all tools.

A tool that is in `_HANDLERS` only (NOT `TOOLS`), such as `internal.device_action`, is frame-dispatched and never
agent-advertised.

A **plugin's** `internal.*` tools skip step 1: the plugin registers them itself through the `register_tools` /
`execute_tool` hooks (and gets the turn's identity from the hook kwargs). Step 2 is the same. Example: the role
`rental` lists the tools of the rental plugin (`renfield-plugin-rental`, README "Chat tools") — its four reading tools
(registered whenever the plugin is loaded) and the six draft tools, which exist **only while the plugin's
`RENTAL_AUTODRAFT_ENABLED` is on**. A role may name a tool that is not registered on an instance; it is simply not
offered there. Because the ConfigMap serves `agent_roles.yaml`, a plugin role reaches production only once
`renfield-mcp-config` is patched — merging the core change alone changes nothing live.

**`requires_tools`** (optional, per role): the tools without which the role is not offered to the router at all.
`rental` requires its six draft tools — with the plugin absent or `RENTAL_AUTODRAFT_ENABLED` off, the role is dropped
at startup and the router's role list is byte for byte that of a config without it (requests about a utility
statement go where they went before, `general` keeps every tool). The check runs once in `api/lifecycle.py`
(`_restrict_roles_to_registered_tools`) after `_load_plugin_module`, because the router is built before the plugins
register their hooks; a failing registration drops every role that requires tools (fail-closed). It is opt-in, never
inferred from `internal_tools`: `reminders` lists `internal.phone_call`, which core registers only while outbound
calls are on, and must stay available without it.

**Outstanding before `RENTAL_AUTODRAFT_ENABLED` goes on** (needs a live model endpoint, owner approval):
- `bin/measure-router.py` before/after the `rental` role description (agent-loop rule). Its `--dry-run` calls nothing
  and only prints the peer-rule blocks; its cases (`router-cases-peer.json`) are peer cases, so a rental case set
  (utility statement, meter of a rented flat vs. smart-home meter, document search vs. draft) has to be written first.
- `bin/measure-preselect.py` for `general`: it has `internal_tools: null`, so with the flag on EVERY user's
  `general` turn carries the ten rental tool descriptions in the pre-selection prompt — a known cost (prompt length,
  latency, mis-picks), unmeasured. `measure-preselect.py` has no offline mode (its `--url` defaults to the live model).
  Measured since (2026-12-23, `docs/design/agent-optimization-loop.md`): the flat list of all 114 tools left the
  tenant's own statement with the landlord's tools (0/5). Since the two-stage pre-selection (D8), a `general` turn first
  chooses an area by its `area` summary and sees the rental tools only when it chose `rental` (5/5).
- `max_steps: 20` for `rental` is a guess, not a measurement.
