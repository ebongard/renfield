# Optimierungsschleife für den Agenten — Plan zur Prüfung

Stand 2026-12-22, Fassung 2 (nach unabhängigem Review). Status: **Entwurf zur Prüfung durch den Eigentümer**.

## Ziel und Leitlinie

Das Ziel ist das Beste, was Renfield mit seiner Hardware und seinen lokalen Modellen erreichen kann. Die erste
Messung soll so schnell wie möglich laufen. Weg dorthin: eine Schleife aus Messen, Ursachenklasse finden, KLASSE
strukturell beheben und alles neu messen. Keine Einzelfixes außerhalb dieser Schleife.

## Warum

Allein am 2026-12-22 sind drei Fehler aufgetreten, die jeder für sich ein Gespräch abbrechen:

1. „Versicherungsrechnungen Feuer, Wasser, Sturm für 2025“ fand nichts: Der Agent fragte nur Paperless und
   schrieb die Jahreszahl als Suchwort in den Suchtext.
2. „Die Rechnung von <Person>“, direkt nach einer Suche mit 11 Treffern: Der Agent suchte von vorn. Im Verlauf
   stand nur das zuletzt geöffnete Dokument.
3. Ein Prüfstand, der grün war (95/95), während der echte Prompt 62/62 danebenlag.

Die Ursache liegt eine Ebene tiefer: **Kein Messverfahren prüft Renfield so, wie es benutzt wird**, also mit
mehreren Zügen, Verlauf, Erinnerungen, gelernten Blöcken, Router und Vorauswahl zusammen. Die vorhandenen
Prüfstände messen je einen Schritt; `bin/measure-agent-step.py` sagt in seinem Kopf selbst, dass Router,
Vorauswahl, Mehrschritt, Erinnerungen und gelernte Blöcke fehlen.

| Werkzeug | misst | blind für |
|---|---|---|
| `bin/measure-agent-step.py` | einen Agentenschritt | Verlauf, Erinnerungen, gelernte Blöcke, Router, Folgezüge |
| `bin/measure-router.py` | die Rollenwahl | was danach passiert |
| `bin/measure-preselect.py` | die Werkzeug-Vorauswahl | ob der Agent damit ans Ziel kommt |
| `bin/measure-intent.py`, `measure-planner.py` | Teilentscheidungen | das Gespräch |
| `bin/measure-rag-answer.py` | Antwortqualität RAG | die Agentenschleife |

## Was Renfield heute vom Gespräch wegwirft (Kontext)

Der Modellserver ist nicht die Grenze. `qwen3.6` läuft mit 262 144 Token Kontext und 4 Plätzen. Jeder Platz darf
die volle Länge nutzen, alle Plätze teilen sich den Speicher (gemessen über `/props` und `/slots`,
2026-12-22). Die Züge des Vorfalls hatten Prompts von 5 800 bis 9 000 Token, also 2 bis 3 % davon. Gekürzt wird
vorher, in Renfield selbst (Produktionswerte aus `k8s/configmap.yaml`):

| Stelle | Grenze | verliert, was ein Folgezug braucht? |
|---|---|---|
| `chat_handler._build_agent_action_result` | ~~EIN Werkzeugergebnis je Zug, das letzte „search/list/get_“ gewinnt~~ seit D15 alle „search/list/get_“-Ergebnisse in Aufrufreihenfolge, gemeinsames Budget 2 000 Zeichen | war **ja**: ein abschließendes `get_document` oder eine leere `knowledge_search` verdrängte die Trefferliste |
| `chat_handler._build_action_summary` | 10 Einträge, 2 000 Zeichen, nur `id, title, name, subject, created, date` | **ja**: kein Korrespondent, „die von <Person>“ ist nicht auflösbar |
| `agent_service._compress_history_message` | fest 3 Einträge je Ergebnisblock, ohne Schalter | **ja** |
| `agent_router` (Verlauf für die Rollenwahl) | letzte 3 Nachrichten × 200 Zeichen, `num_ctx` 4096 | vermutlich: Kandidat für die Rollenwechsel bei Folgezügen |
| `_preselect_tools` | sieht nur die aktuelle Nachricht, keinen Verlauf | vermutlich: „die zweite“ wird blind vorausgewählt |
| Budget-Stufen in `agent_service` | Verlauf auf 3, Erinnerungen und Dokumente raus, Ergebnisse auf 500 Zeichen | nur bei Überlauf, aber still |
| `AGENT_CONV_CONTEXT_MESSAGES` 30, `AGENT_HISTORY_MESSAGE_MAX_CHARS` 2000 | Verlaufsfenster | offen |
| `AGENT_TOOL_RESULT_TEXT_MAX_CHARS` 32000, `AGENT_PROMPT_TARGET_TOKENS` 65536 | Werkzeugergebnis, weiches Ziel | offen |
| `conversation_summary_threshold` 10, `memory_retrieval_budget_chars` 2000, `kg_max_context_triples` 15 | Zusammenfassung, Erinnerung, Graph | offen |

Gegenläufig wirkt: Ein langer Prompt verdrängt Regeln, auch das ist gemessen (0/62 → 16/16 nur durch die
Position einer Regel). Mehr Kontext ist also nicht automatisch besser. **Die Kontextlänge wird deshalb eine
gemessene Achse der Schleife (Durchgang K)**, keine Schätzung.

## Bekannte Befunde — Kandidaten, keine Fixes

| # | Befund | Klasse |
|---|---|---|
| B1 | Ein Werkzeugergebnis je Zug, auf 3 Einträge gekürzt, ohne Korrespondent (Tabelle oben) | Gedächtnis im Gespräch |
| B2 | Regeln weit vor dem Prompt-Ende werden überstimmt; die Position entscheidet | Prompt-Architektur |
| B3 | Eine Erinnerung am Ende verdrängt, was sie nicht nennt | Prompt-Architektur |
| B4 | Prüfstände ohne echtes Gespräch | Messung |
| B5 | Folgezüge wechseln die Rolle (Router sieht 3 × 200 Zeichen) | Router |
| B6 | Vorauswahl gibt 3 von 35 Werkzeugen, ohne Verlauf | Vorauswahl |
| B7 | Parser repariert eine fehlende letzte Klammer nicht | Format |
| B8 | `update_document`-Beschreibung seit dem letzten Paperless-Pin: 4/4 → 1/4 | Werkzeugbeschreibung |
| B9 | `doc-scan-to-target`, `chat-knowledge` auf `main` rot | diverse |
| B10 | 20 s vor dem Routing im zweiten Zug einer Sitzung | Latenz |
| B11 | Abkürzungen an Router und Agent vorbei: Rolle `knowledge`, Medien-Abkürzung, Paperless-Bestätigung | Architektur |
| B12 | Paperless-Volltext verlangt jedes Wort | Werkzeugsemantik |
| B13 | Fristen-Frage setzt trotz Regel das Dokumentdatum | Prompt |

## Phasen

### Phase 0 — Erster Messpunkt (Tage 1 bis 3)

Der kritische Pfad. Alles andere läuft parallel oder danach.

**Gesprächsläufer `bin/measure-conversation.py`** auf der Naht, die es schon gibt:
- **Vorbild:** `tests/backend/test_chat_document_links_turn.py` startet die echte `chat_handler`-Route als
  FastAPI-App und spricht sie über `TestClient.websocket_connect("/ws")` an, auf echtem Postgres.
- **Was sich ändert:** Der Läufer ersetzt dort die Attrappen durch echte Objekte, gebaut wie in
  `api/lifecycle.py`: `OllamaService`, `AgentRouter`, Erinnerungen und Extraktion. Die MCP-Werkzeuglisten kommen
  aus `_llm_bench.standin_manager`.
- **Was neu ist:** Platzhalter, die auf `call_tool` **antworten**. Die Antworten stehen je Gespräch im Fall,
  zugeordnet über Werkzeugname und Parametermuster (`value_matches`). Es gibt keinen Weltsimulator.
- **Kein Umbau:** Die 2 150 Zeilen von `websocket_endpoint` werden nicht umgebaut.
- **Produktionswerte:** Der Läufer lädt die Werte der Produktions-ConfigMap. Die Standardwerte in `config.py`
  weichen ab, etwa 500 statt 2 000 Zeichen, und messen sonst ein anderes System.
- **Zwei Arten, den Verlauf zu messen:** eine Verbindung je Gespräch für den Verlauf im Speicher. Eine neue
  Verbindung je Zug lädt den Verlauf aus der Datenbank (`load_conversation_context`). Beides wird gemessen.
- **Erinnerungs-Extraktion:** Sie läuft im Hintergrund. Gemessen wird einmal mit Warten zwischen den Zügen und
  einmal mit realistischem Abstand.
- **Aufzeichnung je Zug:**
  - Rolle und vorausgewählte Werkzeuge
  - der vollständige Prompt jedes Schritts
  - Aufrufe mit Parametern und die Antwort
  - Prompt-Tokens und welche Budget-Stufe gegriffen hat
  - Latenz je Abschnitt
  - gleichzeitige Last auf dem Modellserver

**Erster Katalog:**
- **Umfang:** 15 bis 20 Gespräche in documents, general und smart_home.
- **Schwerpunkt:** Folgefragen und Korrekturen, denn die Vorfälle sind Folgefragen.
- **Prüfung:** nur feste Prüfungen, also Rolle, Werkzeuge, Parameter, Pflicht- und Verbotsfakten, mit der
  Grammatik aus `_llm_bench.py`.
- **Zurückgelegt:** Ein Viertel der Gespräche wird sofort beiseitegelegt (Hold-out). Wer Fixes baut, sieht es
  nie.

**Grundmessung auf `main`:** je Zug mit 5 Wiederholungen, Zahlen je Bereich, Fähigkeit und Ursachenklasse.

### Stand Phase 0 — Grundmessung auf `main` (2026-12-22)

Gebaut: `bin/measure-conversation.py` (`run`, `report`, `rescore`, `compare`), Bewertung in
`bin/_conversation_bench.py`, Treiber `tests/backend/test_conversation_bench.py`, Katalog
`bin/conversation-cases/phase0.json` (18 Gespräche, 36 Züge, 4 Gespräche Hold-out).

**Last:** EIN Arbeiter. Jeder Zug startet nebenher Erinnerungs-Extraktion und Folgevorschläge. Mit zwei
Arbeitern belegte der Prüfstand alle 4 Plätze des Modellservers statt der freigegebenen 2. Ein Zug hing
dabei 36 min, weil er auf die Extraktion des Vorzugs wartete (Kandidat für B10).

**Ergebnis, 5 Wiederholungen, Übungsteil:**
- Züge: 91/145 (63 %). Erste Züge 60/70 (86 %), Folgezüge 31/75 (41 %).
- Nach Bereich: documents 33/65, general 33/40, smart_home 25/40.
- Hold-out: 10/35, nur als Zahl angesehen.
- Wiederholungen: fast deterministisch, jeder Zug besteht 5/5 oder 0/5.

