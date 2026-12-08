**English** | [Deutsch](README.de.md)

<div align="center">

# Renfield

**Self-hosted AI assistant with voice satellites, a phone line, 100+ tool integrations, and full offline capability.**

[![Python 3.11](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](https://python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![React 18](https://img.shields.io/badge/React-18-61DAFB?logo=react&logoColor=black)](https://react.dev)
[![Ollama](https://img.shields.io/badge/Ollama-Local_LLM-000000)](https://ollama.ai)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/Tests-12%2C800+-brightgreen)](tests/)

</div>

---

## Why Renfield?

- **Voice-first with physical satellites** — Raspberry Pi Zero 2 W or Orange Pi Zero 3W with a ReSpeaker HAT in every room. Wake word, STT, TTS — fully local.
- **15 MCP servers, 100+ tools, Agent Loop** — Weather, search, news, calendar, smart home, media, TV, documents, scanner, files, email, parcels, workflows. A ReAct agent chains tools autonomously for complex queries.
- **A second brain for the household** — documents, notes, memories and a knowledge graph in one store, each item on a five-rung access ladder from private to public.
- **It answers the phone** — connected to a telephony gateway, Renfield announces calls, transcribes voicemail, receives fax, and can take a message in a spoken dialogue.
- **Fully offline, self-hosted, GDPR-friendly** — Runs entirely on your hardware. No cloud dependencies. Your data never leaves your network.

## Screenshots

<details>
<summary><b>Chat Interface</b> — Conversation history, streaming responses, voice input</summary>
<p align="center"><img src="docs/screenshots/chat-dark.png" width="800" alt="Chat Interface"></p>
</details>

<details>
<summary><b>Knowledge Base (RAG)</b> — Document upload, hybrid search, knowledge bases</summary>
<p align="center"><img src="docs/screenshots/knowledge-dark.png" width="800" alt="Knowledge Base"></p>
</details>

<details>
<summary><b>Integrations</b> — MCP servers and their tools</summary>
<p align="center"><img src="docs/screenshots/integrations-dark.png" width="800" alt="Integrations"></p>
</details>

<details>
<summary><b>Room Management</b> — 17 rooms synced with Home Assistant, DLNA renderer assignment</summary>
<p align="center"><img src="docs/screenshots/rooms-dark.png" width="800" alt="Room Management"></p>
</details>

<details>
<summary><b>DLNA Output Device</b> — Assign DLNA renderers to rooms for album playback</summary>
<p align="center"><img src="docs/screenshots/output-dlna-dark.png" width="800" alt="DLNA Output Device"></p>
</details>

<details>
<summary><b>Satellite Monitor</b> — Live status of voice satellites</summary>
<p align="center"><img src="docs/screenshots/satellites-dark.png" width="800" alt="Satellite Monitor"></p>
</details>

<details>
<summary><b>Memory</b> — Long-term recall of preferences and facts</summary>
<p align="center"><img src="docs/screenshots/memory-dark.png" width="800" alt="Memory"></p>
</details>

## Features

### Core
- **Chat interface** with streaming responses, conversation branching (edit and fork), message search, source cards for the documents behind an answer, typed artifacts (tables, lists, charts), and collapsible agent steps
- **ReAct Agent System** with specialized roles, multi-step tool chaining, and media transport shortcuts
- **Second brain** — documents, notes, memories and knowledge-graph entities share one access model (circles: five tiers from private to public), searched together
- **Knowledge Graph** — entity-relation triples with validation, entity resolution and merge, a review queue decided by cluster, contact points (phone numbers) on people and companies, and a 3D view
- **Conversational memory** — long-term recall of preferences, facts, and instructions with contradiction detection
- **Voice I/O** — Whisper STT + Piper TTS + speaker recognition, served by a dedicated `voice-server`
- **Telephony** — call and voicemail notifications with caller lookup, voicemail transcripts, fax as a PDF document, calls to your own confirmed number, and a phone agent that takes messages
- **Meeting transcription** — recording, diarisation and minutes, with consent and retention rules
- **Presence detection** — BLE scanning, voice recognition, and web auth track who's in which room
- **Proactive notifications** — webhook alerts from Home Assistant/n8n, MCP notification polling, reminders, web push, and a notification bell
- **Document pipeline** — folder, email and scanner ingest, batch-scan splitting, filing to Paperless, and an LLM-based Paperless audit with a review queue
- **Scheduled tasks** — database-defined recurring jobs with run history and an alarm on failure streaks
- **Federation** — pair two Renfield instances and query the other side within agreed limits
- **Kiosk** — a full-screen wall display of the live system (rooms, satellites, tool health)
- **Hook/Plugin system** — async extension API for custom integrations without modifying core

Most features are **dark by default** (`*_ENABLED=false`) and switched on per instance. See [docs/FEATURES.md](docs/FEATURES.md) for each flag.

### Integrations (15 MCP Servers)

| Server | Description | Transport |
|--------|-------------|-----------|
| Weather | Open-Meteo forecasts (no API key) | stdio |
| Search | SearXNG metasearch | stdio |
| News | NewsAPI headlines | stdio |
| Calendar | Exchange, Google, CalDAV (multi-account) | stdio |
| Jellyfin | Media server queries | stdio |
| Radio | Internet radio stations | stdio |
| DLNA | Media renderer control with gapless queue | streamable_http |
| Samsung TV | Power, keys, apps, volume | streamable_http |
| n8n | Workflow automation | stdio |
| Home Assistant | Smart home control | streamable_http |
| Paperless | Document management | stdio |
| Files | Watched folders for document ingest | streamable_http |
| Scanner | Scan jobs from a network or USB scanner | streamable_http |
| Email | IMAP/SMTP (multi-account) | stdio |
| Tracking | Parcel tracking (DHL, UPS, FedEx) | stdio |

Each server is switched on by its own flag in `config/mcp_servers.yaml`. Servers that hold credentials the backend must not see, and the ones that need the host network, run as their own deployments. Renfield probes every server functionally and raises an alarm when one stops answering or exposes no tools.

### Knowledge Base (RAG)
- **Hybrid search** — dense embeddings (pgvector) + BM25 full-text (German FTS, OR matching), combined via RRF
- **Formats** — PDF, DOCX, PPTX, XLSX, HTML, Markdown, TXT (Tesseract OCR for garbled/scanned PDFs by default via `RAG_OCR_ENGINE`; fail-safe to EasyOCR)
- **Knowledge bases** — thematic collections with sharing and access control
- **Agent tool** — `knowledge_search` for combined RAG + Paperless search within the agent loop
- **Graph expansion** — retrieval follows knowledge-graph relations from the entities in the question
- **Notes** — your own notes are searchable items with `[[links]]` into the knowledge graph
- **Access filter in SQL** — every retrieval is filtered by the asker's circles, so a shared answer never contains a document the asker may not see

### Multi-Room Voice Satellites

| Component | Cost |
|-----------|------|
| Raspberry Pi Zero 2 W | ~$18 |
| ReSpeaker 2-Mics Pi HAT | ~$12 |
| MicroSD, power supply, speaker | ~$28 |
| **Total per room** | **~$58** |

An Orange Pi Zero 3W (arm64) runs the same satellite software and is deployed by the same Ansible playbooks.

- Local wake word detection (OpenWakeWord) with custom wake words ([docs/WAKEWORD_CONFIGURATION.md](docs/WAKEWORD_CONFIGURATION.md))
- Audio output routing to the best device per room (Renfield, HA, DLNA), with a per-device TTS sound profile
- Satellites authenticate with an enrollment key; over-the-air updates are signed
- Acoustic commissioning check per satellite, and a room reports itself when its satellite is dead

### Presence Detection

Multi-source room-level presence tracking:

| Source | Trigger | Latency |
|--------|---------|---------|
| BLE Scanning | Satellite detects phone/watch via Bluetooth | ~30s (hysteresis) |
| Voice Presence | Speaker recognition identifies user | Instant |
| Web Auth | Authenticated user on room-assigned device | Instant |

- **Privacy-aware TTS** — notifications respect room occupancy (public / personal / confidential)
- **Automation hooks** — `enter_room`, `leave_room`, `first_arrived`, `last_left` events fire webhooks for n8n / Home Assistant
- **Room placement with a reject option** — a room is assigned only when a calibrated receiver hears the device inside its room boundary; otherwise the answer is "at home, room unknown"
- **Presence dashboard** — real-time room occupancy, guided calibration and a live Bluetooth readings view in the admin UI

### Security & Access Control
- Role-permission based access control (RPBAC); one flag (`AUTH_ENABLED`) covers REST and WebSocket
- Browser session in an HttpOnly cookie with CSRF protection (`AUTH_COOKIE_ENABLED`); SSO via Google, GitHub or Apple (authorization code + PKCE)
- Login lockout per username and client address with admin unlock; forced password rotation for the bootstrap admin
- Voice as an optional second login factor, with per-person consent
- Circles: every document, note, memory and graph entity carries an access tier, enforced in the database query
- Internal tools get the user identity from the server, never from the model
- Rate limiting, circuit breakers, trusted proxy support, baseline Content Security Policy
- Docker secrets management for production; secrets at rest are encrypted, with key rotation

### Platform
- Progressive Web App (desktop, tablet, mobile)
- Dark mode (light, dark, system)
- Multilingual (German, English, French, Italian)
- Prometheus metrics (opt-in) with Grafana dashboards (`config/monitoring/`)
- Runs on Docker Compose or Kubernetes ([docs/KUBERNETES_DEPLOYMENT.md](docs/KUBERNETES_DEPLOYMENT.md))

## Quick Start

```bash
git clone https://github.com/ebongard/renfield.git && cd renfield
cp .env.example .env                          # configure your settings
bin/generate-secrets.sh                       # create secrets/* (compose refuses to start without them)
bin/stage-backend-build.sh                    # stage satellite source + wakeword models into the backend build context
docker compose up -d --build                  # build and start the stack
docker exec -it renfield-ollama ollama pull qwen3:8b  # download LLM
```

> Re-run `bin/stage-backend-build.sh` before every backend rebuild after changing `src/satellite/` or `data/wakeword-models/`. The script also seeds `config/mail_accounts.yaml` from the shipped default when it is missing (an existing file is kept).

Open **http://localhost:3000** and start chatting.

> For GPU acceleration, use `docker compose -f docker-compose.prod.yml up -d` with NVIDIA Container Toolkit.

## Architecture

```mermaid
flowchart TB
  subgraph clients["Clients"]
    sat["Voice satellites<br/>Pi Zero 2 W · Orange Pi Zero 3W"]
    pwa["Frontend (React PWA)<br/>chat · knowledge · admin"]
    kiosk["Wall display<br/>/kiosk"]
    phone["Telephone network"]
  end

  gw["Telephony gateway<br/>(Asterisk, DMZ)"]
  phone --- gw

  subgraph core["Backend (FastAPI)"]
    router["Intent recognition<br/>+ agent router"]
    agent["ReAct agent loop<br/>roles · tools"]
    know["Knowledge<br/>RAG · graph · notes · memory"]
    auth["Auth + circles<br/>RPBAC · access tiers"]
    notif["Notifications<br/>reminders · push · bell"]
    presence["Presence<br/>+ output routing"]
    tel["Telephony<br/>calls · voicemail · agent"]
    sched["Scheduled tasks<br/>+ health probes"]
  end

  subgraph workers["Workers (same image)"]
    docw["document-worker"]
    meetw["meeting-worker"]
    splitw["pdf-split-worker"]
  end

  subgraph infer["Inference (GPU)"]
    llm["LLM server<br/>OpenAI-compatible"]
    emb["Embeddings"]
    voice["voice-server<br/>STT · TTS · speaker ID"]
  end

  subgraph data["Data"]
    pg[("PostgreSQL 16<br/>pgvector")]
    redis[("Redis 7")]
  end

  subgraph mcp["MCP servers (15)"]
    mcpin["In the backend image (stdio)<br/>weather · search · news · calendar · jellyfin<br/>radio · n8n · paperless · email · tracking"]
    mcpout["Own deployments (HTTP)<br/>Home Assistant · DLNA · Samsung TV<br/>files · scanner"]
  end

  peer["Paired Renfield instance<br/>(federation)"]

  sat -- "WebSocket" --> core
  pwa -- "WebSocket + REST" --> core
  kiosk -- "WebSocket" --> core
  core -- "WebSocket (outbound)" --> gw
  core --> infer
  core --> data
  core --> mcp
  core <--> peer
  workers --> data
  workers --> infer
  redis -. "job streams" .-> workers
```

- **Request flow:** client → WebSocket/REST → intent recognition → agent loop or direct action → MCP tool or knowledge retrieval → streamed answer (and TTS on the device that asked).
- **Voice turn:** the satellite detects the wake word and streams audio; the `voice-server` transcribes and identifies the speaker; the backend answers and routes the spoken reply to the best output device in the room.
- **Phone call:** the backend holds an outbound connection to the gateway. It never exposes a port to the telephone side; a caller has no user rights and no tools.
- **Workers** take document ingest, meeting transcription and PDF splitting off the request path.

## Configuration

All settings via `.env`, loaded by Pydantic Settings. See [docs/ENVIRONMENT_VARIABLES.md](docs/ENVIRONMENT_VARIABLES.md) for the full reference.

### LLM (Multi-Model)

Separate models for different tasks:

```env
OLLAMA_URL=http://ollama:11434
OLLAMA_CHAT_MODEL=qwen3:14b       # chat responses
OLLAMA_INTENT_MODEL=qwen3:8b      # intent recognition
OLLAMA_RAG_MODEL=qwen3:14b        # RAG answers
OLLAMA_EMBED_MODEL=nomic-embed-text  # embeddings (768 dim)
```

**Pluggable inference — not everything runs on Ollama.** The LLM tier speaks an OpenAI-compatible protocol, so each task can route to a different backend (`LLM_OPENAI_FOR_*`). Ollama is the simple default; the reference deployment splits inference across dedicated GPU servers:

| Tier | Server | Model |
|------|--------|-------|
| Chat · Agent · RAG · Intent · KG · Memory | **llama.cpp** | Qwen3.6-35B-A3B (MoE) |
| Embeddings | **llama.cpp** | Qwen3-Embedding-4B |
| Vision | **llama.cpp** | the same main model (multimodal) |

**Voice runs on its own server.** Speech-to-text (Whisper), text-to-speech (Piper), and speaker recognition (ECAPA-TDNN) run in a dedicated, GPU-resident **`voice-server`** microservice over a streaming WebSocket — set `VOICE_SERVER_URL` to use it (they run in-process for local dev otherwise).

### Key Settings

```env
AGENT_ENABLED=false               # ReAct agent loop (opt-in)
MEMORY_ENABLED=false              # long-term memory (opt-in)
AUTH_ENABLED=false                 # RPBAC auth (opt-in; recommended for any shared instance)
AUTH_COOKIE_ENABLED=false         # HttpOnly cookie session + CSRF (opt-in)
MCP_ENABLED=true                  # master switch for integrations
PRESENCE_ENABLED=false            # room presence detection (opt-in)
KNOWLEDGE_GRAPH_ENABLED=false     # entity-relation extraction (opt-in)
NOTIFICATION_POLLER_ENABLED=false # proactive MCP notifications (opt-in)
METRICS_ENABLED=false             # Prometheus /metrics (opt-in)
TELEPHONY_ENABLED=false           # telephony gateway connection (opt-in)
NOTES_ENABLED=false               # notes in the knowledge store (opt-in)
MEETING_TRANSCRIPTION_ENABLED=false # meeting recording + minutes (opt-in)
```

## Development

```bash
make lint                    # lint all code (ruff + eslint)
                             #   one-time: pipx install ruff==0.16.9 (host, not the image)
make test                    # all tests
make test-backend            # backend tests (12,800+; need PostgreSQL, see CONTRIBUTING.md)
make test-frontend-react     # React tests (Vitest + RTL)
make test-coverage           # tests with coverage report
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full development guide.

## Docker Compose Variants

| File | Use Case | GPU |
|------|----------|-----|
| `docker-compose.yml` | Standard | No |
| `docker-compose.dev.yml` | Development (Mac) | No |
| `docker-compose.prod.yml` | Production | NVIDIA |
| `docker-compose.prod-cpu.yml` | Production | No |

## Documentation

| Document | Content |
|----------|---------|
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to contribute |
| [docs/FEATURES.md](docs/FEATURES.md) | Detailed feature documentation (German) |
| [CHANGELOG.en.md](CHANGELOG.en.md) | Release history |
| [docs/SECOND_BRAIN.md](docs/SECOND_BRAIN.md) | Knowledge store: documents, notes, memory, graph |
| [docs/CIRCLES.md](docs/CIRCLES.md) | Access tiers (circles) |
| [docs/INTERNAL_TOOLS.md](docs/INTERNAL_TOOLS.md) | Built-in agent tools |
| [docs/SKILLS.md](docs/SKILLS.md) | Procedural skills for the agent |
| [docs/ENVIRONMENT_VARIABLES.md](docs/ENVIRONMENT_VARIABLES.md) | Full configuration reference |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | Deployment guide |
| [docs/KUBERNETES_DEPLOYMENT.md](docs/KUBERNETES_DEPLOYMENT.md) | Kubernetes deployment |
| [docs/SECRETS_MANAGEMENT.md](docs/SECRETS_MANAGEMENT.md) | Docker secrets for production |
| [docs/SECURITY.md](docs/SECURITY.md) | Security headers, CSP, dependency security |
| [docs/ACCESS_CONTROL.md](docs/ACCESS_CONTROL.md) | Role-based access control & MCP permissions |
| [docs/SPEAKER_RECOGNITION.md](docs/SPEAKER_RECOGNITION.md) | Speaker recognition |
| [docs/OUTPUT_ROUTING.md](docs/OUTPUT_ROUTING.md) | Audio output routing |
| [docs/PROACTIVE_NOTIFICATIONS.md](docs/PROACTIVE_NOTIFICATIONS.md) | Webhook notifications & proactive alerts |
| [docs/sip-integration-plan.md](docs/sip-integration-plan.md) | Telephony gateway integration |
| [docs/FOLDER_INGEST.md](docs/FOLDER_INGEST.md) · [docs/EMAIL_INGEST.md](docs/EMAIL_INGEST.md) | Document ingest from folders and mailboxes |
| [docs/FEDERATION_PAIRING.md](docs/FEDERATION_PAIRING.md) | Pairing two instances |
| [docs/MULTILANGUAGE.md](docs/MULTILANGUAGE.md) | Internationalization (i18n) |
| [docs/WAKEWORD_CONFIGURATION.md](docs/WAKEWORD_CONFIGURATION.md) | Wake word detection setup |
| [docs/EXTERNAL_OLLAMA.md](docs/EXTERNAL_OLLAMA.md) | External Ollama instances |
| [docs/SATELLITE_MONITORING.md](docs/SATELLITE_MONITORING.md) | Satellite monitoring |
| [docs/SATELLITE_OTA_UPDATES.md](docs/SATELLITE_OTA_UPDATES.md) | Satellite over-the-air updates |
| [docs/AUDIO_CAPTURE_4MIC.md](docs/AUDIO_CAPTURE_4MIC.md) | ReSpeaker 4-Mic array support |
| [docs/design/](docs/design/) | Design documents per subsystem |
| [CLAUDE.md](CLAUDE.md) | Developer reference (rules, test setup, index of subsystem rules) |

## Disclaimer

Renfield is an independent open-source project. It is not affiliated with, endorsed by, or connected to any third party, organization, company, or brand with the same or similar name.

## Acknowledgments

- [Ollama](https://ollama.ai/) — Local LLM inference
- [Whisper](https://github.com/openai/whisper) — Speech-to-text
- [Piper](https://github.com/rhasspy/piper) — Text-to-speech
- [SpeechBrain](https://speechbrain.github.io/) — Speaker recognition (ECAPA-TDNN)
- [IBM Docling](https://github.com/DS4SD/docling) — Document processing for RAG
- [pgvector](https://github.com/pgvector/pgvector) — Vector similarity search
- [Home Assistant](https://www.home-assistant.io/) — Smart home platform
- [n8n](https://n8n.io/) — Workflow automation
- [SearXNG](https://docs.searxng.org/) — Metasearch engine
- [OpenWakeWord](https://github.com/dscripka/openWakeWord) — Wake word detection
- [Bleak](https://github.com/hbldh/bleak) — Cross-platform BLE scanning (satellite presence)
- [ESPresense](https://github.com/ESPresense/ESPresense) — Inspiration for the asymmetric RSSI room-arbitration approach
- [Bermuda](https://github.com/agittins/bermuda) — Inspiration for BLE IRK/RPA identity resolution (Home Assistant Private BLE Device)

## License

MIT License — see [LICENSE](LICENSE) file.

## Contributing

Contributions are welcome! Please read our [Contributing Guide](CONTRIBUTING.md) and check the [good first issues](https://github.com/ebongard/renfield/labels/good-first-issue).
