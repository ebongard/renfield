# Private Gesprächsschritte (Turn Privacy)

**Issue:** #1718
**Status:** Grundtypen gebaut 2026-12, dunkel hinter `TURN_PRIVACY_ENABLED` (Vorgabe `false`). An keinen
Einstiegspunkt angeschlossen: der Schalter hat im laufenden System derzeit keine Wirkung. Keine Migration,
keine Route, keine Oberfläche.

---

## 1. Ziel

Ein Gesprächsschritt soll als **privat** gelten können: sein Inhalt bleibt auf diesem Host. Die Entscheidung
trifft nicht der Kern, sondern ein Plugin (ein lokaler Klassifizierer). Der Kern stellt die Typen, die
Hook-Schnittstelle und die fehlersicheren Regeln. Hintergrund ist Datensparsamkeit; eine Rechtsnorm wird hier
nicht umgesetzt.

Diese erste Stufe liefert nur die Bausteine. Angeschlossen wird in eigenen Folge-PRs (§6).

## 2. Zustandsmaschine

`services/turn_privacy.py`, Klasse `TurnContext` (je Schritt ein Objekt, per Referenz durch den ganzen
Schritt gereicht, Identitätsvergleich). Der Zustand bewegt sich nur in Richtung privat:

| von | nach | durch |
|---|---|---|
| `unknown` | `normal` | `mark_normal()` (nur aus `unknown`, sonst wirkungslos) |
| `unknown` | `private` | `mark_private(source=…)` |
| `normal` | `private` | `mark_private(source=…)` |
| `private` | `private` | endgültig |

Eine direkte Zuweisung, die `private` verlassen würde, wirft `ValueError`. `dataclasses.replace` erzeugt ein
NEUES Objekt und lässt das private Original privat.

Ins Protokoll gehen nur zwei kurze Codes: die Quelle (`source`) und der Kanal, beide auf
`[A-Za-z0-9_.:-]` und 40 Zeichen reduziert. Nie Inhalt.

## 3. `open_turn` und die Fehlersicherheit

`open_turn(channel, session_id, user_id, message, lang, sticky_private=False)` baut den `TurnContext`:

1. `sticky_private=True` → privat (`source=sticky`), kein Hook wird gefragt. Gilt **auch bei ausgeschaltetem
   Schalter** — Entscheidung des Eigentümers: eine Unterhaltung, die einmal einen privaten Schritt hatte,
   bleibt privat, auch wenn der Schalter später ausgeht. Gelesen wird das Kennzeichen vom Aufrufer; eine
   Spalte dafür gibt es noch nicht (§6).
2. Schalter aus → kein Hook, Schritt bleibt `unknown`.
3. Schalter an → die `classify_turn`-Hooks entscheiden (`run_hooks_with_errors`):
   - irgendein Handler wirft → privat (`classifier_error`);
   - eine Antwort außer `"private"`/`"normal"`/`"unknown"`/None → privat (`classifier_malformed`);
   - die ganze Runde dauert länger als `CLASSIFY_TIMEOUT_SECONDS` (5 s) → Hooks werden abgebrochen, privat
     (`classifier_timeout`). Entschieden wird über die Uhr (`loop.time()` gegen eine Frist), nicht über das
     Eintreffen von `TimeoutError`: unter Python 3.11 gibt `asyncio.wait_for` das Ergebnis des Handlers zurück,
     wenn dieser den `CancelledError` verschluckt und verspätet antwortet. Dieselbe Frist hält den Läufer
     (`run_hooks_with_errors_until`) davon ab, danach noch einen Handler zu starten — sonst liefen die übrigen
     Handler nach einem verschluckten Abbruch ohne Grenze;
   - irgendein `"private"` → privat (`classifier`);
   - alle Antworten (mindestens eine) `"normal"` → normal;
   - sonst `unknown`. Ein Handler darf `turn.mark_private()` auch selbst rufen.

Die Zeitgrenze ist eine Sicherheitsgrenze, kein Stellrad, daher keine Umgebungsvariable. Derselbe Wert wie
`obligation_plugin_sources.HOOK_TIMEOUT_SECONDS`.

## 4. Registrierungsregel

`register_hook(event, fn, *, priority=0, local_only=False)`. `local_only=True` erklärt: der Handler behält
alles, was er bekommt, auf diesem Host. `is_local_only(event, fn)` ist nur wahr, solange `fn` mit Markierung
für genau dieses Event angemeldet ist (ein abgemeldeter oder unbekannter Handler gilt als nicht lokal).

