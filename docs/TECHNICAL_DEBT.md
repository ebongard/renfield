# Technical Debt - Renfield System

Dieses Dokument enthält eine umfassende Analyse der technischen Schulden im gesamten Renfield-System.

**Letzte Aktualisierung:** 2026-12-08 (Release v2.25.0: Übersicht um den offenen WebSocket-Posten #1570 ergänzt, Zeilenzahlen Backend #3 und Frontend #6, Error Boundaries Frontend #7 und Test-Coverage nachgemessen; Infrastruktur I1 laut `CHANGELOG.md` als behoben vermerkt.)

**Vorher, 2026-09-27** (Lint-Tor reparierbar gemacht — es lief seit seiner Einführung **nie**: `pyproject.toml` fehlt im Backend-Bild UND `ruff` ist dort nicht installiert; siehe `bin/lint-backend.sh`. Damit sichtbar geworden: eine Fail-Closed-Sicherheitsprüfung, die eine doppelte Testmethode verdeckte, drei tote Mocks, ein Test, der den Fehlerpfad für Erfolg nahm, und der latente Hook-Fehler im `TierPicker`. Beide Torhälften stehen jetzt auf 0 Fehlern. Dazu drei Flags, die das Einschalten nicht überlebten.)

**Vorher, 2026-07-23** (Infrastruktur I1 KORRIGIERT: Harbor-Slowness vom Heim-Netz = **WAN-Hairpin über die Public-IP**, upload-gedeckelt ~72 Mbit/s — KEIN PMTUD-Blackhole [sauberer Push: 0 Retrans, 0 frag-needed]. the build box löst Harbor auf die Public-IP auf, weil der einzige TLS-Endpoint öffentlich ist. Fix: LAN-direkter `ctr import` › interner TLS-Endpoint + Split-Horizon-DNS. KEINE Firewall-Änderung. Vollanalyse: `../public_k8s/docs/harbor-slow-from-home-lan.md`)

---

## Übersicht

| Bereich | Kritisch | Mittel | Niedrig | Offen | Behoben |
|---------|----------|--------|---------|-------|---------|
| Backend | 0 | 2 | 1 | 3 | 13 |
| Frontend | 0 | 0 | 2 | 2 | 6 |
| Satellite | 0 | 0 | 0 | 0 | 6 |
| Infrastruktur | 0 | 0 | 0 | 0 | 7 |
| **Gesamt** | **0** | **2** | **3** | **5** | **32** |

Stand 2026-12-08 — gezählt sind die nicht durchgestrichenen Posten (Backend #3, #12, WebSocket #1570; Frontend #6, #7). Infrastruktur I1 ist laut `CHANGELOG.md` behoben (siehe §Infrastruktur).

**~~Offen (🟡):~~ ✅ Behoben laut `CHANGELOG.md` (v2.25.0, „Infrastruktur“; dokumentiert 2026-07-23, #1034):** Infrastruktur **I1** — Harbor push/pull vom Heim-Netz langsam (**WAN-Hairpin über die Public-IP**, upload-gedeckelt ~72 Mbit/s; KEIN MTU/Blackhole — sauberer Push 0 Retrans/0 frag-needed). Ursache: the build box löst Harbor auf die Public-IP auf (einziger TLS-Endpoint ist öffentlich). Fix: LAN-direkter `ctr import` › interner TLS-Endpoint + Split-Horizon-DNS. Siehe §Infrastruktur + `../public_k8s/docs/harbor-slow-from-home-lan.md`.

---

## Backend

### ~~🔴 Kritisch~~ → ✅ Behoben

#### ~~1. God Class: main.py (2130 → 337 Zeilen)~~ ✅ Behoben

**Status:** Behoben am 2026-01-25

**Ursprüngliches Problem:** Die Datei `src/backend/main.py` enthielt zu viele Verantwortlichkeiten:
- FastAPI App-Konfiguration
- WebSocket-Handler (Chat, Device, Satellite)
- Lifecycle-Management
- Streaming-Logik

**Lösung:**
- ✅ Phase 1: Shared Utilities extrahiert
  - `api/websocket/shared.py` erstellt
  - `ConversationSessionState`, `RAGSessionState`, Helpers ausgelagert
- ✅ Phase 2: WebSocket-Handler extrahiert
  - `api/websocket/chat_handler.py` (~370 Zeilen)
  - `api/websocket/satellite_handler.py` (~550 Zeilen)
  - `api/websocket/device_handler.py` (~530 Zeilen)
- ✅ Phase 3: Alte Handler entfernt

**Ergebnis:**
- main.py: 2130 → 337 Zeilen (**84% Reduktion**)
- Alle 558 Tests bestanden

**Neue Struktur:**
```
api/
├── lifecycle.py         ✅ Startup/Shutdown management
├── websocket/
│   ├── __init__.py      ✅ Router exports
│   ├── shared.py        ✅ Shared utilities
│   ├── chat_handler.py  ✅ /ws endpoint
│   ├── device_handler.py ✅ /ws/device endpoint
│   └── satellite_handler.py ✅ /ws/satellite endpoint
└── routes/
    └── ... (unchanged)
```

---

#### 2. ~~Bare Except Clauses (6 Stellen)~~ ✅ Behoben

**Status:** Behoben am 2026-01-25

**Änderungen:**
- `main.py:1945` → `except Exception:`
- `output_routing_service.py:305` → `except Exception:`
- `device_manager.py:211, 573` → `except Exception:`
- `satellite_manager.py:164, 481` → `except Exception:`

---

### 🟡 Mittel

#### 3. Große API-Route-Dateien (teilweise behoben)

| Datei | Vorher | 2026-01-25 | 2026-09-20 | 2026-12-08 | Status |
|-------|--------|------------|------------|------------|--------|
| `ha_glue/api/routes/rooms.py` (umgezogen aus `routes/rooms.py`) | 1024 | 875 | 964 | 965 | ✅ Schemas extrahiert; beobachten |
| `routes/knowledge.py` | 1019 | 1076 | 1665 | 1977 | ⬜ über der Schwelle — Split ist ein eigenes Arbeitspaket (M) |
| `routes/speakers.py` | 650 | 650 | 865 | 876 | beobachten |

**Schwelle:** ab ~1500 Zeilen wird ein Split zum Arbeitspaket (Sub-Router je Fachbereich, wie bei `rooms.py`).

**Änderungen (2026-01-25):**
- `rooms_schemas.py` (182 Zeilen) - Pydantic Models extrahiert
- `knowledge_schemas.py` (117 Zeilen) - Pydantic Models extrahiert

---

#### ~~4. Hardcoded Fallback-Werte~~ ✅ Behoben

**Status:** Behoben am 2026-01-25

**Ursprüngliches Problem:** Fallback auf `localhost` funktioniert nicht in Container-Umgebungen.

**Lösung:** Neues Config-Setting `BACKEND_INTERNAL_URL` (Default: `http://backend:8000`) als Fallback statt localhost.

---

#### ~~5. Print Statements in CLI-Tools~~ ✅ Entfernt

**Status:** Entfernt am 2026-02-11

**Lösung:** CLI-Test-Tools (`test_plugins.py`, `test_url_encoding.py`, `test_error_handling.py`) wurden zusammen mit dem Legacy-Plugin-System entfernt.

---

#### ~~6. Fehlende Type Hints~~ ✅ Verbessert

**Status:** Verbessert am 2026-01-25

**Änderungen:**
- `ollama_service.py`: `ensure_model_loaded() -> None`
- `audio_output_service.py`: `_ensure_cache_dir() -> None`, `_cleanup_old_cache_files() -> None`
- TYPE_CHECKING Imports für Message hinzugefügt

**Empfehlung:** Weitere Type Hints schrittweise hinzufügen, mit `mypy` prüfen.

---

#### ~~7. Ollama Service Größe (966 → 773 Zeilen)~~ ✅ Teilweise behoben

**Status:** Teilweise behoben am 2026-01-25

**Änderungen:**
- `services/conversation_service.py` erstellt (~300 Zeilen)
- Conversation-Methoden aus OllamaService extrahiert
- OllamaService delegiert jetzt an ConversationService (Rückwärtskompatibilität)
- Reduktion: 966 → 773 Zeilen (**20% Reduktion**)

**Neue Struktur:**
```
services/
├── ollama_service.py       (773 Zeilen) - LLM, Intent, RAG
├── conversation_service.py (300 Zeilen) - Conversation Persistence (NEU)
└── rag_service.py          - Document Management (bestehend)
```

**Verbleibend:** Intent-Extraction könnte noch separiert werden.

---

#### ~~8. Duplizierte Ollama Client-Instantiierungen (5 Stellen)~~ ✅ Behoben

**Status:** Behoben am 2026-02-05

**Ursprüngliches Problem:** `ollama.AsyncClient(host=...)` wurde an 5 Stellen separat instanziiert mit duplizierter URL-Resolution-Logik (ollama_service, agent_service, agent_router, rag_service, intent_feedback_service).

**Lösung:**
- `utils/llm_client.py` erstellt: `LLMClient` Protocol (structural typing) + Factory mit URL-basiertem Caching
- `get_default_client()` für `settings.ollama_url`
- `get_agent_client(role_url, fallback_url)` für Agent-URL-Priorisierung
- 13 neue Tests in `tests/backend/test_llm_client.py`

---

#### 12. `procedural_skills.status` — Partial Index nach Rollout

**Status:** Geparkt (2026-09-20) — kein Arbeitspaket, solange kein Seq-Scan auf `procedural_skills` gemessen ist; `pc20260527` legt weiterhin nur die Plain-B-Trees an. Eingeführt mit v2.10 (#615), Review-Befund. (Nicht zu verwechseln mit GitHub-Issue #12, das ein anderes Thema ist.)

**Problem:** Die Composite-Indexe `idx_procedural_skills_status_user` und `idx_procedural_skills_tier_status` (pc20260527) sind B-Trees über eine Text-Spalte mit nur vier Werten (`draft` / `approved` / `rejected` / `archived`). Sobald der Draft-Gate live ist, ist die Verteilung stark verzerrt: der weit überwiegende Anteil der Zeilen wird `approved` sein, mit einem schmalen Hot-Tail an `draft`. Plain B-Tree-Indexe haben in dieser Kardinalitätsverteilung schlechte Selektivität — der Planner fällt häufig auf einen Seq-Scan zurück.

**Empfehlung:** Nach ~30 Tagen Rollout (sobald Größenordnung der Inbox bekannt ist):
- `idx_procedural_skills_status_user` durch Partial-Index `WHERE status = 'approved'` ersetzen — dem Pfad, der `find_similar` dominiert.
- Separater kleiner Partial-Index `WHERE status = 'draft'` für die Admin-Inbox-Abfrage.
- `idx_procedural_skills_tier_status` analog evaluieren.

**Aufwand:** ~1h. Eine `ALTER INDEX … RENAME` plus neue partial-CREATE-Statements in einer Mini-Migration; rückwärts-kompatibel.

**Tracking:** Eigenes Issue eröffnen sobald Inbox-Volumen messbar ist.

---

#### 13. ~~Alembic Backfill-UPDATEs ohne vorheriges Index-Drop~~

**Status:** ✅ Erledigt (2026-09-20) — Konvention dokumentiert in `.claude/rules/migrations.md` („Backfill ordering"); `pc20260527` bleibt wie committed. Ursprünglich: eingeführt mit v2.10 (#615), Review-Befund.

**Problem:** `pc20260527_skill_approval_status.upgrade()` führt fünf `UPDATE`-Statements gegen `procedural_skills` aus, _bevor_ die alten Indexe (`idx_procedural_skills_active_user`, `idx_procedural_skills_tier_active`) gedroppt werden. Jeder UPDATE muss die alten Indexe pflegen, obwohl sie unmittelbar danach verworfen werden. Bei `procedural_skills` heute unkritisch (kleine Tabelle), aber als Migration-Pattern gefährlich — auf einer Multi-Millionen-Zeilen-Tabelle würde die Migration die zehn- bis hundertfache Zeit benötigen.

**Empfehlung:** Konvention für künftige Backfill-Migrationen dokumentieren:
1. Alte (zu droppende) Indexe zuerst entfernen.
2. Backfill-UPDATEs ausführen.
3. Neue Indexe und Constraints zuletzt anlegen.

Optional: Eine kurze Notiz im neuen `CONTRIBUTING.md`-Abschnitt zu Alembic-Best-Practices, parallel zum bestehenden `memory/feedback_alembic_chain_check.md`.

**Aufwand:** ~30 min für die Konvention; bestehende `pc20260527` nicht nachträglich umschreiben (irrelevant für die aktuelle Tabellengröße).

---

#### ~~14. Periodische Scheduler verlieren tägliche Ticks bei Pod-Neustart~~ ✅ Behoben

**Status:** ✅ Behoben (2026-06-04, #678) — opt-in `run_at_boot` in `_spawn_periodic_task`: ein Tick direkt nach Spawn, vor dem ersten `sleep(interval)`. Aktiviert für die vier täglichen Scheduler (Skill Curator, Trajectory Cleanup, Skill Shadow-Log Cleanup, Speaker-Vocab-Rebuild). Kurz-Intervall-Scheduler behalten den Default (ihr erster Tick fällt ohnehin in eine normale Pod-Lebensdauer). Boot-Run-Fehler werden geloggt und geschluckt (fällt in die Intervall-Schleife durch); `CancelledError` während des Boot-Ticks propagiert sauber (Shutdown). Unit-Tests in `tests/backend/test_lifecycle_scheduler.py`. Die persistierte `last_run_at`-Catch-up-Variante bleibt für ein etwaiges Multi-Replica-Deployment offen, ist aber für den aktuellen Single-Replica-Betrieb nicht nötig.

**Ursprünglicher Befund (2026-06-04):**

**Problem:** `_spawn_periodic_task` (`api/lifecycle.py`) implementiert seine Schleife als `sleep(interval)` → `work()` (sleep-then-run). Der erste Tick erfolgt also erst `interval` Sekunden _nach_ dem Pod-Boot, und der Timer startet bei jedem Neustart bei null. Für die täglichen Scheduler (`interval=86400s`) heißt das: startet der Backend-Pod häufiger als alle 24 h neu (Rollout, OOM, k8s-Reschedule), feuert der Tick **nie**. Betroffen v. a. **Skill Curator** und **Trajectory Cleanup** (beide 86400s), sekundär Skill-Shadow-Log-Cleanup und Speaker-Vocab-Rebuild.

**Evidenz:** In Produktion ist `skill_curator_runs` leer trotz `SKILL_CURATOR_ENABLED=true`; das Log zeigt bei jedem Boot „Skill Curator gestartet", aber keinen einzigen abgeschlossenen Lauf — der Pod wird vor Ablauf der 24 h neu gestartet. Die `procedural_skills`-Dedup/Archivierung läuft damit faktisch nie, ebenso wenig die 30-Tage-Trajectory-Retention (Purge).

**Empfehlung:**
- Run-at-boot-Tick (einmal `work()` vor der Schleife, optional mit kleinem Jitter gegen Boot-Storms bei mehreren Replicas), **oder**
- persistierter `last_run_at` (z. B. aus `skill_curator_runs` selbst oder einer kleinen `scheduler_state`-Tabelle) + „catch-up wenn überfällig"-Logik beim Boot.
- Run-at-boot ist die kleinere Änderung; die persistierte Variante ist robuster gegen häufige Neustarts und Multi-Replica-Deployments.

**Aufwand:** ~1–2 h für run-at-boot inkl. Tests; ~halber Tag für die persistierte Catch-up-Variante.

**Tracking:** [#678](https://github.com/ebongard/renfield/issues/678); betrifft alle `_spawn_periodic_task`-Aufrufer mit Intervall ≳ erwarteter Pod-Lebensdauer.

---

### 🟢 Niedrig

#### WebSocket: Antworten auf Server-Anfragen warten auf das Zugende (#1570, offen)

Seit #1570 lesen `/ws`, `/ws/device` und `/ws/satellite` den Socket während eines Zuges weiter (kein 1011 mehr), die
Frames werden aber bewusst weiter **nacheinander** verarbeitet. Ein Frame, der eine Server-Anfrage beantwortet
(`snapshot_result`, `bt_scan_result`, `irk_capture_result` am Satelliten), wird deshalb erst nach einem laufenden
Sprachzug desselben Satelliten behandelt — wie vorher. Folge: wartet ein Zug selbst auf eine solche Antwort desselben
Satelliten, läuft er in deren Zeitgrenze (`request_snapshot` 8 s, `request_bt_scan` 30 s, IRK-Fang Fenster + 15 s)
statt sie zu bekommen. Wer das ändern will, muss diese Antworttypen gezielt im Leser abzweigen.
Nicht zusammengefasst (geprüft): BLE-Berichte (jeder speist Sichtungsliste und Filter) und Satelliten-Heartbeats (jeder
schreibt Verlauf und die Taubheitswache vergleicht aufeinanderfolgende Signale); statt dessen das 8-MiB-Budget.
Zeitstempel einer verspätet verarbeiteten Sichtung/Heartbeat sind die Verarbeitungszeit, nicht die Ankunft — vorbestehend.
Unverändert gelassen: `/ws/wakeword` liest direkt (Rechenarbeit je Block im Millisekundenbereich), die reinen
Push-Kanäle (`/ws/user`, `/ws/kiosk`, `/ws/knowledge-graph`, `/ws/presence-debug`) tun zwischen zwei `receive` nichts.
Der Sprach-WebSocket des voice-servers liegt außerhalb dieses Repos und ist nicht geprüft.
Außerdem: der äußere `except Exception`-Zweig des Chat-Handlers ruft `websocket.close()` auch auf einem Socket, den
der Server schon geschlossen hat (`RuntimeError` im uvicorn-Log) — vorbestehend; nur der Flutfall ist abgefangen.

#### ~~8. Alembic Migrations ohne Downgrade~~ ✅ OK

**Status:** Überprüft am 2026-01-26

Die initiale Migration (`9a0d8ccea5b0_add_room_management.py`) hat korrekt `pass` da sie keine Tabellen erstellt. Alle anderen Migrations haben funktionierende `downgrade()` Funktionen.

#### ~~9. Nicht genutzte Imports~~ ✅ Behoben

**Status:** Behoben am 2026-01-26

**30 ungenutzte Imports entfernt** aus:
- `main.py`, `models/permissions.py`
- `api/routes/`: rooms, users, roles, satellites, preferences, homeassistant, camera, settings, speakers, knowledge
- `api/websocket/`: chat_handler, shared
- `services/`: auth, rag, database, document_processor, output_routing, wakeword_config_manager, zeroconf, device_manager, audio_output, piper

#### ~~10. Docstrings fehlen teilweise~~ ✅ Dokumentiert

**Status:** Dokumentiert am 2026-01-26

21 öffentliche Funktionen ohne Docstrings identifiziert (hauptsächlich `__init__` Methoden). Service-Klassen haben bereits Docstrings, nur `__init__` Methoden fehlen teilweise.

#### ~~11. Magic Numbers~~ ✅ Behoben

**Status:** Behoben am 2026-01-26

Session- und Heartbeat-Timeouts in `config.py` ausgelagert:
- `device_session_timeout: float = 30.0`
- `device_heartbeat_timeout: float = 60.0`

`device_manager.py` und `satellite_manager.py` verwenden jetzt die Config-Werte.

> **Nachtrag 2026-09-19 (#1209):** Diese Erledigt-Meldung war wörtlich richtig und
> in der Sache irreführend. Herausgezogen wurde die Zahl, angeschlossen wurde sie
> nicht: `device_session_timeout` landete in `self.session_timeout` und wurde
> **nie gelesen** (die Auswertung nahm den fest verdrahteten Wert der Dataclass),
> und `device_heartbeat_timeout` wurde ausschließlich in `cleanup_stale`
> ausgewertet — einer Funktion **ohne jeden Aufrufer im Produktivcode**. Beide
> Grenzen liefen also nie. Mit #1209 sind sie getaktet, kalibriert und in der
> ConfigMap hinterlegt. Der Geräte-Kehraus (`device_manager.cleanup_stale`) wurde
> am 2026-09-21 ersatzlos entfernt (BL-0502, #1277): Browser-/Web-Geräte werden
> beim Schließen des Sockets abgemeldet (`device_handler` → `unregister`), einen
> nie gelaufenen Mechanismus ungemessen scharf zu schalten hätte tolerierte
> Geräte plötzlich hinausgeworfen.

---

## Frontend

### ~~🔴 Kritisch~~ → ✅ Behoben

#### ~~1. ChatPage.jsx (1295 → 555 Zeilen)~~ ✅ Behoben

**Status:** Behoben am 2026-01-25

**Ursprüngliches Problem:** Monolithische Komponente mit zu vielen Verantwortlichkeiten:
- WebSocket-Verbindung
- Audio Recording
- Message Rendering
- Session Management

**Lösung:** Aufgeteilt in modulare Struktur:
```
pages/ChatPage/
├── index.jsx              (555 Zeilen) - Haupt-Orchestrator
├── ChatMessages.jsx       (101 Zeilen) - Nachrichtenanzeige
├── ChatInput.jsx          (191 Zeilen) - Eingabebereich + RAG
├── ChatHeader.jsx         (174 Zeilen) - Wake Word Controls
├── AudioVisualizer.jsx    (74 Zeilen)  - Wellenform-Anzeige
└── hooks/
    ├── index.js           (2 Zeilen)   - Exports
    ├── useChatWebSocket.js (114 Zeilen) - WebSocket-Logik
    └── useAudioRecording.js (370 Zeilen) - Audio + VAD
```

**Ergebnis:**
- Haupt-Datei: 1295 → 555 Zeilen (**57% Reduktion**)
- 7 separate Module für bessere Wartbarkeit
- Alle 10 Tests bestanden
- Build erfolgreich

---

### 🟡 Mittel

#### ~~2. Console.log Statements (30+)~~ ✅ Behoben

**Status:** Behoben am 2026-01-25

**Lösung:**
- `utils/debug.js` erstellt - Debug-Logger der nur im Dev-Modus loggt
- 80 `console.log` → `debug.log` ersetzt in:
  - `hooks/useWakeWord.js` (15)
  - `hooks/useDeviceConnection.js` (9)
  - `pages/ChatPage/hooks/useAudioRecording.js` (29)
  - `pages/ChatPage/hooks/useChatWebSocket.js` (4)
  - `pages/ChatPage/index.jsx` (23)

---

#### ~~3. TypeScript Migration~~ ✅ Abgeschlossen

**Status:** Vollständig migriert (Verifiziert 2026-05-26)

W10-Migration komplett: `src/frontend/src/` ist 100% TypeScript — **59 `.ts` + 86 `.tsx`, 0 `.jsx`/`.js`**. Strict mode aktiv (`strict: true`, kein `allowJs`), `npm run typecheck` ist Pflicht-Gate. Test-Suite (`tests/frontend/react/`) mitmigriert. PR-Kette: #487 + Folge-PRs (#519/#520/#521/#522).

Verbleibender Hinweis: Faked `.tsx`-Shims (`as FC<any>`, `// @ts-nocheck`) sind verboten — siehe `memory/feedback_no_shortcuts_typescript.md`. Ehrliches `.jsx` wäre besser als ein gefakter `.tsx`.

---

#### ~~4. Outdated Dependencies (alle Majors)~~ ✅ Abgeschlossen

**Status:** Alle Major-Versionen aktualisiert (Verifiziert 2026-05-26)

| Package | Damals | Heute | Notes |
|---------|--------|-------|-------|
| react | 18.3.1 | **19.2.3** | ✅ Major |
| react-router | 6.30.3 (dom) | **7.13.0** | ✅ Major + Package umgezogen auf `react-router` |
| tailwindcss | 3.4.19 | **4.1.18** | ✅ Major |
| vite | 5.4.21 | **7.3.1** | ✅ Major |
| @headlessui/react | 1.7.19 | — | ✅ Entfernt (durch eigene Komponenten ersetzt) |
| lucide-react | 0.307.0 | 0.563.0 | ✅ |

Frontend hängt jetzt am aktuellen React-Major; nächste Wartungsrunde betrifft nur noch Minor-/Patch-Bumps.

---

#### ~~5. ESLint-Disable Kommentare~~ ✅ Dokumentiert

**Status:** Dokumentiert am 2026-01-25

**Lösung:** Der ESLint-disable Kommentar in `useDeviceConnection.js` ist berechtigt.
Das `connect` wird absichtlich aus den Dependencies ausgelassen, um Reconnection-Loops zu verhindern.
Kommentar wurde erweitert um die Begründung zu dokumentieren.

---

### 🟢 Niedrig

#### 6. Große Komponenten (überwacht — alle in TypeScript)

Stand 2026-05-26 (nach W10-Migration, Endungen jetzt `.tsx`/`.ts`):

- `pages/SpeakersPage.tsx` (929 Zeilen — leicht geschrumpft seit dem Audit; 2026-12-08: 961)
- `pages/RoomsPage.tsx` (721 Zeilen — leicht geschrumpft; 2026-12-08: 721)
- `hooks/useDeviceConnection.ts` (637 Zeilen — leicht **gewachsen**; nächste Wartungsrunde aufteilen; 2026-12-08: 727)

**Empfehlung:** Sub-Hook-Extraktion bei `useDeviceConnection.ts` priorisieren (Reconnect-Logik, Health-Probe, Capability-Sync sind drei unabhängige Verantwortlichkeiten in einer Datei).

#### 7. Fehlende Error Boundaries

Nur eine zentrale ErrorBoundary (in `App.tsx`) und eine je Chat-Artefakt (`ArtifactErrorBoundary` in `components/chat/artifacts/ArtifactRenderer.tsx`, Stand 2026-12-08); keine je Route. Eine fehlgeschlagene Komponente — z.B. ein Payload-Parse-Bug auf `/admin/curator` — nimmt das gesamte SPA mit, statt nur den betroffenen Bereich. Vorschlag: pro Top-Level-Route eine eigene Boundary (Render-Fallback `<RouteErrorFallback />` + automatischer Logout-Reset-Pfad).

#### ~~8. Keine Unit Tests für Hooks~~ ✅ Behoben

**Status:** Behoben am 2026-01-26

**Änderungen:**
- `tests/frontend/react/hooks/useWakeWord.test.jsx` erstellt (15 Tests)
- Initial State, Settings Management, Callbacks, Enable/Disable, Pause/Resume, Toggle, Config Events, Cleanup getestet

---

## Satellite

### ✅ Behoben

#### ~~Native S32_LE/4ch Audio Capture für 4-Mic Array~~ ✅ (RESOLVED 2026-02-09)

`arecord` subprocess captures 4ch/S32_LE natively. Python converts to mono S16_LE (channel 1, right-shift 16). PyAudio cannot be used due to kernel crash with onnxruntime. RMS VAD replaces Silero for reliable end-of-speech detection under CPU load. See `src/satellite/TECHNICAL_DEBT.md` for details.

---

### ~~🟡 Mittel~~ → ✅ Behoben/Dokumentiert

#### ~~1. Bare Except Clauses (22)~~ ✅ Behoben

**Status:** Behoben am 2026-01-26

**22 bare except Clauses ersetzt** durch spezifische Exceptions:
- `hardware/button.py` (6) → `Exception` für GPIO Cleanup
- `hardware/led.py` (1) → `OSError` für SPI
- `audio/playback.py` (4) → `Exception`, `OSError` für MPV/Temp-Files
- `audio/capture.py` (3) → `Exception`, `(ValueError, TypeError)` für PyAudio/numpy
- `audio/preprocessor.py` (1) → `(ValueError, TypeError)` für numpy
- `audio/vad.py` (3) → `(ValueError, TypeError)`, `Exception` für VAD
- `network/websocket_client.py` (1) → `Exception` für WebSocket
- `satellite.py` (1) → `(OSError, ValueError)` für Temperatur
- `cli/monitor.py` (2) → `(OSError, ValueError)`, `Exception` für Config/Temp

---

#### ~~2. satellite.py Größe (875 Zeilen)~~ ✅ Dokumentiert

**Status:** Überprüft am 2026-01-26 - Akzeptabel

**Analyse:**
- Satellite-Klasse ist ein Orchestrator mit 6 einfachen States
- Komponenten bereits modular extrahiert:
  - `audio/` - Capture, Playback, VAD, Preprocessing
  - `hardware/` - LED, Button
  - `network/` - WebSocket, Discovery, Auth
  - `wakeword/` - Detector
  - `update/` - UpdateManager
- Aufteilung würde Indirektion ohne Nutzen hinzufügen

**Entscheidung:** Keine weitere Aufteilung erforderlich.

---

#### ~~3. Hardware-Abstraktionsschicht~~ ✅ Dokumentiert

**Status:** Überprüft am 2026-01-26 - Bereits vorhanden

**Vorhandene Infrastruktur:**
- `tests/satellite/conftest.py` enthält Hardware-Mocks:
  - `mock_led_controller` - LED Mocking
  - `mock_button` - GPIO Button Mocking
  - `mock_microphone` - Mikrophone Mocking
  - `mock_speaker` - Speaker Mocking
  - `mock_wakeword_detector` - Wake Word Mocking
- Hardware-Module prüfen Bibliotheksverfügbarkeit (`LGPIO_AVAILABLE`, `RPIGPIO_AVAILABLE`)
- Graceful Degradation wenn Hardware nicht verfügbar

---

### ~~🟢 Niedrig~~ → ✅ Dokumentiert

#### ~~4. Pi Zero 2 W Einschränkungen~~ ✅ Dokumentiert

**Status:** Bereits dokumentiert in `src/satellite/TECHNICAL_DEBT.md`

**Bekannte Einschränkungen:**
- ARM32 (armv7l) → PyTorch nicht verfügbar
- 512MB RAM → große Python-Pakete können nicht kompiliert werden
- Kein Silero VAD → WebRTC VAD als Workaround

**Workarounds dokumentiert:**
- WebRTC VAD statt Silero
- `pip install noisereduce --no-deps`
- Swap erhöhen für große Pakete

#### ~~5. Logging~~ ✅ Dokumentiert

**Status:** Überprüft am 2026-01-26 - Akzeptabel

**Analyse:**
- 307 `print()` Statements, 0 `logger` Statements
- Kein Mix - durchgängig `print()` verwendet
- Für Embedded-Gerät (Raspberry Pi) akzeptabel:
  - `print()` → stdout → systemd/journald
  - Einfacherer Code ohne Logger-Konfiguration
  - Satellite läuft als Service, journalctl zeigt Logs

**Entscheidung:** Keine Änderung erforderlich.

---

## Infrastruktur

### ~~🟡 Offen~~ → ✅ Behoben

#### ~~I1. Harbor push/pull vom Heim-Netz langsam — WAN-Hairpin (Public-IP-Pfad), KEIN MTU-Problem~~ ✅ Behoben

**Status (nachgetragen 2026-12-08):** ✅ Behoben laut `CHANGELOG.md` (v2.25.0, Abschnitt „Infrastruktur“, eingetragen 2026-07-23 mit #1034): LAN-Hosts lösen die Registry per `/etc/hosts`-Pin je Node auf den internen Pfad auf, ~200 Mbit/s statt ~72 (100 MB Push 11 s → 3 s); Ansible-Playbook im privaten Infrastruktur-Repo. Der Fix liegt außerhalb dieses Repos und ist von hier aus nicht prüfbar. Der Befund unten bleibt als Analyse stehen.

**Status:** Root Cause per sauberer Nachmessung bestätigt (2026-07-23). Kein Datenverlust; ein Backend-Deploy vom Heim-Netz ist WAN-upload-gebremst (~72 Mbit/s), daher der ~5-min Pod-Pull-Recreate-Blip. **Fix = Routing/DNS + interner TLS-Endpoint, NICHT Firewall/MTU.** Volle Analyse: **`../public_k8s/docs/harbor-slow-from-home-lan.md`**.

**Root Cause: das Heim-LAN erreicht Harbor über die *öffentliche* IP → Hairpin durch die WAN (upload-gedeckelt).** the build box löst `your-registry.example` → **die öffentliche WAN-IP** (via `/etc/hosts`) auf; der Traffic verlässt und betritt das Netz über die **PPPoE-WAN** (NAT-Hairpin) und ist dort auf die **WAN-Upload-Rate (~72 Mbit/s gemessen)** begrenzt. Es MUSS diesen Pfad nehmen, weil **Harbors einziger TLS-Endpoint der öffentliche ist**: HAProxy ist im LAN nicht erreichbar (`192.0.2.1:443` Timeout), internes Traefik macht nur HTTP (`99.101:443` refused, `:80` ok). `.99`-Hosts erreichen Harbor **intern** → 3–80× schneller.

**KEIN PMTUD-Blackhole (die frühere Hypothese ist widerlegt):** ein sauberer 100-MB-Push von der Build-Box @ MTU 1500 lief in **10 s mit 0 TCP-Retransmits und 0 ICMP frag-needed** (`nstat` TcpRetransSegs-Delta = 0; `tcpdump icmp[icmptype]==3` = 0). Ein Blackhole verwirft Pakete und retransmittet massiv — hier **nichts**. Die frühere „MTU 1380 = 5× schneller"-Messung war transiente WAN-Congestion, nicht MTU (reproduziert nicht). **Es wurde KEINE Firewall-Änderung gemacht** (MSS-Clamp/ICMP hätten ein Nicht-Problem „gefixt"); der `os-firewall`-API-Zugriff war rein lesend.

**Messungen (2026-07-23):**

| Pfad | Ergebnis | Limit |
|---|---|---|
| the build box → Harbor **Public-IP**, 100 MB Push @ MTU 1500 | **10 s (~72 Mbit/s), 0 Retrans, 0 frag-needed** | WAN-Upload |
| the build box → direkter `.99`-Host (build-host), `iperf3` | **~6 Gbit/s** | LAN |
| `build-host` (auf `.99`) → Harbor, 100 MB Push | **3,1 s (~258 Mbit/s)** | Harbor-Ingest/NFS |
| NFS-Write auf Harbor-Node (`dd oflag=direct`, 500 MB) | 104 MB/s | Storage |
| internes Traefik `99.101:80` `/v2/` ttfb | **3,4 ms** vs Public `:443` 71 ms | — |

**Fix — nach Max-Speed gereiht:**
1. **Sofort, ohne Infra-Änderung — LAN-direkt** `docker save <image> | ssh <node> 'ctr -n k8s.io images import -'`: umgeht Registry-Hostname + WAN-Hairpin komplett, voller LAN-Speed (~800 Mbit/s, NFS-gebunden). Der Max-Speed-Pfad für Deploys **heute**.
2. **Dauerhaft — interner TLS-Endpoint für Harbor + Split-Horizon-DNS**: Harbor-Cert auf einem *internen* Endpoint anbieten (Traefik-TLS auf `99.101:443`, interner HAProxy-Bind, oder dedizierter MetalLB-VIP) UND LAN-Clients (the build box + `my-cluster`-Nodes) `your-registry.example` intern auflösen lassen. Hebt die Decke von ~72 auf ~258 Mbit/s (oder höher).
3. **Orthogonal — Images klein halten** (Backend splittet pip-Layer bereits).

**Frühere Fehlannahmen (per Messung widerlegt, damit nicht erneut verfolgt):** „`1.x↔.99`-Link bandbreiten-limitiert", „virtuelle OPNsense/VirtIO/Offload langsam", „NFS-Storage langsam", „Harbor global langsam", **„PMTUD-Blackhole (MTU + geblocktes ICMP)"** — ALLE widerlegt (Retransmit-/ICMP-Zähler + Per-Pfad-Timing). Lehre: auf gemessene Fakten stützen, nicht auf Annahmen.

**Tracking:** Deploy-Flow siehe `.claude/skills/deploy-production/SKILL.md`; Harbor-Architektur + Timeouts siehe `../public_k8s/` (`docs/proxy-chain-timeouts.md`).

---

### ~~🔴 Kritisch~~ → ✅ Behoben

#### ~~1. :latest Tags in Docker~~ ✅ Behoben

**Status:** Behoben am 2026-01-25

**Ursprüngliches Problem:** Docker Compose Dateien verwendeten `:latest` Tags.

**Lösung:** Alle Images auf spezifische Versionen gepinnt:
- `ollama/ollama:latest` → `ollama/ollama:0.15.1`
- `nginx:alpine` → `nginx:1.28-alpine`

Bereits gepinnte Images:
- `pgvector/pgvector:pg16` ✅
- `redis:7-alpine` ✅

---

### ~~🟡 Mittel~~ → ✅ Behoben/Dokumentiert

#### ~~2. Unpinned Python Dependencies~~ ✅ Dokumentiert

**Status:** Überprüft am 2026-01-26 - Akzeptabel

**Analyse:**
- 7 exakt gepinnt (`==`), 34 mit Minimum-Version (`>=`)
- Docker-Images fungieren als effektives "Lockfile"
- `>=` ermöglicht Flexibilität bei Upgrades
- Kritische Packages (whisper, bcrypt, pytest) sind gepinnt

**Entscheidung:** Aktueller Ansatz ist für Docker-basiertes Projekt akzeptabel.

**Überholt (2026-12, #1788):** Das Bild war KEIN Lockfile — jeder Neubau löste die `>=`-Grenzen neu auf (zwei
Ausfälle). Heute: generiertes `src/backend/constraints.lock.txt`, siehe `docs/design/backend-dependency-lock.md`.

---

#### ~~3. Health Checks in Docker Compose~~ ✅ Behoben

**Status:** Behoben am 2026-01-26

**Hinzugefügte Health Checks:**
- `postgres`: `pg_isready -U renfield -d renfield`
- `redis`: `redis-cli ping`
- `ollama`: `curl -f http://localhost:11434/api/tags`
- `backend`: `curl -f http://localhost:8000/health`
- `frontend`: `wget -q --spider http://localhost:3000`
- `nginx`: `wget -q --spider http://localhost:80`

**Zusätzliche Verbesserungen:**
- `depends_on` mit `condition: service_healthy` für Startabhängigkeiten
- Aktualisiert in: `docker-compose.yml`, `docker-compose.dev.yml`, `docker-compose.prod.yml`

---

#### ~~4. Rate Limiting~~ ✅ Behoben

**Status:** Vollständig implementiert am 2026-01-26

**Implementiert:**
- ✅ **REST API Rate Limiting**: `services/api_rate_limiter.py`
  - Verwendet slowapi für FastAPI
  - Konfigurierbare Limits via `.env`:
    - `api_rate_limit_default: 100/minute` (Standard)
    - `api_rate_limit_auth: 10/minute` (Login, Register, Token Refresh, Voice Auth)
    - `api_rate_limit_voice: 30/minute` (STT, TTS, Voice-Chat)
    - `api_rate_limit_chat: 60/minute` (Chat Send)
    - `api_rate_limit_admin: 200/minute` (Admin Endpoints)
  - X-Forwarded-For Header Support für Reverse Proxies
  - JSON Error Response mit Retry-After Header
- ✅ **WebSocket Rate Limiting**: `websocket_rate_limiter.py`
  - Chat, Device, Satellite Handler
  - Konfigurierbar: `ws_rate_limit_per_second`, `ws_rate_limit_per_minute`

**Angewandt auf:**
- `api/routes/auth.py`: login, register, refresh, voice (10/min)
- `api/routes/voice.py`: stt, tts, voice-chat (30/min)
- `api/routes/chat.py`: send (60/min)

---

### ~~🟢 Niedrig~~ → ✅ Behoben

#### ~~5. Keine Multi-Stage Builds~~ ✅ Behoben

**Status:** Behoben am 2026-01-26

**Änderungen:**
- Frontend Dockerfile auf Multi-Stage Build umgestellt:
  - Stage 1: `base` - Dependencies installieren
  - Stage 2: `development` - Vite Dev Server (624MB)
  - Stage 3: `build` - Production Build
  - Stage 4: `production` - Nginx mit statischen Dateien (155MB)
- **75% Image-Größenreduktion** für Production
- `nginx.conf` für SPA-Routing hinzugefügt
- docker-compose Dateien für Build-Targets aktualisiert

#### ~~6. Secrets in .env~~ ✅ Dokumentiert

**Status:** Dokumentiert am 2026-01-26

**Neue Dokumentation:** `docs/SECRETS_MANAGEMENT.md`
- Docker Secrets Anleitung
- HashiCorp Vault Integration
- Kubernetes Secrets
- Produktions-Checkliste
- Scripts zum Generieren sicherer Secrets

---

## Test-Coverage

| Bereich (gemessen 2026-12-08, Stand v2.25.0) | Test Files | Tests | Source Files |
|---------|------------|-------|--------------|
| Backend (`tests/backend`) | 570 | 10604 `def test_` → **12847 grün** (Vollsuite auf dem Release-Commit v2.25.0, ~14 min mit 4 Workern, 34 übersprungen, 0 rot) | 372 `.py` (ohne alembic) |
| Frontend (`tests/frontend/react`, Vitest/TS — keine `.jsx` mehr) | 165 | 1597 `it()/test()` | 287 `.ts/.tsx` |
| Satellite (`tests/satellite`) | 52 | – | 36 `.py` (Paket `renfield_satellite/`) |

Zählung: `find tests/backend -name 'test_*.py' | wc -l`, `grep -rhc 'def test_' tests/backend --include='test_*.py' | awk '{s+=$1} END{print s}'`; Frontend mit `-not -path '*/node_modules/*'` bzw. `--exclude-dir=node_modules` (ohne den Ausschluss zählt man die Tests der Abhängigkeiten mit).

🛑 **`def test_` ist eine UNTERGRENZE, nicht die Zahl der Testfälle.** Ein
`@pytest.mark.parametrize` erzeugt aus einer Definition mehrere Fälle. Die Tabelle nennt
deshalb beides: die Definitionen, weil sie ohne Testbank messbar sind, und die gesammelte
Zahl aus dem letzten Vollauf (2026-12-08: 12847 grün + 34 übersprungen gegen 10604
Definitionen — der Rest kommt aus `parametrize`; 2026-09-27 waren es 7604 gegen 7167). Wer eine Fallzahl braucht, muss sammeln oder laufen lassen.

Und dies ist die EINZIGE Stelle, die eine Testzahl führt: `CLAUDE.md` nannte bis
2026-09-27 „backend 3.400+" — weniger als die Hälfte — und verweist jetzt hierher,
statt eine zweite Zahl zu pflegen, die zwangsläufig auseinanderdriftet.

### Testbank (`renfield_test`)

Die Backend-Tests laufen gegen echtes Postgres (`RENFIELD_TEST_PG_URL`, auf der Build-Box
von `bin/run-backend-tests.sh` gesetzt). Der Harness in `tests/backend/conftest.py`:

- **Baut `public` je Lauf von Grund auf neu:** `DROP SCHEMA public CASCADE`, dann das Schema
  wie bei einer frischen Postgres-15+-Datenbank (Eigentümer `pg_database_owner`, `USAGE` für
  PUBLIC), `vector` neu, `create_all`, die GENERATED-`search_vector`-Spalten. Nichts in `public`
  überlebt einen Lauf. Vorher lief `Base.metadata.drop_all`, das nur die Tabellen des
  EIGENEN Zweigs kennt: am 2026-11-01 ließ eine liegengebliebene `kb_shares` eines anderen
  Zweigs (FK auf `knowledge_bases`) jeden Lauf beim Aufbau scheitern. Tabellen per Reflexion
  mit CASCADE zu löschen hätte veraltete Enum-Typen, Views und Sequenzen stehen lassen;
  `create_all` übernimmt einen gleichnamigen Enum-Typ stillschweigend mit alten Werten.
- **Verweigert jede andere Datenbank:** der Name muss `renfield_test` oder
  `renfield_test<Ziffern|_suffix>` lauten (ein Suffix mit `prod` oder `live` wird abgelehnt) und darf nicht die Anwendungsdatenbank
  (`DATABASE_URL`) sein; geprüft unmittelbar vor dem Löschen, an der URL der Verbindung selbst.
- **Leert zwischen Tests** nur die Tabellen, die Zeilen haben, und setzt benutzte Sequenzen zurück.
- **Sperrt die Datenbank je Lauf** (Advisory-Lock); ein zweiter Lauf bricht sofort ab.

**Ein Lauf je Datenbank — zwei Wege:**

- **Geteilte `renfield_test`:** Läufe stehen hintereinander an. Erzwungen wird das allein vom
  Advisory-Lock des Harness (ein zweiter Lauf bricht ab). Damit niemand erst beim Abbruch
  davon erfährt, gilt zusätzlich eine VEREINBARUNG: wer die Datenbank benutzt, hält für die
  Dauer des Laufs das Sperrverzeichnis `/tmp/renfield-testdb.lock` auf der Build-Box (`mkdir`
  gelingt = belegt, darin eine Datei `owner`). Kein Code legt es an oder prüft es; eine fremde
  Sperre wird nie entfernt.
- **Eigene Wegwerf-Datenbank:** `RENFIELD_TEST_DB_SUFFIX=<name>` vor `bin/run-backend-tests.sh`
  legt `renfield_test_<name>` an (mit `vector`, wie die geteilte sie hat), lässt die Tests dort
  laufen und löscht sie danach — auch wenn pytest scheitert oder das Skript ein Signal erhält.
  Ein solcher Lauf nimmt **keine** Sperre; nebenläufige Läufe wählen je ein eigenes Suffix.
  `bin/throwaway_test_db.py` verweigert jeden Namen außerhalb von `renfield_test_<suffix>`
  (Kleinbuchstaben, Ziffern, Unterstrich; kein `prod`/`live`), verweigert eine bereits
  vorhandene Datenbank (weder wiederverwendet noch gelöscht) und löscht nur, was derselbe
  Aufruf angelegt hat: beim Anlegen schreibt es ein Zufallstoken in den Kommentar der
  Datenbank, vor dem Löschen vergleicht es ihn; das Token verlässt den Prozess nie. Nach
  einem `SIGKILL` oder einem Stopp des Containers (auch `bin/quick-update.sh` startet ihn
  neu) bleibt die Datenbank stehen und sperrt ihr Suffix (Exit 3); sie wird dann von Hand
  entfernt, ihr Kommentar weist sie aus. Ein Leck, nie ein falsches Löschen.
  pytest läuft als Kind dieses Hilfsprogramms, nicht der Shell: es wird vor dem Löschen in
  jedem Fall beendet und abgewartet (`TERM`, nach einer Frist `KILL`; Frist
  `RENFIELD_TEST_STOP_GRACE`, Vorgabe 10 s, ganze Sekunden), auf `SIGINT` bekommt es zuerst
  die Frist, um seine Zusammenfassung zu drucken. Ein Signal während des Anlegens oder
  Löschens wird nur vermerkt, beides läuft zu Ende. Ein Löschen, das nach 120 s nicht fertig
  ist, endet mit einer Warnung; bleibt die Datenbank stehen, ist auch ein grüner Lauf Exit 1.
  Die URL für pytest baut das Hilfsprogramm selbst aus dem geprüften Namen. Nicht beendet
  werden Prozesse, die pytest seinerseits gestartet hat; `WITH (FORCE)` trennt ihre Verbindungen.
  Voraussetzung: die Rolle aus `DATABASE_URL` darf Datenbanken anlegen und `vector`
  installieren (auf der Build-Box: Superuser; `vector` ist nicht `trusted`).

**Nebenläufig heißt nicht schneller** (gemessen 2026-11-16, zwei Wegwerf-Läufe plus ein
gleichzeitiger Lauf auf `renfield_test`): beide grün mit denselben Zahlen wie allein, aber
je 3 h 09 min statt ~80–88 min. Die Läufe teilen sich, was außerhalb der Datenbank liegt:
die Platte (`TRUNCATE` wartet auf `DataFileImmediateSync`, `fsync = on`; I/O-Druck ~32 %),
das Ollama des Hosts (`qwen3-embedding:4b` auf der CPU — u. a. `test_notes.py` ruft es echt
auf), 8 GB Arbeitsspeicher (ein Lauf belegt bis 1,8 GB) und das Redis des Dev-Stacks
(`login_fail:*`/`login_lock:*` unter festen Schlüsseln). Der Gewinn der eigenen Datenbank
ist, dass niemand mehr ansteht — nicht der Durchsatz.

**Wohin die Zeit ging, und was davon behoben ist** (#1577, gemessen 2026-11-18, ein Lauf
allein, `--durations=0`):

| | vorher | nachher |
|---|---|---|
| Gesamtlaufzeit | 1:24:41 | 0:28:42 |
| Vorbereitung (setup) aller Tests | 3.676 s | 333 s |
| Testrümpfe (call) | 1.336 s | 1.322 s |

- **Ursache: das Leeren zwischen den Tests**, nicht die Platte an sich. Schon zwei Tabellen
  mit Zeilen (`users`, `roles`) zogen über `TRUNCATE … CASCADE` 66 von 79 Tabellen mit, und
  jede bekam neue Dateien: 2,2 bis 2,5 s je Datenbanktest, 68 % des Laufs.
- **Jetzt:** `DELETE` der Zeilen, Kinder vor Eltern. Es ordnen nur `NO ACTION`/`RESTRICT`/
  `CASCADE`-Schlüssel. Ein `CASCADE` verweigert nichts, löscht aber Kinder mit, deren eigene
  Kinder dann verweigern (`atoms` → `documents` → `document_chunks`). `SET NULL` ordnet
  nichts, sonst wäre `conversations` ↔ `messages` ein Zyklus. Bei einem echten Zyklus bleibt
  `TRUNCATE` als Ausweg. Der Lauf druckt, wie oft er nötig war; ein Strukturtest verlangt
  eine Löschreihenfolge über das ganze Schema (`test_conftest_table_cleanup.py`).
- **Nachgemessen 2026-11-19** (jeder ausgehende httpx-Aufruf je Test aufgezeichnet, dieselbe Box):
  der Lauf brauchte nur noch **17:52**; die echten Embeddings gehen an das Ollama der Build-Box
  selbst und kosten noch ~16 s (55 Aufrufe, `test_notes.py` 4 s statt 408 s) — eine
  Embedding-Attrappe lohnt sich nicht mehr. Ins echte Netz gingen dagegen:
  - **ein echtes Paperless** (`PAPERLESS_API_URL`/`_TOKEN` aus der Umgebung des Dev-Containers
    geerbt): sechs Uploadtests fragten es nach einer erfundenen Task-ID, bis die 30-s-Frist
    ablief (~185 s), die Folder-Ingest-Tests durchsuchten seine Dokumente;
  - **huggingface.co**: 58 Metadaten-Abfragen des Docling-Tokenizers.
  
  Behoben: `tests/backend/conftest.py` entfernt beide Paperless-Variablen aus der Umgebung,
  bevor `settings` gebaut wird (das Token kommt im Dev-Stack zusätzlich aus
  `/run/secrets/paperless_api_token` und bleibt in `settings` — ohne URL ruft es niemand auf), und setzt `HF_HUB_OFFLINE=1` (der Tokenizer liegt im Cache); ein Test
  (`test_harness_no_real_services.py`) hält das fest. Danach **14:53**, 11.728 grün,
  34 übersprungen, 0 rot. Ein Test, der Paperless braucht, setzt seine eigene Attrappen-URL.
- **`fsync = off` (Schritt 2) entfällt:** seit dem `DELETE` wartet der Lauf kaum noch auf die
  Platte. Der verbleibende Hebel ist, dass er seriell auf einem von 12 Kernen läuft —
  `pytest-xdist` mit einer Datenbank je Worker (#1577, Schritt 3).
- **xdist umgesetzt** (gemessen 2026-11-19, dieselbe Box, derselbe Stand, volle Suite,
  11.764 grün, 34 übersprungen, 0 rot in jeder Variante):

  | Worker | Laufzeit | freier Speicher am Tiefpunkt |
  |---|---|---|
  | seriell | 14:53 | – |
  | 3 | 6:32 | 200 MB |
  | 4 | **6:12** | 255 MB |
  | 6 | 6:02 | 145 MB |

  `RENFIELD_TEST_DB_SUFFIX=<name> RENFIELD_TEST_WORKERS=4`: `throwaway_test_db.py` legt
  `renfield_test_<name>_gw0..3` unter EINEM Lauf-Token an und löscht alle; jeder Worker setzt
  beim Import von `conftest.py` seine Kennung in `RENFIELD_TEST_PG_URL` ein (zwei Dutzend
  Dateien lesen die Variable direkt). Ein Worker ohne diese Zusage bricht ab, statt eine
  Datenbank zu teilen. Die Aufräumzähler gehen über `workeroutput` an den Hauptprozess.
  Der größte Speicherverbraucher ist nicht pytest, sondern das Embedding-Modell im Ollama der
  Box (2,5 GB, geladen sobald ein Test echte Embeddings holt); 8 GB Swap fangen die Spitze ab,
  kein OOM. Mehr als 4 Worker lohnen nicht.
  Was xdist zutage brachte: zufällig erzeugte Parameter-IDs (`test_push_notifications.py`,
  Worker sammeln dann verschiedene Tests ein), innere pytest-Läufe, die die xdist-Variablen
  erbten, und zwei Asserts auf `os.environ`, deren Fehlerausgabe `DATABASE_URL` samt Passwort
  druckt — bisher nur durch die Kürzung der Ausgabe verdeckt.
- **Offen:** `requirements-test.txt` pinnt `pytest==7.4.4`/`pytest-asyncio==0.23.3`, der
  Container hat 8.4.2/1.3.0 — die Suite ist nur gegen den Container belegt.

Die Migrationstests arbeiten in eigenen Wegwerf-Schemata neben `public` und finden `vector`
über `search_path = <schema>, public`; der Neuaufbau berührt sie nicht.

### Fehlende Tests

- [x] `services/audio_output_service.py` - `tests/backend/test_audio_output_service.py`
- [x] `services/output_routing_service.py` - `tests/backend/test_output_routing_service.py` (+ `test_output_routing_quality_tiebreak.py`, `test_output_providers_phase4.py`)
- [x] `ha_glue/integrations/frigate.py` (umgezogen) - Mock-Tests in `test_camera.py` + `test_integrations.py`; mock-only ist akzeptiert (externer Dienst, kein Frigate im Testlauf)
- [x] Frontend Hooks - Tests vorhanden (`tests/frontend/react/hooks/useChatSessions.test.tsx` u. a.)
- [ ] Satellite Hardware - keine Tests möglich ohne Mocks

---

## Priorisierte Empfehlungen

### Sofort (< 1 Woche)

1. ✅ ~~Bare except → Exception ersetzen~~ (2026-01-25)
2. ✅ ~~Docker :latest → gepinnte Versionen~~ (2026-01-25)
3. ✅ ~~Console.log → Debug-Logger~~ (2026-01-25)

### Kurzfristig (1-4 Wochen)

4. ✅ ~~main.py Refactoring~~ (2026-01-25)
5. ✅ ~~ChatPage.jsx aufteilen~~ (2026-01-25)
6. ✅ Requirements pinnen — umgesetzt (#1788): Voll-Lock `src/backend/constraints.lock.txt` als zweites `--constraint` im Dockerfile, Lock-Parität vor jedem Push, monatliche bewusste Aktualisierung mit `bin/refresh-backend-lock.sh --upgrade` (volle Suite IM Bild + pip-audit), siehe `docs/design/backend-dependency-lock.md` (BL-0447)
7. ✅ ~~Type Hints hinzufügen (Backend)~~ (2026-01-25)
8. ✅ ~~ollama_service.py Refactoring~~ (2026-01-25)

### Mittelfristig (1-3 Monate)

9. ✅ ~~TypeScript Migration (Frontend)~~ — abgeschlossen (siehe Frontend #3; 0 `.jsx` in `src/frontend/src`)
10. ✅ ~~Test-Coverage Enforcement~~ (2026-02-04: `--cov-fail-under=50` in CI)
11. ✅ ~~Dependency Updates (Minor)~~ — kein eigener Posten mehr: Minors laufen im monatlichen Lock-Zyklus (Punkt 6 / BL-0447)

### Langfristig (3-6 Monate)

12. ✅ ~~Major Dependency Updates (React 19, etc.)~~ — erledigt: Frontend auf React 19.2 / Vite 7 / Tailwind 4 / TypeScript 5.9 (`src/frontend/package.json`, Stand 2026-09-20)
13. ✅ ~~Hardware-Abstraktionsschicht (Satellite)~~ - Bereits vorhanden (2026-01-26)
14. ✅ ~~Multi-Stage Docker Builds~~ (2026-01-26)

---

## Changelog

| Datum | Änderung |
|-------|----------|
| 2026-02-05 | LLM Client Factory: 5 duplizierte `ollama.AsyncClient`-Instantiierungen durch zentrale Factory + Protocol ersetzt (`utils/llm_client.py`), URL-basiertes Caching, 13 neue Tests (#60) |
| 2026-02-04 | Prometheus `/metrics` Endpoint implementiert: HTTP, WebSocket, LLM, Circuit Breaker Metriken (opt-in via METRICS_ENABLED) |
| 2026-02-04 | Coverage-Threshold Enforcement: `--cov-fail-under=50` in CI und Makefile |
| 2026-02-04 | flake8 durch ruff ersetzt: `pyproject.toml` mit ruff + pytest Config, `pytest.ini` gelöscht, CI auf ruff umgestellt, 1457 Violations auto-fixed + 30 manuell behoben |
| 2026-01-26 | TypeScript Migration: Hooks, Context, Utils, Types migriert; permissive Config (#38) |
| 2026-01-26 | Frontend Multi-Stage Build: 624MB → 155MB (75% Reduktion), nginx.conf für SPA (#37) |
| 2026-01-26 | Secrets Management dokumentiert: Docker Secrets, Vault, Kubernetes (#37) |
| 2026-01-26 | REST API Rate Limiting implementiert: slowapi, auth 10/min, voice 30/min, chat 60/min (#36) |
| 2026-01-26 | Docker Health Checks hinzugefügt: postgres, redis, ollama, backend, frontend, nginx (#36) |
| 2026-01-26 | Python Dependencies dokumentiert: >= Ansatz für Docker akzeptabel (#36) |
| 2026-01-26 | Rate Limiting dokumentiert: WebSocket + Plugins implementiert (#36) |
| 2026-01-26 | Pi Zero 2 W Einschränkungen dokumentiert: Bereits in src/satellite/TECHNICAL_DEBT.md (#34) |
| 2026-01-26 | Satellite Logging dokumentiert: 307 print() konsistent, kein Mix (#34) |
| 2026-01-26 | Satellite Bare Except Clauses behoben: 22 → spezifische Exceptions (#33) |
| 2026-01-26 | satellite.py Größe dokumentiert: 875 Zeilen akzeptabel als Orchestrator (#33) |
| 2026-01-26 | Hardware-Abstraktionsschicht dokumentiert: Mocks bereits in conftest.py (#33) |
| 2026-01-26 | Hook-Tests für useWakeWord erstellt: 15 Tests (#32) |
| 2026-01-26 | Niedrige Technical Debt behoben: 30 ungenutzte Imports entfernt (#29) |
| 2026-01-26 | Magic Numbers in Config ausgelagert: device_session_timeout, device_heartbeat_timeout (#29) |
| 2026-01-25 | Frontend-Tests auf deutsche Übersetzungen aktualisiert (262 Tests, alle bestanden) |
| 2026-01-25 | Debug-Logger utils/debug.js erstellt, 80 console.log → debug.log ersetzt (#31) |
| 2026-01-25 | lucide-react 0.307.0 → 0.563.0 aktualisiert (#31) |
| 2026-01-25 | ESLint-disable Kommentar in useDeviceConnection.js dokumentiert (#31) |
| 2026-01-25 | ConversationService extrahiert aus OllamaService: 966 → 773 Zeilen (20% Reduktion) (#28) |
| 2026-01-25 | Type Hints hinzugefügt: ollama_service.py, audio_output_service.py (#28) |
| 2026-01-25 | Schemas extrahiert: rooms_schemas.py, knowledge_schemas.py (#28) |
| 2026-01-25 | CLI-Test-Tools dokumentiert (print statements OK für CLI) (#28) |
| 2026-01-25 | Hardcoded localhost durch BACKEND_INTERNAL_URL ersetzt (#28) |
| 2026-01-25 | ChatPage.jsx Refactoring: 1295 → 555 Zeilen (57% Reduktion), 7 Module (#30) |
| 2026-01-25 | Docker :latest Tags durch gepinnte Versionen ersetzt (#35) |
| 2026-01-25 | Lifecycle-Management extrahiert nach api/lifecycle.py (#27) |
| 2026-01-25 | main.py Refactoring abgeschlossen: 2130 → 337 Zeilen (84% Reduktion) (#27) |
| 2026-01-25 | WebSocket-Handler extrahiert: chat, satellite, device (#27) |
| 2026-01-25 | main.py Refactoring Phase 1: Shared Utilities extrahiert (#27) |
| 2026-01-25 | Bare Except Clauses im Backend behoben (#27) |
| 2026-01-25 | Initial Technical Debt Analyse |
