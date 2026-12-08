[English](README.md) | **Deutsch**

# Renfield - Persönlicher KI-Assistent

Ein vollständig offline-fähiger, selbst-gehosteter **digitaler Assistent** — ein persönlicher AI Hub, der Wissen, Informationsabfragen und Multi-Channel-Steuerung in einer Oberfläche bündelt. Renfield dient mehreren Nutzern parallel im Haushalt, mit abfragbarer Wissensbasis (RAG), gebündeltem Tool-Zugriff über 15 MCP-Server, Smart-Home-Steuerung, Sprach-Satelliten in jedem Raum und einem Telefonanschluss.

**Tech Stack:** Python 3.11 · FastAPI · React 18 · TypeScript · PostgreSQL 16 + pgvector · Redis 7 · Ollama oder llama.cpp · Docker Compose oder Kubernetes

## Haftungsausschluss

renfield ist ein unabhängiges Open-Source-Projekt.
Es besteht keine Verbindung zu Dritten, Organisationen, Unternehmen
oder Marken mit gleichem oder ähnlichem Namen, und es erfolgt keine
Unterstützung oder Billigung durch solche Dritte.

## Features

### Kernfunktionen
- **Chat-Interface** — Streaming-Antworten, Verzweigen von Gesprächen (Bearbeiten und Neu-Antworten), Nachrichtensuche, Dokumentkarten zu den Quellen einer Antwort, typisierte Artefakte (Tabellen, Listen, Diagramme), einklappbare Agent-Schritte
- **Agent System (ReAct)** — Mehrstufige Anfragen mit Tool-Verkettung, Agent Router mit spezialisierten Rollen, Media Transport Shortcuts
- **Second Brain** — Dokumente, Notizen, Erinnerungen und Graph-Entitäten teilen sich ein Zugriffsmodell (Circles: fünf Stufen von privat bis öffentlich) und werden gemeinsam durchsucht
- **Knowledge Graph** — Entity-Relation-Tripel mit Validierung, Entitäts-Auflösung und Zusammenführen, Prüfschlange nach Clustern, Kontaktdaten (Telefonnummern) an Personen und Firmen, 3D-Ansicht
- **Konversations-Gedächtnis** — Langzeit-Erinnerungen (Präferenzen, Fakten, Anweisungen) mit Widerspruchserkennung
- **Spracheingabe & -ausgabe** — Whisper STT, Piper TTS und Sprechererkennung auf einem eigenen `voice-server`
- **Telefonie** — Meldung bei Anruf und Anrufbeantworter-Nachricht mit Anrufer-Auflösung, Text der Nachricht, Fax als PDF-Dokument, Anruf auf die eigene bestätigte Nummer und ein Telefon-Agent, der Nachrichten aufnimmt
- **Meeting-Transkription** — Aufnahme, Sprechertrennung und Protokoll, mit Einwilligung und Löschfristen
- **Präsenzerkennung** — BLE-Scanning, Sprechererkennung und Web-Auth verfolgen, wer sich in welchem Raum befindet
- **Proaktive Benachrichtigungen** — Webhook-Alerts von Home Assistant/n8n, MCP Notification Polling, Erinnerungen, Web-Push und eine Benachrichtigungs-Glocke
- **Dokumenten-Pipeline** — Ingest aus Ordnern, Postfächern und vom Scanner, Trennen von Stapel-Scans, Ablage in Paperless und ein LLM-basiertes Paperless-Audit mit Prüfschlange
- **Geplante Aufgaben** — Wiederkehrende Jobs aus der Datenbank mit Lauf-Historie und Alarm bei Fehlserien
- **Föderation** — Zwei Renfield-Instanzen koppeln und die Gegenseite in vereinbarten Grenzen befragen
- **Kiosk** — Vollbild-Wandanzeige des laufenden Systems (Räume, Satelliten, Werkzeug-Gesundheit)
- **Hook/Plugin-System** — Asynchrone Extension-API für eigene Integrationen ohne Core-Änderungen

Die meisten Funktionen sind in der Vorgabe **aus** (`*_ENABLED=false`) und werden je Instanz eingeschaltet. Jeder Schalter steht in [docs/FEATURES.md](docs/FEATURES.md).

