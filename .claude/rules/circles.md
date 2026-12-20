---
paths:
  - "src/backend/services/circle_*.py"
  - "src/backend/services/atom_service.py"
  - "src/backend/services/*_retrieval.py"
  - "src/backend/services/polymorphic_atom_store.py"
  - "src/backend/services/kb_shares_service.py"
  - "src/backend/api/routes/atoms.py"
  - "src/backend/api/routes/circles.py"
  - "src/backend/services/rag_service.py"
---
# Circles v1 — access tiers on every retrievable row

Loaded only when a circle / atom / retrieval service is read. Long form: `docs/CIRCLES.md` (model, data tables, full
route + frontend-page inventory), `docs/SECOND_BRAIN.md` (the four subsystems circles protect). Sibling rules:
`documents-facts.md`, `obligations.md`, `notes-wissen.md`.

| tier | name | meaning |
|---|---|---|
| 0 | self | owner-only |
| 1 | trusted | 1-3 closest people |
| 2 | household | family / housemates |
| 3 | extended | named outsiders |
| 4 | public | anyone |

## The access rule — one filter, in SQL
- Access to a source row = **OWNER** OR **tier == public** OR **explicit grant** (`atom_explicit_grants`) OR
  **tier-reach through circle membership** (`circle_memberships`). `rag_retrieval`, `kg_retrieval`,
  `memory_retrieval` push this 4-branch filter into SQL via `services/circle_sql.py` — never add a second, unfiltered
  read path next to it.
