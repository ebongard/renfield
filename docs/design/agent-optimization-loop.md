# Optimierungsschleife für den Agenten — Plan zur Prüfung

Stand 2026-12-22. Status: **Entwurf zur Prüfung durch den Eigentümer**. Nichts davon ist umgesetzt.

## Warum

Renfield ist als Assistent im Alltag nicht verlässlich. Allein am 2026-12-22 sind drei Fehler aufgetreten,
die jeder für sich das Gespräch abbrechen:

1. „Versicherungsrechnungen Feuer, Wasser, Sturm für 2025“ fand nichts: Der Agent fragte nur Paperless und
   schrieb die Jahreszahl als Suchwort in den Suchtext.
2. „Die Rechnung von <Person>“, direkt nach einer Suche mit 11 Treffern: Der Agent suchte von vorn. Im
   Verlauf stand nur das zuletzt geöffnete Dokument, nicht die Trefferliste. Selbst eine erhaltene Liste
   wäre im nächsten Prompt auf 3 Einträge gekürzt worden.
3. Ein Prüfstand, der grün war (95/95), während der echte Prompt 62/62 danebenlag.

Diese Fehler wurden bisher einzeln repariert, immer erst nachdem jemand darüber gestolpert war. Das endet
nie. Die Ursache liegt eine Ebene tiefer: **Es gibt kein Messverfahren, das Renfield so prüft, wie es
benutzt wird.** Gemeint sind mehrere Züge, mit Verlauf, Erinnerungen und gelernten Fähigkeiten, in allen
Bereichen und mit Router, Vorauswahl und Agent zusammen. Die vorhandenen Prüfstände messen je einen Schritt
isoliert:

| Werkzeug | misst | blind für |
|---|---|---|
| `bin/measure-agent-step.py` | einen Agentenschritt | echten Verlauf, Erinnerungen, Selbstlern-Blöcke, Router, Folgezüge |
| `bin/measure-router.py` | die Rollenwahl | was danach passiert |
| `bin/measure-preselect.py` | die Werkzeug-Vorauswahl | ob der Agent mit der Auswahl ans Ziel kommt |
| `bin/measure-intent.py`, `measure-planner.py` | Teilentscheidungen | das Gespräch |
| `bin/measure-rag-answer.py` | Antwortqualität RAG | die Agentenschleife |

**Ziel des Plans:** eine Schleife aus Messen, Ursachenklasse finden, strukturell beheben und alles neu messen.
Am Anfang steht ein Fragenkatalog über alle Bereiche, der als Gespräch durch den echten Chat-Pfad läuft. Eine
Änderung gilt erst als fertig, wenn der ganze Katalog nicht schlechter geworden ist.

## Was die vorhandenen Daten sagen (nur Summen, 30 Tage)

- **Folgezüge wechseln oft die Rolle.** Haushalt: In `documents` landeten 3 von 8 Folgezügen in einer anderen
  Rolle als der Zug davor, in `general` 5 von 16, in `conversation` 4 von 4. Der Router bekommt den Verlauf
  (`agent_router.classify(conversation_history=…)`). Warum er trotzdem wechselt, ist offen und eine Frage an
  die Messung, nicht an eine Vermutung.
- Die Trajektorien (`agent_trajectories`) sind auf beiden Instanzen eingeschaltet. Sie sind eine Quelle für
  ZAHLEN: Ausgang, Schrittzahl, Werkzeuge. Inhalte lese ich nicht. Echte fehlerhafte Dialoge kommen nur vom
  Eigentümer selbst (siehe Fragen).
- Der echte Betrieb ist zu dünn, um daraus einen Prüfkatalog zu gewinnen. Er muss gebaut werden.

## Bekannte Befunde — Kandidaten, keine Fixes

Diese Liste ist der Startpunkt für die Ursachenklassen. Keiner der Punkte wird umgesetzt, bevor die
Grundmessung (Phase 3) zeigt, wie viel er im Katalog kostet.