### Integrationen (15 MCP-Server)
| Server | Beschreibung | Transport | Aktivierung |
|--------|-------------|-----------|-------------|
| Weather | Open-Meteo (kein API-Key) | stdio | `WEATHER_ENABLED=true` |
| Search | SearXNG Metasearch | stdio | `SEARCH_ENABLED=true` |
| News | NewsAPI | stdio | `NEWS_ENABLED=true` |
| Calendar | Exchange, Google, CalDAV (Multi-Account) | stdio | `CALENDAR_ENABLED=true` |
| Jellyfin | Media Server | stdio | `JELLYFIN_ENABLED=true` |
| Radio | Internetradio | stdio | `RADIO_ENABLED=true` |
| DLNA | Media Renderer Control (Gapless Queue) | streamable_http | `DLNA_MCP_ENABLED=true` |
| Samsung TV | Ein/Aus, Tasten, Apps, Lautstärke | streamable_http | `SAMSUNG_MCP_ENABLED=true` |
| n8n | Workflow Automation | stdio | `N8N_MCP_ENABLED=true` |
| Home Assistant | Smart Home | streamable_http | `HA_MCP_ENABLED=true` |
| Paperless | Dokumenten-Management | stdio | `PAPERLESS_ENABLED=true` |
| Files | Überwachte Ordner für den Dokumenten-Ingest | streamable_http | `FILES_MCP_ENABLED=true` |
| Scanner | Scan-Aufträge an Netzwerk- oder USB-Scanner | streamable_http | `SCANNER_MCP_ENABLED=true` |
| Email | IMAP/SMTP E-Mail (Multi-Account) | stdio | `EMAIL_MCP_ENABLED=true` |
| Tracking | Paketverfolgung (DHL, UPS, FedEx) | stdio | `TRACKING_ENABLED=true` |

Server, die Zugangsdaten halten, die das Backend nicht sehen soll, und solche, die das Host-Netz brauchen, laufen als eigene Deployments. Renfield prüft jeden Server mit einer Funktionssonde und meldet, wenn einer nicht mehr antwortet oder keine Werkzeuge mehr anbietet.

### Wissensspeicher (RAG)
- **Hybrid Search** — Dense Embeddings (pgvector) + BM25 Full-Text-Search (German FTS, OR-Matching), kombiniert via RRF
- **Unterstützte Formate** — PDF, DOCX, PPTX, XLSX, HTML, Markdown, TXT (Tesseract-OCR für unleserliche oder gescannte PDFs über `RAG_OCR_ENGINE`; Rückfall auf EasyOCR)
- **Knowledge Bases** — Thematische Sammlungen mit Sharing und Zugriffssteuerung
- **Agent Tool** — `knowledge_search` für kombinierte RAG- + Paperless-Suche im Agent Loop
- **Knowledge Graph** — Entity-Relation-Tripel mit Post-Extraction-Validierung, String-Similarity-Dedup, Bulk Cleanup API, Admin-Dashboard
- **Context Window** — Benachbarte Chunks werden automatisch zum Treffer hinzugefügt
- **Graph-Expansion** — Die Suche folgt den Relationen der Entitäten aus der Frage
- **Notizen** — Eigene Notizen sind durchsuchbar und verweisen mit `[[Links]]` in den Knowledge Graph
- **Zugriffsfilter im SQL** — Jede Suche wird nach den Circles der fragenden Person gefiltert; eine Antwort enthält nie ein Dokument, das sie nicht sehen darf

### Proaktive Benachrichtigungen & Erinnerungen
- **Webhook-basiert** — Home Assistant / n8n → Renfield (Bearer Token Auth)
- **Semantische Deduplizierung** — Verhindert doppelte Benachrichtigungen via pgvector
- **Erinnerungen** — Zeitgesteuerte Reminder mit natürlichsprachlicher Eingabe, auf Wunsch per Anruf
- **Web-Push und Glocke** — Persönliche Meldungen aufs eigene Gerät und als Liste im Header

### Multi-Room Device System
- **Raspberry Pi Satellites** — Pi Zero 2 W + ReSpeaker 2-Mics HAT (~63€ pro Einheit)
- **Wake-Word-Erkennung** — Lokales OpenWakeWord, zentrale Verwaltung
- **Audio-Output-Routing** — TTS-Ausgabe auf optimales Gerät im Raum (Renfield, HA, DLNA)
- **Orange Pi Zero 3W** — arm64-Satelliten mit derselben Software und denselben Ansible-Playbooks
- **Klangprofil je Ausgabegerät** — Sprachantworten werden für HiFi-Ausgaben entzerrt
- **Vertrauen** — Satelliten melden sich mit einem Enrollment-Schlüssel an; OTA-Updates sind signiert
- **Inbetriebnahme** — Akustik-Prüfung je Satellit; ein Raum meldet sich, wenn sein Satellit ausfällt
- **IP-basierte Raumerkennung** — Automatischer Raum-Kontext für Befehle