- `AUTH_ENABLED=false` short-circuits the filter (single-user mode sees everything).
- Documents/chunks/facts carry a 6th branch (#1850): `atom_permission_grants` on `d.atom_id` opens the row to every
  ACTIVE user whose CURRENT role holds the permission — evaluated at query time, so it follows the role. 🛑 Never sync
  per-user grants for a role instead: a forgotten role-change path leaves a former admin reading.
- 🛑 `atom_explicit_grants.origin`: NULL = share-derived (move + revoke delete it, legacy audit counts it),
  `'addressee'` = co-addressee (#1850, belongs to the document). A new single-document grant needs its own origin.
- **Callers MUST pass `user_id=asker_id`** — to memory retrieval and to every `rag.search()` call. `None` reduces to
  public-tier-only when auth is on (silently: no error, just missing results).
- The document owner-branch in `circle_sql` has an atom-owner fallback so null-KB / global-RAG docs reach their owner —
  ONLY where `kb.owner_id` IS NULL; a KB that names an owner decides alone (#1469, pre-#1460 two-owner rows).
- 🛑 REST document READS use the same predicate (`services/document_access.py`: filter + `kb.all`; `is_public`
  opens no document, only the KB itself in the KB list) — and NONE without a KB rung above `kb.none` (Gast, Kiosk). Never decide a document read by KB levels again; KB levels
  gate writes, upload, delete, shares (#1469, `docs/CIRCLES.md`).
- Behavioural change vs pre-circles: `ConversationMemoryService.retrieve()` respects circle reach — tier-2 household
  peers see each other's household-tier memories (it used to filter strictly `user_id == asker_id`).

## Der föderierte Zweig (`PeerScope`)
- Föderiert = `peer=PeerScope(owner_id, tier)` bis in `circles_filter_clause`. Owner- und
  Grant-Zweig entfallen; es bleibt `(public) OR (owner = :peer_owner AND :peer_tier <= tier)`.
- 🛑 **Beide Hälften tragen.** Ohne die Eigentümer-Bindung sähe der Peer seine Stufe bei JEDEM
  Eigentümer. Die Stufe steht an der PAARUNG (`peer_users.granted_tier`), nie in `circle_memberships`.
- 🛑 **Im peer-Zweig entsteht KEINE `:asker_id`** — es gibt dort keine fragende lokale Person.
  Wer sie wieder einführt, baut F-ID-3 neu: bis 2026-10-27 war sie `PeerUser.remote_user_id`,
  eine fremde Zahl in einer Spalte mit FK auf `users.id`; das brach x-idras Paarung am
  Fremdschlüssel und band im Haushalt still die falsche Person (BL-0135).
- 🛑 `skill_service.py:443ff` trägt eine ZWEITE, handgeschriebene Kopie des Prädikats — ein
  Umbau hier erfasst sie nicht. Hergang: `docs/design/federation-identity-mapping.md`.
- 🛑 **BENUTZEN prüft keinen Eigentümer** (`mcp_client.py`: `id` + `revoked_at IS NULL`), SEHEN
  schon — ausser mit `FEDERATION_PEERS_VISIBLE_TO_ALL` (dunkel): dann listet `GET /federation/peers`
  alle aktiven Kopplungen, Widerruf = Eigentümer oder `admin` (namentlich geprüft, fail-closed),
  sonst dasselbe 404. Flag aus = byte-identisch (`response_model_exclude_unset`).
- 🛑 **Nie Stufe 0 an eine Gegenstelle (#1689):** `granted_tier` liegt in 1..4 — Route, `pairing_service`
  (`_refuse_ungrantable_tier`, auch im einzigen Schreiber `_upsert_peer_user`), `PeerScope.__post_init__` (fail-closed:
  die Anfrage endet FAILED) und CHECK `ck_peer_users_granted_tier`. Ein neuer Schreiber geht durch `_upsert_peer_user`.
- 🛑 `granted_tier` gilt HEREIN (was die Gegenseite von uns erhält). Was ein lokales Konto DORT
  erhält, steht in deren Zeile — nie aus unserer Stufe ableiten oder so beschriften.
- 🛑 `linked` = Verknüpfung des AUFRUFERS; fremde Verknüpfungen werden nicht gelesen,
  `remote_user_id` geht an Nicht-Eigentümer leer.
- 🛑 **Niemand verknüpft ein ANDERES Konto** — das verknüpfte Konto kommt aus der Sitzung, nie aus dem Rumpf
  (`POST /user-links`: `admin` nur für sich selbst; Handschlag: nur der Eigentümer der Kopplung). Einen fremden
  `querier_ref` gibt keine Route heraus. Widerruf der Kopplung LÖSCHT ihre Verknüpfungen, ebenso das
  Neukoppeln einer WIDERRUFENEN (die Zeile lebt unter derselben `id` wieder auf); ein deaktiviertes Konto wird nicht bedient. `docs/FEDERATION_PAIRING.md` §3b.
- 🛑 **Eine laufende Anfrage überlebt weder ihre Kopplung noch ihre Verknüpfung.** Der gemappte Pending-Satz trägt
  `link_id`; beides wird vor dem Abruf, vor der Synthese, vor dem Speichern und bei jedem Poll erneut an der DB
  geprüft (`_standing_refusal`). Verknüpfung weg = ABGELEHNT wie eine unbekannte Anfrage, NIE Rückfall auf die Stufe.
- 🛑 **Der Instanzname (`remote_instance_name`) ist ANZEIGETEXT der GEGENSEITE** — nie Kennung oder Teil von
  `peer_<id>`; einziger Schreiber `federation_instance_name.py`, erst NACH Signatur und Peer-Nachschlag. In den
  Prompt nur mit eigenem Schalter je Prompt (`…_PEER_NAME_IN_TOOL_DESCRIPTION_ENABLED`, `…_IN_ROUTER_PROMPT_ENABLED`; beide aus): begrenzt Form und Länge, nicht Inhalt.
- 🛑 **Ein Ping ist keine Anfrage:** `last_seen_at` bleibt „letzte ANFRAGE", keine Prüfprotokoll-Zeile;
  `unsupported` ist UNBEKANNT. Die Route ist ohne Kopplung erreichbar: alles, was SCHREIBT, steht hinter
  dem Kopplungs-Nachschlag; Rumpf ≤ 4096 Byte auf der Leitung, komprimiert = abgelehnt (beide Richtungen).
- 🛑 **Die periodische Erreichbarkeitsprüfung ist eine GENEHMIGTE AUSNAHME von der Kein-Polling-Regel**
  (Eigentümer, 2026-11-14) — Grund und Grenzen: `docs/FEDERATION_PAIRING.md` §3a, nicht erweitern.

## Writing source rows
- Tables: `atoms` (polymorphic registry), `circles` (per-user dimension config), `circle_memberships`,
  `atom_explicit_grants`. Denormalized `circle_tier` + `atom_id` live on `document_chunks`, `kg_entities`,
  `kg_relations`, `conversation_memories`, `notes`, and — since auth-on §8.1 — `conversations` and `meetings`
  (both `atom_id` NULLABLE there: a row nobody owns has no owner to hang an atom on; see `chat-branching.md`).
- Create a source row via `AtomService.create_with_source`, **never a direct INSERT** (the denormalized columns and
  `atoms.policy` drift apart otherwise). Change a tier only through `AtomService` — it owns the **tier cascade**
  (entity → incident relations; `kb_document` → its facts `WHERE NOT tier_overridden`).
- A KB-level share is a `kb_shares` row, evaluated at QUERY time, so it covers later documents; KB level comes ONLY from `kb_shares` — a document grant opens that document, not the KB (#1446; backfill precondition in `docs/CIRCLES.md`, branch 5). 🛑 With auth on, `can_access_atom` decides `kb_document`/`document_fact` atoms through the SAME `circle_sql` predicate (#1463) — never a second Python copy of the document rule.
- **A membership has a DIRECTION.** `cm.circle_owner_id` keys on the ROW's owner, `cm.member_user_id` on the asker —
  so "A is in B's circle" lets A read B's atoms, never the reverse. A shared artifact owned by a DEVICE account
  (a satellite room history, `chat-branching.md`) therefore needs members inside the DEVICE's circle; the
  reverse row only lets the device read. `bin/backfill_household_tiers.py` writes both.
- `services/circle_resolver.py` = `PolicyEvaluator` + cache, for access checks outside the SQL paths.
- `services/polymorphic_atom_store.py` = cross-source RRF; it emits per-entity `kg_node` + per-relation `kg_edge`
  atoms (`KGRetrieval.get_relevant_atoms`), while the agent's string context (`get_relevant_context`) is unchanged.
- 🛑 A caller that opens a FRESH session and queries the store at once passes `source_sessions` (one bounded,
  process-wide `SourceSessions`): eight sources on one cold session crash all but one. There the slot (and the
  session) covers ONE STATEMENT, never a source call — sources call model servers in between and must hold
  nothing meanwhile. Whether the fan-out WRITES follows `query(federated=…)`, never the regime: federated = PURE
  READ (`track_access`, `record_shadow_log` off — a new writing source needs its own switch); own sessions are
  READ ONLY transactions and refuse a call that is not federated. Scope (`asker_id`, `peer`) is identical.

## Extraction WRITES are ownership-gated separately from retrieval
`_apply_update_v2` / `_apply_delete_v2` and the v1 contradiction path take the row to mutate from an LLM-supplied
`target_id`, and `services/memory_ops.validate_against_candidates` checks **membership in the candidate set only —
never ownership**. So the apply layer enforces it:
- an identified turn is scoped by `user_id == asker_id` (WHERE clause in v2, `_extraction_target_owned` re-check in v1);
- a turn with **no identity is refused outright while auth is on** (`_identity_scoped_write_denied`) — `user_id` is
  `None` for every device / satellite / unidentified-voice turn, and the candidate filter then degrades to public-tier,
  i.e. other users' rows.
- `AUTH_ENABLED=false` is one trust domain (filter bypassed, every row carries the same `_resolve_owner_user_id`
  fallback owner) and keeps its unscoped behaviour. Test: `tests/backend/test_memory_ownership_guard.py`.

## Das Prüfprotokoll hält die IDENTITÄTSGRUNDLAGE fest
`federation_query_log` trägt seit 2026-10-29 `direction` (`asked`/`answered`) und `identity_basis`
(`mapped`/`peer_tier`). 🛑 Vorher schrieb **nur die Fragerseite** (`mcp_client.py`, ein einziger Aufrufer), und damit
stand nirgends, ob eine Antwort mit der vollen Reichweite der verknüpften Person oder nur auf der gewährten Stufe
zustande kam — beim ersten erfolgreichen Zug war das hinterher nur noch zu erschliessen, weil der Pending-Satz mit
`mapped` im Arbeitsspeicher liegt.
🛑 **Der ANTWORTENDE schreibt es**, nicht der Frager: die Instanz, deren Daten gelesen wurden, verzeichnet den
Zugriff. Ein Vermerk auf der Fragerseite wäre die Behauptung der Gegenseite über ihre eigene Zugriffsentscheidung.
🛑 `user_id` heisst durchgehend „die lokale Person, deren Reichweite benutzt wurde" — gemappt die verknüpfte Person,
im Rückfall der Eigentümer der Paarung. Darum tragen ANFRAGE-Zeilen sie immer; `identity_basis` ist nullable, weil
Bestandszeilen und Frager-Zeilen es nicht WISSEN und ein Vorgabewert Unwissen als Tatsache ausgäbe.
🛑 **Die Ansicht (`/brain/audit`) darf aus Unwissen keine Behauptung machen.** Fehlt `identity_basis`, zeigt sie
**nichts** — nicht „als fremde Instanz“, denn das unterstellte die ENGERE Stufe für Züge mit voller Reichweite.
Ein unbekannter dritter Wert wird **roh** angezeigt, nie in den `peer_tier`-Zweig geleitet; darum trägt der
TypeScript-Typ `(string & {})` und `basisHelpKey()` einen dritten Zweig.
Die FARBE ist aus demselben Grund dreiwertig (`basisBadgeClass()`): dasselbe Grau wie `peer_tier` waere die
engere Behauptung im Bild statt im Wort, und die Farbe liest man zuerst.
🛑 Der Antwortende fuehrt `peer_display_name` auf dem Pending-Satz MIT — ein Schnappschuss des Zeitpunkts,
kein Nachschlagen beim Schreiben (die Paarung kann spaeter umbenannt oder widerrufen sein). Zeilen vor dem
2026-10-29 tragen dort leer; die Ansicht faellt dann auf den Schluessel zurueck, nie auf einen Platzhalter.
Der Instanzname ist ein ZWEITER Schnappschuss (`peer_instance_name_snapshot`): alte Zeilen zeigen die Person allein.
🛑 **Ein ABGEBROCHENER Zugriff wird verzeichnet, und zwar als `aborted`, nicht als `unknown` oder `failed`.**
Die Fragerseite schreibt ihren Vermerk in einem `finally` (`mcp_client.py`); der Antwortende hatte das bis zum
2026-10-29 NICHT — sein `except CancelledError` warf ohne Vermerk, also verlor ausgerechnet die Seite, die den
FREMDEN Zugriff verzeichnet, die Zeile. Die Trennlinie ist `_retrieve`: `pending.retrieved_count` ist `None`,
solange nichts gelesen wurde, danach die Trefferzahl (`0` = gelesen, nichts gefunden — nicht dasselbe).
Ein Abbruch NACH dem Abruf ist kein Fehlschlag, sondern ein geglückter Zugriff ohne Auslieferung; unter den
Fehlschlägen begraben sähe das Protokoll ruhiger aus, als es war.
🛑 **Eine FERTIGE, nicht abgeholte Antwort, die ein Widerruf wegnimmt (Purge nach dem Commit — der Regelfall —,
abgelehnter Poll, Speicherfehler), wird in DERSELBEN Zeile berichtigt** (`mark_answer_not_handed_over`:
`success` → `aborted`, Stufe `after_answer`, Auszug entfernt) — nie eine zweite Zeile, idempotent (nur `success`
passt). Die Ursache steht als CODE am Kopf von `error_message` (`outcome_code`); der Satz dahinter ist Anzeige.
🛑 **Ein WIDERRUF (Kopplung, Verknüpfung) ist eine Zeile mit `direction='revoke'`, in DERSELBEN Transaktion**
(`federation_audit.record_revocation`): `identity_basis` = `owner`/`self`/`admin`, `query_text` = JSON nur aus
Kennungen, kein Text der Gegenseite; je entfernter Verknüpfung EINE Zeile. 🛑 `user_id` bleibt dort NULL — der
Fremdschlüssel hat keine Löschregel, die Zeile verfällt nie, das Konto wäre sonst für immer unlöschbar. Sie ist keine Anfrage: wer Anfragen listet, zählt
oder löscht, filtert auf `QUERY_DIRECTIONS` — sonst zeigt die Ansicht den Widerruf als gestellte Frage.