Für `classify_turn` und `tool_policy` ist die Markierung **Pflicht** (`_LOCAL_ONLY_REQUIRED` in
`utils/hooks.py`): beide bekommen den Inhalt des Schritts (die Nachricht, die Parameter eines Werkzeugs), und
ein Klassifizierer, der die Nachricht hinausschickt, würde die Funktion aufheben. `register_hook` wirft daher
ohne Markierung — beim Laden des Plugins, nicht erst beim ersten Schritt; unter `PLUGIN_REQUIRED=true` bricht
das den Start ab.

Weitere Regeln:

- Ein Event mit eigener Registrierung (`collect_obligations`) verweigert `register_hook` auch mit
  `local_only=True`; der eigene Weg setzt nie eine Markierung.
- Eine erneute Anmeldung ohne Markierung erbt keine alte.
- `clear_hooks()` löscht alle Markierungen.
- Für alle anderen Events wird die Markierung nur gespeichert; der Versand filtert noch nicht danach (§6).

## 5. `tool_policy`

Vertrag (noch nicht gefeuert): am Werkzeug-Übergang (`ActionExecutor`) nach den Prüfungen des Hosts und vor
`verify_tool_call`. Antwort `{"allow": bool, "reason_code": str}` oder None. Policies verschärfen nur: ein
`allow: True` hebt keine Ablehnung auf. Ein Handler, der wirft, lehnt das Werkzeug ab. `reason_code` ist ein
kurzer Code, nie Inhalt.

## 6. Folgeplan

- [ ] `open_turn` an die Einstiegspunkte anschließen (Chat-WebSocket, Sprache, `/ws/device`, Telefonie,
      eingehende Föderation); ein `TurnContext` je Schritt durch den ganzen Schritt.
- [ ] Kennzeichen auf Unterhaltungsebene (`conversations.private_sticky`) mit Migration, Upgrade-Test gegen
      echtes Postgres und dem Lesen in den Einstiegspunkten.
- [ ] `tool_policy` im `ActionExecutor` feuern (erst Host-Prüfungen, dann Policies, dann
      `verify_tool_call`), dazu die Regel „privater Schritt nur mit host-lokalen Werkzeugen".
- [ ] Versand filtern: auf einem privaten Schritt rufen `run_hooks` / `get_hook_handlers` für inhaltstragende
      Events nur `is_local_only`-Handler.
- [ ] Sprachmodell-Weg privater Schritte nur zu host-lokalen Modellen; Erinnerung, Wissensgraph und
      Föderation auf privaten Schritten unterdrücken.
- [ ] Anzeige eines privaten Schritts in der Oberfläche.
- [ ] `.claude/rules/turn-privacy.md` mit dem ersten Punkt, sobald Invarianten im laufenden Pfad liegen.

Hinweise für den Anschluss-PR:

- `sticky_private` gilt auch bei `TURN_PRIVACY_ENABLED=false` (§3). Der Anschluss muss daher sicherstellen,
  dass bei ausgeschaltetem Schalter nichts das Kennzeichen auf Unterhaltungsebene setzt — sonst macht eine
  abgeschaltete Funktion Unterhaltungen trotzdem privat.
- Die Aufrufreihenfolge aus dem `tool_policy`-Vertrag in `utils/hooks.py` (Host-Prüfungen, dann Policies,
  dann `verify_tool_call`) muss beim Anschließen durch einen Test festgenagelt werden.

## 7. Tests

`tests/backend/test_turn_privacy.py`: Übergänge, Schalter, Klassifizierung, Registrierungsregel,
`clear_hooks`, Zeitgrenze (auch mit einem Handler, der den Abbruch verschluckt und verspätet `"normal"`
antwortet, und ohne Start weiterer Handler nach Fristablauf), Protokollhygiene, die Quelle jedes privaten Ausgangs, ein Abbruch der Runde von
außen (wird weitergereicht, nicht zu „privat durch Zeitgrenze"), die Identitätsprüfung der Markierung —
jede Verhaltensprüfung mit Gegenprobe. Von Hand geprüfte Mutationen (nicht eingecheckt):
Registrierungsregel entfernt, `wait_for` ohne Grenze, Markierungen beim `clear_hooks` nicht geleert,
eigener Registrierungsweg mit Markierung, Kanal roh protokolliert, Identitätsprüfung durch reine
Schlüsselprüfung ersetzt, `CancelledError` mit abgefangen, Markierung bei erneuter Registrierung nicht
entfernt, Zeitüberschreitung nur aus `TimeoutError` statt aus der Uhr, Fristprüfung im Läufer entfernt — jede lässt mindestens einen Test scheitern. Abdeckung: `services/turn_privacy.py` und
`utils/hooks.py` je 100 %.