### Präsenzerkennung

Raumbasierte Präsenzerkennung aus drei Quellen:

| Quelle | Auslöser | Latenz |
|--------|----------|--------|
| BLE-Scanning | Satellit erkennt Telefon/Uhr via Bluetooth | ~30s (Hysterese) |
| Voice Presence | Sprechererkennung identifiziert Nutzer | Sofort |
| Web Auth | Authentifizierter Nutzer mit Raumzuweisung | Sofort |

- **Privacy-aware TTS** — Benachrichtigungen respektieren Raumbelegung (public / personal / confidential)
- **Automation-Hooks** — `enter_room`, `leave_room`, `first_arrived`, `last_left` Events feuern Webhooks für n8n / Home Assistant
- **Platzierung mit Ablehnung** — Ein Raum wird nur zugeordnet, wenn ein kalibrierter Empfänger das Gerät innerhalb seiner Raumgrenze hört; sonst heißt es „zu Hause, Raum unbekannt“
- **Presence Dashboard** — Echtzeit-Raumbelegung, geführte Kalibrierung und Live-Ansicht der Bluetooth-Messwerte im Admin-UI

### Sicherheit & Zugriffskontrolle
- **RPBAC** — Role-Permission Based Access Control; ein Schalter (`AUTH_ENABLED`) gilt für REST und WebSocket
- **Sitzung** — HttpOnly-Cookie mit CSRF-Schutz (`AUTH_COOKIE_ENABLED`); SSO über Google, GitHub oder Apple (Authorization Code + PKCE)
- **Anmeldeschutz** — Sperre je Benutzername und Client-Adresse mit Admin-Entsperrung; erzwungener Passwortwechsel für den ersten Admin
- **Stimme als zweiter Faktor** — optional, mit Einwilligung je Person
- **Circles** — Jedes Dokument, jede Notiz, Erinnerung und Graph-Entität trägt eine Zugriffsstufe, durchgesetzt in der Datenbankabfrage
- **Interne Werkzeuge** — Die Identität kommt vom Server, nie vom Modell
- **Rate Limiting** — WebSocket + REST API, konfigurierbare Limits
- **Circuit Breaker** — Automatische Ausfallsicherung für LLM und Agent
- **Secrets Management** — Docker Secrets in Produktion (`/run/secrets/`); Geheimnisse in der Datenbank sind verschlüsselt, mit Schlüsselwechsel
- **Trusted Proxies** — CIDR-basierte Proxy-Konfiguration; Content Security Policy als Grundschutz

### Plattform
- **Progressive Web App** — Desktop, Tablet, Smartphone
- **Dark Mode** — Hell, Dunkel, System (folgt OS-Präferenz)
- **Mehrsprachigkeit** — Deutsch, Englisch, Französisch und Italienisch (react-i18next)
- **Vollständig Offline** — Keine Cloud-Abhängigkeiten
- **Prometheus Metrics** — Opt-in `/metrics` Endpoint, Grafana-Dashboards unter `config/monitoring/`
- **Betrieb** — Docker Compose oder Kubernetes ([docs/KUBERNETES_DEPLOYMENT.md](docs/KUBERNETES_DEPLOYMENT.md))

## Architektur