| # | Befund | Klasse | Beleg |
|---|---|---|---|
| B1 | Verlauf trägt je Zug nur EIN Werkzeugergebnis (`_build_agent_action_result`), danach auf 3 Einträge gekürzt (`_compress_history_message`) | Gedächtnis im Gespräch | Vorfall 2026-12-22; Entwurf im Worktree `fix/agent-history-keeps-all-search-results`, uncommittet |
| B2 | Regeln weit vor dem Prompt-Ende werden vom langen Verlauf überstimmt; die Position entscheidet, nicht der Wortlaut | Prompt-Architektur | 0/62 → 16/16, Regel `agent-loop.md` |
| B3 | Eine Erinnerung verdrängt, was sie nicht nennt (Zeitraum-Regel fiel weg) | Prompt-Architektur | 0/5 → 4/4 |
| B4 | Der Prüfstand bildet weder Verlauf noch Erinnerungen noch Selbstlern-Blöcke ab | Messung | grün 95/95, live 0/62 |
| B5 | Folgezüge wechseln die Rolle (siehe oben) | Router | Summen oben |
| B6 | Die Vorauswahl gibt dem Agenten 3 von 35 Werkzeugen | Vorauswahl | Logzeile `3/35` |
| B7 | Der Parser repariert eine fehlende letzte Klammer nicht | Format | 2/4 im Upload-Fall |
| B8 | `update_document`-Beschreibung seit dem letzten Paperless-Pin: Das Modell holt erst, statt zu ändern (4/4 → 1/4) | Werkzeugbeschreibung | Prüfstand 2026-12-22 |
| B9 | `doc-scan-to-target` und `chat-knowledge` sind auf `main` rot (0/4) | diverse | Prüfstand 2026-12-22 |
| B10 | 20 s zwischen Eingang und Routing im zweiten Zug einer Sitzung (erster Zug: 0,4 s) | Latenz | Log 2026-12-22 14:10 MEZ |
| B11 | Rolle `knowledge` sucht ohne Agentenschleife mit der rohen Nachricht | Architektur | `chat_handler` |
| B12 | Paperless-Volltext verlangt jedes Wort, ein zusammengesetztes Wort findet fast nichts | Werkzeugsemantik | Vorfall 2026-12-22 |
| B13 | Fristen-Frage: Das Modell setzt trotz Regel das Dokumentdatum (0/4) | Prompt | PR #1865 |

Offene Arbeit, die in die Schleife eingeht statt daneben zu laufen:
- PR #1865 (beide Quellen + Datumsfenster)
- Branch `feat/search-document-date-and-added` in `renfield-mcp-paperless`
- Worktree `fix/agent-history-keeps-all-search-results` (B1)

Alle drei sind unveröffentlicht und werden erst gegen den Katalog gemessen.

## Phasen

### Phase 1 — Fragenkatalog über alle Bereiche

Ein Katalog von **Gesprächen**, nicht von Einzelfragen. Jedes Gespräch hat 1 bis 6 Züge. Jeder Zug hält fest,
was erwartet wird: Rolle, Werkzeuge, Parameter, Fakten, die in der Antwort stehen müssen, und solche, die
nicht darin stehen dürfen (erfundener Erfolg, fremde Daten).

**Abdeckung als Matrix, Bereich × Fähigkeit**, damit Lücken sichtbar statt zufällig sind:

- **Bereiche (Rollen):** smart_home, media, documents, research, presence, reminders, workflow, routine,
  knowledge, general, conversation, rental (Plugin); dazu die querliegenden: Erinnerungen (merken/abrufen),
  Wissensgraph, Notizen, Kalender, E-Mail, Scanner, Nachrichten weitergeben.
- **Fähigkeiten:**
  - Einzelfrage
  - Folgefrage mit Bezug („die zweite“, „die von <Person>“, „schick sie mir“)
  - Korrektur („nein, die von letztem Jahr“)
  - Mehrschritt-Auftrag
  - Bereichswechsel mitten im Gespräch
  - Mehrdeutigkeit (nachfragen statt raten)
  - Fehler eines Werkzeugs (ehrlich bleiben)
  - „nichts gefunden“ ist die richtige Antwort
  - Zeitangaben (Zeitraum, relativ)
  - Sprache: de, en, it, fr
  - Sprachweg (kurze, gesprochene Formulierungen)
  - Kreise: Was Person A nicht sehen darf, bleibt unsichtbar
- **Umfang zum Start:** etwa 12 Bereiche × 8 Fähigkeiten ≈ 100 Gespräche, rund 300 Züge. Er wächst mit jedem
  gefundenen Fehler um das Gespräch, das ihn zeigt (Regressionsfall).
- **Quellen:** die Vorfälle dieser und früherer Sitzungen (in Gesprächsform nachgestellt), die vorhandenen
  Prüfstandsfälle (`bin/agent-step-cases*.json`, `tests/eval/golden_dataset.json`) und Dialoge, die der
  Eigentümer selbst einbringt.
