# Satellite OTA Update System

Over-the-Air (OTA) Updates für Renfield Satellites ermöglichen die Aktualisierung der Satellite-Software direkt aus dem Web-UI.

## Features

- **Versions-Tracking**: Jeder Satellite meldet seine Version bei der Registrierung
- **Update-Erkennung**: Automatische Erkennung, wenn neuere Versionen verfügbar sind
- **Web-UI Integration**: Update-Auslösung per Klick auf der Satelliten-Seite
- **Fortschrittsanzeige**: Echtzeit-Fortschritt während des Updates
- **Automatisches Rollback**: Bei Fehlern wird das Backup wiederhergestellt

## Architektur

```
┌─────────────────────────────────────────────────────────────┐
│                     Admin-Frontend                          │
│                   (SatellitesPage.tsx)                      │
│  - Version anzeigen pro Satellite                           │
│  - "Update verfügbar" Badge                                 │
│  - Update-Button + Fortschrittsanzeige                      │
└─────────────────────┬───────────────────────────────────────┘
                      │ POST /api/satellites/{id}/update
                      ▼
┌─────────────────────────────────────────────────────────────┐
│                     Backend API                             │
│  - GET /api/satellites/versions                             │
│  - POST /api/satellites/{id}/update                         │
│  - GET /api/satellites/{id}/update-status                   │
│  - GET /api/satellites/update-package                       │
└─────────────────────┬───────────────────────────────────────┘
                      │ WebSocket: update_request
                      ▼
┌─────────────────────────────────────────────────────────────┐
│                   Satellite (Pi)                            │
│  - UpdateManager: Download, Backup, Install, Rollback       │
│  - Sendet update_progress während Update                    │
│  - Neustart via systemctl                                   │
└─────────────────────────────────────────────────────────────┘
```

## Konfiguration

### Backend

Die "neueste verfügbare Version" wird **aus der gebündelten Satellite-Quelle gelesen**
(`__version__` in `renfield_satellite/__init__.py`) — nicht aus einer separaten
Variable. Das Backend-Image bündelt die Satellite-Quelle nach `/app/satellite`
(Dockerfile `COPY satellite /app/satellite`; die Quelle wird beim Build aus
`src/satellite/` in den Build-Context gesynct — siehe `deploy-production` Skill),
und `SatelliteUpdateService.get_latest_version()` liest die Version daraus. Dadurch
kann die angebotene Version nie von dem tatsächlich ausgelieferten Paket abweichen.
Ein neues Satellite-Release = `__version__` im Satellite-Repo erhöhen, Backend neu
bauen — kein Env-Bump nötig.

```bash
# Optionaler Fallback NUR falls die Quelle nicht gebündelt ist (lokale Dev /
# abgespecktes Image). Wird ignoriert, sobald /app/satellite vorhanden ist.
SATELLITE_LATEST_VERSION=1.4.0
```

> **Wichtig:** Ohne die gebündelte Quelle liefert `GET /api/satellites/update-package`
> einen 503 (kein Paket baubar). Der Build bricht laut ab, wenn `src/satellite/`
> nicht in den Build-Context gesynct wurde (Dockerfile-Assertion).

### Satellite

Der Satellite benötigt passwortlosen sudo-Zugriff für den Service-Neustart:

```bash
# /etc/sudoers.d/renfield-satellite
# Replace <satellite_user> with the username that runs the satellite service
# (default: `pi` on Raspberry Pi OS).
<satellite_user> ALL=(ALL) NOPASSWD: /bin/systemctl restart renfield-satellite.service
<satellite_user> ALL=(ALL) NOPASSWD: /bin/systemctl stop renfield-satellite.service
<satellite_user> ALL=(ALL) NOPASSWD: /bin/systemctl start renfield-satellite.service
```

## API Endpoints