```mermaid
flowchart TB
  subgraph clients["Clients"]
    sat["Sprach-Satelliten<br/>Pi Zero 2 W · Orange Pi Zero 3W"]
    pwa["Frontend (React PWA)<br/>Chat · Wissen · Admin"]
    kiosk["Wandanzeige<br/>/kiosk"]
    phone["Telefonnetz"]
  end

  gw["Telephony-Gateway<br/>(Asterisk, DMZ)"]
  phone --- gw

  subgraph core["Backend (FastAPI)"]
    router["Intent-Erkennung<br/>+ Agent Router"]
    agent["ReAct Agent Loop<br/>Rollen · Werkzeuge"]
    know["Wissen<br/>RAG · Graph · Notizen · Gedächtnis"]
    auth["Auth + Circles<br/>RPBAC · Zugriffsstufen"]
    notif["Benachrichtigungen<br/>Erinnerungen · Push · Glocke"]
    presence["Präsenz<br/>+ Output-Routing"]
    tel["Telefonie<br/>Anrufe · Anrufbeantworter · Agent"]
    sched["Geplante Aufgaben<br/>+ Funktionssonden"]
  end

  subgraph workers["Worker (gleiches Image)"]
    docw["document-worker"]
    meetw["meeting-worker"]
    splitw["pdf-split-worker"]
  end

  subgraph infer["Inferenz (GPU)"]
    llm["LLM-Server<br/>OpenAI-kompatibel"]
    emb["Embeddings"]
    voice["voice-server<br/>STT · TTS · Sprechererkennung"]
  end

  subgraph data["Daten"]
    pg[("PostgreSQL 16<br/>pgvector")]
    redis[("Redis 7")]
  end

  subgraph mcp["MCP-Server (15)"]
    mcpin["Im Backend-Image (stdio)<br/>weather · search · news · calendar · jellyfin<br/>radio · n8n · paperless · email · tracking"]
    mcpout["Eigene Deployments (HTTP)<br/>Home Assistant · DLNA · Samsung TV<br/>files · scanner"]
  end

  peer["Gekoppelte Renfield-Instanz<br/>(Föderation)"]

  sat -- "WebSocket" --> core
  pwa -- "WebSocket + REST" --> core
  kiosk -- "WebSocket" --> core
  core -- "WebSocket (ausgehend)" --> gw
  core --> infer
  core --> data
  core --> mcp
  core <--> peer
  workers --> data
  workers --> infer
  redis -. "Job-Streams" .-> workers
```

- **Request Flow:** Client → WebSocket/REST → Intent-Erkennung → Agent Loop oder direkte Aktion → MCP-Werkzeug oder Wissenssuche → gestreamte Antwort (und TTS auf dem Gerät, das gefragt hat).
- **Sprach-Zug:** Der Satellit erkennt das Wake-Word und streamt Audio; der `voice-server` verschriftet und erkennt die Stimme; das Backend antwortet und gibt die Sprachantwort auf dem besten Gerät im Raum aus.
- **Telefonanruf:** Das Backend hält eine ausgehende Verbindung zum Gateway und öffnet zur Telefonseite keinen Port; ein Anrufer hat keine Benutzerrechte und keine Werkzeuge.
- **Worker** nehmen Dokumenten-Ingest, Meeting-Transkription und PDF-Trennung aus dem Anfragepfad.

## Schnellstart

### Voraussetzungen

- Docker & Docker Compose
- Mindestens 16GB RAM (32GB empfohlen)
- Optional: NVIDIA GPU für bessere Performance

### Installation

1. **Repository klonen**
```bash
git clone https://github.com/ebongard/renfield.git renfield
cd renfield
```

2. **Umgebungsvariablen konfigurieren**
```bash
cp .env.example .env
nano .env
```

Wichtige Einstellungen:
```env
# Ollama (lokal oder extern)
OLLAMA_URL=http://ollama:11434
OLLAMA_CHAT_MODEL=qwen3:14b

# Home Assistant (optional)
HOME_ASSISTANT_URL=http://homeassistant.local:8123
HOME_ASSISTANT_TOKEN=dein_long_lived_access_token

# MCP aktivieren
MCP_ENABLED=true
```

3. **Secrets erzeugen und Build-Kontext vorbereiten**
```bash
bin/generate-secrets.sh      # legt secrets/* an — ohne diese Dateien startet compose nicht
bin/stage-backend-build.sh   # kopiert Satelliten-Quellen + Wakeword-Modelle in den Backend-Build-Kontext
```
`bin/stage-backend-build.sh` vor jedem Backend-Neubau erneut ausführen, wenn sich `src/satellite/` oder
`data/wakeword-models/` geändert haben. Fehlt `config/mail_accounts.yaml`, legt das Skript sie aus der
mitgelieferten Vorgabe an (eine vorhandene Datei bleibt unangetastet).

4. **System starten**
```bash
# Entwicklung auf Mac
docker compose -f docker-compose.dev.yml up -d

# Produktion mit NVIDIA GPU
docker compose -f docker-compose.prod.yml up -d

# Produktion ohne GPU
docker compose -f docker-compose.prod-cpu.yml up -d

# Standard
docker compose up -d
```

5. **Ollama Modell laden**
```bash
docker exec -it renfield-ollama ollama pull qwen3:8b
```