- **Datenwelt:** eine erfundene Haushaltswelt als Fixture. Dazu gehören Personen, Räume, Geräte, rund 200
  Dokumente mit Fakten und Datum (auch undatierte), Paperless-Bestand, Kalender, Erinnerungen,
  KG-Einträge und zwei Nutzer mit Kreisen. Keine echten Daten, keine echten Namen. Jeder Erwartungswert ist
  aus der Datenwelt ableitbar, deshalb kann eine Antwort objektiv richtig oder falsch sein.

### Phase 2 — Gesprächs-Prüfstand durch den echten Pfad

Ein neuer Läufer `bin/measure-conversation.py`. Er schickt jedes Gespräch Zug für Zug durch **denselben Code
wie der Chat**: WebSocket-Handler, Router, Vorauswahl, Agentenschleife, Speichern des Verlaufs, Erinnerungen,
Selbstlern-Blöcke. Nichts wird nachgebaut. Das schließt die Lücke B4.

- **Datenbank:** eigene Testdatenbank je Lauf (`renfield_test_<suffix>`, wie `run-backend-tests.sh`), mit der
  Datenwelt befüllt. Die Erinnerungs- und KG-Extraktion nach jedem Zug läuft mit, sonst fehlt der Zustand,
  den der nächste Zug sieht.
- **MCP-Server:** Platzhalter, die aus der Datenwelt antworten (Paperless, HA, Kalender, Mail, Suche,
  Medien). Ihre Werkzeuglisten werden aus den echten Servern eingefangen, wie `bin/agent-step-tools.json`,
  damit Beschreibungen nicht veralten (B8).
- **Modelle:** die Produktionsmodelle an ihren echten Endpunkten (Agent `qwen3.6` auf `gpu-server.local`, Router
  `qwen3:8b`). Ein Lauf ist nur gültig, wenn die Modellversionen im Ergebnis stehen.
- **Aufzeichnung je Zug:** gewählte Rolle, vorausgewählte Werkzeuge, der vollständige Prompt jedes Schritts,
  Aufrufe mit Parametern, Antwort, Latenz je Abschnitt (B10), Tokens. Alles landet lokal in einer Datei, die
  Daten sind ja erfunden.
- **Wiederholungen:** jeder Zug 3×. Ein Ergebnis zählt nur mit seiner Streuung. Der KV-Cache macht einen
  einzelnen Lauf stabiler, als er ist.

### Phase 3 — Bewertung und Grundmessung

- **Feste Prüfungen:** Rolle, Werkzeuge, Parameter, Pflicht- und Verbotsfakten. Die Abgleichsgrammatik
  übernehme ich aus `bin/_llm_bench.py`, einschließlich `null` und `not:`.
- **Antwortqualität:** ein lokaler Richter (Modell auf `gpu-server.local`, nie ein Cloud-Dienst) gegen die
  Wahrheit aus der Datenwelt. Ich kalibriere ihn einmal an 50 Antworten, die der Eigentümer selbst bewertet.
  Ohne diese Kalibrierung zählt der Richter nicht.
- **Ursachenklasse je Fehlzug, automatisch vorsortiert:** Router falsch, Werkzeug von der Vorauswahl
  verworfen, Regel missachtet, Verlauf ohne die nötigen Daten, Suche ohne Treffer bei vorhandenem Dokument,
  Werkzeugbeschreibung, Format/Parser, erfundener Erfolg, Latenz.
- **Grundmessung auf `main`:** Zahlen je Bereich, je Fähigkeit und je Ursachenklasse. Sie ersetzt die Tabelle
  oben durch gemessene Gewichte. Danach entscheidet der Eigentümer die Reihenfolge.

### Phase 4 — Die Schleife

Je Durchgang:
1. Die Ursachenklasse mit dem größten gemessenen Verlust nehmen, nicht den lautesten Einzelfall.
2. Die Ursache im Code finden und die KLASSE beheben, nicht den Fall. Beispiele:
   - B1: alle Ergebnisse eines Zugs in den Verlauf
   - B2/B3: eine Prompt-Architektur mit festen Plätzen für Regeln am Ende statt immer längerer REGELN
   - B5: Folgezug-Erkennung vor dem Router
   - B6: Vorauswahl gegen Folgezüge
3. Den ganzen Katalog neu messen.
4. **Annahmeregel:** Die Klasse wird besser, und kein Bereich und keine Fähigkeit wird schlechter als ihre
   Streuung. Eine Verschlechterung wird verstanden, nicht weggewogen.
