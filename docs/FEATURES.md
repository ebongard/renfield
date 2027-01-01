# Renfield - Feature Dokumentation

## Übersicht

Renfield ist ein vollständig offline-fähiger, selbst-gehosteter **digitaler Assistent** — ein persönlicher AI Hub, der Wissen, Informationsabfragen und Multi-Channel-Steuerung in einer Oberfläche bündelt. Er dient mehreren Nutzern parallel im Haushalt. Kernfähigkeiten: abfragbare Wissensbasis (RAG), gebündelte Tool-Nutzung über 15 MCP-Server, Konversations-Gedächtnis, proaktive Benachrichtigungen, Smart-Home-Steuerung, Sprach-Satelliten und Telefonie.

Fast jede Funktion hat einen eigenen Schalter und ist in der Vorgabe aus („dark“); der Schalter steht jeweils in der Überschrift oder im ersten Satz. Was sich zwischen den Versionen geändert hat, steht in [`CHANGELOG.md`](../CHANGELOG.md).

## Chat & Konversation

### Natural Language Understanding
- **Intent Recognition**: LLM-basierte Erkennung von Benutzerabsichten mit Ranked Intents (1-3 gewichtete Intents mit Fallback-Chain)
- **Dynamische Keywords**: Geräte- und Entity-Namen aus Home Assistant werden automatisch in den Intent-Prompt injiziert
- **MCP Tool Prompt Filtering**: `prompt_tools` in `mcp_servers.yaml` beschränkt den Intent-Prompt auf ~20 relevante Tools (alle bleiben ausführbar)

### Streaming Responses
- **WebSocket-basiert**: Echtzeit-Antworten mit Token-für-Token Streaming
- **Session-Persistenz**: `session_id` im WebSocket für Konversations-Kontext
- **Fallback auf HTTP**: REST API (`POST /api/chat/send`) als Alternative