> **Tipp:** Du kannst auch eine externe Ollama-Instanz (z.B. auf einem GPU-Server) nutzen.
> Setze `OLLAMA_URL=http://gpu-server.local:11434` in der `.env` Datei.
> Siehe [docs/EXTERNAL_OLLAMA.md](docs/EXTERNAL_OLLAMA.md) für Details.

### Zugriff

- **Web-Interface**: http://localhost:3000
- **API Dokumentation**: http://localhost:8000/docs
- **Backend API**: http://localhost:8000

## Docker Compose Varianten

| Datei | Verwendung | GPU | Beschreibung |
|-------|------------|-----|--------------|
| `docker-compose.yml` | Standard | Nein | Basis-Setup für die meisten Anwendungsfälle |
| `docker-compose.dev.yml` | Entwicklung | Nein | Mac-Entwicklung mit exponierten Debug-Ports |
| `docker-compose.prod.yml` | Produktion | Ja | NVIDIA GPU-Support, nginx mit SSL |
| `docker-compose.prod-cpu.yml` | Produktion | Nein | Produktion ohne GPU |

## Konfiguration

Alle Einstellungen via `.env`, geladen durch Pydantic Settings (`src/backend/utils/config.py`). Vollständige Referenz: [docs/ENVIRONMENT_VARIABLES.md](docs/ENVIRONMENT_VARIABLES.md)

### LLM (Multi-Modell)

Renfield unterstützt separate Modelle für verschiedene Aufgaben:

```env
OLLAMA_URL=http://ollama:11434
OLLAMA_CHAT_MODEL=qwen3:14b      # Chat-Antworten
OLLAMA_INTENT_MODEL=qwen3:8b     # Intent-Erkennung
OLLAMA_RAG_MODEL=qwen3:14b       # RAG-Antworten
OLLAMA_EMBED_MODEL=nomic-embed-text  # Embeddings (768 Dim.)
AGENT_MODEL=                      # Optional: Agent-Modell
AGENT_OLLAMA_URL=                 # Optional: Separate Ollama-Instanz
```

**Pluggable Inferenz — es läuft nicht alles auf Ollama.** Der LLM-Tier spricht ein OpenAI-kompatibles Protokoll, sodass jede Aufgabe an ein anderes Backend geroutet werden kann (`LLM_OPENAI_FOR_*`). Ollama ist der einfache Default; die Referenz-Installation verteilt die Inferenz auf dedizierte GPU-Server:

| Tier | Server | Modell |
|------|--------|--------|
| Chat · Agent · RAG · Intent · KG · Memory | **llama.cpp** | Qwen3.6-35B-A3B (MoE) |
| Embeddings | **llama.cpp** | Qwen3-Embedding-4B |
| Vision | **llama.cpp** | dasselbe Hauptmodell (multimodal) |

**Voice läuft auf einem eigenen Server.** Speech-to-Text (Whisper), Text-to-Speech (Piper) und Sprechererkennung (ECAPA-TDNN) laufen in einem dedizierten, GPU-residenten **`voice-server`**-Microservice über einen Streaming-WebSocket — mit `VOICE_SERVER_URL` aktivieren (sonst in-process für lokale Entwicklung).

### Integrationen (MCP)

```env
MCP_ENABLED=true                  # Master-Switch
WEATHER_ENABLED=true              # Open-Meteo, kein API-Key
SEARCH_ENABLED=true               # + SEARXNG_API_URL
NEWS_ENABLED=true                 # + NEWSAPI_KEY
JELLYFIN_ENABLED=true             # + JELLYFIN_URL, JELLYFIN_API_KEY
DLNA_MCP_ENABLED=true             # + DLNA_MCP_URL (Host-Service)
N8N_MCP_ENABLED=true              # + N8N_BASE_URL, N8N_API_KEY
HA_MCP_ENABLED=true               # + HOME_ASSISTANT_URL, HOME_ASSISTANT_TOKEN
PAPERLESS_ENABLED=true            # + PAPERLESS_API_URL, PAPERLESS_API_TOKEN
EMAIL_MCP_ENABLED=true            # + config/mail_accounts.yaml
CALENDAR_ENABLED=true             # + config/calendar_accounts.yaml
RADIO_ENABLED=true                # Internetradio
SAMSUNG_MCP_ENABLED=true          # Samsung-TV (eigenes Deployment)
FILES_MCP_ENABLED=true            # überwachte Ordner (eigenes Deployment)
SCANNER_MCP_ENABLED=true          # Scanner (eigenes Deployment)
TRACKING_ENABLED=true             # Paketverfolgung
```

