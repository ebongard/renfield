---
paths:
  - "src/backend/services/agent_service.py"
  - "src/backend/prompts/agent.yaml"
  - "src/backend/api/websocket/chat_handler.py"
---
# Agent loop

Loaded only when `agent_service.py`, `prompts/agent.yaml` or the chat handler is read.

## 🛑 Gemessen wird am GESPRÄCH, nicht am Schritt
- Eine Änderung an Router, Vorauswahl, Prompt, Verlauf oder Agentenschleife wird mit
  `bin/measure-conversation.py` gemessen: echte Chat-Route, echter Router und Agent, Produktions-ConfigMap,
  Werkzeugantworten aus dem Fall. Vergleich gepaart (`compare`), Hold-out nie zum Bauen ansehen. Die
  Einzelschritt-Prüfstände sehen weder Verlauf noch Folgezug (95/95 grün, live 0/62). Plan und Zahlen:
  `docs/design/agent-optimization-loop.md`.
- 🛑 Der Prüfstand bildet die PRODUKTION ab, nicht den Code allein: Plugins der Instanz laden (`--plugin`,
  Flags per `--set`), Rollen wie beim Start filtern (`requires_tools`). Ohne beides sah der Router eine
  Rollenliste, die es live nicht gibt. Sprachweg: `--mode satellite`.
- 🛑 Zwei Stände NEBENEINANDER messen (beide Bäume gleichzeitig, je `--workers 1`), nie zu verschiedenen
  Zeiten: llama-server ist nicht bitgleich (Zwischenspeicher, gleichzeitige Prompts), knappe Entscheidungen
  kippen mit dem Serverzustand. Abhilfe ist Abstand in der Entscheidung, nicht ein deterministischer Server.
- Annahme über den Abstand: ein Durchgang, der einen knappen Abstand am entscheidenden Token unter Störung
  nachweislich vergrößert, wird angenommen, wenn der Katalog nebeneinander nicht schlechter wird (Design-Dok,
  Leitplanken). Fünf Wiederholungen allein sehen einen Zug, der im Fenster günstig steht, nicht.
- Zweistufige Vorauswahl (`services/tool_areas.py`, immer für eine Rolle ohne Werkzeugbereich): Bereiche = Rollen mit
  Werkzeugbereich, gezeigt mit ihrem `area`-Text aus `agent_roles.yaml`. Neue Rolle mit Werkzeugen → `area`
  (de/en) mitschreiben; ohne ihn sieht Stufe 1 die lange Router-Beschreibung. Der Name der leeren Wahl steht
  je Sprache in `agent.yaml` (`tool_area_none_name`) — ein englisches „none“ im deutschen Prompt zog Züge an.
- Gebundener Agentenschritt (`_build_agent_step_schema`, jeder Schritt): das Schema IST die Formenliste
  des Prompts. Eine neue Antwortform im Prompt (neuer Schlüssel, neue Aktion) braucht dieselbe Form im Schema,
  sonst verbietet die Grammatik, was der Prompt verlangt.
- Die Schlussform trägt nur die Entscheidung; die Antwort schreibt `_write_final_answer` als freien Text
  (ein ASCII-`"` im JSON-String schnitt Antworten ab). Die Schritte des Zugs stehen direkt vor dem
  Schrittauftrag am Prompt-Ende, nicht in der Mitte (dort rief qwen3.6 ein gelesenes Dokument erneut).
- 🛑 Kein Schalter für eine Verbesserung bestehenden Verhaltens: ein Pfad, die Messung vor dem Merge ist die
  Schranke (`CLAUDE.md`, Definition of Done 3). Schalter nur für neue Funktionalität.
- 🛑 Ein Zug, der nie endet, ist ein Befund, kein Warten: nach `RENFIELD_CONV_BENCH_TURN_TIMEOUT` (300 s)
  schreibt der Prüfstand den Await-Pfad jedes App-Tasks in `hang_stacks` und bricht das Gespräch ab.
  Vorher wartete `receive_json` ohne Frist, ein Lauf hing stundenlang (2026-12-23).

## 🛑 EINE Schleife: kein Router-Modell, kein Modell-Planer vor dem Agenten (Stufe 5)
- `AgentRouter.role_for_turn` entscheidet die Rolle eines Chat-Zuges. Eine Tatsache legt sie fest, ohne Modell
  (`settled_role`): Rollen-Hinweis der Palette, Rolle aus einer Korrektur, Kennung eines einzigen
  Bereichs (der Wissensbasis-Schalter legt KEINE Rolle fest, s. unten). Jeder andere Zug bekommt die Bereichsfrage
  (`choose_areas`) — die EINE Einordnung.
- 🛑 Genau EIN Bereich → der Zug läuft als ROLLE dieses Bereichs. Alles, was an der Rolle hängt, gilt damit wie
  immer: Werkzeugbereich, Unter-Absicht, `filter_agent_tools`, Ausgabeschranke, `agent_system_prompt`,
  Rollenmodell, Routing-Spur. Ein erster Entwurf ließ jeden Zug als `general` laufen und wählte den Bereich erst
  im Agenten — die rollenbezogenen Filter sahen dann nur `general` (Review 2026-12-27).
- Zwei Bereiche oder keiner → `general`, die Antwort geht als `chosen_areas` an den Agenten (er fragt nicht
  erneut). `[]` = kein Bereich = nur die bereichsübergreifenden Werkzeuge; `None` = Frage gescheitert, der
  Agent entscheidet. Die beiden nie mischen.
