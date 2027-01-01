# Basalt 0.12.0 mit Qwen 4: Tesla V100 gegen RTX 5090

Stand: 2027-01-01. Vergleich der Engine Basalt 0.12.0 mit dem Modell Qwen4-35B-A3B (Gewichtsformat NVFP4)
auf zwei Karten: der RTX 5090 des GPU-Servers (Original-Basalt) und der Tesla V100 des Testsystems
(eigene Portierung). Gemessen mit dem Gesprächskatalog der Optimierungsschleife
(`bin/measure-conversation.py`, vgl. `docs/design/agent-optimization-loop.md`).

## Ergebnis

Vier Gespräche gleichzeitig, 262.144 Token Kontext je Gespräch, Denken aus, je 5 Wiederholungen,
Antwortschema mit Objekt-Hülle (`LLM_OPENAI_SCHEMA_OBJECT_ROOT=true`).

| | Tesla V100 (Portierung) | RTX 5090 (Original) |
|---|---|---|
| Chat, bestanden | 347 von 350 | 339 von 350 |
| Sprache, bestanden | 184 von 185 | 165 von 165 |
| Wissensschalter, bestanden | 35 von 35 | 35 von 35 |
| Chat, Sekunden je Zug (Mitte / 90 % / längster) | 14,9 / 27,4 / 40,1 | 2,2 / 3,1 / 12,3 |
| Sprache, Sekunden je Zug | 10,7 / 14,8 / 25,8 | 1,6 / 2,0 / 2,5 |
| Wissensschalter, Sekunden je Zug | 9,5 / 22,9 / 27,6 | 1,9 / 2,7 / 3,0 |
| Ganzer Katalog | 43 Minuten | 7 Minuten |
| Gemessen | 2027-01-01, 09:33–10:16 MEZ | 2026-12-30, 23:22–23:29 MEZ |

Lesart:

- **Tempo.** Die 5090 antwortet im Chat knapp siebenmal so schnell (Mitte), in der Sprache ebenso.
- **Qualität.** Die Portierung liefert auf der V100 kein erkennbar schlechteres Ergebnis als das Original
  auf der 5090. Dass sie besser sei, belegen die Zahlen nicht: die Läufe liegen zwei Tage auseinander, der
  Code-Stand unterscheidet sich, und der Sprachkatalog hatte beim 5090-Lauf 165 Züge (vor den
  Sprecherfällen), beim V100-Lauf 185.
- **Fehlschläge.** Auf beiden Karten liegt jeder Chat-Fehler in der Telefonie, fast alle im selben Gespräch
  (`telephony-new-voicemail`, die Frage nach Nachrichten auf der „Mailbox", vgl. D39): 5090 zehn von elf
  (beide Züge in allen 5 Wiederholungen, dazu einmal `telephony-answering-machine`), V100 drei von drei
  (nur der Folgezug, 3 von 5 Wiederholungen). Der eine Sprachfehler der V100 ist
  `voice-room-any-light-on-anywhere` (1 von 5).
- **Server.** V100: rund 3.350 Anfragen, 5 abgebrochen, keine mit Fehler.

Zum Vergleich dasselbe Modell auf llama.cpp (Q4_K_XL, ohne Hülle): V100 mit einem Gespräch 350 von 350,
185 von 185, 35 von 35; 5090 mit vier Plätzen 350 von 350, 159 von 165, 35 von 35 bei 6,5 / 12,8 s im Chat.

## Funktionsprobe auf der V100

| Punkt | Befund |
|---|---|
| `basalt --version` | `v0.12.0` |
| `basalt doctor` | „no problems found" (Tesla V100, Compute Capability 7.0, cuBLAS 12.9.2) |
| Laden des Modells | 64 s; 19,4 GiB auf der Karte, 15,6 GiB im Arbeitsspeicher |
| Fließtext, ein Gespräch | 104 Token/s Erzeugung |
| Antwortschema mit Objekt an der Wurzel | angenommen |
| Denken | aus über `--reasoning-effort none` (0 Denk-Token) |
| Hinweis des Servers | `mid_chain: device not covered` — die nicht verschmolzenen Rechenkerne laufen |

## Die Portierung

Basalt 0.12.0 selbst läuft nur auf Karten der Blackwell-Generation und lehnt die V100 ab. Die Grundlage ist
der öffentliche Fork `basalt-volta` (Zweig `volta-sync`, Stand upstream 0.11.0); in ihn wurde upstream
`v0.12.0` zusammengeführt.

- 58 Dateien mit Konflikten, 73 Stellen: 42 Dateien mechanisch aufgelöst, 16 von Hand für die V100
  umgesetzt; 9 weitere Baufehler außerhalb der Konfliktliste behoben.
- Bau: CUDA 12.8, `-DCMAKE_CUDA_ARCHITECTURES=70 -DBASALT_MODELS=qwen4exp`; Laufzeit braucht cuBLAS 12.
- CPU-Tests des Projekts: 224 von 228 bestanden, 2 übersprungen, 2 gescheitert (eine braucht `cuobjdump`,
  eine hat Prüfdaten nur für Blackwell).
- Der Stand liegt als lokaler Merge-Commit auf dem Zweig `volta-012` des Bau-Rechners, nicht veröffentlicht.

Stellen, an denen die Umsetzung die Rechenrichtigkeit berührt (von Hand umgesetzt, nicht aus dem Fork
übernommen): die Bit-Ebenen des int8-Kopfes (`i8_gemm.cu`, `head_topk.cu`, `i8p_head.cu`), die für die V100
geöffnete Kopfdatei `ptx_async.cuh`, die 64-Zeilen-Instanz in `mmq_fixup.cu`/`mmq.cuh`,
`hc_fp8_mix_stream.cuh` und das segmentierte GDN-Fenster (`gdn_window_seg.cu`). GDN-Fenster im
Stapelbetrieb sind weiterhin nicht portiert.

## Was offen ist

- **Vergleichstests der Rechenkerne.** Ein erster Durchgang (89 bestanden, 35 nicht) ist nicht verwertbar:
  währenddessen lud ein zweiter Modellserver auf dieselbe Karte, und ein Vergleichswert vom unveränderten
  Fork fehlt. Der Katalog zeigt, dass die Antworten stimmen; er ersetzt diese Tests nicht.
- **Dauerbetrieb.** Basalt belegt auf der V100 rund 21 GiB und 19 von 24 GiB Arbeitsspeicher; ein zweiter
  Modellserver passt nicht daneben.
- **Andere Aufgaben.** Gemessen ist nur der Agent. Ungemessen mit Qwen 4 bleiben Gedächtnis-Extraktion,
  Dokument-Fakten, Wissensgraph, Protokolle und Bildverstehen.

## Falle beim Messen

Ein Modellserver, der als systemd-Dienst mit `Restart=always` läuft, ist mit `docker stop` nur für die
Dauer von `RestartSec` aus. Zwei frühere V100-Läufe (Fork-Stand 0.9.0, 2026-12-31) liefen deshalb gegen
eine Karte, auf die der zweite Server etwa alle zwei Minuten neu zu laden versuchte; ihre Zahlen sind
verworfen und stehen hier nicht. Für eine Messung den Dienst über `systemctl stop` anhalten und danach
prüfen, dass er aus bleibt.