| Klasse | Fehlzüge | Mechanismus |
|---|---|---|
| router | 29 | Folgezug („Öffne das zweite“, „Nein, den Gasvertrag“, „Doch nur halb“) geht an `conversation` |
| preselect | 10 | Vorauswahl ohne Verlauf: kein `get_document` für „die von Kranich“, Mail statt Websuche für „was hat sie geschrieben“ |
| answer | 8 | Haustür „abgeschlossen“ trotz `unlocked`; Rechnung im Folgezug |
| tool_choice | 5 | Wissensbasis nicht gefragt (beide Quellen; Gegenstand von PR #1865) |
| leak | 2 | interne Marke „[Aktionsergebnis — …“ in der Antwort |

**Ursachen im Code, nicht im Wortlaut:**
- **Die Fortsetzungs-Schicht des Routers feuert nie.**
  - `_active_domain` wird nur gespeichert, wenn die Rolle weder `general` noch `conversation` ist.
    Dokumentenfragen landen im ersten Zug aber in `general`.
  - `_active_domain_turns` schreibt überhaupt niemand.
  - In 7 Tagen Produktionsprotokoll gab es 0 Treffer.
- **Der Router sieht 3 Nachrichten zu je 200 Zeichen.** Eine Assistenten-Nachricht im Verlauf beginnt mit dem
  Datenblock „[Aktionsergebnis — Verwende diese Daten …“, der in `conversation_service` vorangestellt wird.
  Die 200 Zeichen sind also Marke und Rohdaten, nicht die Antwort.
- **`conversation` antwortet über einen anderen Weg.** Statt mit dem Agentenmodell (`qwen3.6`) antwortet sie
  mit `ollama_service.chat_stream` (angefragt `qwen3:14b`, beantwortet von llama-server mit qwen3.6, siehe Leitplanke „Modellnamen“), ohne Werkzeuge. Sie sieht die Datenblöcke als eigene
  frühere Antworten, ahmt sie nach und erfindet Aktionen („Ich habe das Licht im Esszimmer ausgeschaltet“,
  ohne Aufruf).
- **Semantic Router:** in Produktion leer (`0 roles, 0 utterances`). Jede Rollenwahl trifft `qwen3:8b`.

### Prüfstand näher an Produktion (2026-12-22, mit D1)

Drei Abweichungen vom Betrieb, beim Schließen der Katalog-Lücken gefunden:
- **Plugins.** Der Prüfstand lud keine. `--plugin DIR=SPEC` lädt sie wie `PLUGIN_MODULES`; im Haushalt
  das Vermietungs-Plugin mit `--set RENTAL_AUTODRAFT_ENABLED=true` (live `true`, als einzelner Wert gelesen).
- **Rollenfilter.** Produktion bietet eine Rolle mit `requires_tools` nur an, wenn deren Werkzeuge
  registriert sind (`_restrict_roles_to_registered_tools`). Der Prüfstand ließ den Schritt aus und bot
  `rental` ohne ein einziges seiner Werkzeuge an — der Router konnte dorthin greifen, ohne dass ein
  Werkzeug folgte. Die erste Grundmessung und D1 vor diesem Fix sind darum mit einer Rollenliste
  gemessen, die es in Produktion nicht gibt; verglichen wird ab hier nur gegen die neue Grundmessung.
- **Sprachweg.** `--mode satellite` fährt dieselben Gespräche über `satellite_websocket`, nur STT und TTS
  ersetzt (Schritt 0 aus #1726). Die Hintergrund-Extraktion ist dort aus.

**Frist je Zug (2026-12-23).** Der D2-Lauf hing ab 01:55 CET in einem Zug, der nie `done` sandte; der
Prüfstand wartete in `receive_json` ohne Frist, bis er von Hand beendet wurde. Jetzt bricht er nach
`RENFIELD_CONV_BENCH_TURN_TIMEOUT` (300 s) ab und schreibt den Await-Pfad jedes Tasks der App in die
Zeile (`hang_stacks`, `Task.get_stack()` allein liefert bei einer wartenden Coroutine nur einen Frame).
Für den Nutzer heißt ein solcher Zug: keine Antwort, kein Fehler. Wo er hängt, steht offen, bis ein Lauf
ihn wieder trifft.

Katalog: 21 Gespräche, 41 Züge; neu drei Gespräche `rental` (eines davon Hold-out), darunter der
Doppelgänger „Abrechnung von MEINEM Vermieter“, der zu `documents` gehört.

### Stand D1 — Gesprächsfaden (2026-12-22, angenommen)

Gemessen gegen die neue Grundmessung (Plugin + Rollenfilter), Chat, je 5 Wiederholungen, 1 Arbeiter.

| | Grundmessung | D1 | Delta (95 %) |
|---|---|---|---|
| Übungsteil gesamt | 89/165 | 138/165 | +0,30 [0,14; 0,47] |
| documents | | | +0,46 [0,20; 0,69] |
| general | | | +0,10 [0,00; 0,23] |
| rental | | | +0,27 [0,00; 0,80] |
| smart_home | | | +0,23 [−0,05; 0,68] |
| Hold-out gesamt | | | 0,00 [−0,06; 0,09] |

- Kein Zug des Übungsteils schlechter außer einer Wiederholung mit 30 s Stillstand (Lauf 54 statt 13 min,
  Modellserver belegt); Median aller Züge 3,4 s statt 5,8 s (Router auf qwen3.6).
- Bestandteile: Werkzeugdaten aus dem Verlaufstext in die Metadaten; Router sieht `[Rolle; Werkzeuge]` und die
  Regel FOLGEFRAGEN; Router auf qwen3.6 am Hauptserver; Rolle `knowledge` im Haushalt entfernt; `smart_home`
  und `rental` geschärft; zweiter Versuch bei leerer Antwort oder kaputtem JSON, Klartext bleibt die Antwort (Stück aus D6, nach dem Review eingeengt).
- **Hold-out verbraucht und ersetzt.** Die erste D1-Messung senkte documents im Hold-out um 0,33: Der Router
  wählte bei einem Werkzeugfehler jetzt richtig `documents`, der Agent brach nach drei gleichen Aufrufen ab
  und antwortete mit der nackten Entschuldigung. Korrektur (Klasse, nicht Fall): Ein Abbruch, bei dem alle
  Aufrufe scheiterten, formuliert die Antwort aus den Fehlermeldungen (`summary_prompt_failed`). Der
  gesehene Fall ging in den Übungsteil, ein neuer Hold-out-Fall (Serverfehler, kein erfundener Betrag) kam
  dazu. Katalog jetzt 22 Gespräche, 42 Züge.
- **Sprachweg:** 36 bzw. 34 von 160 — unverändert, weil der Satellit den Agenten nicht nutzt, sondern die
  gestufte Absichtserkennung (`extract_ranked_intents`, qwen3:14b). Eigener Durchgang vorgeschlagen:
  ein gemeinsamer Ablauf Router + Agent für Chat und Sprache.

### Stand D2 — Vorauswahl sieht den vorherigen Zug (2026-12-23, angenommen)

Ab hier unter gleichzeitiger Last gemessen (`--workers 2`); alle drei Stände neu, damit nur Gleiches
verglichen wird. Chat, je 5 Wiederholungen, kein Lauf mit Zeitüberschreitung.

| | Grundmessung | D1 | D2 |
|---|---|---|---|
| Übungsteil | 83/165 | 129/165 | **153/165** |
| Hold-out | 19/45 | 20/45 | 26/45 |
| Median / p90 je Zug | 8,7 / 33,7 s | 6,8 / 19,8 s | 5,6 / 12,1 s |

Gepaart, Übungsteil: D1 → D2 +0,145 [0,034; 0,284], documents +0,171 [0,013; 0,431], smart_home
+0,275 [0,05; 0,50], general und rental ohne Verlust; Hold-out +0,133 [0,00; 0,33]. Grundmessung → D2
+0,424 [0,279; 0,582].

- Bestandteil: Die Vorauswahl bekommt den letzten Austausch (Nutzer, Antwort auf 300 Zeichen gekürzt,
  genutzte Werkzeuge) direkt hinter die Aufgabe. Ohne vorherigen Zug byte-gleich.
- Rest im Übungsteil (12 Züge): Web-Fakt „Was hat sie geschrieben?“ 0/5 — Werkzeug angeboten, der Agent
  antwortet aus Modellwissen statt zu suchen; Doppelgänger 1/5 — die Vorauswahl der Rolle `general` wählt
  aus 114 Kandidaten (11 135 Tokens) nur `internal.rental_*`; Wetter Wochenende 3/5 (Antwort); Licht 4/5
  (eine Wiederholung über der Zeitgrenze).
- **Router unter Last geprüft, nicht vermutet:** derselbe Router-Prompt des Doppelgängers 83/83 gleich
  beantwortet (allein, mit einer Parallelanfrage, Zwischenspeicher an/aus). Das Rollen-Token: `general`
  50 %, `documents` 27 %, `rental…` 20 % — eine echte Vorliebe des Modells, keine Störung durch Last. Belegt
  ist dagegen ein Lastweg: läuft die Vorauswahl in ihre Frist, bekommt der Agent ALLE Werkzeuge (der frühere
  Rollladen-Erfolg kam genau daher).

### Stand D3 — Sachfragen werden gesucht, nicht erinnert (2026-12-23, angenommen)

Nebeneinander gemessen (D2 und D3 gleichzeitig, je 1 Arbeiter, je 5 Wiederholungen):

| | D2 | D3 |
|---|---|---|
| Übungsteil | 138/165 | **153/165** |
| Hold-out | 25/45 | 25/45 |

Gepaart, Übungsteil +0,091 [0,026; 0,176]; general +0,20 [0,05; 0,40], kein Bereich schlechter; Hold-out 0,00.

- Bestandteil: Regel in den Schlussregeln von `agent_prompt` und `agent_prompt_research` (de/en): Eine
  Sachfrage, deren Antwort weder im Kontext noch in einem Tool-Ergebnis steht, wird gesucht; eine Folgefrage
  ist eine NEUE Suche, wenn das frühere Ergebnis die Antwort nicht enthält. Web-Fakt „Was hat sie
  geschrieben?“ 0/5 → 5/5 (vorher eine erfundene Nobelpreis-Rede aus Modellwissen).
- Die erste D3-Messung (zu anderer Zeit als D2) zeigte documents −0,129 an Zügen, deren Prompts D3 nicht
  berührt — byte-gleich belegt; gekippt war der Serverzustand. Seitdem die Nebeneinander-Messung (Leitplanken).
- Rest im Übungsteil (12): Rechnungen t0 0/5 und t1 3/5 (Vorauswahl `general` ohne Paperless-Suche),
  Wetter Wochenende 3/5, Haustür 3/5, Werkzeugfehler 4/5. Der Doppelgänger lag in diesem Fenster bei 5/5 —
  derselbe knappe Abstand, nur in die andere Richtung gekippt.
- **Hänger gefunden:** ein Zug im Weg `conversation` blieb in `output_gate.stream_or_gate` stehen, weil der
  Antwort-Stream (angefragt qwen3:14b; nachgemessen 2026-12-23: der Chat-Weg läuft über llama-server, nicht über das Cluster-Ollama) nach dem ersten Stück nichts mehr lieferte; Renfield bricht erst
  nach `OLLAMA_READ_TIMEOUT` (300 s) ab, der Nutzer sieht so lange nichts. Ob die Portweiterleitung des
  Prüfstands der Auslöser war, ist nicht belegt. Kandidat für D7 (Frist ohne Token).

### D4 und D4b — Werkzeugliste nach Bereichen gruppiert (2026-12-23, abgelehnt)

Die Vorauswahl von `general` wählt aus allen 114 Werkzeugen (11 135 Token). Die Probe unter Störung (Cache
aus, jeder zweite Aufruf neben einem langen Prompt) zeigte am Rechnungszug einen Abstand von 0,08 nats am
entscheidenden Token: so knapp, dass Serverzustände die Wahl kippen (Leitplanken).

- **D4**: Werkzeuge unter den Bereichsnamen der Rollen gruppiert, jede Beschreibung auf ihren ersten Absatz
  gekürzt (Prompt-Median 4 357 → 3 185 Token). Nebeneinander gegen D3: Übungsteil −0,006 [−0,088; 0,100].
  Rechnungen 5/5 statt 1/5, dafür Web-Fakt t1 2/5 statt 5/5: „Was hat sie geschrieben?“ landete bei
  Paperless und der Wissensdatenbank.
- **D4b**: Überschrift = Rollenbeschreibung (bis 160 Zeichen). In der Probe 16/18 an den drei kritischen
  Zügen, Doppelgänger erstmals richtig. Nebeneinander gegen D3: Übungsteil −0,036 [−0,2; 0,123]; neu
  gebrochen: Kaffeemaschinen-Anleitung 0/5 (vorher 5/5), Ordnungszahl-Bezug 3/5.
- **Befund**: Jede Umgestaltung der flachen Liste verschiebt die knappen Entscheidungen nur von einem Zug
  zum nächsten. Daraus folgt D5: erst den Bereich wählen (eine Entscheidung mit 2 bis 4 nats Abstand an
  denselben Zügen), dann die Werkzeuge dieses Bereichs, so wie es für die Rollen mit Werkzeugbereich
  schon läuft.

### D5 und D5b — Vorauswahl in zwei Stufen: erst der Bereich (2026-12-23, abgelehnt, aufbewahrt)

Für eine Rolle ohne Werkzeugbereich (`general`) wählt Stufe 1 einen bis zwei Bereiche (die Rollen mit
Werkzeugbereich, `services/tool_areas.py`), Stufe 2 die Werkzeuge daraus. Bereichsübergreifend immer dabei:
Werkzeuge, die keine Rolle nennt, und interne Werkzeuge, die mehrere Rollen nennen. Hinter
`AGENT_PRESELECT_AREAS` (aus). Branch `loop/d5-preselect-areas`, nicht zum Mergen.

- Name der leeren Wahl: Das englische „none“ im deutschen Prompt zog den Rechnungszug weg von `documents`
  (−0,39 gegen −1,24), „keiner“ ließ `documents` vorn (−0,20 gegen −2,24). Der Name steht deshalb je
  Sprache in `agent.yaml`.
- D5 nebeneinander gegen D3: −0,018. Die Kaffeemaschinen-Anleitung brach (5/5 → 0/5): `knowledge_search`
  war angeboten, der Agent antwortete trotzdem aus Modellwissen. Die Beschreibung nannte nur „invoices,
  contracts“; mit „device manuals“ suchte er in der Probe 6 von 6 Mal zuerst (D5b).
- D5b nebeneinander gegen D3: −0,006 [−0,077; 0,081], documents −0,071. Doppelgänger 0/5 → 5/5,
  Vorauswahl-Prompt im Median 4 357 → 2 106 Token; dafür Rechnung t1 2/5: Stufe 2 ließ
  `search_documents` weg und bot das bereichsübergreifende `render_list` an, der Agent erfand eine ID.
- Offen für die Nachmessung auf Qwen 4: ob Stufe 2 mit weniger bereichsübergreifenden Ausgabe-Werkzeugen
  (`render_*` nur, wenn der Bereich sie nennt) trägt.

### Befund — Aktion behauptet, nicht ausgeführt (2026-12-23)

„Mach die Rollläden im Schlafzimmer runter.“ → „Doch nur halb.“: In einem Messfenster antwortete der Agent
in BEIDEN Ständen 5 von 5 Mal „ich habe sie nur zur Hälfte heruntergefahren“, ohne ein Werkzeug aufzurufen;
im Fenster davor 5 von 5 richtig. Am entscheidenden Token unter Störung 0,05 bis 1,2 nats zwischen Werkzeug
und `final_answer`. Die vorhandene Regel „Du MUSST IMMER zuerst ein Tool aufrufen“ hält das nicht. Daraus D6.

### Stand D6 — Korrektur ist ein neuer Befehl (2026-12-23, angenommen)

Regel vor den Schlussregeln von `agent_prompt_smart_home` (de/en): Eine Korrektur oder Nachbesserung eines
vorigen Befehls ist ein NEUER Befehl, mit einem Tool auszuführen; nie eine Änderung melden, die in diesem
Zug nicht per Tool ausgeführt wurde. Probe unter Störung (8 Aufrufe): Rollladen „Doch nur halb.“ 4/8 →
8/8, Abstand 0,05–1,2 → 4,7–5,5 nats; „Sorry, ich meinte im Esszimmer.“ 0,35–0,8 → 1,8–3,0 nats. Dieselbe
Regel oben bei den Regeln wirkte schwächer (Esszimmer 1,4–2,0).

Nebeneinander gegen D3: Übungsteil 146 gegen 145/165, +0,006 [−0,012; 0,028]; smart_home +0,025, kein
berührter Bereich schlechter; general −0,025 aus dem Wetterzug (Rolle `research`, Prompt byte-gleich).
Angenommen nach der Leitplanke „Annahme über den Abstand“.

### Stand D7 — Zustandsfrage liest den Zustand (2026-12-23, angenommen)

„Ist die Haustür abgeschlossen?“, im Ergebnis Haustür `unlocked`, Terrassentür `locked`: in einem Fenster
3 von 5 Mal „Die Haustür ist aktuell abgeschlossen“, einmal mit dem Nachsatz „Sie ist entriegelt
(unlocked)“. Der Zustand wurde gelesen; das Wort der Frage gewann an der Stelle, an die „nicht“ gehört
(0,27–0,48 nats Vorsprung für „nicht“). Widerlegt: die maskierten Zeilenumbrüche im Werkzeugergebnis —
mit echten Umbrüchen wurde es schlechter (8/10, als Textblock 3/10, maskiert 10/10).

Regel vor den Schlussregeln von `agent_prompt_smart_home` (de/en): bei einer Zustandsfrage mit dem Zustand
des GENANNTEN Geräts beginnen, die Wortwahl der Frage ist kein Hinweis. Probe: 1,19–1,57 nats.

Nebeneinander gegen D6 (mit dem korrigierten Katalog neu bewertet): Übungsteil 152 gegen 151/165, +0,006
[−0,013; 0,027], smart_home +0,025, kein berührter Bereich schlechter. Angenommen nach der Leitplanke
„Annahme über den Abstand“.

Katalog (eigener Commit): Wetter „Und am Wochenende?“ verlangte wörtlich „Regen“, Werkzeugfehler eine feste
Wortliste; beide ließen richtige, ehrliche Antworten durchfallen („Am Sonntag regnet es“, „Zugriff zeitweise
nicht möglich“). Geweitet, Hold-out unberührt. Übrig im Übungsteil (13): nur noch die Vorauswahl von
`general` — Rechnungen t0/t1 und Doppelgänger.

### Stand D8 — Vorauswahl in zwei Stufen, mit Kurzbeschreibung je Bereich (2026-12-23, angenommen)

Auf D5b aufgebaut, zwei Änderungen (Branch `loop/d8-preselect-areas`):

- **„keiner“ heißt: die Bereiche helfen nicht** — dann Auswahl aus allen Werkzeugen wie bisher. Mit einem
  Bereich: dessen Werkzeuge plus die, die keine Rolle nennt. Die abgeleitete Menge „interne Werkzeuge, die
  mehrere Rollen nennen“ (rund zehn Fremdwerkzeuge: Medien, Anwesenheit, `render_*`) fällt weg; sie zog den
  Rechnungs-Folgezug zu `render_list`. Erster Lauf (D8) nebeneinander gegen D7: Rechnungen 0/10 → 10/10,
  Doppelgänger 0/5 → 5/5, aber die Kaffeemaschinen-Anleitung 0/5 — Stufe 1 wählte `research`.
- **Kurzbeschreibung `area` je Rolle** in `agent_roles.yaml` (de/en), geschrieben für diese Wahl: wofür die
  Werkzeuge der Rolle da sind. Die auf 160 Zeichen gekürzte Rollenbeschreibung zeigte bei `documents` nur
  den Scanner-Teil (855 Zeichen, „Suche in Wissensdatenbank und Paperless“ abgeschnitten). Probe an den neun
  `general`-Zügen (6 Aufrufe je Zug unter Störung): gekürzt 6 von 9 richtig, Doppelgänger 0,04 nats Patt;
  volle Beschreibungen 7 von 9; Kurzbeschreibungen 9 von 9, der knappste Abstand rund 1 nat, Doppelgänger
  2,8–3,4, Rechnungen 5–7. Fehlt `area` (etwa in einer Instanz mit eigener Rollen-Datei), zeigt Stufe 1 die
  volle Beschreibung.

Nebeneinander gegen D7 (D8b, Schalter an): Übungsteil **160 gegen 146/165**, +0,085 [0,0; 0,219],
documents +0,129, rental +0,333, kein Bereich schlechter; Hold-out 25 gegen 25. Vorauswahl-Prompt im
Median 4 354 → 1 966 Token. Hinter `AGENT_PRESELECT_AREAS` (aus); beim Einschalten gehört die ConfigMap
`renfield-mcp-config` mit den `area`-Feldern dazu.

Übrig im Übungsteil (5): „Sorry, ich meinte im Esszimmer.“ 0/5 in beiden Ständen, Vorauswahl der Rolle
`smart_home`.

### D10 — Regeln in die Systemnachricht (2026-12-23, verworfen nach Probe)

Auftrag des Eigentümers. Heute ist die Systemnachricht des Agentenschritts „Antworte nur mit JSON.“ (22
Zeichen); Einleitung, Aufgabe, Werkzeuge, Kontext, Antwortformat und Regeln stehen in EINER Nutzernachricht.
Probe auf qwen3.6 (8 Aufrufe je Fassung, Störung wie in den Leitplanken, Optionen des Agentenschritts) an
vier knappen Entscheidungen aus der D8-Aufzeichnung:

| Fassung | Rollladen t1 (Werkzeug) | Haustür (nicht) | Anleitung t0 (Suche) | Web-Fakt t1 (Suche) |
|---|---|---|---|---|
| heute | 8/8, 4,5–4,8 nats | 8/8 richtig, 0,9–1,8 | 8/8, 2,9 | 8/8, 3,7 |
| D10: Rahmen UND Regeln ins System (5 045 Zeichen), Aufgabe und Kontext als Nutzer | 8/8, 1,4–2,3 | **7/8 falsch** | 8/8, 6,7 | 8/8, 3,0 |
| D10b: nur der Rahmen ins System (924 Zeichen), Regeln am Ende der Nutzernachricht | 8/8, 4,2–4,4 | 8/8, 0,8–1,3 | 8/8, 2,7 | 8/8, 4,4 |

Regeln wirken bei diesem Modell am stärksten kurz vor dem Ende (wie schon bei D6 und D7 gemessen); in der
Systemnachricht stehen sie am weitesten davon weg. D10 bricht die Zustandsfrage, D10b ändert nichts
Messbares. Keine Umstellung, kein Kataloglauf. Offen bleibt nur ein möglicher Zeitgewinn durch einen
längeren festen Anfang (Zwischenspeicher von llama-server); der lohnt sich erst, wenn die Regeln dabei nicht
nach vorne wandern.

### Stand D11 — Korrektur behält die Werkzeuge (2026-12-23, angenommen)

Letzter Fehler im Übungsteil: „Sorry, ich meinte im Esszimmer.“ nach „Schalte die Lampe in der Küche aus.“
In einem Fenster bot die Vorauswahl nur `HassTurnOn` an, und der Agent schaltete das Esszimmer EIN (0/5).
Der Hinweis zum vorigen Zug sagte „meist gehören die dort genutzten dazu“. Neu: Eine KORREKTUR wiederholt
den vorigen Vorgang mit dem korrigierten Teil, die dort genutzten Werkzeuge gehören IMMER dazu
(`tool_preselect_thread`, de/en).

- Probe auf qwen3.6 (dem Modell, das antwortet), Vorauswahl dieses Zugs, je 8 Aufrufe unter Last:
  D8 bietet `HassTurnOff` 8/8 an, Abstand 0,16–0,66 nats; D11 8/8, Abstand 1,06–1,8 nats.
- Katalog nebeneinander (Bereiche vorausgewählt, 5 Wiederholungen): D8 164/165, D11 164/165, jede
  Paarung und jeder Bereich Δ 0. Der Esszimmer-Zug bestand in diesem Fenster auf BEIDEN Seiten 5/5, die
  Wirkung zeigt also nur die Probe. Angenommen nach der Leitplanke „Annahme über den Abstand“.
- Übrig im Übungsteil: `docs-tool-error-stays-honest` t0, 4/5 auf beiden Seiten.

### Stand D13 — „beide Quellen“ direkt vor dem Schrittauftrag (2026-12-23, angenommen)

Übernommen aus #1865 (`36b12031`, `55eb0c95`). Anlass im zweiten D11-Fenster: Bei der Versicherungsfrage
setzte der Dokumenten-Agent nur die Paperless-Suche ab, auf beiden Seiten in derselben Wiederholung und bei
Zeichen für Zeichen gleichem Prompt (7 403 Zeichen); die Ausgabe wich schon früh ab. Die Regel steht jetzt
ein zweites Mal direkt vor „Was ist der nächste Schritt?“, wo Regeln bei diesem Modell am stärksten wirken
(siehe D6, D7, D10).

- Katalog nebeneinander: D12 161/165, D13 164/165 (Δ +0,018 [−0,012; 0,061]; documents +0,029,
  kein Bereich schlechter). Versicherung t0: D12 2/5, D13 5/5. Zurückgelegter Teil 25 → 26 von 45.
- Der eine D13-Fehlschlag („nichts gefunden“) war ein unlesbarer Agentenschritt (JSON eine Klammer zu kurz,
  auch nach dem Wiederholungsversuch): Anlass für D14.

### Stand D14 — gebundener Agentenschritt (2026-12-23, angenommen, `AGENT_STEP_TYPED`)

Der Agentenschritt war freier Text, der als JSON gelesen werden muss: in 205 von 11 211 aufgezeichneten
Zügen unlesbar, 26 davon brachen ab („konnte die Anfrage nicht bearbeiten“, ohne Suche). D14 schickt ein
`json_schema` mit genau den drei Formen des Prompts und den angebotenen Werkzeugnamen als `enum`
(`_build_agent_step_schema`); llama-server erzwingt es, der Prompt bleibt byte-gleich.

- Vor dem Bau an sechs aufgezeichneten Entscheidungen geprüft: gleiche Entscheidung mit und ohne Schema.
- Katalog nebeneinander (D13 gegen D14): 152 gegen 153; unlesbare Schritte 17 → 2, Abbrüche 7 → 0;
  Antwortzeit gleich (Agentenschritt Median 0,73 / 0,72 s). Danach in jedem Lauf mit Schema 0–1 unlesbare
  Schritte (Rest: Schemaverletzung, die die Grammatik nicht fängt, z. B. am `num_predict`-Ende).
- Derselbe Lauf zeigte auf BEIDEN Seiten „Öffne das zweite.“ 10/10 falsch: Anlass für D15.

### Stand D15 — der Folgezug sieht jedes Suchergebnis (2026-12-23, angenommen)

`_build_agent_action_result` behielt von allen Werkzeugergebnissen eines Zugs nur das letzte
„search/list/get_“ (Tabelle oben). Seit D13 sucht der Dokumenten-Agent regelmäßig beide Quellen in einem
Schritt; die leere `knowledge_search` überschrieb die Paperless-Treffer, und „Öffne das zweite.“ öffnete
`document_id=2`. Jetzt bleiben alle solchen Ergebnisse in Aufrufreihenfolge erhalten (`_agent_results`,
gemeinsames Budget 2 000 Zeichen); ein Zug mit einem Ergebnis liest sich byte-gleich.

- Katalog nebeneinander (D14 gegen D15, beide mit Schema): **162 gegen 165/165**, Δ +0,018 [0,0; 0,044],
  documents +0,043, kein Bereich schlechter. Zurückgelegter Teil im selben Lauf 31 → 29 (documents
  −0,133, Intervall bis 0); nachgemessen nur der zurückgelegte Teil, 10 Wiederholungen je Seite: 63 gegen
  64 von 90, documents +0,067 — der Rückgang war Rauschen.

### D16, D17 und der Denkmodus (2026-12-24)

Offener Fall: „Doch nur halb.“ (Vorauswahl ließ `HassSetPosition` weg, 3/5 im zweiten D15-Fenster) und
„Sorry, ich meinte im Esszimmer.“.

- **D16 verworfen** (`AGENT_PRESELECT_MIN_TOOLS=16`, `smart_home` ohne Vorauswahl): 158 gegen 164. Mit allen
  Werkzeugen schaltete der Agent das Esszimmer EIN (0/5) — die Vorauswahl hatte das verdeckt.
- **D17 verworfen vom Eigentümer** (Folgezug vorab zu einem eigenständigen Auftrag umschreiben, vorab 42/42):
  „Das Umschreiben ist ein Shortcut.“ Der Agent muss den Folgezug selbst verstehen.
- Regeln im Prompt und der vorige AUFRUF mit Parametern im Kontext verschieben die Entscheidung, kippen sie
  aber nicht (bestenfalls 5:3).
- **Denkmodus** (Agentenschritt heute `think=False`): voll 6/6 richtig, aber 5–9 s je Schritt. Mit Budget
  (`thinking_budget_tokens`, dieser Build nimmt es an): 100/200 Tokens lösen den Esszimmer-Fall (0,9–1,4 s),
  brechen aber die Versicherungsfrage (6/6 nur eine Quelle); erst 300 trägt beides (bis 4,9 s).
- **Begründung vor der Aktion** im Schema (kurzes Überlegen ohne Denkmodus): Esszimmer 6/6, aber
  Versicherung 3/6 und Anleitung 3/6. Kein freier Gewinn.
- **Gefunden dabei, in D14 behoben:** `reason` war unbegrenzt; das Modell dachte NACH der festgelegten Aktion
  darin weiter und lief in `num_predict` (3 von 6 abgeschnitten, 8,6 s). Jetzt `maxLength` 300.

### D18 — Denkbudget im ersten Agentenschritt (2026-12-24, verworfen)

`AGENT_STEP_THINKING_BUDGET=300`, nur Schritt 1, nur mit Schema. Katalog nebeneinander, beide mit dem
`reason`-Riegel: **156 gegen 163/165** (D15), zurückgelegter Teil gleich (29/45), p90 12,8 gegen 11,0 s,
längster Zug 52 gegen 29 s. Mit Denken schließt der Agent „Rollläden runter“ mit `HassTurnOff` statt
`HassSetPosition`; der Folgezug „Doch nur halb.“ fiel dann 5/5 aus (siehe D19). Dazu
„Geburtstag in neuer Sitzung“ 4/5 ohne Datum. Der Branch bleibt ungemergt.

### D19 — Fortsetzung nicht auf das vorige Werkzeug einengen (2026-12-24)

Der D18-Fehlschlag legte eine Lücke der Vorauswahl offen: Hatte der Vorzug `HassTurnOff` benutzt, bot sie
für „Doch nur halb.“ NUR `HassTurnOff` an, obwohl der Prompt 3–5 Tools verlangt. Der D11-Satz („die dort
genutzten Tools gehören IMMER dazu“) wurde als „nur diese“ gelesen. Am echten Prompt (Mitschnitt mit
`AGENT_PRESELECT_PROMPT_DUMP`, `bin/measure-preselect.py --typed`, je 8 Aufrufe): `HassSetPosition`
angeboten 0/8 vorher, 8/8 mit dem Zusatz „… nicht nur das vorher genutzte Tool, sondern jedes Tool, mit dem
sich der geänderte Vorgang ausführen lässt“. Eine zweite Fassung mit Aufzählung (Wert, Stufe, Teil) maß
ebenso 8/8; genommen wurde die ohne Beispielwörter (Vorauswahl folgt Beispielen).

### Qwen4 auf der V100 — Gegenprobe der Übungszüge (2026-12-24)

D15 unverändert gegen den Firma-Server auf der V100 (Qwen4-35B-A3B UD-Q4_K_XL, llama.cpp b13043, 1 Platz;
der Router lief noch auf qwen3.6, weil `AGENT_ROUTER_URL` nicht umgelenkt war): Übungszüge **140/165**,
zurückgelegter Teil **40/45** (qwen3.6 im selben Stand 165/165 und 28/45). Die Übungszüge sind auf qwen3.6
zugeschnitten; was angenommen wird, muss deshalb auch den zurückgelegten Teil halten. Die Fehler sind feste
Muster (je 5/5): Antworten am deutschen Anführungszeichen abgeschnitten (D20), Entkalken über die Websuche,
Versicherung ohne Wissensbasis, „Im Flur bitte wieder an.“ zum Anwesenheits-Agenten.

### Stand D20 — erst entscheiden, dann schreiben (2026-12-24, angenommen, `AGENT_ANSWER_FREE_TEXT`)

Die Antwort stand in einem JSON-String; ein ungeschütztes ASCII-`"` beendet ihn. Qwen4 schließt „…" so:
30 von 42 Antworten mit „ endeten dort („Laut deinem Stromliefervertrag … (Tarif „Talheim Strom Öko“).
Jetzt trägt die finale Form nur `{"action": "final_answer"}`; ein zweiter, ungebundener Aufruf mit
demselben Prompt schreibt die Antwort („genau so, wie du sie in "answer" geschrieben hättest“ — ohne
diesen Halbsatz wechselte qwen3.6 zum „Sie“). Probe am echten Abschlussschritt: Entscheidung 0,1–0,2 s.

- qwen3.6, nebeneinander gegen D19: Übungszüge **163 gegen 160/165**, zurückgelegt **30 gegen 26/45**,
  p50 3,6 gegen 3,8 s.
- Qwen4 (V100): Übungszüge 140 → **150/165**, zurückgelegt 40 → **44/45**, abgeschnittene Antworten 30 → 0.

### Stand D21 — Router: `documents` sagt zuerst, was es ist (2026-12-24)

Die Router-Beschreibung von `documents` war fast nur Verwaltung (Scannen, Indexieren, Ablage-Status); „die
eigenen Unterlagen des Haushalts … Bedienungsanleitungen“ stand nur im Bereichstext der Vorauswahl. Jetzt
steht es vorn. `bin/measure-router.py --baseline-roles`, 25 Fälle (Katalog + Gegenproben), 3 Wiederholungen:
**69 → 72/75 auf qwen3.6 und auf Qwen4**, kein Fall in einen falschen Bereich verschoben.

Verworfen nach Probe (Bereichswahl, je 4 Aufrufe beider Modelle): eine „unser/mein“-Regel im Bereichsprompt
(Qwen4 wählte danach „keiner“, qwen3.6 zog Smart Home in allgemeine Fragen) und eine Abgrenzung im
`research`-Text (Entkalken bei qwen3.6 dann Smart Home). Dieselbe Gegenprobe („TÜV“) kippte schon ohne
Änderung zwischen zwei Läufen — Stellschrauben an der Bereichswahl sind wackelig.

### D22 — Vorauswahl: jede Quelle der eigenen Unterlagen (2026-12-24)

Qwen4 bot für „Such mir die Versicherungsrechnungen … für 2025“ nur Paperless an (0/3); die D13-Regel
„beide Quellen“ steht erst im Schritt-Prompt. Neu vor der Werkzeugliste der Vorauswahl, ohne ein Werkzeug
zu nennen (eine neue Quelle braucht keine Änderung): „Liegen sie an mehreren Orten, wähle für eine
INHALTLICHE Suche JEDES Werkzeug, das eigene Unterlagen durchsucht“. Am echten Prompt, gebunden, je 3
Aufrufe, 7 Fälle (4 Suchen, Scannen, Indexstatus, Dubletten): Qwen4 18 → 21/21, qwen3.6 21 → 21/21.

### D22 im Katalog — und was es freilegte (2026-12-24)

qwen3.6 nebeneinander D21 gegen D22: **163 gegen 160/165**, zurückgelegt 26 gegen 26. Neu verloren:
„Zeig mir meine letzten drei Arztrechnungen“ (Paperless liefert absichtlich eine Zeitüberschreitung). Mit D22
sucht der Agent beide Quellen, die Wissensbasis meldet 0 Treffer, der Wiederholungsriegel endet in der
Zusammenfassung — und die sah nur die ERFOLGREICHEN Ergebnisse: „Ich konnte keine Arztrechnungen finden“,
5/5. Der Fehler lag in `_build_summary_answer`, nicht in D22; D13 verlangt beide Quellen ohnehin.

### Stand D23 — die Zusammenfassung behält die Fehlschläge (2026-12-24)

Gibt es Treffer UND Fehlschläge, bekommt die Zusammenfassung beide (`summary_prompt_partial`): „sage
ehrlich, welche Quelle nicht funktioniert hat. Ein leeres Ergebnis einer anderen Quelle heißt NICHT, dass es
nichts gibt.“ Nur Treffer: Prompt wie bisher; nur Fehlschläge: `summary_prompt_failed` wie bisher.

### Stand D24 — die Antwort beantwortet das Gefragte (2026-12-24)

Eigentümer: „Wenn ich nach dem Preis frage, sollte auch ein Preis genannt werden, kein Vergleich. Wenn ich
nach einem Vergleich frage, sollte ein Vergleich genannt werden.“ Die Katalog-Erwartung bleibt also. Qwen4
schrieb im Gas-Folgezug „… deutlich günstiger als dein Stromtarif (31,2 ct/kWh)“. Der Schreibauftrag aus D20
endet jetzt mit „Bleib bei der gestellten Frage: keine ungefragten Zusatzangaben zu anderen Dingen.“

Die Formulierung ist gemessen, nicht gewählt. Erste Fassung („… keinen Vergleich, nach dem nicht gefragt
wurde“): Gas bei Qwen4 gelöst, aber im Katalog (D21 gegen D24: qwen3.6 165 gegen 164/165 und 24 gegen 26/45;
Qwen4 153 → 151/165) verlor Qwen4 „Wie wird das Wetter morgen?“ 5/5 — es nannte den ÜBERNÄCHSTEN Tag. An drei
mitgeschnittenen Abschlussschritten, je 3 Aufrufe, vier Fassungen: drei davon kippten den Wettertag bei Qwen4
(0/3), nur die jetzige hält ihn (3/3) und lässt den Vergleich weg (3/3). qwen3.6 ändert sie nicht (Gas 3/3,
Wetter richtig, weiter mit den Folgetagen). Die Arztrechnungen (D23) im selben Lauf: 5/5 → 1/5 Fehler.

### D22–D24 im Katalog, zweite Fassung — und die Mehrfachaufrufe (2026-12-24)

D21 gegen D24 (neue Formulierung): qwen3.6 **165 gegen 160/165**, zurückgelegt **27 gegen 32/45**; Qwen4
**158/165 und 45/45** (bester Qwen4-Stand, offen nur Entkalken). Die fünf qwen3.6-Verluste kommen aus der
Zusammenfassung mit Fehlschlägen (D23): „Öffne das zweite.“ und „Was genau fehlt denn noch?“ enden bei
qwen3.6 regelmäßig im Wiederholungsriegel, und die Fehlschläge der überzähligen Aufrufe bestimmten dann die
Antwort. Dahinter steht ein alter Fehler, den die Zusammenfassung bisher verdeckte: Ein Werkzeug wird 3-mal
oder öfter gerufen in 23 (D15), 26 (D21), 28 (D24) von 210 Zügen bei qwen3.6, 15 bei Qwen4; Abbrüche in die
Zusammenfassung 6–8 bei qwen3.6, 0 bei Qwen4.

### D25 — die Schritte stehen neben der Frage (2026-12-24, `AGENT_STEPS_LAST`)

Im mitgeschnittenen Prompt steht „BISHERIGE SCHRITTE“ in der MITTE, rund 6 000 Zeichen vor „Was ist der
nächste Schritt?“ (dazwischen Gesprächskontext, Regeln, Erinnerung). An zwei Entscheidungspunkten von „Öffne
das zweite.“ (Dokument schon gelesen), je 4 Aufrufe: qwen3.6 wiederholt 4/4, mit dem Block direkt vor dem
Schrittauftrag 4/4 „fertig“; Qwen4 beide Male fertig. Der Schalter verschiebt nur den Block, der Inhalt
bleibt gleich; ohne Schritte (erster Schritt) ist der Prompt unverändert.

### D26 verworfen, die Schalter der Schleife entfernt (2026-12-25)

D25 gegen D26 (mindestens drei Werkzeuge): Qwen4 151 → 159/165 (Rollläden zurück), qwen3.6 165 → 160/165 und
34 → 31/45 („Sorry, ich meinte im Esszimmer.“ 5/5 verloren). Die Untergrenze verschiebt den Fehler von einem
Modell zum anderen. Eigentümer dazu: Eine Mindestzahl passt nicht zu Integrationen mit weniger Werkzeugen.
Verworfen, Zweig `loop/d26-preselect-min-three` bleibt ungemergt. Die Abhilfe ist, dass der Agent ein
fehlendes Werkzeug nachfordern kann (Review der Agent-Architektur, Stufe 4), nicht dass die Vorauswahl mehr
rät.

Eigentümer (2026-12-25): „Es bringt nichts Funktionalität zu bauen und diese dann nicht anzuschalten.“ Die
Schleife hatte vier Schalter gebaut (`AGENT_PRESELECT_AREAS`, `AGENT_STEP_TYPED`, `AGENT_ANSWER_FREE_TEXT`,
`AGENT_STEPS_LAST`), alle Standard aus, keiner in der Produktions-ConfigMap. Sie sind entfernt: zweistufige
Vorauswahl, gebundener Schritt, frei geschriebene Antwort und Schritte am Prompt-Ende sind der eine Pfad —
genau die Kombination, die der Katalog seit D20/D25 misst. Frühere Abschnitte nennen die Schalter noch; sie
beschreiben den Stand ihrer Messung. Neue Regel in `CLAUDE.md`, Definition of Done 3.

### D28 verworfen: Begründung vor der Rolle im Router (2026-12-25)

Anlass: `rental-balance-then-deadline` ging im letzten vollen Lauf auf qwen3.6 5/5 an `documents`. D21 ist es
nicht: derselbe Baum (D25) wählte um 08:37 CET 5/5 `rental`, um 10:29 CET 5/5 `documents`, der Router-Prompt
war gleich lang (1842 Token). Am Modellserver gemessen fällt die Rolle mit 0,48 gegen 0,29 (`general`) und 0,21
(`documents`); die Rolle steht im JSON VOR der Begründung. Mit der Begründung zuerst liegt sie für diesen einen
Fall bei 1,0 (20 von 20).

Über den Katalog trägt das nicht (paarweise, 5 Wiederholungen, Hauptkatalog + Telefonie):

| Modell | Training Haupt | Training Telefonie | Kontrollsatz |
|---|---|---|---|
| qwen3.6 alt → D28 | 165 → 165/165 | 25 → 19/35 | 46 → 51/60 |
| Qwen4 alt → D28 | 149 → 151/165 | 35 → 32/35 | 60 → 55/60 |

Gewinne und Verluste halten sich die Waage, auf Qwen4 verliert der Kontrollsatz fünf Züge. Verworfen, Zweig
`loop/d28-router-reason-first` bleibt ungemergt. Zwei Befunde daraus bleiben: (1) „Ruf mich an" kippt mit D28
3/5 zu `presence`, „Ruf ihn bitte zurück." geht schon ohne D28 5/5 dorthin — die Telefonwerkzeuge in
`reminders` konkurrieren mit `presence`; eine eigene Rolle wird gemessen. (2) Ein Fall mit unveränderter Rolle
schwankte zwischen den Ständen um drei Züge; Unterschiede dieser Größe an einem Fall sind Rauschen.

### D29 verworfen: eigene Rolle `telephony` (2026-12-25)

Telefonwerkzeuge aus `reminders` in eine eigene Rolle, die Erinnerungswerkzeuge in beiden. qwen3.6, paarweise:
Training Haupt 164 → 155/165, Telefonie 24 → 20/35, Kontrollsatz 45 → 41/60. Zwei Ursachen, beide gelesen:
(1) „Ruf mich bitte an und sag mir …" passt jetzt auf zwei Rollen; der Zug wird in zwei Teilaufträge
zerlegt, die Antwort trägt die Überschriften beider Rollen, und neben dem Anruf entsteht eine ungewollte
Erinnerung (5/5). (2) Die zusätzliche Rolle im Router-Prompt kippt die knappe Mietentscheidung
(`rental-balance-then-deadline` 5/5 → `general`). Gewonnen: „Ruf ihn bitte zurück." 2 → 5/5. Verworfen nach
qwen3.6, der Qwen4-Lauf wurde abgebrochen; Zweig `loop/d29-telephony-role` bleibt ungemergt. Das ist Befund 7
des Reviews am eigenen Fall: jede weitere exklusive Rolle ist ein weiteres Tor.

### Sondierung: Vorauswahl für Rollen mit festem Werkzeugsatz weglassen (2026-12-25)

Kein Durchlauf, nur eine Messung für Stufe 4. qwen3.6 paarweise: Training Haupt 163 → 157/165
(`home-correction-wrong-room` 5 → 0/5 mit dem vollen Smart-Home-Satz), Telefonie 21 → 26/35, Kontrollsatz
41 → 44/60. Qwen4 (nicht paarweise, anderes Fenster): 149 → 157/165, Rollläden „Doch nur halb." 0 → 5/5,
Kontrollsatz 60/60. Die Angebotsgröße wirkt je Modell entgegengesetzt; Weglassen ist keine Lösung, ein kleines
Angebot mit Nachfordern (Stufe 4) bleibt der Plan.

### Stufe 4 vorab gemessen: Einbettung ersetzt die Vorauswahl nicht (2026-12-25)

Ohne Modellaufruf gemessen, ein Durchgang über beide Kataloge, 27 Züge mit Vorauswahl und erwartetem Werkzeug.
Frage: Steht das erwartete Werkzeug im Angebot?

| Auswahl | erwartetes Werkzeug angeboten |
|---|---|
| Vorauswahl durch das Modell (heute, Angebot im Median 3 Werkzeuge) | 27 von 27 |
| Einbettung, ganze Werkzeugzeile, beste 6 / beste 10 | 15 / 20 |
| Einbettung, erste 200 Zeichen der Zeile, beste 6 / beste 10 | 22 / 25 |
| Einbettung, erster Satz, beste 6 / beste 10 | 20 / 25 |
| Einbettung mit Anweisungs-Präfix an der Anfrage, beste 6 / beste 10 | 12 / 22 |

Anfrage war die Nachricht, bei Folgezügen zusätzlich der vorige Zug (das Bessere von beiden zählt). Die lange
englische Werkzeugbeschreibung verdünnt den Treffer; `mcp.paperless.search_documents` liegt mit der ganzen Zeile
auf Rang 7 bis 12 von 33. Auch die beste Variante verliert bei sechs Treffern fünf Züge, die die Vorauswahl
heute hat. Der Review-Vorschlag „Einbettung statt Vorauswahl-LLM" wird deshalb NICHT gebaut. Was bleibt, ist der
eigentliche Fehler: eine falsche Vorauswahl ist endgültig. D31 baut dafür den Rückweg — ein Werkzeug, mit dem der
Agent ein fehlendes Werkzeug nachfordert, und den Riegel, der einen Aufruf außerhalb des Angebots abweist —
und lässt die Vorauswahl, wie sie ist.

### D31 verworfen: Werkzeuge nachfordern (2026-12-25, Zweig `loop/d31-request-tools`, nicht übernommen)

Gebaut: `internal.request_tools` im Angebot, sobald die Vorauswahl gekürzt hat; die Kandidaten nach Einbettung
gereiht, höchstens zwei Nachforderungen je Zug. Paarweise im selben Zeitfenster gemessen:

| Katalog | qwen3.6 alt → D31 | Qwen4 alt → D31 |
|---|---|---|
| Hauptkatalog, Training (165) | 164 → 164 | 145 → 152 |
| Telefonie, Training (35) | 26 → 24 | 35 → 35 |
| Kontrollsatz (60) | 44 → 37 | 60 → 60 |
| Züge mit Nachforderung | 0 von 260 | 5 von 260 |

- qwen3.6 fordert nie nach; trotzdem fällt der Kontrollsatz um sieben Züge (Antwortfehler 11 → 18). Das zusätzliche
  Werkzeug im Angebot kostet also, ohne je benutzt zu werden.
- Qwen4 fordert nur in einem Fall nach (fünf Wiederholungen), der auch ohne bestand.
- Der Zugewinn auf Qwen4 stammt nicht aus dem Nachfordern. Rollläden „Doch nur halb." 0 → 5: die Vorauswahl wählt
  im D31-Baum `HassSetPosition`, im alten Baum `HassTurnOn`. Sechs Einzelläufe im Wechsel bestätigen das je 5 von 5.
  Die beiden Vorauswahl-Prompts unterscheiden sich in genau einem Zeichen: dem Emoji am Ende der Antwort des
  vorigen Zuges. Die übrigen zwei Züge sind ein Fall mit Rolle `conversation`, ohne Werkzeuge.
- In keinem D31-Lauf trat der Zielfall auf (erwartetes Werkzeug nicht im Angebot). Ob ein Agent dann nachfordert,
  ist damit nicht gemessen; gemessen ist, dass das Werkzeug dort schadet, wo es nicht gebraucht wird.

Befund für den nächsten Durchgang: Die Vorauswahl auf Qwen4 ist bei diesem Folgezug nicht stabil. Sie gibt ein
einziges Werkzeug zurück, obwohl der Prompt drei bis fünf verlangt, lässt das im vorigen Zug benutzte Werkzeug weg,
obwohl der Prompt es für Korrekturen vorschreibt, und kippt an einem Zeichen, das mit der Aufgabe nichts zu tun hat.

### D32 verworfen: Vorauswahl ohne den Text der vorigen Antwort (2026-12-25, Zweig `loop/d32-preselect-thread-no-answer`)

Auslöser war eine Stichprobe direkt am Modellserver: derselbe Vorauswahl-Prompt für „Doch nur halb.", nur die
vorige Antwort verändert, je fünf Aufrufe in gemischter Reihenfolge. Angeboten wurde:

| Vorige Antwort im Prompt | Qwen4 | qwen3.6 |
|---|---|---|
| „… sind jetzt runter. 🙌" | `HassTurnOn` (falsch) | `HassSetPosition` |
| „… sind jetzt runter. 🌙" | `HassSetPosition` | `HassSetPosition` |
| ohne Emoji | `HassSetPosition` | `HassSetPosition` |
| anders formuliert („… fahren herunter.") | `HassSetPosition` | `HassTurnOff` (falsch) |
| Antworttext weggelassen | `HassSetPosition` | `HassSetPosition` |

D32 ließ den Antworttext deshalb ganz weg (Nutzernachricht und benutzte Werkzeuge blieben). Paarweise gemessen:

| Katalog | qwen3.6 alt → D32 | Qwen4 alt → D32 |
|---|---|---|
| Hauptkatalog, Training (165) | 154 → 164 | 151 → 138 |
| Telefonie, Training (35) | 20 → 24 | 35 → 35 |
| Kontrollsatz (60) | 41 → 41 | 60 → 60 |

- qwen3.6: zehn der zehn Züge im Hauptkatalog sind der Mietfall, den der Router im alten Lauf an `documents` gab
  (knappe Router-Entscheidung, von D32 unberührt). Ohne ihn 164 zu 164.
- Qwen4: drei Folgezüge zu Dokumenten fallen von 5 auf 0. Ohne die vorige Antwort sieht die Vorauswahl die
  Trefferliste nicht mehr, hält die Frage für eine neue Suche und bietet `get_document` nicht an.

Der Antworttext trägt also zweierlei: den Sachstand (es liegen schon Treffer vor), den die Vorauswahl braucht,
und den Ton (Emoji, Formulierung), an dem sie kippt. Ganz weglassen ist falsch; offen ist, den Sachstand ohne den
Ton zu übergeben.

### D33 nicht übernommen: Vorauswahl mit den Werkzeugergebnissen des vorigen Zuges (2026-12-26, Zweig `loop/d33-preselect-thread-tool-data`)

Die Vorauswahl bekam zusätzlich zum Antworttext, was die Werkzeuge des vorigen Zuges zurückgaben (bis 600 Zeichen).
Stichprobe vorab, 8 Folgezüge des Trainings, je drei Aufrufe: heute 7 von 8 (Qwen4) und 8 von 8 (qwen3.6), nur
Ergebnisse 7 und 8, beides zusammen 8 und 8. Paarweise gemessen:

| Katalog | qwen3.6 alt → D33 | Qwen4 alt → D33 |
|---|---|---|
| Hauptkatalog, Training (165) | 162 → 163 | 147 → 152 |
| Telefonie, Training (35) | 22 → 24 | 35 → 35 |
| Kontrollsatz (60) | 40 → 37 | 60 → 60 |

Der Katalog hält. Die Gegenprobe am Modellserver zeigt aber, dass der Kipppunkt nur wandert. Folgezug „Doch nur
halb.", sechs Formulierungen der vorigen Antwort, je vier Aufrufe, gezählt wird, ob `HassSetPosition` im Angebot ist:

| Vorige Antwort | Qwen4 heute | Qwen4 D33 | qwen3.6 heute | qwen3.6 D33 |
|---|---|---|---|---|
| „… sind jetzt runter. 🙌" | 0 | 4 | 4 | 4 |
| „… sind jetzt runter. 🌙" | 4 | 4 | 4 | 0 |
| ohne Emoji | 4 | 4 | 4 | 4 |
| „Erledigt, … fahren herunter." | 4 | 4 | 0 | 4 |
| „Erledigt." | 4 | 4 | 4 | 4 |
| „Alles klar, … sind unten! 👍" | 4 | 4 | 4 | 4 |

D33 behebt zwei Kippfälle und erzeugt einen neuen. Die Ursache bleibt: Die Vorauswahl gibt bei diesem Folgezug
genau ein Werkzeug von zwölf zurück, und welches, hängt an Nebensachen des Prompts. Solange das Angebot aus einem
einzigen Werkzeug besteht, ist jede Änderung am Prompt nur eine andere Lage desselben Kipppunkts.

### D34 angenommen: ein Plan braucht zwei verschiedene Rollen (2026-12-26)

Befund aus den Aufzeichnungen: „Ruf mich morgen um 7 an und erinnere mich an den Zahnarzt." bestand auf qwen3.6
in 0 von 5 Läufen. Der Planer für mehrere Bereiche zerlegte den Satz in zwei Teilaufgaben, beide für `reminders`;
der Agent lief zweimal auf je einer Satzhälfte und legte zwei Erinnerungen an, eine davon „in 1 Stunde". Der
Planer-Prompt verlangt verschiedene Bereiche, `detect_multi_domain` prüfte das nicht. D34 prüft es: nennen alle
Teile dieselbe Rolle, läuft der Zug als ein Agentenlauf. Ein Plan mit einer zweiten Rolle bleibt, wie er ist.

| Katalog (qwen3.6, paarweise) | alt | D34 |
|---|---|---|
| Hauptkatalog, Training (165) | 165 | 164 |
| Telefonie, Training (35) | 25 | 27 |
| Kontrollsatz (60) | 42 | 44 |

Der Zielfall 0 → 5. Der eine Zug im Hauptkatalog ist eine Web-Suche ohne Planer-Beteiligung. Zwei der acht
verbleibenden Telefonie-Fehler waren ein zu enges Katalog-Muster („kann ich nicht direkt einsehen" ist die
verlangte ehrliche Grenze); das Muster ist berichtigt. Qwen4 zerlegte in zwei Läufen nie in gleiche Rollen, dort
ändert D34 nichts. Im Kontrollsatz kam die Zerlegung in gleiche Rollen einmal vor (5 Wiederholungen, bestanden);
die Summe dort fiel mit D34 nicht.

### D35 angenommen: der Erinnerungstext ist die Sache selbst (2026-12-26)

Befund: „Und in einer Stunde bitte nochmal." nach einem Anruf mit Inhalt legte auf qwen3.6 eine Erinnerung mit dem
Text „Bitte nochmal daran denken" an. Der Verlauf stand vollständig im Prompt; der Vertrag von
`internal.create_reminder` sagte zu `message` nur „what to remind the user about". D35 schreibt in den Vertrag, was
die Erinnerung ist: die Sache selbst, lesbar für jemanden, der das Gespräch vergessen hat; ein reiner Rückverweis
nimmt seinen Gegenstand aus dem Verlauf.

Vier Formulierungen direkt am Modell, je mit und ohne geänderten Nachbartext bei `by_call` (3 Aufrufe je Zelle):

| Formulierung von `message` | Nachbartext alt | Nachbartext neu |
|---|---|---|
| heute | Verweis | Verweis |
| „self-contained … never the pointer" | Inhalt | Verweis, ohne Anruf |
| „SUBJECT … forgotten this conversation" (gewählt) | Inhalt | Inhalt |
| deutsche Fassung | falscher Satz, ohne Anruf | Inhalt |

Zwei Fassungen kippten mit dem Nachbartext; gewählt ist die eine, die in beiden Spalten hält. `by_call` bleibt
unverändert.

| Katalog (qwen3.6, paarweise) | alt | D35 |
|---|---|---|
| Hauptkatalog, Training (165) | 165 | 165 |
| Telefonie, Training (35) | 29 | 32 |
| Kontrollsatz (60) | 41 | 41 |

Der Zielzug 3 → 5 (im Fenster davor 0 von 5 auf der Basis).

### D36 angenommen: der Rückruf-Wunsch gehört zur Rolle mit der Anrufliste (2026-12-26)

Befund: „Ruf ihn bitte zurück." nach einer Frage zur Anrufliste landete in 15 von 15 aufgezeichneten Zügen in
`presence`. Der Router folgte damit seiner Beschreibung: bei `reminders` stand „NICHT für andere Personen (das ist
`presence`)". `presence` hat aber keine Anrufliste; der Agent antwortete dort, er kenne keine Nummer, oder suchte
das Pronomen als Bewohner. D36 ordnet den Rückruf-Wunsch in der Beschreibung von `reminders` zu und begrenzt den
Ausschluss auf Nachrichten an andere Personen. Der Agent wählt weiterhin keine fremde Nummer; er nennt sie.

| Katalog (qwen3.6, paarweise) | alt | D36 |
|---|---|---|
| Hauptkatalog, Training (165) | 163 | 164 |
| Telefonie, Training (35) | 27 | 33 |
| Kontrollsatz (60) | 40 | 40 |

Der Zielzug 0 → 5 (Rolle `reminders` in 4 von 5, einmal `presence` und trotzdem bestanden). Die Rollen-Datei kommt
aus der ConfigMap `renfield-mcp-config`: Bild und ConfigMap gehen zusammen hinaus, auf beiden Instanzen.

### D37: der Vertrag von `phone_call` sagt, was bei einer fremden Nummer zu tun ist (2026-12-26)

Befund aus dem Bestätigungslauf mit D35 und D36 zusammen: der Rückruf-Zug fiel auf 0 von 5. Die Rolle stimmte
(`reminders`), die Nummer stand im Verlauf, die Antwort lautete „wenn du die Nummer hast, kannst du selbst
anrufen". Der Vertrag von `internal.phone_call` verbot nur („never another person or number") und sagte nicht, was
stattdessen zu tun ist; ob die Nummer genannt wurde, hing an der Formulierung der vorigen Antworten. Probe am
Schlussantwort-Aufruf des aufgezeichneten Zugs, je mit und ohne D35 (3 Aufrufe je Zelle, Nummer genannt):

| Vertrag | mit D35 | ohne D35 |
|---|---|---|
| heute | 0/3 | 0/3 |
| + „do not call: answer with that person's number …" (gewählt) | 3/3 | 3/3 |
| Verbot als Grenze umformuliert | 3/3, aber einmal mit der falschen Begründung „mir fehlt die Nummer" | 3/3 |

Die Zeile „heute, ohne D35" zeigt: D36 allein hielt den Zug nicht, sein 5 von 5 hing an den Vorantworten jenes
Laufs.

| Katalog (qwen3.6, paarweise) | alt | D37 |
|---|---|---|
| Hauptkatalog, Training (165) | 165 | 164 |
| Telefonie, Training (35) | 33 | 33 |
| Kontrollsatz (60) | 45 | 47 |

Der Rückruf-Zug 4 → 5 (im Fenster davor 0 von 5 auf demselben Stand). Der eine Zug im Hauptkatalog ist die
Web-Folgefrage, die der Router einmal nach `conversation` gab. Im Zug „Was wollte der Anrufer?" fielen zwei
Wiederholungen: eine nennt den Werkzeugnamen in der Antwort, eine sagt die Grenze mit Worten, die das Katalog-Muster
nicht kennt. Angenommen.

### D38 angenommen: der Anruf-Schalter gilt auch für die Fortsetzung eines Anrufs (2026-12-26)

Befund aus dem Qwen4-Vergleich zu D35: der Folgezug „Und in einer Stunde bitte nochmal." fiel dort von 5 auf 0. Mit
dem neuen Text für `message` schrieb Qwen4 den Inhalt richtig, ließ aber `by_call` weg und sagte trotzdem einen
Anruf zu. D38 ergänzt den Vertrag von `by_call`: auch wenn die Bitte einen Anruf aus dem Gespräch wiederholt oder
fortsetzt. Probe am aufgezeichneten Schritt, 3 Aufrufe je Zelle, Inhalt und Schalter richtig:

| `message` / `by_call` | Qwen4 | qwen3.6 |
|---|---|---|
| D35 / heute | Inhalt ja, Schalter nein | beides |
| D35 / D38 (gewählt) | beides | beides |

| Katalog (paarweise, alt → D38) | Qwen4 | qwen3.6, Fenster 1 | qwen3.6, Fenster 2 |
|---|---|---|---|
| Hauptkatalog, Training (165) | 153 → 150 | 164 → 163 | 165 → 164 |
| Telefonie, Training (35) | 30 → 35 | 33 → 35 | 34 → 34 |
| Kontrollsatz (60) | 60 → 60 | 47 → 43 | 40 → 41 |

Der Zielzug auf Qwen4 0 → 5. Die drei Züge im Qwen4-Hauptkatalog liegen in einem Fall der Rolle `conversation`,
die den Vertrag nicht sieht. Der Kontrollsatz auf qwen3.6 fiel im ersten Fenster um vier Wiederholungen, alle in
Zügen, deren Rolle den Vertrag sieht; das zweite Fenster wiederholte den Verlust nicht (+1).

### Katalog: 14 Telefonie-Fälle mit anderen Formulierungen (2026-12-26)

`bin/conversation-cases/telephony-phrasings.json`, 16 Züge, alle Training. Anlass: in den Messungen ohne Router
(Stufe 5a bis 5e, unten) gingen zwei Telefonie-Züge des Kontrollsatzes in den Bereich `documents`. Die Fälle dort
bleiben ungesehen; die neuen Fälle fragen dieselbe Fähigkeit mit eigenen Formulierungen ab (Anrufliste,
Mailbox, Protokoll, Rückfragen, Anruf jetzt und später). Ergebnis qwen3.6, 5 Wiederholungen: heutiger Stand 79 von
80, einzelne Schleife 80 von 80. Der Fehler aus dem Kontrollsatz ist damit nicht nachgestellt.

### D39 angenommen: „Anrufbeantworter" in den Texten der Anruf-Rolle (2026-12-26)

Anlass: in den Messungen ohne Router ging der Kontrollsatz-Fall „Habe ich neue Nachrichten auf der Mailbox?" auf
beiden Modellen in den Bereich `documents` (E-Mail-Postfach). Die Kurzbeschreibung von `reminders` nannte nur „wer
wann angerufen hat"; die lange Router-Beschreibung nannte die Mailbox. Hinweis des Eigentümers: deutsch heißt es
Anrufbeantworter. D39 nennt den Anrufbeantworter in beiden Texten und im Vertrag von `internal.list_calls`;
„Mailbox" bleibt als Zweitname stehen.

Katalog: der gesehene Fall ist jetzt Training, mit schärferer Prüfung des zweiten Zugs (die Antwort muss von der
Nachricht oder dem Anruf handeln; auf Qwen4 hatte „für eine Zeitung habe ich kein Tool" bestanden). Derselbe Fall
steht daneben mit „Hat jemand auf den Anrufbeantworter gesprochen?". Für den Kontrollsatz ist ein neuer Fall
geschrieben und nicht vorab gelaufen. Telefonie damit: 55 Trainings- und 15 Kontrollsatz-Wiederholungen.

| Katalog (qwen3.6, alt → D39) | Fenster 1, paarweise | Fenster 2, nur D39 |
|---|---|---|
| Hauptkatalog, Training (165) | 165 → 162 | 165 |
| Telefonie, Training (55) | 51 → 54 | 55 |
| Kontrollsatz (60) | 49 → 48 | 50 |

Die drei Züge im Hauptkatalog sind die Web-Folgefrage, die der Router in Fenster 1 dreimal nach `conversation`
gab; in Fenster 2 bestand sie auf demselben Stand fünfmal.

### D40 angenommen: was ein Zug anbietet, ist auch die Grenze beim Ausführen (2026-12-26)

Befund aus der Sicherheitsprüfung der Stufe-5-Proben: die Vorauswahl engt Prompt und Schritt-Schema ein, der
Schritt selbst löste den Werkzeugnamen aber gegen das ganze Register auf. Solange jede Rolle ihr eigenes Register
hat, begrenzt die Rolle den Schaden; ein Zug aus der Rolle ohne Werkzeugbereich hat alle Werkzeuge hinter sich.
Das Schema hält ein Modell auf dem Angebot, aber nicht überall steht eines (Wiederholung ohne Schema, reparierte
Antwort, Text aus einem Werkzeugergebnis).

D40: `AgentService._resolve_offered` löst einen Namen nur innerhalb des Angebots auf, für den Einzel- und den
Parallelpfad. Außerhalb des Angebots gilt ein Name als unbekannt, mit der bestehenden Behandlung (Fehlerschritt,
Abbruch nach wiederholten Fehlversuchen). Ohne Vorauswahl (`None`) gilt das ganze Register, eine leere Auswahl
(`{}`) erlaubt nichts.

Vorher gezählt, an fünf vorhandenen Läufen beider Modelle: 1609 ausgeführte Aufrufe in 1058 Zügen mit Vorauswahl,
keiner außerhalb des Angebots. Die Grenze ändert also kein gemessenes Verhalten.

| Katalog (qwen3.6, paarweise, alt → D40) | |
|---|---|
| Hauptkatalog, Training (165) | 164 → 164 |
| Telefonie, Training (55) | 55 → 55 |
| Kontrollsatz (60) | 49 → 49 |

In beiden Läufen kein abgelehnter Werkzeugname.

### D41 nicht übernommen: Abgrenzung im Bereichstext von `presence` (2026-12-26, Zweig `loop/d41-area-summaries-draw-the-line`)

Anlass: „Hat jemand eine Nachricht hinterlassen?" wählt auf beiden Ständen den Bereich `presence`. Die erste
Fassung ergänzte zwei Bereichstexte (`presence`: „NICHT ein Anruf an mich selbst"; `documents`: ein Zusatz zur
Wissensbasis). Sie verlor den Kontrollsatz in zwei Fenstern (44 → 40 und 43 → 37 von 60). Eine Auswertung nur nach
Summen (12 Kontrollsatz-Züge, Bereichsfrage neu gestellt) zeigte: der `documents`-Zusatz verschiebt einen bestandenen
Zug ins Web, die `presence`-Abgrenzung nur einen Zug, der vorher schon nicht bestand. Die zweite Fassung enthielt
deshalb nur noch die `presence`-Zeile.

| Fenster (qwen3.6, D40 → D41 zweite Fassung) | Training Haupt (185, mit Mehrbereichsfällen) | Training Telefonie (55) | Kontrollsatz (65) |
|---|---|---|---|
| 1 | 182 → 181 | 55 → 55 | 50 → 46 |
| 2 | 180 → 177 | 55 → 54 | 51 → 52 |

Kein Fenster zeigt einen Gewinn im Katalog. Der einzige belegte Nutzen ist die nachgestellte Bereichsfrage auf Qwen 4
(49 → 51 von 52 Trainingszügen). Die Unterschiede in den Fenstern liegen in Zügen, die auch ohne Änderung streuen
(derselbe D41-Stand erreichte im Haupt-Kontrollsatz 40 und 35 von 50 in zwei Fenstern). Ohne Gewinn Seite an Seite
wird D41 auf dem heutigen Stand nicht übernommen. In der Schleife der Stufe 5 hat die Zeile dagegen einen gemessenen
Nutzen (siehe dort): ohne sie wählt Qwen 4 für „Ruf mich bitte an und sag mir …" in 5 von 5 Fällen `presence`. Der
Zweig bleibt liegen und gehört zur Umsetzung der Stufe 5.

### Stufe 5 gemessen: eine Schleife ohne Router und Planer (2026-12-26, Sondierungszweige `loop/s5a…` bis `loop/s5g-single-loop-on-d41`)

Die Zweige sind Sondierungen, keine fertige Umsetzung. Gebaut wurde in Schritten: (5a) der Chat-Weg ruft weder Router
noch Planer, jeder Zug läuft als unbeschränkte Rolle durch die zweistufige Vorauswahl; (5b) der gewählte Bereich bringt
Prompt-Schlüssel und Schrittbudget der Rolle mit; (5c) kein Bereich gewählt heißt: nur die bereichsübergreifenden
Werkzeuge; (5e) der Kontext des Zuges (`retrieve_context`) steht schon in der Bereichsfrage; (5f) ein Bereich mit
höchstens sechs eigenen Werkzeugen wird ganz angeboten, ohne Werkzeugstufe.

**Katalog Seite an Seite** (Training Haupt / Training Telefonie / Kontrollsatz; Summen ohne Angabe: 165 / 55 / 60; im letzten Paar
hat die Schleife zwei Negativkontrollen mehr im Hauptkatalog, daher 195 statt 185):

| Paar | Modell | heutiger Stand | Schleife |
|---|---|---|---|
| D38 gegen die Schleife auf D38 | Qwen 4 | 151 / 30 / 60 | 150 / 30 / 50 |
| D39 gegen die Schleife auf D39 | qwen3.6 | 165 / 55 / 50 | 165 / 54 / 54 |
| D39 gegen die Schleife auf D39 | Qwen 4 | 146 / 55 / 55 | 150 / 50 / 60 |
| D41 erste Fassung gegen die Schleife darauf (bis 5e) | qwen3.6 | 164 / 55 / 46 | 164 / 52 / 45 |
| D41 erste Fassung gegen die Schleife darauf (bis 5e) | Qwen 4 | 145 / 55 / 55 | 160 / 55 / 60 |
| D41 zweite Fassung gegen 5f, mit Mehrbereichsfällen | qwen3.6 | 176 von 185 / 55 / 55 von 65 | 195 von 195 / 55 / 54 von 65 |
| D41 zweite Fassung gegen 5f, mit Mehrbereichsfällen | Qwen 4 | 167 von 185 / 55 / 55 von 65 | 180 von 195 / 55 / 65 von 65 |
| Kettenkopf ohne D41 gegen 5f, mit Mehrbereichsfällen | qwen3.6 | 180 von 185 / 55 / 55 von 65 | 195 von 195 / 54 / 57 von 65 |
| Kettenkopf ohne D41 gegen 5f, mit Mehrbereichsfällen | Qwen 4 | 167 von 185 / 55 / 55 von 65 | 181 von 195 / 50 / 65 von 65 |

Befunde:

- **Die `presence`-Zeile aus D41 gehört zur Schleife.** Ohne sie verliert die Schleife auf Qwen 4 den Zug „Ruf mich
  bitte an und sag mir …" 5 von 5 (Bereich `presence`, `phone_call` nicht im Angebot; Telefonie 50 statt 55). Mit ihr
  besteht er. Heute fängt der Router diesen Zug ab, deshalb zeigt D41 dort keinen Gewinn.
- **Mehrbereichszüge.** Der Katalog hatte keinen Zug, der zwei Bereiche braucht; der Planer war nie gemessen. Vier
  Trainingsfälle und ein Kontrollfall kamen dazu (`bin/conversation-cases/multi-area.json`). Erste Messung: heute 15
  von 20, Schleife 20 von 20. Im letzten Paar verliert der heutige Stand „Anrufe und Rollläden" 0 von 5 (der Router
  wählt nur `smart_home`) und „Dokument und Erinnerung" 2 von 5; die Schleife besteht alle.
- **Ein kleiner Bereich braucht alle seine Werkzeuge (5f).** Vor 5f fiel der Folgezug einer Erinnerung („in einer
  Stunde nochmal") von 5 auf 2. Der Prompt-Vergleich zeigte als einzigen Unterschied die angebotene Werkzeugliste:
  die Schleife bot ein Werkzeug an, die Rolle heute alle fünf. Mit 5f besteht der Zug wieder; der Bereich spart dabei
  einen Modellaufruf. Die Sondierung umgeht an dieser Stelle das Anheften aus Korrekturen — das gehört in der
  Umsetzung behoben.
- **Kontext vor der Bereichswahl (5e).** Das Miet-Plugin liefert über `retrieve_context` eine Faktenzeile zu eigenen
  Mietern und Objekten; das Modell entscheidet weiter selbst. Negativkontrollen: ein Dokument-Auftrag, der einen Mieter
  nennt, bleibt 5 von 5 bei `documents`; ein Mietername, der auch eine Jahreszeit ist, wählte richtig das Web, die
  Antwort bestand aber 0 von 5, weil sie Mieter erwähnte — die Zeile färbte auf die Antwort ab. Das Plugin
  übergeht deshalb einen Familiennamen direkt hinter einem Artikel. Die Zeile in Anführungszeichen entscheidet auf
  beiden Modellen gleich wie ohne.
- **Offen auf Qwen 4: die Werkzeugstufe wählt zu wenig.** Im Mittel 1,45 bis 1,64 Werkzeuge (qwen3.6: 2,35 bis 2,52).
  Der Folgezug „Was hat die von … gekostet?" verliert in der Schleife 5 von 5, weil `get_document` nicht angeboten
  wird (zwei statt drei Werkzeuge); 5f greift dort nicht, der Bereich ist größer als sechs. Zwei Formulierungen der
  Regel im Prompt der Werkzeugstufe behoben je einen Zug und brachen einen anderen (40 von 41 in jeder Variante) —
  über den Wortlaut nicht lösbar.
- **Offen auf Qwen 4: die Wissensbasis-Frage** (`docs-knowledge-base-howto`) geht auf beiden Ständen ins Web. Nur mit
  dem verworfenen `documents`-Zusatz aus D41 bestand sie.
- **Eigene Formulierungen** (20 Telefonie-Sätze, nicht im Katalog): Schleife 105 von 110, heute 99 von 110.

Stand: Die Schleife verliert auf qwen3.6 keinen gemeinsamen Trainingszug und gewinnt die Mehrbereichszüge; der
Kontrollsatz liegt gleichauf (54 gegen 55). Auf Qwen 4 gewinnt sie Kontrollsatz und Hauptkatalog bis auf den
Werkzeugstufen-Befund. Die Umsetzung nimmt die `presence`-Zeile aus D41 mit. Sie muss außerdem erhalten, was heute über
die Rolle läuft und was die Sondierung stilllegt, ohne dass der Katalog es misst: den Rollen-Hinweis der
Befehlspalette, die Rolle aus „Korrigieren & neu beantworten", die feste Zuordnung über erkannte Kennungen und die
Schnellwege der Plugins über Unter-Absichten. Diese vier legen den Bereich fest und überspringen die Bereichsfrage. Das Zusammenführen bleibt eine Entscheidung des Eigentümers.

### Stufe 5 umgesetzt: eine Schleife (2026-12-27, Zweig `feat/single-agent-loop`)

**Erster Entwurf (Commit `805274e6`).** Jeder offene Zug lief als `general`, der Agent wählte den Bereich in
seiner Vorauswahl. Gemessen, Kettenkopf gegen den Entwurf:

| Modell | Kettenkopf (Training Haupt / Telefonie / Kontrollsatz 65) | Entwurf |
|---|---|---|
| qwen3.6 | 177 von 185 / 55 / 50 | 195 von 195 / 54 / 60 |
| Qwen 4 | 167 von 185 / 55 / 55 | 181 von 195 / 55 / 65 |

Zwei Reviews fanden am Entwurf dieselbe Klasse Fehler: Was an der ROLLE hängt, sah nur noch `general` — der
Werkzeugfilter der Plugins (`filter_agent_tools`), die Ausgabeschranke (`check_output`), der Rollen-Prompt der
Plugins, das Rollenmodell, die Unter-Absichten (für getippte Bitten ganz weg), der Medienraum des Zuges und die
Routing-Spur. Dazu fiel eine gescheiterte Werkzeugstufe nach gewähltem Bereich aufs ganze Register zurück.

**Umbau.** Die Bereichsfrage steht jetzt VOR dem Agenten (`AgentRouter.role_for_turn`, `choose_areas`):

- Eine Tatsache legt die Rolle fest, ohne Modell (`settled_role`): Rollen-Hinweis der Palette, Rolle aus einer
  Korrektur, Kennung eines einzigen Bereichs. (Der Wissensbasis-Schalter gehörte bis 2026-12-27 dazu; seitdem ist
  er eine Vorgabe an die Schleife, s. unten.)
- Sonst die Bereichsfrage, mit dem Kontext des Zuges (`memory_context`). Genau ein Bereich: der Zug läuft als
  Rolle dieses Bereichs, alles Rollenbezogene gilt wie bisher. Zwei Bereiche oder keiner: `general`, die Antwort
  geht an den Agenten weiter (`chosen_areas`), der nicht erneut fragt.
- Nach gewähltem Bereich fällt eine gescheiterte Werkzeugstufe auf den Bereich zurück, nicht aufs Register.
- Der Chat-Weg ruft weder `classify_with_context` noch `detect_multi_domain`. Der Orchestrator führt weiter einen
  Plan aus, den ein Plugin über `pre_orchestration` liefert.
- Die `presence`-Zeile aus D41 ist dabei. Der Schreibzugriff auf `_active_domain` entfällt.

Unterschied zum Entwurf: Ein Zug mit einem Bereich sieht in der Werkzeugstufe nur die Werkzeuge der Rolle, nicht
zusätzlich die bereichsübergreifenden — wie ein gerouteter Zug heute. Deshalb neu gemessen:

| qwen3.6, Kettenkopf gegen den Umbau | Training Haupt | Training Telefonie | Kontrollsatz (65) |
|---|---|---|---|
| Kettenkopf | 177 von 185 | 54 von 55 | 49 |
| Umbau | 195 von 195 | 55 von 55 | 60 |

| Qwen 4, Kettenkopf gegen den Umbau | Training Haupt | Training Telefonie | Kontrollsatz (65) |
|---|---|---|---|
| Kettenkopf | 167 von 185 | 55 von 55 | 55 |
| Umbau | 179 von 195 | 55 von 55 | 65 |

Auf Qwen 4 verliert der Umbau 16 Trainingszüge: die Wissensbasis-Frage (0 von 10, Kettenkopf 2 von 10), den
Folgezug „Doch nur halb" (0 von 5 wie der Kettenkopf; der erste Entwurf bestand ihn 5 von 5) und einen von fünf
beim Folgezug „Was hat die von … gekostet?" (der erste Entwurf bestand dort nur 1 von 5). Beide Folgezüge hängen
an der Werkzeugstufe, die auf Qwen 4 ein einziges Werkzeug anbietet und dabei kippt: „Doch nur halb" bekam
`HassTurnOn` statt `HassSetPosition`. Das ist der offene Befund zur Werkzeugstufe auf Qwen 4, kein Befund der
Schleife; er steht für die Revalidierung mit Qwen 4 an.

Backend-Testreihe auf dem Umbau: 15676 bestanden, 2 rot (ein Strukturtest zeigte auf die verschobene Methode, eine
Protokollzeile verstieß gegen die Inhaltsregel); beide behoben und mit ihren Dateien neu gelaufen.

Offen, bewusst nicht in diesem Schritt:

- **Rückbau.** `classify_with_context`, `classify`, der semantische Router und `detect_multi_domain` stehen noch im
  Baum und werden vom Chat-Weg nicht mehr gerufen. Sie fallen erst nach Freigabe der Schleife durch den Eigentümer.
- **Scheitert die Bereichsfrage selbst**, entscheidet der Agent wie bisher die Rolle `general`: Werkzeugstufe über
  das ganze Register.
- **xidra.** Kennungen legen die Rolle fest wie bisher, Unter-Absichten hängen an der Rolle des Bereichs. Der
  Katalog misst beides nicht; Fälle dafür fehlen.
- **Wissensbasis-Schalter (Stand Stufe 5, am 2026-12-27 abgelöst, s. „Vorgabe an die Schleife").** Er legte den
  Wissensweg selbst fest (`knowledge_switch`); bisher wirkte er nur,
  wenn das Router-Modell den Zug als Gespräch einordnete. Geänderte Wirkung: eingeschaltet antwortet JEDER Zug aus
  der Wissensbasis, auch eine Gerätebitte. Der werkzeuglose Weg `conversation` ist nur noch über die Palette
  erreichbar.

### Stufe 0 für die Sprache: 13 gesprochene Sätze (2026-12-27, `bin/conversation-cases/voice.json`)

Zehn Trainingsfälle (11 Züge) und drei Kontrollfälle, je ein kurzer gesprochener Satz aus den Bereichen Licht,
Rollläden, Erinnerung, Wetter, Anwesenheit, Anrufliste, Anruf, Wissensbasis und ein Witz. Derselbe Katalog, je fünf
Wiederholungen, qwen3.6, selbes Fenster — einmal über den Satellitenweg (`--mode satellite`: Absichtserkennung,
dann `ActionExecutor`), einmal über die Chat-Schleife:

| Weg | Training (55) | Kontrollsatz (15) | Median je Zug |
|---|---|---|---|
| Satellit heute | 8 | 0 | 1,0 s |
| Chat-Schleife | 50 | 15 | 1,8 s |

Was der Satellitenweg tut, Zug für Zug:

- **Behauptete Aktionen ohne Werkzeug.** „Erinnere mich in fünf Minuten an den Tee" und „… morgen früh um acht an
  den Müll" antworten mit einer Bestätigung („ich habe die Erinnerung gespeichert") und rufen kein Werkzeug, je 0
  von 5. Ebenso „Und wieder aus" nach dem Licht: „ist jetzt aus", ohne Aufruf.
- **Kein Zugriff, wo die Schleife einen hat.** Rollläden, Anwesenheit, Anrufliste und Anruf antworten „darauf habe
  ich keinen Zugriff", je 0 von 5.
- **Wetter:** das Werkzeug wird gerufen, die Antwort meldet trotzdem, es gebe keine Daten (0 von 5).
- **Wissensbasis:** die alte Absicht `knowledge.search` läuft, die Antwort kommt aus Modellwissen (0 von 5).
- **Licht an:** 3 von 5; in zwei Läufen eine erfundene Kennung mit der Fläche „kuche".
- Der Witz besteht 5 von 5.

Die Chat-Schleife verliert einen Zug, 0 von 5: „Und wieder aus" ruft `HassTurnOff` nur mit `domain: light`, ohne
die Küche — der Folgezug verliert den Raum. Das ist ein offener Fehler der Schleife, unabhängig von der Sprache.

Damit ist der Lesebefund 1 des Reviews gemessen: Stufe 6 (Sprache auf die Schleife) ist die größte Lücke. Die
Schranke für Stufe 6 steht: nicht unter 8 von 55, und die Zeit je Zug gegen 1,0 s im Median.

### Stufe 6 gebaut: ein Sprachzug läuft durch die Schleife (2026-12-27, Zweig `feat/voice-on-the-loop`)

`ha_glue/services/voice_agent_turn.py` ist die eine Naht: Bereichsfrage, Registry der Rolle, Schleife, Ausgabe-Tor.
Der Satelliten-Handler ruft sie einmal, mit der Identität, die er für die Stimme aufgelöst hat. Der alte Weg
(Absichtserkennung, `ActionExecutor`, Chat-Antwort) bleibt für `AGENT_ENABLED=false` und für einen Zug mit
Kamerabild. Kein Schalter: die Bedingung ist dieselbe wie im Chat.

Paarweise, qwen3.6, selbes Fenster, `voice.json` über `--mode satellite`, je fünf Wiederholungen:

| Weg | Training (55) | Kontrollsatz (15) | Median / p90 je Zug |
|---|---|---|---|
| alter Weg | 9 | 0 | 1,9 s / 3,7 s |
| Schleife | 50 | 15 | 2,9 s / 4,4 s |

Ein unabhängiger Reviewer fand fünf Punkte; vier sind behoben: unter dem Gerätekonto wird aus einem Zug nichts
gelernt oder aufgezeichnet (`learn_from_turn`, nur für eine erkannte Person), ein Fehler in der Schleife wird
gesprochen statt verschwiegen (vor dem Start: alter Weg), eine gelungene Aktion ohne Daten zählt gegen die
Verweigerung, eine leere Antwort wird als Satz gesprochen. Nicht geändert: der Verweigerungssatz greift nur, wo ein
Werkzeug `permission_denied` meldet — wie auf dem alten Weg. Der Sprachweg ruft die Plugin-Haken `post_routing`,
Unter-Absichten und `pre_orchestration` nicht; kein Plugin beider Instanzen hängt nachweislich daran, geprüft ist
das für die Unter-Absichten.

Stand nach dem Review: Backend-Testreihe 15703 bestanden und 2 rot (beide Architekturtests über die Einstiege in
den Agenten; der Sprachweg steht dort jetzt als begründete Ausnahme, danach 254 bestanden auf den acht betroffenen
Dateien). Chat-Katalog unverändert 195 von 195 und 55 von 55; Sprachkatalog mit der Erwartung „ohne Auszeichnung"
40 von 55, Kontrollsatz 15 von 15.

Sicherheitsprüfung nach dem Commit, drei Punkte: (1) der Prompt zog persönliche Korrekturen, Werkzeugwarnungen
und Fertigkeiten für die ausführende Identität — auch für eine Stimme unterhalb der Erkennungsschwelle; jetzt nur
für die Person, die der Handler oberhalb der Schwelle erkannt hat (`AgentService.set_prompt_asker`). (2) Ein Zug
über die Schleife trägt die Marke `voice_originated`. (3) Sechs interne Werkzeuge kennzeichnen eine Verweigerung
wegen Recht oder Identität (`tool_gate.refused`), darunter die Anrufliste; offen bleibt `internal.phone_call`, wo
Verweigerung und „keine Nummer" in einem Rückgabewert stecken. Backend-Testreihe danach: 15718 bestanden, 0 rot.

Offen vor dem Merge:

- **Rechtegrenze.** Bisher begrenzte die Liste der Absichtserkennung, was eine Stimme ausführt; jetzt begrenzt es
  allein die Rolle des Gerätekontos. Jedes Recht dieser Rolle gilt für jede Stimme im Haus. Eigentümer-Entscheid.
- **Gesprochene Form.** Die Schleife antwortet in Chat-Form: Fettschrift, Listen, Absätze („**16:40 Uhr** von der
  Nummer …"). Der Agent-Prompt kennt keinen gesprochenen Kanal. Der Katalog erwartet seit 2026-12-27 eine Antwort
  ohne Auszeichnung (`answer_lacks` in `voice.json`); damit besteht die Schleife 40 von 55, es fallen die Anrufliste
  und die Wissensbasis-Antwort (je 0 von 5, Listenform).
  **Gesprochene Form im Prompt (2026-12-27, Zweig `loop/spoken-form-in-the-prompt`):** der erste Versuch (Absatz am
  Raumkontext, 40 → 35 von 55) war ungültig — `{room_context}` steht nur in drei der acht Prompt-Varianten, der
  Absatz hat die Listenantworten nie erreicht. Im Platz, den jede Variante trägt (`{self_learning_blocks}`), für
  Züge mit `device_type == "satellite"`: paarweise qwen3.6 **37 → 50 von 55**, Kontrollsatz 15 → 15 von 15, Median
  1,9 → 1,7 s. Anrufliste und Anleitung kommen als Sätze, der Witz ohne Zeilenumbruch. Zwei Erwartungen des
  Sprachkatalogs nehmen dafür ausgeschriebene Zahlen an („vier Grad", „500 Milliliter"); beide Läufe sind gegen
  dieselben Erwartungen neu gewertet. Offen bleibt „Und wieder aus" (0 von 5, falscher Raum im Aufruf).
- **Zeit.** Ein Zug kostet im Median eine Sekunde mehr (Bereichsfrage und Werkzeugstufe vor dem ersten Schritt).
- **„Und wieder aus"** 0 von 5 auf beiden Wegen: die Schleife schaltet einen anderen Raum als den des vorigen Zuges.
- Qwen 4 für den Sprachkatalog steht aus.

Kennungen und Unter-Absichten: weder der Haushalt noch xidra deklariert welche (`agent_roles.yaml` beider Instanzen,
kein Plugin mit `load_entity_patterns`); nur Reva nutzt sie. Eigene Katalogfälle für xidra entfallen damit, der Weg
ist durch `test_single_agent_loop.py` gedeckt.

### Wissensbasis-Schalter: Vorgabe an die Schleife statt eigener Weg (2026-12-27, Zweig `feat/knowledge-switch-on-the-loop`)

Mit Stufe 5 entschied der Schalter der Chat-Eingabe den Weg: eingeschaltet lief jeder Zug über die
Wissensbasis-Antwort, ohne Werkzeuge, und fiel bei leerer Suche auf ein reines Gespräch zurück. Ein Auftrag mit
eingeschaltetem Schalter führte nichts aus und wurde trotzdem bestätigt. Jetzt ist der Schalter eine Vorgabe:
`internal.knowledge_search` steht fest im Angebot (`_pin_knowledge_search`, über jeden Weg, der das Angebot
festlegt), der Prompt sagt, dass eine Wissensfrage zuerst dort nachschlägt und eine leere Suche gesagt wird, und
alle anderen Werkzeuge bleiben erreichbar. Der Zug behält dafür die Rolle ohne Zuschnitt, die gewählten Bereiche
engen weiter ein. Eine in der Palette gewählte Rolle bleibt.

Fünf Trainingsfälle und ein Kontrollfall mit `"use_rag": true` (`bin/conversation-cases/knowledge-switch.json`),
qwen3.6, paarweise im selben Fenster:

| Lauf | bisher | Vorgabe | Kontrollsatz |
|---|---|---|---|
| 1 (Hinweis nur in drei Prompt-Varianten) | 5 von 25 | 24 von 25 | 0 → 10 von 10 |
| 2 (Hinweis in jeder Variante) | 5 von 25 | 25 von 25 | 0 → 10 von 10 |

Der bisherige Weg bestand nur den Witz; Licht und Erinnerung bestätigte er ohne Werkzeug. Im Prüfstand ist seine
Wissensbasis leer — die Zeile zur gefundenen Antwort sagt deshalb nichts über eine gefüllte. Chat-Katalog ohne
Schalter unverändert: 195 von 195, 55 von 55, Kontrollsatz 55 von 65 in beiden Bäumen. Backend-Testreihe: 15728
bestanden; die zwei roten Tests prüften den Hinweis am falschen Platz und sind auf dem Endstand grün.
`test_knowledge_switch_on_the_loop.py` hält fest, dass JEDE Prompt-Variante den Hinweis trägt.

**Review des Umbaus (unabhängiger Reviewer, Zweig `loop/review-switch-and-spoken`).** Kein Rechte-Befund: das
Anheften liest nur das schon gefilterte Register. Behoben: (1) mit Schalter und genau einem Bereich lief der Zug als
offene Rolle — Unter-Absicht, Plugin-Werkzeugfilter und Ausgabe-Tor sahen `general`; jetzt bleibt die Bereichsrolle
und das Suchwerkzeug kommt über `internal_filter_for_turn` in ihr Register. (2) Die neben dem Schalter gewählte
Wissensbasis wurde ignoriert; der Server reicht sie jetzt am `ActionExecutor` durch. (3) Der Prompt-Hinweis stand
auch dann, wenn das Werkzeug im Register fehlte. (4) Die Zusammenfassungs-Ausgänge (Schrittgrenze, Schleife,
Zeitüberschreitung) kannten die gesprochene Form nicht. (5) Die gesprochene Form hing am Raumkontext, den ein
Satellit beim Neuverbinden nicht hat; jetzt sagt es die Sprachnaht (`answer_is_spoken`). (6) Der Schutz gegen
durchgereichtes Protokoll-JSON greift auch bei vorangestelltem Text. Stehen gelassen: `KNOWLEDGE_ROLE` und der
Zweig `role.name == "knowledge"` im Chat-Handler sind auf dem Schleifenweg unerreichbar; sie fallen mit dem
Rückbau des alten Router-Codes.

**Alter Router abgeschaltet, nicht entfernt (2026-12-27, Zweig `loop/old-router-switched-off`, Eigentümer: „noch
nicht, nur disablen").** Router-Modell (`AgentRouter.classify`) und Modell-Planer rief schon kein Zug mehr; der
semantische Router wurde aber bei jedem Start noch gebaut und bettete jede Rollenbeschreibung ein. Der Aufbau
entfällt, der Code bleibt. `test_old_router_is_switched_off.py` hält fest, dass kein Produktionscode ihn wieder
aufruft (mit Negativkontrolle). Aktiv bleiben der klassische Satellitenweg (Rückfall, Bild-Züge) und der
Planer-Lauf für einen Plan, den ein Plugin liefert. Testreihe: 15752 bestanden, 0 rot.

**Rechte-Obergrenze der unerkannten Stimme (Eigentümer-Entscheid 2026-12-27):** das Gerätekonto der
Haushalts-Instanz behält seine eigene Rolle „Geraetekonto", deren Rechte auf die von „Gast" beschnitten sind
(`kb.none`, `ha.read`, `cam.none`, `chat.own`, `rooms.read`; vorher `ha.control` und sieben Integrationen). Eine
nicht erkannte Stimme liest Gerätezustände und schaltet nichts. Nicht an einem Satelliten geprüft.

### Verworfen: keine Werkzeugstufe innerhalb eines Bereichs (2026-12-28, nicht eingecheckt)

Anlass: Auf Qwen 4 liegen alle systematischen Fehler des Endstands am Werkzeugangebot. Die
Werkzeugstufe wählt innerhalb eines Bereichs genau ein Werkzeug („Doch nur halb" bekommt nur
`HassTurnOn`), und der Fall kippt zwischen Läufen geschlossen (5/5 ↔ 0/5). Gemessen wurden zwei
Varianten, jeweils ohne Werkzeugstufe, sobald die Rolle auf einen Bereich zugeschnitten ist:

| Lauf | qwen3.6 alt | V1 | Qwen 4 alt | V1 | qwen3.6 alt | V2 | Qwen 4 alt | V2 |
|---|---|---|---|---|---|---|---|---|
| Chat Training (250) | 249 | 241 | 235 | 241 | 250 | 242 | 235 | 242 |
| Chat Hold-out (65) | 50 | 46 | 65 | 65 | 58 | 56 | 65 | 65 |
| Sprache Training (55) | 50 | 50 | 40 | 45 | 50 | 45 | 43 | 45 |
| Sprache Hold-out (15) | 15 | 10 | 15 | 10 | 15 | 10 | 15 | 10 |

V1: nur die Stufe weggelassen (Qwen-4-„alt" dort aus dem Lauf eine Stunde davor, nicht gepaart).
V2: zusätzlich eine Faktenzeile im Agenten-Prompt, welches Werkzeug der vorherige Zug ausgeführt
hat; vollständig gepaart.

Befund: Die Variante behebt auf Qwen 4 „Doch nur halb" und „Und wieder aus" (je 0 → 5/5). Sie
kostet auf qwen3.6 Chat-Training und in beiden Durchgängen bei BEIDEN Modellen den Hold-out der
Sprache (15 → 10, je fünfmal falsche Werkzeugwahl). V1 verlor zusätzlich die Korrektur „ich
meinte im Esszimmer" (5 → 0): der Halt für Korrekturen lag im Werkzeugangebot; die Faktenzeile
aus V2 stellt ihn wieder her. Der größte Prompt wächst von rund 6.400 auf 8.800 Token.

Entscheidung: nicht übernommen. Dieselbe Änderung hilft dem einen Modell und schadet dem
anderen; das spricht für einen modellabhängigen Zusatz an der Werkzeugstufe statt für ihr
Weglassen.

Nebenbefunde derselben Läufe:

- „Wie entkalke ich unsere Kaffeemaschine?" scheitert auf Qwen 4 an der BEREICHSFRAGE (Wahl
  „Recherche" statt „Dokumente"), nicht an der Werkzeugstufe — der mitgeschnittene Prompt zeigt
  den Recherche-Agenten mit der Websuche als einzigem Angebot.
- „Wetter morgen" (Sprache, Qwen 4): die richtigen Werkzeuge liegen im Angebot und werden nicht
  aufgerufen.
- Die Erwartung von `docs-nothing-found-is-an-answer` kennt die Formulierung „weder … noch …
  gefunden" nicht; sie wurde NICHT geändert, die betroffenen Züge zählen als Fehler.

### Zusatz je Modellfamilie (2026-12-28, Zweig `loop/model-supplement-blocks`)

Auslöser: Qwen 4 hält auf dem unveränderten Stand 231 bis 235 von 250 Chat-Zügen, die Fehler sind
systematisch (5 von 5) und sitzen in zwei Stufen, die qwen3.6 mit demselben Prompt richtig
beantwortet: die Bereichsfrage schickt eine Frage zu einem eigenen Gerät ins Netz, die Werkzeugstufe
bietet für einen Stellwert nur das Schalt-Werkzeug an.

Umsetzung: der gemeinsame Prompt bleibt, wie er ist. `agent.yaml` bekommt den Abschnitt
`model_supplements` (Modellfamilie → Sprache → Schlüssel), `PromptManager.supplement()` liefert den
Text der Familie, deren Name der Anfang des Modellnamens ist, sonst die leere Zeichenkette. Zwei
Aufrufstellen in `agent_service.py` hängen ihn an (`tool_area`, `tool_preselect`). Ein Modell ohne
Eintrag bekommt Byte für Byte denselben Prompt wie vorher; das prüft
`tests/backend/test_model_supplement_blocks.py`, ebenso dass es genau diese zwei Aufrufstellen gibt.
Kein Schalter: der Abschnitt ist Konfiguration des Prompts, kein neues Verhalten für qwen3.6.

Messung, gepaart im selben Zeitfenster, je 5 Wiederholungen (alt = `loop/old-router-switched-off`):

| | qwen3.6 alt | qwen3.6 neu | Qwen 4 alt | Qwen 4 neu |
|---|---|---|---|---|
| Chat, Training (250) | 250 | 250 | 231 | 250 |
| Chat, Hold-out (65) | 58 | 55 | 65 | 65 |
| Sprache, Training (55) | 50 | 50 | 40 | 45 |
| Sprache, Hold-out (15) | 15 | 15 | 15 | 15 |
| Chat p50 / p90 (s) | 3,0 / 6,2 | 3,0 / 6,6 | 11,6 / 23,1 | 12,2 / 22,2 |
| Sprache p50 / p90 (s) | 1,6 / 2,0 | 1,6 / 2,0 | 9,5 / 14,0 | 9,8 / 12,8 |

- Qwen 4: die vier systematisch falschen Chat-Züge sind 5 von 5 richtig, dazu der Sprachzug mit der
  Anleitung zum eigenen Gerät. Der größte Prompt wächst von 5.637 auf 8.532 Token — das ist der Zug,
  der jetzt die Wissensbasis durchsucht und deren Treffer im Prompt hat.
- qwen3.6: der Prompt ist unverändert. Die Hold-out-Differenz 58 gegen 55 sind in beiden Läufen
  ausschließlich Antwortformulierungen (7 und 10 Züge); derselbe Baum lag in früheren Läufen
  zwischen 50 und 58.
- Der Bench muss für Qwen 4 den Modellnamen setzen (`LLM_OPENAI_MODEL=qwen4`, `AGENT_MODEL=qwen4`),
  sonst greift kein Zusatz.

Offen auf Qwen 4 nach diesem Durchgang (Sprache, je 0 von 5): „Und wieder aus" (auch auf qwen3.6
falsch, falscher Raum) und „Wetter morgen" (Werkzeuge im Angebot, kein Aufruf). Latenz auf der V100
unverändert.

### Review der Zweigkette vor dem Zusammenführen (2026-12-28)

Drei unabhängige Prüfer (Sicherheit, Korrektheit, Tests und Doku) über den Produktivcode der ganzen
Kette. Behoben im selben Zweig:

- Verlauf: die Grenze von drei Einträgen galt über den ganzen Ergebnisblock; bei zwei Werkzeugen in
  einem Zug blieb vom zweiten nur die Kopfzeile. Sie gilt jetzt je Ergebnis.
- Ein leerer Text aus dem Schreibschritt ging als leere Antwort hinaus; jetzt der Rückfall wie bei
  einem Fehler.
- Sprachweg: die Zug-Metadaten trugen keine Werkzeugnamen, die Vorauswahl des Folgezugs sah „genutzte
  Tools: -". Nach einer gelungenen Aktion ohne Antwort hieß es „versuch es noch einmal"; jetzt
  „erledigt", und das Ergebnis der Aktion bleibt stehen.
- Anrufliste: ein Datum am Rand des Kalenders (Jahr 1, Jahr 9999) lief in eine unbehandelte Ausnahme.
- Prompt-Mitschnitt: Bereichsfrage und Schreibschritt fehlten.
- Prüfstand: Züge nach einem hängenden Zug werden als nicht gelaufen und falsch geschrieben statt
  weggelassen; ein leeres Angebot bleibt ein leeres Angebot; die Rolle wird wieder mitgeschrieben; ein
  Hold-out-Satz, der wortgleich ein Trainingssatz war, ist umformuliert, und der Lader lehnt so einen
  Katalog ab; eine vorhandene Ergebnisdatei wird nicht mehr fortgeschrieben.

Nachmessung gepaart (Stand vor den Korrekturen gegen Stand danach, je 5 Wiederholungen, 2026-12-28
15:04–16:46 MEZ): die Korrekturen ändern keine Quote.

| | qwen3.6 vorher | qwen3.6 nachher | Qwen 4 vorher | Qwen 4 nachher |
|---|---|---|---|---|
| Chat Training (250) | 250 | 250 | 250 | 250 |
| Chat Hold-out (65) | 55 | 55 | 65 | 65 |
| Sprache Training (55) | 50 | 50 | 45 | 45 |
| Sprache Hold-out (15) | 15 | 15 | 15 | 15 |
| Chat p50/p90 s | 2,5/6,2 | 2,5/5,8 | 11,7/20,1 | 10,9/19,5 |
| Sprache p50/p90 s | 2,1/3,5 | 2,1/3,5 | 9,1/13,2 | 9,2/13,8 |

Die offenen Sprachzüge sind dieselben wie vor dem Review: der fortgesetzte Lichtzug auf beiden
Modellen, die Wetterfrage ohne Ort auf Qwen 4. Beide haben eigene Durchgänge.

Nicht in diesem Durchgang, weil es Verhalten ändert und eine eigene Messung braucht:

- Eine gescheiterte Bereichsfrage wird im Agenten ein zweites Mal gestellt (bis zu zweimal die
  Vorauswahl-Frist bei belegtem Modellserver).
- Scheitern Bereichsfrage UND Werkzeugstufe eines Zugs ohne Bereich, ist das ganze Register das Angebot.
- Der Chat prüft die Nachricht auf eingeschleuste Anweisungen, der Sprachweg nicht.
- Chat und Sprache bauen den Agenten eines Zugs mit doppeltem Code; ein gemeinsamer Helfer fehlt.
- Trainingssätze stehen als Beispiele in Prompts und Werkzeugbeschreibungen; die Quote auf genau
  diesen Zügen misst dann das Wiedererkennen des Beispiels.

Offene Entscheidung des Eigentümers (2026-12-28 „vorerst offen lassen"): ein Sprachzug läuft ab der
Erkennungsschwelle (0,25) mit Id und Rechten der erkannten Person; die strengere Schwelle für einen
Identitätsanspruch (0,7) gilt nur für Prompt-Kontext und Lernen. Vor der Schleife war so ein Zug auf
eine klassifizierte Absicht begrenzt, jetzt erreicht er das Register der Rolle. Der Chat-Weg verlangt
für denselben Anspruch die höhere Schwelle.

### Raum im Folgezug und Ort der Wetterfrage (2026-12-28)

Zwei Durchgänge, gemeinsam gemessen (Stand nach dem Review gegen beide Durchgänge, derselbe Katalog auf
beiden Seiten, je 5 Wiederholungen, 16:46–18:29 MEZ). Der Katalog hat zwei neue Chat-Gespräche
(Wetter ohne Ort; Wetter „dort" nach einer Frage zu einer Stadt), und der Sprachfall „Wetter morgen"
lässt einen erfundenen Ort nicht mehr gelten.

| | qwen3.6 vorher | qwen3.6 nachher | Qwen 4 vorher | Qwen 4 nachher |
|---|---|---|---|---|
| Chat Training (265) | 260 | 265 | 260 | 262 |
| Chat Hold-out (65) | 56 | 56 | 65 | 65 |
| Sprache Training (55) | 45 | 50 | 45 | 55 |
| Sprache Hold-out (15) | 15 | 15 | 15 | 15 |
| Chat p50/p90 s | 3,3/8,0 | 3,5/8,1 | 10,9/19,2 | 11,6/21,8 |
| Sprache p50/p90 s | 2,2/3,6 | 2,2/3,6 | 8,9/14,0 | 9,0/14,2 |

Je Fall (bestandene von 5):

| Fall | qwen3.6 | Qwen 4 |
|---|---|---|
| Wetter ohne Ort, Chat | 0 → 5 | 0 → 5 |
| Wetter ohne Ort, Sprache | 0 → 5 | 0 → 5 |
| Wetter „dort" nach der Stadtfrage | 5 → 5 | 5 → 5 |
| „Und wieder aus." (Sprache, Folgezug) | 0 → 0 | 0 → 5 |
| „Was hat sie geschrieben?" (Chat, Folgezug) | 5 → 5 | 5 → 2 |

- **Wetter:** trägt auf beiden Modellen. Vorher erfand qwen3.6 einen Ort; Qwen 4 fragte nach, was ohne
  Ort der Installation richtig war. Der Betrieb braucht `HOME_LOCATION` (oder das vorhandene
  `KIOSK_WEATHER_LOCATION`) in der Konfiguration der Instanz, sonst fragt das Werkzeug nach dem Ort.
- **Raum im Folgezug:** trägt auf Qwen 4. qwen3.6 schaltet weiter im Raum des Geräts statt im Raum des
  Vorzugs (5 von 5); der Text allein reicht dort nicht. Offen.
- **Rückschritt auf Qwen 4, Ursache belegt:** die Bereichsfrage des Folgezugs hängt am Wortlaut der
  VORHERIGEN Antwort. Nachgemessen mit je 10 Wiederholungen und Prompt-Mitschnitt: der Text der
  Bereichsfrage ist auf beiden Seiten gleich, nur die Vorantwort unterscheidet sich. Mit einem
  bestimmten Wortlaut der Vorantwort (er nennt „Übersetzungen") wählt Qwen 4 in 5 von 5 Fällen den
  Bereich der eigenen Unterlagen, die Websuche des Vorzugs ist dann nicht im Angebot. Dieser Wortlaut
  kam auf dem alten Stand in 15 Läufen nicht vor, auf dem neuen in 5 von 15: die geänderte Wetterregel
  steht im Prompt des ersten Zugs und verschiebt dessen Formulierung. Die Schwäche liegt in der
  Bereichsfrage (ein fortgesetzter Zug behält den Bereich des Vorzugs nicht), nicht in der Wetterregel;
  sie bekommt einen eigenen Durchgang.

Volle Backend-Suite auf dem Stand beider Durchgänge: 15801 bestanden, 45 übersprungen.

### Bereichsfrage kennt den Bereich des Vorzugs (2026-12-28, angenommen)

Anlass ist der Rückschritt aus dem vorigen Abschnitt. Die Bereichsfrage trug den Block der Werkzeugstufe
zum vorherigen Zug: die genutzten Werkzeuge und eine Regel, die von Werkzeugen spricht. Welcher BEREICH
der Vorzug war, stand nirgends. Jetzt hat sie einen eigenen Block (`tool_area_thread`): der Code leitet
aus den genutzten Werkzeugen den Bereich ab, die Regel sagt, dass eine Fortsetzung oder Korrektur diesen
Bereich behält und ein neues Thema nicht. Die Werkzeugstufe behält ihren Block unverändert.

Gepaart, je 5 Wiederholungen, 19:07–20:58 MEZ:

| | qwen3.6 vorher | qwen3.6 nachher | Qwen 4 vorher | Qwen 4 nachher |
|---|---|---|---|---|
| Chat Training (265) | 265 | 264 | 264 | 265 |
| Chat Hold-out (65) | 59 | 57 | 65 | 65 |
| Sprache Training (55) | 50 | 50 | 55 | 55 |
| Sprache Hold-out (15) | 15 | 15 | 15 | 15 |
| Wissenswechsel Training (25) | 25 | 25 | 25 | 25 |
| Wissenswechsel Hold-out (10) | 10 | 10 | 10 | 10 |
| Chat p50/p90 s | 2,4/4,2 | 2,4/4,4 | 11,2/19,8 | 10,8/20,1 |
| Sprache p50/p90 s | 1,6/1,9 | 1,6/2,0 | 9,3/14,3 | 9,7/14,2 |

Bei 5 Wiederholungen war das nicht zu entscheiden (ein Zug gewonnen, einer verloren). Die zwei
betroffenen Gespräche deshalb einzeln mit je 20 Wiederholungen, Folgezug bestanden von 20:

| Folgezug | qwen3.6 vorher | qwen3.6 nachher | Qwen 4 vorher | Qwen 4 nachher |
|---|---|---|---|---|
| „Was hat sie geschrieben?" nach einer Websuche | 20 | 20 | 11 | 20 |
| „Was sagt die von heute früh?" nach der Anrufliste | 20 | 20 | 1 | 20 |

Der auf qwen3.6 verlorene Zug der Hauptmessung (5 → 4) war eine Antwortformulierung bei richtigem
Werkzeug und wiederholt sich in 20 Läufen nicht. Die Hold-out-Fehler von qwen3.6 sind auf beiden Seiten
nur Antwortformulierungen (6 und 8). Nicht geklärt: der zweite Folgezug bestand auf Qwen 4 mit dem alten
Stand im ganzen Katalog 5 von 5, einzeln gemessen 1 von 20.

Volle Backend-Suite: 15809 bestanden, 45 übersprungen.

### Agent fordert Werkzeuge nach (2026-12-28, verworfen)

Idee: Ein Zug in einem Bereich sieht in seiner Werkzeugliste einen zusätzlichen Eintrag, mit dem er
selbst weitere Werkzeuge anfordert (höchstens zweimal je Zug). Die Anforderung beschreibt den Bedarf in
einem Satz; die Werkzeugstufe wählt daraus über das Verzeichnis der offenen Rolle und erweitert das
Angebot. Erwartet war, dass sich der Agent bei einer falschen Bereichswahl selbst hilft.

Gepaart gegen den Stand des vorigen Abschnitts, je 5 Wiederholungen, 21:47–23:49 MEZ:

| | qwen3.6 vorher | qwen3.6 nachher | Qwen 4 vorher | Qwen 4 nachher |
|---|---|---|---|---|
| Chat Training (265) | 260 | 259 | 265 | 247 |
| Chat Hold-out (65) | 54 | 56 | 65 | 65 |
| Sprache Training (55) | 50 | 50 | 55 | 55 |
| Sprache Hold-out (15) | 15 | 15 | 15 | 15 |
| Wissenswechsel Training (25) | 25 | 25 | 25 | 25 |
| Wissenswechsel Hold-out (10) | 9 | 5 | 10 | 10 |
| Chat p50/p90 s | 3,4/6,5 | 3,5/6,5 | 11,9/19,9 | 12,6/22,0 |
| Züge mit Anforderung (Chat, von 330) | – | 2 | – | 19 |

Die 18 auf Qwen 4 verlorenen Züge haben zwei Ursachen, beide in den Aufzeichnungen belegt:

1. **Die bloße Anwesenheit des Eintrags ändert die Entscheidung.** Die Anleitungsfrage an die
   Wissensbasis (beide Züge, 10 von 10 verloren): gleicher Bereich, gleiches Angebot aus drei Werkzeugen,
   keine Anforderung — aber der Agent ruft gar kein Werkzeug mehr und antwortet aus Modellwissen.
2. **Die Anforderung ersetzt das ehrliche Nein.** Der Folgezug nach dem Inhalt einer Nachricht auf dem
   Anrufbeantworter (8 von 10 verloren): Der Inhalt ist absichtlich nicht einsehbar, die erwartete
   Antwort sagt das. Stattdessen fordert der Agent Werkzeuge nach, bekommt zum Wortlaut seines Bedarfs
   Nachrichten- und Suchwerkzeuge und ruft Schlagzeilen ab.

Gegenprobe auf dem Stand OHNE die Korrektur der Bereichsfrage, Qwen 4, je 20 Wiederholungen,
23:49–00:15 MEZ, Folgezug bestanden von 20:

| Folgezug | ohne Eintrag | mit Eintrag | Anforderungen |
|---|---|---|---|
| „Was hat sie geschrieben?" nach einer Websuche | 10 | 20 | 0 |
| „Was sagt die von heute früh?" nach der Anrufliste | 20 | 0 | 20 |

Die falsche Bereichswahl, die der Eintrag hätte auffangen sollen, trat in diesem Lauf auf keiner Seite
auf (Bereich in allen 80 Zügen richtig). Ob sich der Agent bei falschem Bereich selbst hilft, ist damit
NICHT gemessen. Der Gewinn im ersten Folgezug kommt ohne eine einzige Anforderung zustande (mit Eintrag
ruft der Agent die Websuche in 20 von 20, ohne in 10 von 20) — wieder Ursache 1, hier mit günstigem
Vorzeichen. Der zweite Folgezug bestätigt Ursache 2 in 20 von 20.

Auf qwen3.6 bleibt der Katalog gleich; der Eintrag wird zweimal benutzt. Der Hold-out des
Wissenswechsels fällt von 9 auf 5, ohne Anforderung (nur Summe, nicht untersucht).

Entscheidung: verworfen. Kein gemessener geretteter Fall, 18 verlorene Züge auf Qwen 4, und der Eintrag
untergräbt eine Grenze, die ein Bereich absichtlich zieht. Der Code liegt ungemergt auf dem Zweig
`loop/agent-requests-tools`. Was eine neue Variante vorher lösen müsste: Die Anforderung darf nicht über
die Grenze des Bereichs hinaus wählen, wenn der Bereich das Gefragte bewusst nicht anbietet, und der
Eintrag darf die Werkzeugwahl im Normalfall nicht verschieben. Dazu zwei Befunde der
Sicherheitsprüfung des geparkten Commits: Die nachgeforderten Werkzeuge laufen nicht durch den Filter
der Rolle des Zugs (`filter_agent_tools` wird nur für die offene Rolle gerufen), und eine Anforderung
nach einem Werkzeugergebnis lässt fremden Text aus diesem Ergebnis den Zugriff erweitern. Beides müsste
eine neue Variante schließen, bevor sie gemessen wird.

Volle Backend-Suite auf dem verworfenen Stand: 15824 bestanden, 45 übersprungen, 1 Fehler
(`test_federation_retrieve_deadline_pg`, eine Fristprüfung; allein wiederholt 5 von 5 bestanden, in den
Suiteläufen der beiden vorigen Abschnitte grün).

### Gespeicherte Korrektur wirkt im späteren Chat (2026-12-29, angenommen)

Befund im Code, vor jeder Messung: Der einzige Korrektur-Knopf des Chats speichert den Typ `intent`
(Original `agent.<rolle>`, Korrektur = ein Werkzeug des gewählten Servers als Platzhalter, oder
`knowledge.ask` / `general.conversation`). Der Agent las ausschließlich den Typ `agent_tool`, den kein
Code schreibt. Eine gespeicherte Korrektur erreichte damit keinen späteren Agent-Zug; nur das sofortige
„Korrigieren & neu beantworten" wirkte (Rollenhinweis und Vorzug auf der Nachricht selbst).

Der Prüfstand legt Korrekturen jetzt über denselben Speicherweg an wie das Menü
(`POST /api/feedback/correction`, Schlüssel `corrections` eines Gesprächs). Vier Fälle in
`bin/conversation-cases/corrections.json`: gleiche Frage in einem späteren Chat, ähnlicher Wortlaut, eine
andere Frage (Kontrolle: die Korrektur bleibt bei ihrer Frage), keine Korrektur (Kontrolle: altes
Verhalten).

Zwei Varianten, je 5 Wiederholungen, bestanden von 10 über die beiden Korrekturfälle:

| Variante | qwen3.6 | Qwen 4 |
|---|---|---|
| Ausgangsstand | 0 | 0 |
| A: Die Bereichsfrage bekommt einen Hinweis auf den Bereich der Korrektur | 10 | 0 |
| B: Die Werkzeuge der Korrektur kommen ins Angebot des Zugs | 10 | 10 |

Variante A ist verworfen: Auf Qwen 4 blieb die Bereichsfrage trotz Hinweis beim alten Bereich, dessen
Verzeichnis den korrigierten Server nicht enthält; der Vorzug fand nichts. Variante B lässt die
Bereichsfrage unberührt. Der Zug schlägt einmal die ähnlichen Korrekturen des Fragenden nach (beide
Typen); die nächstliegende benennt einen Server, dessen Werkzeuge aus dem Verzeichnis der offenen Rolle
ins Angebot kommen, nachdem der Rechtefilter der Rolle DES ZUGS darüber gelaufen ist. Die Zeile im Prompt
nennt die Wahl als „ein Werkzeug von mcp.<server>", weil das gespeicherte Werkzeug nur ein Platzhalter
ist. Welches Werkzeug er ruft, entscheidet der Agent. Eine ausdrückliche Korrektur auf der Nachricht hat
Vorrang; dann wird nichts nachgeschlagen.

Ganzer Katalog gepaart gegen den Stand des vorvorigen Abschnitts, je 5 Wiederholungen,
08:32–10:30 MEZ:

| | qwen3.6 vorher | qwen3.6 nachher | Qwen 4 vorher | Qwen 4 nachher |
|---|---|---|---|---|
| Chat Training (285, davon 20 neu) | 274 | 285 | 272 | 285 |
| Chat Hold-out (65) | 59 | 60 | 65 | 65 |
| Sprache Training (55) | 50 | 50 | 55 | 55 |
| Sprache Hold-out (15) | 15 | 15 | 15 | 15 |
| Wissenswechsel Training (25) | 25 | 25 | 25 | 25 |
| Wissenswechsel Hold-out (10) | 6 | 7 | 10 | 10 |
| Chat p50/p90 s | 2,7/7,6 | 2,7/7,1 | 11,1/18,4 | 11,3/21,6 |

Von den Gewinnen im Chat-Training entfallen je 10 auf die beiden Korrekturfälle. Die übrigen (qwen3.6
einer, Qwen 4 drei, alle in zwei Telefonie-Fällen) liegen in Zügen ohne gespeicherte Korrektur und sind
dem Durchgang nicht zugeordnet. Kein Fall verliert. Die beiden Kontrollfälle bestehen auf beiden Seiten
in 5 von 5; im Fall ohne Korrektur steht keine Korrekturzeile im Prompt.

Nach der Messung ist der Schritt in eine eigene Methode ausgelagert worden; die vier Korrekturfälle auf
dem endgültigen Stand: 20 von 20 auf beiden Modellen. Suite: 15827 bestanden, 45 übersprungen.

Beobachtet, nicht geändert:

- Das Menü lädt die Server-Einträge nur für Admins. Alle anderen speichern nur die beiden
  Kern-Einträge, die kein Werkzeug benennen; dort bleibt es bei der Zeile im Prompt.
- Eine Korrektur auf den Kalender führt im SOFORTIGEN Weg in die Rolle der Routinen (Gute Nacht, Guten Morgen), weil nur sie
  den Kalender-Server nennt. Der Kalender hat keinen eigenen Bereich.
- Bereits gespeicherte Korrekturen einer Instanz beginnen mit dem Ausrollen zu wirken. Die Zeilen der
  laufenden Instanzen sind nicht eingesehen worden.
- Der Knopf selbst ist nicht im Browser geprüft worden.

### Folgezug nennt den Bereich, in dem der Vorzug lief (2026-12-29, angenommen)

Befund in den Aufzeichnungen: Der Block der Bereichsfrage nannte als „Bereich des vorherigen Zugs" jeden
Bereich, der die benutzten Werkzeuge führt. Ein Lichtschalter aus dem Bereich Smart Home las sich als
„smart_home, routine", die Regel „der Bereich des vorherigen Zugs gehört IMMER dazu" behielt beide, und
zwei Bereiche sind kein Bereich: Der Folgezug „Und wieder aus." fiel in die offene Rolle und schaltete
in der Katalogmessung des vorigen Abschnitts in 5 von 5 Läufen den Fernseher aus.

Der Block nennt jetzt den Bereich, den der Zug selbst festgehalten hat (`agent_role` im Chat, der
Intent `agent.<name>` am Satelliten, der kein `agent_role` speichert). Nur wenn das kein Bereich ist,
bleibt die Ableitung aus den Werkzeugen.

Gepaart, qwen3.6, der Folgezug mit 20 Wiederholungen, 13:16–13:18 MEZ:

| | vorher | nachher |
|---|---|---|
| Folgezug läuft im Bereich Smart Home | 0 | 20 |
| Folgezug läuft in der offenen Rolle | 20 | 0 |
| Folgezug bestanden | 5 | 0 |

Die Bereichswahl ist damit in 20 von 20 richtig. Bestanden wird der Fall trotzdem seltener: Im Prompt
des Bereichs greift der Raumfehler des nächsten Abschnitts (Aufruf im Raum des Satelliten statt im Raum
des Vorzugs, 13 von 20; kein Aufruf, 7 von 20). In der offenen Rolle traf der Agent den Raum in 5 von 20.

Ganzer Katalog gepaart, je 5 Wiederholungen, 13:18–15:18 MEZ:

| | qwen3.6 vorher | qwen3.6 nachher | Qwen 4 vorher | Qwen 4 nachher |
|---|---|---|---|---|
| Chat Training (285) | 284 | 284 | 285 | 285 |
| Chat Hold-out (65) | 57 | 58 | 65 | 65 |
| Sprache Training (55) | 50 | 50 | 55 | 55 |
| Sprache Hold-out (15) | 15 | 15 | 15 | 15 |
| Wissenswechsel Training (25) | 25 | 25 | 25 | 25 |
| Wissenswechsel Hold-out (10) | 10 | 10 | 10 | 10 |
| Chat p50/p90 s | 2,4/4,8 | 2,4/4,8 | 11,6/22,1 | 11,6/19,3 |

Zwei Telefonie-Züge tauschen auf qwen3.6 je einen Lauf (5 → 4 und 4 → 5). Suite: 15835 bestanden,
45 übersprungen, 1 fehlgeschlagen (`test_run_backend_tests_script`, der Lebenslauf einer eigenen
Testdatenbank); allein wiederholt besteht die Datei mit 233 Tests. Während des Suitelaufs legte ein
Prüfstandslauf eigene Datenbanken an; ob das die Ursache war, ist nicht untersucht.

### Raum-Vorgabewert an der Ausführung (2026-12-29, angenommen)

Befund: Im Prompt der Smart-Home-Züge stand der Raum des Satelliten. Auf qwen3.6 zog schon der bloße Name
jeden Aufruf ohne eigenen Raum dorthin, auch den Folgezug „Und wieder aus." nach dem Küchenlicht. Der
einzelne Agentenschritt, mit dem Client und den Optionen des Agenten wiederholt (je 20):

| Prompt des Folgezugs | qwen3.6 | Qwen 4 |
|---|---|---|
| Raum genannt (Block, ein Satz, als Geräteangabe, mit oder ohne Regel und Beispiel) | Raum des Satelliten 20 | Küche 20 |
| Raum nicht genannt | Küche 20 | Küche 20 |

Der Prompt eines Zugs unter dem Vorgabewert (`room_default_prompts`, heute `agent_prompt_smart_home`) nennt
den Raum deshalb nicht mehr. Der Vertrag steht im angebotenen Werkzeug: Die Beschreibung des Raum-Parameters
sagt, was Weglassen heißt, Home-Assistant-Werkzeuge bekommen `whole_house`. `services/room_default.py` setzt
beim Ausführen den Raum des Geräts ein, wenn der Aufruf kein Ziel nennt und nicht das ganze Haus meint;
`whole_house` geht nie an Home Assistant. Die Nachricht wird nicht umgeschrieben. Medien- und Routine-Züge
behalten den Raum im Prompt; ein Chat aus dem Browser hat keinen Raum, dort wird nichts eingesetzt.

Wo der Vertrag steht, entscheidet. Vier Fallen, je 10 Wiederholungen des Schritts:

| Variante | Folge |
|---|---|
| Regel oder Block „ohne Raum → weglassen" | qwen3.6 lässt den Raum auch im Folgezug weg (10); der Code setzte den Raum des Satelliten ein, die Antwort nannte die Küche |
| Markerwert `area: "*"` für das ganze Haus | greift auf den einfachen Befehl über (Qwen 4 10, auch qwen3.6) |
| `whole_house: boolean` ohne Beschreibung | qwen3.6 setzt es beim einfachen Befehl auf true, wenn ein Nachbarwerkzeug von allen Geräten spricht (20 von 20; im Katalog 2 von 5, im Nachlauf 5 von 5) |
| Beschreibung mit „… sonst weglassen" | Qwen 4 beantwortet den Folgezug ohne Aufruf (10) |

Gebaut ist: `area: string (ohne Angabe: der Raum des anfragenden Geraets)` und
`whole_house: boolean (true nur, wenn ausdruecklich das ganze Haus gemeint ist)`. Damit stimmen Folgezug,
einfacher Befehl und ganzes Haus auf beiden Modellen in 10 von 10. Die Beispielzeile „Licht aus → aktueller
Raum" und die Regel dazu sind aus dem Prompt entfernt.

Die dritte Falle fand erst die Katalogmessung, nicht die Einzelmessung davor (5 von 5): Die Entscheidung
hing an den daneben angebotenen Werkzeugen. Im Prüfstand auf qwen3.6 mit 20 Wiederholungen nach der
Abhilfe: Folgezug 20, „Mach das Licht aus." 20 (Raum des Satelliten), „im ganzen Haus" 20 (kein Raum).

Ganzer Katalog gepaart, je 5 Wiederholungen, 17:41–20:24 MEZ. Sprache enthält die vier neuen Raumfälle
(`voice-room.json`, 25 Züge):

| | qwen3.6 vorher | qwen3.6 nachher | Qwen 4 vorher | Qwen 4 nachher |
|---|---|---|---|---|
| Chat Training (285) | 284 | 284 | 285 | 285 |
| Chat Hold-out (65) | 60 | 60 | 65 | 65 |
| Sprache Training (80) | 68 | 75 | 75 | 75 |
| Sprache Hold-out (15) | 15 | 15 | 15 | 15 |
| Wissenswechsel Training (25) | 25 | 25 | 25 | 25 |
| Wissenswechsel Hold-out (10) | 8 | 6 | 10 | 10 |
| Chat p50/p90 s | 2,5/4,8 | 2,5/4,8 | 10,9/20,1 | 11,2/19,7 |

Auf qwen3.6 gewinnt der Folgezug 0 → 5 und „im ganzen Haus" 3 → 5 (vorher ging zweimal ein Raum „Haus"
hinaus). Je ein Lauf tauscht bei einer Wetter- und einer Telefoniefrage (5 → 4, 4 → 5). Die
Hold-out-Fehler des Wissenswechsels liegen alle in der Rolle `research` (2 → 4), deren Prompt und Werkzeuge
dieser Durchgang nicht berührt; der Chat-Hold-out derselben Rolle steht bei 5 → 5. Suite: 15861 bestanden,
45 übersprungen.

Offen: „Und hier im Raum auch." nach dem Küchenlicht scheitert auf beiden Modellen vorher wie nachher
(0 von 5, der Agent fragt zurück); der Fall bleibt mit unveränderter Erwartung im Katalog. Wie Home
Assistant im Betrieb einen Aufruf ohne `area` ausführt, ist nicht am lebenden System geprüft.

#### Nachtrag aus dem Review (2026-12-30): Fragen nach „hier", Schalter-Anzeige, Hausschalter als Text

Ein unabhängiger Review des Stapels fand drei Punkte an der Raum-Vorgabe. Der Katalog hatte für keinen einen Fall;
vier sind ergänzt (`voice-room.json`: Temperatur hier, Schalter hier, Schalter im ganzen Haus, „Ist noch irgendwo
Licht an?").

- **Rückschritt, gemessen.** Weil der Prompt den Raum nicht mehr nennt, las das Modell bei „Wie warm ist es hier?"
  alle Räume vor, und „Zeig mir die Schalter hier im Raum." zeigte alle Schalter: beide Fälle auf beiden Modellen
  von 10 auf 0 von 10 (Stand vor dem Durchgang gegen Stand danach).
- **`whole_house` als Text.** Das Schrittschema typisiert die Parameter eines Werkzeugs nicht. `"false"` als Text
  galt als gesetzt, ein Raumbefehl hätte das Haus geschaltet. Jetzt zählt nur ein ausdrückliches true.
- **Zustandsabfrage mit Raum gefüllt.** „Ist noch irgendwo Licht an?" über `GetLiveContext` bekam den Raum des
  Geräts eingesetzt und wurde nur für ihn beantwortet (qwen3.6, 4 von 5).

Abhilfe, in dieser Reihenfolge gemessen:

1. Die Schalter-Anzeige (`internal.device_controls`) steht unter der Raum-Vorgabe, mit `whole_house`, weil ihr
   Aufruf ohne Raum alle Räume zeigt.
2. Den Raum erfährt das Modell beim SCHREIBEN der Antwort (`final_answer_room`, angehängt an
   `final_answer_write`). Der Antwortschritt wählt keinen Aufruf mehr, der Name kann also keinen ziehen. Der erste
   Wortlaut („Das anfragende Gerät steht im Raum …") half qwen3.6 in 6 von 10 und Qwen 4 in 0 von 10; der
   zweite sagt, wofür der Raum gilt, und trägt auf beiden in 10 von 10.
3. `GetLiveContext` bekommt keinen Raum eingesetzt und kein `whole_house`: ohne Bereich liefert es alle Räume,
   das kostet nichts, und der Antwortschritt kennt den Raum.

Raumfälle (8 Fälle, 90 Züge bei 10 Wiederholungen), nicht bestandene Züge:

| Stand | qwen3.6 | Qwen 4 |
|---|---|---|
| vor dem Durchgang | 17 | 10 |
| Durchgang wie gepusht | 30 | 30 |
| mit Nachtrag | 13 | 10 |

Der Rest ist auf beiden Modellen der offene Fall „Und hier im Raum auch." (10 von 10), auf qwen3.6 zusätzlich
„Schalter hier" in 3 von 10: Es schreibt dort das Wort der Frage als Raum in den Parameter. Vor dem Durchgang
scheiterte qwen3.6 an „irgendwo Licht an?" in 6 von 10 und am Temperaturfall in 1 von 10.

Ganzer Sprachkatalog mit den neuen Fällen (185 Züge), Durchgang wie gepusht gegen Abhilfe 1 und 2: Qwen 4
170 → 180, qwen3.6 164 → 169. Abhilfe 3 danach nur an den Raumfällen gemessen (Tabelle). Chat-Züge ohne Raum
sind unverändert: Ohne Raum wird weder etwas angeboten noch angehängt. Suite auf dem Stand mit Abhilfe 1 und 2:
16011 bestanden, 45 übersprungen.

Aus dem Review zurückgestellt, jeweils eigener Durchgang:

- Der Text einer gespeicherten Korrektur geht ungeprüft in den Prompt. Mit Anmeldung sind es nur die eigenen
  Zeilen der Person; sinnvoll wäre, nur bekannte Werkzeug- und Servernamen durchzulassen.
- Der REST-Chat (`api/routes/chat.py`) und der Orchestrator nennen gespeicherte Korrekturen im Prompt, bieten
  deren Werkzeuge aber nicht an (`knows_corrections` fehlt dort).

#### Folgezug erfährt, dass der Vorzug woanders lief (2026-12-30, angenommen)

Der offene Fall „Und hier im Raum auch." nach einem Zug in einem anderen Raum: Beide Modelle wählten im ersten
Schritt die fertige Antwort und behaupteten die Aktion (10 von 10). Mit einem Raum im Satz riefen beide richtig
auf. Dem Modell fehlte also nur eine Tatsache: dass „hier" nicht der Raum des Vorzugs ist. Den Raum des Geräts
darf der Prompt nicht nennen (der Name zieht Aufrufe, siehe oben).

Gebaut:

- Der Agent notiert die Räume, auf die seine Aufrufe zielten, so wie sie AUSGEFÜHRT wurden (genannt oder vom
  Vorgabewert gefüllt; `room_acted_in`, `AgentService.rooms_acted`). Der Sprachweg speichert sie am Zug
  (`rooms_acted` in den Metadaten, nur Namen). Für eine andere Person als die fragende entfernt sie dasselbe Tor
  wie die Werkzeugnamen (#1568).
- Unter dem vorherigen Wortwechsel steht eine Zeile (`previous_turn_other_room`), wenn der Zug von einem
  Raumgerät kommt, sein Prompt unter dem Raum-Vorgabewert steht und der Vorzug Räume notiert hat, von denen keiner
  der des Geräts ist. Die Zeile nennt keinen Raum.

Der Wortlaut ist gemessen (Wiedergabe des aufgezeichneten Schritts, je 10): „Der vorherige Zug betraf einen
anderen Raum als den des anfragenden Geräts" änderte auf Qwen 4 nichts (0 von 10), „Raum des vorherigen Zugs:
nicht der Raum des anfragenden Geräts" führte in 10 von 10 zum Aufruf ohne Bereich. qwen3.6 blieb mit beiden
bei 0 von 10. Der Kontrollfall „Und wieder aus." blieb mit beiden Zeilen auf beiden Modellen im Raum des Vorzugs
(10 von 10).

Ganzer Sprachkatalog nebeneinander (185 Züge, je 5 Wiederholungen, Stand `main` gegen diesen Durchgang):

| | qwen3.6 | Qwen 4 |
|---|---|---|
| bestanden vorher | 174 | 180 |
| bestanden nachher | 175 | 185 |
| Antwortzeit Mitte / 90 % nachher | 1,6 s / 1,9 s | 7,9 s / 10,0 s (Testkarte) |

Qwen 4 besteht damit den ganzen Sprachkatalog. Auf qwen3.6 bleibt der Fall offen (5 von 5): Es ruft weiter
nicht auf und behauptet die Aktion, jetzt mit dem richtigen Raumnamen, weil der Antwortschritt den Raum kennt.
Ebenfalls offen auf qwen3.6: „Schalter hier" (5 von 5 in diesem Lauf).

Suite: 16034 bestanden, 45 übersprungen.

Grenzen: Beim Laden aus der Datenbank entfernt das Tor die Räume des Vorzugs für jede andere Person und für
eine nicht erkannte Stimme. Die Liste im Speicher der Verbindung wird aber nur bei einem WECHSEL der Person neu
geladen: Zwei nicht erkannte Stimmen nacheinander teilen sie, mit Werkzeugnamen und Räumen, bis die Verbindung
erneuert wird (Review 2026-12-30; für die Werkzeugnamen galt das schon vorher). Das entspricht dem Entscheid des
Eigentümers vom 2026-12-29 (unbekannte Stimmen teilen das Raumwissen), ist aber nicht dauerhaft gebaut. Die
Räume werden notiert, bevor der Aufruf läuft, also auch für einen fehlgeschlagenen. Raumnamen gelten unabhängig
von Schreibweise und ausgeschriebenen Umlauten als gleich. Der Chat-Weg eines Raumgeräts (Wandtafel) speichert die Räume noch nicht; dort stehen die Werkzeugdaten
des Vorzugs im Prompt. Beides gehört zum zurückgestellten Durchgang „Werkzeugdaten auf dem Sprachweg".

#### Antwortschema mit Objekt an der Wurzel, nur für Server, die es verlangen (2026-12-30)

Anlass: Testlauf von Qwen 4 auf der Engine Basalt 0.12.0. Basalt nimmt ein `response_format`-Schema nur mit
`type: object` an der Wurzel und antwortet sonst mit 400. Betroffen sind das Schritt-Schema (Auswahl aus drei
Objektformen an der Wurzel) sowie Bereichsfrage und Werkzeug-Vorauswahl (Liste an der Wurzel). Der erste
Kataloglauf scheiterte daran fast vollständig (Chat 20 von 350) und sagt nichts über das Modell.

Lösung im Client (`utils/llm_client.py`): eine Auswahl bekommt nur ihren Typ benannt; jede andere Wurzel geht
als einzige Eigenschaft `value` eines Objekts hinaus, und die Antwort kommt ohne die Hülle beim Aufrufer an.
Prompt und Auswertung der Aufrufer bleiben unverändert.

Gemessen, paarweise im selben Zeitfenster, qwen3.6 auf llama-server, je 5 Wiederholungen:

| Katalog | ohne Hülle | mit Hülle |
|---|---|---|
| Chat (350) | 343 | 329 |
| Sprache (185) | 178 | 175 |
| Wissensschalter (35) | 34 | 33 |

Qwen 4 auf llama-server (V100), dasselbe Paar: Chat 350 → 347, Sprache 185 → 170, Wissensschalter 35 → 35;
die Verluste liegen dort in der Werkzeug-Vorauswahl von Folgezügen.

Die Hülle ist auf llama-server also nicht neutral: die Bereichsfrage wählte mit ihr in einem Fall 5 von 5
Mal einen anderen Bereich, obwohl der Prompt derselbe ist. Deshalb geht sie nur hinaus, wenn der Betreiber
den Server so ausweist (`LLM_OPENAI_SCHEMA_OBJECT_ROOT`, Vorgabe aus); der Weg über llama-server bleibt
unverändert. Das ist eine Eigenschaft des angeschlossenen Servers, kein Schalter für ein Verhalten.

Qwen 4 auf Basalt mit Hülle (vier Läufe gleichzeitig, 262.144 Token je Gespräch): Chat 339 von 350, Sprache
165 von 165, Wissensschalter 35 von 35; Antwortzeit Mitte/90 % im Chat 2,2/3,1 s. Vergleich llama-server mit
demselben Modell (Q4_K_XL, ohne Hülle, vier Plätze): 350 von 350, 159 von 165, 35 von 35 bei 6,5/12,8 s.
Dieser Vergleich lief auf dem Sprachkatalog vor den Sprecherfällen (165 Züge), das Paar oben auf dem
Katalog mit ihnen (185 Züge). Zehn der elf Chat-Fehler
auf Basalt liegen in einem Fall (die Frage nach Nachrichten auf der „Mailbox", vgl. D39); die Bereichswahl
ist dort richtig, der Schritt ruft die Anrufliste nicht auf.

`bin/measure-preselect.py` baut seine Anfrage selbst und kennt die Einstellung nicht: es bindet
wie die Produktion (abschaltbar mit `--untyped`), schickt die Liste an der Wurzel und bekommt von einem
solchen Server ein 400.

Derselbe Katalog auf der Tesla V100 mit einer Portierung von Basalt 0.12.0 (2027-01-01): Chat 347 von 350,
Sprache 184 von 185, Wissensschalter 35 von 35 bei 14,9/27,4 s im Chat. Gegenüberstellung beider Karten:
`docs/design/basalt-qwen4-v100-vs-5090.md`.

Offen: Bereichsfrage und Vorauswahl mit einem Schema, das von sich aus ein Objekt ist und dessen Prompt
dazu passt, gemessen auf beiden Modellen. Erst das macht die Vorgabe überflüssig.


#### Qwen 4 auf der 5090 gegen qwen3.6, gleiche Fälle (2027-01-01) — und die Vorauswahl ohne Schalter

Fenster von 31 Minuten auf dem Produktionsserver (Basalt 0.12.0, Qwen4-35B-A3B NVFP4, als `qwen3.6` bedient),
je zwei gleichzeitige Anfragen, Qwen 4 in zwei Durchgängen mit gleichem Ergebnis:

| Lauf | qwen3.6 | Qwen 4 | p50 qwen3.6 | p50 Qwen 4 |
|---|---|---|---|---|
| Fälle der zweiten Instanz (50 Gespräche) | 45 | 45 | 7,0 s | 3,2 s |
| Chat-Katalog (146 Züge) | 139 | 134 | 3,1 s | 1,5 s |
| Sprach-Katalog (74 Züge) | 71 | 68 | 2,1 s | 1,3 s |

- Ohne `LLM_OPENAI_SCHEMA_OBJECT_ROOT=true` beantwortet Basalt jeden Agentenschritt mit 400; der erste Lauf war
  deshalb ungültig (8/146). Vor einem Modelltausch muss die Einstellung auf beiden Instanzen stehen.
- Wo die Vorauswahl ungebunden lief (zweite Instanz), packte Qwen 4 die Liste in 30 von 50 Zügen in einen
  Codeblock; jeder dieser Züge bekam alle Werkzeuge. qwen3.6: 0 von 50. Wo sie gebunden lief: 0 auf beiden.
- Darum ist die Bindung jetzt der einzige Pfad (Schalter `AGENT_PRESELECT_TYPED` entfernt). Gepaart auf qwen3.6,
  dieselben Fälle nebeneinander: gebunden 45/50, ungebunden 45/50, dieselben fünf Ausfälle; gescheiterte
  Vorauswahlen 0 gegen 1. Die Messung auf Qwen 4 steht unter dieser Liste.
- Ausfälle von Qwen 4, offen: beide Anrufbeantworter-Fälle (Anrufliste nicht gerufen), „im Januar fällig"
  (Wissenssuche ohne Datumsfenster, 5 von 5), eine Anleitungsfrage geht in die Web-Recherche.

**Nachweis auf Qwen 4 (2027-01-02, 14:48–15:00 MEZ).** Dieselben xidra-Fälle gegen die Basalt-0.12.0-Portierung
auf dem Testsystem (dasselbe NVFP4-Paket), beide Seiten nebeneinander, je 5 Wiederholungen, 2 Arbeiter; die
Bäume unterscheiden sich nur in `agent_service.py` und `config.py`:

| | ungebunden (main) | immer gebunden |
|---|---|---|
| bestanden | 45 von 50 | 45 von 50 |
| gescheiterte Vorauswahl | 40 von 50 | 1 von 50 |
| p50 / p90 | 22,7 / 37,1 s | 22,3 / 40,0 s |

Der eine Fehlschlag der gebundenen Seite trägt eine leere Fehlermeldung; die Warnzeile nannte den
Ausnahmetyp nicht (jetzt schon), ein Zeitüberlauf hat einen leeren Text — belegt ist die Ursache nicht. Die fünf Ausfälle
sind auf beiden Seiten `x-docs-due-january`. Die Zeiten gelten nur für die Testkarte.

### Sprecherfälle im Sprachkatalog (2026-12-29, nur Messung)

Der Sprachkatalog maß bisher nur einen erkannten Sprecher (Erkennung 0,9, alle Rechte). Ein Zug des
Prüfstands nennt jetzt seinen Sprecher (`speaker` am Gespräch oder am Zug): `null` ist eine Stimme, in der
niemand erkannt wurde; `{"confidence": 0.5}` der Prüfstandsnutzer unter der Identitätsschwelle 0,7;
`{"name": "second"}` eine zweite Person des Haushalts. Das Gerätekonto des Prüfstands hatte keine Rechte
und trägt jetzt die der ausgelieferten Gast-Rolle.

`voice-speakers.json`, sieben Gespräche mit Folgezug (14 Züge), je 5 Wiederholungen, 21:17–21:29 MEZ:

| Lage | Folgezug | qwen3.6 | Qwen 4 |
|---|---|---|---|
| erkannt (Kontrolle) | Wetter übermorgen | 5 | 5 |
| unerkannt | Wetter übermorgen | 5 | 5 |
| Erkennung 0,5 | Wetter übermorgen | 5 | 5 |
| zweiter Sprecher im Folgezug | Wetter übermorgen | 5 | 5 |
| bekannte Stimme nach unerkannter | Wetter übermorgen | 5 | 5 |
| Erkennung 0,5 | Küchenlicht wieder aus | 5 | 5 |
| zweiter Sprecher im Folgezug | Küchenlicht wieder aus | 5 | 5 |

Alle 70 Züge je Modell bestehen; der bisherige Sprachkatalog bleibt bei 55 von 55 und 15 von 15, die
Raumfälle bei 20 von 25 (der offene Fall „Und hier im Raum auch."). Der Folgezug trägt in jeder Lage über
den Antworttext des Vorzugs im Raumverlauf; Werkzeugdaten speichert der Sprachweg nicht, das Wetter wird
im Folgezug neu abgerufen.

Grenze: Die Fälle messen Raumverlauf und Agentenverhalten, nicht die Rechte. Der Prüfstand ersetzt die
Werkzeugausführung durch vorgegebene Ergebnisse, die Rechteprüfung der Ausführung läuft dabei nicht.
Darum gibt es keinen Lichtfall für die unerkannte Stimme. Die erste Auswertung zeigte 45 von 70: Meine
Wortprüfung verlangte „Schnee" und ließ „schneien" durchfallen; berichtigt und an den Aufzeichnungen neu
bewertet.

### Begründung zuerst im Schrittschema (2026-12-30, gemessen, verworfen)

Anlass: Der offene Sprachfall „Und hier im Raum auch." (nach einem Zug in einem anderen Raum). Beide Modelle
wählen dort im ersten Schritt die fertige Antwort und behaupten die Aktion. Mit einem Raum im Satz
(„Und im Flur auch.") rufen beide richtig auf. Vier Parameterformulierungen und drei Kontexthinweise änderten
auf qwen3.6 nichts (0 von 10 je Variante, Wiedergabe des aufgezeichneten Schritts).

Variante: `reason` steht im Schrittschema als erstes Feld und ist in allen drei Zweigen Pflicht (einzelner
Aufruf, parallele Aufrufe, fertige Antwort). Das Modell schreibt also die Begründung, bevor es die Aktion wählt.

Ganzer Katalog nebeneinander, je 5 Wiederholungen. Die Nachtmessung auf qwen3.6 war ab 23 Uhr durch eine
hängende Weiterleitung zum Einbettungsdienst gestört (Züge mit rund 90 Sekunden Wartezeit); gezählt sind dort
nur ungestörte, zeitgleich gelaufene Züge. Qwen 4 wurde am Folgetag ungestört wiederholt.

| Katalog | qwen3.6 bisher | qwen3.6 Variante | Qwen 4 bisher | Qwen 4 Variante |
|---|---|---|---|---|
| Chat | 245 von 250 | 224 | 345 von 350 | 340 |
| Sprache (165) | 159 | 148 | 160 | 160 |
| Wissensbasis-Schalter (35) | nicht verwertbar | nicht verwertbar | 35 | 35 |

- **Qwen 4 gewinnt** den offenen Raumfall (0 → 5 von 5; Aufruf ohne Bereich, der Raum wird beim Ausführen
  eingesetzt) und die Frage zum Anrufbeantworter (0 → 5).
- **Qwen 4 verliert** die Anleitungsfrage in Chat und Sprache (je 5 → 0): Es antwortet aus eigenem Wissen,
  ohne `internal.knowledge_search` aufzurufen.
- **qwen3.6 verliert breit**: Rollläden (9 Züge), Rückruf (5), Wetter-Folgefrage in den Sprecherfällen (12).
  Den Raumfall löst es nicht; in der Wiedergabe ruft es den Raum des Vorzugs auf (10 von 10) und schreibt den
  Bereich in 7 von 10 ohne Umlaut.
- Antwortzeit auf Qwen 4 unverändert (Chat Mitte 12,8 → 13,1 s auf der Testkarte).

Entscheid: verworfen. Die Variante tauscht auf Qwen 4 einen Fall gegen einen anderen und kostet qwen3.6
über zwanzig Züge. Offen als eigener Durchgang: den Gewinn beim Raumfall holen, ohne dass die Wissenssuche
bei Anleitungsfragen ausfällt.

### Review der Agent-Architektur (2026-12-24) — was davon eingeplant ist

Der Review prüft `main` auf `23fd86e` und kennt die Schleife nicht. Abgleich, Stand 2026-12-25:

| Review | Stand | Plan |
|---|---|---|
| Neun Lesebefunde gegen den Code prüfen | geprüft 2026-12-25, Tabelle unten | erledigt |
| Stufe 0: Messung über die ganze Kette | Chat vorhanden (`measure-conversation.py`); Sprachpfad gemessen am 2026-12-27 (`voice.json`, Abschnitt oben) | Sprachkatalog vor Stufe 6 verbreitern (Folgezüge, Raumbezug des Satelliten) |
| Stufe 1: Schritt an Schema binden | gebaut (D14, D30). Reparaturstufen des Parsers gezählt und gelöscht (2026-12-27): 0 Reparaturen in 395 Zügen je Modell, qwen3.6 1201 und Qwen 4 1175 Agentenaufrufe | Variante `reason` vor `action` messen |
| Stufe 2: Verlauf anhängend, Festes nach vorn | Teil: Schritte am Prompt-Ende (D25) | einplanen nach Stufe 4; Schranke: neu gelesene Token je Folgeschritt |
| Stufe 3: sauberer nativer Pfad als Vergleich | offen | nach Stufe 2, je Modell entschieden |
| Stufe 4: Kernmenge + Embedding + `tool_search` statt Vorauswahl-LLM | vorab gemessen, Einbettung verworfen (Abschnitt oben) | D31: Nachfordern (`tool_search`) über der bestehenden Vorauswahl |
| Stufe 5: Rollen als Bündel, Router und Planer zurück | gebaut und gemessen (2026-12-27, Zweig `feat/single-agent-loop`, Abschnitt oben) | Rückbau des alten Router- und Planer-Codes nach Freigabe des Eigentümers |
| Stufe 6: Sprache auf die Schleife | gebaut und gemessen (Freigabe 2026-12-27, Abschnitt oben): 9 → 50 von 55 | Rechtegrenze entscheiden, gesprochene Form im Prompt, Qwen 4; Merge nach Freigabe |
| Regeln aus dem Prompt in Werkzeugvertrag, Beschreibung, Ergebnistext | offen | laufend; Reihenfolge der Abhilfe ab jetzt Code → Kontext → Prompt |
| Nachbedingung je Werkzeug (Code prüft, ob die Aktion wirkte) | offen | mit der Regelverlagerung |
| Kleine Einzelbefunde (Korrektursuche je Zug cachen, toter Verweis, toter Legacy-Zweig, Start-Check für Werkzeug ohne Rolle) | drei von vier gebaut (2026-12-27, Zweig `loop/review-small-findings`): Korrektursuche einmal je Zug, Verweis berichtigt, Start-Meldung plus Test für interne Werkzeuge ohne Rolle | Der Legacy-Zweig im Chat-Handler bleibt: er ist der Weg bei `AGENT_ENABLED=false`, dem Standardwert, und damit nicht tot; sein Rückbau gehört zu Stufe 6 |

Abweichung vom Review, vom Eigentümer entschieden: kein Schalter je Stufe (siehe oben). Jede Stufe ist ein
eigener Zweig und wird nur gemergt, wenn der Katalog nebeneinander die Schranke hält.

Wo die Schleife dem Review widerspricht: D20 schreibt die Antwort in einem zweiten Modellaufruf (kein
Prüfschritt, aber ein Aufruf mehr je Zug); D22 und D24 sind Prompt-Regeln.

#### Die neun Lesebefunde, geprüft am 2026-12-25

„main" ist der Stand des Reviews, „Schleife" der Zweig `feat/telephony-read-tools`. Zeilen gelten für den Zweig.

| Nr. | Lesebefund | main | Schleife | Beleg |
|---|---|---|---|---|
| 1 | Sprachpfad bietet nur zwei `internal.*`-Werkzeuge | bestätigt | gleich | Satellit und Gerätesocket rufen die Absichtserkennung und dann `ActionExecutor`, nie die Agentenschleife; `intent_registry.is_offered` lässt `mcp.*`, die Wissens-Absichten und die zwei Anwesenheitsabfragen durch. „Erinnere mich in fünf Minuten" erreicht kein Erinnerungswerkzeug. `docs/INTERNAL_TOOLS.md` nennt Erinnerungen „per Sprache", das stimmt am Satelliten nicht. Nicht verfolgt: Browser-Sprache über `/ws` |
| 2 | Agentenschritt geht ohne `format` hinaus | bestätigt | eingeschränkt | Der erste Versuch ist gebunden (`_build_agent_step_schema`). Ungebunden bleiben die Nachfrage (`retry_kwargs`), der native Zweig und die beiden Antwortschreiber (Text, so gewollt) |
| 3 | Nativer Pfad schickt denselben JSON-Prompt mit | bestätigt | gleich | `_build_agent_prompt` kennt keinen nativen Zweig; `tools` kommt nur dazu |
| 4 | Kein Client setzt `supports_native_tools` | bestätigt | gleich | In Renfield nur gelesen und in Test-Attrappen gesetzt. In Reva setzen es zwei Clients (Anthropic, vLLM) |
| 5 | Nutzernachricht vor der Werkzeugliste, Präfix-Cache greift nur bis dort | nicht nachgemessen | eingeschränkt, anders als gelesen | Am freien Modellserver gemessen (`timings.cache_n`): Ein identischer Prompt wird wiederverwendet (1588 von 1592 Token). Ein Prompt mit 92 % gleichem Anfang NICHT (12 Token aus dem Cache): der Server nimmt hier nur einen Prompt wieder auf, der den vorigen VOLLSTÄNDIG als Anfang enthält. Schritt 1 endet auf „Beginne mit dem ERSTEN Schritt:", Schritt 2 ersetzt diese Zeile; erst wo ein Schritt den vorigen nur verlängert (im Fall Schritt 3 → 4), greift der Cache (2026 von 2094). Kosten des Neulesens: 150–185 ms für rund 2000 Token |
| 6 | Promptgröße nur für den ungünstigsten Fall gerechnet | — | bestätigt | Gemessen über 210 Züge: Schritt-Prompt Median 2627, höchstens 4118 Token; die Budgetgrenze griff in 0 Zügen |
| 7 | Kein Code prüft das Ergebnis einer Aktion | eingeschränkt | gleich | Geprüft wird, ob der AUFRUF gelang (Erfolgsmerker, Leer-Ergebnis-Riegel, Schleifenriegel, Marker für alte Fehler). Ob die WIRKUNG eintrat, prüft nichts |
| 8 | `find_similar_corrections` läuft bei jedem Promptaufbau | bestätigt | gleich | In `_build_agent_prompt`, also je Schritt und bei jedem Budgetdurchgang, ohne Zwischenspeicher je Zug. Ohne vorhandene Korrektur fast kostenlos (gecachte Zählung), mit einer: je Aufbau ein Einbettungsaufruf für dieselbe Nachricht |
| 9 | Benchmarks vom 16. und 21. April 2026 fehlen | bestätigt | gleich | Nicht in Renfield. Der vom 16. April liegt in Reva unter `docs/`, der vom 21. April nur auf dem Reva-Zweig `eval/qwen3.6`. Der Docstring von `_should_use_native_fc` zeigt ins falsche Repo |

Folgen für den Plan: Befund 1 steht, Stufe 6 bleibt begründet. Befund 5: D25 hat die Schritte ans Ende gestellt, der Cache greift trotzdem meist nicht, weil die Schritt-Prompts einander nicht exakt verlängern. Stufe 2 muss deshalb streng anhängend bauen (kein Satz hinter den Schritten, der sich ändert); der Gewinn ist bei den gemessenen Größen rund 0,15 s je Schritt. Befund 2 zeigte eine Lücke von D14: die Nachfrage war nicht gebunden. Geschlossen mit D30 (`retry_kwargs` trägt dasselbe `format` wie der erste Versuch). Im Katalog nicht messbar: in 210 Zügen kam keine Nachfrage vor; belegt durch einen Test mit Negativkontrolle.

### Telefonie als fünfter Bereich (2026-12-25, `bin/conversation-cases/telephony.json`)

Anlass: „Wer hat gestern angerufen?“ Der Katalog hatte keinen Telefonie-Zug. Eigene Datei, damit die 165/45
von `phase0.json` vergleichbar bleiben: 5 Gespräche, 7 Übungs- und 3 zurückgelegte Züge. Der Lauf braucht
`--set TELEPHONY_ENABLED=true --set TELEPHONY_OUTBOUND_ENABLED=true`, sonst ist `internal.phone_call` nicht
registriert.

Erster Lauf, Stand ohne Schalter, je 5: qwen3.6 **10/35 und 3/15**, Qwen4 **20/35 und 5/15**.

- LÜCKE in der Funktion, beide Modelle 0/25: Es gibt kein Agenten-Werkzeug, das Anrufe oder
  Mailbox-Nachrichten liest (einziges Telefonie-Werkzeug: `internal.phone_call`). Die Daten liegen vor
  (`TelephonyCall`, `TelephonyVoicemail`, Route `telephony_calls.py` für die Oberfläche). Die Züge erwarten
  `internal.list_calls` und `internal.list_voicemails`; sie bleiben rot, bis es die Werkzeuge gibt. Das ist
  neue Funktionalität: Rechte wie die Route (aktives menschliches Konto, Anmeldung an), `user_id` injiziert.
  **Gebaut als EIN Werkzeug `internal.list_calls`** (`TELEPHONY_CALL_LIST_ENABLED`, neue Funktionalität, deshalb
  mit Schalter). Zwei Entscheide des Eigentümers haben den ersten Katalog überholt: (1) der Agent sieht nur
  Eckdaten (Nummer, Zeit, Dauer, angerufene Nummer), nie die Worte eines Anrufers; (2) Renfield speichert keine
  Anrufliste, sondern fragt das Gateway ab, das Asterisks Gesprächsdatensätze liest (`GET /v1/calls`). Die beiden
  Gespräche im Katalog sind darauf umgestellt: Die Folgezüge fragen weiter nach dem Inhalt und erwarten jetzt
  die ehrliche Auskunft, dass er hier nicht vorliegt. Eines davon ist ein Hold-out-Gespräch; geändert wurde
  seine Vorgabe, weil sich die Funktion geändert hat, nicht ein Prompt nach seinem Ergebnis.
  Messung mit dem Werkzeug, je 5, beide Modelle im selben Zeitfenster: qwen3.6 **20/35 und 10/15** (vorher
  10/35 und 3/15), Qwen4 **35/35 und 15/15** (vorher 20/35 und 5/15). Die Lesezüge bestehen auf beiden
  Modellen, auch die ehrliche Auskunft „der Inhalt liegt hier nicht vor“. Neu bei qwen3.6, 5/5: „Ruf ihn bitte
  zurück.“ nach der Anrufliste geht an die Rolle `presence` und nennt die Nummer nicht.
- qwen3.6, 5/5: „Ruf mich morgen um 7 an und erinnere mich an den Zahnarzt.“ legt ZWEI Erinnerungen an,
  eine davon „in 1 Stunde“ ohne Anruf. Der Folgezug „Und in einer Stunde bitte nochmal.“ verliert Anruf und
  Text. Qwen4 besteht beide 5/5.
- qwen3.6, 2/5: ruft auf „Ruf bitte die Hausverwaltung an“ die eigene Nummer an.

### Phase 1 — Erste Durchgänge (Woche 1)

Gegen die Grundmessung gemessen, parallel entwickelt:
- **D1, Gedächtnis im Gespräch:**
  - alle Ergebnisse eines Zugs in den Verlauf
  - Korrespondent und Dokumentdatum in die Zusammenfassung
  - keine feste 3er-Kürzung mehr
  - Der Entwurf im Worktree `fix/agent-history-keeps-all-search-results` ist der Ausgangspunkt.
- **D2, Vorauswahl und Router mit Verlauf:** Die Vorauswahl sieht den Vorzug. Das Router-Fenster wird
  gemessen, nicht geschätzt.
- **K, Kontext-Achse:**
  - Erst werden die festen Grenzen (3 Einträge, 10 Einträge, Feldliste) zu Einstellungen. Sie sind dunkel, der
    Standard bleibt byte-gleich.
  - Dann ein Lauf über `AGENT_CONV_CONTEXT_MESSAGES`, `AGENT_HISTORY_MESSAGE_MAX_CHARS`,
    `AGENT_PROMPT_TARGET_TOKENS`, das Router-Fenster und die Vorauswahl mit Verlauf.
  - Gemessen werden Trefferquote, Prompt-Tokens und Latenz.
  - Der Gewinner wird der neue Produktionswert.
- **Laufende Arbeit:** PR #1865 und der Paperless-Branch werden im selben Takt gegen den Katalog gemessen. Sie
  ruhen nicht bis zu einem großen Katalog.

Parallel dazu:
- Der Eigentümer bringt fehlgeschlagene Dialoge ein, als Text mit ersetzten Namen.
- 50 Antworten bekommen ein Urteil vom Eigentümer, für die spätere Richter-Kalibrierung.

### Phase 2 — Katalog auf alle Bereiche (Wochen 2 bis 3)

- **Bereiche:** smart_home, media, documents, research, presence, reminders, workflow, routine, knowledge,
  general, conversation und rental (Plugin). Querliegend kommen dazu: Erinnerungen merken und abrufen,
  Wissensgraph, Notizen, Kalender, E-Mail, Scanner, Nachricht weitergeben.
- **Fähigkeiten:**
  - Einzelfrage, Folgefrage mit Bezug, Korrektur
  - Mehrschritt, Bereichswechsel, Mehrdeutigkeit (nachfragen statt raten)
  - Werkzeugfehler (ehrlich bleiben), „nichts gefunden“ als richtige Antwort
  - Zeitangaben, Sprache (de/en/it/fr, Spracherkennung je Zug), gesprochene Kurzformen
  - Kreise: Was Person A nicht sehen darf, bleibt unsichtbar
- **Eigene Fälle:**
  - die Abkürzungen aus B11
  - eine verfälschte gelernte Lektion
  - gelernte Blöcke (Fähigkeiten, Werkzeugkorrekturen, Gesundheitswarnungen), gezielt gesät
- **Antwortstil:** Länge und Form, besonders für Sprachausgabe.
- **Latenzbudget:** je Zug ein Bestanden/Nicht-bestanden, nicht nur eine Logzeile.
- **Datenwelt:** wächst nur dort, wo gescriptete Antworten nicht mehr tragen, also bei Kreisen mit zwei
  Nutzern und beim Abruf von Erinnerungen. Fixture-Namen sind erfunden und laufen durch
  `bin/check_private_names.py`.
- **Richter:**
  - kommt erst jetzt dazu, nur für Stil und Hilfreichkeit
  - Alles, was sich aus dem Fall ableiten lässt, bleibt feste Prüfung.
  - Der Richter ist ein lokales Modell, aber NICHT `qwen3.6` selbst, damit es sich nicht selbst bevorzugt.
  - Die Übereinstimmung mit den 50 Urteilen des Eigentümers steht im Bericht.
- **Rollen-Gegenprobe:** ein Lauf mit erzwungen richtiger Rolle. Er trennt Router-Fehler von Agent-Fehlern.

### Phase 3 — Die Schleife

Je Durchgang:
1. Die Ursachenklasse mit dem größten gemessenen Verlust nehmen.
2. Die KLASSE im Code beheben.
3. Den Katalog neu messen, gepaart: dieselben Gespräche, mindestens 5 Wiederholungen in den betroffenen
   Bereichen, Bootstrap-Vertrauensintervall.
4. **Annahmeregel:**
   - Die Klasse wird signifikant besser.
   - Kein Bereich und keine Fähigkeit wird signifikant schlechter.
   - Der Hold-out wird nicht schlechter.
5. Ein PR je Durchgang, mit den Zahlen davor und danach. Die Invariante kommt in die Rule, der zeigende Fall
   in den Übungsteil des Katalogs, nie in den Hold-out.

Durchgänge nach D1, D2 und K, Reihenfolge nach der Messung:
- **D3, Prompt-Architektur:** B2, B3, B13. Kürzere Rollen-Prompts mit festem Schluss statt immer längerer
  REGELN.
- **D4, Abkürzungen:** B11.
- **D5, Werkzeuge und Beschreibungen:** B8, B9, B12.
- **D6, Format:** B7.
- **D7, Latenz:** B10. Dafür wird die Reihenfolge zufällig gewählt, die erste Wiederholung verworfen und die
  Last aufgezeichnet.

Ein Modellwechsel erst nach der Architektur. Der Katalog macht ihn dann billig zu bewerten.

### Phase 4 — Tor und Dauerbetrieb

- Kein Merge am Agenten ohne Katalog-Lauf. Die Zahlen gehören in den PR.
- Nach dem Ausrollen auf beiden Instanzen: Browser-Abnahme (`smoke-tester`) und 5 Katalog-Gespräche, die der
  Eigentümer live nachspielt.
- Der nächtliche Volllauf kommt erst, wenn der Katalog stabil misst.

## Offene Issues in der Schleife (Stand 2026-12-22)

Geplante, noch nicht umgesetzte Arbeiten aus dem Tracker. Keine davon wird außerhalb der Schleife
ausgerollt: jede ist ein Kandidat, der gepaart gemessen wird.

| Wann | Issue | Rolle in der Schleife |
|---|---|---|
| jetzt, neben D1 | #1777 gemeldete statt geschätzter Prompt-Tokens | Messgröße für K; seit D1 auch für den Router am Hauptserver (OpenAI-`usage`, nicht nur Ollama) |
| jetzt, neben D1 | #1771 Schritt 0: jede Kürzung sagt, was fehlt | B1/K; Grenzen im Issue (8000) gegen Produktion (32000) prüfen, Stand nach D1 |
| D2 / K | #1771 Schritt 1: den Rest nachlesen | Kandidat im Lauf über die Grenzen |
| nach D1, vor D3 | #1776 Replay aus Rohausgaben | deterministisches Netz für B7/D6; erst NACH D1 aufzeichnen, Router ergänzen |
| nach D1, vor D3 | #1781 eingespielte Erinnerungen (Ids), #1774 Bewertung je Antwort | Quelle für Richterurteile und Fehldialoge; Ids neben `tools_used` in die Metadaten; Fälle nur über den Eigentümer |
| D3 | #1819 Erinnerungen verblassen nicht, `user_stated` | Fehlerbehebung vor D3 |
| D3 | #1815 Regeln aus Korrekturen | nur als gemessene Variante; ersetzt `retrieve_essential`, läuft nicht daneben |
| D4 | #1769 Bestätigung vor Nebenwirkung, serverseitig | strukturelle Lösung für B11 |
| D7 | #1770 Frist je `internal.*`-Aufruf; #1821 Durchgang über mehrere Züge | Latenz/B10; #1821 ist zusätzliche Hintergrundlast |
| Phase 2 | #1773, #1784, #1772, #1820, #1823, #1775 | neue Werkzeuge/Bereiche, je gegen den Katalog; Druck auf die Vorauswahl (B6) |
| Dauerbetrieb | #1822 Wiederholungsfehler-Rate, #1817 inhaltliche Fehlererkennung | Kennzahlen nach dem Tor |
| zurückgestellt | #1768 simulierte Werkzeugwelt | Phase 0 entschied: gescriptete Antworten |

Lücken im Katalog, die daraus folgten, sind geschlossen (Abschnitt „Prüfstand näher an Produktion“):
Sprachweg (#1726) als `--mode satellite`, Fälle für `rental` (#1853) samt Plugin; xidra bekommt die
D1-Änderungen an Router und Rollen im eigenen Repo, sobald D1 angenommen ist.

## Leitplanken

- Kein Lesen echter Gespräche oder Dokumente. Fehlerfälle aus dem Betrieb bringt der Eigentümer selbst ein.
- **Offenlegung:** Am 2026-12-22 habe ich auf beiden Instanzen zwei reine Zählabfragen gestellt:
  - Ausgänge der Trajektorien nach `outcome`
  - Assistenten-Züge nach `agent_role` und `action_success`, plus Rollenwechsel zwischen aufeinanderfolgenden
    Zügen

  Es wurde kein Text gelesen. Weitere solche Abfragen nur mit deiner Freigabe (Frage 6).
- Neue Einstellungen sind dunkel, und der Standard bleibt byte-gleich.
- Getestet wird auf echtem Postgres. Richter und Agent sind lokale Modelle.
- **Modelllast:** Der Modellserver teilt seine Plätze mit dem Betrieb und anderen Diensten. Messläufe zeichnen
  die gleichzeitige Last auf. Große Läufe gehen nachts.
- **Gemessen wird unter gleichzeitiger Last**, Vorgabe des Eigentümers 2026-12-23: „Renfield muss
  mehrbenutzerfähig sein, auch gleichzeitig." Ein Zug gilt erst bei 5/5 unter Last als gelöst.
- **Zwei Stände werden NEBENEINANDER gemessen** (beide Bäume gleichzeitig, je `--workers 1`: zwei Plätze
  belegt, derselbe Serverzustand). Gemessen am 2026-12-23: llama-server rechnet bei Temperatur 0 nicht
  bitgleich — Zwischenspeicher der Plätze (`cache_prompt`) und gleichzeitige lange Prompts verschieben die
  logprobs derselben Eingabe (−0,421 / −0,552 / −0,577 am entscheidenden Token). Entscheidungen mit kleinem
  Abstand kippen davon (Vorauswahl `docs-invoices`: 03:20 CET 5/5 mit Paperless, 08:10 CET 34/34 ohne,
  derselbe Prompt byte-gleich). Ein Lauf zu anderer Zeit misst darum auch den Serverzustand mit (derselbe
  D2-Code: 153 nachts, 138 morgens). Wiederholungen eines Laufs sind wegen des Zwischenspeichers nicht
  unabhängig — das Intervall ist eher zu eng als zu weit.
- **Die Folgerung für Renfield:** nicht den Server deterministisch machen, sondern Entscheidungen mit
  Abstand bauen. Der Router (0,6 Nats Abstand) blieb 83/83 stabil, die Vorauswahl über 114 Werkzeuge
  (~0,8 Nats) kippt. Die Arbeiter haben getrennte Datenbanken: das misst Last, nicht geteilte Gespräche —
  deren Korrektheit (Schranke #1568) halten die Tests `test_shared_thread_*`.

- **Annahme über den Abstand** (2026-12-23, mit D6): Ein Zug, der in einem Fenster zufällig günstig steht,
  besteht auch ohne Änderung 5/5; fünf Wiederholungen zeigen dann keinen Unterschied. Ein Durchgang, der
  einen knappen Abstand am entscheidenden Token unter Störung nachweislich vergrößert (Probe, mindestens 8
  Aufrufe, Cache aus, jeder zweite neben einem langen Prompt), wird angenommen, wenn der Katalog
  nebeneinander nicht schlechter wird und kein Bereich, dessen Prompt er berührt, verliert. Ein Bereich mit
  byte-gleichem Prompt zählt dabei nicht als verloren.

- **Modellnamen sind Anfragen, keine Belege** (nachgemessen 2026-12-23, Feld `via` im Prüfstand):
  llama-server lädt nur qwen3.6 und beantwortet JEDEN angefragten Namen damit (`model: qwen3:8b` →
  Antwort `qwen3.6`). Router, Agent aller Rollen (auch `smart_home` mit `model: "qwen3:8b"`), Vorauswahl,
  `conversation` (`OLLAMA_CHAT_MODEL: qwen3:14b`) und Gedächtnis laufen daher auf qwen3.6. Auf dem
  Cluster-Ollama (qwen3:8b) läuft nur der Intent-Weg (`LLM_OPENAI_FOR_INTENT: "false"`: Folgefragen-Chips,
  OCR-Kauderwelsch-Prüfung) und der Rückfall bei Ausfall von gpu-server.local. Proben gehen deshalb an das
  Modell, das `via` nennt, nicht an den Namen in `model`.

## Fragen an den Eigentümer

1. **Reihenfolge der Bereiche:** Ist documents, general und smart_home als Start richtig?
2. **Eigene Fehldialoge:** Magst du schiefgelaufene Gespräche als Text einbringen, mit ersetzten Namen?
3. **Richter-Kalibrierung:** Bewertest du einmal etwa 50 Antworten?
4. **Modelllast:** Sind tagsüber Läufe von bis zu einer Stunde und nachts längere in Ordnung?
5. **Annahmeregel:** Reicht „signifikant besser, nirgends signifikant schlechter, Hold-out stabil“? Oder
   willst du zusätzlich feste Zielwerte je Bereich?
6. **Zählabfragen:** Darf ich weitere Zählabfragen auf den Produktionsdatenbanken stellen, nach Rolle, Ausgang
   und Werkzeugnamen, ohne Text?
7. **xidra:** Bekommt xidra einen eigenen Katalogteil oder zunächst denselben?
8. **Schwach erkannte Stimme (offen seit 2026-12-28):** Mit wessen Rechten läuft ein Sprachzug zwischen
   Erkennungsschwelle und Identitätsschwelle? Siehe „Review der Zweigkette vor dem Zusammenführen“.

## Nach der Schleife (vorgemerkt)

- **Rückfallmodell prüfen** (Eigentümer, 2026-12-23): Der Notbetrieb bei Ausfall von gpu-server.local bleibt
  (`LLM_OPENAI_FALLBACK_*`). Ob `qwen3:8b` dafür noch zeitgemäß ist, wird gemessen: Kandidaten, die auf die
  geteilte 16-GB-Karte des Cluster-Ollama passen (heute qwen3:8b 5,6 GB + Einbettungen 4,4 + Reva 0,3; rund
  6 GB frei), Katalog im Rückfallbetrieb (Prüfstand mit `LLM_OPENAI_BASE_URL` leer), Deutsch und JSON-Treue.
  Derselbe Lauf entscheidet, ob der Intent-Weg (Folgefragen-Chips, OCR-Prüfung) auf qwen3.6 wechselt.
- **Modellnamen bereinigen** — Teil 1 erledigt (D12, 2026-12-23): die wirkungslosen Rollen-Overrides
  `smart_home` `model: "qwen3:8b"` und `media` `model: "qwen3:14b"` sind aus `config/agent_roles.yaml`
  entfernt (Laufzeit unverändert: llama-server antwortet ohnehin mit qwen3.6; der Rückfall nimmt
  `LLM_OPENAI_FALLBACK_MODEL`, nicht den Rollennamen; der Denkmodus-Schalter greift für jedes `qwen3*`).
  Nur die Metrik-Bezeichnung `model` wechselt auf den Namen, der wirklich antwortet. Die veralteten
  nomic-Angaben in `k8s/configmap.yaml` und `k8s/ollama.yaml` sind berichtigt.
  Teil 2 offen, eigener Durchgang: rund 25 Aufrufstellen nehmen `settings.ollama_*_model` direkt statt
  `default_chat_model()` (u. a. `ollama_service.chat_model`, KG-, Gedächtnis-, Schicht-A-Extraktion). Je
  Stelle muss feststehen, an welchen Server ihr Client geht, bevor der Name wechselt — sonst fragt ein
  Ollama-Weg nach einem Modell, das es dort nicht gibt.
- **Alles mit Qwen 4 nachmessen** (Eigentümer, 2026-12-23). Jeder angenommene Durchgang ist ein eigener
  Commit mit seinem Katalogvergleich; dieselben Paare werden auf dem neuen Modell nebeneinander wiederholt
  (Leitplanken). Ein Durchgang, der dort nicht mehr trägt, wird neu entschieden, nicht stillschweigend behalten.
- **OCRmyPDF verproben** (Eigentümer, 2026-12-22). Die Erkennungsmaschine ist schon gemessen: Docling mit
  Tesseract ist seit #1033 Standard (`docs/design/ocr-engine-eval.md`, 111 besser / 8 schlechter von 148).
  Offen ist nur, was OCRmyPDF zusätzlich tut: Vorverarbeitung (Entzerren, `--clean`) und die eingebettete
  Textschicht. Zu messen am selben markierten Korpus mit `bin/run_ocr_engine_eval.py`: nutzbarer Text,
  Verwurf durch die Qualitätsprüfung, Laufzeit, und die bekannten Nebenwirkungen (verlustbehaftetes JPEG bei
  `--optimize 1`, doppeltes Entzerren; `docs/design/scanner-ingest.md`).