- 🛑 Nach gewähltem Bereich fällt eine gescheiterte Werkzeugstufe auf den BEREICH zurück, nie aufs ganze Register
  (`_preselect_tools` um `_choose_tools`). Die Korrektur-Festnagelung läuft auf jedem dieser Wege (`_pin_correction`).
- Was der Zug über den Nutzer weiß (`memory_context`, auch `retrieve_context` der Plugins), steht in der
  Bereichsfrage als Kontext, nicht als Anweisung. 🛑 Derselbe Text steht im Antwort-Prompt: eine Zeile, die zur
  Frage nicht gehört, färbt auf die Antwort ab — ein Plugin liefert sie nur, wenn die Frage sie trägt.
- Der Orchestrator führt nur noch einen Plan aus, den ein PLUGIN liefert (`pre_orchestration`).
  `test_single_agent_loop.py` hält die Aufrufe des Chat-Wegs am Syntaxbaum.

## 🛑 Werkzeugdaten stehen NICHT im Text des Verlaufs
- Eine Assistenten-Nachricht im Verlauf trägt als `content` nur die Antwort; die Werkzeugdaten liegen in
  `metadata.action_summary`, die gerufenen Werkzeuge in `metadata.tools_used`. EINE Stelle:
  `services/conversation_thread.py`. Den Block stellen nur die Leser dar, die Bezüge auflösen: Agentenprompt
  und Absichtserkennung (`with_tool_data`, Form byte-gleich wie früher); der Router bekommt Antwort +
  `[Rolle; Werkzeuge]` (`turn_header`), eine reine Gesprächsantwort nur die Antwort.
- 🛑 Stand der Block im Text, sah der Router Marke statt Antwort, und die werkzeuglose Rolle `conversation`
  ahmte ihn nach und behauptete Aktionen, die nie liefen. Die Schranke #1568 wirkt weiter, weil sie
  `action_summary` UND `tools_used` aus den Metadaten entfernt — ein neuer Verbraucher des Verlaufs liest
  `content`, nie den Block.

## Ein Abbruch ohne Ergebnis nennt den Fehler; unlesbares JSON bekommt EINEN zweiten Versuch
- `_build_summary_answer` ohne erfolgreiches Ergebnis, aber mit Werkzeugfehlern: die Antwort wird aus den
  Fehlermeldungen formuliert (`summary_prompt_failed`), nicht die nackte Entschuldigung. `data["incomplete"]`
  bleibt gesetzt — der Orchestrator behandelt den Bereich weiter als gescheitert.
- Ist die Agentenantwort leer oder KAPUTTES JSON (`_looks_like_json`), folgt ein zweiter Versuch
  (`retry_nudge` bzw. `retry_nudge_invalid_json`). Klartext bleibt die Antwort, ohne zweiten Aufruf; ein
  leerer zweiter Versuch überschreibt die erste Antwort nicht. Beides gemessen im Gesprächsprüfstand (D1, `docs/design/agent-optimization-loop.md`).

## Eine wiederholte Bitte am GERÄT ist eine neue — alles Hinausgehende nicht
- Der Stale-Error-Marker deckt nur GESCHEITERTE Züge. Für eine **erfolgreich** erledigte Aktion fehlte das
  Gegenstück: am 2026-10-26 antwortete der Agent auf „scanne nach haushalt" mit „ist bereits abgeschlossen,
  Dokument 515" und rief das Werkzeug nicht. 🛑 Die Frischeprüfung der Historie hat das erst sichtbar gemacht —
  vorher sah er die Fertigmeldung gar nicht.
- `conv_context_template` trägt dafür ZWEI Hinweise, und sie gehören zusammen:
  **(a)** eine wiederholte Bitte an einem **Gerät**, dessen Vorlage gewechselt sein kann (Scan, Zähler, Foto),
  ist eine neue Bitte → Werkzeug ausführen, und das alte Ergebnis nicht als das neue ausgeben.
  **(b)** alles, was etwas **hinausgibt** — Mail, Weiterleitung, Ansage, Ablage, Kauf — ist ausdrücklich
  ausgenommen: dort **zurückfragen** statt wiederholen.
- 🛑 Ohne (b) ist (a) gefährlich. Im Review zu #1410 belegt: der erste Entwurf nannte „schicke …", „lege … ab",
  und `send_email` ist ein aktives Werkzeug; `broadcast_announcement` warnt in der eigenen Beschreibung „Do NOT
  retry … (it would re-announce in the rooms that already played)". Der häufigste Auslöser ist harmlos gemeint:
  der Nutzer wiederholt, weil er die Antwort nicht gesehen hat. Beim Scan ist das Papier, bei der Mail der Empfänger.
- Beide Hinweise stehen in **de UND en**, gleich stark formuliert; ein Test prüft beide Hälften je Sprache.
  Ein Einheitentest kann nur zeigen, dass der Text im Prompt steht — nicht, dass das Modell folgt.

## Der Steuertext muss die VORAUSWAHL erreichen
- Die Vorauswahl sieht den VORHERIGEN Zug (`_preselect_thread`: Frage, Antwort gekürzt, genutzte Werkzeuge mit
  vollem Namen) direkt hinter der Aufgabe (D2). Ohne ihn kam „Doch nur halb" als Satz ohne Objekt an und das
  nötige Werkzeug fehlte. Ohne vorherigen Zug ist der Prompt byte-gleich wie vorher — wer
  `tool_preselect_prompt` abruft, übergibt `thread` (sonst bleibt `{thread}` wörtlich stehen).