API-Keys in Produktion als Docker Secrets bereitstellen. Siehe [docs/SECRETS_MANAGEMENT.md](docs/SECRETS_MANAGEMENT.md).

### Weitere Schlüssel-Einstellungen

```env
# Agent System
AGENT_ENABLED=false               # ReAct Agent Loop (opt-in)
AGENT_MAX_STEPS=12                # Max Reasoning-Schritte

# Konversations-Gedächtnis
MEMORY_ENABLED=false              # Langzeit-Erinnerungen (opt-in)
MEMORY_CONTRADICTION_RESOLUTION=false  # Widerspruchserkennung (opt-in)

# Proaktive Benachrichtigungen
PROACTIVE_ENABLED=false           # Webhook-Benachrichtigungen (opt-in)
PROACTIVE_REMINDERS_ENABLED=false # Erinnerungen (opt-in)

# Authentifizierung
AUTH_ENABLED=false                # RPBAC (opt-in; für jede geteilte Instanz empfohlen)
AUTH_COOKIE_ENABLED=false         # HttpOnly-Cookie-Sitzung + CSRF (opt-in)

# Telefonie
TELEPHONY_ENABLED=false           # Verbindung zum Telephony-Gateway (opt-in)

# Notizen und Meetings
NOTES_ENABLED=false               # Notizen im Wissensspeicher (opt-in)
MEETING_TRANSCRIPTION_ENABLED=false # Meeting-Aufnahme + Protokoll (opt-in)

# Präsenzerkennung
PRESENCE_ENABLED=false           # Raum-Präsenzerkennung (opt-in)

# Knowledge Graph
KNOWLEDGE_GRAPH_ENABLED=false    # Entity-Relation-Extraktion (opt-in)

# Proaktive Benachrichtigungen
NOTIFICATION_POLLER_ENABLED=false # MCP Notification Polling (opt-in)

# Monitoring
METRICS_ENABLED=false             # Prometheus /metrics (opt-in)
```

## Entwicklung

### Befehle

```bash
make lint                    # Lint all code (ruff + eslint)
make format-backend          # Format + auto-fix mit ruff
make test                    # Alle Tests
make test-backend            # Backend-Tests (12.800+; brauchen PostgreSQL, siehe CONTRIBUTING.md)
make test-frontend-react     # React-Tests (Vitest + RTL)
make test-coverage           # Tests mit Coverage-Report (fail-under=50%)
```

### Datenbank-Migrationen

```bash
docker exec -it renfield-backend alembic revision --autogenerate -m "description"
docker exec -it renfield-backend alembic upgrade head
```

### Debug & Admin

```bash
# Intent-Erkennung testen
curl -X POST "http://localhost:8000/debug/intent?message=Schalte das Licht ein"

# Home Assistant Keywords neu laden
curl -X POST "http://localhost:8000/admin/refresh-keywords"

# Alle Embeddings neu berechnen (nach Modell-Wechsel)
curl -X POST "http://localhost:8000/admin/reembed"
```

## API-Übersicht

Über 40 Routen-Module. Interaktive Dokumentation unter `/docs`; die Tabelle nennt die wichtigsten Bereiche.

