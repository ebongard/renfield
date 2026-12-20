# Qwen4-35B-A3B gegen qwen3.6 — Messung vom 4./5. Dezember 2026

**Urteil:** noch nicht wechseln. Qwen4 ist in der Qualität gleichauf mit qwen3.6, auf der
RTX 5090 aber in jeder gemessenen Konfiguration etwas langsamer, und der schnellste Weg
(Strata, GGUF-Route) kann in der ausgelieferten Version weder Bilder lesen noch MTP nutzen.
Auf der Tesla V100 ist Qwen4 über diesen Weg so schnell wie qwen3.6.

Dieses Dokument hält fest, was gemessen wurde, wie, und welche Fallen auf dem Weg lagen.
Rechnernamen folgen `docs/GPU_TOPOLOGY.md` (5090-Host, V100-Container).

## 1. Frage und Aufbau

Kann Qwen4-35B-A3B das Hauptmodell qwen3.6 (35B-A3B, Q4_K_XL, llama-server) eins zu eins
ersetzen — für Chat, Agent, RAG, Extraktion und Bilder?

| | 5090-Host | V100-Container |
|---|---|---|
| Karte | RTX 5090, 32 GB, sm_120 | Tesla V100 PCIe, 32 GB, sm_70 |
| Rolle | Produktion | Testsystem und kalter Ersatz |
| Arbeitsspeicher | 45 GB | 14 GB (für Strata zeitweise 26 GB) |
| Modelldateien | Netzlaufwerk (NFS) | lokale SSD |

Gemessene Wege für Qwen4:

1. **llama.cpp** (master `a274a39`, erste Version mit Qwen4-Unterstützung), ggml-org `Q4_K_M`.
2. **Strata 0.2.27 mit dem offiziellen `.strata`-Paket** („Ultra", Engine `strata-q4-lite` 0.1.74).
3. **Strata 0.2.27 über die GGUF-Route** mit Unsloth `UD-Q4_K_XL` (zwei Teile, 24,7 + 11,5 GB).

Auf der V100 läuft Stratas CUDA-13-Engine nur über
[volta-forever](https://github.com/nbald/volta-forever) 0.1.6; die CUDA-12-Engine stürzt dort
beim ersten Vorwärtslauf ab (`attn_run: unspecified launch failure`, Xid 43).

## 2. Messverfahren

**Tempo** (`bench3.py`, OpenAI-Schnittstelle, Streaming, Denken aus):

- 5 Einzelanfragen mit je 512 Ausgabe-Tokens — Median in Tokens/s.
- 3 Durchgänge mit 4 gleichzeitigen Anfragen — Summe in Tokens/s.
- 3 lange Prompts (5090: rund 75 000 Tokens, V100: rund 52 000) — Lesegeschwindigkeit.
- Vergleichswert qwen3.6 jeweils am selben Tag, im Leerlauf und warmgelaufen.
- 5090: 256k Kontext, 4 Plätze. V100: 64k Kontext, 4 Plätze.

**Qualität** (Runner unter `bin/measure-*.py` und `bin/run_*_eval.py`, 3 Wiederholungen,
Planer 5): Agentenschritt, Absichtserkennung, Planer, RAG-Antwort, Extraktion
(Dokumentfakten, Protokolle, Paperless-Metadaten, PDF-Trennung, Titel, KG-Abfrage),
Wissensgraph, Gedächtnis, Zusammenführen. Alle Fälle sind synthetisch. Gemessen auf der
V100, alle drei Qwen4-Wege gegen denselben Code.

## 3. Tempo

### RTX 5090

| Modell und Weg | einzeln | 4 parallel | langer Prompt | Grafikspeicher |
|---|---|---|---|---|
| qwen3.6, llama.cpp (Produktion) | **245,6** | **495** | **12 400** | 28,5 GB |
| Qwen4, llama.cpp, n-Gramm-Tabelle im RAM | 184,9 | 437 | 12 480 | 27,0 GB |
| Qwen4, llama.cpp, Standard | 172 | 403 | — | — |
| Qwen4, llama.cpp, `--lazy-mode on` | 53 | 99 | — | — |
| Qwen4, Strata `.strata`-Paket | 52,3 | 56 | 2 700 | 31,0 GB |
| Qwen4, Strata GGUF, Tabelle auf NFS | 64–79 | 125 | 9 400 | 28,4 GB |
| Qwen4, Strata GGUF, Tabelle lokal | **226,3** | **420** | **9 600** | 28,4 GB |

Alle Werte in Tokens/s. Die llama.cpp-Zeilen für Qwen4 stammen vom 5. Dezember 01:50 Uhr
(qwen3.6 damals 243,5 / 500 / 14 400 bei 64k), die übrigen vom selben Tag ab 15 Uhr.

### Tesla V100

| Modell und Weg | einzeln | 4 parallel | langer Prompt | Grafikspeicher |
|---|---|---|---|---|
| qwen3.6, llama.cpp | **92** | **204** | **2 420** | — |
| Qwen4, llama.cpp (sm_70-Bau) | 48–63 | 125 | 1 900 | — |
| Qwen4, Strata `.strata`-Paket über volta-forever | 62 | 60 | 370 | 30,2 GB |
| Qwen4, Strata GGUF über volta-forever | **89** | **186** | **2 400** | 29,4 GB |

### Was die Zahlen sagen

- Das offizielle `.strata`-Paket ist auf beiden Karten der langsamste Weg. Das deckt sich mit
  den offenen Meldungen im Strata-Verzeichnis
  ([#7925](https://github.com/Niko1221/Strata/issues/7925),
  [#7953](https://github.com/Niko1221/Strata/issues/7953),
  [#7946](https://github.com/Niko1221/Strata/issues/7946)).
- Die hohen Zahlen aus dem Netz (226 Tokens/s ohne, 299 mit MTP auf einer 5090,
  [#7785](https://github.com/Niko1221/Strata/issues/7785)) stammen von der GGUF-Route und
  von noch nicht veröffentlichten Entwicklerständen. Die 226 ohne MTP haben wir exakt
  nachgestellt; MTP meldet die ausgelieferte Engine als „noch nicht enthalten".
- Die „rund 100 Tokens/s auf einer V100" aus der volta-forever-Anleitung gelten für
  Qwen3.5/3.6, nicht für Qwen4.

## 4. Qualität (V100)

| Prüfung | qwen3.6 llama.cpp | Qwen4 llama.cpp | Qwen4 Strata GGUF |
|---|---|---|---|
| Agent: richtige Aktion | 141/150 | 144/150 | 144/150 |
| Agent: Schleife korrekt | 150/150 | 150/150 | 150/150 |
| Agent: gültiges JSON | 150/150 | 150/150 | 147/150 |
| Agent: kein Beitext | 150/150 | 132/150 | 147/150 |
| Planer: Aufteilung | 75/75 | 7/75 → 45/45 | 75/75 |
| Planer: Einzelbereich | 30/30 | 30/30 | 30/30 |
| Planer: Weitergabe an Partner | 75/125 | 96/125 | 80/125 |
| Absicht erkannt | 130/150 | 134/150 | 132/150 |
| RAG: zitiert die Quelle | 103/105 | 104/105 | 105/105 |
| RAG: lehnt ab, wenn nichts da ist | 18/21 | 21/21 | 20/21 |
| RAG: Fakten richtig | 84/84 | 84/84 | 84/84 |
| Wissensgraph | 9/9 | 9/9 | 9/9 |
| Gedächtnis-Extraktion | 27/27 | 21/27 | 21/27 |
| Zusammenführen ohne Verlust | 33/39 | 30/39 | 30/39 |
| Paperless: Korrespondent | 30/33 | 33/33 | 33/33 |
| PDF-Trennung: gültiges JSON | 24/24 | 4/24 | 24/24 |
| Protokolle: gültiges JSON | 18/18 | 14/18 | 15/18 |
| Dokumentfakten: gültiges JSON | 14/33 | 0/33 | 0/33 |
| Bilder | 6/6, 38/38 | mindestens gleich | nicht möglich |

Die Agent-Zeilen der llama.cpp-Spalten stammen aus den Läufen nach der Korrektur der
Agentenschleife (siehe unten), die übrigen aus den Läufen davor.

Befunde:

- **Planer „7/75" war kein Modellfehler.** Die Beispiele im Prompt zeigten ein Array oder
  `null`, das erzwungene JSON-Schema verlangte `{"sub_queries": [...]}`. Qwen4 antwortete
  dann leer. Mit Beispielen in Objektform trifft Qwen4 alle Fälle, qwen3.6 bleibt gleich.
- **Fehler in der Agentenschleife, modellunabhängig.** Eine reine `{"actions": [...]}`-Antwort
  wurde vom Wächter „fehlende Aktion" verworfen und neu angefordert. Qwen4 löste das häufiger
  aus als qwen3.6. Gemessen wurde mit einer Schleife, die diese Form durchlässt; ins Backend
  ist das NICHT übernommen, weil dem Parallelzweig die Riegel des Einzelpfads fehlen (#1722).
  Die Zeile „Agent: Schleife" gilt also für den Stand nach #1722, nicht für main.
  Nachtrag: mit #1725 hat der Parallelzweig die Riegel bekommen und die Form läuft durch; seither
  lehren auch die englischen Agent-Prompts sie (zuvor nur die deutschen).
- **Qwen4 setzt JSON gern in Code-Blöcke** und schreibt in JSON-Zeichenketten „…" mit einem
  ASCII-Schlusszeichen. Die Parser kommen damit zurecht; „gültiges JSON" im strengen Sinn
  fällt deshalb in einigen Extraktionsreihen ab, der Inhalt stimmt.
- **Schwächer als qwen3.6:** Gedächtnis-Extraktion (zwei strittige Fälle) und Zusammenführen.
- **Besser als qwen3.6:** Agent (richtige Aktion), Ablehnen ohne Quelle, Korrespondent.
- **Der Router läuft nicht auf dem Hauptmodell**, sondern auf einem kleinen Modell in Ollama.
  Router-Zahlen sagen nichts über einen Tausch des Hauptmodells.
- **Antwortzeiten auf Strata auffällig:** trotz höherer Tokens/s lagen die mittleren
  Antwortzeiten in der Reihe teils über llama.cpp (Planer 3,4 s statt 1,1 s, Dokumentfakten
  47,5 s statt 22,4 s). Ursache nicht untersucht.

## 5. Fallen

1. **Vergleichswert unter Last gemessen.** Der erste Lauf verglich gegen ein qwen3.6, das
   20 Sekunden nach einem Neustart unter Verkehr stand (104 statt 245 Tokens/s). Vergleichswert
   immer im Leerlauf, warmgelaufen, mit denselben Schaltern und als Median messen — und gegen
   bekannte Zahlen prüfen, bevor man dem Vergleich glaubt.
2. **`--lazy-mode on` in llama.cpp** liest die n-Gramm-Zeilen von der Platte: 53 statt 185 Tokens/s.
3. **Qwen4 passt nicht mit den Produktionsschaltern:** ein gemeinsamer KV-Speicher bei 262k
   Kontext braucht einen 8,8-GB-Rechenpuffer und läuft über. Mit `--parallel 4` passt es.
4. **Strata `.strata`-Paket:** braucht vier Tokenizer-Dateien im Unterordner `tokenizer/`;
   ohne `--ple q4` verlangt es die 21,8-GB-Tabelle; `strata launch` kehrt nach dem Start
   zurück, ein Container ohne eigenen Einstiegspunkt endet also sofort.
5. **Strata GGUF-Route, Einrichtung:** schreibt eine 24-GB-Zwischendatei (`trunk40.gguf`) in
   den Modellordner und endet dann immer mit „Setup finished but no run config was written"
   ([#8043](https://github.com/Niko1221/Strata/issues/8043)) — obwohl die Konfiguration
   geschrieben ist. Abhilfe: den Server direkt starten,
   `serve/server.py --engine strata --config <json> --port N --parallel 4`.
6. **Strata GGUF-Route, Arbeitsspeicher:** lädt rund 24 GB Gewichte in den Arbeitsspeicher.
   Bei 14 GB Grenze beendet der Kernel die Engine ohne Fehlermeldung (SIGKILL).
7. **Die n-Gramm-Tabelle darf nicht auf einem Netzlaufwerk liegen.** Die Engine liest sie
   ungepuffert pro Token (`--ple-io direct`). Über NFS: 64 Tokens/s auf einer 5090, weniger
   als die V100 mit lokaler SSD. `--ple-io mmap` half nicht, weil neben den Gewichten kein
   Platz im Seitencache blieb. Mit der Tabelle auf lokaler Platte: 226 Tokens/s.
8. **volta-forever** macht die CUDA-13-Engine auf der V100 lauffähig; die in der Anleitung
   genannten Schalter (`STRATA_I8_SM70=0`, `CUDA_MODULE_LOADING=LAZY`) änderten nichts.

## 6. Was für einen Wechsel fehlt

- Tempo auf der 5090: einzeln 226 gegen 245,6; 4 parallel 420 gegen 495; langer Prompt 9 600
  gegen 12 400. Die Schwellen „einzeln ≥ 215" und „parallel ≥ 400" sind erreicht, „Prompt
  nicht langsamer als heute" nicht.
- Bilder: nur der llama.cpp-Weg kann sie, und der ist mit 185 Tokens/s der langsamere.
- MTP in der ausgelieferten Strata-Engine für die GGUF-Route.
- Der Einrichtungsfehler #8043.
- Qualitätsreihe und Tempo unter Dauerlast auf der 5090 (bisher nur kurze Messfenster).

Wieder prüfen, sobald Strata MTP und Bilder für die GGUF-Route ausliefert.

## 7. Bekannte Messgrenzen

Im Review der Messskripte gefunden, nach der Messung. Die Zahlen oben sind NICHT neu gemessen
(die Modelldateien sind gelöscht); die Grenzen wirken auf alle Modelle gleich, begünstigen aber
dasjenige, das öfter leere oder unlesbare Antworten liefert.

- **Abwesenheitsprüfungen bestehen auch bei leerer oder unlesbarer Antwort.** „Nichts erfunden",
  „kein Extra", „leer, wenn nichts da ist" (Extraktion, KG, Gedächtnis, Zusammenführen) sind dann
  wahr und bleiben im Nenner.
- **Planer „Einzelbereich" und „Weitergabe an Partner"** zählen einen leeren oder unlesbaren
  Plan als Treffer. Aussagekräftig ist nur „Aufteilung". Ob der typisierte Planer an war, steht
  nicht in den Messdaten.
- **Agent „Schleife"** zählt eine unlesbare Antwort als angenommen, wenn die Schleife sie als
  Rohtext-Antwort weiterreicht.
- **Bilder:** ein gescheiterter Aufruf erscheint als Fehlantwort statt als Fehler, und der
  Ollama-Rückfall ist nicht abgeschaltet.
- **RAG „nennt Quelle"** rechnet die Fälle mit, in denen die richtige Antwort keine Quelle hat.
- **Wiederholungen bei Temperatur 0** (Absicht, Planer, Bildabschrift) sind keine unabhängigen
  Stichproben; „n/3" ist dort etwa eine Messung.
- Kleinere: `--timeout` oder `--seed` allein schaltet die alten Läufer nicht in den Messmodus;
  die Absichtsmessung bricht bei einer Antwort `null` ganz ab.

**Stand 2026-12-06:** Die Messskripte sind korrigiert (#1723): eine unlesbare Antwort besteht
keine Abwesenheitsprüfung mehr und ist beim Planer ein Fehltreffer, die Schleifenprüfung verlangt
eine gelesene Form, der Bildlauf erkennt gescheiterte Aufrufe selbst, „nennt Quelle" lässt die
Fälle ohne Quelle aus, und jeder Bericht sagt, wenn seine Wiederholungen bei Temperatur 0 liefen.
Die Zahlen in diesem Dokument stammen aus der ALTEN Zählweise und sind mit einem neuen Lauf nicht
direkt vergleichbar: wer ein Modell gegen diese Tabellen hält, misst qwen3.6 mit denselben
Skripten neu. Das Urteil hängt nicht daran: es stützt sich auf Tempo, fehlende Bilder, fehlendes
MTP und den Einrichtungsfehler.

## 8. Rohdaten

Die Messskripte liegen in diesem Zweig unter `bin/`. Rohdaten, Protokolle und die
Laufskripte der Messung sind lokal archiviert (nicht im Repository):
`tmp/qwen4-eval-2026-12-05/` im Haupt-Checkout — `5090/`, `v100/`, `quality/`
(mit `compare-all.txt`) und `scripts/`.