- Zusatz je Modellfamilie: `agent.yaml` → `model_supplements` (Familie → Sprache → Schlüssel), gelesen von
  `prompt_manager.supplement()` (Familie = Anfang des Modellnamens), angehängt an GENAU zwei Stellen: Bereichsfrage
  (`tool_area`) und Werkzeugstufe (`tool_preselect`). 🛑 Ein Modell ohne Eintrag bekommt den gemeinsamen Prompt
  byte-gleich; ein Zusatz kommt nur hinein, wenn eine gepaarte Messung den Unterschied zwischen den Modellen zeigt.
- Raum-Kontext (`room_context_template`): Rangfolge genannter Raum → Raum des FORTGESETZTEN vorherigen Zugs → Raum des
  Geräts. Als die zweite Stufe fehlte, schaltete „und wieder aus" den Raum des Satelliten statt den des Vorzugs.
- 🛑 **Ein Prompt unter dem Raum-Vorgabewert nennt den Raum NICHT** (`room_default_prompts` in `agent.yaml`, heute
  `agent_prompt_smart_home`; `services/room_default.py`). Der bloße Name des Geräteraums zog auf qwen3.6 jeden
  Aufruf ohne Raum dorthin, auch den Folgezug eines Vorzugs in einem anderen Raum (20 von 20, mit jeder Regel).
  Stattdessen steht der Vertrag im ANGEBOTENEN WERKZEUG: die Beschreibung des Raum-Parameters sagt, was Weglassen
  heißt (`room_default_note`); ein Werkzeug, dessen Aufruf ohne Raum ALLE Räume meint (Home Assistant,
  `internal.device_controls`), bekommt `whole_house`. Gefüllt wird beim Ausführen (`AgentService._as_executed`);
  `whole_house` geht nie an das Werkzeug, und nur ein ausdrückliches true zählt (`"false"` als Text hätte sonst
  das Haus geschaltet). 🛑 Den Raum erfährt das Modell erst beim SCHREIBEN der Antwort (`final_answer_room`):
  ohne ihn lasen beide Modelle bei „Wie warm ist es hier?" alle Räume vor (10 von 10); dort wählt es keinen
  Aufruf mehr. Ebenso erfährt ein Folgezug nur als TATSACHE, dass der Vorzug woanders lief
  (`previous_turn_other_room`, aus `rooms_acted` am gespeicherten Zug; der Wortlaut ist gemessen, ein anderer
  wirkte auf Qwen 4 in 0 von 10). Vier gemessene Fallen:
  `whole_house` OHNE eigene Beschreibung (`room_default_whole_house_note`) setzte qwen3.6 beim einfachen Befehl
  auf true (20 von 20 — ein Raumbefehl haette das Haus geschaltet), eine laengere Beschreibung brach Qwen 4; derselbe Satz als Regel oder Block ließ qwen3.6 den Raum im Folgezug weg; ein Markerwert (`area: "*"`) griff auf
  Qwen 4 auf den einfachen Befehl über; ein Beispiel „Licht aus → …" gehört nicht in einen solchen Prompt. Ein
  weiterer Prompt kommt nur nach gepaarter Messung in die Liste, ein weiteres internes Werkzeug nur namentlich in
  `_INTERNAL_ROOM` (ein `room_name` ist anderswo eine FRAGE nach einem Raum).
- Die Bereichsfrage hat ihren EIGENEN Block zum Vorzug (`tool_area_thread`, `_area_thread`): er nennt den Bereich, den
  der Vorzug selbst festgehalten hat (`role_of`), und nur ersatzweise die Bereiche der dort genutzten Werkzeuge —
  ein Werkzeug, das zwei Bereiche führen, nannte sonst beide, und zwei Bereiche sind die offene Rolle. Mit dem Block der Werkzeugstufe ordnete Qwen 4 einen Folgezug nach dem Wortlaut der
  Vorantwort ein (11 von 20 statt 20 von 20). Die beiden Blöcke nicht wieder zusammenlegen.
- `_preselect_tools` ist eine eigene LLM-Schicht VOR dem Agenten. Fällt ein Werkzeug dort heraus, kann der Agent
  es nicht rufen, egal wie gut seine Beschreibung ist. Am 2026-10-26 fiel `scan_document` auf „scanne nach xidra"
  heraus (3 von 33) und der Agent griff `mcp.paperless.search_documents` — er suchte statt zu scannen.
- Der `tool_hints`-Eintrag aus `mcp_servers.yaml` geht dort **ungekürzt** mit (`ToolDefinition.hint`, getrennt von
  `description`, in der er auch steckt). `_PRESELECT_DESC_CHARS` beschneidet nur die generische
  Herstellerbeschreibung.