| Bereich | Prefix | Beschreibung |
|---------|--------|--------------|
| Auth | `/api/auth` | Login, Register, Refresh, SSO, Stimme als zweiter Faktor |
| Chat | `/api/chat` | Nachrichten, Historie, Suche, Statistiken |
| Voice | `/api/voice` | STT (Whisper), TTS (Piper) |
| Knowledge | `/api/knowledge` | RAG: Upload, Search, Knowledge Bases, Sharing |
| Memory | `/api/memory` | Langzeit-Erinnerungen: CRUD, History, Audit Trail |
| Knowledge Graph | `/api/knowledge-graph` | Entitäten, Relationen, Prüfschlange, Aufräumen |
| Notizen | `/api/notes` | Notizen im Wissensspeicher |
| Circles | `/api/circles` | Zugriffsstufen und Mitglieder |
| Meetings | `/api/meetings` | Aufnahme, Transkript, Protokoll |
| Anrufe | `/api/telephony/calls` | Gesprächsnotizen des Telefon-Agenten |
| Scanner | `/api/scanner` | Scan-Aufträge |
| Geplante Aufgaben | `/api/scheduled-tasks` | Wiederkehrende Jobs, Lauf-Historie |
| Föderation | `/api/federation` | Kopplung, Abfragen, Prüfprotokoll |
| Push | `/api/push` | Web-Push-Abos |
| Notifications | `/api/notifications` | Webhook, Acknowledge, Suppressions, Reminders |
| Feedback | `/api/feedback` | Intent-Korrekturen und Feedback Learning |
| MCP | `/api/mcp` | Server-Status, Tools, Refresh |
| Intents | `/api/intents` | Verfügbare Intents und Integrationen |
| Home Assistant | `/api/homeassistant` | Entity-Steuerung (via direkter API) |
| Camera | `/api/camera` | Frigate Events, Snapshots |
| Rooms | `/api/rooms` | Raum-CRUD, Geräte, HA-Sync |
| Speakers | `/api/speakers` | Sprechererkennung, Enrollment |
| Satellites | `/api/satellites` | Monitoring, Metriken, Logs |
| Settings | `/api/settings` | Wake-Word, Modell-Konfiguration |
| Preferences | `/api/preferences` | Sprach-Einstellungen |
| Users | `/api/users` | Benutzer-Verwaltung |
| Roles | `/api/roles` | Rollen-Verwaltung (RPBAC) |
| Tasks | `/api/tasks` | Task-Queue |
| Plugins | `/api/plugins` | Plugin-Verwaltung (Legacy) |
| WebSocket | `/ws`, `/ws/device`, `/ws/satellite`, `/ws/user`, `/ws/kiosk` | Chat, Geräte, Satellites, Live-Aktualisierung je Nutzer, Wandanzeige |

## Multi-Room Satellite System

Raspberry Pi Zero 2 W + ReSpeaker 2-Mics Pi HAT als Sprachassistenten in jedem Raum.

### Hardware pro Satellite (~63€)

| Komponente | Preis |
|------------|-------|
| Raspberry Pi Zero 2 W | ~18€ |
| ReSpeaker 2-Mics Pi HAT V2.0 | ~12€ |
| MicroSD Card 16GB | ~8€ |
| 5V/2A Netzteil | ~10€ |
| 3.5mm Lautsprecher | ~10€ |
| Gehäuse (optional) | ~5€ |

### Schnellstart

```bash
cd /opt/renfield-satellite
source venv/bin/activate
python -m renfield_satellite config/satellite.yaml
```

**Vollständige Anleitung:** [src/satellite/README.md](src/satellite/README.md)

## Fehlerbehebung

### Ollama lädt nicht
```bash
docker exec -it renfield-ollama ollama pull qwen3:8b
docker compose restart backend
```

### WebSocket Verbindung fehlgeschlagen
```bash
# CORS und Backend-Container prüfen
docker logs renfield-backend
```

### Satellite findet Backend nicht
```bash
# Zeroconf-Advertisement prüfen
docker compose logs backend | grep zeroconf

# Manuelle URL in satellite config setzen
# config/satellite.yaml:
server:
  auto_discover: false
  url: "ws://renfield.local:8000/ws/satellite"
```

### Intent-Erkennung ungenau
```bash
# HA-Keywords aktualisieren
curl -X POST "http://localhost:8000/admin/refresh-keywords"

# Intent direkt testen
curl -X POST "http://localhost:8000/debug/intent?message=DEINE_NACHRICHT"
```

### Embeddings nach Modellwechsel neu berechnen
```bash
curl -X POST "http://localhost:8000/admin/reembed"
# Re-embedded: RAG Chunks, Memories, Feedback Corrections, Notification Suppressions
```

## Weitere Dokumentation

