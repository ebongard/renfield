---
paths:
  - "src/backend/services/*_tool.py"
  - "src/backend/services/action_executor.py"
  - "config/agent_roles.yaml"
  - "src/backend/services/agent_tools.py"
  - "src/backend/ha_glue/services/internal_tools.py"
  - "src/backend/services/widget_tools.py"
---
# Internal agent tools (`internal.*`)

Loaded only when an internal-tool file, `action_executor.py` or `config/agent_roles.yaml` is read.
Full table (every tool, purpose, source, gate): `docs/INTERNAL_TOOLS.md`.

## Registering a NEW tool is TWO steps, not one
1. Add it to `InternalToolService.TOOLS` + `_HANDLERS` (it auto-registers in the tool registry).
2. Add the tool name to the relevant role's `internal_tools` list in `config/agent_roles.yaml`. That file is
   **ConfigMap-served** (`renfield-mcp-config`), NOT baked into the image — prod needs the live ConfigMap patched too.
- Skip step 2 → the agent reports "no tool available" although the tool is registered: the router picks a role and
  the role filters tools (e.g. `internal.bluetooth_scan` → `smart_home`, `internal.presence_history` → `presence`).
- The `general` role has `internal_tools: null` = all tools.
- Guards: a start-up warning names the `internal.*` tools no role lists; `test_internal_tools_without_a_role.py`
  pins the core set meant to have none — a new tool there by omission fails it.
- Plugin tools in a role need step 2 too — the ConfigMap-served `agent_roles.yaml` (`renfield-mcp-config`) patched; conditional ones go in `requires_tools`.
- `_HANDLERS`-only (NOT in `TOOLS`) = frame-dispatched, never agent-advertised (`internal.device_action`, reached
  only via the `device_action` WS frame). Do not add such a tool to `TOOLS`.

## Identity is injected, never taken from LLM params
- `services/action_executor.py` special-cases these tools because the generic `intent.startswith("internal.")` hook
  path cannot provide `mcp_manager`, `session_id`, the authenticated `user_id` or `user_permissions`.
- A handler must never read `user_id` / `session_id` / permissions from the tool arguments: the executor strips them
  (`strip_server_injected_keys`), ha_glue reads `self._caller_user_id`. Guard + history: `test_internal_tool_identity.py`, `docs/INTERNAL_TOOLS.md`.
- A new tool that needs one of these must be wired into that special case, or it silently gets none.
- Widget tools return `data["artifacts"]`; `chat_handler._collect_tool_artifacts` → `_emit_turn_artifacts` validates,
  emits and persists. Typed JSON from the agent via `artifact_service.validate_artifact`, NEVER free-text parsing.

## Permission gates (fail-closed)
`AUTH_ENABLED=false` skips every gate. With auth ON an authenticated low-privilege user is always refused — but an
UNIDENTIFIED turn (`user_permissions=None`: device/satellite token, unrecognized voice) is NOT treated the same everywhere:
- **`None` allowed** (so spoken commands keep working): ONLY `HA_CONTROL` on `internal.announce_in_room`,
  `internal.broadcast_announcement` and `internal.device_action` (`_HA_CONTROL_GATED_TOOLS`, `ha_glue/bootstrap.py`),
  and `internal.find_contact` (public values via the circle filter).
- 🛑 **An unidentified person gets no admin tool** (owner decision 2026-12-07): `ADMIN` / `RAG_MANAGE` gates use
  `services/tool_gate.lacks()` — under auth an absent list lacks everything. Never write
  `if auth_enabled and user_permissions is not None`. Covers `system_health`, `reindex_documents`,
  `refile_to_paperless`, `reextract_paperless_metadata`.
- 🛑 A tool that reads "the caller's own" data refuses a turn without a user under auth (`anonymous_under_auth`) —
  the owner resolver's fallback is the FIRST user (`list_my_memories`, `list_chunkless_documents`,
  an attachment id without a session).