- 🛑 Die Grenze ist **abgeleitet**: die entscheidenden Riegel in den `internal.*`-Beschreibungen (die Sätze, die
  eine Fehlauswahl verhindern, etwa „Use it ONLY for an explicit announcement to everybody") beginnen bei Zeichen
  56/121/284/385/472 — 480 deckt alle. Kosten gemessen: bei 106 Werkzeugen 3063 Token bei 80 gegen 6829 bei 480,
  also 1,2 % gegen 2,6 % eines 262.144-Token-Fensters. Die alten 80 waren aus #312 und nie begründet.
- 🛑 Die Protokollzeile nennt die **Namen**, nicht nur die Anzahl: „3/33 tools selected" lässt offen, ob das
  Werkzeug nicht angeboten oder nur nicht gewählt wurde — zwei verschiedene Reparaturen.
- 🛑 Und `(in=…)` ist der Fingerabdruck des **fertigen Prompts** — Vorlage, Sprache, Nachricht und Werkzeugliste
  zusammen, nicht eine Auswahl daraus. Gleiche Signatur bei verschiedenem Ergebnis heißt: Eingabe identisch, das
  Modell hat gewechselt; andere Signatur heißt: ein Eingang hat sich geändert (Reihenfolge — `get_tool_names()`
  gibt Einfügereihenfolge, die eine Neuregistrierung umstellt —, ein Beschreibungs- oder Hinweistext, die
  Nachricht oder die Sprache). **Jede engere Auswahl macht diese Aussage falsch**, und genau das passierte in
  zwei Fassungen hintereinander: erst fehlten Beschreibung und Sprache, dann die Nachricht (die Zeile zeigt nur
  `message[:60]`). `in=` steht auch auf allen vier Rückfallpfaden, die auf ALLE Werkzeuge zurückfallen. Auf DEBUG
  je Werkzeug ein Abdruck SEINER Zeile — die Namen allein sagten nur DASS sich etwas änderte, nie WAS.
  Ohne das kostete ein schwankender Fehlgriff am 2026-10-26 drei widerlegte Hypothesen, eine davon hätte die
  Trefferquote von 14/15 auf 7/15 gesenkt.
- 🛑 **Eine Nutzerkorrektur überstimmt die Vorauswahl — und zwar der ganze SERVER.** „Korrigieren & neu
  beantworten" zeigt den SERVERNAMEN („Scanner") und schickt als Wert das ERSTE Werkzeug dieses Servers als
  Vertreter (`IntentCorrectionButton.tsx:57-67`). Bis 2026-10-26 leitete der Handler daraus nur die ROLLE ab —
  die in jedem gemeldeten Fehlgriff schon die richtige war —, die Korrektur blieb also wirkungslos. Genau den
  Vertreter festzunageln wäre ebenso falsch: der Nutzer meint den Server, nicht `list_scanners`.
  `_tools_pinned_by_correction`: `mcp.<server>.<tool>` → alle Werkzeuge des Servers, `internal.<x>` → genau eines,
  `knowledge.ask`/`general.conversation` → nichts.
  🛑 **Die Korrektur muss an JEDEM Einstieg weitergereicht werden** — `agent.run` im `chat_handler`, der REST-Pfad
  (`routes/chat.py`, Rückfall wenn die WS-Verbindung noch nicht steht) und `run_orchestrated`, das sie per
  `**agent_kwargs` weitergibt. Alle drei fehlten zuerst; `test_agent_run_call_sites_forward_correction.py` hält
  die Klasse. Die Festnagelung läuft VOR dem Null-Werkzeuge-Rückfall, sonst geht sie genau dort verloren.
  🛑 Das Auswahlmenü holt die MCP-Einträge nur für **Admins** (`IntentCorrectionButton.tsx:114-117`,
  `/api/intents/status` ist admin-gated). Für alle anderen bleiben zwei Kern-Einträge, die nichts festnageln —
  die Korrektur ist dort wirkungslos, und das ist eine offene Entscheidung, keine Reparatur.
  🛑 Festnageln heißt ANBIETEN, nicht benutzen: der Agent sieht das Werkzeug, wählt aber weiter selbst. Eine
  Zeile sagt immer, was die Korrektur bewirkt hat (`pinned N, M newly added`) — fünf verschiedene Fälle sahen
  vorher gleich aus, nämlich still.
  🛑 **Eine GESPEICHERTE Korrektur wirkt im späteren Chat über denselben Weg.** Der Handler sucht sie vor der
  Bereichsfrage (`similar_tool_corrections`, Typen `intent` UND `agent_tool` — das Chat-Menü schreibt `intent`,
  der Agent las bis 2026-12-29 nur `agent_tool`, also nichts) und reicht sie dem Agenten (`knows_corrections`).
  Ihre Werkzeuge kommen aus dem Verzeichnis der offenen Rolle, durch den Plugin-Filter der Rolle DES ZUGS
  (`tools_a_stored_correction_names`), und treten dem Verzeichnis des Zugs bei, bevor die Werkzeugstufe
  festnagelt. Die Bereichsfrage erfährt NICHTS davon: gemessen folgte ein Modell einem solchen Hinweis, das
  andere blieb in 10 von 10 beim alten Bereich. Sie setzt auch keine Rolle fest (anders als die Korrektur DIESER
  Nachricht): Ähnlichkeit ist kein Beleg, dass dasselbe gefragt ist.
- 🛑 `AGENT_PRESELECT_PROMPT_DUMP` (dunkel) gibt den VOLLEN Prompt aus — eigener Schalter, nicht `LOG_LEVEL=DEBUG`:
  die Senke ist global und einstufig, ein DEBUG-Lauf schriebe auch gespeicherte Nachrichten mit. Der Prompt trägt
  die Nachricht ungekürzt.