| Dokument | Inhalt |
|----------|--------|
| [docs/FEATURES.md](docs/FEATURES.md) | Ausführliche Feature-Dokumentation |
| [CHANGELOG.md](CHANGELOG.md) | Versionsgeschichte |
| [docs/SECOND_BRAIN.md](docs/SECOND_BRAIN.md) | Wissensspeicher: Dokumente, Notizen, Gedächtnis, Graph |
| [docs/CIRCLES.md](docs/CIRCLES.md) | Zugriffsstufen (Circles) |
| [docs/INTERNAL_TOOLS.md](docs/INTERNAL_TOOLS.md) | Eingebaute Agent-Werkzeuge |
| [docs/SKILLS.md](docs/SKILLS.md) | Prozedurale Skills für den Agenten |
| [docs/ENVIRONMENT_VARIABLES.md](docs/ENVIRONMENT_VARIABLES.md) | Vollständige Konfigurationsreferenz |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | Deployment-Anleitung |
| [docs/KUBERNETES_DEPLOYMENT.md](docs/KUBERNETES_DEPLOYMENT.md) | Kubernetes-Deployment |
| [docs/SECRETS_MANAGEMENT.md](docs/SECRETS_MANAGEMENT.md) | Docker Secrets für Produktion |
| [docs/SECURITY.md](docs/SECURITY.md) | Security Headers, CSP, Abhängigkeitssicherheit |
| [docs/ACCESS_CONTROL.md](docs/ACCESS_CONTROL.md) | RPBAC-Zugriffskontrolle & MCP-Berechtigungen |
| [docs/SPEAKER_RECOGNITION.md](docs/SPEAKER_RECOGNITION.md) | Sprechererkennung |
| [docs/OUTPUT_ROUTING.md](docs/OUTPUT_ROUTING.md) | Audio-Output-Routing |
| [docs/PROACTIVE_NOTIFICATIONS.md](docs/PROACTIVE_NOTIFICATIONS.md) | Webhook-Benachrichtigungen & proaktive Alerts |
| [docs/sip-integration-plan.md](docs/sip-integration-plan.md) | Anbindung des Telephony-Gateways |
| [docs/FOLDER_INGEST.md](docs/FOLDER_INGEST.md) · [docs/EMAIL_INGEST.md](docs/EMAIL_INGEST.md) | Dokumenten-Ingest aus Ordnern und Postfächern |
| [docs/FEDERATION_PAIRING.md](docs/FEDERATION_PAIRING.md) | Zwei Instanzen koppeln |
| [docs/MULTILANGUAGE.md](docs/MULTILANGUAGE.md) | Mehrsprachigkeit (i18n) |
| [docs/WAKEWORD_CONFIGURATION.md](docs/WAKEWORD_CONFIGURATION.md) | Wake-Word-Erkennung konfigurieren |
| [docs/EXTERNAL_OLLAMA.md](docs/EXTERNAL_OLLAMA.md) | Externe Ollama-Instanzen |
| [docs/SATELLITE_MONITORING.md](docs/SATELLITE_MONITORING.md) | Satellite-Monitoring |
| [docs/SATELLITE_OTA_UPDATES.md](docs/SATELLITE_OTA_UPDATES.md) | Satellite Over-the-Air-Updates |
| [docs/AUDIO_CAPTURE_4MIC.md](docs/AUDIO_CAPTURE_4MIC.md) | ReSpeaker 4-Mic-Array-Unterstützung |
| [docs/design/](docs/design/) | Entwurfsdokumente je Subsystem |
| [CLAUDE.md](CLAUDE.md) | Entwickler-Referenz (Regeln, Testaufbau, Index der Subsystem-Regeln) |

## Danksagungen

- [Ollama](https://ollama.ai/) — Lokales LLM
- [Whisper](https://github.com/openai/whisper) — Speech-to-Text
- [Piper](https://github.com/rhasspy/piper) — Text-to-Speech
- [SpeechBrain](https://speechbrain.github.io/) — Speaker Recognition (ECAPA-TDNN)
- [IBM Docling](https://github.com/DS4SD/docling) — Document Processing für RAG
- [pgvector](https://github.com/pgvector/pgvector) — Vector Similarity Search
- [Home Assistant](https://www.home-assistant.io/) — Smart Home Platform
- [Frigate](https://frigate.video/) — NVR mit Objekterkennung
- [n8n](https://n8n.io/) — Workflow Automation
- [SearXNG](https://docs.searxng.org/) — Metasearch Engine
- [OpenWakeWord](https://github.com/dscripka/openWakeWord) — Wake Word Detection
- [Bleak](https://github.com/hbldh/bleak) — Plattformübergreifendes BLE-Scanning (Satelliten-Präsenz)
- [ESPresense](https://github.com/ESPresense/ESPresense) — Vorbild für die asymmetrische RSSI-Raumzuordnung
- [Bermuda](https://github.com/agittins/bermuda) — Vorbild für BLE-IRK/RPA-Identitätsauflösung (Home Assistant Private BLE Device)

## Lizenz

MIT License — siehe LICENSE Datei

## Support

Bei Fragen oder Problemen erstelle bitte ein Issue im Repository.

---

**Hinweis**: Dieses Projekt ist für den privaten Gebrauch konzipiert. Stelle sicher, dass du die Datenschutzrichtlinien deines Landes beachtest, insbesondere bei der Kamera-Überwachung.