### Rich Content in Chat-Nachrichten
- **Album Art**: Jellyfin-Bild-URLs und gängige Bildformate (`.jpg`, `.png`, `.gif`, `.webp`) werden als Inline-Bilder gerendert statt als Klartext
- **Collapsible Agent Steps**: Agent-Schritte (Tool-Calls + Ergebnisse) sind einklappbar — offen während der Verarbeitung, eingeklappt nach Abschluss
- **Quellen-Chips**: Stützt sich eine Antwort auf die Wissensdatenbank (RAG), erscheinen unter der Antwort anklickbare Quellen-Chips — Dokumentname + Zugriffs-Tier (`TierBadge`), je verlinkt auf `/knowledge?doc={id}`. Nur die im Zug tatsächlich abgerufenen, bereits circle-gefilterten Dokumente erscheinen (keine zweite Berechtigungs-Prüfung); ohne KB-Treffer wird nichts gezeigt. Live über den `done`-Frame, persistiert in `message_metadata.sources` (rehydriert beim Laden der Historie). Das Ziel `/knowledge?doc={id}` lädt das Dokument **nach Kennung**, wenn es nicht auf der geladenen Listenseite steht (vorher: Seite ging auf, nichts geschah).
- **Chat-Dokumentlinks** (`CHAT_DOCUMENT_LINKS_ENABLED`, opt-in/dark): ein Quellen-Chip **öffnet** das Dokument, und zwar ohne dass das Modell eine Adresse nennen muss. Zusätzlich zu den Wissensdatenbank-Treffern werden **Paperless-Treffer** des Agenten zu Chips (jedes per `get_document` geholte Dokument; von `search_documents` höchstens 3 je Zug, rangweise über die Suchen verteilt) sowie die Treffer des **direkten RAG-Pfads** (Rollen `knowledge` und `conversation` mit RAG), der bisher gar keine Quellen lieferte. Ein Paperless-Chip öffnet Paperless in einem neuen Tab; ein Wissensdatenbank-Chip öffnet die Dokumentansicht und trägt, wenn das Dokument in Paperless abgelegt ist, ein zweites Segment zum Original. Der Link wird **serverseitig** aus `PAPERLESS_PUBLIC_URL` und der als Ganzzahl geprüften Kennung gebaut — nie aus einem Werkzeugergebnis oder Modelltext, und bewusst **ohne** Rückfall auf `PAPERLESS_API_URL`. Ohne `PAPERLESS_PUBLIC_URL` wird eine Paperless-Quelle genannt, hat aber keinen Link. Das **Original** eines Wissensdatenbank-Dokuments, das nicht in Paperless liegt, lässt sich aus dem Chat nicht öffnen (kein Download-Endpunkt).
- **Dokumentkarten im Chat** (derselbe Schalter `CHAT_DOCUMENT_LINKS_ENABLED`): statt der grauen Chip-Zeile zeigt der Chat je gefundenem Dokument eine **Karte** — Titel, Stufen-Streifen und -Abzeichen, eine Zeile mit Datum · Dokumenttyp · Korrespondent · Seitenzahl (nur die vorhandenen Teile) und die Schaltflächen „Öffnen" (Dokumentansicht) und „In Paperless öffnen" (neuer Tab). Ein Wissensdatenbank-Dokument, das auch in Paperless liegt, ist **eine** Karte mit beiden Schaltflächen; ein reines Paperless-Dokument hat keine Stufe und eine Schaltfläche. Gezeigt werden höchstens drei Karten, „+N weitere" klappt den Rest auf. Die Karten baut der **Server** aus den Quellen des Zuges — nichts hängt am Modell, und kein Modelltext wird Link oder Karteninhalt. Wissensdatenbank-Karten zeigen das **Dokumentdatum** (nie ersatzweise das Hochladedatum) und die Seitenzahl; Dokumenttyp und Korrespondent gibt es nur bei Paperless-Karten. Kein Auszug, kein Inhalt, keine Schlagwörter. Beim Lesen eines Verlaufs gilt je Leser dasselbe wie für die Quellen: Karte nur, wenn das Dokument für ihn sichtbar ist bzw. er `mcp.paperless.read` hält. Schalter aus: die Chip-Zeile wie bisher.
- **Folgefragen-Chips** (`FOLLOWUP_CHIPS_ENABLED`, opt-in/dark): Nach einer Antwort schlägt ein kleiner Best-Effort-LLM-Aufruf 2-4 kurze Folgefragen vor, die unter der letzten Assistenten-Antwort als anklickbare Chips erscheinen; ein Tipp füllt das Eingabefeld (kein Auto-Senden). Im **Hintergrund nach dem `done`-Frame** erzeugt (verzögert die Antwort/TTS/Wakeword nie) und über einen separaten `followups`-Frame nachgereicht; bei gesprochenen (TTS-)Antworten, Fehler-Turns und sehr kurzen Antworten übersprungen. Ephemer (nicht persistiert). Ein Chip, dessen Buchstaben nicht in der Schrift der verlangten Sprache stehen (Deutsch/Englisch → lateinisch; griechische Formelzeichen wie π/Ω, µ und ª/º zählen dazu), wird verworfen: das kleine Modell driftet gelegentlich ins Chinesische (#1638).
- **Befehlspalette** (`COMMAND_PALETTE_ENABLED`, opt-in/dark): `/` im leeren Eingabefeld (oder ein Touch-Button) öffnet eine Aktions- und Navigations-Palette — zu Seiten springen, eine Routine/ein Tool-Kommando ins Eingabefeld **vorbereiten** (kein Auto-Senden), oder die Agenten-Rolle für den nächsten Turn setzen. Tastatur-Navigation (Pfeile/Enter/Esc) + Touch + a11y. Der Anzeige-Filter (welche Aktionen sichtbar sind) richtet sich nach den Berechtigungen des Nutzers; die **eigentliche Rechte-Prüfung bleibt serverseitig** (Tool-Kommandos laufen als natürliche Sprache durch den Agent-Loop). Der Rollen-Hint ist nur eine weiche Routing-Präferenz für den nächsten Turn (serverseitig gegen `agent_roles.yaml` validiert) — keine Rechte-Eskalation.
- **Korrigieren & neu beantworten**: Hat der Router eine Anfrage falsch eingeordnet, korrigiert der Nutzer den Intent über „Falsch erkannt?" — das speichert wie bisher das Lern-Feedback **und** blendet zusätzlich einen **„Neu beantworten"**-Button ein. Ein Tipp führt den Turn mit der korrigierten Route erneut aus (kein Auto-Rerun — ein bewusster Tipp; geteilte Haushalts-GPU). Der korrigierte Intent reist als `corrected_intent` über den WS-Frame; das Backend (`agent_router.role_for_intent`, alleinige Quelle der Server↔Rolle-Zuordnung aus `agent_roles.yaml`) bildet ihn auf die **spezifischste** Agenten-Rolle ab (eine breite Sammel-Rolle wie `routine` überschattet die Fachrolle nie). Wiederverwendet den `role_hint`-Pfad — **nur Routing, keine Rechte-Eskalation** (jedes Tool bleibt zur Ausführungszeit berechtigungs-geprüft); ein nicht zuordenbarer Wert fällt auf normales Routing zurück.
- **Agenten-Rolle anzeigen & steuern** (`ROLE_SURFACING_ENABLED`, opt-in/dark): Jede Assistenten-Antwort zeigt ein kleines Badge mit der **Agenten-Rolle**, die sie erzeugt hat (Smart Home / Medien / Dokumente / …) — macht die Router-Entscheidung sichtbar. Ein Tipp auf das Badge **heftet diese Rolle für den nächsten Turn an** (verwendet den bestehenden `role_hint`-Pfad — nur Routing, keine Rechte-Eskalation). Die Rolle reist auf dem `done`-Frame mit und wird in `message_metadata.agent_role` persistiert, sodass das Badge beim Laden der Historie erhalten bleibt. a11y: Rollenname als Text (nicht nur Farbe). Bekannte Grenzen: bei orchestrierten Mehr-Domänen-Turns zeigt das Badge die einzelne primär klassifizierte Rolle; eine per ConfigMap neu hinzugefügte Rolle erscheint mit roher ID (graceful Fallback).
- **Gelöschte Konversationen bleiben gelöscht** (#1485): Wird eine Konversation an anderer Stelle gelöscht (anderer Tab, anderes Gerät, Aufräumen, Löschung nach Art. 17), legt der nächste Zug eines Tabs, der sie noch zeigt, sie NICHT unter derselben Sitzungs-ID neu an. Der Server vergibt eine frische ID (`session_replaced`), der Tab zeigt nur noch den laufenden Zug; eine Datei, die nach dem Löschen angehängt wurde, wandert mit. Grundlage ist ein Datenbank-Trigger, der jede gelöschte ID vermerkt (nur ID + Zeitpunkt). Die Vermerke bleiben in der Vorgabe unbegrenzt; mit `CONVERSATION_TOMBSTONE_RETENTION_DAYS=N` löscht eine tägliche Aufgabe die, die älter als N Tage sind (#1529) — außer es liegen unter der ID noch Anhänge oder offene Paperless-Vorgänge, dann bleibt der Vermerk. Meldet sich ein Client erst nach Ablauf, entsteht unter der alten ID eine neue Konversation. Design: `docs/design/chat-branching.md`.
- **Nachrichtensuche** (`MESSAGE_SEARCH_ENABLED`): Volltextsuche über Chat-Nachrichten — ein Suchfeld in der Konversations-Seitenleiste, in-Konversation (mit `session_id`) oder global (konversationsübergreifend). Treffer sind nach Postgres-FTS (`ts_rank`) sortiert, paginiert, mit hervorgehobenem Snippet, und ein Klick springt zur Nachricht (Scroll + Fokus). **Streng nach Konversations-Eigentümerschaft gefiltert** (`Conversation.user_id`) — Nachrichten sind keine Atome, daher NICHT über `circle_sql`; ein Nutzer findet nur Nachrichten in eigenen Konversationen (per Negativ-Test abgesichert). XSS-sicher (Backend liefert STX/ETX-Marker → echtes `<mark>`, kein `dangerouslySetInnerHTML`). Mehrsprachig (DE/EN/FR/IT/ES/NL `tsvector`-Union). a11y: Tastatur-Navigation (↑/↓/Enter/Esc), warmer Leer-Zustand bei 0 Treffern.
- **Letztes Gespräch fortsetzen** (`CHAT_CONTINUE_LAST_ENABLED`, opt-in/dark): Der leere Zustand eines neuen Chats bietet die zuletzt aktive andere Konversation an, wenn sie innerhalb von `CHAT_CONTINUE_LAST_WINDOW_MINUTES` (Default 60) liegt. Ein Klick wechselt dorthin, ohne etwas zu senden; nichts wird automatisch in den neuen Chat übernommen.
- **Artefakte** (`ARTIFACTS_TYPED_ENABLED`, opt-in/dark — Lane A): Generierte strukturierte Inhalte (Wochenplan, Einkaufsliste, Smart-Home-Status, kleines Diagramm) erscheinen inline im Chat-Turn als **typisierte Komponenten** statt als Code-Block — `table`, `list`, `keyvalue`, `chart`. Transportiert als **typisierte JSON-Daten → echte React-Komponenten** (kein Modell-HTML, kein Modell-SVG): jeder Wert läuft durch React's Escape-Boundary, Injection ist nicht anwendbar (dasselbe Vertrauensmodell wie der bestehende `AdaptiveCardRenderer`). Das `chart` ist hand-gezeichnetes Bar-/Line-SVG aus typisierten Serien (keine Charting-Abhängigkeit); Mehr-Serien-Diagramme unterscheiden per Farbe **plus** zweitem Kanal (End-of-line-Labels / Muster — WCAG 1.4.1, grayscale-lesbar). Produziert **nur** aus dem Hook-/Sub-Intent-/Orchestrierungs-Pfad (typisiertes Dict), **nie** durch Parsen der Agent-Freitext-Antwort. Backend prüft den DoS-Riegel (Kind-Allowlist + Größen-Caps), das Frontend-zod-Schema ist die maßgebliche Form-Validierung. **Fail-closed:** ungültige Form / werfender Renderer / unbekanntes Kind / hängender `partial` → escapter Code-Block-Fallback (nie ungesandboxtes Markup), gültig-aber-leer → warmer kind-spezifischer Leerzustand (≠ Fehler). Persistiert als `message_metadata.artifacts[]` (Array, per `id`), rehydriert beim Laden der Historie. Mehrere Artefakte pro Turn möglich; Streaming-Patches (gleiches `id` → anhängen, idempotent). Bounded `.card`-Container mit „generiert"-Hinweis; semantisches DOM (Screenreader), Tabellen mit horizontalem Scroll im Bubble. Lane B (free-form HTML/SVG in sandboxed iframe) wird **nicht gebaut** (Entscheidung 2026-09-20; der Platzhalter `ARTIFACTS_HTML_SANDBOX_ENABLED` wurde entfernt, ein Bau bräuchte eigenes Flag + Security-Review). Voraussetzung: enforcing baseline-CSP in `nginx.conf`. Design: `docs/design/chat-artifacts-sandbox.md`. **Erster Produzent:** eine Smart-Home-**Status/Übersicht**-Anfrage ("Wie ist der Status im Haus?", "Zeig mir den Smart-Home-Status") liefert über das `smart_home/status`-Sub-Intent (`ha_glue/services/smarthome_status.py`, `dispatch_sub_intent`-Hook) Prosa **plus** eine typisierte `table` (Raum · Gerät · Status) aus dem gecachten HA-Entity-Map — persistiert, rehydriert. Aktuierungs-Befehle ("mach das Licht an") klassifizieren NICHT als `status` und schalten weiterhin normal; bei HA-Ausfall: Prosa ohne Tabelle (nie Crash). Inert wenn `ARTIFACTS_TYPED_ENABLED` aus. **Vier Smart-Home-Produzenten** (alle `dispatch_sub_intent`, `ha_glue/services/smarthome_status.py` + `smarthome_artifacts.py`, aus dem gecachten HA-Entity-Map): `smart_home/status` → `table` (Raum·Gerät·Status); `smart_home/sensors` ("Temperaturen/Sensorwerte") → `keyvalue` (Raum → Temp·Feuchte); `smart_home/active_devices` ("Was ist gerade an?") → `list` der eingeschalteten Geräte; `smart_home/devices_per_room` ("Geräte pro Raum") → `chart` (Bar, Anzahl je Raum). Alle vier Sub-Intents stehen in der ConfigMap-served `config/agent_roles.yaml` (`smart_home.sub_intents`). **Gen-UI-Widgets** (Item 10, `services/widget_tools.py`): neben den festen Smart-Home-Produzenten kann der **Agent selbst** Widgets rendern. (1) **Wetter-Widget** — eine neue `weather`-Artefakt-Art (aktuelle Bedingungen + Tagesvorschau, WMO-Code → Wetter-Icon); bei Wetterfragen ruft der Agent `internal.weather_widget` auf, das `mcp.weather.get_weather` (Open-Meteo, `WEATHER_ENABLED`) holt und auf das `weather`-Artefakt abbildet. (2) **Listen/Tabellen auf Anfrage** — fragst du eine Liste/Tabelle an, rendert der Agent sie über `internal.render_table`/`internal.render_list` als Widget (strukturierte Daten als Tool-Argumente — weiterhin typisiertes JSON, NIE aus Freitext geparst; `artifact_service` validiert). Das Widget begleitet eine kurze Einleitung (ersetzt die Prosa nicht). (3) **Interaktive Gerätesteuerung** (`device_control`) — "steuere die Lichter" / "zeig mir die Lichtsteuerung fürs Wohnzimmer" rendert ein Widget mit klickbaren An/Aus-Schaltern (Lichter/Steckdosen), einem **Helligkeits-Schieberegler** für eingeschaltete Lichter, Szenen-Buttons und einem **Thermostat-Sollwert-Stepper** für Klima/Heizung (Producer `internal.device_controls`, liest **frische** HA-States, damit die Anfangswerte stimmen). Eine Interaktion ist der **Artefakt→Aktion-Rückkanal**: das Widget sendet einen `device_action`-WS-Frame (wie die Paperless-Bestätigungskarte, optional mit numerischem `value`), das Backend prüft **fail-closed die `HA_CONTROL`-Berechtigung** (ein Geräte-/Satelliten-Token ohne Nutzer wird bei aktiver Auth abgelehnt) und validiert Domain/Aktion/Wert (geklammert) erneut, bevor Home Assistant geschaltet wird — das Widget gewährt nichts, was du nicht ohnehin per Agent dürftest. (4) **Anwesenheitskarte** (`presence_map`, schreibgeschützt) — "wer ist wo?" zeigt Räume mit den aktuell anwesenden Personen (Producer `internal.presence_map`). Reitet auf `ARTIFACTS_TYPED_ENABLED`.
- **Raum-Handoff-Hinweis** (`ROOM_HANDOFF_ENABLED`, opt-in/dark — Chat-UI Item 8): folgt die Medienwiedergabe dem Nutzer in einen anderen Raum (Media-Follow), erscheint im Chat-Thread eine dezente Meta-Zeile "🔊 Wiedergabe folgt nach {Raum}" — der Payoff sichtbar gemacht, dass es Satelliten gibt. Backend `media_follow_service` emittiert einen `media_handoff`-Frame NUR bei erfolgreichem Resume, **raum-scoped** an die Zielraum-Geräte (dieselbe Privacy-Reichweite wie der bestehende Info-Toast — fremde Standorte werden nicht breiter sichtbar); Frontend `MediaHandoffIndicator` rendert transient (12 s, max 3, nie persistiert), `role="status"`/`aria-live`, Icon mit Text (nicht nur Farbe), dark + i18n. Unbekannter Raum → generisches "Wiedergabe folgt dir"; fehlgeschlagener Follow → nichts. (Der „Konversation fortgesetzt in {Raum}"-Fall ist als `continued`-Kind reserviert, Backend-Trigger noch offen.)
- **Nachrichten-Branching / Edit-and-Fork** (`CHAT_BRANCHING_ENABLED`, opt-in/dark — Chat-UI Item 1; Design `docs/design/chat-branching.md`): Du kannst **jede** deiner Nachrichten bearbeiten oder **jeden** Assistenten-Turn neu generieren — statt die Historie zu überschreiben, entsteht ein **Branch** im Konversationsbaum. Datenmodell: `messages.parent_message_id` (Self-FK) + `conversations.active_leaf_message_id`; der aktive Zweig ist der rekursive Pfad von der Leaf-Nachricht aufwärts (eine rekursive CTE, konversations-gescopt). Vier Pfade werden branch-bewusst: Historie-Laden, `conv_context`-Replay (heilt von selbst), Erinnerungs-Extraktion, und die Nachrichtensuche (auf den aktiven Zweig gefiltert + Index neu berechnet). Flag-aus = byte-identisch (CTE-always-on über den einmaligen Backfill). **Phase 2 (umgesetzt):** Fork von *jeder* Nachricht + ein **per-Nachricht `‹ n/m ›`-Branch-Umschalter** am Verzweigungspunkt (◂/▸ schaltet den aktiven Zweig um; `PUT …/active-leaf` löst auf die tiefste Leaf des Teilbaums auf) + **Branch löschen** (`DELETE /api/chat/{session_id}/branch/{message_id}` — eigentümer-gated 404, aktiver Zweig 409, Teilbaum gelöscht; zweig-lokale Memories werden **soft-deleted + entkoppelt**, KG-Provenienz entkoppelt). Das Erinnerungs-Handling ist ein **symmetrisches `recompute_memory_activation`** (`is_active = Quelle ∈ aktiver Pfad`, bei jedem Fork UND Umschalten neu berechnet) — das ergänzt die **Reaktivierung** beim Zurückwechseln und **schließt das Deactivate-at-Fork-Race**. Migration `pc20260618_message_branching`.
- **Credential Sanitization**: API-Keys und Tokens in MCP-Antworten werden automatisch aus der Chat-Anzeige redacted

### Chat-Historie
- **Session Management**: Getrennte Gespräche mit Datumsgruppierung (Heute, Gestern, Letzte 7 Tage, Älter)
- **Persistente Speicherung**: Alle Nachrichten in PostgreSQL
- **Follow-up Kontext**: LLM erhält Konversationshistorie; versteht "Mach es aus" oder "Und dort?" ohne explizite Referenzen
- **Gesprächsvariablen** (#1447, immer an): Aus Werkzeug-Ergebnissen gezogene Kennungen (letztes Paperless-Dokument, Jellyfin-Titel, n8n-Workflow, E-Mail — Regeln in `src/backend/config/context_extraction.yaml`, ohne LLM-Kosten) werden nach dem gespeicherten Zug in `conversations.context_vars` abgelegt und im nächsten Zug als `## Conversation Context` im Datenzaun `<context_variables>` in den Agent-Prompt gegeben, damit „Zeig mehr Details" weiß, was gemeint ist. Die Schlüssel eines Werkzeugs beschreiben EIN Objekt: was der neue Treffer nicht hat, wird gelöscht, und eine Suche ohne Treffer leert die Schlüssel dieses Werkzeugs. Alle Agent-Einstiege (Chat-WS Einzelrolle + Orchestrator, REST `/api/chat/send`); geschrieben und gelesen nur in einer Konversation in Reichweite des Aufrufers, und dort nur die eigenen — in einem geteilten Verlauf sieht kein Mitglied die Variablen oder Aktionsergebnisse eines anderen (auth-on, #1568, s. `docs/CIRCLES.md`). Werte sind begrenzt (nur Skalare, Leerraum zusammengezogen, 200 Zeichen je Wert, 2000 je Zug, 16 Schlüssel je Gespräch) und laufen durch `neutralize_delimiters`. Plugins ergänzen über den Hook `extract_context_vars`. Satelliten-Sprachzüge laufen nicht durch den Agenten und tragen darum keine Variablen.
- **Volltext-Suche**: Durchsuche frühere Konversationen
- **Satellite-Sessions**: Tägliche Sessions für Voice-Commands

### Dateianhänge & Weiterleitung an Paperless
- **Paperclip-Upload**: Nutzer hängen Dateien im Chat-Eingabefeld an; `POST /api/chat/upload` speichert sie, OCR läuft asynchron
- **Kein Text = fehlgeschlagen** (#1830): liefert die Textextraktion keinen verwertbaren Text (`None`, leer oder nur Leerraum) oder wirft sie, steht der Anhang auf `failed` mit der festen Meldung „No text could be extracted“ am Chip — nie `completed` ohne Text, nie der Text der Ausnahme. `extract_text_only` gibt `None` sowohl bei einem Absturz als auch bei einem Bild/Scan ganz ohne Text zurück; die Datei selbst liegt in beiden Fällen vor. Darum bleiben die Weiterleitungen (Paperless, E-Mail, Wissensdatenbank, Simba) an einem solchen Anhang verfügbar, nur „Zusammenfassen“ braucht Text und entfällt
- **„Zur Wissensdatenbank hinzufügen“** (`POST /api/chat/upload/{id}/index`, #1829): derselbe Weg wie der Auto-Index — wartende Dokumentzeile (`create_document_record_safe`, Eigentümer und Stufe aus der Ziel-KB), Auftrag an den Document-Worker (Split, OCR, Ablageabsicht), kein Docling im API-Pod. Antwort sofort mit `status: "queued"` (Toast „Wird zur Wissensdatenbank hinzugefügt …“), eine Datei, die die KB schon hat, mit `status: "duplicate"` statt 500 — es sei denn, ihre Kopie dort ist `failed`: dann wird sie auf die neue Datei umgehängt, auf `pending` gesetzt und erneut eingereiht (`status: "requeued"`, Toast „Neuer Versuch …“; gilt auch für den Auto-Index); Worker ohne Herzschlag → 503. Das Ergebnis kommt als `document_ready` / `document_error` über den Chat-WebSocket
- **OCR-Text im Kontext**: Der Agent sieht den extrahierten Text per `document_context`-Prompt-Block inklusive `[attachment_id=N]`-Marker pro Datei
- **Natürliche Weiterleitung nach Paperless**: „Lade diese Rechnung nach Paperless hoch" → Agent ruft `internal.forward_attachment_to_paperless(attachment_id=N)` auf; die Datei wird **direkt von Server-Storage** gelesen und als echte Bytes zum Paperless-MCP geleitet — der Agent handhabt nie Base64-Inhalte und kann daher nichts halluzinieren
- **Session-Scope**: Die Attachment-Lookup ist auf die Chat-Session des Nutzers beschränkt — kein Cross-Session-Zugriff auf fremde Uploads
- **Interaktive Bestätigungskarte**: Beim Cold-Start-Confirm (erste N Uploads) zeigt der Chat eine klickbare Karte statt einer getippten Syntax — pro unklarem Feld (Korrespondent / Typ / Tags / Speicherpfad) eine Auswahl „vorhandenen Treffer übernehmen / neu anlegen (editierbar) / leer lassen", Vorgaben vorausgewählt (nie „neu"). Der Nutzer klickt und bestätigt; das Frontend sendet eine strukturierte Entscheidung (`paperless_confirm`-WS-Frame) direkt an `internal.paperless_commit_upload`. Die getippte `ja` / `nein` / `1: 2, 2: neu`-Antwort bleibt als Fallback erhalten.
- **HTTP-Fallback**: `POST /api/chat/upload/{id}/paperless` als direkter Endpoint für Frontend-Buttons (ohne LLM im Loop)
- **Tags im Chat setzen**: „Tagge diese 15 Dokumente mit X" → ein einziger Aufruf `mcp.paperless.modify_document_tags` (Paperless `bulk_edit`), der Tags hinzufügt/entfernt und **alle übrigen Tags behält**; Schreibrecht `mcp.paperless.write`. `update_document(tags=…)` ersetzt dagegen die GANZE Liste — vorher taggte der Agent Dokument für Dokument, lief nach 5 Aufrufen in den Same-Tool-Schutz und löschte dabei vorhandene Tags (2026-11-23).
- **Restart-sicherer Abschluss** (#658): Der Commit lädt async hoch und beendet in einem Hintergrund-Task (Consume pollen → deferred Metadaten-PATCH → Tracking-Zeile). Überlebt der Consume das ~300s-Poll-Fenster ODER startet der Pod mitten im Poll neu, ginge dieser In-Memory-Task verloren und PATCH/Tracking landeten still nie. Die Abschluss-Intent wird deshalb als `paperless_pending_finalize`-Zeile **vor** dem Task-Spawn persistiert; ein periodischer Reconciler (`services/paperless_finalize_reconciler.py`) führt verlorene Abschlüsse jenseits einer Karenz erneut aus (idempotent, Redis-Lease pro Zeile, UNIQUE-Constraint auf `paperless_upload_tracking.chat_upload_id` als Concurrency-Backstop). Ein noch konsumierendes Ergebnis erstattet seinen Versuch zurück (gesund-langsam ≠ Fehler) und wird nicht erneut angekündigt; nach `MAX_ATTEMPTS` echten Fehlern ODER dem Wall-Clock-Backstop (`GIVEUP_HOURS`) wird die Zeile geschlossen und **laut** geloggt (nie still verworfen). Env: `PAPERLESS_FINALIZE_RECONCILER_*` (siehe `docs/ENVIRONMENT_VARIABLES.md`).

## Sprach-Interface

### Speech-to-Text (STT)
- **Whisper Integration**: OpenAI's Whisper für Offline-Transkription
- **Modell-Auswahl**: tiny, base, small, medium, large
- **Audio-Preprocessing**: Rauschunterdrückung und Normalisierung (opt-in)
- **GPU-Beschleunigung**: Optional mit NVIDIA GPU

### Text-to-Speech (TTS)
- **Piper Integration**: Natürlich klingende Stimmen, lokal generiert
- **Mehrsprachig**: Separate Stimmen pro Sprache (z.B. `de:de_DE-thorsten-high,en:en_US-amy-medium`)

### Voice Chat
- **End-to-End Voice**: Sprechen → Transkription → Verarbeitung → Antwort → Vorlesen
- **Sprechererkennung**: Automatische Identifikation mit SpeechBrain ECAPA-TDNN (192-dim Embeddings, Cosine Similarity)
- **Auto-Discovery**: Unbekannte Sprecher werden automatisch als Profile angelegt
- **Continuous Learning**: Verbesserte Erkennung durch jede Interaktion

Siehe [SPEAKER_RECOGNITION.md](SPEAKER_RECOGNITION.md) für Details.

### Visual Queries (Satellite Camera)
- **Kamera-Snapshot bei Wakeword**: Satellites mit Kamera (z.B. IMX219) fotografieren automatisch bei Wakeword-Erkennung
- **Vision-LLM**: Bild + Transkription werden an ein Vision-fähiges Modell (z.B. `qwen3-vl`) geschickt
- **Anwendungsbeispiele**: "Was steht auf diesem Zettel?", "Was siehst du?", "Welche Farbe hat das?"
- **Graceful Degradation**: Satellites ohne Kamera sind nicht betroffen; ohne Vision-Modell wird das Bild ignoriert
- **Audio-Ausgabe**: Antwort wird per TTS über DLNA-Renderer oder Satellite-Speaker abgespielt

Siehe [SATELLITE_CAMERA.md](SATELLITE_CAMERA.md) für Details.

### Füllsatz bei langsamen Sprach-Turns (`SATELLITE_FILLER_ENABLED`, opt-in; im Haushalt an seit 2026-11-20, #1576)
- **Kein Schweigen bei langsamen Aktionen**: Dauern Aktion (Paperless, Home Assistant, Suche) und das Formulieren der Antwort länger als `SATELLITE_FILLER_AFTER_SECONDS` (1,5 s), sagt der Satellit „Moment, ich schaue nach.“ — fester Text im Code, höchstens einmal je Turn, nie bei reinem Gespräch
- **Immer am Satelliten selbst**, auch wenn die Antwort an einen Raumlautsprecher geht
- **Nur Satelliten ab 1.4.22** (Fähigkeit `tts_queue`: Clips laufen nacheinander) und nur Sprachen mit eigener Piper-Stimme
- Aktivieren: Backend ausrollen → Flotte per OTA auf 1.4.22 → Schalter an

### Satelliten-Enrollment (Security Review H1, `SATELLITE_ENROLLMENT_ENABLED`, opt-in/dark)
- **Per-Satellite-Identität**: ein Satellit weist sich mit einem eigenen 256-bit-PSK (server-seitig nur als bcrypt-Hash in `satellites`, Migration `pc20260624`) im register-Frame aus, statt eine `satellite_id` nur zu **behaupten**. Schließt die H1-Wurzel: bislang konnte ein beliebiges LAN-Gerät als `sat-wohnzimmer` registrieren, den echten Satelliten verdrängen und den IRK-Push (Standort-Tracking-Schlüssel) abgreifen.
- **Effektiv-Modus**: aus (Default, Legacy, byte-identisch) → PERMISSIVE (Soak: vorgelegter PSK wird geprüft, falsch/unbekannt/widerrufen abgelehnt, kein PSK erlaubt-aber-geloggt; IRKs nur an verifizierte Sats) → ENFORCING (kein gültiger PSK → abgelehnt). Der Übergang ist ein **Auto-Flip mit persistenter Verriegelung** (`SATELLITE_ENROLLMENT_AUTOFLIP_ENABLED`): kippt erst, wenn JEDE eingeschriebene Zeile sich einmal authentifiziert hat, und öffnet die Flotte nie wieder von selbst.
- **Verwaltung**: Admin-UI auf der Satelliten-Seite (`/api/satellite-enrollment`, ADMIN-gated; Token wird **einmal** angezeigt) oder `bin/enroll_satellite.py`. Provisionierung per gitignored Ansible-host_var `satellite_enrollment_token` bzw. per-Pod-k8s-Secret. Eviction-Guard: ein unauthentifizierter Neuzugang verdrängt keinen eingeschriebenen Amtsinhaber. Gestaffelter Rollout + Break-glass in [ENVIRONMENT_VARIABLES.md](ENVIRONMENT_VARIABLES.md).

### Signierte OTA-Pakete (Security Review H6, `SATELLITE_OTA_REQUIRE_SIGNATURE` / `update.require_signature`, opt-in/dark)
- **Code-Authentizität statt nur Integrität**: ein OTA-Release wird über ein **offline mit Ed25519 signiertes Quell-Manifest** (Version + Pro-Datei-SHA256) abgesichert. Der Satellit prüft Signatur (gegen gepinnte Public Keys), Datei-Hashes und Version **vor** dem Install — eine kompromittierte/gefälschte Backend-Instanz kann keinen Code ausrollen, den sie nicht offline hat signieren lassen. Der private Key bleibt OFFLINE; das Backend **leitet** Manifest+Signatur nur weiter (`satellite_update_service`), kann nicht selbst signieren.
- **Modell „signiertes Quell-Manifest"** (statt Tarball-Signatur), weil das Backend das Tarball **dynamisch** baut. Signiert mit `bin/sign_satellite_release.py` (`--gen-key`/`--sign`/`--verify`); Public Keys sind git-safe (group_vars `satellite_release_pubkeys`, mehrere = Rotation). Die TLS-Prüfung des Downloads (H6-Surgical) wird Defense-in-depth.
- **Dark by default**: kein committetes `RELEASE_MANIFEST.json` + `require_signature=false` → Backend leitet `None` weiter, Satellit prüft nur Checksum (Legacy, byte-identisch). Eine **vorhandene aber ungültige** Signatur bricht den Install immer ab. Rollout + Break-glass in [ENVIRONMENT_VARIABLES.md](ENVIRONMENT_VARIABLES.md).

## Second Brain — Persönliches Wissensnetz

Renfield pflegt für jeden Nutzer ein persönliches Wissenssystem aus vier Informationsarten — Dokument-Chunks (RAG), Conversation Memories, Knowledge-Graph-Entities und -Relations — die über eine gemeinsame Atom-Registry ansprechbar sind. Cross-Source-Suche unter `/brain` fusioniert diese Quellen via Reciprocal Rank Fusion. Hinzu kommen aus Dokumenten extrahierte **Schicht-A-Fakten** (`document_fact`), die als eigene Quelle in dieselbe Fusion einfließen (grünes „Fakt"-Badge). Die Extraktion ist offen/generisch: deterministische Identifikatoren (Steuernummer, IBAN) plus ein LLM-Pass mit freier Faktenliste, sodass jeder Dokumenttyp seine eigenen Eckdaten trägt (Rechnungsdatum, Vertragskonto, Leistungszeitraum, Beträge, Aussteller, Zahlungsverpflichtung …). Einzige feste Bezeichnungen: **Zählerangaben** (`zaehlernummer`, `zaehlerstand` mit Zähler, Einheit, Ablesedatum und Anfang/Ende in einer auswertbaren Normalform) — nur wenn das Dokument einen Zähler nennt, nur für neu verarbeitete Dokumente; wie eine Zahl wie `12.345` gelesen wird, entscheidet die Sprache des Dokuments, die das Modell angibt. Optional (`SCHICHT_A_LEASE_FACTS_ENABLED`, Standard aus, im Haushalt an) kommen neun feste Bezeichnungen für **Mietverträge** hinzu (Parteien, Mietobjekt, Wohnfläche, Mietbeginn/-ende, Personenzahl, Vorauszahlungen, Umlage der Betriebskosten, Heizkosten-Verbrauchsanteil, je in einer auswertbaren Normalform) — Grundlage für den Entwurf der Nebenkostenabrechnung im Vermietungs-Plugin; nur ein Dokument mit Mietvertrags-Anker (Mietbeginn, Mietobjekt oder eine Partei) behält diese Arten, auf anderen Dokumenten werden sie verworfen. Optional (`SCHICHT_A_BANK_TRANSACTIONS_ENABLED`, Standard aus, im Haushalt an) kommt eine weitere feste Bezeichnung hinzu: **Buchungen aus PDF-Kontoauszügen** (`buchung`, je Buchung ein Fakt mit vorzeichenbehaftetem Betrag, Buchungs-/Valutadatum, Gegenseite und Verwendungszweck in einer auswertbaren Normalform; keine Obergrenze für die Zahl der Buchungen) — Grundlage für die gezahlten Vorauszahlungen der Nebenkostenabrechnung im Vermietungs-Plugin. Lange Texte (über 12.000 Zeichen) werden nicht mehr abgeschnitten, sondern in überlappenden Fenstern nacheinander gelesen. Details und Grenzen in `docs/SECOND_BRAIN.md` („Meter facts", „Lease facts", „Bank bookings", „Long texts"). Jede Dokumentkarte unter `/knowledge` zeigt eine inline **Fakten**-Panel, und die **Verpflichtungs-Agenda** unter `/brain/fristen` (Rechnungen + Behörden-Fristen, nach Dringlichkeit gruppiert) macht anstehende Fristen sichtbar — beide Flächen mit Herkunfts-Markierung (✓ deterministisch / ~ Modell-Vorschlag) und `⚑ rechtlich` bei gesetzlichen Fristen. Aus denselben Fakten synthetisiert ein LLM-Pass beim Ingest einen **sprechenden Dokumenttitel** (Aussteller + Dokumentart + Datum, z. B. „Mahnung Beispiel Abrechnung GmbH" statt `2026_05_23_10_55_18.pdf`), gespeichert in `documents.generated_title` und in der Dokumente-Liste als Anzeigename genutzt (Fallback: Metadaten-Titel → Dateiname). Bestehende Dokumente werden per `bin/backfill_document_titles.py` aus ihren bereits extrahierten Fakten nachträglich betitelt (kein Re-OCR).

**Dokumentsuche nach Name & Inhalt** (immer an): Das Suchfeld auf `/knowledge` (bzw. `/wissen/dokumente`) findet ein Dokument über seinen **Namen** (auch den synthetisierten sprechenden Titel), seine **Fakten** oder seinen **Inhalt** — unabhängig von den 100 zuletzt gezeigten Einträgen der einfachen Liste. Zuvor war ein älteres oder beim Ingest dedupliziertes Dokument in der UI faktisch unauffindbar, wenn es aus dem Recency-Fenster gerutscht war. Drei Signale schlagen Kandidaten vor (Name-Volltext + Teiltreffer, Schicht-A-Fakten, semantische Chunks), Reciprocal Rank Fusion sortiert sie, und **ein einziges Circle-Sichtbarkeits-Gate** stellt sicher, dass nur zugängliche Dokumente erscheinen (die Namenssuche allein ist nicht kreis-gefiltert — das gemeinsame Gate ist die alleinige Sicht-Grenze, sodass kein verstecktes Dokument durchsickert). Leere Eingabe → die gewohnte Liste nach Aktualität. Mehrsprachig (DE/EN/FR/IT/ES/NL). *Später (PR2):* föderierte Suche zusätzlich über Paperless.

**Dokumentsuche im Chat: beide Quellen, Zeitraum = Dokumentdatum** (immer an): Fragt man im Chat nach einem Dokument („Versicherungsrechnungen Feuer, Wasser, Sturm für 2025"), durchsucht der Dokument-Agent die lokale Wissensdatenbank UND Paperless. Ein genannter Zeitraum meint das **Datum des Dokuments**, nicht den Tag des Hochladens; er geht in beiden Quellen als Datumsfilter ein (`date_from`/`date_to`), nicht als Suchwort. Dokumente ohne erkanntes Datum fallen dabei nicht heraus, sie erscheinen als „Datum unbekannt". Nur wer ausdrücklich nach dem Hochladen fragt („was habe ich seit dem 1. Dezember hochgeladen?"), bekommt den Upload-Tag (`added_after`/`added_before`).

**Vereinheitlichter Wissens-Workspace** (Feature-Flag `wissen_workspace_enabled`, standardmäßig aus): Ist es aktiv, bündeln sich Dokumente, Suche, Graph, Erinnerungen, Fristen und die Review-Queue zu einem `/wissen`-Workspace mit persistenter Lens-Leiste, lens-bezogener Omnisuche und einem universellen Detail-Drawer (Klick auf ein beliebiges Atom → Detailansicht + Tier-Anpassung). Die bisherigen Einzelrouten leiten dann dorthin um; ist das Flag aus, bleibt die getrennte Navigation unverändert.

Siehe [SECOND_BRAIN.md](SECOND_BRAIN.md) für den narrativen Überblick und das Ingestion-Flow.

## Zugriffsebenen (Circles)

Eigentum und Sichtbarkeit wird über die **Circles** modelliert — eine fünfstufige Leiter (`self`, `trusted`, `household`, `extended`, `public`), die die reale Weitergabe-Intuition abbildet: etwas gehört mir, etwas meinen Vertrauten, etwas dem Haushalt, etwas benannten Externen, ein kleiner Teil öffentlich.

- Jedes Atom trägt **eine** Tier-Zuweisung
- Pro-Eigentümer-Dimension: Alice' `trusted` ist nicht Bobs `trusted`
- Vier-Zweig-Zugriffsregel: OWNER ∨ PUBLIC ∨ EXPLICIT GRANT ∨ TIER-REACH
- `AUTH_ENABLED=false` short-circuited den Filter (Single-User-Mode)

Siehe [CIRCLES.md](CIRCLES.md) für Datenmodell, Services, Routen und Frontend-Seiten.

## Projekte (Business-Instanz, `projects_enabled`, opt-in/dark)

Ein minimales **Projekt**-Modell für Business-Instanzen (Phase 1): jedes Projekt besitzt genau **eine** eigene KnowledgeBase (1:1, tier-gescoped auf `circle_tier`, Default 2 = Team/Haushalt), sodass Chat- und Dokument-Verlauf pro Projekt getrennt für RAG nutzbar werden. CRUD über `/api/projects` (`POST` legt Projekt + KB an, `GET` listet owner-scoped, `GET /{id}` owner-gated 404, `DELETE` entfernt nur die Projekt-Zeile und **behält** KB + Dokumente). Die `/projects`-Seite (Liste + Anlege-Formular) ist über dasselbe Flag gegated.

- **Dark by default**: `PROJECTS_ENABLED=false` → alle Routen 404, kein Nav-Eintrag, Household-Instanz byte-identisch. Kein Codebase-Fork — rein additiv hinter dem Flag.
- **Owner-scoped**: Auth an → nur eigene Projekte; `AUTH_ENABLED=false` (Single-User) sieht alle. Der Anleger besitzt Projekt und KB.
- **1:1-Invariante** in `services/project_service.py`: frische KB pro Projekt, kollisionssichere KB-Namen über die Projekt-ID, Projekt + KB in einer Transaktion.
- **Später (nicht Teil dieser Phase)**: Notizen (als 5. atom_type geplant). Protokoll-Pipeline (Zusammenfassung/Entscheidungen/Action-Items) + Meeting-Transkription sind inzwischen gebaut — siehe unten.

Migration `pc20260713_projects`.

### Projekt-Timeline (Phase 4A, `projects_enabled`, migration `pc20260719_project_links`)

Jedes Projekt hat unter `/projects/{id}` einen **chronologischen Verlauf** (neueste zuerst), der die projekt-zugehörigen Artefakte zu EINEM Feed zusammenführt: **Dokumente** (aus der 1:1-KB des Projekts), **Besprechungen** (`Meeting.project_id`), **Entscheidungen** (aus den bestätigten Minutes eines Meetings flach gezogen) und **Chats** (`Conversation.project_id`). `GET /api/projects/{id}/timeline` (owner-gated 404, paginiert) fragt jede Quelle einzeln ab und merge-sortiert in Python (heterogene Zeilen teilen keine SQL-Projektion), per-Quelle gedeckelt — spiegelt das Presence-Analytics-Single-Scan-Muster als Multi-Source-Merge. Migration `pc20260719_project_links` fügt ein nullable `project_id` (FK `ON DELETE SET NULL`) an `meetings` + `conversations`. Meeting-Upload akzeptiert ein optionales owner-validiertes `project_id`, und **`PATCH /api/meetings/{id}`** (owner-gated 404, `project_id=null` löst die Verknüpfung) erlaubt das nachträgliche Ändern/Entfernen. **Frontend**: `ProjectDetailPage` (Klick-Durchgriff aus der Projektliste, Timeline-Zeilen mit Icon je Typ + Deep-Links nach `/knowledge?doc=` / `/meetings`); auf der **Meetings-Seite** ein Projekt-Auswahlfeld im Upload-Formular UND pro Besprechungskarte (mit „— Kein Projekt —"), das nur erscheint, wo Projekte existieren (also `projects_enabled`-Instanzen) — so bleibt der Haushalt unverändert. Dokumente füllen die Timeline aus der Projekt-KB. Der analoge Projekt-Picker in der **Chat-UI** (`Conversation.project_id`) bleibt ein kleiner Follow-up. Dark by default.

## Notizen als 5. atom_type (Phase 4B, `notes_enabled`, opt-in/dark)

Handgeschriebene atomare **Notizen** (Markdown) als **erstklassiger Atom** (`atom_type='note'`): kreis-getiert, im polymorphen RRF-Store, mit Badge im `/brain`, und `[[bidirektionale Verlinkungen]]` auf dem KG-Substrat. Design: [`design/notes-atom.md`](design/notes-atom.md).

- **Modell** (`notes`-Tabelle, Migration `pc20260720_notes`): NOT-NULL `atom_id` (via `AtomService.create_with_source` — geboren als Atom, wie `document_facts`), `owner_user_id`, `project_id` (4A-Timeline-Synergie), `title` (der `[[link]]`-Schlüssel, unique je Owner), Markdown-`body`, GENERATED mehrsprachige FTS `search_vector` und ein **dense `embedding`** (`halfvec`, HNSW, Migration `pc20260721_notes_embedding`). Registriert in `AtomService._table_for_atom_type` + `_source_id_for`, `circle_sql.notes_circles_filter`.
- **Retrieval**: `NoteRetrieval` ist eine 8. Quelle in `PolymorphicAtomStore` (gated `notes_enabled`) → Notizen erscheinen in `/brain` / einer `/wissen`-Lens ohne Route-Änderung. **Hybrid** (`notes_semantic_search_enabled`, default an): ein dichter Embedding-Zweig (halfvec-Cosine) wird per RRF mit der Postgres-FTS fusioniert; sqlite fällt auf LIKE zurück. `note_service` bettet Titel+Body beim Schreiben ein (best-effort, Postgres-only, off-request via BackgroundTask) und degradiert auf FTS, wenn das Embed-Modell ausfällt. Backfill: `bin/backfill_note_embeddings.py`. Alles kreis-gefiltert.
- **`[[links]]`** (4B.2, KG-Substrat, **Option A**): jede Notiz spiegelt auf eine `kg_entities`-Zeile (`entity_type='note'`), jeder `[[Target]]` wird eine `kg_relations`-Zeile (`predicate='note_link'`) — nutzt `resolve_entity` (Dedup + Dangling-Stub) + `save_relation` + graph_expansion + den 3D-`/wissen`-Graphen wieder, KEINE parallele `note_links`-Tabelle. Owner-scoped über `resolve_entity(user_id=owner, entity_type='note', match_entity_type=True)` (zwei Owner mit „Roadmap" kollidieren nicht; eine Notiz „Bonn" verlinkt nie die Ort-Entität). **note→note** im MVP (note→beliebige-KG-Entität ist v2). `GET /api/notes/{id}/links` → {outgoing, backlinks}. Ein projekt-gescopetes Note erscheint auf der `/projects/{id}`-Timeline.
- **Frontend**: `/notes` (Anlegen + Liste + Inline-Bearbeiten + Löschen), `NoteLinksPanel` (Outgoing- + Backlink-Chips, Dangling gedämpft), Badge im `/brain`. **CRUD `/api/notes`** owner-gated 404, 409 bei Titel-Kollision. Dark by default.
- **Editor-Politur (4B.3)**: Markdown-Vorschau + Karten-Rendering via `react-markdown` + `remark-gfm` + ein `remarkWikilink`-Plugin (`[[Target]]`→Chips; `NoteMarkdown.tsx` rendert zu echten React-Elementen — kein Roh-HTML, CSP-sicher), ein `[[ ]]`-Titel-Typeahead-Editor (`NoteBodyEditor.tsx`) und eine **`/wissen` Notizen-Lens** (`pages/wissen/lenses.ts`; bei aktivem Unified-Workspace leitet `/notes` in die Lens um und der flache `nav.notes`-Eintrag entfällt, sonst die eigenständige `/notes`-Seite). Design: [`design/notes-atom.md`](design/notes-atom.md).

## Geplante Aufgaben (Scheduled Tasks, #1137, Engine läuft immer; UI `scheduled_tasks_enabled`, opt-in/dark)

DB-definierte wiederkehrende Jobs (Intervall ODER Cron, Start-/Enddatum, Aktiv-Schalter) statt der ~25 handkodierten `api/lifecycle.py::_schedule_*`. Eine **Engine-Schleife** (`services/scheduled_tasks/engine.py`) wählt pro Tick die fälligen Aufgaben und **startet jede als eigene `asyncio.Task`** (kein Inline-`await` → ein langsamer Job blockiert die anderen nicht). Design: [`design/scheduled-tasks.md`](design/scheduled-tasks.md).

- **Modell/Migration**: `ScheduledTask` / `scheduled_tasks` (Migration `pc20260827_scheduled_tasks`) — `handler_key`, `schedule_kind` (interval|cron), `interval_seconds`/`cron_expr`, `params`, `enabled`, `run_at_boot`, `start_at`/`end_at`, `next_run_at`, `last_run_at`/`last_status`/`last_error`/`last_duration_ms`, `consecutive_error_count`/`error_alerted_at` (Fehlserien-Alarm, s. u.), `is_builtin`.
- **Engine-Kern**: Einzel-Flug per Advisory-Lock (NS `0x5354`, dedizierte Verbindung); Boot-Force von `next_run_at` für `run_at_boot`-Jobs (der #678-Fix); `INSERT … ON CONFLICT (name) DO NOTHING`-Seeding (klobbert nie Admin-Änderungen); Intervall-Untergrenze = Engine-Tick; unbekannter `handler_key` = überspringen + zurückstellen (kein Fehler-Spin); Cron in der lokalen TZ; Drain der laufenden Runs beim Shutdown. `services/scheduled_tasks/registry.py` = `handler_key`→Handler (neuer Handler = nur Registry, NICHT `agent_roles.yaml`).
- **Built-ins**: **Paperless-Dedupe** (autonomes Aufräumen der Dubletten; self-gated auf `PAPERLESS_DEDUPE_RECONCILER_ENABLED`, ruft `mcp.paperless.dedupe_documents` — die Dedupe-Logik liegt im Paperless-MCP ≥1.12.0, das interaktive `internal.paperless_dedupe` ist ein Thin-Caller desselben Tools), **Paperless-Suchindex prüfen** (`paperless_index_health`, Fix B; dunkel hinter `PAPERLESS_INDEX_CHECK_ENABLED` und separat `PAPERLESS_INDEX_HEAL_ENABLED`: `mcp.paperless.search_index_health` (Paperless-MCP ≥ 1.13.0) prüft eine Seite Dokument-IDs aus der Datenbank gegen den Volltextindex — eine Positivkontrolle bzw. ein gemerkter Nachweis macht auch komplett fehlende alte Seiten erkennbar —, heilt fehlende per leerem PATCH (Paperless kennt kein REST-Reindex, indexiert aber bei jedem Dokument-Update neu; es wird kein Feld gesetzt, aber `modified` ändert sich und „Dokument aktualisiert"-Workflows laufen, daher verweigert das MCP die Heilung bei aktiven solchen Workflows außer mit `PAPERLESS_INDEX_HEAL_ALLOW_WORKFLOWS`), gibt Dokumente nach `PAPERLESS_INDEX_HEAL_MAX_ATTEMPTS` Versuchen auf (direkter Alarm, Durchlauf geht weiter) und wirft bei nachgewiesener, ungeheilter oder blockierter Lücke, damit der Fehlserien-Alarm greift), **Paperless-Audit (neue Dokumente)** (`paperless_audit`, täglich 02:00 per Cron, `new_only`, gated auf `PAPERLESS_AUDIT_ENABLED`, siehe „Paperless Audit → Täglicher Lauf"), `federation_audit_cleanup`, `upload_cleanup`.
- **REST + UI**: ADMIN-getiertes `/api/scheduled-tasks` (list/get/create/patch/run-now/delete; Built-ins sind bearbeiten-nicht-löschen; Schreibvorgänge validieren Zeitplan + `params`, berechnen `next_run_at` neu; run-now = beim nächsten Tick, 409 außerhalb des `[start_at,end_at]`-Fensters). Die **„Geplante Aufgaben"**-Seite (`/admin/scheduled-tasks`, `pages/ScheduledTasksPage.tsx`) ist per `/api/config/features`-Flag `scheduled_tasks_enabled` sichtbar. Die Engine läuft immer, ist aber **dark/inert**, bis eine Aufgabe aktiviert wird.
- **Lauf-Historie** (Tabelle `scheduled_task_runs`, Migration `pc20260828`): die Engine schreibt pro Lauf eine Zeile (Start/Ende, Status ok/error/skipped, Dauer, Handler-`detail` wie „deleted=200 remaining=1852", Fehler) und kappt auf die neuesten `scheduled_tasks_run_history_limit` (Default 50) pro Aufgabe. `GET /api/scheduled-tasks/{id}/runs`; die UI zeigt sie als aufklappbare Lauf-Historie je Aufgabe (Zeit · Status · Dauer · Ausgabe). Die Aufzeichnung ist vom Task-State-Commit isoliert — ein Log-Fehler stört die Planung nie.
- **Funktionssonden je MCP-Server** (`MCP_HEALTH_PROBE_ENABLED`, Vorgabe **an**; die Drosselung ist die YAML, nicht der Schalter): Der Grund, warum der Monitor durch beide Ausfälle im September schwieg. Die vorhandene Funktionsprüfung zählt **ausschließlich Timeouts** — ein App-Fehler sagt nichts über die Gesundheit des Servers, und das darf man nicht umkehren. Zwei blinde Flecken blieben: ein Ziel, das **jeden** Aufruf mit HTTP 500 beantwortet, sieht aus wie eine Folge von App-Fehlern (Paperless, 3 d 10 h tot, 13 von 13 grün), und ein Server, den **niemand aufruft**, erzeugt gar keine Stichprobe (n8n, unerreichbar, grün). Die Sonde entkommt dem: **wir** wählen einen billigen lesenden Aufruf, der gelingen *muss*, deshalb **ist** sein Scheitern ein Signal. Optionale `health_probe:`-Stanza je Server in `mcp_servers.yaml`; das Verdikt fließt als `probe_failed` in `_server_health` und damit in Kiosk, `internal.system_health` und den bestehenden Alarmweg. Ein **Reconnect löscht das Verdikt nicht** — er beweist nur, dass der Transport steht. Gesondet werden paperless, n8n und homeassistant; **`search` bewusst nicht** — dort wäre eine Trefferzahl ein dokumentiertes Falsch-Grün (Wikipedia beantwortet fast alles), es behält seine eigene Sonde aus `services/search_health.py`, deren Verdikt bisher nur auf Nachfrage sichtbar war und jetzt in denselben Kanal mündet.
- **Alarm bei Fehlserien** (Phase 4, `SCHEDULED_TASK_FAILURE_ALERT_ENABLED`, Vorgabe **an** als Not-Aus-Schalter; braucht `PROACTIVE_ENABLED`): Die Engine hat alles protokolliert und niemandem etwas gesagt — `last_status` hält nur den **jüngsten** Lauf, darin lesen sich 50 Fehlläufe in Folge wie einer. Genau so blieb ein anderthalb Tage scheiterndes Paperless-Dedupe unbemerkt. Zwei additive Spalten (`consecutive_error_count`, `error_alerted_at`, Migration `pc20260912_taskalert`) geben der Engine die **Serie**: ab drei Fehlläufen in Folge genau EINE Meldung an den Eigentümer-Admin über den geteilten `services/ops_alert.py`, Wiederholung erst nach sechs Stunden, dazu eine Erholungsmeldung beim nächsten Erfolg — aber nur, wenn überhaupt alarmiert worden war. Jeder Nicht-Fehler-Lauf (auch ein `skipped` bei unbekanntem `handler_key`) setzt die Serie zurück. Der Zähler läuft **unabhängig vom Schalter** und erscheint in der Admin-Liste als Kennzeichen; abgeschaltet wird nur die Zustellung.
- **Externe Erreichbarkeitsprüfung** (Phase 4b, `WATCHDOG_ENABLED` + `WATCHDOG_TARGETS`, leer ⇒ wirkungslos): Ein System, das steht, kann sich nicht selbst melden — der Wächter prüft deshalb **andere** Endpunkte, die Nachbarinstanz prüft diese. Er hat **keine eigene Alarmmechanik**: er läuft als eingebaute Aufgabe `watchdog` (120 s, bewusst ohne `run_at_boot`) und wirft bei einem nicht erreichbaren Ziel, womit Phase 4 Schwelle, Ledger, TTL und Erholung stellt. Das löst nebenbei die Mehr-Replikat-Frage — die Vorschusssperre lässt je Takt genau ein Replikat prüfen. Geprüft wird `/health/ready`, **nie** `/health`: letzteres meldet auch mit toter Datenbank „ok" und hätte durch den 21,5-Stunden-Ausfall vom 2026-09-11 geschwiegen. Ehrlich benannte Grenzen: fallen beide Instanzen gleichzeitig aus (derselbe `iscsid`-Neustart), schweigt auch die gegenseitige Prüfung; und ein zweites Ziel, das mitten in einer laufenden Fehlserie ausfällt, löst keinen zweiten Alarm aus (der Fehlertext nennt aber alle betroffenen Ziele).
- **Satelliten-Flotte prüfen** (eingebaute Aufgabe `satellite_fleet_watchdog`, stündlich, kein eigener Schalter; ruht ohne Satelliten-Funktion): vergleicht die eingeschriebenen Satelliten mit den verbundenen und meldet dem Admin die fehlenden — nur, wenn sich die Menge ändert, eine Rückkehr eingeschlossen. Mit `SATELLITE_DEAF_WATCH_ENABLED` (aus) meldet dieselbe Aufgabe auch verbundene Satelliten, deren Mikrofon nichts liefert (#1211).
- **Dokument-Ingest prüfen** (eingebaute Aufgabe `document_ingest_health`, stündlich; `DOCUMENT_STUCK_AFTER_HOURS`, Standard 24, 0 = aus): meldet per Fehlerserien-Alarm die IDs von Dokumenten, die nach dieser Zeit noch nicht fertig sind — in der Warteschlange, hängend in pending/processing oder ohne abgeschlossene Nachverarbeitung (Fakten, Titel, Datum, KG). Kein Dokument wird deshalb auf failed gesetzt: bei ausgefallenem Embedding pausiert der Dokument-Worker und macht von selbst weiter (#1825).
- **Status/Phasen**: Alle drei Phasen implementiert — Phase 1 (Engine + Built-ins), Phase 2 (REST + UI), Phase 3 (**16 von ~23 `_schedule_*` migriert**; inzwischen 32 eingebaute Seed-Rows in `services/scheduled_tasks/builtins.py`). Jeder migrierte Handler wiederholt seine Runtime-Gate im Handler (H4 — z. B. Obligation-Notifier/-Digest trugen ihre `..._enabled AND proactive_enabled`-Gate nur im Wrapper, nicht in `scan_all_users`, das das Fristen-Ledger konsumiert). **Legacy geblieben:** Whisper-Preload (Einmal-Job), Notification-Poller (persistente Verbindung), Reminder-Checker (15 s), die 3 Kiosk-WS-Push-Refresher sowie die später hinzugekommenen Dauerverbindungen `/ws/user`-Abonnent und Telefonie-Client.

## Meeting-Transkription + Diarisierung (§2, `MEETING_TRANSCRIPTION_ENABLED` / voice-server `MEETING_ENABLED`, dark by default)

Eine Mehrsprecher-Aufnahme hochladen → sprecher-attribuiertes Transkript in der Wissensbasis (RAG). Spike-gated gebaut (die `tests/eval/diarization/gates.yaml`-Gates bestanden 2026-07-14). Design: [`design/meeting-transcription.md`](design/meeting-transcription.md).

- **Upload** `POST /api/meetings/transcribe`: Einwilligung (`consent_confirmed`) ist Pflicht (sonst 422); mehrstündiges Audio wird chunk-weise auf die geteilte Uploads-PVC gestreamt (nie ganz im RAM), 202 `{id}`. Owner-gated Status-Poll `GET /api/meetings/{id}` (+ `/segments`), owner-gated Liste `GET /api/meetings` (neueste zuerst, 1-200) und owner-gated `DELETE /api/meetings/{id}` (Transkript-Dokument + Audio + Zeile via `purge_meeting`).
- **Sprache** (`language`, optional): pro Besprechung wählbar — `auto` (Whisper erkennt automatisch) oder ein ISO-Code (`de`/`en`). Das Upload-Formular bietet ein Auswahlfeld (Standard **Auto**). Ohne Angabe greift der Server-Default (`de`). **Hintergrund:** der Meeting-ASR-Pfad war fest auf Deutsch verdrahtet, sodass englische Aufnahmen als halluziniertes Deutsch transkribiert wurden — für die gemischt DE/EN-sprachige Geschäftskundschaft (xidra) ist die Sprache jetzt frei wählbar (Spalte `meetings.language`, Migration `pc20260722c`; im voice-server-Endpoint durchgereicht).
- **Worker** (`workers/meeting_worker.py`, `k8s/meeting-worker.yaml`, replicas:1): eigener Redis-Stream `renfield:tasks:meeting`; klont den Document-Worker plus einen **Row-Level-`status`+`heartbeat_at`-In-Flight-Guard** (4h-Jobs), Poison-Pill-Quarantäne und eine **4xx-terminal / 5xx-retryable**-Klassifikation (eine kaputte Aufnahme scheitert schnell statt die GPU endlos zu belasten).
- **voice-server** `POST /transcribe-meeting`: pyannote-Diarisierung + faster-whisper-Wort-Timestamps + eine **reine, fixture-getestete** `align_words_to_segments` + per-Cluster-ECAPA im ONNX-`/stt`-Raum. pyannote lädt nur bei `MEETING_ENABLED`; das Image backt GPU-torch cu128 + das pyannote-Modell (BuildKit-Secret).
- **Attribution**: ehrliche Pseudonyme ("Sprecher N") + Ein-Klick-Human-Labeling (`POST /api/meetings/{id}/relabel` → Re-Render → **Reindex in-place**, stabile `transcript_document_id`). Auto-Match an enrollte Sprecher wird nicht gebaut (Entscheidung 2026-09-20; anonyme Cross-Meeting-Fingerprints + Merge-on-Enroll decken den Bedarf).
- **Ingest**: in eine dedizierte „Meetings"-KB via `folder_ingest.ingest_document` mit `source="meeting_transcript"` (neue `documents.source`-Spalte, Migration `pc20260714b`), das **Schicht-A abschaltet** (D14 — keine Phantom-Fristen aus Small Talk) und `file_to_paperless=False`.
- **Retention**: `retention_until` beim Upload aus `meeting_retention_days` gestempelt; ein täglicher Job (`services/meeting_retention.py`) löscht abgelaufene Transkripte (über den Dokument-Lösch-Pfad) + Segmente + Audio, und räumt Audio abgeschlossener/fehlgeschlagener Meetings nach `meeting_audio_grace_days` (`meeting_keep_audio` opt-in).
- **Frontend** (`pages/MeetingsPage.tsx`, PR-3): flag-gated auf `meeting_transcription_enabled` (aus `/api/config/features` — Nav+Route fehlen, wenn aus). Upload-Formular mit **Pflicht-Einwilligungs-Checkbox**, Status-Liste, die nur pollt, solange eine Aufnahme pending/processing ist, Aufklappen einer fertigen Besprechung → Transkript-Turns + Sprecher-Umbenennung + Deep-Link zu `/knowledge?doc=`.
- **Robustheit** (nach dem ersten produktiven Upload gehärtet): der Upload-Aufruf setzt `timeout: 0`, weil der geteilte `apiClient` sonst eine mehrere-hundert-MB-Aufnahme nach dem 30-s-Default abbricht (client-seitig, ohne Server-Fehler — #1009). Und die voice-server-**GPU-OOM-Ursache** war **ECAPA**, nicht Whisper: das Meeting reicht das GESAMTE zusammengefügte Audio eines Sprechers ans Embedding, dessen onnxruntime-Arena die Spitze hält → `speaker_service.cap_clip` deckelt die ECAPA-Eingabe auf ein zentriertes 30-s-Fenster (`speaker_embed_max_seconds`, voice-server v0.3.6 #1012; verifiziert an wiederholten 32-min-Aufnahmen). Chunked-Transcription (`meeting_chunk_seconds`, v0.3.5) bleibt als Backstop für pathologisch lange Aufnahmen.
- **Status**: Migrationen `pc20260714_meetings` + `pc20260714b_document_source`. `MEETING_TRANSCRIPTION_ENABLED` ist auf Haushalt (`renfield`) **und** xidra umgelegt und Ende-zu-Ende verifiziert; der Config-Default bleibt `false` (neue Instanzen starten dark).

### Meeting-Protokoll (§2 Phase 3, `MEETING_MINUTES_ENABLED` / Frontend `meeting_minutes_enabled`, dark by default)

Aus einem fertigen, sprecher-attribuierten Transkript ein strukturiertes **Protokoll** erzeugen — Zusammenfassung + Entscheidungen + Aufgaben (Action-Items) — mit **Human-Confirm-Gate**, bevor irgendetwas ins Transkript-Dokument übernommen wird. Design: [`design/meeting-minutes.md`](design/meeting-minutes.md). Backend PR #984, Frontend PR-B #986.

- **Lifecycle** `minutes_status`: `none` → `draft` → `confirmed`. `POST /api/meetings/{id}/minutes/generate` (409, wenn nicht `completed`) lässt eine **`MinutesExtractor`**-LLM-Passage (spiegelt `schicht_a_extractor`, strikte JSON-Schema-Prompts `prompts/meeting_minutes.yaml`) einen Entwurf erzeugen; `GET/PUT …/minutes` liest/editiert; `POST …/minutes/confirm` (409, wenn nicht `draft`) rendert das Protokoll **in dasselbe Transkript-Dokument** (gleicher stabiler `transcript_document_id`-Reindex-Pfad wie die Re-Attribution — kein zweiter Ingest); `DELETE …/minutes` verwirft den Entwurf. Alles owner-gated 404. Neue Spalten `minutes`/`minutes_status`/`minutes_generated_at`/`minutes_confirmed_at` (Migration `pc20260718_meeting_minutes`, additiv).
- **Action-Items sind meeting-scoped** — bewusst KEINE Fristen/Obligations für die `/brain/fristen`-Agenda (`due_hint` ist ein WORTLAUT-Hinweis, kein berechnetes Datum).
- **Frontend** (`MinutesPanel` in `pages/MeetingsPage.tsx`, flag-gated auf `meeting_minutes_enabled`): auf einer aufgeklappten fertigen Besprechung — `none` → „Protokoll erzeugen"; `draft` → editierbare Zusammenfassung + Entscheidungen[] + Aufgaben[] mit Add/Remove, „Entwurf speichern"/„Bestätigen"/„Neu erzeugen"/„Verwerfen"; `confirmed` → Read-only + „Bestätigt"-Badge + „Bearbeiten". **Bestätigen speichert offene Edits automatisch zuerst** (kein stiller Datenverlust). Typed JSON in/out (React-Escape-Grenze), keine Model-HTML.
- **Dark by default** (`MEETING_MINUTES_ENABLED=false`); **auf beiden Instanzen an** — auth-on-Instanz zuerst, Haushalt seit 2026-09-21 (BL-0402). Aus → Panel fehlt, Endpunkte antworten 404.

### Meeting KG + Sprecher-Identität — Redesign (§2, Design [`design/meeting-kg-and-speaker-identity.md`](design/meeting-kg-and-speaker-identity.md))

Ein Meeting ist eine hochwertige KG-Quelle, aber der generische Ingest-Pfad verrauscht den Graphen (Pseudonym-Junk, Chunk-vs-Turn-Attribution) und der bestätigte Status/die Action-Points enden im JSON-Blob. Der Redesign behandelt ein Meeting als **eine strukturierte, sprecher-bewusste, human-confirmed Extraktion** (Tracks A–D). **Phase 0** (erster Schritt, low-risk):

- **Sprecher-Pseudonym-Strip**: `kg_post_document_ingest_hook` entfernt die `Sprecher N:`-Zeilenpräfixe aus Meeting-Transkript-Chunks (gated auf `source == "meeting_transcript"`), bevor der KG-Extraktor läuft — so wird „Sprecher 1" nicht als Junk-Person-Entität geminted, die über Meetings hinweg kollidiert. Bewusst eng: nur die Pseudonyme, ein human-umbenannter echter Name bleibt (legitime Cross-Meeting-Entität). Der generische Hook läuft weiter (Track B ersetzt ihn später durch die bestätigte sprecher-bewusste Passage).
- **UX „Deliverable first"** (Track D): die Meeting-Liste trägt einen **„Protokoll: Entwurf bereit"-Badge** auf der Karte (`minutes_status='draft'`, auf `GET /api/meetings` mitgeliefert; verlinkt auf die Detailseite). Die eigentliche Track-D-Oberfläche ist die **dedizierte Meeting-Detailseite** `/meetings/{id}` (`pages/MeetingDetailPage.tsx`, `useMeeting` → `GET /api/meetings/{id}`): das **Protokoll (Zusammenfassung/Entscheidungen/Aufgaben) ist die Standard-Ansicht ganz oben**, das rohe Transkript ist sekundär und **standardmäßig eingeklappt** darunter; ein prominentes **Entwurf-Bestätigungs-Banner** (`draftNudge`) verhindert, dass ein erzeugter Entwurf unbestätigt verrottet. Die **Listenkarte einer fertigen Besprechung ist jetzt ein Link auf die Detailseite** (kein Inline-Aufklappen mehr — die Karten-Affordanz war die erste Track-D-Scheibe). Geteilte Bausteine unter `components/meetings/` (`StatusBadge`/`TranscriptView`/`MinutesPanel`/`ProjectSelect`), von Liste und Detailseite gemeinsam genutzt. Gated wie zuvor (`meeting_transcription_enabled` für Route, `meeting_minutes_enabled` für die Protokoll-First-Ansicht).

## Konversations-Gedächtnis (Langzeit)

Renfield kann sich Dinge über Nutzer langfristig merken — Präferenzen, Fakten und Anweisungen werden als semantische Embeddings gespeichert und bei relevanten zukünftigen Gesprächen automatisch eingeblendet.

### Memory-Kategorien

| Kategorie | Beschreibung | Beispiel |
|-----------|-------------|---------|
| `preference` | Vorlieben und Stil | "Ich bevorzuge kurze Antworten" |
| `fact` | Gelernte Fakten | "Meine Katze heißt Luna" |
| `context` | Kurzlebiger Kontext (verfällt) | "Ich bin diese Woche im Urlaub" |
| `instruction` | Benutzerdefinierte Regeln | "Sprich mich mit Du an" |
| `procedural` | Verhaltensregeln | "Antworte immer auf Deutsch" |

### Funktionsweise
1. **Extraktion** — Memories werden automatisch aus Konversationen extrahiert (opt-in: `MEMORY_EXTRACTION_ENABLED`)
2. **Speicherung** — 768-dim Embeddings via pgvector mit semantischer Deduplizierung (Threshold: 0.9)
3. **Retrieval** — Bei neuen Nachrichten werden semantisch ähnliche Memories abgerufen (Cosine Similarity ≥ 0.5, max 3)
4. **Context Injection** — Relevante Memories werden in den LLM-Prompt eingefügt
5. **Decay** — Context-Kategorie Memories verfallen nach konfigurierbarer Zeit (default: 30 Tage)

**Produzenten: Browser *und* Satellit.** Die Extraktion (Schritt 1) hängt am gemeinsamen Seam `services/turn_extraction.py`: sowohl der Chat-WebSocket (`chat_handler`, nach dem `done`-Frame) als auch der Satelliten-Sprachpfad (`satellite_handler._spawn_satellite_extraction`, nach dem Persistieren des Turns) planen dieselbe Hintergrund-Extraktion ein — nie im Turn selbst, Antwort/TTS/Wakeword werden dadurch nicht verzögert, und eine fehlschlagende Extraktion kann den Turn nicht kaputt machen. Bis dahin extrahierte ausschließlich der Browser-Pfad; über einen Satelliten Gesagtes wurde beantwortet, gespeichert und sofort vergessen. Turns mit fehlgeschlagener Tool-Aktion (`action_success is False`) werden auf beiden Pfaden übersprungen. **Gesprochene Turns werden nur bei erkanntem Sprecher extrahiert**: ohne Speaker→User-Zuordnung (`User.speaker_id`) läuft weder die Memory-Extraktion noch der `post_message`-Hook (KG + Plugins) — eine unzugeordnete Stimme im Raum darf nicht zum Gedächtnis einer Person werden. Ebenso wird ein **nicht persistierter** Turn übersprungen (keine Konversations-`session_id`): Erinnerungen, die zu keiner Konversation gehören, entstehen so gar nicht erst.

### Vollständige Aufzählung (Self-Knowledge)

Die automatische Context Injection (Schritt 3) blendet nur die wenigen semantisch zur aktuellen Nachricht passenden Memories ein (max `MEMORY_RETRIEVAL_LIMIT`). Für **breite Fragen über den Nutzer selbst** ("Was weißt du über mich?", "Liste alle meine Vorlieben auf") reicht das nicht — eine vage Meta-Frage matcht die spezifischen Fakten schlecht. Dafür gibt es das Agent-Tool **`internal.list_my_memories`** (`services/memory_list_tool.py`): Es zählt die **eigenen** Memories des authentifizierten Nutzers ohne Vektor-Schwellwert auf, optional gefiltert nach Kategorie (`preference|fact|context|instruction|procedural`). Die `user_id` wird serverseitig aus dem authentifizierten Kontext injiziert — nie aus LLM-Parametern — sodass das Tool ausschließlich die Memories des fragenden Nutzers liest.

### Widerspruchserkennung

Opt-in Feature (`MEMORY_CONTRADICTION_RESOLUTION=true`): Beim Speichern neuer Memories werden bestehende auf semantische Ähnlichkeit geprüft. Memories im Threshold-Bereich (0.6–0.89) werden dem LLM zur Widerspruchsprüfung vorgelegt. Bei Widerspruch wird die alte Memory aktualisiert oder archiviert.

**Eigentums-Gate am Schreibpfad.** Sowohl die Widerspruchsauflösung als auch der v2-Batch-Pfad (`_apply_update_v2` / `_apply_delete_v2`) nehmen die zu ändernde Memory-ID aus der LLM-Antwort. Die Schema-Prüfung `validate_against_candidates` prüft ausschließlich die **Mitgliedschaft** in der Kandidatenmenge, nie das **Eigentum**. Deshalb gilt am Schreibpfad: identifizierter Turn → `user_id == asker_id` als WHERE-Bedingung (v2) bzw. Re-Check vor dem ORM-Schreibzugriff (v1); Turn **ohne Identität** (Gerät, Satellit, nicht erkannte Stimme) bei aktivierter Auth → Schreibzugriff wird verweigert und die Kandidatensuche liefert nichts (fail closed), da der Circle-Filter für `user_id=None` auf Public-Tier degradiert und damit fremde Zeilen enthält. Bei `AUTH_ENABLED=false` (eine Vertrauensdomäne, alle Zeilen tragen denselben Fallback-Eigentümer) bleibt das Verhalten unverändert.

### Audit Trail

Jede Änderung an Memories wird in der History dokumentiert:
- **Aktionen**: `created`, `updated`, `deleted`
- **Quellen**: `system`, `user`, `contradiction_resolution`
- **API**: `GET /api/memory/{id}/history` liefert die vollständige Änderungshistorie

### Konfiguration

```env
MEMORY_ENABLED=false                    # Master-Switch (opt-in)
MEMORY_EXTRACTION_ENABLED=false         # Auto-Extraktion aus Konversationen
MEMORY_RETRIEVAL_LIMIT=3                # Max Memories pro Query
MEMORY_RETRIEVAL_THRESHOLD=0.5          # Cosine-Similarity Schwellwert
MEMORY_MAX_PER_USER=500                 # Max aktive Memories pro Nutzer
MEMORY_CONTEXT_DECAY_DAYS=30            # Verfall für Context-Kategorie
MEMORY_DEDUP_THRESHOLD=0.9              # Deduplizierungs-Schwellwert
MEMORY_CONTRADICTION_RESOLUTION=false   # LLM-basierte Widerspruchserkennung
MEMORY_CONTRADICTION_THRESHOLD=0.6      # Untere Grenze für Widerspruchs-Check
```

## Agent System (ReAct)

### Übersicht

Jede Chat-Nachricht läuft durch EINE Agentenschleife (ReAct: Reason + Act). Davor steht kein Router-Modell und kein Modell-Planer, sondern eine einzige Frage an das Modell: zu welchem Bereich (eine Rolle mit Werkzeugen) gehört der Zug? Messungen und Begründung: `docs/design/agent-optimization-loop.md`, Stufe 5.

### Rollen als Bereiche

Eine Rolle mit Werkzeugen ist ein Bereich. Wählt das Modell genau einen, läuft der Zug als diese Rolle (Werkzeugbereich, Prompt, Schrittbudget, Unter-Absicht, Rollenmodell). Bei zwei Bereichen läuft die offene Rolle mit den Werkzeugen beider; ohne Bereich bleiben nur die bereichsübergreifenden Werkzeuge (Erinnerungen an mich, Kontakte, Dateien, Paketverfolgung). Fest steht die Rolle nur durch eine Tatsache: den Rollen-Hinweis der Palette, die Rolle aus „Korrigieren & neu beantworten" oder eine erkannte Kennung eines einzigen Bereichs (`AgentRouter.settled_role`, kein Modellaufruf). Der Wissensbasis-Schalter des Eingabefelds legt keine Rolle fest: eingeschaltet steht die Wissensbasis-Suche fest im Angebot des Zuges, eine Wissensfrage schlägt zuerst dort nach und eine leere Suche wird gesagt; jedes andere Werkzeug bleibt erreichbar, ein Auftrag wird also weiter ausgeführt. Das Rollen-Abzeichen zeigt die Rolle des gewählten Bereichs.

Die Rollen:

| Rolle | MCP-Server | Max Steps | Beschreibung |
|-------|-----------|-----------|--------------|
| `smart_home` | homeassistant | 4 | Licht, Schalter, Sensoren, Klima |
| `research` | search, news, weather | 6 | Web-Suche, Nachrichten, Wetter |
| `documents` | paperless, email, scanner | 8 | Dokument-Suche, E-Mail, Scannen |
| `media` | jellyfin, dlna, radio, samsung | 6 | Musik, Filme, Serien, Radio, DLNA-/TV-Wiedergabe |
| `workflow` | n8n | 10 | Workflow-Automation |
| `presence` | *(nur `internal.*`)* | 5 | Wer ist wo, Nachricht ausrichten, Rundansage |
| `reminders` | *(nur `internal.*`)* | 4 | Erinnerungen, Timer, „ruf mich an" |
| `rental` | *(nur `internal.*` des Vermietungs-Plugins)* | 20 | Nebenkostenabrechnung, Fristen, Nachzahlung/Guthaben; Entwurf der Abrechnung aus Dokumenten (Werkzeuge des Plugins `renfield-plugin-rental`, nur auf einer Instanz, die es lädt; die sechs Entwurfs-Werkzeuge nur mit dessen `RENTAL_AUTODRAFT_ENABLED` — fehlen sie, bietet der Router die Rolle gar nicht an (`requires_tools`); max. 20 Schritte ungemessen; sie merken nur vor — verbindlich wird erst die Sammelbestätigung des Eigentümers) |
| `routine` | homeassistant, calendar, weather, jellyfin, dlna, radio, samsung | 15 | Gute-Nacht-/Guten-Morgen-Routinen |
| `knowledge` | *(RAG-Pfad)* | — | Wissensbasis-Suche ohne Agent und ohne Paperless — im Haushalt seit 2026-12 entfernt (Durchgang D1, `documents` deckt beides), auf xidra noch da |
| `general` | alle Server | 12 | Komplexe domänenübergreifende Anfragen, Kalender, Listen/Tabellen |
| `conversation` | *(kein Agent)* | — | Smalltalk, allgemeines Wissen, Texte verfassen |

Rollen werden in `config/agent_roles.yaml` definiert. Pro Rolle sind separate Modelle und Ollama-URLs konfigurierbar.

**Routing-Spuren (`/admin/routing`, #1524):** Mit `ROUTING_TRACES_ENABLED=true` schreibt der Router jede Entscheidung in `routing_traces`: Rolle, Unterabsicht, die entscheidende Ebene (`area` für einen Zug mit genau einem Bereich, `single_loop` für zwei oder keinen, `role_hint`, `entity_id`; ältere Zeilen tragen noch `continuity`, `semantic`, `llm`, `fallback`) und deren Wert, wo die Ebene einen hat (Kontinuitätspunktzahl, semantische Ähnlichkeit). Erfasst wird über den `post_routing`-Hook (`services/routing_trace_service.py`), gelesen über `GET /api/admin/routing-traces` und `GET /api/admin/routing-stats`. Die Zeile enthält die **vollständige Nachricht** (entschieden 2026-11-10): nur `Permission.ADMIN` liest sie, die Aufgabe „Routing-Spuren aufräumen" löscht nach `ROUTING_TRACES_RETENTION_DAYS` (Vorgabe 14) — auch bei ausgeschaltetem Schalter —, und mit einem gelöschten Konto verschwinden dessen Zeilen. Erfasst sind Chat-Turns über den WebSocket-Pfad; bis #1524 rief die Seite zwei Routen, die es nie gab.

**Sprachzug-Spuren (#1613, Schritt 1):** Mit `VOICE_TURN_TRACES_ENABLED=true` schreibt das Backend am Ende jeder Satelliten-Sitzung eine **inhaltsfreie** Zeile in `voice_turn_traces`: Satellit, Raum, Grund für das Ende der Äußerung (`silence`, `timeout`, `button`, `canceled`, `expired`, `disconnect`, …), Aufnahmelänge, das VAD-Urteil des Geräts, Ende der Aufnahme, Ende der Antwortwiedergabe und `resumed`. `resumed` heißt: Am selben Gerät wurde noch während der Antwort oder höchstens 10 s danach wieder gesprochen, ein unscharfer Hinweis auf eine abgeschnittene Äußerung. Keine Person, kein Text, kein Audio. Gelesen wird nur als Summe über `GET /api/admin/voice-turns/stats` (nur Admin). Die Aufgabe „Sprachzug-Spuren aufräumen“ löscht nach `VOICE_TURN_TRACES_RETENTION_DAYS` (Vorgabe 30), auch bei ausgeschaltetem Schalter. Der voice-server begrenzt eine Browser-Äußerung über `MAX_UTTERANCE_SECONDS` (Vorgabe 600 s, bisher fest 60 s); seine Zwischentranskripte laufen über ein gleitendes 30-s-Fenster. Seit Schritt 1b auch der **Browser-Pfad**: Die Chat-Nachricht eines Sprachzugs trägt inhaltsfreie Zugdaten mit (Endgrund — `server_vad`, `max_utterance` vom voice-server, `silence` bzw. `button`, wenn der Browser selbst gestoppt hat —, Aufnahmelänge, Abstand zum Ende der vorigen Antwort, ein zufälliger Schlüssel je Seitenaufruf); das Backend schreibt daraus eine Zeile mit Quelle `browser`, ohne Raum und ohne Nutzer. `resumed` kommt hier aus dem im Browser gemessenen Abstand (≤ 10 s, 0 = in die Antwort hineingesprochen) und gilt nur innerhalb desselben Seitenaufrufs; die Statistik zeigt die Rate je Quelle. Details: `docs/VOICE_PIPELINE_DESIGN.md`.

### Complexity Detection

Der `ComplexityDetector` erkennt per Regex, ob eine Nachricht den Agent Loop benötigt (Zero-Cost, kein LLM-Call). Er entscheidet nur noch im REST-Pfad `POST /api/chat/send`; der WebSocket-Chat schickt jede Nachricht in die Agentenschleife:

| Muster | Erkennt | Beispiel |
|--------|---------|---------|
| Bedingung | Wenn-Dann-Konstrukte | "Wenn es regnet, schließe die Fenster" |
| Sequenz | Aufeinanderfolgende Aktionen | "Hole Wetter und dann suche ein Restaurant" |
| Vergleich | Schwellwert-Vergleiche | "Wärmer als 20 Grad" |
| Multi-Aktion | Zwei Aktionsverben mit "und" | "Schalte das Licht ein und stelle die Heizung ein" |
| Kombiniert | Zwei Fragewörter mit "und" | "Wie ist das Wetter und was gibt es Neues?" |

Nachrichten unter 10 Zeichen werden immer als einfach eingestuft. Alle Muster unterstützen Deutsch und Englisch.

### ReAct Loop

```
User (WS) → Rolle durch eine Tatsache festgelegt (Palette, Korrektur, Kennung)?
                          → ja, knowledge / conversation → RAG bzw. direkte Antwort (kein Loop)
                          → ja, andere Rolle, oder nein (Bereichsfrage → Rolle des Bereichs bzw. offen) → ReAct Loop:
                                          ├─ LLM: Plan → Tool Call 1
                                          ├─ Tool Result → zurück zum LLM
                                          ├─ LLM: Reasoning → Tool Call 2
                                          └─ LLM: Final Answer → Stream
```

### WebSocket Messages (Agent Loop)

| Type | Beschreibung |
|------|-------------|
| `agent_thinking` | Agent analysiert die Anfrage |
| `agent_tool_call` | Tool-Name, Parameter, Begründung |
| `agent_tool_result` | Ergebnis (Erfolg/Fehler, Daten) |
| `stream` | Finale Antwort (Token-für-Token) |
| `done` | Abschluss mit `agent_steps` Count |

### Media Transport Shortcuts

Einfache Medien-Befehle (`stop`, `pause`, `play`, `skip`, `weiter`, `leiser`, `lauter`) umgehen den Agent Loop und werden direkt als MCP-Tool-Call ausgeführt — für sofortige Reaktion ohne LLM-Overhead.

### Loop-Schutz

Der Agent bricht automatisch ab, wenn wiederholte Suchen (z.B. Jellyfin-Suche) keine neuen Ergebnisse liefern. Verhindert Endlos-Schleifen bei nicht-vorhandenen Medien.

### Stale-Tool-Error-Schutz

Frühere fehlgeschlagene Aktionen werden im `KONVERSATIONS-KONTEXT` mit dem Marker `[VORHERIGE_FEHLGESCHLAGENE_AKTION]` gekennzeichnet. Der Agent-Prompt weist explizit darauf hin, dass solche historischen Fehler **nicht** den aktuellen Zustand belegen — fordert der Nutzer dieselbe Aktion erneut an, wird das Tool neu ausgeführt statt mit einer alten Fehlermeldung zu antworten. Der Marker wird aus dem `action_success`-Metadatum am Message-Turn abgeleitet.

`action_success` bildet den **Ausgang** des Zuges ab, nicht die Rückkehr des Aufrufs (#1367). Ein Werkzeug, das seinen Fehlschlag in der eigenen Nutzlast meldet (`{"ok": false, …}` — die Form unserer eigenen MCP-Server), galt bis dahin als Erfolg, der Marker feuerte nie, und Renfield gab die alte Absage aus dem Verlauf wieder, obwohl die Sache längst behoben war. Der Ausgang einer Aktion ist ihr **letzter Versuch mit demselben Werkzeug**: eine sofort korrigierte Wiederholung ist eine Erholung, ein nicht wiederholter Fehlschlag bleibt einer — auch wenn danach ein anderes Werkzeug gelang.

### Konfiguration

```env
AGENT_ENABLED=false               # Master-Switch (opt-in)
AGENT_MAX_STEPS=12                # Max Reasoning-Schritte
AGENT_STEP_TIMEOUT=30.0           # Per-Step LLM Timeout (Sekunden)
AGENT_TOTAL_TIMEOUT=120.0         # Gesamt-Timeout
AGENT_MODEL=                      # Optional: separates Modell
AGENT_OLLAMA_URL=                 # Optional: separate Ollama-Instanz
AGENT_CONV_CONTEXT_MESSAGES=12    # Konversations-Kontext im Agent Loop
AGENT_ROUTER_TIMEOUT=30.0         # Router-Klassifikation (vom Chat-Weg seit Stufe 5 nicht mehr gerufen)
```

## Intent Feedback Learning

Renfield lernt aus Nutzer-Korrekturen und verbessert die Intent-Erkennung über semantisches Matching.

### Korrektur-Typen

| Typ | Beschreibung | Beispiel |
|-----|-------------|---------|
| `intent` | Falsche Intent-Klassifikation | "Das war kein Wetter-Intent, sondern Smart Home" |
| `agent_tool` | Falsches Tool im Agent Loop | "Falsches Tool gewählt" |
| `complexity` | Falsche Einfach/Komplex-Einstufung | "Das hätte der Agent machen sollen" |

### Funktionsweise

1. **Korrektur speichern** — Nutzer gibt Feedback über `POST /api/feedback/correction` oder den UI-Button
2. **Embedding erstellen** — Die ursprüngliche Nachricht wird als 768-dim Vektor gespeichert
3. **Ähnlichkeitssuche** — Bei zukünftigen Nachrichten werden semantisch ähnliche Korrekturen abgerufen (Cosine Similarity ≥ 0.75)
4. **Few-Shot Injection** — Gefundene Korrekturen werden als Beispiele in den Intent-Prompt injiziert
5. **Im Agenten (Chat und Sprache)** — Vor der Bereichsfrage sucht der Handler die Korrekturen des
   Fragenden zu einer ähnlichen Nachricht, gleich unter welchem Typ sie gespeichert sind (das Chat-Menü
   schreibt `intent`). Der Agent-Prompt nennt sie, und die Werkzeuge der nächstliegenden kommen ins
   Angebot des Zugs — auch wenn sie außerhalb des gewählten Bereichs liegen. Welches Werkzeug der Zug
   nutzt, entscheidet weiter der Agent. Bis 2026-12-29 las der Agent nur den Typ `agent_tool`, den
   niemand schreibt: eine Korrektur wirkte beim sofortigen „Korrigieren & neu beantworten", in einem
   späteren Chat nicht.

**Nur eigene Korrekturen.** Ein Treffer geht mit dem Anfang der korrigierten Nachricht in den
Prompt. Mit eingeschalteter Anmeldung zählen deshalb nur die Korrekturen des Fragenden (Intent,
Agent-Tool und die Komplexitätsweiche); ohne erkannten Nutzer, etwa bei einem unbekannten
Sprecher am Satelliten, und unter einem Geräte-Konto (Raumpanel: es steht für jeden davor, #1568)
gibt es keine. `GET`/`DELETE /api/feedback/corrections` zeigen und löschen
für einen normalen Nutzer nur die eigenen, für einen Admin alle; eine fremde Korrektur antwortet
mit 404. Ohne Anmeldung (ein Haushalt, eine Identität) gilt jede Zeile wie bisher.

### Konfiguration

```env
INTENT_FEEDBACK_CACHE_TTL=300     # Cache-TTL für Korrektur-Counts (Sekunden)
```

## Selbstlernen: prozedurale Skills (`SKILLS_ENABLED`, opt-in/dark)

- **Skills**: Nach einem komplexen Agent-Zug (≥ `SKILL_EXTRACT_MIN_TOOL_CALLS`, Vorgabe 3, erfolgreiche Tool-Calls) destilliert Renfield eine wiederverwendbare Schritt-für-Schritt-Prozedur (`procedural_skill`); passende Skills werden per Embedding-Ähnlichkeit in den Agent-Prompt gegeben (`SKILL_INJECT_TOP_K` 3, Schwelle 0.75). Mitgelieferte Seed-Skills in `src/backend/seed_skills/*.md`. CRUD, Freigabe, Pin und Stufe über `/api/skills`; Oberflächen `/brain/skills` und `/admin/skills`. Anleitung: [SKILLS.md](SKILLS.md).
- **Trajektorien** (`TRAJECTORY_CAPTURE_ENABLED`, aus): speichert den Verlauf jedes Agent-Zugs als JSONL-exportierbare Trainingsdaten (`/api/trajectories`, nur Admin; Aufbewahrung `TRAJECTORY_RETENTION_DAYS`, 30).
- **Werkzeug-Gesundheit** (`TOOL_HEALTH_TRACKING_ENABLED`, aus): Erfolgs-/Fehlerzähler je (Nutzer, Werkzeug); scheitert ein Werkzeug zu oft (`TOOL_HEALTH_WARN_MIN_USES` 5, `TOOL_HEALTH_WARN_SUCCESS_RATE` 0.5), steht eine Warnung im Agent-Prompt (`/api/tool-health`, `/admin/tool-health`).
- **Kurator** (`SKILL_CURATOR_ENABLED`, aus): führt nahezu gleiche Skills zusammen und archiviert alte, erfolglose; gepinnte bleiben. Manuell: `POST /api/skills/curator/run` (Admin).

## MCP Integration (Model Context Protocol)

### Übersicht

Alle externen Integrationen laufen als MCP-Server. Tools werden automatisch als `mcp.<server>.<tool>` Intents registriert — keine Code-Änderung nötig.

### Verfügbare Server

| Server | Transport | Beschreibung | Tools |
|--------|-----------|-------------|-------|
| **weather** | stdio (Python) | Open-Meteo | Vorhersage, Standort |
| **search** | stdio (`mcp-server-searxng`) | SearXNG Metasearch | 1 |
| **news** | stdio (npx) | NewsAPI | 2 (Suche, Top Headlines) |
| **jellyfin** | stdio (Python) | Media Server | 16, davon 9 agentsichtbar (Musik, Filme, Serien) |
| **radio** | stdio (Python) | Internetradio | Sendersuche und Wiedergabe |
| **dlna** | streamable_http | DLNA Renderer (Gapless Queue Playback) | 10 agentsichtbar (Play, Stop, Queue, Transport, Server durchsuchen) |
| **samsung** | streamable_http (eigenes Deployment, Host-Netz) | Samsung-TV | Ein/Aus, Tasten, Apps, Lautstärke |
| **n8n** | stdio (npx) | Workflow Automation | 12 (Workflow CRUD, Templates) |
| **paperless** | stdio (Python) | Dokumenten-Management | 7 agentsichtbar (`search_documents`, `get_document`, `update_document`, `modify_document_tags`, `list_correspondents`, `list_document_types`, `list_tags`); `upload_document` ist bewusst nicht im Agent-Prompt — siehe `internal.forward_attachment_to_paperless` |
| **files** | streamable_http (eigenes Deployment) | Überwachte Ordner für den Dokumenten-Ingest; hält die Dateisystem-Zugangsdaten, die das Backend nicht sehen soll | siehe [`FOLDER_INGEST.md`](FOLDER_INGEST.md) |
| **scanner** | streamable_http (eigenes Deployment) | Scan-Aufträge an Netzwerk- oder USB-Scanner | siehe „Scanner“ unten |
| **email** | stdio (Python) | Multi-Account IMAP/SMTP | 8, davon 4 agentsichtbar (List, Search, Read, Send) |
| **calendar** | stdio (Python) | Exchange, Google, CalDAV (Multi-Account) | 7, davon 3 agentsichtbar (Termine lesen und anlegen) |
| **tracking** | stdio (Python) | Multi-Carrier Paketverfolgung — Direkt-APIs (DHL/Deutsche Post, UPS, FedEx), kein Aggregator; DPD/Hermes/GLS als Web-Deep-Link | 2 agentsichtbar (`track_parcel`, `list_carriers`); `detect_carrier` als Helfer |
| **homeassistant** | streamable_http | Smart Home | 5+ (Steuerung, Status) |

### Konfiguration

Server werden in `config/mcp_servers.yaml` definiert:

```yaml
servers:
  - name: weather
    transport: stdio
    command: python
    args: ["-m", "renfield_mcp_weather"]
    enabled: "${WEATHER_ENABLED:-false}"
    refresh_interval: 300
    prompt_tools:
      - get_weather
    examples:
      de: ["Wie wird das Wetter morgen?"]
      en: ["What's the weather forecast?"]
```

**YAML-Felder:**

| Feld | Pflicht | Beschreibung |
|------|---------|-------------|
| `name` | Ja | Server-ID, genutzt als `mcp.<name>.<tool>` |
| `transport` | Ja | `streamable_http`, `sse` oder `stdio` |
| `enabled` | Ja | Env-Var Toggle (z.B. `"${WEATHER_ENABLED:-false}"`) |
| `prompt_tools` | Nein | Tool-Namen für den LLM-Intent-Prompt (alle bleiben ausführbar) |
| `tool_name_prefix_separator` | Nein | Für Server, die jedem Tool seine Herkunft voranstellen (Home Assistant: `intent__HassTurnOn` → `"__"`). Renfield kennt das Tool unter dem Teil dahinter; der Aufruf geht mit dem vollen Namen hinaus. |
| `examples` | Nein | Bilinguale Beispiel-Queries für den LLM-Prompt |

### Features

- **Eager Connection**: Verbindung beim Startup, nicht pro Request
- **Background Refresh**: Automatischer Health-Check und Tool-Refresh (konfigurierbar)
- **Partial Failure**: Ein fehlender Server blockiert nicht die anderen
- **Env-Var Substitution**: `${VAR}` und `${VAR:-default}` in der YAML-Konfiguration
- **Input-Validierung**: MCP-Antworten werden auf Größe begrenzt (`MCP_MAX_RESPONSE_SIZE`, default: 128KB)
- **Rate Limiting**: MCP-Tool-Calls unterliegen dem REST API Rate Limiting

### Admin-Endpoints

- `GET /api/mcp/status` — Server-Verbindungen, Tool-Counts, Fehler
- `GET /api/mcp/tools` — Alle entdeckten MCP-Tools mit Schemas
- `POST /api/mcp/refresh` — Tool-Listen manuell refreshen

### Konfiguration

```env
MCP_ENABLED=false                 # Master-Switch
MCP_CONFIG_PATH=config/mcp_servers.yaml
MCP_REFRESH_INTERVAL=60           # Background-Refresh (Sekunden)
MCP_CONNECT_TIMEOUT=10.0          # Verbindungs-Timeout
MCP_CALL_TIMEOUT=30.0             # Tool-Call-Timeout (global; pro Server/Tool überschreibbar via `call_timeout:` in mcp_servers.yaml — Zahl oder {tool: s, default: s})
MCP_MAX_RESPONSE_SIZE=131072      # Max Response-Größe (Bytes)
```

## Proaktive Benachrichtigungen & Erinnerungen

### Übersicht

Externe Systeme (Home Assistant, n8n) senden Events per Webhook an Renfield. Nutzer sehen Benachrichtigungen im Frontend und können sie per Sprache oder UI verarbeiten.

### Webhook-Integration

```
Home Assistant Automation → POST /api/notifications/webhook
                            (Bearer Token Auth)
                            → Renfield verarbeitet, dedupliziert (Text wörtlich)
                            → Frontend zeigt Benachrichtigung
```

### Features

- **Webhook-Empfang**: `POST /api/notifications/webhook` mit Bearer Token Authentifizierung
- **Semantische Deduplizierung**: Ähnliche Benachrichtigungen innerhalb eines Zeitfensters werden zusammengefasst (pgvector, opt-in)
- **Urgency-Klassifikation**: Automatische Dringlichkeitseinstufung (opt-in)
- **LLM-Enrichment**: technische Meldungen (`ops_alert`: MCP-Health, geplante Aufgaben, Paperless-Index) werden durch LLM-Kontext angereichert (opt-in; serverseitig verbürgt + `PROACTIVE_LLM_EVENT_TYPES` — persönliche und Webhook-Meldungen bleiben wörtlich, BL-0424)
- **Suppressions**: Nutzer können bestimmte Benachrichtigungs-Typen unterdrücken (semantisch)
- **Feedback Learning**: System lernt aus Nutzer-Interaktionen mit Benachrichtigungen (opt-in)
- **Privacy-aware TTS / Multi-Room-Auslieferung**: Benachrichtigungen werden präsenzabhängig im aktiven Raum vorgelesen; das `privacy`-Feld (public/personal/confidential) steuert, wer sie hört (Presence Detection + Audio Output Routing).

### Konfiguration

- **Master-Switch:** `PROACTIVE_ENABLED=true` (opt-in; aus = `/api/notifications/webhook` antwortet `503`). Webhook-Token via `POST /api/notifications/token` (Admin) generieren und in Home Assistant (`input_text.renfield_webhook_token`) hinterlegen.
- **MCP-Polling:** `NOTIFICATION_POLLER_ENABLED=true` lässt Renfield MCP-Server (E-Mail, Kalender) aktiv nach Events abfragen, statt nur Push-Webhooks zu empfangen.
- Vollständiger Einrichtungs-Guide + HA-Vorlagen: [`docs/PROACTIVE_NOTIFICATIONS.md`](PROACTIVE_NOTIFICATIONS.md) und [`docs/PROACTIVE_SCHEDULING_TEMPLATES.md`](PROACTIVE_SCHEDULING_TEMPLATES.md).

### Telefonie: Anrufe und Anrufbeantworter (#1650, `TELEPHONY_ENABLED`, dark)

Renfield hält eine ausgehende WebSocket-Verbindung zu einem Telephony-Gateway (Asterisk) in der DMZ und
bekommt per Push „Anruf von 0170… an 0301…“ und „Neue Nachricht von 0170… an 0301… (0:23)“. Jeder aktive Nutzer der Instanz
(ohne Geräte-Konten) bekommt eine eigene persönliche Meldung, ohne Raumansage. Nach einem Verbindungsabbruch
wird nachgeliefert; eine schon zugestellte Meldung kommt nicht doppelt. Details: `docs/sip-integration-plan.md`,
`docs/ENVIRONMENT_VARIABLES.md` → „Telefonie“.

Anrufer-Auflösung (`CALLER_LOOKUP_ENABLED`, dunkel): die Meldung nennt den Anrufer aus den Kontaktdaten, die der
jeweilige Empfänger sehen darf („Anruf von Beispiel Praxis an …“), mit Nummer und dem Hinweis „nicht geprüft“
(Rufnummern lassen sich fälschen); ohne Treffer Ort oder „Mobilfunk“. Entwurf: `docs/design/caller-lookup.md`.

Text der Nachricht (#1669, `VOICEMAIL_TRANSCRIPT_ENABLED`, dunkel): Renfield holt die Aufnahme vom Gateway,
lässt sie vom voice-server verschriften, **ohne Stimmabdruck** (`embed=false`, die Antwort muss es bestätigen),
und hängt den Text an die schon zugestellte Nachricht-Meldung derselben Empfänger an („…: „Bitte rufen Sie
zurück.“ (automatisch verschriftet, kann Fehler enthalten)“); die Meldung wird dabei `confidential`. Kein
zweiter Push, nie vorgelesen, nie an ein LLM. Entwurf: `docs/design/voicemail-transcript.md`.

Fax-Empfang (#1677, `TELEPHONY_FAX_ENABLED`, dunkel): Ein Fax an die Faxnummer der Instanz (T.38, sonst G.711)
kommt als PDF über das Gateway und wird wie ein Dokument aus dem überwachten Ordner abgelegt: in der
Wissensdatenbank „Fax“ des konfigurierten Besitzers (`TELEPHONY_FAX_OWNER`, Stufe `TELEPHONY_FAX_TIER`), mit
Texterkennung und in Paperless. Nur der Besitzer bekommt eine Meldung („Fax von … (3 Seiten)“; bei einem
Fehlschlag „fehlgeschlagen“ bzw. „die Ablage ist fehlgeschlagen“).

Registrierungs-Überwachung (#1680, `TELEPHONY_LINE_ALERTS_ENABLED`, dunkel): Ist eine Nummer der Instanz länger
als 2 Minuten nicht bei der Telekom angemeldet, bekommt der Admin eine Meldung („… ist nicht mehr bei der Telekom
angemeldet“) und eine Entwarnung, sobald sie wieder angemeldet ist. Dasselbe, wenn Renfield das Gateway länger als
`TELEPHONY_GATEWAY_ALERT_AFTER_SECONDS` nicht erreicht (dann kommt gar kein Anruf, keine Nachricht und kein Fax an).

Renfield ruft an (#1683, `TELEPHONY_OUTBOUND_ENABLED`, dunkel): „Ruf mich an und sag mir …“ klingelt das eigene
Telefon mit der Nummer der Instanz als Absender und spricht die Nachricht. Angerufen wird nur die eigene Nummer aus
„Mein Konto“, die erst nach einem Bestätigungsanruf mit sechsstelligem Code gilt. Nimmt niemand ab, kommt die
Nachricht als Meldung. Berechtigung `telephony.call` (Admin, Familie); höchstens `TELEPHONY_CALL_PER_HOUR` Anrufe.
Erinnerung per Anruf: „Ruf mich um 7 an und erinnere mich an …“ legt eine Erinnerung an, die zur Zeit anruft; geht
das nicht (Nummer, Berechtigung, Gateway) oder nimmt niemand ab, kommt sie als Meldung.

Renfield nimmt an (#1696, `TELEPHONY_INBOUND_AGENT_ENABLED`, dunkel): Auf den Agent-Leitungen des
Gateways nimmt Renfield selbst ab, sagt zuerst, dass hier ein KI-Assistent spricht, und führt ein kurzes Gespräch;
mehrere Anrufe auf mehreren Nummern laufen gleichzeitig. Im Modus `message` (Standard) nimmt er eine Nachricht auf:
Name, Anliegen und Rückrufnummer (die übermittelte Nummer bietet er an). Das Gespräch führt das Chat-Modell ohne
Thinking, nur mit den Zügen dieses Anrufs und ohne Werkzeuge, Benutzer oder Gedächtnis; antwortet es zu langsam
oder unbrauchbar, fragt Renfield für den Rest des Anrufs die drei Angaben fest ab. Modus `echo` (Diagnose)
wiederholt, was er verstanden hat.
Der Anrufer hat keine Rechte und keine Werkzeuge; es wird kein Stimmabdruck berechnet. Bei jedem Problem (aus,
voll, Fehler, Deploy) landet der Anrufer auf dem Anrufbeantworter. Sobald der Anrufer zu Ende gesprochen hat, sagt
Renfield sofort „Okay.“ (nicht in der Mitschrift), damit die Leitung während Erkennung und Antwort (~1,4 s) nicht
stumm ist. Mit `TELEPHONY_AGENT_EARLY_STT` beginnt die Spracherkennung schon in der Pause vor dem Satzende; spricht
der Anrufer weiter, wird das Ergebnis verworfen. Mit `TELEPHONY_AGENT_STREAM_REPLY` spricht Renfield den ersten Satz
der Antwort, während das Modell den Rest noch schreibt. Mit `TELEPHONY_AGENT_BARGE_IN` kann der Anrufer Renfield
ins Wort fallen: die Antwort bricht ab, was er sagt, ist der nächste Zug (nie während der Begrüßung mit dem
KI-Hinweis). Pro Instanz eigene Begrüßung und „für wen“ (`TELEPHONY_AGENT_GREETING`, `TELEPHONY_AGENT_ANSWERS_FOR`).
Entwurf: `docs/design/telephony-inbound-agent.md`.

Gesprächsnotizen (Modus `message`): Jeder angenommene Anruf wird mit Mitschrift in `telephony_calls` gespeichert
(Zug für Zug, damit ein Absturz nichts verliert) und nach `TELEPHONY_AGENT_RETENTION_DAYS` (30) gelöscht. Alle
aktiven Benutzer bekommen eine Meldung „Gesprächsnotiz von …“; Name, Anliegen und Rückrufnummer stehen als
„vom Anrufer genannt, nicht geprüft“ darin, vertraulich und nie im Embedding, im Gedächtnis oder im Wissensgraph.
Die Meldung verlinkt auf die Seite `/calls/<id>` mit Notiz, Mitschrift und Löschen (die Meldung geht mit); die
Liste steht unter `/calls`, im Menü „Anrufe“. Seite, Menüeintrag und API gibt es nur, wenn Telefonie, Agent und
Anmeldung an sind. Ein Anruf, dessen Sitzung mit dem Pod starb, erscheint nach 10 Minuten als „abgebrochen“ (Aufgabe
„Angenommene Anrufe aufräumen“, alle 10 Minuten, auch bei abgeschaltetem Agenten).

Anrufliste im Chat (`TELEPHONY_CALL_LIST_ENABLED`; im Haushalt und auf xidra seit 2026-12-30 eingeschaltet, Vorgabe aus): „Wer hat gestern angerufen?“ oder „Habe ich Nachrichten
auf der Mailbox?“ beantwortet der Agent mit `internal.list_calls`. Er sieht nur Eckdaten: Anrufer, angerufene
Nummer, Zeit, Dauer, Ausgang und ob eine Nachricht hinterlassen wurde. Was ein Anrufer gesagt hat, sieht er nicht
und verweist dafür auf die Seite „Anrufe“ und die Benachrichtigungen. Renfield speichert dafür nichts, sondern
fragt das Telefonie-Gateway ab, das Asterisks Gesprächsdatensätze liest.

### Benachrichtigungs-Glocke (#1653, `NOTIFICATION_BELL_ENABLED`, dark)

Eine Glocke mit Badge im Header zeigt die ungelesenen eigenen Benachrichtigungen, etwa Anrufe,
AB-Nachrichten und Erinnerungen, die nie auf gemeinsamen Geräten erscheinen. Ein Klick öffnet die Liste;
einzelne oder alle lassen sich als gelesen markieren. Neue Meldungen erscheinen sofort, ohne Neuladen
(über `/ws/user`). Die Glocke enthält nur Meldungen an die angemeldete Person, auch bei Admins;
öffentliche Meldungen erscheinen weiter als Einblendung auf allen Geräten.

Eine Meldung, die nicht in ihre zwei Zeilen passt, lässt sich aufklappen („Mehr anzeigen“; gemessen, nicht nach
Zeichenzahl) — so ist auch der Text einer AB-Nachricht zu lesen, der am Ende steht. Mit `NOTES_ENABLED` legt
„Als Notiz speichern“ die Meldung als eigene Notiz ab (Titel = Titel der Meldung + Datum/Uhrzeit, Stufe 0). Eckige
Klammern im Text werden dabei zu Vollbreite-Klammern: die Worte eines Anrufers können keine `[[Verknüpfung]]` im
Wissensgraph anlegen. Ab dem Speichern ist der Text Teil des eigenen Wissens (Suche, Antworten) — eine bewusste
Entscheidung je Meldung.

### Web Push (#79, `PUSH_NOTIFICATIONS_ENABLED`, opt-in/dark)

**Stand:** im Haushalt ist der Schalter gesetzt (2026-11-23); aktiv erst mit VAPID-Paar und Kontaktadresse im Secret `renfield-env-private`. xidra: aus.

- **Was**: Eine Benachrichtigung meldet sich auch bei geschlossenem Browser als Systemmitteilung — über die Web Push API (VAPID), ohne Firebase-SDK und ohne eigene App. Design: [`design/web-push.md`](design/web-push.md).
- **Wen**: genau die Personen, die die Benachrichtigung auch in der App erreicht (dieselbe Regel `is_visible_to` wie seit #1244): die adressierte Person, bei öffentlichen Meldungen ohne Adressat alle. Die Admin-Übersicht ist keine Zustellung.
- **Inhalt**: Der Push trägt **keinen Text** — nur Kennung und Dringlichkeit. Auf dem Sperrbildschirm steht „Neue Benachrichtigung“; den Inhalt holt die App nach dem Antippen authentifiziert von der eigenen Instanz und zeigt ihn im gewohnten Toast.
- **Einschalten**: je Gerät unter „Mein Konto“ (`/settings/account`). Die Browser-Rückfrage erscheint nur auf diesen Klick. Auf iPhone/iPad nur in der installierten App (Home-Bildschirm); nicht unterstützte und blockierte Zustände werden benannt. Abmelden gibt das Gerät wieder frei — ebenso eine Sitzung, die ohne Abmelden endet (abgelaufen, widerrufen), und ein anderes Konto, das sich im selben Browser anmeldet. Wer die Berechtigung `notifications.view` verliert, erhält keine Pushs mehr, kann sein Gerät aber weiterhin abmelden.
- **Voraussetzungen** (alle an einer Stelle, `services/push_preconditions.py`): Flag, `AUTH_ENABLED`, zusammengehöriges VAPID-Schlüsselpaar aus der Umgebung (`bin/generate-vapid-keys.py`), Kontaktadresse. Fehlt eine, bleibt die Funktion aus: die Routen antworten 404, es gibt keine Karte und beim Start genau eine WARNING.
- **Nicht gebaut**: Kategorien je Ereignisart (das Backend kennt keine), Volltext im Push, Wiederholungsversuche. Abgelaufene Abonnements (404/410 vom Zustelldienst) werden entfernt.
- **Tests**: gebaut und getestet gegen eine Attrappe des Zustelldienstes; Schalter-Stand der Instanzen siehe „Stand" oben.

### Erinnerungen

- **Zeitgesteuert**: Reminder mit Fälligkeitsdatum
- **API**: `POST /api/notifications/reminders` zum Erstellen, `GET /api/notifications/reminders` zum Auflisten
- **Hintergrund-Prüfung**: Fällige Erinnerungen werden automatisch als Benachrichtigungen ausgelöst
- **Per Sprache und Chat**: „erinnere mich in 20 Minuten an den Ofen“ legt an, „welche Erinnerungen/Timer laufen?“ listet, „brich die Erinnerung an den Ofen ab“ storniert (`internal.create_reminder` / `list_reminders` / `cancel_reminder`, #264). Jeder sieht und storniert nur die eigenen, auch Admins; Zeiten werden in Ortszeit genannt. Der Prüflauf beansprucht eine fällige Erinnerung mit einem bedingten `UPDATE`, bevor er sie zustellt: eine Stornierung, die zwischen Lesen und Zustellen ankommt, bleibt stumm; eine spätere meldet „bereits ausgelöst“, und eine gescheiterte Zustellung wird wieder freigegeben und erneut versucht. Benannte Timer stehen noch aus.

### Konfiguration

```env
PROACTIVE_ENABLED=false                     # Master-Switch (opt-in)
PROACTIVE_SUPPRESSION_WINDOW=60             # Dedup-Fenster (Sekunden)
PROACTIVE_TTS_DEFAULT=true                  # TTS standardmäßig aktiv
PROACTIVE_NOTIFICATION_TTL=86400            # Ablauf (24h)
PROACTIVE_SEMANTIC_DEDUP_ENABLED=false      # Semantische Deduplizierung
PROACTIVE_URGENCY_AUTO_ENABLED=false        # Auto-Urgency
PROACTIVE_ENRICHMENT_ENABLED=false          # LLM-Enrichment
PROACTIVE_LLM_EVENT_TYPES=ops_health,mcp_health,scheduled_task_health  # nur diese Meldungsarten durchs LLM
PROACTIVE_REMINDERS_ENABLED=false           # Erinnerungen
PROACTIVE_REMINDER_CHECK_INTERVAL=15        # Prüf-Intervall (Sekunden)
```

## Wissensspeicher (RAG)

### Übersicht

Renfield verarbeitet Dokumente und nutzt sie als Wissensbasis für kontextbasierte Antworten. Hybrid Search kombiniert semantische Vektor-Suche mit BM25 Full-Text-Search.

### Unterstützte Formate
PDF, DOCX, PPTX, XLSX, HTML, Markdown, TXT — verarbeitet mit IBM Docling.

### Pipeline

1. **Upload** → Automatische Verarbeitung und Duplikat-Erkennung (SHA256)
2. **Chunking** → Semantische Textaufteilung (konfigurierbare Chunk-Größe und Overlap)
3. **Embedding** → Jeder Chunk wird mit dem konfigurierten Modell vektorisiert (768-dim default)
4. **Hybrid Search** → Dense Embeddings (pgvector) + BM25 (PostgreSQL tsvector), kombiniert via Reciprocal Rank Fusion (RRF)
5. **Context Window** → Benachbarte Chunks werden automatisch zum Treffer hinzugefügt (±1 default)

### Features

- **Knowledge Bases** — Organisiere Dokumente in thematischen Sammlungen
- **KB-Sharing** — Teile Wissensdatenbanken mit anderen Nutzern (RPBAC)
- **Follow-up-Fragen** — RAG-Kontext bleibt für Nachfragen erhalten
- **Quellen-Zitation** — wissensgestützte Chat-Antworten zeigen die verwendeten Dokumente als anklickbare **Quellen-Chips** (siehe „Rich Content in Chat-Nachrichten")
- **Re-Embedding** — `POST /admin/reembed` nach Modellwechsel
- **knowledge_search Agent Tool** — Internes Tool im Agent Loop für kombinierte Suche über RAG-Dokumente und MCP-Quellen (Paperless). Liefert zusätzlich **circle-gefilterte Schicht-A-Fakten** (Steuernummer/IBAN/Aussteller/Fristen aus `DocumentFactRetrieval`) als eigenen `FAKTEN`-Block, sodass der Agent den präzisen Wert zitiert statt der Passage (aktiv bei `schicht_a_extraction_enabled`; Quell-Dokumenttitel separat circle-gefiltert, damit ein tier-übersteuerter Fakt keinen privaten Dokumenttitel preisgibt)
- **OCR-Engine (Tesseract, Standard)** — Garbled/gescannte PDFs werden automatisch neu-OCRt (`force_full_page_ocr`); Standard-Engine ist **Tesseract** (deu+eng), umschaltbar via `RAG_OCR_ENGINE` (`tesseract`|`easyocr`) und **fail-safe** auf EasyOCR, wenn die Tesseract-Runtime (CLI+deu/eng-Traineddata oder tesserocr-Binding) fehlt — Ingest stürzt nie ab. Ein 148-Dokument-Eval über den Flagged-Korpus (`bin/run_ocr_engine_eval.py --all-flagged`) zeigte Tesseract klar überlegen: 111/148 verbessert, nur 8 verschlechtert, Quality-Gate-Drop 0.68→0.30, kein Speed-Nachteil
- **Separate Embedding-Instanz** — `OLLAMA_EMBED_URL` für dedizierten Embedding-Server (entlastet die Haupt-Ollama-Instanz)

### Konfiguration

```env
RAG_ENABLED=true
RAG_CHUNK_SIZE=512                # Chunk-Größe (64-4096)
RAG_CHUNK_OVERLAP=50              # Overlap zwischen Chunks
RAG_TOP_K=20                      # Max Ergebnisse
RAG_SIMILARITY_THRESHOLD=0.4      # Mindest-Ähnlichkeit

# Hybrid Search
RAG_HYBRID_ENABLED=true           # Dense + BM25
RAG_HYBRID_BM25_WEIGHT=0.5
RAG_HYBRID_DENSE_WEIGHT=0.5
RAG_HYBRID_FTS_CONFIG=german       # simple/german/english (german für BM25 mit OR-Matching)

# Context Window
RAG_CONTEXT_WINDOW=1              # Benachbarte Chunks (0=deaktiviert)
```

### Eingegangene Post gehört dem Adressaten (`INGEST_ADDRESSEE_OWNERSHIP_ENABLED`, #1850)

Ein Dokument aus Watch-Folder, Scanner oder Postfach (samt PDF-Split-Teilen) gehört dem Menschen, an den es
adressiert ist: die Empfänger-Fakten werden normalisiert und exakt gegen Vor- + Nachname und gegen die Aliasse
geprüft, die ein Admin im Benutzerdialog pflegt („Weitere Namen als Adressat“, z. B. „Familie Muster“ — ein
Haushaltsname zählt NUR als Alias). Erster Adressat = Eigentümer, weitere erhalten einen Grant. Kein Treffer: ein
ausdrücklich eingetragener Eigentümer des Zugangs oder Postfachs behält es; nur bei einem Zugang ohne Eigentümer
gehört es dem Admin-Konto. Ein mehrdeutiger Adressat (eine Zeile nennt zwei Personen, ein Name passt auf zwei) bleibt
ebenso dort und erscheint auf **/brain/review** („Adressat unklar“): ein Klick auf die Person ordnet um. Jeder Admin
erreicht diese Dokumente immer. Ein altes Dokument, das jemand schon von Hand aus dem Eingang verschoben hat, bleibt,
wo es ist; dieselbe Datei ein zweites Mal eingeliefert ist ein Duplikat des schon umgezogenen Dokuments — nur
wenn der Einliefernde es schon erreicht; landet derselbe Brief in zwei Postfächern, bekommt jeder sein eigenes. Wissensgraph und Kontaktdaten entstehen erst nach der Regel, beim richtigen
Eigentümer. Code-Vorgabe aus, in allen Instanzen an. Langform: `docs/CIRCLES.md` → *Addressee ownership*.

### PDF-Split (Multi-Dokument-PDFs automatisch trennen, `PDF_SPLIT_ENABLED`, opt-in/dark)

Stapelscans enthalten oft 10+ unabhängige Einzeldokumente in EINER PDF-Datei.
Renfield erkennt das **selbstständig an den bestehenden Entry-Points** (Watch-
Folder, E-Mail-Ingest — alle laufen über den
document-worker, wo die Erkennung als Pre-Stage VOR Docling läuft), trennt die
Datei und ingestiert jedes Teilstück einzeln in KB + Paperless. Das kombinierte
Original wird archiviert (`status='split_archived'`, keine Chunks, nie in
Paperless, Bytes bleiben auf dem Uploads-PVC) und ist gegen Wiederbelebung
geschützt (flag-unabhängiger Worker-Guard, Reindex-409, Dedup als DUPLICATE).

- **Grenzen NUR aus Inhalts-Belegen** (neuer Briefkopf/Absender, Datum,
  Betreff, „Seite 1 von N"-Reset, Unterschrift + neuer Kopf) — **Seitenzahl
  ist niemals Gate, Cap oder Signal** (beliebige Mischung aus einseitigen
  Dokumenten und mehrseitigen Verträgen). Lange Dateien: Kontextfenster-
  Batching (`PDF_SPLIT_WINDOW_CHARS`); ein Strict-JSON-Call auf dem TEXT-Modell
  pro Fenster.
- **Whole-File-Konfidenz-Gate** (`PDF_SPLIT_AUTO_THRESHOLD`, Default 0.85):
  nur wenn JEDES Teilstück sicher ist, wird automatisch getrennt; unsichere
  Dateien landen als Vorschlag auf **/brain/review** („PDF-Aufteilung
  prüfen"): Bereiche editieren (nur kontiguitäts-erhaltende Operationen),
  Seiten-Snippets + On-Demand-Thumbnails, Bestätigen oder „Als EIN Dokument
  verarbeiten" (dauerhaft — eine abgelehnte Aufteilung wird nie erneut
  vorgeschlagen). Der Owner wird proaktiv benachrichtigt. Schlechte Scans werden in der
  dedizierten **Split-Lane** verarbeitet (`pdf-split-worker`): jede unlesbare
  Seite wird per Vision-Modell transkribiert (bewusst ohne Seiten-Cap,
  zeitlich begrenzt pro Aufruf), dann entscheidet dieselbe Boundary-Logik;
  Fail-Safe ist immer die Verarbeitung als EIN Dokument.
- **Leere Seiten** (`PDF_SPLIT_BLANK_FOLD_ENABLED`, Vorgabe aus, in beiden Instanzen an): eine leere
  Rückseite (≤ 30 Zeichen Textebene UND keine Tinte im Seitenbild) beginnt nie
  ein Dokument und wird nie eines — sie fällt dem vorangehenden Dokument zu,
  eine leere erste Seite dem folgenden. Ein rein leeres Teilstück entfällt samt
  seiner Konfidenz und hält den Stapel nicht mehr unter dem Gate.
- **Crash-sicher:** der Split-Plan wird VOR der Ausführung persistiert
  (`pdf_split_proposals`, approved) und bei Redelivery verbatim wiederholt
  (nie erneut das nichtdeterministische LLM); Resume-Keys = deterministische
  Kind-Dateinamen mit Parent-Hash-Präfix; transiente Fehler (LLM down,
  Disk voll) bleiben via `SplitTransientError` in der PEL-Retry-Schleife.
- Kinder erben KB/Owner/Tier/Paperless-Intent vom Parent
  (`split_from_document_id`-Lineage) und durchlaufen OCR/Schicht-A/KG/Paperless
  wie jeder normale Upload; `internal.ingest_status` weist archivierte
  Originale separat aus. Design: `docs/design/pdf-split.md`.
- **Auch aus dem Chat:** Ein im Chat angehängtes Sammel-PDF wird beim Auto-Index geschnitten; „lege das in
  Paperless ab" legt dann jedes Schreiben einzeln ab, nie das Original — auch wenn die Bitte noch vor dem Ende
  des Einlesens kommt (die Absicht bleibt am Anhang und wird nachgezogen). Ein Einzeldokument behält die
  Bestätigungskarte. Design: `docs/design/chat-upload-pdf-split.md`.

### Dokumentenscan (Papier → Wissensspeicher)

Ein USB-Dokumentenscanner speist Papier über den bestehenden Ingest-Pfad ein —
Dedup, Eigentümer/Tier, PDF-Split, Docling/OCR, Schicht-A-Fakten und die
Paperless-Ablage gelten unverändert; der Scanner ist lediglich ein weiterer
Produzent davor.

**Stand:** Phase 0 (`bin/scan.sh`) ist einsatzbereit — Duplex, A4, Farb- und
Durchschein-Korrektur, durchsuchbares PDF. Die Ablage in den Watch-Folder bleibt
vorerst ein Handgriff. Der MCP-Server (`renfield-mcp-scanner`) mit
sprachgesteuertem Scan und inhaltsbasiertem Routing auf **1..n Ziel-Instanzen**
ist seit #1243 **in Betrieb** (Entwurf: `docs/design/scanner-ingest.md`).
Der physische blaue Knopf am Gerät ist gebaut, aber seit 2026-10-26 **ab
Vorgabe abgeschaltet** — der Sensortakt setzte den Scanner fest. Gescannt wird
über Sprache, Chat oder die Weboberfläche.

Betriebshinweise, jeweils an echten Scans gemessen — sie gelten unverändert für
den späteren MCP-Server, der dieselbe PDF-Assemblierung vornimmt:

- SANE scannt voreingestellt **US Letter** (279,364 mm), 17,7 mm kürzer als A4.
  Ohne `--page-height 297` wird der Fuß jeder A4-Seite stillschweigend
  abgeschnitten — Bankverbindung, Steuernummer, Summen, Unterschriftszeile, also
  genau das Schicht-A-Material.
- `ocrmypdf` transkodiert Scans in der Voreinstellung (`--optimize 1`)
  verlustbehaftet nach JPEG. Ein Archiv-Master verlangt `--optimize 0`.
- Zweifaches Entzerren (Scanner **und** `ocrmypdf`) resampelt zweimal ohne
  Gewinn. Einmal genügt, und zwar auf den Rohdaten des Geräts.
- Ein **einseitiger** Schräglauf stammt immer aus der Software: ein schiefer
  Einzug verkantet stets **beide** Seiten eines Blattes.
- Duplex-Durchschein und der ausgeprägte Blaustich der Rohaufnahme werden über
  eine Kanal-LUT entfernt, die am Papier-Histogrammgipfel verankert ist.
- Ein Gerätefehler mitten im Stapel erzeugt **kein** Teil-Dokument: der Lauf
  bricht hörbar ab und bewahrt die bereits erfassten Seiten, statt einen zu
  kurzen Scan klaglos abzulegen.
- **Leere Rückseiten** einseitigen Papiers im Duplex-Einzug kann der Scanner
  selbst aussortieren (`SCANNER_BLANK_BACKS=off|measure|drop`, Vorgabe `off`;
  erst `measure` an echten Stapeln). Aussortierte Seiten bleiben bis zum
  Aufräumen des Stagings erhalten. Die Fertigmeldung im Chat nennt nur ihre
  **Anzahl** („2 leere Rückseiten wurden entfernt.“), nie die Seitennummern;
  ohne aussortierte Seite bleibt sie unverändert. Grenze: eine Markierung so
  blass wie Durchschein wird mit aussortiert. Einzelheiten:
  `docs/design/scanner-ingest.md`.

## Multi-Room Device System

### Unterstützte Gerätetypen

| Typ | Beschreibung | Verbindung |
|-----|-------------|------------|
| Satellite | Raspberry Pi Hardware | `/ws/satellite` |
| Web Panel | Stationäre Wand-Tablets | `/ws/device` |
| Web Tablet | Mobile Tablets | `/ws/device` |
| Web Browser | Desktop/Mobile Browser | `/ws/device` |
| Web Kiosk | Kiosk-Terminals | `/ws/device` |

### Raspberry Pi Satellites
- **Pi Zero 2 W** — Kostengünstige (~63€) Satellite-Einheiten
- **ReSpeaker 2-Mics HAT** (V1 + V2) — Mikrofonerfassung mit 3m Reichweite
- **ReSpeaker 4-Mic Array** — 4-Kanal-Erfassung mit arecord-Isolation (siehe [AUDIO_CAPTURE_4MIC.md](AUDIO_CAPTURE_4MIC.md))
- **Ansible Provisioning** — Automatisierte Einrichtung via Playbook (`src/satellite/provisioning/`)
- **Lokale Wake-Word-Erkennung** — OpenWakeWord mit ONNX Runtime (~20% CPU)
- **LED-Feedback** — Visuelles Feedback: Idle (Blau), Listening (Grün), Processing (Gelb), Speaking (Cyan), Error (Rot); „gehört, aber nicht verstanden" (zweimal kurz Magenta, ab v1.4.13, kein Ton — ein Fehlweckruf bleibt ohne Signal, #1386)
- **Hardware-Button** — Manuelle Aktivierung
- **Auto-Discovery** — Backend-Erkennung via Zeroconf/mDNS
- **OTA-Updates** — Version-Tracking und Update-Pakete
- **Orange Pi Zero 3W** — Esszimmer und Küche sind je ein Orange Pi Zero 3W (Allwinner A733) mit USB-ReSpeaker XVF3800. Beide laufen seit 2026-11-05/06 **bare-metal** über dasselbe Ansible-Playbook wie die Pis (`satellite_platform: orangepi`, ein frisches Board bekommt vorher `orangepi-first-boot.sh`), mit OTA wie die übrige Flotte und im IoT-VLAN; kein Satellit läuft mehr im k8s-Cluster. Ruhe ist auf dem XVF3800 ein langsam atmendes Blau (Gelb bleibt „verarbeitet gerade“); die Flotten-Helligkeit 0–31 wird seit 1.4.16 auf die 0–255 des Chips umgerechnet. Stärkeres Bluetooth (BT 5.4) → gut geeignet als BLE-Präsenz-Anker.

### Zentrale Wake-Word-Verwaltung
- Admin-UI für zentrale Konfiguration
- Automatische Synchronisation per WebSocket an alle Geräte — seit Satellit 1.4.17 auch ein neu trainiertes Modell unter demselben Namen (SHA-256 je Modell im Push; abweichende Datei wird geprüft ersetzt und neu geladen)
- Konfigurierbare Keywords (Alexa, Hey Mycroft, Hey Jarvis, etc.)
- **Mehrsprachiger Haushalt**: Sowohl Satelliten als auch der Browser-Detektor laden **alle** gepushten Wake-Words gleichzeitig (kommagetrennter Satz, z.B. `renfield_de` + `renfield_en`) — nicht nur das erste.

Siehe [WAKEWORD_CONFIGURATION.md](WAKEWORD_CONFIGURATION.md) für Details.

### Audio-Output-Routing
Intelligentes TTS-Routing zum optimalen Ausgabegerät pro Raum (prioritätsbasiert, mit Verfügbarkeitsprüfung). Unterstützt Renfield-Geräte, HA Media Players und DLNA Renderer. Optional (`OUTPUT_PROVIDERS_ENABLED`): **generische Output-Provider** — neue Marken (Samsung TV, künftig Sonos/LG) werden room-auswählbar/-abspielbar/-steuerbar per `output_provider:`-Stanza in `mcp_servers.yaml`, ohne Backend-/Frontend-Code; inkl. Power-on (Wake-on-LAN) vor Wiedergabe. Siehe `docs/OUTPUT_ROUTING.md`.

### DLNA Gapless Album Playback
DLNA-Renderer ermöglichen lückenlose Album-Wiedergabe: Jellyfin liefert die Tracks, der DLNA MCP Server queued sie gapless auf dem Renderer. Album-Art und Metadaten werden an den Player und als Inline-Bild in den Chat weitergegeben. Siehe `internal.play_album_on_dlna` Tool.

Siehe [OUTPUT_ROUTING.md](OUTPUT_ROUTING.md) für Details.

### Automatische Raum-Erkennung
- **IP-basiert**: Stationäre Geräte werden anhand der IP-Adresse erkannt
- **Kontext-Weitergabe**: Raum-Kontext wird an LLM übergeben
- **Implizite Befehle**: "Schalte das Licht ein" funktioniert ohne Raum-Angabe
- **Raum-Vorgabewert bei Smart-Home-Zügen**: Der Prompt nennt den Raum des Geräts nicht. Nennt der Befehl
  keinen Raum, lässt der Agent den Raum im Werkzeugaufruf offen, und beim Ausführen wird der Raum des Geräts
  eingesetzt. Ein Folgezug ("Und wieder aus.") bleibt damit im Raum des vorherigen Zugs, auch wenn der ein anderer
  ist als der des Geräts; "im ganzen Haus" gibt der Agent über einen eigenen Parameter an, dann wird kein Raum
  eingesetzt. Dasselbe gilt für die Schalter-Anzeige ("Zeig mir die Schalter hier."). Eine Frage nach "hier"
  ("Wie warm ist es hier?") beantwortet der Agent für den Raum des Geräts: Den Raum erfährt er beim Schreiben
  der Antwort. Lief der vorherige Sprachzug in einem anderen Raum ("Mach in der Küche das Licht aus." – "Und
  hier im Raum auch."), erfährt der Folgezug das als Tatsache und schaltet den Raum des Geräts.
  Medien- und Routine-Züge bekommen den Raum weiterhin im Prompt genannt.

### Frontend-Verbindungsarchitektur

Das Frontend nutzt **zwei unabhängige WebSocket-Verbindungen** für Chat und Gerät, dazu (bei `USER_EVENTS_ENABLED`, Vorgabe an) `/ws/user` für inhaltsfreie Live-Aktualisierungen je Nutzer:

| Verbindung | Endpoint | Zweck |
|------------|----------|-------|
| Chat WS | `/ws` | Chat-Nachrichten, Session-Persistenz |
| Device WS | `/ws/device` | Geräte-Registrierung, Raum-Zuweisung, Capabilities |
| User WS | `/ws/user` | Live-Aktualisierung (z. B. Benachrichtigungs-Glocke), siehe `.claude/rules/user-events.md` |

Chat funktioniert ohne Geräte-Registrierung, aber Raum-Kontext erfordert diese.

## Raum-Management

- **CRUD-Operationen**: Räume erstellen, bearbeiten, löschen
- **Alias-System**: Normalisierte Namen für Sprachbefehle
- **Home Assistant Area Sync**: Import und Export von Areas mit Konfliktlösung
- **Source-Tracking**: Ursprung des Raums (Renfield, Home Assistant, Satellite)
- **Geräte pro Raum**: Übersicht, Online-Status, Geräte verschieben

## Home Assistant Integration

Steuerung erfolgt über den Home Assistant MCP-Server (`HA_MCP_ENABLED=true`) oder die direkte REST API (`/api/homeassistant`).

### Gerätesteuerung
- **Lichter**: Ein/Aus/Dimmen/Farbsteuerung
- **Schalter**: Beliebige Schalter steuern
- **Klimaanlagen**: Temperatur und Modi
- **Rollläden**: Öffnen/Schließen/Position
- **Sensoren**: Status abfragen

### Natural Language Control
```
"Schalte das Licht im Wohnzimmer ein"
"Mach die Heizung im Schlafzimmer auf 21 Grad"
"Sind alle Fenster geschlossen?"
"Aktiviere Filmabend"
```

### Entity Discovery
- Automatische Erkennung aller Home Assistant Entities
- Keyword-Refresh: `POST /admin/refresh-keywords`
- Domain-Filterung, Echtzeitstatus

## Kamera-Überwachung

### Frigate Integration
- **Event-Erkennung**: Person, Auto, Tier, etc.
- **Snapshot-Zugriff**: Bilder von Events abrufen
- **Zone-Überwachung**: Verschiedene Bereiche
- **Event-Historie**: Zeitliche Suche, Objekt-Filterung, Konfidenz-Werte

### Konfiguration
```env
FRIGATE_URL=http://frigate.local:5000
FRIGATE_TIMEOUT=10.0
```

## Paperless Audit

Automatisierte Metadaten-Prüfung für Paperless-NGX Dokumente via LLM. Opt-in via `PAPERLESS_AUDIT_ENABLED=true`.

### Funktionsweise

1. **Scan** — Alle Paperless-Dokumente werden per MCP aufgezählt, **index-unabhängig** über `mcp.paperless.list_all_documents` (`renfield-mcp-paperless` ≥1.11.0, DB-geordnet nach `id`, voll paginiert — dieselbe Aufzählung wie die Dedupe). Der alte `created_before`-Sweep über `search_documents` fand live nur 1567 von 2995 Dokumenten: die Antworten sind auf ~20 Treffer gekürzt, ein Datum mit mehr Dokumenten ließ ihn springen oder hängen, und er sah nur, was der Suchindex kannte. Er ist nur noch Fallback, wenn die Antwort den `total_count`-Contract-Marker nicht trägt (ältere MCP), und meldet sich dann mit einer WARNING. Ein Lauf gibt `enumeration_complete` zurück; ein kurzer, abgeschnittener oder Marker-loser Durchgang gilt nie als vollständig.
2. **OCR-Qualitätsprüfung** — Heuristische Bewertung (1-5) ohne LLM via `utils/ocr_quality.score_ocr_quality` (geteilt mit der Ingest-Pipeline, damit die „Zeichensalat"-Definition nicht auseinanderdriftet): bewertet fehlende Leerzeichen (zusammengelaufene Wörter), hohe Sonderzeichen-Dichte, Fragmentierung (sehr kurze Zeilen) **und Zeichen-Level-Garbling bei normalem Wortabstand** (`_garbled_token_ratio`: Anteil word-artiger Tokens mit interner Interpunktion `Bez:-ihl` oder vokallosen Runs `KIJ` — bei schwerem Garble Score-Cap auf ≤2). Letzteres fängt genau den Fall, den die drei anderen Signale verfehlen: ein rotierter/schlechter Scan OCR't zu *echt aussehendem* Abstand, aber falschen Buchstaben (gemessen an einem realen Beleg: Garble-Ratio 0.46, sauberer Text 0.00). Eine „wiederholte Zeichen"-Regel gibt es bewusst **nicht** — am realen Korpus erzeugte sie nur Fehlalarme.
3. **LLM-Analyse** — 8 Validierungsfelder: Titel, Korrespondent, Dokumenttyp, Tags, Speicherpfad, Datum, Sprache, Archivstatus
4. **Fix-Modi**: `review` (manuelle Freigabe im Admin UI), `auto_threshold` (ab Konfidenz ≥ Schwellwert), `auto_all`

**Metadaten-Autocreate beim Anwenden.** Beim Anwenden eines Fixes werden Korrespondent / Dokumenttyp / Tags durch die geteilten resolve-**oder-CREATE**-Helfer der Folder-Ingest-Leg geleitet: ein passender (fuzzy) Taxonomie-Eintrag wird zugewiesen, ein genuin neuer **angelegt** — so bleibt das Audit nicht auf einem frischen/leeren Paperless stecken (der Fuzzy-Guardrail verhindert Beinahe-Duplikate; `None` bei Beinahe-Treffer → Feld bleibt unbesetzt, konsistent für alle drei Felder). Gated über `paperless_autocreate_document_type` / `paperless_autocreate_tags` (Default an). Die volle Taxonomie wird pro Batch **einmal** geladen (nicht 3× pro Dokument — die Paperless-MCP ist ~60/min rate-limitiert).

### Re-OCR (lokaler Stack mit Paperless-Fallback)

Die „Re-OCR"-Aktion läuft **nicht** mehr blind über Paperless' eigene OCR (die mit denselben Einstellungen scheitern würde). Stattdessen pro Dokument: Original-Bytes per MCP `download_document` laden (`truncate=False` — sonst wird das Base64 am LLM-Response-Limit abgeschnitten), lokal mit erzwungener Ganzseiten-OCR (Renfields Docling/EasyOCR-Stack inkl. Garbled-Layer-Recovery) neu erkennen, das Ergebnis bewerten und **nur bei striktem Qualitätsgewinn** den sauberen Text via `update_document(content=…)` zurück nach Paperless schreiben. Schlägt die lokale OCR fehl oder ist sie nicht besser, greift der Fallback auf Paperless' natives `reprocess`. Hinweis: Es wird nur der durchsuchbare Content aktualisiert, das archivierte PDF wird nicht neu erzeugt.

**VLM-Re-OCR-Fallback (`ocr_vlm_fallback_enabled`, dark/opt-in).** Bei rotierten/schlechten Scans produziert *jede* Zeichen-OCR (Tesseract wie EasyOCR) Müll — dieselben schlechten Pixel. `DocumentProcessor._vlm_ocr_fallback` rendert dann die Seite(n) (pypdfium2 → PNG) und lässt das **Vision-Modell** (`OLLAMA_VISION_MODEL`, z.B. `qwen3-vl`) den Text transkribieren — robust gegen Rotation/Rauschen. **Trigger + Akzeptanz per zwei Signalen**, weil OCR-Garble in zwei Stilen kommt: (1) **Interpunktions-Garble** (`Bez:-ihl`), den der billige `score_ocr_quality` fängt (≤ `ocr_vlm_fallback_score_threshold`), und (2) **aussprechbare Pseudo-Wörter** (`ZOGEOLONIGGY`), die Zeichenstatistik **nicht** von echten Wörtern trennen kann — das braucht Sprachverständnis, also fängt ein schneller **LM-Gibberish-Check** (`is_ocr_gibberish`, Intent-Modell, `ocr_vlm_gibberish_gate_enabled`) diesen Stil. Der LM-Check ist zugleich der Akzeptanztest: der VLM-Text wird genutzt, wenn das OCR Gibberish war und der VLM-Text lesbar ist (ihre groben 1-5-Scores können bei Stil 2 beide auf 5 liegen). **Live validiert:** Intent-Modell klassifiziert Tesseract-Müll → GIBBERISH, sauberen Beleg → READABLE; VLM transkribiert den Beleg sauber. **Bewusst Fallback, nicht primär:** das VLM ist ~2× langsamer und GPU-gebunden, verliert Docling-**Struktur** (Tabellen/positionierte Tokens fürs Schicht-A), und kann **halluzinieren** (erfundene Beträge/Nummern — in einem Dokumentenarchiv gefährlicher als ein treues Garble). Tesseract bleibt für die saubere Mehrheit schneller, treuer, strukturiert. Der Fallback sitzt in der **geteilten** OCR-Schicht (`extract_text_only` UND `process_document`), also profitieren **Audit-Re-OCR, Ingest UND KB-Reindex** — eine OCR-Reparatur im Audit erreicht so auch die KB (statt vom Tesseract-Reindex neu ver-garbled zu werden). **Seitenweise und ganz oder gar nicht:** das VLM liest jede Seite einzeln (eine Seite zur Zeit im Speicher), die Ersatz-Chunks tragen `page_number` wie Doclings (Zitate „Seite N" bleiben erhalten; eine leere Rückseite ergibt keinen Chunk, die Nummerierung folgt dem PDF). Weil die VLM-Abschrift **alle** Chunks ersetzt, muss sie alle Seiten abdecken: ein Dokument über `ocr_vlm_fallback_max_pages` (Vorgabe 50, eine reine Kostengrenze) wird **gar nicht** neu gelesen (WARNING mit Seitenzahl und Grenze), und ein gescheiterter Vision-Aufruf auf einer Seite verwirft die ganze Abschrift — in beiden Fällen bleibt der vollständige OCR-Text. Bis 2026-10-31 las das VLM nur die ersten 5 Seiten und ersetzte damit das ganze Dokument; Seite 6 ff. fiel still aus der KB. Best-effort (jeder Fehler → OCR-Text bleibt). **Temperatur 0 (2026-11-23):** der Aufruf (`OllamaService.extract_text_from_image`) setzt `temperature: 0`; vorher galt der Server-Default (5090-Unit `--temp 0.6`), und dieselbe Seite kam im Test an echten Paperless-Scans einmal fast wörtlich, einmal unbrauchbar zurück.

**Re-OCR → KB-Propagation (`paperless_audit_reindex_on_reocr`, Default an).** Das Audit schreibt den bereinigten Text nur ins **Paperless-Archiv** — renfields Retrieval läuft aber über die eigenen `document_chunks` (beim Ingest gebaut). Ohne Propagation behielte die KB also das alte, verrauschte OCR. Nach einem erfolgreichen Re-OCR (`improved`) stößt das Audit daher einen renfield-**Reindex** für dasselbe Dokument an (`paperless_document_id → documents.id`, `force_ocr=True`, gleicher `user_reindex`-Worker-Pfad wie `POST /api/knowledge/documents/{id}/reindex`), sodass Chunks/Schicht-A-Fakten/KG den OCR-Gewinn übernehmen (scheitert dabei der LLM-Schritt der Faktenextraktion, werden nur die deterministischen Identifikatoren wie IBAN/Steuernummer aus dem neuen Text erneuert; Modell-Fakten, Titel und Dokumentdatum bleiben; findet der neue Text gar keine Identifikatoren, bleiben auch die alten). Best-effort (bricht das Re-OCR nie), mit In-flight-Dedup; **übersprungen für Paperless-only-Dokumente** (kein renfield-Gegenstück). **Nur Re-OCR propagiert** — reine Metadaten-Fixes (Korrespondent/Typ/Tags) berühren die KB nicht, da renfields Retrieval sie weder speichert noch nutzt.

**Re-OCR → Metadaten-Neuableitung (`paperless_audit_rederive_metadata_after_reocr`, Default an).** Die Paperless-Metadaten (Titel/Korrespondent/Typ/Tags/Datum) werden beim Ur-Ingest aus dem OCR-Text abgeleitet — war der garbled, sind sie falsch (z.B. ein Parkbeleg als „Krankenhausabrechnung/Klinikum"). Ein bloßes Re-OCR reparierte den Text, ließ aber die Metadaten (und die alten Audit-Vorschläge) aus dem Müll. Nach einem erfolgreichen Re-OCR (`improved`) leitet das Audit die Metadaten daher aus dem **jetzt guten Text neu ab** (`_analyze_document` auf den frischen Content) und **wendet sie im selben Schritt an** (`_apply_fix` mit resolve-or-create für fehlende Taxonomie) — der Nutzer muss keinen separaten Audit-Lauf starten. Best-effort (bricht das Re-OCR nie); auto-apply (Metadaten sind leicht korrigierbar, und der Vorzustand war falsch). Für **neue** Dokumente ist das gar nicht nötig — der VLM-Fallback beim Ingest liefert schon guten Text → korrekte Metadaten von Anfang an; die Neuableitung schließt nur die Lücke bestehender Docs.

### Täglicher Lauf (geplante Aufgabe `paperless_audit`)

Der tägliche Lauf ist eine eingebaute Aufgabe der Aufgaben-Engine („Paperless-Audit (neue Dokumente)", `services/scheduled_tasks/builtins.py`), angelegt mit Cron `0 2 * * *` (02:00 Ortszeit) und danach unter Admin → Geplante Aufgaben änderbar. Sie prüft nur noch nicht auditierte Dokumente (`mode=new_only`) mit dem eingestellten `PAPERLESS_AUDIT_FIX_MODE`, überspringt, solange ein Audit läuft (manuell oder geplant), und tut nichts, wenn `PAPERLESS_AUDIT_ENABLED` aus ist oder die Paperless-MCP fehlt — der Dienst prüft das Flag bei jedem Lauf selbst. Der Lauf startet im Hintergrund wie ein manueller Start (ein erster Durchgang über einen großen Rückstand dauert Stunden und soll keinen der wenigen Engine-Plätze belegen); Fortschritt und Abbruch gehen über die Audit-Seite. Nicht beim Start ausgelöst. Bis 2026-12 gab es diesen Lauf trotz `PAPERLESS_AUDIT_SCHEDULE` nicht: die Variable las niemand.

### Admin UI (`/admin/paperless-audit`)

Tabs: Audit Control (Start/Status), Review Queue (Sortierung, Suche, Freigabe), OCR Issues (Re-OCR-Angebot), **Niedrige OCR-Qualität** (siehe unten), Vollständigkeit, Duplikate, Ansprechpartner, Statistics.

### Editierbare Review-Queue (selektive + manuelle Freigabe)

Die Review-Queue ist nicht mehr „alles-oder-nichts": jeder vorgeschlagene Wert wird **im Jira-Stil inline bearbeitet** (Klartext → Klick macht das Feld zum Editor; Enter/Verlassen speichert, Esc verwirft), und pro geändertem Feld gibt es eine **Übernehmen-Checkbox** — so lässt sich pro Dokument auswählen, *welche* der vorgeschlagenen Änderungen angewendet werden, und ein Vorschlag vor der Freigabe von Hand korrigieren.

**Lookup-Felder + Kalender:** Ansprechpartner, Typ und Ablage sind **Lookup-Felder**, vorgefüllt mit den vorhandenen Paperless-Werten (über den Endpunkt `GET /api/admin/paperless-audit/taxonomy`) — eine **Combobox** (Headless UI, `components/paperless/reviewControls.tsx`) filtert die Bestandswerte und bietet, wo erstellbar, eine „«X» anlegen"-Zeile (Ansprechpartner immer, Typ/Tags per `paperless_autocreate_*`-Flag; Ablage nur aus Bestand, da Storage-Paths nicht auto-angelegt werden). Tags nutzen dieselbe Combobox im Chip-Editor; das **Datum** öffnet ein **Kalender-Popover** (`react-day-picker`, Monatsraster, Intl-Locale, Tastatur-Navigation, „Zurücksetzen"). Benutzerdefinierte Felder: Key/Value-Editor in einer pro-Zeile ausklappbaren Lade. Die Overlays rendern per **Portal** an `<body>` (Headless UI floating-ui bzw. eigenes fix-positioniertes Popover) — so entkommen sie dem `overflow-x-auto`-Clipping der Tabelle. Standard-Komponenten statt handgebaut (bewusste Wartungs-/a11y-Entscheidung).

Das Review-Overlay wird **persistiert** — zwei additive JSON-Spalten auf `paperless_audit_results` (Migration `pc20260726_audit_review`): `user_overrides` (`{Feld: editierter Wert}`, getrennt von `suggested_*`, damit der LLM-Vorschlag als Provenance erhalten bleibt) und `field_selection` (anzuwendende Felder; beide `NULL` = Legacy „alle vorgeschlagenen Änderungen", byte-identisch). Neuer Endpunkt `PATCH /api/admin/paperless-audit/results/{id}` (ADMIN, validiert Feldnamen/Typen → 400/404); `POST /apply` bleibt unverändert und liest das persistierte Overlay von der Zeile. In `_apply_fix` ist der effektive Wert pro Feld = Override ?? Vorschlag, angewendet nur wenn ausgewählt **und** ≠ aktuell (ein manueller Override gilt immer, ein Feld auf den aktuellen Wert editiert ist ein No-op). Die Frontend-Freigabe (einzeln + Sammel) flusht ausstehende Feld-Speicherungen, bevor angewendet wird.

### Niedrige OCR-Qualität (Triage statt SQL)

Eigener Tab, der Dokumente sichtbar macht, deren **Ingest** an der Qualität gescheitert ist — damit der Operator sie in der UI statt per SQL bearbeitet. Ein Dokument gilt als „niedrige OCR-Qualität", wenn **eines** zutrifft:

1. Die renfield-interne `documents`-Zeile hat `status='failed'` mit `error_message LIKE 'ocr_quality%'` (die Ingest-Pipeline hat es an der Qualitätsschwelle abgewiesen), **oder**
2. der **letzte** `document_processing_history`-Eintrag hat ≥ 30 % der Chunks an der Qualitätsschwelle verworfen (`chunks_dropped_low_quality / (produced + dropped) ≥ 0.30`).

Die Liste geht vom renfield-internen `Document` aus, nicht vom Paperless-Audit (#1834): `GET /api/admin/paperless-audit/low-quality-documents` (ADMIN-gated, wie alle Audit-Routen), Schlüssel `documents.id`. So erscheinen auch Dokumente, die Paperless nie bekommen hat — an Signal 1 abgewiesene, Uploads, Chat-Dokumente. Mehrere KB-Zeilen, die als dasselbe Paperless-Dokument abgelegt sind, sind EINE Zeile (die kleinste `documents.id`), wie vorher die eine Audit-Zeile. Eine Zeile mit Audit-Datensatz zeigt dessen Titel und ist wie bisher sichtbar; jede andere Zeile nennt ein Renfield-Dokument und geht unter Auth durch `documents_circles_filter` für den Fragenden (ein privates Upload einer anderen Person sieht auch der Admin hier nicht). Keine Inhalte in der Antwort: Ids, Anzeigetitel, Chunk-Zahlen, Ignorier-Flag, Links. Der Titel verlinkt eine abgelegte Zeile nach Paperless (`paperless_url`, serverseitig gebaut, nur mit `paperless_visible_to`), eine nicht abgelegte auf die Renfield-Dokumentansicht (`/knowledge?doc={id}`). Jede Zeile zeigt ein Badge (`X % verworfen` bzw. `OCR fehlgeschlagen`) und die Aktionen **Erneut OCR** (derselbe lokale Re-OCR-Pfad wie der OCR-Tab; nur bei einer Zeile mit Audit-Datensatz, er läuft über Paperless) und **Ignorieren** — letzteres setzt `documents.quality_ignored` (Migration `pc20260618_doc_quality_ignored`), wodurch das Dokument vom periodischen Cleanup-Lauf (`bin/purge_low_quality_chunks.py`) übersprungen und im Tab gedimmt als „ignoriert" markiert wird; **Wieder berücksichtigen** hebt das auf. `POST /api/admin/paperless-audit/quality-ignore` nimmt `result_ids` (Audit-Zeilen) oder `document_ids` (alle anderen; Geschwister mit derselben Paperless-Id kippen mit). Das Badge erscheint zusätzlich inline im OCR-Tab; der `low_quality_only`-Filter der Audit-Ergebnisliste bleibt für API-Aufrufer erhalten.

### Duplikate selbst finden und löschen (`internal.paperless_dedupe`)

Renfield räumt doppelte Paperless-Dokumente selbst auf — per Chat, nicht per API-Skript („finde und lösche die Duplikate in Paperless", „räum die doppelten Dokumente auf", „gibt es Dubletten?"). Das Agent-Tool `internal.paperless_dedupe` (`services/paperless_dedupe_tool.py`, `documents`-Rolle):

**Dublette = dasselbe Dokument, mehrfach abgelegt.** Es gilt als dasselbe, wenn die **Datei-Checksum identisch** ist (byte-identisches Original — das exakte Primärsignal, PASS 1; fängt Re-Ingest-Loop-Kopien auch bei driftenden Metadaten) ODER **alle Metadaten identisch** sind (Korrespondent · Dokumenttyp · Erstelldatum · Titel · **Seitenzahl**) ODER der OCR-Text byte-identisch ist (PASS 2, für **erneut eingescannte Kopien**: gleiche Metadaten, abweichender OCR — der Fall, den ein reiner Byte-Vergleich nie fand, z. B. ein dreimal abgelegter Leasingvertrag). Ablauf:

1. **Ganzes Archiv INDEX-UNABHÄNGIG aufzählen** (`mcp.paperless.list_all_documents`, `renfield-mcp-paperless` ≥1.11.0): DB-geordnet nach `id`, voll paginiert, mit `checksum`. Ein veralteter/partieller Paperless-Suchindex kann so **keine** Kopien mehr verstecken, und eine Duplikat-Gruppe mit >500 Kopien am **selben Erstelldatum** ist jetzt erreichbar (der alte `created_before`-Tagesfenster-Sweep blieb genau daran hängen — er ist nur noch Fallback, wenn die Antwort den `total_count`-Contract-Marker nicht trägt, z. B. eine ältere MCP; ein Guard akzeptiert einen solchen Teil-Sweep nie als „vollständig" → meldet nie fälschlich „sauber").
2. **Identität aus der Aufzählung**: `checksum` (PASS 1) + `(Korrespondent, Dokumenttyp, Datum, Titel, Seitenzahl)` (PASS 2) stehen **ohne** einen Aufruf pro Dokument fest (kein `get_document`; nur der byte-identische OCR-Fallback holt den Volltext).
3. **Fail-safe bei schwachen Metadaten**: Metadaten-Löschung setzt einen **nicht-leeren Titel UND eine vorhandene Seitenzahl** voraus. Fehlt eines (leerer Titel oder — z. B. bei älterer MCP — keine `page_count`), fällt die Kandidatengruppe auf den **byte-identischen** Vergleich zurück — ein unvollständiges Metadatum ist nicht „identisch“, ein distinktes Dokument wird nie auf schwachem Signal gelöscht.
4. **Modus** `paperless_dedupe_metadata_match_enabled` (Default an). Aus = Legacy: nur **byte-identischer** OCR-Text (voller Textvergleich je Kandidatengruppe via `get_document`, `truncate=False`); ohne OCR-Text nicht beweisbar → nie gelöscht.
5. **Rate-Limit-schonendes Löschen in Portionen**: die Paperless-MCP ist auf 60/min gedrosselt, daher löscht jeder Aufruf höchstens `paperless_dedupe_delete_batch` (Default 50) Kopien — jede mit **Retry/Backoff**, falls das Rate-Limit greift — und meldet, wie viele **noch verbleiben**; bei Rest einfach erneut aufrufen. Das älteste Dokument je Gruppe bleibt, jede weitere Kopie geht über `mcp.paperless.delete_document` in den **wiederherstellbaren Papierkorb**. Das Tool behauptet **nie**, das Archiv sei sauber, solange noch Kopien übrig sind (Fix des 2026-07-27-Bugs: ein ungedrosseltes Massenlöschen wurde zu ~226 von 317 vom Rate-Limit abgewiesen, während der Agent „316 gelöscht, sauber“ meldete).

`dry_run=true` meldet den vollständigen Duplikat-Umfang, ohne zu löschen. **Fail-closed**: bei aktiver Auth erfordert das Löschen einen authentifizierten **ADMIN**; ein unidentifizierter Turn (`user_permissions=None` — Geräte-/Satelliten-Token oder unerkannte Sprachstimme) wird abgelehnt (Bulk-Archiv-Löschung hat größere Tragweite als die reversiblen Wartungs-Tools). Auth aus (Einzel-Haushalt) überspringt den Gate. Ergänzt den admin-seitigen **Duplikate**-Tab (nur Anzeige) um die aktive Bereinigung.

### Konfiguration

```env
PAPERLESS_AUDIT_ENABLED=false
PAPERLESS_AUDIT_MODEL=                     # leer = Default-Modell
PAPERLESS_AUDIT_FIX_MODE=review            # review | auto_threshold | auto_all
PAPERLESS_AUDIT_CONFIDENCE_THRESHOLD=0.9
PAPERLESS_AUDIT_OCR_THRESHOLD=2            # OCR-Score ≤ 2 → Re-OCR anbieten
PAPERLESS_AUDIT_BATCH_DELAY=2.0            # Pause zwischen Dokumenten (Sekunden)
PAPERLESS_AUDIT_LIST_TIMEOUT_S=180         # Zeitlimit für die Aufzählung des ganzen Archivs
```

Den Zeitplan trägt keine Variable mehr: das frühere `PAPERLESS_AUDIT_SCHEDULE` wurde nie gelesen und ist entfernt (siehe „Täglicher Lauf").

## Knowledge Graph — Qualitäts-Features

Ergänzend zur Basis-Extraktion (siehe Hook System):

### Entity-Validierung

Post-Extraction-Filter `_is_valid_entity()` entfernt OCR-Artefakte, URLs, E-Mails, IDs, Datumsangaben, Telefonnummern, IBANs, generische Rollen und Zeichen mit Leerzeichen. Kompilierte Regex-Patterns für Performance.

### Kontaktdaten an Personen und Firmen (#1240, `CONTACT_POINTS_ENABLED`, dunkel)

Telefon-, Mobil- und Faxnummern hängen als **Eigenschaft** an einer Person oder Firma, nicht als eigener Knoten (eine
Firmenzentrale als Knoten würde fremde Personen im Graphen zu Nachbarn machen). Stufe 1: im Wissen-Drawer von Hand
pflegen, im Chat erfragen („Wie ist die Handynummer von Hans?“, `internal.find_contact`) und rückwärts suchen („wem
gehört diese Nummer?“). Jede Nummer wird ins Format E.164 gebracht; was keine gültige Nummer ist, wird nicht
gespeichert. Sichtbarkeit: nie offener als die Entität und nie offener als ihre Quelle; Zusammenführen nimmt die
Nummern mit, Löschen der Entität löscht sie.

Stufe 4 (`CONTACT_POINTS_FROM_DOCUMENTS_ENABLED`): neue Dokumente liefern die Nummern ihres Ausstellers aus dem
Briefkopf bzw. der Fußzeile, deterministisch und nur bei genau einer passenden Person/Firma. Den Bestand durchsucht
man im Chat mit „Durchsuche meine Dokumente nach Telefonnummern“ (`internal.scan_document_contacts`, braucht
`kg.manage`; Antwort nur als Zahlen) — sinnvoll nach dem Zusammenführen doppelter Einträge. Adressbuch-Import und
Chat als Quellen folgen (`docs/design/kg-contact-points.md`).

### Gültigkeit von Relationen (#875 Stufe 1, `KG_VALIDITY_FILTER_ENABLED`, dunkel)

Relationen tragen `valid_from` und `valid_to`. Mit dem Schalter blenden alle Lesestellen eine Relation aus, deren
Gültigkeit abgelaufen ist. In Stufe 1 setzt noch nichts ein Ende; die Spalten und der gemeinsame Filter sind die
Grundlage dafür, dass „wohnte in“ und „wohnt in“ später nebeneinander stehen können. Entwurf:
[`design/kg-bitemporal-edges.md`](design/kg-bitemporal-edges.md).

### Duplikat-Erkennung

String-Similarity (difflib SequenceMatcher) statt Embedding-Similarity für zuverlässigere Ergebnisse. Name-Normalisierung entfernt Titel (Herr/Frau/Dr.) und Org-Suffixe (GmbH/AG). Default-Threshold: 0.82.

### Abgleicher, Graph-Expansion, Konflations-Monitor (alle opt-in/dark)

- **Abgleicher** (`KG_RECONCILER_ENABLED`): periodischer Lauf je Nutzer; sichere Dubletten derselben Stufe werden verschmolzen, Grenzfälle und stufenübergreifende Paare landen als Merge-Vorschlag in der Prüfschlange (`/brain/review`). Personen werden nur bei verwandten Namen abgeglichen. Regeln: `.claude/rules/kg-memory.md`.
- **Beschreibungsvorschläge** (`KG_DESCRIPTION_PROPOSALS_ENABLED`, #1753): Nennt eine private Quelle (Chat-Zug, privates Dokument) eine Beschreibung oder weitere Typen für eine Entität, die weiter geteilt ist als die Quelle, wird die Angabe nicht verworfen, sondern dem Eigentümer der Quelle auf `/brain/review` als Vorschlag gezeigt — unter den Merge-Vorschlägen, je Karte mit Reichweite der Entität, bearbeitbarem Text, abwählbaren Typen und Herkunft. Freigeben schreibt die Beschreibung an die Entität (danach sehen sie alle, die die Entität sehen), Ablehnen verwirft sie dauerhaft für diese Entität. Auf eine Entität, die nicht die eigene ist, lässt sich der Text nur unverändert freigeben; ein bearbeiteter Text braucht dort die Berechtigung `kg.manage`. Niemand sonst sieht einen Vorschlag; es gibt keine Zählung und keine Benachrichtigung. Offene Vorschläge verfallen nach 90 Tagen (Aufgabe „Beschreibungsvorschläge aufräumen“). Entwurf: [`design/kg-description-proposals.md`](design/kg-description-proposals.md).
- **Graph-Expansion** (`GRAPH_EXPANSION_ENABLED`): nach der RRF-Fusion werden von den besten KG-Treffern aus 1-`GRAPH_EXPANSION_MAX_HOPS` (Vorgabe 2) Hops Nachbarn angehängt, kreis-gefiltert je Hop (`services/graph_expansion.py`).
- **Konflations-Monitor** (`KG_CONFLATION_MONITOR_ENABLED`): nur lesend; meldet verschieden benannte Nicht-Personen-Paare gleichen Typs und gleicher Stufe, deren Embeddings ≥ `KG_CONFLATION_MONITOR_THRESHOLD` (0.85) liegen (WARNING + Metrik `renfield_kg_conflation_candidates`).
- **Memory→KG-Brücke** (`MEMORY_KG_BRIDGE_ENABLED`): bindet Erinnerungen an die Entität, über die sie sprechen; im Text genannte Entitäten ziehen ihre verknüpften Erinnerungen ins Retrieval (über denselben `circle_sql`-Filter). `GET /api/memory/by-subject/{entity_id}`.

### Bulk Cleanup API

- `POST /api/knowledge-graph/cleanup/invalid` — Scan + Soft-Delete invalider Entities (`dry_run=true` default)
- `GET /api/knowledge-graph/cleanup/duplicates` — Duplikat-Cluster per String-Similarity finden (`kg.manage`: der Scan liest die Entitäten ALLER Nutzer auf jeder Stufe). Cluster entstehen nur innerhalb von Typ, Eigentümer und Stufe (#1499): pro Eigentümer wie im Abgleicher, zusätzlich pro Stufe (der Abgleicher schickt ein Paar über Stufen hinweg in die Prüfschlange). Entitäten ohne Eigentümer bilden eine Gruppe unter sich; Notizen und Merge-Grabsteine bleiben draußen.
- `POST /api/knowledge-graph/cleanup/merge-duplicates` — Auto-Merge (Threshold 0.93+ empfohlen für sicheres Auto-Merge). Namen, die sich nur in einer Zahl unterscheiden („Product A - 1.2.4“ / „… 1.2.3“, #1329), bilden nie eine Cluster-Kante; ein Cluster, der ein solches Paar über eine dritte Schreibweise trotzdem enthält, trägt `identifier_conflict` und wird nicht verschmolzen (`clusters_refused`). Ein Paar, das `merge_entities` überspringt oder bei dem es scheitert, zählt nicht als verschmolzen, sondern steht in `entities_skipped` / `skipped` (#1499).

### 3D-Wissensgraph (Visualisierung)

Der `/knowledge-graph` Graph-Tab rendert eine 3D-Szene (`GraphView.tsx`) über native Backend-Endpunkte:

- `GET /api/wissensbasis/graph` — Korpus-Ansicht: Connected-Component-Cluster mit Hub-Entities; jeder Hub trägt `circle_tier`, jedes Cluster seine echten Hub↔Hub-Relationen (`hub_edges`)
- `GET /api/wissensbasis/focus?entity_id=` — Nachbarschaft einer Entity (hop1 + hop2, inkl. `circle_tier` + echter `edges`-Liste)
- `GET /api/wissensbasis/search?q=` — Namens-Suche für das Such-Overlay

Alle drei sind `KG_VIEW`-gated und circle-gefiltert (`services/kg_graph_service.py`): eine Kante erscheint nur, wenn beide Endpunkte für den Anfragenden sichtbar sind. Die Reva-eigenen Endpunkte (`/trace`, `/me/mix`) sind in der Standalone-Renfield-Variante absichtlich nicht implementiert.

**Szene (volumetrisch, seit 2026-07):** Cluster-Zentren, Hubs und beide Focus-Schalen werden per Fibonacci-Verteilung über Kugeln platziert (deterministisch, stabil über Reloads) — die frühere Darstellung kollabierte auf eine flache XZ-„Ekliptik". Knotenfarbe = Circle-Tier (DESIGN.md-Tier-Token, Tier zusätzlich als Text im Label — Farbe nie alleiniges Signal), Knotengröße = Mention-/Importance-Anteil, Cluster-Hüllen alternieren nur Markenfarben (Crimson/Türkis/Cream). Focus-Modus zeichnet die echten Relationskanten des Backends; Hover hebt die inzidenten Kanten in Akzent-Türkis hervor. Kamera framet die Bounding-Sphere; langsamer Auto-Orbit liefert die Tiefen-Parallaxe, stoppt bei der ersten Interaktion und entfällt unter `prefers-reduced-motion`. Ferne Sekundär-Labels werden distanz-gecullt.

## Kiosk (Wand-Display)

Radiale Live-Konstellation des laufenden Systems auf dem Wandtablet/-display — Kern (aktive Agenten-Rolle + Sprachzustand), Ring der Agenten-Rollen, Ring der MCP-Tools (gesund/eingeschränkt/ausgefallen), Ring der Räume/Satelliten (online + Belegung), Föderations-Peers als äußerer Bogen, plus der **Aktives-Subsystem-Puls** (welcher Renfield-Teil diesen Turn genutzt wurde). Rein lesend, inhaltsfrei, `kiosk.view`-gated (Rolle „Kiosk“: `kiosk.view` + `rooms.read`, gedacht für ein Gerätekonto; Admins kommen ebenfalls durch).

> **Hinweis (2026-07):** Das frühere Admin-Board `/admin/command-center` wurde **stillgelegt** — der Kiosk ist die verbleibende Oberfläche. Historie + „warum kein Polling" siehe `docs/design/command-center.md` (SUPERSEDED-Banner).

### Fullscreen-Kiosk (`/kiosk`)

Kinoreife Vollbild-Variante fürs Wandtablet/-display (`kiosk.view`-gated, außerhalb des App-Layouts). Bricht DESIGN.md **bewusst** (Glow/Bloom, JARVIS-Ästhetik) — diese Optik lebt NUR im Kiosk, nie auf dem zurückhaltenden Admin-Board.

- **Datenpfad = Event-Push, kein Polling:** das Live-Modell (Satelliten-Roster + Zustand, Präsenz, Tool-Health, Wetter, Now-Playing, aktives Subsystem) kommt über den `kiosk.view`-gated `/ws/kiosk`-Hub — EIN `snapshot` beim Connect, danach inhaltsfreie Deltas (`satellite_state`, `satellite_online`/`satellite_offline`, `presence_changed`, `now_playing_changed`, `tool_health_changed`, `internal_health_changed`, `weather_updated`, `turn_activity`). Ersetzt die frühere react-query-Poll-Kette; kein Browser-Timer trifft mehr unsere eigene REST-API. **Liveness ist backend-autoritativ:** ein Satellit im Roster IST online (das Backend entfernt einen abgestürzten per `satellite_offline` bei Heartbeat-Timeout) — keine Wanduhr-Verfallslogik auf eingefrorenen Snapshot-Werten; ein Reconnect re-verankert alles aus einem frischen Snapshot. (Föderations-Peers behalten einen Wanduhr-Frische-Backstop, solange es noch kein `peer_status_changed`-Delta gibt.)
- **Aktives Subsystem:** wenn ein Turn ein Tool nutzt, leuchtet der zugehörige MCP-/Renfield-Knoten auf (inhaltsfrei: `{subsystem_id, at}` aus `agent_tool_results`, nie Äußerung/Entität/Nutzer). `mcp.<server>.*` → der Server-Knoten; `internal.*`-Tools mappen über eine Allowlist auf ein Subsystem (Wissen / Präsenz / Home Assistant / Wetter / Medien). Für die drei rein-internen Subsysteme ohne MCP-Server (Wissen / Präsenz / Medien) rendert der Kiosk **synthetische, gesundheits­lose Puls-Pseudoknoten** (aus der Tool-Health-Telemetrie ausgenommen).
- **Knoten-Health = Konnektivität UND Funktionalität:** ein Tool-/MCP-Knoten im Werkzeug-Ring ist `healthy` (verbunden + funktionsfähig), `degraded` (erreichbar, aber beeinträchtigt) oder `down` (getrennt). **Degraded** greift, wenn ein Server zwar verbunden ist, aber (a) ein an ihn gebundenes Startup-Plugin nicht geladen werden konnte (`PLUGIN_MCP_BINDINGS`, s. `docs/ENVIRONMENT_VARIABLES.md`) — der Auslöser war ein still fehlgeschlagener Adapter, während der MCP-Transport grün blieb — oder (b) er keine Tools exponiert (Föderations-Peers ausgenommen), sowie (c) die bestehende niedrige Tool-Call-Erfolgsrate. Das Backend synthetisiert `health` in `get_status()` (geteilt mit dem `tool_health_changed`-Delta, das `health` + einen stabilen `impaired_code` mitträgt); der Kiosk **lokalisiert** den Code (`kiosk.impaired.*`, nie ein roher Backend-String) als `<title>`-Tooltip. So kann ein grün-erreichbarer, aber funktional toter Knoten nicht mehr als gesund durchgehen.
- **Interne Subsysteme (Wissen/Präsenz/Medien) mit echtem Status:** die drei internen Pseudo-Knoten (kein eigener MCP-Server) tragen jetzt ebenfalls ein echtes Health-Urteil aus Live-Zustand (`compute_internal_subsystem_health()` → Snapshot + `internal_health_changed`-Delta), statt dauerhaft grau zu sein: **Präsenz** `degraded`, wenn ein eingeschriebener Satellit verbunden, aber nicht authentifiziert ist (kein IRK-Push → stille Präsenz-Blindheit) oder kein Satellit online ist; **Wissen** `degraded` bei totem Ingest-Worker oder hohem Live-Backlog (XPENDING, nicht die monoton wachsende Stream-Länge); **Medien**/**Präsenz** `off` (gedämpft, NICHT rot) wenn per Konfiguration deaktiviert — `off` ist ein eigener Zustand, unterscheidbar von `down` (roter Ausfall) und `unknown` (noch kein Urteil).
- **Föderations-Peers — EIN Knoten je gekoppelter Instanz, auf dem äußeren Bogen:** beschriftet mit dem Namen der Instanz und darunter der Person, die gekoppelt hat (`FEDERATION_INSTANCE_NAME` der Gegenseite; ohne verifizierten Instanznamen die Person allein — nie der Host der Gegenstelle; lange Namen werden auf 22 Zeichen gekürzt). Zwei hiesige Konten, die mit derselben Instanz gekoppelt sind, ergeben EINEN Knoten. Der `peer_<id>`-Server der Instanz steht NICHT mehr zusätzlich im Werkzeug-Ring und zählt nicht unter „Werkzeuge n/n gesund“; fragt ein Turn die Instanz, pulsiert der Bogen-Knoten. Mit `FEDERATION_REACHABILITY_ENABLED` zeigt der Ring das Ergebnis eines signierten Rundlaufs dreiwertig (durchgezogen = erreichbar, gestrichelt = nicht erreichbar, gepunktet-gedämpft = unbekannt), ein gefüllter Kern heißt „kürzlich aktiv“, Zustand und Grund stehen lokalisiert im Tooltip, die drei Zustände in der Legende. Das Alter eines Messwerts bemisst sich an der Uhr des Servers, nicht an der des Displays; ein zu alter Messwert zeigt „unbekannt — geprüft, aber das Ergebnis ist alt“. Ohne das Flag gilt die bisherige Regel („hat uns in den letzten fünf Minuten gefragt“).
- **Kern:** durchscheinender Licht-Globus (Meridian-Filamente, heller Rand, kein Status-Text) statt massiver Scheibe.
- **Status = physische Satelliten-LEDs** (`hardware/led.py`): idle=blau, listening=grün, processing=gelb, speaking=cyan, error=rot, offline=dunkel-gestrichelt — angewandt auf Kern, Raum-Punkte (pro Raum der signifikanteste Live-Zustand seiner Online-Satelliten) und Legende. **Das gesamte Ambiente-Feld** (Halo/Nebel/Basis-Verlauf/Sweep) folgt der Kernfarbe, damit der Hintergrund den Zustand mitträgt (blau im Ruhezustand, grün beim Zuhören …).
- **Ambiente-Kacheln** (blenden sich bei Nichtverfügbarkeit aus; Daten kommen jetzt über den `/ws/kiosk`-Push, nicht mehr per Poll): **Wetter** (Wetter-MCP für `KIOSK_WEATHER_LOCATION`, ~10-min-Cache, ins Snapshot/`weather_updated`-Delta eingespeist) und **Now-Playing** (aus `MediaFollowService.active_sessions()`, ein Eintrag pro Raum, inhaltsminimal — keine Nutzer-IDs, `now_playing_changed`-Delta).
- **Orientierungs-agnostisch:** `preserveAspectRatio="meet"` (Konstellation nie beschnitten) + Basis-Verlauf als CSS-Gradient am Wrapper — Landscape-Wand-TVs UND Portrait-Raumtablets rendern korrekt. `prefers-reduced-motion` respektiert; inhaltsfrei by design.
- **Uhr-Kachel** (unten links, #263): Wandzeit und Datum ausschließlich aus der Geräteuhr — kein Netzwerk, kein Socket, keine Nutzlast. Formatiert über `Intl` in der aktiven Oberflächensprache, als `<time>` mit maschinenlesbarem `dateTime`, ohne Live-Region. Ein einziger Timer zielt auf die nächste Minutengrenze und richtet sich nach jedem Auslösen neu an der Geräteuhr aus (kein Drift; Nachführen nach verborgenem Tab oder Geräteschlaf über `visibilitychange`). Keine Sekunden, kein blinkender Trenner, keine Übergänge — damit ohne Sonderfall `prefers-reduced-motion`-gerecht. Die Uhr nimmt bewusst **nicht** an der Veraltet-Anzeige teil: sie behauptet nur die Zeit; veraltete Daten meldet weiterhin das Banner samt rotem Kern.
- Öffnbar über den Navigationseintrag „Kiosk" (`kiosk.view`).

## Admin Maintenance Page

Zentrale Wartungsseite unter `/admin/maintenance` mit Re-Embedding, Keyword-Refresh, MCP-Status und weiteren Admin-Operationen.

## Zugriffskontrolle (RPBAC)

Rollen- und Rechtesystem hinter einem einzigen Schalter (`AUTH_ENABLED`, gilt für REST und WebSocket). Die Vorgabe
ist aus; für jede Instanz mit mehr als einer Person ist „an“ der vorgesehene Betrieb.

### Berechtigungs-Hierarchie
```
Knowledge Bases: kb.all > kb.shared > kb.own > kb.none
Smart Home:      ha.full > ha.control > ha.read > ha.none
Kameras:         cam.full > cam.view > cam.none
```

### Standard-Rollen

| Rolle | KB | Smart Home | Kameras |
|-------|----|-----------|---------|
| Admin | Vollzugriff | Vollzugriff | Vollzugriff |
| Familie | Eigene + geteilte | Vollzugriff | Ansehen |
| Gast | Keine | Nur lesen | Keine |
| Kiosk | Keine | Keine | Keine (nur `kiosk.view` + `rooms.read`) |

### Features
- JWT Access + Refresh Tokens
- **Cookie-Sitzung** (`AUTH_COOKIE_ENABLED`, Vorgabe aus): Die Token liegen in HttpOnly-Cookies statt im
  Browser-Speicher; schreibende Anfragen brauchen zusätzlich den Kopf `X-CSRF-Token`, der dem Cookie
  `renfield_csrf` entsprechen muss. Gelesen wird zuerst das Cookie, dann der `Authorization`-Kopf, sodass
  Skripte und Geräte mit Bearer-Token weiter funktionieren. Entwurf: [`design/auth-cookie-session.md`](design/auth-cookie-session.md).
- **SSO** über Google, GitHub oder Apple (Authorization Code + PKCE); jeder Anbieter ist einzeln einzuschalten.
- **Stimme als zweiter Faktor** (`VOICE_AUTH_ENABLED`, Vorgabe aus): Für ein Konto mit erteilter Einwilligung
  gibt die Anmeldung nach dem Passwort noch keine Sitzung heraus, sondern ein Einmalticket; erst eine
  Stimmprobe, die zum verknüpften Stimmprofil passt, löst es ein. Es gibt keinen Rückfall auf das Passwort
  allein. Die Einwilligung erteilt jede Person selbst unter „Mein Konto“ (`/settings/account`) und kann sie dort
  mit ihrem Passwort widerrufen; ein Admin kann sie für ein fremdes Konto nur abschalten, nie einschalten. Fehlt
  eine Voraussetzung (etwa ein Stimmprofil), ruht die Hürde und die Oberfläche nennt den Grund.
- **Geräte und Satelliten:** Satelliten melden sich mit einem Enrollment-Schlüssel an; eine nicht erkannte
  Stimme bekommt einen anonymen Rechtesatz ohne Gedächtnis. Die Wandanzeige läuft mit `kiosk.view` statt `admin`.
- Resource Ownership (KBs, Konversationen); Konversationen und Meetings sind teilbar mit festgelegter Reichweite
- KB-Sharing zwischen Nutzern
- Zugriffsstufen für Dokumente, Notizen, Erinnerungen und Graph-Entitäten: siehe „Zugriffsebenen (Circles)“

### Konfiguration
```env
AUTH_ENABLED=false                 # Master-Switch (opt-in)
AUTH_COOKIE_ENABLED=false         # HttpOnly-Cookie-Sitzung + CSRF
SECRET_KEY=changeme               # JWT, Verschlüsselung gespeicherter Geheimnisse, BLE-Schlüssel
SECRET_KEY_PREVIOUS=              # alte Schlüssel während eines Schlüsselwechsels
VOICE_AUTH_ENABLED=false          # Stimme als zweiter Faktor
```

Siehe [ACCESS_CONTROL.md](ACCESS_CONTROL.md) für vollständige Dokumentation.

## Mehrsprachigkeit (i18n)

### Unterstützte Sprachen
- **Deutsch (de)**: Vollständig übersetzt (Standard)
- **Englisch (en)**: Vollständig übersetzt
- **Französisch (fr)** und **Italienisch (it)**: Übersetzt; ein dort fehlender Schlüssel fällt auf Deutsch zurück

### Implementierung
- **react-i18next** für Frontend-Internationalisierung
- **Automatische Erkennung** der Browsersprache
- **Persistente Speicherung** in localStorage
- **Header-Dropdown** mit Globus-Icon für Sprachwechsel

### Übersetzte Bereiche
Navigation, Chat, Dashboard, Einstellungen, Geräteverwaltung, Benutzer & Rollen, Fehlermeldungen

Siehe [MULTILANGUAGE.md](MULTILANGUAGE.md) für die vollständige Anleitung.

## Dark Mode

- **Drei Modi**: Hell, Dunkel, System (folgt OS-Präferenz)
- **Tailwind CSS**: Class-basiertes Dark Mode mit `dark:` Prefix
- **ThemeContext**: React Context für globale Theme-Verwaltung
- **Persistenz**: Einstellung wird in localStorage gespeichert
- **FOUC-Prevention**: Kein Flackern durch Pre-Render-Script

## Progressive Web App

- **Multi-Platform**: Desktop, Tablet, Smartphone
- **Installierbar**: Home-Screen auf iOS/Android
- **Full-Screen**: Ohne Browser-UI
- **Responsive**: Mobile-First Design mit adaptivem Layout
- **Offline**: Funktioniert ohne Internet (Service Worker)

### Haptisches Feedback (#84, je Gerät, Standard: aus)

Kurze Vibrationen über die Web Vibration API (`utils/haptics.ts`, `haptic(pattern)` mit `tap` / `success` / `error` / `notification`). Keine Server-Einstellung und kein Feature-Flag: der Schalter steht unter **Mein Konto** (`/settings/account`), gilt nur für den jeweiligen Browser (`localStorage`, Schlüssel `renfield_haptics_enabled`) und ist ohne Zutun aus.

- **Drei Bedingungen**, sonst geschieht nichts: Schalter an, `navigator.vibrate` vorhanden, und das Betriebssystem verlangt keine reduzierte Bewegung (`prefers-reduced-motion` ist das einzige OS-Signal, das ein Browser preisgibt).
- **Spürbar nur auf Geräten mit Vibrationsmotor** (praktisch: Android). iOS Safari kennt die API nicht; dort ist der Schalter deaktiviert und sagt, warum. Desktop-Chromium dagegen HAT die API und meldet Erfolg, ohne dass etwas vibriert — der Schalter ist dort bedienbar und wirkungslos. „Unterstützt“ heißt: die API existiert; ob ein Motor da ist, verrät kein Browser (bewusst keine User-Agent-Erkennung).
- **Reduzierte Bewegung**: ist der Schalter an und das OS-Signal gesetzt, sagt die Statuszeile „pausiert“ statt „ein“.
- **Wirft nie**: ein blockierter Speicher oder ein vom Browser abgelehnter Aufruf (keine Nutzergeste) bleibt folgenlos; ein gesperrter Speicher heißt „aus".
- **Einsatzstellen**: Nachricht gesendet, Mikrofon-Knopf, Wake-Word-Schalter (`tap`); erkanntes Wake-Word (`success`); Geräte-Widget im Chat und Smart-Home-Seite beim Umschalten (`tap`); eingehende Benachrichtigung (`notification`); fehlgeschlagene Schnellaktion am Anhang und fehlgeschlagener Scan-Auftrag (`error`).
- **Nicht gebaut**: Pull-to-Refresh (gibt es in der Oberfläche nicht), native iOS-Haptik.

## Sicherheit

### Offline-First
- Alle Daten bleiben lokal, keine Cloud-Verbindungen für Kernfunktionen
- Keine Telemetrie, kein Tracking

### Rate Limiting
```env
# REST API
API_RATE_LIMIT_DEFAULT=100/minute
API_RATE_LIMIT_AUTH=10/minute       # Login/Register (strenger)
API_RATE_LIMIT_VOICE=30/minute
API_RATE_LIMIT_CHAT=60/minute
API_RATE_LIMIT_ADMIN=200/minute

# WebSocket
WS_RATE_LIMIT_PER_SECOND=50        # Ermöglicht Audio-Streaming
WS_RATE_LIMIT_PER_MINUTE=1000
WS_MAX_CONNECTIONS_PER_IP=10
WS_MAX_MESSAGE_SIZE=1000000         # 1MB
```

### Circuit Breaker

Automatische Ausfallsicherung für LLM- und Agent-Aufrufe:

| Zustand | Beschreibung |
|---------|-------------|
| CLOSED | Normal — Requests werden durchgeleitet |
| OPEN | Service ausgefallen — Requests sofort abgelehnt |
| HALF_OPEN | Recovery-Test — Einzelne Requests durchgelassen |

```env
CB_FAILURE_THRESHOLD=3              # Fehler bis OPEN
CB_LLM_RECOVERY_TIMEOUT=30.0       # LLM Recovery (Sekunden)
CB_AGENT_RECOVERY_TIMEOUT=60.0     # Agent Recovery (Sekunden)
```

### Secrets Management

Produktion nutzt Docker Compose file-based Secrets (`/run/secrets/`) statt `.env` für sensitive Werte. Pydantic Settings lädt aus `secrets_dir="/run/secrets"`, und MCP-Client injiziert Secrets in `os.environ` für YAML-Substitution und stdio-Subprozesse.

Siehe [SECRETS_MANAGEMENT.md](SECRETS_MANAGEMENT.md) für Details.

### Weitere Sicherheitsfeatures
- **CORS**: Konfigurierbare Origins (`CORS_ORIGINS`)
- **Trusted Proxies**: CIDR-basiert (`TRUSTED_PROXIES`) — gesetzt: spoof-sicherer Rechts-nach-Links-XFF-Durchlauf; leer: legacy `X-Forwarded-For[0]` (rückwärtskompatibel, spoofbar)
- **Rate-Limit-Storage**: per-Pod (`memory://`) oder per-Cluster (`API_RATE_LIMIT_STORAGE_URI=${REDIS_URL}`)
- **Account Lockout**: Sperre je (Username, Client-IP) nach Fehl-Logins mit Username-weitem Backstop (`LOGIN_LOCKOUT_ENABLED`, `LOGIN_LOCKOUT_USERNAME_MAX_ATTEMPTS`; IP-Bereich nur bei gesetztem `TRUSTED_PROXIES`, IPv6 als /64; Redis, fail-open) + Admin-Entsperrung `POST /api/users/{id}/unlock` mit `locked_out`-Abzeichen auf der Benutzerseite
- **Auth-Observability**: `renfield_login_failure_total` / `renfield_authz_denied_total` + strukturierte Logs auf 401/403
- **Forced Password Rotation**: `must_change_password` serverseitig erzwungen (Allowlist bis zur Rotation); Bootstrap-Admin startet immer damit (auch bei operator-gesetztem `DEFAULT_ADMIN_PASSWORD`) + Frontend-Redirect nach `/change-password`; Change-Password lehnt Wiederverwendung (aktuelles/Default-Passwort) ab
- **Internal-Auth-Verify-Gate**: `POST /api/internal/auth/verify` (Voice-Server-Verify) optional per `INTERNAL_AUTH_VERIFY_SECRET` (`X-Verify-Secret` Header) abgeschottet — schließt das unauth. Token-Validity-Oracle (login audit 2026-08)
- **WebSocket Auth**: Folgt `AUTH_ENABLED` (kein eigener Schalter — `WS_AUTH_ENABLED` ist entfallen)
- **Passwort-Hashing**: bcrypt
- **MCP Response Limits**: Max Response-Größe begrenzt (`MCP_MAX_RESPONSE_SIZE`)

## Monitoring

### Prometheus Metrics

Opt-in Endpoint für Prometheus-kompatible Metriken (in Prod seit 2026-08 auf
beiden Instanzen aktiv):

```env
METRICS_ENABLED=false               # Aktivieren: true
```

Endpoint: `GET /metrics` (Prometheus Exposition Format). Nur in-cluster
erreichbar (Ingress routet den Pfad nicht); der `endpoint`-Label nutzt das
exakte Route-Template (Kardinalitätsschutz, `{id}`-Fallback für 404-Pfade).
Enthält u. a. den MCP-Health-Heartbeat `renfield_mcp_health_ticks_total`,
`renfield_agent_outcome_total` (wie ein Agent-Lauf endete, mit 0 vorbelegt),
`renfield_agent_schema_repairs_total` (#1381) und
`renfield_voice_empty_turn_total` (warum ein Sprachdurchlauf keinen Text
ergab, #1386) und `renfield_presence_voice_check_total` (ob die bisherige
Raumentscheidung und Raumentscheidung v2 die Person bei einer Sprach-Sichtung im
richtigen Raum hatten — der Maßstab, bevor v2 den Präsenzzustand bestimmt, #1551). Seit #82 werden auch die offenen WebSocket-Verbindungen, die
Dauer der LLM-Aufrufe der Agentenschleife, die MCP-Werkzeugaufrufe je Server
und Ausgang sowie die RAG-Suche tatsächlich aufgezeichnet.

Der **voice-server** hat seit #1642 eigene Metriken (Präfix `voice_server_`):
Dauer und Ausgang von Spracherkennung, Sprachausgabe je Satz und
Sprechererkennung, offene Sprachsitzungen, Abweisungen wegen Überlast und ein
Bereit-Wert je Komponente. Abgeschaltet als Vorgabe (`METRICS_ENABLED` in
seiner eigenen Config); eingeschaltet auf einem **eigenen Port** (`METRICS_PORT`,
9100) statt als Route auf 8080, weil sein externer Ingress den ganzen Port 8080
routet. Die Labels sind inhaltsfrei; Einzelheiten in
`docs/ENVIRONMENT_VARIABLES.md`, Abschnitt „Monitoring“.

### Grafana-Dashboards

Drei Dashboards für diese Metriken liegen als JSON für das Datei-Provisioning
unter `config/monitoring/grafana/` (Überblick, LLM und Agent, Integrationen und
Wissen); Laden und Grenzen in `config/monitoring/README.md`. Sie lesen nur
`/metrics` und definieren „gesund" nicht neu: Der MCP-Zustand ist das Urteil
des Health-Monitors. Eine Nutzer-Aktivitätsansicht gibt es bewusst nicht (keine
Metrik trägt eine Nutzerkennung). Ein Grafana/Prometheus ist nicht Teil des
Repositorys.

### Health Checks
- `GET /health` — Backend Health Check
- `GET /api/mcp/status` — MCP-Server Status
- Docker Compose Health Checks für alle Container

### Logging
- **Strukturierte Logs**: Konfigurierbar via `LOG_LEVEL` (DEBUG, INFO, WARNING, ERROR)
- **Container-Logs**: `docker compose logs -f backend`

## LLM-Konfiguration

### Multi-Modell Support

Renfield unterstützt separate Modelle pro Aufgabe. Jedes kann auf einer anderen Ollama-Instanz laufen.

```env
# Basis
OLLAMA_URL=http://ollama:11434
OLLAMA_NUM_CTX=32768                # Context Window (Ollama-Calls)
# LLM_OPENAI_NUM_CTX=262144         # Context Window des externen OpenAI-compat
                                    # llama-servers (= dessen --ctx-size). Weitet
                                    # das Agent-Token-Budget; zum realen Ausnutzen
                                    # auch AGENT_HISTORY_MESSAGE_MAX_CHARS /
                                    # AGENT_TOOL_RESULT_TEXT_MAX_CHARS /
                                    # AGENT_CONV_CONTEXT_MESSAGES anheben
                                    # (siehe docs/ENVIRONMENT_VARIABLES.md).
                                    # Das sind EINGABE-Caps — für längere
                                    # ANTWORTEN: AGENT_DEFAULT_NUM_PREDICT
                                    # (Default: 1/32 des Kontexts)

# Pro Aufgabe
OLLAMA_CHAT_MODEL=qwen3:14b        # Chat-Antworten
OLLAMA_INTENT_MODEL=qwen3:8b       # Intent-Erkennung
OLLAMA_RAG_MODEL=qwen3:14b         # RAG-Antworten
OLLAMA_EMBED_MODEL=nomic-embed-text # Embeddings (768 Dim.)
OLLAMA_MODEL=llama3.2:3b           # Legacy Fallback

# Agent (optional)
AGENT_MODEL=                        # Separates Agent-Modell
AGENT_OLLAMA_URL=                   # Separate Ollama-Instanz
```

### Externe Ollama-Instanz

Ollama kann auf einem separaten GPU-Server laufen:

```env
OLLAMA_URL=http://gpu-server.local:11434
```

### LLM Client Factory

Alle Services nutzen eine zentrale Factory (`utils/llm_client.py`) mit URL-basiertem Caching (gleiche URL → gleiche Client-Instanz) und einem `LLMClient` Protocol.

### Ollama Fallback

Connect-Timeout (10s) verhindert Hänger bei unerreichbaren Hosts. Bei `ConnectError`/`ConnectTimeout` wird automatisch auf `OLLAMA_FALLBACK_URL` umgeschwenkt — nützlich wenn der GPU-Server (z.B. gpu-server.local) offline ist und die Host-Ollama-Instanz einspringen soll.

```env
OLLAMA_FALLBACK_URL=http://host.docker.internal:11434
```

## Presence Detection

### Übersicht

Raum-basierte Präsenzerkennung aus drei Quellen:

| Quelle | Auslöser | Hysterese | Konfidenz |
|--------|----------|-----------|-----------|
| **BLE-Scanning** | Satellit erkennt BLE-Gerät (Telefon, Uhr) | Ja (N Scans) | RSSI-basiert |
| **Classic-BT-Scanning** | Satellit erkennt Classic-BT-Gerät (Telefon) per `hcitool name` | Ja (N Scans) | RSSI-basiert (gedrosselt) |
| **Voice Presence** | Sprechererkennung identifiziert Nutzer | Nein (sofort) | 1.0 |
| **Web Auth Presence** | Authentifizierter Nutzer mit Raum-Kontext | Nein (sofort) | 1.0 |

Voice- und Auth-Presence umgehen die BLE-Hysterese — eine einzelne Interaktion verschiebt den Nutzer sofort und feuert Enter/Leave-Hooks.

### BLE-Scanning

Satelliten scannen per `bleak` nach registrierten BLE-Geräten und melden RSSI-Werte per WebSocket. Backend `PresenceService` nutzt "stärkstes RSSI gewinnt" + Hysterese (N aufeinanderfolgende Scans) um Raum-Flicker zu verhindern.

### Classic-BT-Scanning

Telefone, die ihre BLE-MAC rotieren (Apple), werden zusätzlich per Classic-BT erkannt: `hcitool name <MAC>` (binäre An/Abwesenheit). Da ein Name-Request kein Signal liefert, las dies früher ein konstantes synthetisches `-50` — bei zwei Satelliten ein Unentschieden, das den Raum „flattern" ließ. Der Satellit liest jetzt ein **echtes** RSSI über eine kurzlebige ACL-Verbindung (`hcitool cc/rssi/dc` via passwortloses `sudo`), **gedrosselt** auf einmal pro `classic_rssi_interval` (Default 300 s) pro Gerät — häufiges Verbinden lässt das Telefon sonst aufhören, auf `name` zu antworten (Präsenz fällt auf „abwesend"). Das golden-range-RSSI wird auf die Backend-Skala abgebildet und gepuffert; bei Read-Fehler greift der synthetische Fallback, sodass Präsenz nie verloren geht. Schalter: `ble.classic_rssi` (siehe `docs/ENVIRONMENT_VARIABLES.md`).

### Platzierung v2 (#1551, `PRESENCE_PLACEMENT_V2_STATE_ENABLED`; im Haushalt an seit 2026-11-25)

Ersetzt „stärkstes RSSI gewinnt“ durch eine Regel mit Raumgrenze und Abstand. Ein Raum wird nur
zugeordnet, wenn ein kalibrierter Empfänger das Gerät innerhalb seiner Raumgrenze hört und alle
Empfänger außerhalb um 10 dB übertrifft. Sonst heißt es „zu Hause, Raum unbekannt“, und der zuletzt
gebuchte Raum bleibt. Offene Grundrisse (Küche und Esszimmer) sind eine Zone.

- **Kalibrierung** unter `/admin/presence` → „Kalibrierung“: Messlauf je Raum (60 s, das Gerät liegt
  da, wo es sonst liegt). Vorgeschlagen wird das 10. Perzentil, gespeichert erst nach Bestätigung, und
  es gilt sofort. Die Werte liegen in Tabellen; das JSON der ConfigMap war nur der Startwert.
- **„Messwerte“** zeigt pro Gerät das Urteil, seinen Grund und je Empfänger den Abstand zur Raumgrenze.
- **Satelliten ab 1.4.23** melden selbst ihre Schnittgrenze (sie gilt), das Alter jedes Messwerts und
  ein BLE-Lebenszeichen. Ein Satellit, dessen Scanner 30 s lang nichts empfangen hat, gilt als „weiß
  nichts“, nicht als „niemand da“. Classic-BT-Werte sind keine dBm und zählen für v2 nicht.
- Herleitung, Messungen und Grenzen: `docs/design/ble-presence-improvement.md`.

### Voice Presence

Wenn die Sprechererkennung einen Nutzer auf einem Satelliten identifiziert, wird `register_voice_presence()` aufgerufen. Dies aktualisiert den Raum sofort und feuert die entsprechenden Hooks (`presence_enter_room`, `presence_leave_room`, etc.).

### Web Auth Presence

Authentifizierte Nutzer, die über die Web-Oberfläche von einem raumzugewiesenen Gerät interagieren, aktualisieren ebenfalls ihre Position über denselben `register_voice_presence()`-Pfad.

### Privacy-Aware TTS

Benachrichtigungen tragen `privacy` und `target_user_id` Metadaten. Die Privacy-Gate prüft die Raumbelegung vor TTS-Ausgabe:
- `public` — TTS immer aktiv
- `personal` — TTS nur wenn alle Raumbewohner Haushaltsmitglieder sind
- `confidential` — TTS nur wenn der Zielnutzer allein im Raum ist

### Nachricht an eine Person ausrichten (Message Relay)

"Sag ihm/ihr, …" → der Agent ermittelt per Presence den Raum der Person und sagt
die Nachricht dort an (`internal.get_user_location` → `internal.announce_in_room`,
LLM-orchestriert). **Fail-closed Privacy-Gate:** eine `personal`-Nachricht wird
nur laut ausgegeben, wenn jeder erkennbar Anwesende Empfänger ist; sonst neutrale
"Nachricht wartet"-Ansage + Bestätigung-mit-`force`. Zusätzlich (wenn eine
Satelliten-Kamera im Raum ist) ein **Kamera-Belegungs-Check** per Vision-Modell,
um nicht per BLE getrackte Anwesende zu erkennen. Details: `docs/MESSAGE_RELAY.md`.

### Automation-Hooks

Presence-Events feuern Hooks für externe Automatisierung (z.B. n8n-Workflows):
- `presence_enter_room` — Nutzer betritt Raum
- `presence_leave_room` — Nutzer verlässt Raum
- `presence_first_arrived` — Erster Nutzer erkannt (Haus war leer)
- `presence_last_left` — Letzter Bewohner hat Raum verlassen

Optional: Webhook-Dispatch an externe URL (`PRESENCE_WEBHOOK_URL`).

### Konfiguration

```env
PRESENCE_ENABLED=false
PRESENCE_STALE_TIMEOUT=120
PRESENCE_HYSTERESIS_SCANS=2
PRESENCE_RSSI_THRESHOLD=-80
PRESENCE_HOUSEHOLD_ROLES="Admin,Familie"
PRESENCE_WEBHOOK_URL=""
PRESENCE_WEBHOOK_SECRET=""
```

### Endpunkte

- `GET /api/presence/rooms` — Alle Räume mit Anwesenden
- `GET /api/presence/user/{id}` — Standort + allein?
- `POST /api/presence/devices` — BLE-Gerät registrieren (Admin)
- `GET /api/presence/debug/sightings` — Diagnose (Admin): Rohmesswerte je erfasstem Gerät und Satellit, geglättete Werte je Raum, Schwellen; Geräteschlüssel geschwärzt (`mac:<hash>` / `irk:<hash>`)
- `WS /ws/presence-debug` — dieselbe Nutzlast als Push (Admin): ein `snapshot` beim Verbinden, danach höchstens einer pro Sekunde nach BLE-Meldungen. Speist den Reiter **Messwerte** auf `/admin/presence`; kein Polling, und ohne verbundenen Betrachter fällt keine Arbeit an.

### Präsenz-Historie (persistent, überlebt Neustarts)

Jeder Raumwechsel (`enter`/`leave`) wird dauerhaft in `presence_events` protokolliert (inkl. `satellite_id`). Abfragbar als Zeitleiste — die In-Memory-Live-Präsenz bleibt davon unberührt.

- **Chat-Tool** `internal.presence_history`: "Wo war Max heute?", "Wer war um 20 Uhr im Wohnzimmer?", "Wann war ich zuletzt in der Küche?".
- **Routen** `GET /api/presence/analytics/{timeline,last-seen-by-room,room-window}`. Fremduser-Abfragen erfordern `ROOMS_MANAGE` (IDOR-Schutz); Selbst-Abfragen frei.
- Flag `PRESENCE_HISTORY_ENABLED` (Default an, rein additiv).

### Bluetooth-Geräte-Scan aus dem Chat

"Scanne die Bluetooth-Geräte" → das Tool `internal.bluetooth_scan` fächert eine Discovery an alle Satelliten aus (Backend hat keine BT-Hardware). Jeder Satellit führt eine Classic-BT-Inquiry (`hcitool scan`) **und** eine BLE-Discovery (`BleakScanner`) aus; das Backend dedupliziert per MAC, behält das stärkste RSSI, sammelt pro Raum und löst die Herstellerkennung (OUI→Vendor) auf. Ergebnis: Adresse, Name (oft leer), Raum/Satellit, RSSI, Hersteller.

Hinweise: nur **sichtbare/advertisende** Geräte erscheinen (die meisten Handys sind standardmäßig nicht auffindbar); ein Scan dauert ~15-30 s. Opt-in via `BT_SCAN_ENABLED` (zählt alle Geräte im Haus auf → Privatsphäre).

### Telefon-Präsenz per IRK (rotierende BLE-Adressen auflösen)

Moderne Telefone senden eine **rotierende** BLE-Adresse (Resolvable Private Address), daher kann eine feste MAC-Whitelist sie nicht verfolgen. Renfield löst die wechselnde Adresse über den **Identity Resolving Key (IRK)** des Geräts auf eine stabile Identität auf — dasselbe Verfahren wie Home Assistants *Private BLE Device* / Bermuda. **Keine App, keine Zusatz-Hardware.** Reines Software-Matching (AES-128, BLE-Spec `ah`-Hash) auf den gescannten Advertisements → funktioniert auf jedem Adapter (kein rohes HCI, kein Classic-BT, kein Pairing nötig zur Auflösung).

**IRK-Erfassung über die UI** ("Telefon für Präsenz koppeln", auf der Anwesenheits-Seite): Admin wählt Nutzer + Satellit + Bezeichnung → der gewählte Satellit öffnet ein einmaliges, zeitlich begrenztes Kopplungsfenster (auto-akzeptierender BlueZ-Agent). Der Nutzer koppelt das Telefon über **Einstellungen → Bluetooth → „Renfield \<Raum\>"**; der Satellit liest den dabei ausgetauschten IRK aus BlueZ, sichert den Adapter wieder ab und meldet ihn zurück. Der IRK wird **verschlüsselt at rest** gespeichert (Fernet aus `SECRET_KEY`) und über die WS-Verbindung an die Satelliten verteilt; er wird **nie** in einer API-Antwort oder im Log im Klartext zurückgegeben. Verwaltung: `GET/POST/PATCH/DELETE /api/presence/irks` (Admin). Entkoppeln/Widerrufen am Telefon **oder** über „Entfernen" in der UI.

**Kontinuierliches Scannen** (`ble.continuous`, opt-in pro Satellit): ein dauerhaft laufender Scanner mit EWMA-geglättetem RSSI statt periodischer Bursts → geringere Latenz + ruhigere Raumzuordnung; Standard bleibt periodisch. Bei mehreren Satelliten mit aktivem BLE-Stack führt das Backend eine **Multi-Satelliten-Raumzuordnung** durch (mittleres RSSI + Bonus je zusätzlichem Satelliten + Hysterese). Design + Status: `docs/design/ble-presence-improvement.md`.

## Tageszeit-Bewusstsein & LED-Nachtdimmung

### Tag/Nacht-Bewusstsein

Renfield kennt die Tageszeit (Tag / Abend / Nacht, aus konfigurierbaren Uhrzeit-Fenstern in der lokalen Zeitzone). **Jeder** Antwortpfad — Agent, einfaches Gespräch, RAG, Sprachsatellit — bekommt je Zug eine frisch berechnete `ZEITKONTEXT`-Zeile ("Heute ist Donnerstag, der 2026-06-11. Aktuelle Zeit: 22:14 Uhr (Nacht)."), die Zeitangaben aus früheren Nachrichten ausdrücklich für veraltet erklärt; Renfield kann seine Antworten also tageszeitgerecht anpassen und beantwortet „Wie spät ist es?" auch in einem wieder geöffneten Gespräch richtig. Im Gesprächs- und RAG-Pfad steht die Zeile hinter dem Verlauf, an der aktuellen Nachricht — nicht im System-Prompt. Ein Hintergrund-Watcher (alle 5 Min) feuert bei Übergängen den `daypart_changed`-Hook, an den sich weitere Funktionen hängen. Konfiguration: `DAYPART_NIGHT_START`/`DAYPART_NIGHT_END`/`DAYPART_EVENING_START`/`DAYPART_TIMEZONE`.

### LED-Nachtdimmung der Satelliten

Bei Einbruch der Nacht (Übergang zu "Nacht") dimmt das Backend automatisch die LED-Ringe aller Satelliten (`LED_NIGHT_BRIGHTNESS`=5); jeder Übergang **aus** der Nacht stellt die Tageshelligkeit wieder her (`LED_DAY_BRIGHTNESS`=20). Symmetrisch — kein separates Morgen-Handling nötig. Die Animationen (Wake-Word, Zuhören, Sprechen) laufen weiter, nur gedimmt. Ein Satellit, der sich nachts neu verbindet, kommt bereits gedimmt hoch (die Helligkeit reist im `register_ack` mit). Backend-getrieben (eine Quelle der Wahrheit), reagiert auf `daypart_changed`.

## Hook System (Extension API)

Async Hook-System für die Open-Core-Architektur. Externe Pakete registrieren Callbacks an 53 Stellen (vollständige Liste: `HOOK_EVENTS` in `utils/hooks.py`) — renfield crasht nie wegen eines Plugin-Fehlers, außer die Installation verlangt es mit `PLUGIN_REQUIRED=true` für den Ladevorgang beim Start.

**Aktivierung:**
```bash
# Ein Plugin:
PLUGIN_MODULE=example_pkg.plugin:register
# Mehrere (komma-separiert, dedupliziert, fehlertolerant):
PLUGIN_MODULES=pkg_a.plugin:register,pkg_b.plugin:register
# Optional: ein Plugin, das nicht lädt, bricht den Start ab (Standard: false).
PLUGIN_REQUIRED=true
```

**Verfügbare Hook Events (Auswahl):**

| Event | Zweck | Ausführung |
|-------|-------|------------|
| `startup` | Extension-Services initialisieren | Awaited beim Start |
| `shutdown` | Ressourcen aufräumen | Awaited beim Shutdown |
| `register_routes` | FastAPI-Routen hinzufügen | Awaited beim Start |
| `register_tools` | Agent-Tools registrieren | Background Task |
| `post_message` | Nachrichten nachverarbeiten (z.B. Graph-Extraktion) | Fire-and-forget |
| `retrieve_context` | Zusätzlichen LLM-Kontext injizieren | Awaited, Ergebnis angehängt |
| `presence_enter_room` | Nutzer betritt Raum | Fire-and-forget |
| `presence_leave_room` | Nutzer verlässt Raum | Fire-and-forget |
| `presence_first_arrived` | Erster Nutzer im Haus erkannt | Fire-and-forget |
| `presence_last_left` | Letzter Bewohner hat Raum verlassen | Fire-and-forget |

**Key files:** `utils/hooks.py`, `api/lifecycle.py` (Plugin-Loading)

**Beyond hooks (#1742):** a plugin can also register permissions of its own, a migration chain of its own and a pre-built page that the shell loads at runtime (`PLUGIN_UI_ENABLED`, default off) — see [`PLUGIN_UI.md`](PLUGIN_UI.md).

> **Hinweis:** Hooks sind für tiefe Integrationen gedacht (Kontext-Injektion, Post-Processing, Custom Routes). Für einfache Tool-Integrationen bleiben MCP-Server der bevorzugte Weg.

---

Ausführliche Entwickler-Dokumentation (Architektur, Patterns, Commands) in [CLAUDE.md](../CLAUDE.md).