- **`None` DENIED** (larger blast radius): `Permission.ADMIN` on `internal.paperless_dedupe` (bulk archive delete) and
  `HA_CONTROL` on the `device_action` frame (`chat_handler`: `auth_enabled and user_id is None` → refuse), which also
  re-validates domain, action and entity; `internal.phone_call` (`telephony.call`, rings a real phone, #1683);
  `internal.list_calls` (active human account). 🛑 It returns NUMBERS AND TIMES ONLY: never add a field that
  carries a caller's words or a contact name, and keep `clean()` re-validating the gateway's answer.
  Check the code before assuming which group a new gate belongs to.
- `internal.list_unfiled_documents` is owner-scoped: admin/single-user sees all, a non-admin only their OWN docs via
  the atom owner, INNER-joined fail-closed (its `query` mode is a corpus-wide name search); LIKE wildcards escaped.
- `internal.list_my_memories` reads only the authenticated user's own memories.
- `internal.list_reminders` / `internal.cancel_reminder` are owner-scoped for EVERYONE, admins included (unlike
  `GET /api/reminders`); an unidentified turn reaches only ownerless reminders — deliberately not refused (#264).
- `internal.knowledge_search`: fact-source titles are circle-filtered separately (`_visible_document_meta`); a
  non-visible source becomes a generic `Dokument {id}` label with no chip.

## H4 — handlers re-assert their runtime flag
A tool re-checks its feature flag in-handler and refuses rather than persist something nothing will ever act on:
`internal.create_reminder` / `list_reminders` / `cancel_reminder` → `settings.proactive_reminders_enabled`;
`internal.find_duplicate_documents` → `DOCUMENT_DEDUPE_ENABLED` (dark); `internal.find_contact` and
`internal.scan_document_contacts` → `CONTACT_POINTS_ENABLED` (dark, also only REGISTERED while on). The scan is a
WRITE: `kg.manage`, unidentified turn DENIED, owner-scoped to the injected `user_id`.

## Destructive / write tools — safety properties
- `internal.paperless_dedupe`: a THIN CALLER of `mcp.paperless.dedupe_documents` (the logic lives in the Paperless MCP).
  Keeps the lowest-id copy, deletes to recoverable trash, batched (`paperless_dedupe_delete_batch`, 50) against the
  60/min limit; NEVER claims clean while copies remain; never deletes on a weak signal (metadata match needs a title
  AND `page_count` on every member, else byte-identical only); no `total_count` = never a full sweep.
- `internal.find_duplicate_documents`: propose-only, never deletes (`document_duplicate_proposals`, advisory lock
  `0x4444`); a pair proposed under ANY status is skipped (durable reject).
- `internal.refile_to_paperless`: targets ONLY `failed` — clearing a live `pending` `paperless_task_id` risks the
  duplicate-upload loop; the backend never OCRs (enqueue a `paperless_refile` worker task).
- `internal.reindex_documents`: skips unindexable docs unless `force=true`; SQL filter, so the cap (200/500) hits repairable docs.

## Ein gepaarter Peer kann in der Positivliste NICHT stehen
`mcp_servers` je Rolle ist ein **exakter** Namensvergleich (`agent_tools.py`), ein Peer-Server heißt `peer_<id>` und
entsteht beim Paaren — der Name ist beim Schreiben der Konfiguration unbekannt. Darum `federation: true` an der Rolle,
erkannt am **Transport** (`MCPManager.is_federation_server`), nie am Namenspräfix: das Präfix lebt in
`peer_mcp_registry` und würde zwei getrennt gepflegte Dateien aneinanderbinden.
🛑 **Gemessen 2026-10-29: der fertige Föderationskanal hatte NIE einen Aufrufer** — gepaart, verknüpft,
`federation_query_log` 0 Zeilen auf beiden Instanzen, weil `documents` nur `[paperless, email, scanner]` listet. Die
Zwei-Schritt-Falle oben, aber mit **unmöglichem** zweitem Schritt.
🛑 Die Rollenkonfiguration ist **nicht** die Sicherheitsgrenze. Was der Peer herausgibt, entscheidet die
**Antwortseite** zirkel-skaliert gegen die verknüpfte Identität; die Rolle entscheidet nur, ob die FRAGE die Instanz
verlässt und ob das Werkzeug den Vorauswahl-Prompt belastet (Föderationswerkzeuge tragen keinen `hint`).
🛑 Drei Stellen lesen `role.mcp_servers`, nicht eine: `agent_tools.py` (Filter), `agent_router._filter_available_roles`
(Verfügbarkeit — `connected_set` enthält Peers) und `agent_router.role_for_intent` (die „Korrigieren"-Zuordnung, die
für Peer-Intents nie eine Rolle fand). Wer nur den Filter anfasst, lässt zwei stille Lücken stehen.
🛑 Router UND Planer tragen dafür eine eigene Peer-Regel (nur bei Kopplung); Wortlaut nur nach `bin/measure-router.py` ändern — `docs/FEDERATION_PAIRING.md` §1.
- **Eine Verweigerung wegen Recht oder Identität trägt `permission_denied`** (`tool_gate.refused(...)`): ein
  Sprachzug liest das Feld und spricht dann den festen Verweigerungssatz. Ausgeschaltete Funktion oder fehlender
  Parameter ist KEINE Verweigerung.