| Endpoint | Methode | Beschreibung |
|----------|---------|--------------|
| `/api/satellites/versions` | GET | Alle Versionen abrufen |
| `/api/satellites/{id}/update` | POST | Update auslösen |
| `/api/satellites/{id}/update-status` | GET | Update-Status abfragen |
| `/api/satellites/update-package` | GET | Update-Paket herunterladen (ADMIN **oder** Download-Ticket, s. u.) |

### Beispiel: Versionen abrufen

```bash
curl http://localhost:8000/api/satellites/versions
```

```json
{
  "latest_version": "1.1.0",
  "satellites": [
    {
      "satellite_id": "sat-wohnzimmer",
      "version": "1.0.0",
      "update_available": true,
      "update_status": "none"
    }
  ]
}
```

### Beispiel: Update auslösen

```bash
curl -X POST http://localhost:8000/api/satellites/sat-wohnzimmer/update
```

```json
{
  "success": true,
  "message": "Update to v1.1.0 initiated",
  "target_version": "1.1.0"
}
```

## Update-Ablauf

```
┌─────────────────┐
│ update_request  │
└────────┬────────┘
         ▼
┌─────────────────┐     ┌─────────────────┐
│   Downloading   │────►│   Verifying     │
│    (0-40%)      │     │   (40-45%)      │
└─────────────────┘     └────────┬────────┘
                                 ▼
┌─────────────────┐     ┌─────────────────┐
│   Backing up    │◄────│   Extracting    │
│   (45-55%)      │     │   (55-70%)      │
└────────┬────────┘     └─────────────────┘
         ▼
┌─────────────────┐     ┌─────────────────┐
│   Installing    │────►│   Restarting    │
│   (70-90%)      │     │   (90-100%)     │
└────────┬────────┘     └────────┬────────┘
         │                       │
         ▼ Bei Fehler            ▼ Erfolg
┌─────────────────┐     ┌─────────────────┐
│    Rollback     │     │ update_complete │
│ backup → install│     │  new_version    │
└─────────────────┘     └─────────────────┘
```

### Update-Stages

| Stage | Fortschritt | Beschreibung |
|-------|-------------|--------------|
| `downloading` | 0-40% | Paket vom Server herunterladen |
| `verifying` | 40-55% | SHA256 Checksum prüfen; nach dem Entpacken die Signatur des Release-Manifests (Ed25519) |
| `backing_up` | 45-55% | Aktuelle Installation sichern |
| `extracting` | 55-70% | Paket entpacken |
| `installing` | 70-90% | Neue Version installieren |
| `restarting` | 90-100% | Service neu starten |
| `completed` | 100% | Update erfolgreich — **beendet den Lauf** |
| `failed` | - | Fehler aufgetreten — **beendet den Lauf** |
| `rolling_back` | - | Sicherung wird zurückgespielt — **beendet den Lauf** |

### Wann ein Lauf endet

`failed`, `rolling_back` und `completed` kommen als gewöhnliche
`update_progress`-Meldungen herein, **beenden aber einen Lauf**. `completed`
wird ausdrücklich VOR dem Neustart gemeldet, der das eigentliche
`update_complete` meist verschluckt — bliebe der Lauf deshalb auf
`in_progress`, würde die Zeitgrenze ein **erfolgreiches** Update eine
Viertelstunde später als gescheitert ausweisen. Das Backend setzt darauf `failed` und
übernimmt den Meldungstext als Fehlergrund. Bis #1209 galt jede
Fortschrittsmeldung als „läuft noch": ein zurückgerollter Lauf blieb dauerhaft
auf `in_progress`/`rolling_back` stehen, und weil der Fortschrittszweig keinen
Fehler mitgab, wurde ein bereits gesetzter Grund dabei auf `null` überschrieben
— ein hängendes Update ohne erkennbare Ursache.

Drei Regeln sichern das ab:

1. **Ein beendeter Lauf wird nicht zurückgeholt.** Der Satellit plant seine
   Fortschrittsmeldungen abgesetzt ein, während er die Endmeldung abwartet —
   eine nachlaufende Meldung ist also der Normalfall, keine Ausnahme. Sie darf
   einen `completed`- oder `failed`-Lauf nicht wieder auf `in_progress` ziehen.
   Ein **neuer** Lauf kann jederzeit starten; die Sperre gilt nur für
   Fortschrittsmeldungen.
2. **Jeder Lauf trägt eine Kennung** (#1280). Das Backend vergibt beim
   `update_request` eine `run_id`; der Satellit gibt sie in jeder
   `update_progress`-, `update_complete`- und `update_failed`-Meldung zurück.
   Eine Meldung mit **fremder** Kennung ist ein Nachzügler eines früheren Laufs
   und wird verworfen — sie kann einen inzwischen neu gestarteten Lauf nicht
   mehr beenden. Eine Meldung **ohne** Kennung stammt von älterer Firmware und
   wird wie bisher angenommen, denn über genau diesen Weg aktualisiert sich die
   Flotte; für solche Geräte bleibt die alte Grenze bestehen
   (`test_a_stray_terminal_frame_without_run_id_still_ends_the_current_run`).

   **Ein WS-Neuaufbau behält den Lauf.** Der Satellitenprozess behält seine
   Kennung über eine neue Verbindung hinweg; das Backend trägt deshalb Kennung
   und Laufzustand (Status, Stufe, Fortschritt, Fehler, Startzeit) auf den neuen
   Eintrag über — beim schnellen Neuaufbau vom alten Eintrag, sonst aus dem beim
   Abmelden bzw. bei der Heartbeat-Räumung geparkten Zustand. Kommt der Satellit
   während eines laufenden Updates mit genau der **Zielversion** des Laufs
   zurück, war die Installation erfolgreich und der Neustart hat die Endmeldung
   verschluckt: der Lauf wird als `completed` geschlossen. Mit jeder anderen
   Version (der alten nach einem Verbindungsabriss, einer dritten nach einer
   Hand-Installation) bleibt er `in_progress`, bis eine Endmeldung oder die
   Zeitgrenze ihn beendet. Auch ein **beendeter** Lauf (`completed`/`failed`)
   wird übertragen: Fehlermeldung und Status bleiben in der Admin-Ansicht stehen,
   bis der nächste Lauf beginnt — früher setzte jeder Neuaufbau sie auf `none`
   zurück. **Ein Backend-Neustart verliert den
   Lauf dagegen bewusst**: eine danach eintreffende Kennung gehört zu keinem
   bekannten Lauf und wird verworfen.

   Der Satellit setzt die Kennung erst, wenn er den Lauf tatsächlich
   angenommen hat. Eine Anfrage, die auf einen noch laufenden Lauf trifft,
   lehnt er unter IHRER Kennung mit `stage: "idle"` und
   `error: "update already in progress"` ab — nicht mit Stufe und Fehler des
   laufenden Laufs.
3. **Zeitgrenze als Auffangnetz.** Meldet ein Lauf innerhalb von
   `SATELLITE_UPDATE_TIMEOUT` (900 s) keinen Endzustand — etwa weil die
   Verbindung mitten im Install abriss —, beendet ihn der Kehraus als
   `failed`. Eine vom Satelliten bereits gelieferte Begründung bleibt dabei
   erhalten; nur wenn keine vorliegt, wird kenntlich gemacht, dass das Urteil
   vom Backend stammt.

### Was der Kehraus sonst noch tut

`cleanup_stale` trägt drei Zeitgrenzen, und bis #1209 lief keine davon, weil die
Funktion **keinen Aufrufer im Produktivcode** hatte. Sie zu takten schaltet alle
drei scharf, deshalb sind die beiden älteren dabei kalibriert worden:

* **Sicherungsnetz für ein hängendes Gerät** (`DEVICE_SESSION_TIMEOUT`, 120 s)
  gilt nur noch im Zustand `listening`. Es ist KEINE Aufnahmegrenze: die sitzt
  auf dem Satelliten (`vad_max_recording_seconds`, Flotte 60 s) und beendet die
  Aufnahme über `audio_end`, womit die Sitzung `listening` verlässt. Dieser Wert
  greift nur, wenn gar kein `audio_end` kommt, und muss deutlich über jeder
  Gerätegrenze liegen — sonst gewinnt er und verwirft die Aufnahme samt Puffer. Die Marke wird beim Weckwort gesetzt, und der ganze Zug —
  Spracherkennung, Agent, Modell, Sprachausgabe — läuft inline in derselben
  Empfangsschleife. Auf den ganzen Zug angewandt zerstörte die Frist die Sitzung
  mitten in der Antwort, und die fertige Antwort würde stumm verworfen.
* **Heartbeat-Räumung** (`DEVICE_HEARTBEAT_TIMEOUT`, 60 s) nimmt zwei Fälle aus:
  einen Satelliten mit laufender Sitzung (seine Lebenszeichen liegen ungelesen
  im Puffer) und einen mit laufendem OTA (der Installer blockiert die
  Ereignisschleife des Geräts bis zu 150 s). Geräumt wird zudem **mit
  Verbindungsschluss** — ohne ihn liefe die Empfangsschleife weiter und
  bestätigte weiter Heartbeats, das Gerät sähe eine gesunde Leitung, meldete
  sich nie neu an und bliebe dauerhaft stumm.

## WebSocket-Protokoll

### Server → Satellite: Update-Anfrage

```json
{
  "type": "update_request",
  "target_version": "1.1.0",
  "package_url": "/api/satellites/update-package",
  "checksum": "sha256:abc123...",
  "size_bytes": 108544,
  "manifest": "…",
  "signature": "…",
  "run_id": "3f2a9c…"
}
```

Bei `AUTH_ENABLED=true` trägt `package_url` ein Download-Ticket:
`/api/satellites/update-package?satellite_id=<id>&ticket=<ticket>` (s. „Download-Berechtigung").

`run_id` (#1280) gibt der Satellit in allen drei Rückmeldungen unverändert
zurück. Ältere Firmware ignoriert das Feld und sendet keine Kennung; ein älteres
Backend sendet keine, dann fehlt sie auch in den Rückmeldungen.

### Download-Berechtigung (auth-on)

`GET /api/satellites/update-package` ist ADMIN-geschützt. Ein Satellit hat kein
Benutzerkonto, und die Flotte (1.4.12) lädt das Paket mit einer nackten
`urllib`-Anfrage — ohne Header, `package_url` genau so, wie sie im
`update_request` stand (relativer Pfad → Basis-URL + Pfad). Seit dem
auth-on-Cutover des Haushalts endete deshalb jedes OTA mit
`HTTP Error 401: Unauthorized` (behoben 2026-11-02).

Die Berechtigung des Satelliten ist seine eigene, per PSK authentisierte
WebSocket-Verbindung: `initiate_update` erzeugt beim Senden des `update_request`
über genau diese Verbindung ein Ticket (`ha_glue/services/satellite_ota_ticket.py`)
und schreibt es in die URL — der einzige Kanal, den ein 1.4.12-Gerät unverändert
zurückträgt. Eigenschaften:

- 256 Bit (`secrets.token_urlsafe(32)`), gültig `TICKET_TTL_SECONDS` = 600 s.
- Gebunden an (`satellite_id`, Version, Prüfsumme); die Route prüft gegen das
  Paket, das sie tatsächlich ausliefert — ein Neubau dazwischen macht es wertlos.
- **Einmalig:** Einlösung per atomarem Redis-`GETDEL`, also auch über mehrere
  Backend-Replikate. Jede Vorlage verbraucht das Ticket, auch eine mit falscher
  `satellite_id`. Ein 503 (kein Paket) verbraucht es nicht.
- In Redis liegt nur der SHA-256 des Tickets (Schlüssel `sat_ota_ticket:<hash>`).
  Der Parameter `ticket` steht in `utils.log_safety.SECRET_QUERY_PARAMS`, die
  uvicorn-Zugriffszeile zeigt `ticket=[REDACTED]`.
- Ohne Ticket und ohne ADMIN → 401 (bzw. 403 ohne ADMIN-Recht), wie zuvor.
  Ungültiges/abgelaufenes/benutztes Ticket → 401 und eine WARNING ohne Ticketwert;
  ein vorgelegtes Ticket entscheidet allein (kein Rückfall auf die Sitzung).
- Ist Redis nicht erreichbar, wird **kein** `update_request` gesendet.
- `AUTH_ENABLED=false`: kein Ticket, `package_url` und Route byte-identisch zu vorher.

Die Echtheit des Codes garantiert weiterhin das signierte Manifest (H6); das
Ticket entscheidet nur, wer die Bytes holen darf.

### Satellite → Server: Fortschritt

```json
{
  "type": "update_progress",
  "stage": "downloading",
  "progress": 45,
  "message": "Downloading... (48KB / 106KB)",
  "run_id": "3f2a9c…"
}
```

### Satellite → Server: Abgeschlossen

```json
{
  "type": "update_complete",
  "success": true,
  "old_version": "1.0.0",
  "new_version": "1.1.0",
  "run_id": "3f2a9c…"
}
```

### Satellite → Server: Fehlgeschlagen

```json
{
  "type": "update_failed",
  "stage": "installing",
  "error": "Permission denied",
  "rolled_back": true,
  "run_id": "3f2a9c…"
}
```

Alle Felder dieser Meldungen kommen als JSON von einem Gerät im LAN. Das
Backend bringt sie an EINER Stelle in den erwarteten Typ und kappt Texte
(`device_text`/`device_int`/… in `satellite_manager`, #1279) — ebenso die Felder
von `register` und `heartbeat`. Lässt sich ein Eintrag der Satellitenliste
trotzdem nicht bauen, erscheint er mit Platzhalterwerten und `corrupt: true`,
statt `GET /api/satellites` für die ganze Flotte scheitern zu lassen. Die
Platzhalter sehen nie frisch aus: Laufzeit und Heartbeat-Alter stehen auf `-1`
(„unbekannt“, die Admin-Seite zeigt „—“ und ein Abzeichen „Daten unlesbar“),
die Zeitstempel sind die eigenen des Backends. Nur ein fehlerhafter WERT
(`ValidationError`, `TypeError`, `ValueError`, `KeyError`) wird so abgefangen;
ein Fehler im Backend selbst bleibt ein ehrlicher 500. Eine `satellite_id`, die
keine nichtleere Zeichenkette von höchstens 128 Zeichen ist, weist schon die
`register`-Behandlung ab (`invalid-satellite-id`).

## Manuelles Deployment

Für Entwicklung oder schnelle Updates ohne OTA:

```bash
# Satellite-Code deployen
./bin/deploy-satellite.sh [hostname] [user]

# Beispiel
./bin/deploy-satellite.sh satellite-livingroom.local pi
```

## Fehlerbehebung

### Update startet nicht

1. Prüfen, ob Satellite verbunden ist:
   ```bash
   curl http://localhost:8000/api/satellites
   ```

2. Backend-Logs prüfen:
   ```bash
   docker compose logs backend | grep -i update
   ```

### Update schlägt fehl

1. Satellite-Logs prüfen (NICHT auf einem Pi Zero — Log-Lesen über SSH kann ihn neu starten;
   dort den Update-Status in der Admin-UI und die Backend-Logs verfolgen):
   ```bash
   ssh user@satellite.local "sudo journalctl -u renfield-satellite -n 50"
   ```

2. Häufige Probleme:
   - **Permission denied**: Sudoers-Konfiguration prüfen
   - **Checksum mismatch**: Netzwerkproblem, erneut versuchen
   - **Backup failed**: Speicherplatz prüfen
   - **Unknown packages in requirements**: Die neue Abhängigkeit fehlt in der geltenden Allowlist —
     entweder nicht in `safe_packages.txt` eingetragen, oder das Gerät läuft noch auf einer Version
     vor #1210 bzw. das Paket war nicht signiert (dann gilt die Liste des laufenden Codes). Siehe
     „Neue Abhängigkeiten per OTA (#1210)"; Ausweg für alte Geräte: Ansible `--tags app`.

### Manueller Rollback

Falls ein Rollback nicht automatisch erfolgt:

```bash
ssh user@satellite.local
cd /opt/renfield-satellite
sudo systemctl stop renfield-satellite
rm -rf renfield_satellite
cp -r .backup/renfield_satellite .
sudo systemctl start renfield-satellite
```

## Sicherheit

- **Checksum-Verifikation**: SHA256 vor Installation
- **Signiertes Release-Manifest** (H6): Ed25519-Signatur gegen die per Ansible gepinnten Public Keys (`satellite_release_pubkeys`); mit `satellite_ota_require_signature: true` wird ein unsigniertes Paket abgelehnt (s. u.)
- **Automatisches Backup**: Vor jeder Installation
- **Automatischer Rollback**: Bei jedem Fehler nach Backup
- **Keine Root-Installation**: Update läuft als normaler User
- **Abhängigkeits-Allowlist**: `pip` installiert nur Projekte aus `safe_packages.txt`, mit `--no-deps`;
  Optionszeilen (`-…`) und URL-Verweise in `requirements.txt` werden abgelehnt.

### Neue Abhängigkeiten per OTA (#1210)

Die Allowlist ist eine **Datendatei** im Paket, `renfield_satellite/update/safe_packages.txt`
(ein Projektname je Zeile, `#` leitet Kommentare ein; sie wird gelesen, nie importiert oder
ausgeführt). Der laufende Code lädt seine eigene Fassung beim Import nach
`UpdateManager.SAFE_PACKAGES` — eine einzige Quelle für beide Rollen.

Welche Liste ein Update prüft, entscheidet `_select_safe_packages`:

| Fall | Geprüft gegen |
|------|---------------|
| Signatur in DIESEM Lauf geprüft **und** Datei im signierten Manifest gelistet **und** Hash der gelesenen Bytes stimmt | Liste des **neuen** Pakets |
| unsigniertes Paket (Checksum-only, `require_signature` aus) | Liste des **laufenden** Codes |
| signiertes Manifest listet die Datei nicht (älteres Paketformat) | Liste des laufenden Codes |
| Datei gelistet, aber unlesbar oder ungültig (kein bloßer Projektname, leer, kein UTF-8) | Liste des laufenden Codes |
| Datei liegt im Paket, fehlt aber im Manifest | Abbruch vor der Installation (`unexpected file`) |
| Datei nach dem Signieren verändert oder entfernt | Abbruch vor der Installation (`hash mismatch` / `missing file`) |

Nie „alles erlauben", nie eine Vereinigung mit einer ungeprüften Liste. Die laufende Liste
bleibt während des ganzen Laufs die im Speicher geladene — auch nachdem die neuen Dateien schon
kopiert sind.

**Die Regel greift erst ab der Version, die sie enthält.** Sie wirkt nur für Updates, die ein
Satellit installiert, der diesen Code BEREITS ausführt. Deshalb darf die Version, die diese Logik
einführt, selbst keine neue Abhängigkeit mitbringen (trifft zu). Ein Gerät auf einer älteren
Version, das eine neue Abhängigkeit braucht, bekommt sie weiterhin per Ansible
(`ansible-playbook … --tags app`, dazu die Abhängigkeiten im venv).

**`requirements.txt` nennt genau, was die Flotte ausführt.** Provisioniert wird aus
`group_vars/satellites.yml` (`satellite_python_packages`) und einigen eigenen pip-Aufgaben im
Playbook; das OTA installiert `requirements.txt` ins venv. Beide Listen waren auseinandergelaufen
(`soundcard`, `pymicro-wakeword`, `pyopen-wakeword`, `RPi.GPIO` standen nur in `requirements.txt`,
`pyaudio`, `lgpio`, `gpiozero`, `Pillow`, `openwakeword` nur im Playbook). Unsichtbar blieb das,
weil der Installer bis 1.4.18 ein nacktes `pip` aufrief — das System-pip, nicht das des venv —
und so nie etwas ins venv installierte; auf einem Orange Pi kompilierte es dabei bis zum
Zeitlimit. Jetzt ruft er `sys.executable -m pip` auf, und
`tests/satellite/test_requirements_match_fleet.py` hält beide Listen zusammen (Ausnahmen nur mit
Begründung). Die Korrektur greift ab dem Update NACH dem, das sie ausliefert.

Wer eine Abhängigkeit hinzufügt, trägt sie in `requirements.txt` UND `safe_packages.txt` ein und
signiert neu; `tests/satellite/test_update_security.py::test_shipped_requirements_pass_validation`
prüft beide gegeneinander. Vor dem Eintrag die PEP-503-Normalform prüfen (Trennzeichen werden zu
EINEM `-` zusammengefasst, nie gelöscht).

**`--no-deps`: transitive Abhängigkeiten kommen NICHT mit.** Der Installer ruft
`pip install -r requirements.txt --no-deps` auf, damit `pip` nichts nachlädt, was die Allowlist
nicht gesehen hat. Bringt eine neue Abhängigkeit eigene Abhängigkeiten mit, die im venv des
Satelliten noch fehlen, wird jede davon NICHT installiert — das Update meldet Erfolg, und der
Import scheitert erst beim Neustart. Deshalb jede transitive Abhängigkeit ebenfalls in BEIDE
Dateien eintragen (`requirements.txt` und `safe_packages.txt`). Prüfen lässt sich die Liste in
einem frischen venv mit `pip install <paket>` und anschließendem `pip list`.

### Paket entpacken: nur reguläre Dateien und Verzeichnisse

`_safe_extract` prüft JEDES Element des Archivs, bevor irgendetwas geschrieben wird: Pfade außerhalb
des Zielverzeichnisses und jeder andere Typ als reguläre Datei oder Verzeichnis (symbolischer oder
harter Link, FIFO, Gerätedatei) brechen das Update ab. Das Entpacken läuft VOR der
Signaturprüfung; ein Symlink, gefolgt von einer gleichnamigen Datei, schriebe sonst durch den
Link an beliebige Stellen. `filter='data'` (PEP 706) wird zusätzlich genutzt, wo vorhanden, ist aber
auf der Flotte nicht garantiert (Pi OS bookworm: Python 3.11.2, der Backport kam mit 3.11.4). Ein
OTA-Paket enthält keine Links; `src/satellite` darf deshalb keine enthalten.

## Dateien

| Datei | Beschreibung |
|-------|--------------|
| `src/backend/ha_glue/services/satellite_update_service.py` | Backend Update-Service |
| `src/satellite/renfield_satellite/update/update_manager.py` | Satellite Update-Manager |
| `src/frontend/src/pages/SatellitesPage.tsx` | Frontend Update-UI |
| `bin/deploy-satellite.sh` | Manuelles Deployment-Script |

## Background moved from CLAUDE.md (2026-09-20)

The hard rules for this code live in `.claude/rules/satellite-trust-ota.md`. This section keeps the
"why" and the rollout history of the two satellite-trust fixes from the security review (H1 + H6).
Design + the 4 resolved decisions: `docs/private/security/satellite-trust-design.md` (private, not part of this repository); the invariants are in `.claude/rules/satellite-trust-ota.md`.

### Signed OTA packages (security review H6 — full fix)

- The **surgical** H6 fix made the OTA download verify TLS. The **full** fix makes code authenticity
  independent of transport/backend trust, so a compromised or spoofed backend cannot push code it did
  not get signed offline.
- Model: a **signed source manifest**. It was chosen because the backend builds the OTA tarball
  *dynamically* — bytes built on demand cannot be pre-signed.
- The manifest is signed offline with an **Ed25519** release key (consistent with the federation
  Ed25519). `bin/sign_satellite_release.py` (`--gen-key` / `--sign` / `--verify`) runs on the operator
  workstation and writes `src/satellite/RELEASE_MANIFEST.json` + `.sig`; both are committed and baked
  into the backend image by the existing Dockerfile COPY.
- As part of the same change the backend tarball started excluding `__pycache__`.
- **Rollout status as recorded on 2026-08-22:** `RELEASE_MANIFEST.json` + `.sig` for v1.4.6 were
  committed (key #1 generated; private key at `~/.renfield/ota_release_key` on the operator workstation
  only) and the public key was added to group_vars `satellite_release_pubkeys`. Remaining at that time:
  the fleet re-provision (pins the pubkey on each satellite), then flipping `require_signature`
  (satellite side + backend `satellite_ota_require_signature`) to fail-closed.
- Until a satellite is re-provisioned it has no pinned key and still installs on checksum-only
  (legacy); a satellite that HAS the key verifies every signed release (verify-if-present).
- **Later state (from the repo, not from CLAUDE.md):**
  `src/satellite/provisioning/group_vars/satellites.yml` sets `satellite_ota_require_signature: true`
  with the comment "FAIL-CLOSED since 2026-08-23", and `k8s/configmap.yaml` sets
  `SATELLITE_OTA_REQUIRE_SIGNATURE: "true"`. Satellites that were offline at that rollout inherit
  fail-closed on their next re-provision.
- Why the version bump matters: the comment on `SAFE_PACKAGES` in `update_manager.py` records that the
  satellite version was not bumped between 2026-08-22 and 2026-09-04, so no update was ever attempted —
  which hid both a missing allowlist entry (`opuslib`; every OTA would have failed with "Unknown
  packages in requirements") and the stale `RELEASE_MANIFEST` signature. The allowlist living in the
  running code instead of in the package was #1210; it is now a data file taken from the signed
  package (see „Neue Abhängigkeiten per OTA (#1210)" above).

### Satellite enrollment credential (security review H1 — full fix)

- A satellite's trust *was* assertion-based: any LAN device could connect to `/ws/satellite`,
  **claim** any `satellite_id` in its register frame, evict the incumbent, and harvest the per-person
  IRK push (location-tracking keys).
- The full fix gives each satellite a **per-device enrollment PSK** (256-bit), stored server-side only
  as a bcrypt hash in the `satellites` table (migration `pc20260624`).
- **Dark by default in code** (`SATELLITE_ENROLLMENT_ENABLED=false`): the register path is
  byte-identical to legacy — no PSK check, eviction unchanged, IRK push on the legacy
  `SATELLITE_IRK_ALLOWLIST`. PERMISSIVE is the soak phase; in it IRKs already go only to
  verified-enrolled satellites.
- The auto-flip latch exists because of one concrete scenario: a satellite enrolled later through the
  UI but still offline must not silently re-open the fleet, so the latch never auto-clears.
- `/api/ws/token` previously minted a token to anyone; it now answers 401 to an unauthenticated
  caller when WS auth is on.
- The staged rollout and the break-glass procedure are in `docs/ENVIRONMENT_VARIABLES.md`. The
  committed `k8s/configmap.yaml` carries `SATELLITE_ENROLLMENT_ENABLED: "true"` and
  `SATELLITE_ENROLLMENT_AUTOFLIP_ENABLED: "true"`.