5. Ein PR je Durchgang, mit den Zahlen davor und danach. Die Invariante kommt in die Rule des Subsystems, der
   zeigende Gesprächsfall in den Katalog.

Vorgesehene Durchgänge, Reihenfolge nach der Grundmessung:
- **D1, Gedächtnis im Gespräch:** B1 und die Frage, was ein Folgezug vom Vorzug sehen muss.
- **D2, Prompt-Architektur:** B2, B3, B13. Wie viele Regeln trägt ein Rollen-Prompt, wo stehen sie, was
  wiederholt sich am Ende? Ziel sind kürzere Rollen-Prompts mit festem Schluss.
- **D3, Router und Folgezüge:** B5, B11.
- **D4, Vorauswahl:** B6.
- **D5, Werkzeuge und Beschreibungen:** B8, B12, B9, die Datumsnamen aus PR #1865.
- **D6, Format und Robustheit:** B7.
- **D7, Latenz:** B10 und Latenz je Abschnitt über den ganzen Katalog.

Modellwechsel sind nicht Teil der Schleife, solange der Eigentümer nichts anderes entscheidet: Erst die
Architektur, dann das Modell. Der Katalog macht einen späteren Modellvergleich aber billig.

### Phase 5 — Tor vor dem Ausrollen

- Kein Agenten-relevanter Merge ohne Katalog-Lauf. Die Zahlen gehören in die PR-Beschreibung.
- Nach dem Ausrollen auf beiden Instanzen: die Browser-Abnahme (`smoke-tester`) plus 5 Gespräche aus dem
  Katalog live, die der Eigentümer im echten Chat nachspielt.
- **Dauerbetrieb:** ein nächtlicher Katalog-Lauf auf der Build-Box. Er meldet, wenn ein Bereich unter seine
  Grundlinie fällt. Das fängt auch Abweichungen von außen, etwa einen neuen Paperless-Pin oder ein
  Modell-Update.

## Was nicht dazugehört

- keine Einzelfixes außerhalb eines Durchgangs, auch nicht für die bekannten Befunde
- kein Lesen echter Gespräche oder Dokumente: Fehlerfälle aus dem Betrieb bringt der Eigentümer selbst ein,
  sonst gibt es nur Summen
- keine Cloud-Modelle als Richter oder Agent

## Aufwand und Last

- **Bau:** Phase 1 und 2 sind der größte Block, Datenwelt plus Läufer plus Platzhalter. Phase 3 kommt danach.
- **Modelllast je vollem Lauf:** etwa 300 Züge × 3 Wiederholungen × im Mittel 3 Modellaufrufe ≈ 2 700 Aufrufe,
  dazu Router und Richter. Bei rund 1,5 s je Aufruf dauert das etwa 1 bis 1,5 Stunden. `gpu-server.local` teilt seine
  4 Plätze mit anderen Diensten, deshalb laufen volle Läufe nachts. Tagsüber messen die Durchgänge die
  betroffenen Bereiche und vor dem PR einmal alles.

## Fragen an den Eigentümer

1. **Reihenfolge der Bereiche:** Welche drei sind dir am wichtigsten? Ich würde mit documents, general
   (Wissen/Gespräch) und smart_home beginnen.
2. **Eigene Fehldialoge:** Magst du Gespräche, die schiefgingen, als Text einbringen (Namen ersetzt)? Das sind
   die wertvollsten Fälle, und ich darf sie mir nicht aus der Datenbank holen.
3. **Richter-Kalibrierung:** Bist du bereit, einmal etwa 50 Antworten mit richtig/falsch zu bewerten?
4. **Modelllast:** Sind nächtliche Läufe von rund 1,5 Stunden auf `gpu-server.local` in Ordnung, und tagsüber
   kleinere?
5. **Annahmeregel:** Reicht „keine Verschlechterung über der Streuung“, oder willst du feste Zielwerte je
   Bereich (etwa ≥ 90 % je Gespräch)?
6. **Offene Arbeit:** Sollen PR #1865, der Paperless-Branch und der Verlauf-Entwurf bis zur Grundmessung
   ruhen und dann als Teil von D1/D5 gemessen werden? Das ist meine Empfehlung.
7. **xidra:** Bekommt xidra einen eigenen Katalogteil (Geschäftsdokumente, Twin) oder zunächst denselben?