- 🛑 `AGENT_PROMPT_DUMP_DIR` + `AGENT_PROMPT_DUMP_SESSION_PREFIX` (#1793, `services/agent_prompt_dump.py`) schreiben
  die VOLLE Anfrage jedes Agenten-LLM-Aufrufs in eine Datei, nie ins Protokoll. Jede Aufrufstelle baut EIN
  kwargs-Dict und gibt dasselbe Objekt an `maybe_dump` und an `client.chat(**…)` — ein neuer Aufruf in der
  Schleife bekommt beides, sonst fehlt er im Mitschnitt (`test_agent_prompt_dump_loop.py` zählt Dateien gegen
  Aufrufe). Leeres Präfix = nichts.
- 🛑 Ein `hint` darf kein fremdes Gebiet beanspruchen. In der Rolle `general` (`mcp_servers: null`,
  `internal_tools: null`, zugleich Rückfall des Routers) liegen ALLE Werkzeuge in einer Liste; ein Rollenzaun aus
  `agent_roles.yaml` greift dort nicht. Ein unbedingtes „<Wort> heißt immer X" zieht die Geschwister mit herein.
- 🛑 **Das Modell folgt den BEISPIELZEICHENKETTEN, nicht der Regel.** Am 2026-10-27 am echten Prompt gemessen
  (Signatur-Abgleich, nicht Nachbau): der `scan_document`-Hinweis nannte „scanne nach xidra" und „scanne nach
  Haushalt" als Beispiele — **nur diese beiden Schreibweisen trafen**. `household`, im selben Hinweis als *Wert*
  genannt, aber nie nach „scanne nach", fiel durch; ebenso jedes Ziel mit Bindestrich (`x-idra`, der gemeldete
  Fall). Mehr Beispiele heilen das nicht, sie SIND der Fehler. Ein Hinweis muss die **Schreibweise entwerten**
  („unabhängig davon, ob englisch, groß oder mit Bindestrich") statt einen weiteren Fall aufzuzählen.
- 🛑 **Eine Grammatikregel gehört in die VORLAGE, nicht in den Hinweis.** Im Hinweis braucht sie Beispiele, und die
  prägen wieder Zeichenketten: ein Suchbeispiel „scanne x-idra nach <X>" liess den gemeldeten Fall von 3/3 auf 0/3
  fallen. Als Grundregel in `tool_preselect_prompt` (nur `de`, mit Platzhalter `X`) wirkt dieselbe Regel: Hinweis
  allein 89 %, Grundregel allein 88 %, **zusammen 95 %** gegen 70 % ohne beides. Gegengeprüft, dass sie fremdes
  Gebiet NICHT übernimmt: `internal.bluetooth_scan` bleibt bei „scanne nach Bluetooth-Geräten" 20/20.
- 🛑 **Vor jeder Änderung an einem Hinweis messen:** `bin/measure-preselect.py` spielt den per
  `AGENT_PRESELECT_PROMPT_DUMP` eingefangenen ECHTEN Prompt wiederholt und verschränkt durch und prüft über
  `--verify-signature`, dass es der aus dem Protokoll ist. Vier Fassungen, die „offensichtlich besser" aussahen,
  massen schlechter (70/74/89 % gegen 95 %).
- 🛑 **Mess-Falle: ein Eintrag der Werkzeugliste geht über ZEILENUMBRÜCHE.** Beschreibungen enthalten Umbrüche; wer
  mit `startswith("- ")` zählt, misst nur die erste physische Zeile. So entstand zweimal der Befund
  „`scan_document` ist 102 Zeichen lang und trägt keinen Hinweis" — der Eintrag war 1936 Zeichen lang und trug ihn
  vollständig. Ein Eintrag reicht von `^- ` bis zum nächsten: `re.split(r"(?m)^- ", prompt)`.
- Interne und Föderations-Werkzeuge tragen **keinen** `hint` — ihre Anleitung steht in der Beschreibung, und
  darum muss die Grenze dafür reichen. Wer eine neue Werkzeugquelle anbindet, entscheidet: Hinweis anlegen oder
  die Anleitung in die ersten `_PRESELECT_DESC_CHARS` Zeichen setzen.

## Die POSITION einer Regel schlägt ihren Wortlaut (2026-12-22)
- Langer Verlauf + Erinnerungsblock (~16 000 Zeichen zwischen REGELN und Prompt-Ende) überstimmt eine Regel weiter
  oben: am mitgeschnittenen echten Prompt suchte der Dokument-Agent 62/62 nur in Paperless, obwohl „IMMER BEIDE
  Quellen" in den REGELN stand. Mehr Wortlaut an der Regel oder im Verlaufsblock: 0/30; neutrale statt
  Werkzeugnamen im Verlauf: 0/10. Dieselbe Regel direkt vor `{step_directive}` oder vor dem Verlaufsblock: je 16/16. Darum steht sie in `agent_prompt_documents` (de + en) dort als `ERINNERUNG`/`REMINDER`,
  wortgleich mit der Regel (`test_agent_prompt_documents_reminder.py`).
- 🛑 Eine Erinnerung VERDRÄNGT, was sie nicht nennt: mit nur „beide Quellen" schrieb das Modell bei „… für 2025"
  die Jahreszahl in den Suchtext statt ein Datumsfilter zu setzen (0/5, vorher 5/5). Darum trägt sie auch die
  Zeitraum-Regel (Zeitraum = Dokumentdatum, `date_from`/`date_to` in beiden Werkzeugen): danach 4/4 in jedem
  Jahres- und Verlaufsfall (`bin/agent-step-cases-doc-search.json`, `qwen3.6`, 2026-12-22). Was eine neue
  Erinnerung nennt, misst man gegen ALLE Regeln des Prompts, nicht nur gegen die eine.
- Die Erinnerung trägt auch die Fristen-Ausnahme (Fälligkeit ≠ Dokumentdatum). Gemessen 2027-01-01, `qwen3.6`, im
  Wechsel über 15 Läufe: „vom letzten Jahr" und „am Tag X hochgeladen" damit fast immer richtig, ohne fast nie. Die
  Fristen-Frage selbst bleibt ein Münzwurf (rund die Hälfte, abhängig von der Reihenfolge der Läufe): darum findet
  die Faktensuche einen Fakt auch über SEIN Fälligkeitsdatum im Fenster (`DocumentDateWindow.sql(own_date=…)`).
- 🛑 Der Prüfstand (`bin/measure-agent-step.py`) baut weder echten Verlauf noch Erinnerungen und war vorher grün
  (`qwen3.6`, 13 Dokumentfälle × 5 + 5 Verlaufsfälle × 6, 95/95) — ein grüner Prüfstand widerlegt einen Live-Fehlgriff nicht. Den echten Prompt fängt `AGENT_PROMPT_DUMP_DIR`
  mit dem Präfix GENAU der betroffenen Sitzung ein; danach abschalten.
- Der Verlauf trägt je Zug JEDES Werkzeugergebnis mit Daten, in Aufrufreihenfolge (`chat_handler._agent_results`);
  im Prompt bleiben je Ergebnis die ersten drei Einträge (`_compress_history_message`, Grenze je Ergebnis, nicht je Zug).

## Stale-error marker — the two halves must stay together
- A failed tool turn is persisted with `action_success: False` in the message metadata.
- The `conv_context` builder in `services/agent_service.py` prepends `[VORHERIGE_FEHLGESCHLAGENE_AKTION]` to those
  assistant messages when it re-injects history into the next agent turn.
- The `conv_context_template` in `prompts/agent.yaml` carries the matching hint (in both the de and the en variant): marker
  lines are HISTORICAL, not current state — so a repeated user request RE-RUNS the tool instead of echoing the old
  error.
- Never rename the marker, drop the hint, or change the `action_success is False` test on one side only: without the
  hint the LLM treats the old failure as the present state and answers from it without calling the tool.

## …and the CONDITION BEFORE them is the third half (#1367)
Both halves can be intact and the marker still never fire, because nothing ever writes `False`. Measured 2026-10-04:
- **`success` means "the outcome", never "the call came back".** `mcp_client._detect_inner_error` reads the TOP level
  of the payload: an explicit `success`/`ok` boolean DECIDES, and only without one do `error` (str) and a truthy
  `error_code` count. Our own servers answer `{"ok": false, …}` with neither `success` nor `error` — that shape was a
  silent success for months. Never recurse into nested payloads: a status tool answering `{"ok": true, "result":
  {"ok": false}}` reports a PAST failure, and the call did succeed.
- **The agent path needs its own carrier.** A failed step has no `data`, so it never reaches `agent_tool_results`;
  fixing only the detector moves `action_success` from `True` to `None`, which is just as unmarked. `chat_handler`
  therefore collects EVERY `tool_result` step as `agent_tool_outcomes` `(tool, success)` and
  `_failed_agent_actions` decides per tool name.
- **An action's outcome is its LAST attempt with that tool.** A rejected parameter the agent immediately retries is a
  recovery, not a failed turn; an unretried failure stays a failure even when a different tool succeeded afterwards
  (the measured shape: `route_scan` fails, a read tool then succeeds while the agent explains why).
- `action_success` has four consumers — this marker, `turn_extraction` (no memory from a failed turn), the kiosk role
  activity, and the follow-up chips. A fifth, the proactive intent-feedback frame, is deliberately fenced to the
  ranked-intent path (`not agent_used`): the agent path has no recognised intent to confirm.

## Die Vorauswahl scheitert nicht ungenau, sondern wirkungslos
Eine unparsbare Antwort der Werkzeug-Vorauswahl gibt `None` zurueck — und dann stehen ALLE Werkzeuge im
Agent-Prompt. Das ist kein Randfall: ohne Formatbindung ist die freie Antwort bauartbedingt moeglich
(2026-10-28 live: das Modell antwortete auf „scanne nach x-idra" in der Form eines Werkzeug-AUFRUFS).
Darum ist sie IMMER an ein Wurzel-Array mit `enum` gebunden (`_build_preselect_schema`), ohne Schalter: wo
er fehlte, packte Qwen 4 die Liste in 30 von 50 Zuegen in einen Codeblock (qwen3.6: 0), 2027-01-01.
🛑 **`maxItems` ist Pflicht, nicht Zierde.** `uniqueItems` wird von llama-server NICHT erzwungen; ohne
Laengengrenze wiederholt das Modell einen gueltigen Namen, bis das Budget aufgebraucht ist, und die Antwort
kommt ABGESCHNITTEN zurueck — unparsbar wie vorher. Ohne diesen Schluessel verschiebt die Bindung den Fehler.
🛑 **Die Quote aendert sich nicht** (90/95 beidseits). Wer hier Genauigkeit erwartet, misst das Falsche;
die Grammatikfrage sitzt im `tool_preselect_prompt`, und jede Aenderung daran geht durch
`bin/measure-preselect.py` — vier Review-Runden am Hinweistext ohne Messung kosteten acht Messrunden.
🛑 **Ein Schema ohne Objekt an der Wurzel nimmt nicht jeder Server.** llama-server erzwingt jede Wurzel,
Basalt antwortet mit 400. `LLM_OPENAI_SCHEMA_OBJECT_ROOT` laesst den Client verpacken und auspacken — nur
fuer solche Server setzen: auf llama-server verschob die Huelle die Bereichswahl von qwen3.6 (343 → 329).
🛑 **`{}` heißt KEIN Werkzeug, `None` heißt ALLE** (#1599, `AGENT_PRESELECT_EMPTY_MEANS_NONE`). Beide sind
falsy — `_preselected_tools` nie per Wahrheitswert lesen, nur `is not None` / `isinstance(…, dict)`; ein AST-Test
hält die Klasse. Eine leere Liste läuft weiter durch die Korrektur-Festnagelung: sie ist der Ausweg aus einem falschen `[]`.

🛑 **Das Angebot ist auch die Grenze beim AUSFÜHREN (D40).** Jeder Schritt löst den Werkzeugnamen über
`_resolve_offered` auf, Einzel- und Parallelpfad: ein Name, den das Register kennt, der Zug aber nicht angeboten
hat, wird wie ein unbekannter abgelehnt. Kein Aufruf von `tool_registry.resolve_tool_name` an anderer Stelle der
Schleife (`test_offer_is_the_execution_boundary.py`, am Syntaxbaum). `None` = keine Vorauswahl = ganzes Register.

## Ein angestossener Vorgang ist kein Fehlschlag
Der Geraete-Hinweis („eine wiederholte Bitte an einem GERAET ist eine NEUE Bitte") loeste sich SELBST aus: nach
dem erfolgreichen Werkzeugaufruf steht derselbe Vorgang als ERLEDIGT im Kontext — vom Agenten gerade erzeugt —
und der Hinweis verbot `final_answer` und forderte einen neuen Aufruf. 2026-10-29: Scan in Schritt 1 gestartet
(Job 22 s spaeter `done`), zwei Nachrufe auf „laeuft bereits", Schleifenerkennung, Zug als Fehler gemeldet.
Der Hinweis gilt jetzt nur fuer FRUEHERE Zuege; wer in DIESEM Zug schon erfolgreich war, meldet mit `final_answer`.
🛑 **`_failed_agent_actions` nimmt bewusst den LETZTEN Versuch je Werkzeugname** (fail→success = erholt). Die
Gegenrichtung success→fail war nicht bedacht: ein Werkzeug, das einen Hintergrundauftrag STARTET, hat seine Wirkung
beim ersten Erfolg. Darum nimmt das Urteil ein Werkzeug aus, das (a) im Zug schon klappte UND (b) dessen
Wiederholung die Schleifenerkennung selbst abbrach — beides, nie nur eines. Der Abbruchgrund reist als
`AgentStep.abort_reason` mit, NICHT als Inhaltstext: `content` kommt aus dem Prompt-Katalog und ist uebersetzt.
🛑 **`chat_handler` urteilt an ZWEI Stellen** (Orchestrator- und Einzelrollen-Pfad). Eine zu verdrahten und die
andere zu vergessen ist der Normalfall des Irrtums; ein AST-Test haelt fest, dass beide die Menge uebergeben.
🛑 **Zwei Nachrufe reichen schon** (2026-11-08, #1508): Start, EIN Nachruf auf „busy", `final_answer` — die
Schleifenerkennung (3 identische) feuert nie, der Hinweis hielt das Modell nicht ab. Darum fuehrt die Schleife ein
Werkzeug aus `_STARTS_BACKGROUND_JOB` (heute `scanner_jobs.SCAN_START_TOOL`) nach einem ERFOLG im selben Zug gar
nicht mehr aus: Ergebnis `success=True` mit `background_job_already_started` aus dem Katalog. Nur ein ERFOLG sperrt
(ein gescheiterter Start startete nichts), nur im selben Zug (ein neuer Zug ist eine neue Bitte).

## LLM server unreachable (#121)
- `utils/llm_client.is_llm_unreachable` is the ONE classification of "could not connect" (connect error/timeout,
  refused, ollama's bare `ConnectionError`; the httpx cause decides for openai's flattened types). A read timeout, a
  dropped connection or a 4xx/5xx answer is NOT unreachable and keeps its own message.
- Unreachable → `log_llm_unreachable` (ERROR with URL — scheme/host/port only — and how to check it) + the user gets
  `chat.error_llm_unreachable`, which names NO host: under auth every household member reads it. Agent loop and every
  `OllamaService` chat path go through it (`llm_failure_text`); an open LLM breaker answers `error_service_unavailable`
  in the chat language instead of "Fehler: Circuit Breaker aktiv".

## Formtreue einer Antwort ist modellabhängig — was ein neueres Modell aufdeckte
- 🛑 **Ein Kontextblock steht als BLOCK im Prompt: eigene Zeile, eigene Überschrift (#1799).** Was hinter
  `{history_prompt}` folgt, steht direkt nach dem letzten `</tool_result>`; eine nackte Zeile dort kippte die
  Antwortform (reva#379, Namensanker ohne Erinnerungen — seit #1801 steht er dort nur noch bei einer Frage nach dem
  eigenen Namen, `memory-extraction.md`). Kein Block-Platzhalter mitten in einem Satz — eine Regel
  nennt den Block in Worten. `test_prompt_context_blocks.py` prüft alle Kataloge.
- **`{"actions": [...]}` ohne `action` läuft seit #1725 ohne Nachfrage durch den Parallelzweig** — erst nachdem
  der die Riegel des Einzelpfads bekam (Abschnitt unten). Alle sieben `agent_prompt*`-Varianten lehren die Form in
  de UND en an derselben Stelle, mit derselben Regel („EIN Tool, oder mehrere UNABHÄNGIGE gleichzeitig");
  `test_agent_prompt_parallel_form.py` hält beide Sprachen und den Parser im Gleichschritt.
- **Der Wissensbasis-Schalter (`use_rag`) ist eine Vorgabe an die Schleife**, kein eigener Weg:
  `internal_filter_for_turn` bringt `internal.knowledge_search` in das Register der Rolle, die den Zug ohnehin
  führt (ein Bereich bleibt seine Rolle), `agent.request_knowledge_base()` heftet es ins Angebot und setzt den
  Prompt-Hinweis — nur wenn das Werkzeug im Register steht. Die gewählte Wissensbasis setzt der Server am
  `ActionExecutor` (`knowledge_base_id`), nie das Modell.
  🛑 Ein Hinweis für JEDEN Zug gehört in `{self_learning_blocks}` — `{room_context}` haben nur drei der acht
  Prompt-Varianten (smart_home, media, routine).
- **Der alte Router ist abgeschaltet, nicht entfernt** (`classify`, `SemanticRouter`, Modell-Planer): kein
  Produktionscode ruft ihn, `test_old_router_is_switched_off.py` hält das. 🛑 Entfernen erst nach Freigabe.
- **`_parse_agent_json` repariert nichts.** Der Schritt ist an ein Schema gebunden (erster Aufruf UND Nachfrage),
  die Antwort ist das Objekt. Was kein Objekt ist, geht in die Nachfrage der Schleife. 🛑 Keine Reparaturstufe
  wieder einbauen: sie lasen in 2376 Agentenaufrufen des Katalogs keine Antwort (beide Modelle, 2026-12-27) und
  verdecken sonst einen Endpunkt, der das Schema nicht durchsetzt.
- **Der typisierte Planer hat einen eigenen Prompt** (`orchestrator_detect_prompt_typed`): Regeln und Beispiele in
  der Objektform des Schemas. Array- und `null`-Beispiele neben einem Objektschema ergaben bei jedem Auftrag einen
  leeren Plan. 🛑 Beide Planer-Prompts von Hand im Gleichschritt halten; ein Test vergleicht die Regeln 3–5.
- Vor einem Modellwechsel messen: `bin/measure-*.py` und `bin/run_*_eval.py` (Fälle synthetisch, unter `bin/`).

## Der Parallelzweig trägt dieselben Riegel wie der Einzelpfad (#1722)
- `{"actions": [...]}` hat absichtlich kein `action` auf oberster Ebene; `_is_parallel_shape` nimmt die Form vom
  „missing action"-Retry aus. 🛑 Wer dort etwas öffnet, schaltet den Zweig ein — vorher lief er nur, wenn eine
  Antwort `action` UND `actions` trug.
- Ein neuer Riegel im Einzelpfad gehört auch in den Parallelzweig. Geteilt sind `_prepare_tool_call` (Anhänge,
  `$blob:`), `_summarize_tool_result` (Dateien in den Blob-Speicher, je Aufruf ein eigener Schlüssel) und
  `_tool_error_result`. Die Schleifenriegel zählen je SCHRITT (`count_tool_steps`); leer ist ein Werkzeug in
  einem Schritt nur, wenn ALLE seine Aufrufe leer waren.
- EIN Wiederholungsriegel für beide Pfade: `looping_tool` — derselbe Aufruf in JEDEM der letzten drei Schritte.
  Ein Vergleich je Aufruf übersah `[A, B]` dreimal (endet auf `B, A, B`), einer je Schritt den Wechsel
  `A`, `[A, B]`, `A`.
- 🛑 Hintergrundjob: das Geschwister in derselben Liste läuft nicht, übernimmt aber den AUSGANG des ersten Starts.
  Ein vorab gemeldetes „läuft bereits" nach gescheitertem Start sperrte den Scan für den ganzen Zug.
- 🛑 `AGENT_MAX_PARALLEL_CALLS` (5): eine längere Liste führt NICHTS aus. Derselbe Aufruf zweimal in einer Liste
  ist ein Aufruf. Ohne beides fächert EINE Antwort beliebig viele Mails oder Ansagen auf.
- Schritte stehen in `context.steps` als Aufruf/Ergebnis-PAARE, auch wenn erst alle Aufrufe hinausgehen:
  `ToolOutcomeService.record_from_steps` paart einen Aufruf mit dem Schritt danach.
- Ein Eintrag läuft als Einzelaufruf; Unbekanntes wird beim Namen bzw. nach FORM gemeldet (nie der Inhalt eines
  Eintrags); eine eingewickelte `final_answer` ist die Antwort; `action` auf oberster Ebene gilt, wenn in der
  Liste nichts lauffähig ist. Parameter, die kein Objekt sind, führen das Werkzeug NICHT mit Vorgaben aus.
- Vorschau (`action_required`) im Parallelschritt: JEDE Vorschau des Schritts wird wörtlich gezeigt (jede hat
  eine offene Anfrage hinterlassen), eine Bestätigungskarte. Was die Geschwister ergaben, steht davor — in einer
  Liste ist kein Eintrag Mittel für einen anderen, und der Zug endet hier. Die Vorschau selbst geht nie durchs Modell.
- 🛑 `abort_reason` steht am `error`-Schritt des Abbruchs. `chat_handler._note_agent_step` liest ihn von JEDEM
  Schritt; nur an `tool_result` gelesen, griff die Ausnahme aus #1426 nie.
- **Ein Plan braucht zwei verschiedene Rollen (D34).** `detect_multi_domain` gibt `None` zurück, wenn alle Teile
  dieselbe Rolle nennen: sonst läuft der Agent dieser Rolle zweimal auf Hälften einer Anfrage (zwei Erinnerungen
  statt einer). Die Prüfung nicht lockern; ein Plan mit einer zweiten Rolle bleibt unberührt.
  Der Chat-Weg ruft `detect_multi_domain` seit Stufe 5 nicht mehr.
