# Environment Variables Guide

Vollständige Referenz aller Umgebungsvariablen für Renfield.

---

## 📋 Inhaltsverzeichnis

- [Naming Conventions](#naming-conventions)
- [Core System](#core-system)
- [RAG (Wissensspeicher)](#rag-wissensspeicher)
- [Audio Output Routing](#audio-output-routing)
- [Integrationen](#integrationen)
- [MCP Server Configuration](#mcp-server-configuration)
- [Best Practices](#best-practices)
- [Troubleshooting](#troubleshooting)

---

## Naming Conventions

### Regeln

1. **UPPERCASE_SNAKE_CASE** - Alle Buchstaben groß, Wörter mit Unterstrich getrennt
2. **Beschreibende Namen** - Klar erkennbar, wofür die Variable ist
3. **Konsistente Suffixe:**
   - `_ENABLED` - Boolean zum Aktivieren (MCP-Server)
   - `_URL` - API-Endpunkte
   - `_KEY` - API-Schlüssel
   - `_TOKEN` - Authentifizierungs-Token

---

## Core System

### Instanzkennung

```bash
# Der Name DIESER Instanz, wie die Gegenstellen ihn fuehren.
# Haushalt: household · xidra: xidra
INSTANCE_ID=household
```

**Vorgabe:** leer.
**Wofuer:** Eine Instanz kannte sich bis 2026-10-27 selbst nicht — sie trug nur
ihren Ed25519-Foederationsschluessel, der kein lesbarer Name ist. Der Wert
entscheidet, ob ein Scan-Ziel die eigene oder eine fremde Instanz meint.

🛑 **Er muss Zeichen fuer Zeichen der `id` in der `targets.yaml` des Scanners
entsprechen** (`renfield-mcp-scanner`). Verglichen wird ohne Ruecksicht auf
Gross-/Kleinschreibung und Randleerzeichen.

🛑 **Fail-closed, und darum eine STILLE Falle bei einem falschen Wert:** ist er
leer, gilt jedes benannte Ziel als fremd; die Scan-Fertigmeldung zeigt dann
statt des Knopfes zum Paperless-Dokument nur einen Hinweis. Steht hier ein
anderer Name als beim Scanner, passiert dasselbe fuer JEDEN eigenen Scan — kein
Fehler im Protokoll, nur ein fehlender Knopf. Wer die Ziele im Scanner
umbenennt, zieht diesen Wert mit. Hergang:
`docs/design/cross-instance-document-reference.md`.

---

### Edition & Feature-Flags

```bash
# Edition: "community" (Haushalt, alle Bereiche an) oder "pro" (Business, ohne Smart Home)
RENFIELD_EDITION=community

# Einzelne Bereiche gegen die Vorgabe der Edition übersteuern (leer = Vorgabe)
# FEATURE_SMART_HOME=
# FEATURE_CAMERAS=
# FEATURE_SATELLITES=
# FEATURE_VOICE=
# FEATURE_TASKS=
# FEATURE_KNOWLEDGE=
# FEATURE_KNOWLEDGE_GRAPH=
```

**Defaults:** `RENFIELD_EDITION`: `community` · alle `FEATURE_*`: leer (Vorgabe der Edition).
`community` schaltet alle sieben Bereiche ein, `pro` alle aus; ein unbekannter Editionsname
bekommt die `pro`-Vorgabe. Ein gesetztes `FEATURE_*` gewinnt gegen die Vorgabe
(`Settings.features`). Die aufgelösten Flags schalten Backend-Teile (z. B. lädt erst
`smart_home` die Home-Assistant-Anbindung) und gehen ans Frontend.

---

### Datenbank

```bash
# PostgreSQL Passwort
POSTGRES_PASSWORD=changeme_secure_password
```

**Default:** `changeme`
**Hinweis:** In Produktion IMMER ändern!

```bash
# Entweder die vollständige URL setzen …
# DATABASE_URL=postgresql://<user>:<passwort>@<host>:5432/<db>
# … oder die Einzelteile, aus denen sie gebaut wird, wenn DATABASE_URL leer ist
POSTGRES_USER=renfield
POSTGRES_HOST=postgres
POSTGRES_PORT=5432
POSTGRES_DB=renfield

# Connection-Pool je Prozess (SQLAlchemy)
DB_POOL_SIZE=10
DB_MAX_OVERFLOW=20
DB_POOL_RECYCLE=3600      # Sekunden, nach denen eine Pool-Verbindung erneuert wird
```

**Defaults:** `DATABASE_URL`: leer (aus `POSTGRES_*` zusammengesetzt) · `POSTGRES_USER`: `renfield` ·
`POSTGRES_HOST`: `postgres` · `POSTGRES_PORT`: `5432` · `POSTGRES_DB`: `renfield` ·
`DB_POOL_SIZE`: `10` (1–100) · `DB_MAX_OVERFLOW`: `20` (0–200) · `DB_POOL_RECYCLE`: `3600` (60–86400)
**Hinweis:** Die Pool-Summe je Prozess nicht über ~45 heben, solange `max_connections=100`
gilt und zwei Prozesse sie teilen — sonst tauscht man Pool-Timeouts gegen „too many connections".

---

### Redis

```bash
# Wird automatisch konfiguriert
REDIS_URL=redis://redis:6379
```

**Default:** `redis://redis:6379`
**Hinweis:** Nur ändern wenn externes Redis verwendet wird.

---

### Ollama LLM

```bash
# Ollama URL (intern oder extern)
OLLAMA_URL=http://ollama:11434
OLLAMA_URL=http://gpu-server.local:11434  # Externe GPU-Instanz

# Optional: Fallback-URL wenn OLLAMA_URL nicht erreichbar (z.B. GPU-Host offline)
# Empfohlen wenn OLLAMA_URL auf ein externes Gerät zeigt.
# Im Docker-Container: http://host.docker.internal:11434 = Ollama auf dem Docker-Host
OLLAMA_FALLBACK_URL=http://host.docker.internal:11434

# Optional: Separate Ollama-Instanz nur für Embedding-Erzeugung
# Verhindert, dass Embedding-Calls mit LLM-Inferenz um GPU-Ressourcen konkurrieren
OLLAMA_EMBED_URL=http://host.docker.internal:11434

# Timeout-Konfiguration
OLLAMA_CONNECT_TIMEOUT=10.0    # TCP-Verbindungs-Timeout in Sekunden (Default: 10)
OLLAMA_READ_TIMEOUT=300.0      # Lese-Timeout für lange LLM-Antworten (Default: 300)

# Legacy Modell (Fallback für alle Rollen)
OLLAMA_MODEL=qwen3:8b

# Multi-Modell Konfiguration (überschreibt OLLAMA_MODEL pro Rolle)
OLLAMA_CHAT_MODEL=qwen3:14b          # Chat-Antworten
OLLAMA_RAG_MODEL=qwen3:14b           # RAG-Antworten
OLLAMA_EMBED_MODEL=nomic-embed-text  # Embedding-Erzeugung
OLLAMA_INTENT_MODEL=qwen3:8b         # Intent-Erkennung
OLLAMA_NUM_CTX=32768                  # Context Window für alle Ollama-Calls
```

**Defaults:**
- `OLLAMA_URL`: `http://ollama:11434`
- `OLLAMA_FALLBACK_URL`: `""` (kein Fallback)
- `OLLAMA_EMBED_URL`: `None` (verwendet `OLLAMA_URL`)
- `OLLAMA_CONNECT_TIMEOUT`: `10.0` Sekunden
- `OLLAMA_READ_TIMEOUT`: `300.0` Sekunden
- `OLLAMA_MODEL`: `llama3.2:3b` (dev fallback)
- `OLLAMA_CHAT_MODEL`: `llama3.2:3b`
- `OLLAMA_RAG_MODEL`: `llama3.2:latest`
- `OLLAMA_EMBED_MODEL`: `nomic-embed-text`
- `OLLAMA_INTENT_MODEL`: `llama3.2:3b`
- `OLLAMA_NUM_CTX`: `32768`

**Empfohlene Modelle:**
- `qwen3:14b` - Chat, RAG, Intent (empfohlen mit GPU)
- `qwen3:8b` - Gute Alternative für weniger RAM
- `qwen3-embedding:4b` - Embedding-Modell mit exzellentem Deutsch (2560 dim)

---

### Vision LLM (Satellite Camera)

```bash
# Vision-fähiges Modell für Kamera-Snapshots von Satellites
# Leer = Visual Queries deaktiviert (Bilder werden ignoriert)
OLLAMA_VISION_MODEL=qwen3-vl:8b

# Separate URL für den Vision-Tier. Die URL bestimmt das PROTOKOLL:
#   …/v1        → OpenAI-kompatibler Adapter (llama-server, multimodal)
#   Host:Port   → nativer Ollama-Client
OLLAMA_VISION_URL=http://gpu-server.local:8081/v1
```

**Defaults:**
- `OLLAMA_VISION_MODEL`: `""` (deaktiviert) — Code-Default. **Produktion setzt `qwen3.6`** (siehe `k8s/configmap.yaml`).
- `OLLAMA_VISION_URL`: `None` (verwendet Standard-OLLAMA_URL)

### Die URL bestimmt das Protokoll — beide Werte gehören zusammen

`get_vision_client()` wählt anhand der URL: enthält sie `/v1`, kommt der OpenAI-kompatible Adapter zum Einsatz, sonst der native Ollama-Client. Das ist kein Flag, weil das Protokoll eine Eigenschaft des Endpunkts ist, nicht eine Präferenz.

**Konsequenz:** `OLLAMA_VISION_URL` und `OLLAMA_VISION_MODEL` müssen **gemeinsam** umgestellt werden. Eine `/v1`-URL mit `qwen3-vl:8b` schickt einen Modellnamen an llama-server, den es ignoriert; ein Ollama-Host mit `qwen3.6` liefert ein 404, weil das Modell dort nicht liegt.

### Vision läuft seit 2026-09-04 auf dem Hauptmodell (renfield#1206)

`qwen3.6-35b-a3b` trägt `--mmproj` und ist auf der 5090 ohnehin geladen — Vision kostet damit **nirgends zusätzliches VRAM**.

Vorher lief `qwen3-vl:8b` auf dem cluster-internen Ollama. Gemessen belegt dieses Modell **11,9 GB** (nicht die 6,14 GB Dateigröße aus dem Katalog) auf einer 16,3-GB-Karte, die sich Haushalt, xidra und reva teilen — das Laden **verdrängte alle drei anderen Modelle**, Kaltstart 25 s.

Direktvergleich auf synthetischen Scans, drei Degradationsstufen, je 14 Ground-Truth-Felder:

| | Felder | Latenz | VRAM | Kollateralschaden |
|---|---|---|---|---|
| **Hauptmodell** | **41/42** | **1,2–1,7 s** | 0 | keiner |
| `qwen3-vl:8b` | 42/42 | 5,5–26,6 s warm, +25 s kalt | 11,9 GB | räumt die Karte leer |

Der eine Fehltreffer ist eine Ziffer einer Steuernummer auf der am stärksten degradierten Vorlage. Solche Scans landen ohnehin in `/brain/review`.

**Rückbau auf ein dediziertes VLM:** `OLLAMA_VISION_URL` zurück auf den Ollama-Host **und** `OLLAMA_VISION_MODEL` zurück auf `qwen3-vl:8b`. Vision ganz abschalten: `OLLAMA_VISION_MODEL=""`.

Siehe [SATELLITE_CAMERA.md](SATELLITE_CAMERA.md) für Setup und Modellvergleich.

---

### Sprache & Voice

```bash
# Standard-Sprache für STT/TTS
DEFAULT_LANGUAGE=de

# Unterstützte Sprachen (kommasepariert)
SUPPORTED_LANGUAGES=de,en,it,fr

# Whisper STT Modell
WHISPER_MODEL=base

# Piper Multi-Voice Konfiguration (pro Sprache)
PIPER_VOICES=de:de_DE-thorsten-high,en:en_US-amy-medium

# Fallback-Stimme, wenn die angeforderte Sprache nicht in PIPER_VOICES enthalten ist
PIPER_DEFAULT_VOICE=de_DE-thorsten-high
```

**Defaults:**
- `DEFAULT_LANGUAGE`: `de`
- `SUPPORTED_LANGUAGES`: `de,en,it,fr`
- `WHISPER_MODEL`: `base`
- `PIPER_VOICES`: `de:de_DE-thorsten-high,en:en_US-amy-medium`
- `PIPER_DEFAULT_VOICE`: `de_DE-thorsten-high` (Fallback, wenn die Sprache nicht in `PIPER_VOICES` ist)

**Whisper Modelle:**
- `tiny` - Sehr schnell, niedrige Qualität
- `base` - Schnell, gute Qualität (Empfohlen)
- `small` - Langsamer, bessere Qualität
- `medium` - Langsam, hohe Qualität
- `large` - Sehr langsam, beste Qualität

**Piper Stimmen (Beispiele):**
- `de_DE-thorsten-high` - Deutsch, männlich, hohe Qualität
- `de_DE-eva_k-medium` - Deutsch, weiblich, mittlere Qualität
- `en_US-amy-medium` - Englisch (US), weiblich, mittlere Qualität
- `en_GB-cori-medium` - Englisch (UK), weiblich, mittlere Qualität

#### Lokaler STT/TTS-Pfad im Backend

Ohne `VOICE_SERVER_URL` laufen Whisper und Piper im Backend-Prozess
(`services/whisper_service.py`, `services/piper_service.py`) — der Fallback für
Umgebungen ohne voice-server. Nur dieser Pfad liest:

```bash
WHISPER_DEVICE=cpu                 # cpu | cuda
WHISPER_COMPUTE_TYPE=int8          # CPU-Vorgabe; float16 mit cuda, int8_float16 = GPU-Sparmodus
WHISPER_BEAM_SIZE=5
WHISPER_INITIAL_PROMPT=            # leer = kein Kontext-Bias
WHISPER_MAX_CONCURRENT=2           # gleichzeitige STT-Aufrufe (Semaphore gegen OOM bei vielen Satelliten)
TTS_MAX_CONCURRENT=4               # gleichzeitige TTS-Aufrufe
TTS_CACHE_SIZE=256                 # LRU-Cache synthetisierter WAVs je (Stimme, Text); 0 = aus

# Audio-Vorverarbeitung vor Whisper
WHISPER_PREPROCESS_ENABLED=true
WHISPER_PREPROCESS_NOISE_REDUCE=true   # Rauschunterdrückung
WHISPER_PREPROCESS_NORMALIZE=true      # Lautstärke-Normalisierung
WHISPER_PREPROCESS_TARGET_DB=-20.0     # Ziel-Pegel der Normalisierung
```

#### Sprechererkennung

```bash
SPEAKER_RECOGNITION_THRESHOLD=0.25        # Mindest-Ähnlichkeit für eine Zuordnung (0–1)
SPEAKER_RECOGNITION_DEVICE=cpu            # cpu | cuda, für die Einbettung im Backend-Prozess
SPEAKER_AUTO_ENROLL=true                  # unbekannte Sprecher automatisch anlegen
SPEAKER_CONTINUOUS_LEARNING=true          # bekannte Profile bei jedem Zug ergänzen

# Qualitäts-Tor (dunkel): Einbettungen vor dem Mitteln normieren, zu kurze Züge
# nicht anlernen, ein Profil nur bei starkem Treffer verstärken
SPEAKER_QUALITY_GATING_ENABLED=false
SPEAKER_CONTINUOUS_LEARNING_MIN_CONFIDENCE=0.45

# Gezielte Anmeldung: Mindestlänge je Probe, Mindestzahl Proben, die untereinander
# zusammenpassen müssen (mittlerer paarweiser Cosinus), sonst wird abgelehnt
SPEAKER_ENROLL_MIN_DURATION_S=2.0
SPEAKER_ENROLL_MIN_SAMPLES=3
SPEAKER_ENROLL_MIN_COHESION=0.5

# Kontrollierte Erkennung (dunkel): nur gegen angemeldete Referenzprofile, der beste
# Treffer muss den zweitbesten um die Marge schlagen, kein Auto-Anlegen (unbekannte
# Stimmen landen im Prüf-Eimer), Referenzen werden nie aus passiven Zügen verändert
SPEAKER_CONTROLLED_ENROLLMENT_ENABLED=false
SPEAKER_MATCH_MIN_MARGIN=0.1
SPEAKER_REVIEW_BUCKET_CAP=200             # höchstens so viele Kandidaten im Prüf-Eimer

# Wortschatz je Nutzer: Transkripte erkannter Sprecher sammeln, täglicher Neuaufbau
# der Vokabeltabelle für den STT-Bias
SPEAKER_VOCAB_CAPTURE_ENABLED=true
SPEAKER_VOCAB_REBUILD_INTERVAL_SECONDS=86400
```

Design: `docs/design/speaker-enrollment-redesign.md`.

#### voice-server (eigene Config, NICHT diese Backend-`.env`)

Gelesen von `voice-server/voice_server/config.py`. Gleichnamige Variablen
(`WHISPER_DEVICE`, `WHISPER_COMPUTE_TYPE`, `SECRET_KEY`, `LOG_LEVEL`) haben dort
eigene Vorgaben.

| Variable | Default | Bedeutung |
|---|---|---|
| `HOST` / `PORT` | `0.0.0.0` / `8080` | Haupt-Listener |
| `AUTH_REQUIRED` | `true` | `false` = Anfragen ohne Token gelten als anonym (nur clusterintern) |
| `AUTH_MODE` | `local` | `local` (eigenes JWT), `callback` (Prüfung per POST), `registry` (je Client) |
| `JWT_ALGORITHM` | `HS256` | für `AUTH_MODE=local` |
| `AUTH_CALLBACK_URL` / `AUTH_CALLBACK_SECRET` | leer | für `AUTH_MODE=callback`; das Secret geht als `X-Verify-Secret` mit |
| `AUTH_CLIENTS` | `{}` | JSON-Objekt Client-ID → `{"verify_url": …}` oder `{"anonymous": true}` für `AUTH_MODE=registry`; leer = Startabbruch |
| `ANON_PORT` | `8081` | zweiter Listener, nur dort gelten `anonymous`-Zeilen; muss von `PORT` abweichen |
| `ANON_DEFAULT_CLIENT` | leer | Client-ID für Anfragen ohne `X-Voice-Client` am Anon-Port; leer = aus |
| `WHISPER_DEVICE` / `WHISPER_COMPUTE_TYPE` | `cuda` / `int8_float16` | STT-Gerät und Rechentyp |
| `WHISPER_LANGUAGE_DEFAULT` | `de` | STT-Sprache, wenn die Anfrage keine nennt (auch Meetings) |
| `WHISPER_VAD_MIN_SILENCE_MS` | `500` | Mindest-Stille, ab der der Whisper-VAD-Filter trennt |
| `SPEAKER_MODEL_PATH` | `/mnt/llm/voice/ecapa_tdnn.onnx` | ECAPA-Modell |
| `SPEAKER_PROVIDERS` | `["CUDAExecutionProvider", "CPUExecutionProvider"]` | onnxruntime-Provider |
| `MEETING_DIARIZATION_MODEL` | `pyannote/speaker-diarization-3.1` | nur mit `MEETING_ENABLED=true` geladen |
| `HF_TOKEN` | leer | für das pyannote-Modell bei kaltem Cache |
| `PIPER_VOICES_DIR` | `/mnt/llm/voice/piper` | Verzeichnis der Piper-Stimmen (`<stimme>.onnx`) |
| `PIPER_DEFAULT_VOICE_DE` / `PIPER_DEFAULT_VOICE_EN` | `de_DE-thorsten-medium` / `en_US-amy-medium` | Stimme für `de*`; jede andere Sprache bekommt die englische |
| `PIPER_USE_CUDA` | `true` | Piper-Stimmen auf der GPU laden |
| `MAX_CONCURRENT_SESSIONS` | `16` | gleichzeitige `/ws/voice`-Sitzungen |
| `OPUS_MAX_DECODED_SECONDS` | `1800` | Schutz gegen Dekodier-Verstärkung auf `/stt-opus`; keine Aufnahmegrenze |

**Hinweis:** Die Frontend-Sprache wird unabhängig im Browser gespeichert (`localStorage`) und kann über das Globus-Symbol im Header geändert werden.

---

### Monitoring

```bash
# Prometheus Metrics Endpoint aktivieren
METRICS_ENABLED=false
```

**Default:** `false`

**Exposure:** `/metrics` ist NUR in-cluster erreichbar — der Ingress routet den
Pfad nicht (nur `/api`, `/ws`, `/health` gehen ans Backend), der Service ist
ClusterIP; extern landet `/metrics` auf der SPA. Der Endpoint selbst hat keine
Auth — vor einem externen Expose (Ingress-Pfad) MUSS eine Auth-Schicht davor.
Der `endpoint`-Label der HTTP-Metriken normalisiert numerische/UUID/hex-
Segmente zu `{id}` (Kardinalitätsschutz).

**Wenn aktiviert:**
- `/metrics` Endpoint im Prometheus-Format verfügbar
- MCP-Health-Heartbeat: `renfield_mcp_health_ticks_total` + `renfield_mcp_health_problem_servers` (#1107)
- HTTP Request Counter + Latency Histogram
- `renfield_websocket_connections{type}`: offene WebSocket-Verbindungen je Art
  (`chat`, `satellite`, `device`, `kiosk`, `user`, `knowledge_graph`,
  `wakeword`, `presence_debug`, sonst `other`). Gezählt an EINER Stelle
  (`utils/metrics.py::WebSocketGaugeMiddleware`): ab dem `accept`, bis der
  Endpunkt zurückkehrt; ein abgelehnter Handshake zählt nie (#82)
- `renfield_llm_call_duration_seconds{model,call_type,outcome}`: Dauer der
  LLM-Aufrufe der Agentenschleife (`agent_preselect`, `agent_preselect_areas`, `agent_step`,
  `agent_retry`, `agent_summary`, `agent_answer` (der Schreibaufruf der
  Schlussantwort); `outcome` = `ok`/`timeout`/`error`). Andere
  LLM-Aufrufe (Router, Intent, Erinnerungs-Extraktion, RAG-Antwort) werden
  NICHT gemessen (#82)
- `renfield_mcp_tool_duration_seconds{server,outcome}`: Dauer der an einen
  MCP-Server abgesetzten Werkzeugaufrufe. `outcome` folgt dem Gesundheitsurteil:
  `ok`, `app_error` (der Server hat mit einem Fehlerergebnis geantwortet),
  `timeout` (das Einzige, was `calls_failing` zählt), `error` (Ausnahme oder
  tote Sitzung). Abweisungen VOR dem Absetzen (Berechtigung, Validierung,
  Rate-Limit, nicht verbunden) werden nicht gezählt; die Funktionssonden des
  Health-Monitors schon. Aufrufe an Föderations-Peers werden bewusst NICHT
  gemessen (der Peer-Name ist personenbezogen). Bewusst kein `tool`-Label (#82)
- Die drei Gauges ohne Label (`renfield_mcp_health_problem_servers`,
  `renfield_memory_active_total`, `renfield_kg_conflation_candidates`) stehen
  auf `NaN`, bis ihr Lauf im Prozess zum ersten Mal gemessen hat: „nie
  gemessen" ist keine gemessene Null (#82)
- `renfield_rag_search_duration_seconds{outcome}`: Dauer einer RAG-Suche
  (Embedding, Abruf, Rerank, Kontexterweiterung; #82)
- Agent Steps Histogram
- `renfield_agent_outcome_total{outcome}`: wie ein Agent-Lauf endete, ein Wert je
  `AgentService.run()` (ein orchestrierter Zug zählt je Teil-Agent). Werte in
  `utils/metrics.py::AGENT_OUTCOMES`: `final_answer`, `aborted`, `cancelled`,
  `error`, `llm_error`, `empty_response`, `parse_failed_no_results` und
  `summary_<auslöser>` (`max_steps`, `loop_detected`, `timeout_total`,
  `answer_write_failed`, …; #1381)
- `renfield_agent_schema_repairs_total{kind}`: Agent-Antworten, die erst nach
  einer Formreparatur angenommen wurden (`answer_without_action`: `{"answer": …}`
  ohne `action`, #1381); der Lauf selbst zählt als `final_answer`
- `renfield_voice_empty_turn_total{source,kind}`: Sprachdurchläufe ohne Text,
  nach Grund (`no_audio`, `stt_error`, `vad_floor`, `vad_heard_speech`,
  `cap_reached`, `button`, `unknown_end`; #1386, Bedeutung in
  `ha_glue/services/voice_empty_turn.py`). `vad_floor` gegen
  `vad_heard_speech` entscheidet ab Satellit v1.4.13 dessen eigene Meldung
  `vad_speech_seen` in `audio_end`, bei älteren Satelliten die Aufnahmelänge;
  nur `vad_heard_speech` löst am Satelliten ein kurzes LED-Signal aus
  (`feedback_cue`, kein Ton)
- `renfield_presence_voice_check_total{decision,outcome}`: was eine
  Raumentscheidung bei einer Sprach-/Auth-Sichtung glaubte — die kostenlose
  Grundwahrheit, an der Raumentscheidung v2 gemessen wird, bevor sie den
  Präsenzzustand bestimmen darf. `decision`: `legacy` oder `v2` (je Person über
  alle Geräte, nur die Geräte — die Sichtung ist die geprüfte Wahrheit);
  `outcome`: `match` (in der Zone der Sichtung), `miss` (woanders), `unplaced`
  (nirgends: abwesend, Raum unbekannt, kein Gerät). Im Schattenbetrieb zählen
  beide, mit `PRESENCE_PLACEMENT_V2_STATE_ENABLED` nur `v2`. Kein Nutzer, kein Raum
  im Label
- Alle vier mit 0 vorbelegt, damit `increase()` auch das erste Ereignis sieht
- Circuit Breaker State + Failures

Die WebSocket-, LLM- und MCP-Metriken standen seit 2026-02 in dieser Liste,
hatten aber bis #82 keinen Aufrufer und blieben leer. Kein Label trägt eine
Nutzer-, Sitzungs- oder Gerätekennung. Nur der Backend-Prozess exportiert:
die Worker (Dokumente, Meetings, PDF-Split) haben kein `/metrics`.

**Prometheus Scrape Config:**
```yaml
scrape_configs:
  - job_name: 'renfield'
    static_configs:
      - targets: ['renfield-backend:8000']
```

**Grafana-Dashboards:** drei Dashboards als JSON samt Provisioning-Datei unter
`config/monitoring/grafana/`, Anleitung in `config/monitoring/README.md`. Ein
Grafana oder Prometheus gehört NICHT zum Repository und wird nicht mit
ausgerollt.

#### voice-server (eigene Config, NICHT diese Backend-`.env`)

```bash
METRICS_ENABLED=false   # voice-server: Prometheus-Exporter an
METRICS_PORT=9100       # eigener Port, nie der API-Port 8080
```

**Default:** `false` / `9100` (#1642). Gelesen von `voice-server/voice_server/config.py`.

- **Eigener Port, nicht `/metrics` auf 8080:** der externe Ingress des
  voice-servers routet den GANZEN Pfad `/` von Port 8080. Eine Route dort
  wäre außerhalb des Clusters erreichbar. Port 9100 steht in keinem Service,
  auf den ein Ingress zeigt; eine NetworkPolicy lässt nur den Prometheus-Agenten
  durch.
- **Präfix `voice_server_`, nicht `renfield_`:** derselbe voice-server bedient
  Haushalt, xidra und Reva. Die Reihen beschreiben den Server als Ganzes.
- **Reihen:** `voice_server_stt_duration_seconds{pass,outcome}`,
  `voice_server_tts_sentence_duration_seconds{voice,outcome}`,
  `voice_server_speaker_embed_duration_seconds{outcome}`,
  `voice_server_sessions_active`, `voice_server_sessions_rejected_total{reason}`
  (nur Abweisungen wegen Überlast), `voice_server_component_ready{component}`
  (`stt`, `speaker`; `meeting` nur bei `MEETING_ENABLED=true`). `outcome` ist
  `ok`, `error` oder `cancelled` (Barge-in, geschlossene Sitzung — kein Fehler).
- **Inhaltsfrei:** kein Transkript, kein Nutzer, kein Gerät, kein Client, kein
  Sprecher in einem Label. Alle festen Kombinationen sind mit 0 vorbelegt.
- Aus: kein Objekt, kein Port, jeder Messaufruf kehrt sofort zurück.

---

### Logging

```bash
# Log Level
LOG_LEVEL=INFO
```

```bash
# User content in log lines (#1565)
LOG_CONTENT=false
```

**Default:** `false`. Aus: Eine Logzeile nennt bei Nutzerinhalten (Chat-Nachrichten, Transkriptionen, Modellantworten, Titel, Dateinamen, Anfragen, Entitätsnamen) — auch auf DEBUG — nur die Länge (`<87 chars>`, `utils/log_safety.logged_content`). An: den Text, auf 100 Zeichen gekürzt. Ein gezielter Debug-Schalter je Instanz, nie ein Dauerzustand: das Pod-Log liest, wer den Cluster betreibt.

**Default:** `INFO`

**Levels:**
- `DEBUG` - Alles loggen (für Entwicklung)
- `INFO` - Normale Informationen (Empfohlen)
- `WARNING` - Nur Warnungen und Fehler
- `ERROR` - Nur Fehler

---

### Agent Loop (ReAct)

```bash
# Agent Loop aktivieren (Multi-Step Tool Chaining)
AGENT_ENABLED=false

# Maximale Reasoning-Schritte pro Anfrage
AGENT_MAX_STEPS=12

# Timeout pro LLM-Call (Sekunden)
AGENT_STEP_TIMEOUT=30.0

# Gesamt-Timeout für gesamten Agent-Run (Sekunden)
AGENT_TOTAL_TIMEOUT=120.0

# Mehrere unabhängige Tools in EINEM Schritt (`{"actions": [...]}`)
AGENT_PARALLEL_TOOLS=true

# Höchstzahl der Aufrufe in einem solchen Schritt (2–20). Eine längere Liste
# führt NICHTS aus; das Modell bekommt die Grenze gemeldet. Nicht über
# AGENT_HISTORY_LIMIT / 4 setzen: ein Schritt belegt zwei Verlaufseinträge je Aufruf.
AGENT_MAX_PARALLEL_CALLS=5

# Optionales separates Modell für Agent (Standard: OLLAMA_MODEL)
# AGENT_MODEL=qwen3:14b

# Optionale separate Ollama-Instanz für Agent
# AGENT_OLLAMA_URL=http://gpu-server.local:11434

# 🛑 DIAGNOSE, dunkel: protokolliert den VOLLSTÄNDIGEN Vorauswahl-Prompt auf
# INFO. Der Prompt trägt die Nachricht des Nutzers UNGEKÜRZT — die reguläre
# Zeile zeigt nur die ersten 60 Zeichen. Darum ein eigener Schalter und NICHT
# `LOG_LEVEL=DEBUG`: die loguru-Senke ist global und einstufig, ein DEBUG-Lauf
# schriebe auch gespeicherte Nachrichten und Gedächtnisauszüge aus anderen
# Modulen mit. Für eine Diagnose anlegen, den fraglichen Zug fahren, wieder
# ausschalten.
AGENT_PRESELECT_PROMPT_DUMP=false

# 🛑 DIAGNOSE, dunkel (#1793): schreibt vor JEDEM LLM-Aufruf der Agentenschleife
# (Vorauswahl, Schritt, Wiederholung, Zusammenfassung) eine Datei
# `{DIR}/{session_id}-step{N}-{preselect|step|retry|summary}.json` mit genau
# dem, was an den Client geht: messages, model, options, tools/format. Beide
# Werte müssen gesetzt sein; ein LEERES Präfix schreibt NICHTS, auch mit
# Verzeichnis. Dateien mit Modus 0600, nie über einen vorhandenen Namen oder
# Symlink hinweg. Ins Protokoll gehen nur Dateiname und Größe (DEBUG), ein
# Schreibfehler als EINE Warnung mit dem Ausnahmetyp; der Zug läuft weiter.
# Datenschutz: die Dateien enthalten ALLES, was ans Modell geht (Gedächtnis,
# Dokumentauszüge, Gespräch). Nur mit einem Präfix benutzen, das synthetische
# Sitzungen trifft, und danach wieder ausschalten. Nicht in der ConfigMap.
# AGENT_PROMPT_DUMP_DIR=/tmp/prompt-dump
# AGENT_PROMPT_DUMP_SESSION_PREFIX=canary-

# Bindet die Antwort der Werkzeug-Vorauswahl an ein JSON-Schema (Wurzel-Array,
# `enum` ueber die angebotenen Namen, `maxItems`). Der PROMPT bleibt dabei
# unveraendert — darum unterscheiden sich an/aus in genau einer Variable.
#
# Warum es das gibt: ohne Bindung ist eine unparsbare Antwort bauartbedingt
# moeglich, und sie kostet nicht die Genauigkeit der Vorauswahl, sondern ihre
# ganze Wirkung — der Fehlerzweig gibt `None` zurueck und ALLE Werkzeuge landen
# im Agent-Prompt. Am 2026-10-28 live beobachtet: auf „scanne nach xidra"
# antwortete das Modell in der Form eines Werkzeug-AUFRUFS statt mit der Liste.
# Dieselbe Eingabe traf am Pruefstand 5/5 richtig — die freie Form war das
# Problem, nicht der Prompt.
#
# 🛑 Die Trefferquote aendert sich dadurch NICHT: 90/95 (95 %) gebunden wie
# ungebunden, Fall fuer Fall gleich. Der Gewinn ist allein die Zusicherung.
# 🛑 `maxItems` ist dabei Pflicht: `uniqueItems` wird von llama-server NICHT
# erzwungen, und ohne Laengengrenze wiederholt das Modell einen gueltigen Namen
# bis das Token-Budget aufgebraucht ist — dann ist die Antwort abgeschnitten und
# wieder unparsbar. Mit Grenze kamen alle drei boshaften Pruefprompts sauber
# zurueck, ohne sie zwei von drei nicht.
AGENT_PRESELECT_TYPED=false

# Leere Vorauswahl = kein Werkzeug (#1599, dunkel). Antwortet die Vorauswahl
# mit `[]` (die Aufgabe braucht kein Werkzeug — Rechnen, Smalltalk), bekommt
# der Agent mit `true` KEINE Werkzeuge statt aller; eine Nutzerkorrektur
# nagelt ihre Werkzeuge trotzdem fest. Nur eine sauber gelesene LEERE LISTE
# nimmt diesen Weg — kaputtes JSON, Zeitueberschreitung oder nur unbekannte
# Namen fallen weiter auf alle Werkzeuge zurueck. Gemessen vor dem Bau
# (agent_trajectories, 21.10.–20.11.2026): 34 von 35 Zuegen mit allen
# Werkzeugen nach unbrauchbarer Vorauswahl riefen gar keins.
AGENT_PRESELECT_EMPTY_MEANS_NONE=false

# Konversations-Kontext im Agent Loop (Anzahl Nachrichten)
AGENT_CONV_CONTEXT_MESSAGES=12

# Zeichen-Cap pro komprimierter Historien-Nachricht im Agent-Prompt.
# Zusammen mit LLM_OPENAI_NUM_CTX anheben, um ein großes Kontextfenster
# tatsächlich zu nutzen (z. B. 2000 bei 256k-Server).
AGENT_HISTORY_MESSAGE_MAX_CHARS=500

# Zeichen-Cap für Text-Tool-Ergebnisse im Agent-Scratchpad (strukturierte
# Ergebnisse steuert das Token-Budget). Bei großem Kontextfenster anheben
# (z. B. 32000). WICHTIG: zusammen mit AGENT_RESPONSE_TRUNCATION anheben —
# das kappt Text-Ergebnisse bereits bei der Step-Erzeugung (Default 2000);
# ohne beides bleibt der Lese-Cap wirkungslos.
AGENT_TOOL_RESULT_TEXT_MAX_CHARS=8000
AGENT_RESPONSE_TRUNCATION=2000

# Soft-Prompt-Target (#1104, optional): oberhalb dieses Werts (aber unter dem
# harten 85%-Budget) läuft NUR die adaptive Tool-Result-Reduktion, dimensioniert
# auf das Target — hält die Prefill-Latenz auf großen Kontextfenstern
# interaktiv, ohne Historie/Memory/Dokumente zu opfern. Leer = aus.
# AGENT_PROMPT_TARGET_TOKENS=65536

# Ausgabe-Budget einer Agent-Antwort in Tokens. Steuert BEIDES: die
# Reservierung, die _enforce_token_budget für die Antwort freihält, UND das
# `max_tokens`, das an den Server geht. Bis 2026-08 waren die zwei entkoppelt
# (die Grenze stand als Literal in prompts/agent.yaml) — dieser Wert zu
# erhöhen verschob nur die Reservierung, und längere Antworten wurden weiter
# bei 2048 Tokens mitten im Satz gekappt. Anheben, wenn Antworten lange Listen
# aufzählen sollen; ein Erreichen der Grenze loggt jetzt eine WARNING und
# zählt renfield_llm_response_truncated_total. Gilt seit #1360 auch für die
# Summary-Antwort (Abbruch nach max_steps, Loop-Guards, unparsebarem
# final_answer …) — vorher hing die an einem eigenen 1500er-Literal.
AGENT_DEFAULT_NUM_PREDICT=2048

# Agent Router Timeout (Sekunden) — der Chat-Weg ruft den Router seit Stufe 5 nicht mehr
AGENT_ROUTER_TIMEOUT=30.0
```

**Defaults:**
- `AGENT_ENABLED`: `false` (Opt-in)
- `AGENT_MAX_STEPS`: `12`
- `AGENT_STEP_TIMEOUT`: `30.0`
- `AGENT_TOTAL_TIMEOUT`: `120.0`
- `AGENT_MODEL`: None (nutzt `OLLAMA_MODEL`)
- `AGENT_OLLAMA_URL`: None (nutzt `OLLAMA_URL`)
- `AGENT_CONV_CONTEXT_MESSAGES`: `12`
- `AGENT_HISTORY_MESSAGE_MAX_CHARS`: `500`
- `AGENT_TOOL_RESULT_TEXT_MAX_CHARS`: `8000`
- `AGENT_RESPONSE_TRUNCATION`: `2000`
- `AGENT_PROMPT_TARGET_TOKENS`: None (aus)
- `AGENT_DEFAULT_NUM_PREDICT`: `2048`
- `AGENT_ROUTER_TIMEOUT`: `30.0`

```bash
AGENT_ROLES_PATH=config/agent_roles.yaml   # Rollen-Definitionen
AGENT_ROUTER_MODEL=                        # leer => OLLAMA_INTENT_MODEL, sonst OLLAMA_MODEL
AGENT_PRESELECT_TIMEOUT=10.0               # Werkzeug-Vorauswahl (1–60 s)
AGENT_BUDGET_THRESHOLD=0.85                # Anteil des Token-Budgets, ab dem gekürzt wird (0,5–0,99)

# Cross-MCP-Orchestrator (opt-in): führt einen Plan aus, den ein Plugin liefert
# (`pre_orchestration`). Der Modell-Planer davor läuft seit Stufe 5 nicht mehr.
AGENT_ORCHESTRATOR_ENABLED=false
AGENT_ORCHESTRATOR_PARALLEL=true           # Teil-Agenten parallel
ORCHESTRATOR_SYNTHESIS_TIMEOUT=30.0        # Zusammenführungs-Aufruf (5–300 s)
# Kill-Switches der Typed-Contracts-Phasen (docs/architecture/orchestrator-typed-contracts-plan.md):
ORCHESTRATOR_DETERMINISTIC_MERGE=true      # Teilantworten unter Rollen-Überschrift aneinanderreihen statt LLM-Synthese
ORCHESTRATOR_TYPED_PLANNER=true            # Planer per JSON-Schema (Rollen als Enum) binden
ORCHESTRATOR_TYPED_CONTRACTS=true          # Domänen mit DomainContract aus Werkzeugdaten rendern

# Zusammenfassung einer Konversation, sobald sie mehr Nachrichten hat (0 = aus)
CONVERSATION_SUMMARY_THRESHOLD=10

# Abgleich mit früheren Intent-Korrekturen
INTENT_FEEDBACK_CACHE_TTL=300                 # Sekunden
INTENT_FEEDBACK_SIMILARITY_THRESHOLD=0.75     # ähnliche frühere Korrekturen zeigen
INTENT_FEEDBACK_COMPLEXITY_THRESHOLD=0.80     # strengere Schwelle für „einfach oder komplex?"

# Antwortkarte inline vor dem done-Frame senden (Hook build_assistant_card); aus = Karte
# wie bisher über den post_message-Hook nach done
CARD_EMIT_INLINE=false
```

### OpenAI-kompatibler LLM-Endpoint (llama-server / vLLM / OpenRouter)

```bash
# Basis-URL eines OpenAI-kompatiblen Endpoints. Wenn gesetzt, nutzt der
# Agent-Tier (und standardmäßig chat + intent) diesen Endpoint statt Ollama.
# Per-Tier abschaltbar: LLM_OPENAI_FOR_{AGENT,CHAT,INTENT}=false — RAG/KG/MEMORY
# existieren als Flags, werden aber NICHT gelesen (s. Abschnitt unten).
# LLM_OPENAI_BASE_URL=http://gpu-server.local:8081/v1

# Bearer-Key für externe APIs (OpenRouter, vLLM mit Auth). llama-server
# ignoriert den Wert; ohne Key wird "no-key" gesendet.
# LLM_OPENAI_API_KEY=sk-or-...

# Logischer Modellname des Endpoints (llama-server --alias)
# LLM_OPENAI_MODEL=qwen3.6

# Kontextfenster des externen Servers (MUSS dessen --ctx-size entsprechen,
# z. B. 262144 auf gpu-server.local:8081). Weitet NUR das backendseitige
# Token-Budget des Agent-Loops (_enforce_token_budget) — der Server selbst
# ignoriert client-seitiges num_ctx, sein --ctx-size gilt. Ungesetzt =>
# Budget gegen OLLAMA_NUM_CTX (Legacy). Um das Fenster real zu füllen,
# zusätzlich AGENT_HISTORY_MESSAGE_MAX_CHARS / AGENT_TOOL_RESULT_TEXT_MAX_CHARS
# + AGENT_RESPONSE_TRUNCATION (beide zusammen!) / KNOWLEDGE_CONTEXT_CHUNK_CHARS
# / AGENT_CONV_CONTEXT_MESSAGES anheben. Das sind alles EINGABE-Caps: soll die
# Antwort selbst länger werden, braucht es AGENT_DEFAULT_NUM_PREDICT (Default
# 2048 Tokens, kappt sonst mitten im Satz).
# ACHTUNG Fallback: bei LLM_OPENAI_FALLBACK_ENABLED laufen Prompts > OLLAMA_NUM_CTX
# im Ausfall-Fall degradiert (Ollama schneidet still ab; WARNING im Log).
# Ausnahme Schicht-A-Faktenextraktion: sie teilt ein zu großes Fenster im
# Ausfall-Fall selbst auf (FallbackContextTooSmall), es geht nichts verloren.
# LLM_OPENAI_NUM_CTX=262144

# Reasoning-Budget für Reasoning-Modelle hinter dem Endpoint
# ("minimal"/"low"/"medium"/"high"/"none", providerabhängig). Wird NUR bei
# gesetztem Wert als `reasoning_effort` im Request-Body mitgesendet —
# llama-server ignoriert unbekannte Felder, lokale Deployments bleiben
# byte-identisch. Ohne diesen Wert laufen Reasoning-Modelle (GLM-5.x, Kimi,
# DeepSeek, GPT-5.x) auf ihrem Default-Effort: gemessen ~30s Time-to-First-
# Token pro Agent-Step, ~100s pro Multi-Step-Turn.
# LLM_OPENAI_REASONING_EFFORT=low

# In-Cluster-Fallback (Resilienz). Der OpenAI-compat-Primary
# (LLM_OPENAI_BASE_URL, z. B. die externe gpu-server.local-llama-server-Box) ist ein
# Single-Point-of-Failure: kann er nicht liefern, scheitert der ganze Turn
# ("Connection error", Ausfall 2026-08-08). Ist dies an, wird auf das
# In-Cluster-Ollama (OLLAMA_URL) umgeleitet, wenn der Primary NICHT LIEFERN KANN:
# Verbindungsfehler (Box down) ODER 5xx (z. B. Cold-Model-503 im Warmup). Ein
# langsamer-aber-gesunder Primary (Read/Pool-Timeout) wird NICHT umgeleitet
# (kein stiller Qualitätsverlust), 4xx werden durchgereicht. Erholung
# automatisch (Primary immer zuerst). Nur die OpenAI-compat-Strecke braucht das
# — die Ollama-Strecke hat bereits OLLAMA_FALLBACK_URL. Gilt für chat/agent/
# intent (Streaming: Failover nur, wenn der ERSTE Chunk scheitert). Bekannte
# Grenze: ein Primary, der die Verbindung annimmt und dann HÄNGT, wird vom
# asyncio.wait_for des Aufrufers abgebrochen, bevor der Failover greift.
# LLM_OPENAI_FALLBACK_ENABLED=true

# Modell für den Ollama-Fallback. Der Modellname des Primary (Alias
# LLM_OPENAI_MODEL wie "qwen3.6", oder ein Rollen-Modell) wird NICHT
# wiederverwendet — er existiert evtl. nicht auf Ollama und würde beim Failover
# 404en. Beim Failover nutzen ALLE hier laufenden Tiers (chat/agent/intent)
# DIESES eine resident geladene Modell. Leer => OLLAMA_MODEL (empfohlen:
# qwen3:14b, in-cluster gepinnt).
# LLM_OPENAI_FALLBACK_MODEL=qwen3:14b

# Boot-Gate (k8s wait-for-deps Init-Container, backend + document-worker):
# Ist LLM_OPENAI_FALLBACK_ENABLED=true, wartet der Init NICHT unbegrenzt auf
# gpu-server.local, sondern höchstens WAIT_CUDA_MAX_SECONDS (Default 180) und bootet
# dann trotzdem — der Runtime-Fallback deckt LLM-Aufrufe, bis cuda zurück ist.
# So kommt das Backend auch dann hoch, wenn cuda beim Deploy weg ist (Ausfall
# 2026-08-08). Bei =false bleibt das strikte Warten (kein 503 beim ersten Call).
# Gewartet wird auf ${LLM_OPENAI_BASE_URL%/v1}/health, nicht auf einen festen
# Namen — bin/gpu-failover.sh verschiebt die URL nach Host D (docs/GPU_FAILOVER.md).
# WAIT_CUDA_MAX_SECONDS=180

# Derselbe Init wartet auf OLLAMA_EMBED_URL (sonst OLLAMA_URL) /api/version,
# IMMER zeitbegrenzt: nach WAIT_OLLAMA_MAX_SECONDS startet der Pod eingeschränkt,
# statt bei einem Ollama-Ausfall im Init zu hängen (strategy Recreate: der alte
# Pod ist dann schon weg). Nur Manifest, kein Backend-Setting.
# WAIT_OLLAMA_MAX_SECONDS=120

# meeting-worker-Init: wartet per TCP auf Host:Port aus VOICE_SERVER_URL (leer =
# kein Warten), höchstens WAIT_VOICE_MAX_SECONDS, danach eingeschränkt weiter.
# WAIT_VOICE_MAX_SECONDS=120
```

**Defaults:**
- `LLM_OPENAI_BASE_URL`: None (Ollama wird verwendet)
- `LLM_OPENAI_API_KEY`: None (sendet "no-key")
- `LLM_OPENAI_MODEL`: `qwen3.6`
- `LLM_OPENAI_NUM_CTX`: None (Budget gegen `OLLAMA_NUM_CTX`)
- `LLM_OPENAI_REASONING_EFFORT`: None (kein reasoning_effort im Request)
- `LLM_OPENAI_FALLBACK_ENABLED`: `false` (opt-in pro Instanz; braucht ein erreichbares In-Cluster-`OLLAMA_URL`)
- `LLM_OPENAI_FALLBACK_MODEL`: `""` (=> `OLLAMA_MODEL`, z. B. `qwen3:14b`)

**Wann aktivieren:**
Der Agent Loop ermöglicht komplexe, mehrstufige Anfragen mit bedingter Logik und Tool-Verkettung:
- "Wie ist das Wetter in Berlin und wenn es kälter als 10 Grad ist, suche ein Hotel"
- "Schalte das Licht ein und dann stelle die Heizung auf 22 Grad"

Einfache Anfragen ("Schalte das Licht ein") nutzen weiterhin den schnellen Single-Intent-Pfad.

#### Welche Tiers wirklich verdrahtet sind

`LLM_OPENAI_FOR_*` existiert für sechs Tiers, aber **nur drei werden im Code abgefragt**:

| Flag | Wirksam? | Wer liest es |
|---|---|---|
| `LLM_OPENAI_FOR_AGENT` | ja | `llm_client`, `agent_service`, `orchestrator` |
| `LLM_OPENAI_FOR_CHAT` | ja | `llm_client.get_default_client` |
| `LLM_OPENAI_FOR_INTENT` | ja (seit 2026-09) | `llm_client.get_intent_client` → `is_ocr_gibberish`, Follow-up-Chips |
| `LLM_OPENAI_FOR_RAG` | **nein** | — |
| `LLM_OPENAI_FOR_KG` | **nein** | — |
| `LLM_OPENAI_FOR_MEMORY` | **nein** | — |

Die drei unwirksamen Flags sind tote Konfiguration — Setzen ändert nichts. Sie bleiben
vorhanden, weil die Tiers existieren; verdrahtet werden sie, wenn ein Bedarf entsteht.

**`LLM_OPENAI_FOR_INTENT` war bis 2026-09 ebenfalls tot.** Der Intent-Tier lief still auf
dem Hauptmodell, während der konfigurierte `OLLAMA_INTENT_MODEL`-Name an llama-server
übergeben wurde — das ignoriert angeforderte Modellnamen, also sah die Einstellung
konfiguriert aus und tat nichts.

#### `AGENT_ROUTER_URL` — der Router folgt den Tier-Flags NICHT

**Seit Stufe 5 ruft der Chat-Weg die Rollen-Klassifikation nicht mehr** (`AgentRouter.settled_role`
legt die Rolle ohne Modell fest); der Abschnitt beschreibt den verbliebenen Code.

Die Rollen-Klassifikation (`agent_router.classify`) umgeht
`use_openai_for_tier` absichtlich und wählt ihren Client so:

```
AGENT_ROUTER_URL > AGENT_OLLAMA_URL > (sonst) der Chat-Client
```

Ohne gesetzte URL landet sie damit auf dem Hauptmodell. `LLM_OPENAI_FOR_INTENT` bewegt
sie **nicht** — der Hebel ist:

```bash
AGENT_ROUTER_URL=http://gpu-server.local:8081/v1   # Haushalt seit 2026-12 (D1): der Hauptserver
AGENT_ROUTER_MODEL=qwen3.6
```

Bis 2026-12 stand hier `http://ollama:11434` (qwen3:8b), um dem Hauptserver einen Platz zu sparen.
Der Gesprächsprüfstand (`docs/design/agent-optimization-loop.md`, Durchgang D1) zeigte: bei 12 Rollen
schickte qwen3:8b Folgezüge („Sorry, ich meinte im Esszimmer") an die werkzeuglose Rolle
`conversation`, auch mit Rolle und Werkzeugen des Vorzugs vor Augen. qwen3.6 entschied richtig und
schneller (Median Router 0,59 s gegen 1,46 s).

Das Protokoll folgt der URL, wie bei `OLLAMA_VISION_URL` (eine Stelle:
`llm_client.client_for_endpoint`): eine URL mit `/v1` (llama-server) bekommt den
OpenAI-kompatiblen Adapter, jede andere den Ollama-Client. Bis #1635 bekam auch eine
`/v1`-URL einen Ollama-Client, und jede Klassifikation lief in ein 404.

Warum das lohnt: Die Klassifikation ist kurz und deterministisch, braucht kein
35B-Modell, belegt sonst aber einen Slot der Haupt-GPU und verdünnt deren Prefix-Cache
(gemessen 36,7 % Trefferquote bei 9,1:1 prompt-dominierter Last) mit Einmal-Prompts.

### Folgefragen-Chips (Follow-up Chips)

```bash
FOLLOWUP_CHIPS_ENABLED=false
FOLLOWUP_CHIPS_MODEL=            # leer → OLLAMA_INTENT_MODEL (kleines/schnelles Modell)
FOLLOWUP_CHIPS_COUNT=3           # 1-5
FOLLOWUP_CHIPS_TIMEOUT_SECONDS=5.0  # 1-30; Best-Effort-Obergrenze
```

**Defaults:**
- `FOLLOWUP_CHIPS_ENABLED`: `false` (Opt-in/dark)
- `FOLLOWUP_CHIPS_MODEL`: `""` (fällt auf `OLLAMA_INTENT_MODEL` zurück)
- `FOLLOWUP_CHIPS_COUNT`: `3`
- `FOLLOWUP_CHIPS_TIMEOUT_SECONDS`: `5.0`

**Wann aktivieren:** Schlägt nach jeder substanziellen Chat-Antwort 2-4 anklickbare
Folgefragen vor (Tipp füllt das Eingabefeld, kein Auto-Senden). Erzeugt einen
**zusätzlichen kleinen LLM-Aufruf pro Turn** — läuft im Hintergrund nach dem
`done`-Frame, verzögert also Antwort/TTS/Wakeword nicht. Bei gesprochenen
(TTS-)Antworten übersprungen (Chips sind nur visuell). Auf einer ausgelasteten
gemeinsamen GPU die zusätzliche Inferenzlast bedenken.

### Befehlspalette (Command Palette)

```bash
COMMAND_PALETTE_ENABLED=false
```

**Default:** `false` (Opt-in/dark). Rein Frontend-Gate (`/api/config/features`) — das
backendseitige `role_hint`-Handling ist immer aktiv (No-op ohne Hint), daher braucht
das Umschalten **kein** Backend-Redeploy.

### Nachrichten-Branching (Edit-and-Fork)

```bash
CHAT_BRANCHING_ENABLED=false
```

**Default:** `false` (Opt-in/dark; Frontend-Gate via `/api/config/features`). Schaltet
die Edit-/Regenerate-Affordances (Phase 1: letzte Nutzernachricht bearbeiten / letzten
Assistenten-Turn neu generieren → Branch) frei. Das Konversationsbaum-**Schema** und die
aktive-Pfad-CTE laufen **immer** (der einmalige Backfill macht den Flag-aus-Zustand
byte-identisch), nur die Fork-Affordances/Endpunkte sind gegated. Design:
`docs/design/chat-branching.md`.

### Nachrichtensuche (Message Search)

```bash
MESSAGE_SEARCH_ENABLED=false
```

**Default:** `false` (Frontend-Gate via `/api/config/features`). Schaltet das
Suchfeld in der Konversations-Seitenleiste frei. Der Backend-Endpunkt
(`GET /api/chat/messages/search`) und die `messages.search_vector`-Spalte sind
immer vorhanden (harmlos), daher braucht das Umschalten **kein** Backend-Redeploy —
nur die Migration `pc20260617_messages_search_vector` muss angewendet sein. Suche ist
strikt nach Konversations-Eigentümerschaft gefiltert (nicht über `circle_sql`).

### Letztes Gespräch fortsetzen

```bash
CHAT_CONTINUE_LAST_ENABLED=false
CHAT_CONTINUE_LAST_WINDOW_MINUTES=60
```

**Default:** `false` (Frontend-Gate via `/api/config/features`, kein Backend-Redeploy
nötig). Zeigt im leeren Zustand eines neuen Chats den Button „Letztes Gespräch
fortsetzen: <Titel>“, wenn der Nutzer eine andere Konversation hat, deren letzte
Aktivität höchstens `CHAT_CONTINUE_LAST_WINDOW_MINUTES` Minuten zurückliegt (1–10080,
Default 60). Ein Klick wechselt nur in diese Konversation (wie die Seitenleiste);
es wird nichts gesendet und nichts in den neuen Chat kopiert. Datenquelle ist das
bestehende `GET /api/chat/conversations`.

### Projekte (Business-Instanz, Phase 1)

```bash
PROJECTS_ENABLED=false
```

**Default:** `false` (Opt-in/dark; auch via `/api/config/features` ans Frontend gemeldet).
Schaltet das minimale **Projekt**-Modell frei: pro Projekt genau **eine** dedizierte
KnowledgeBase (1:1) plus CRUD (`/api/projects`) und die `/projects`-Seite. Ist das Flag
aus, geben alle `/api/projects`-Routen 404 zurück und der Nav-Eintrag fehlt — die
Household-Instanz ist byte-identisch. Owner-scoped (Auth an → nur eigene Projekte;
Auth aus → Single-User sieht alle). Das Löschen eines Projekts entfernt nur die
Projekt-Zeile, **nicht** die KnowledgeBase oder deren Dokumente. Meetings,
Transkription, Timeline und die Protokoll-Pipeline sind spätere Phasen. Migration
`pc20260713_projects`.

**Wann aktivieren:** Blendet im Chat eine `/`-getriggerte (bzw. per Touch-Button
geöffnete) Aktions-/Navigations-Palette ein. Tool-Aktionen werden ins Eingabefeld
**vorbereitet** (kein Auto-Senden); der Anzeige-Filter folgt den Berechtigungen, die
echte Rechte-Prüfung bleibt serverseitig. Der „Rolle setzen"-Hint ist eine weiche
Routing-Präferenz für den nächsten Turn (keine Rechte-Eskalation).

### Chat-Artefakte (Artifacts — Lane A)

```bash
ARTIFACTS_TYPED_ENABLED=false        # Lane A: typed table/list/keyvalue/chart inline
```

**Default:** `false` (Opt-in/dark). `ARTIFACTS_TYPED_ENABLED` schaltet die
**Lane-A**-Artefakte frei: generierte Tabellen/Listen/Key-Value/Charts werden inline
im Chat-Turn als **typisierte JSON-Daten → echte React-Komponenten** gerendert (kein
Modell-HTML, kein Modell-SVG — React's Escape-Boundary ist die gesamte
Sicherheitsstory; siehe `docs/design/chat-artifacts-sandbox.md`). Gated sind **beide**
Seiten: der Backend-`artifact`-WS-Frame-Emit (nur aus dem Hook-/Sub-Intent-/
Orchestrierungs-Pfad, nie aus Agent-Freitext) **und** der Frontend-Renderer
(`/api/config/features`). Ungültige/zu große Payloads fallen auf einen escapten
Code-Block zurück (fail-closed). Umschalten braucht **kein** Backend-Redeploy.

**Lane B** (free-form HTML/SVG in einer sandboxed iframe) wird nicht gebaut
(Entscheidung 2026-09-20); der frühere Platzhalter `ARTIFACTS_HTML_SANDBOX_ENABLED`
wurde entfernt. Ein späterer Bau braucht ein eigenes Flag und ein eigenes
Security-Review.

**Voraussetzung (Lane A):** Die baseline-CSP in `nginx.conf` ist enforcing (Frontend
≥ v2.15.16) — gute Hygiene für Lane A, Pflicht für ein späteres Lane B.

### Raum-Handoff-Hinweis (Chat-UI Item 8)

```bash
ROOM_HANDOFF_ENABLED=false
```

**Default:** `false` (Opt-in/dark). Schaltet die inline Chat-Anzeige frei, wenn die
**Medienwiedergabe dem Nutzer in einen anderen Raum folgt** (Media-Follow): eine
dezente Meta-Zeile "🔊 Wiedergabe folgt nach {Raum}" im Chat-Thread. Gated sind
**beide** Seiten — der Backend-`media_handoff`-Frame (`media_follow_service`, emittiert
NUR bei erfolgreichem Resume, **raum-scoped** an die Zielraum-Geräte = dieselbe
Privacy-Reichweite wie der bestehende Info-Toast) **und** der Frontend-Renderer
(`MediaHandoffIndicator`, `/api/config/features`). Transient (12 s TTL, max 3, nie in
der Historie). Umschalten braucht **kein** Backend-Redeploy. (Der „conversation
continued in {Raum}"-Fall läuft als Frame-Kind `continued`, gesendet aus beiden
Übergabepfaden: `services/conversation_handoff.py::emit_continued_handoff_frame`.)

---

### Chat-Oberfläche: Starter, Rollen-Badge, Wissen-Arbeitsbereich

```bash
# Starter-Vorschläge auf der leeren Chat-Seite als JSON-Array; leer => die
# Haushalts-Beispiele aus i18n. Laufzeit-Konfiguration über /api/config/features.
CHAT_STARTERS='["Fasse die letzte Besprechung zusammen","Welche Fristen stehen an?"]'

# Rollen-Badge im Chat: zeigt, welche Agent-Rolle geantwortet hat, und lässt eine
# Rolle für den nächsten Zug anheften. Reines Frontend-Gate.
ROLE_SURFACING_ENABLED=false

# Ein /wissen-Arbeitsbereich statt der sechs Korpus-Menüpunkte; die alten Routen leiten um.
WISSEN_WORKSPACE_ENABLED=false
```

**Defaults:** `CHAT_STARTERS`: `[]` · `ROLE_SURFACING_ENABLED`: `false` · `WISSEN_WORKSPACE_ENABLED`: `false`

### Chat-Anhänge

```bash
CHAT_UPLOAD_MAX_CONTEXT_CHARS=50000      # Zeichen eines Anhangs im Chat-Kontext (1000–200000)
CHAT_UPLOAD_AUTO_INDEX=true              # Anhänge in die Wissensbasis indexieren
CHAT_UPLOAD_DEFAULT_KB_NAME="Chat Uploads"   # Name der Wissensbasis für Anhänge; je Hochladendem eine eigene
CHAT_UPLOAD_RETENTION_DAYS=30            # Aufbewahrung, wirkt mit CHAT_UPLOAD_CLEANUP_ENABLED (1–365)
CHAT_UPLOAD_EMAIL_ACCOUNT=primary        # Mail-Konto für den Versand eines Anhangs
```

---

### Proaktive Benachrichtigungen

```bash
# Master-Switch (opt-in)
PROACTIVE_ENABLED=false

# Dedup-Fenster in Sekunden (gleiche Nachricht wird innerhalb dieses Zeitfensters unterdrückt)
PROACTIVE_SUPPRESSION_WINDOW=60

# TTS standardmäßig an bei Webhook-Benachrichtigungen
PROACTIVE_TTS_DEFAULT=true

# Notification-Ablauf in Sekunden (abgelaufene werden automatisch gelöscht)
PROACTIVE_NOTIFICATION_TTL=86400
```

**Defaults:**
- `PROACTIVE_ENABLED`: `false` (Opt-in)
- `PROACTIVE_SUPPRESSION_WINDOW`: `60` (1 Minute)
- `PROACTIVE_TTS_DEFAULT`: `true`
- `PROACTIVE_NOTIFICATION_TTL`: `86400` (24 Stunden)

**Webhook-Token:** Wird NICHT in `.env` gespeichert, sondern in der Datenbank (`SystemSetting`). Token wird über die Admin-API generiert/rotiert: `POST /api/notifications/token`.

**Endpunkte:**
- `POST /api/notifications/webhook` — Webhook-Empfang (Bearer Token Auth)
- `GET /api/notifications` — Liste mit Filtern (room_id, urgency, status, since)
- `PATCH /api/notifications/{id}/acknowledge` — Bestätigen
- `DELETE /api/notifications/{id}` — Verwerfen (Soft Delete)
- `POST /api/notifications/token` — Token generieren/rotieren (Admin)

Mit `AUTH_ENABLED=true` sind Liste, Bestätigen, Verwerfen und Unterdrücken auf den Aufrufer beschränkt: nur an ihn adressierte oder öffentliche Benachrichtigungen; `notifications.manage` sieht alles. Details: `docs/PROACTIVE_NOTIFICATIONS.md` → „Sichtbarkeit“.

**Dokumentation:** Siehe `docs/PROACTIVE_NOTIFICATIONS.md` für Details und HA-Automations-Template.

#### Phase 2: Notification Intelligence

```bash
# Semantische Deduplizierung — erkennt Paraphrasen via pgvector Cosine Similarity
PROACTIVE_SEMANTIC_DEDUP_ENABLED=false
PROACTIVE_SEMANTIC_DEDUP_THRESHOLD=0.85

# Urgency Auto-Klassifizierung — LLM klassifiziert urgency: "auto" → critical/info/low
PROACTIVE_URGENCY_AUTO_ENABLED=false

# LLM Content Enrichment — Natürlich-sprachliche Aufbereitung der Nachricht
PROACTIVE_ENRICHMENT_ENABLED=false
PROACTIVE_ENRICHMENT_MODEL=              # Optional: separates Modell (Default: LLM_OPENAI_MODEL bei OpenAI-kompatibler Chat-Stufe, sonst OLLAMA_MODEL)

# Gate je Meldungsart (BL-0424): die LLM-Schritte (Auto-Dringlichkeit UND
# Anreicherung) laufen NUR für Meldungen, die ein serverseitiger technischer
# Absender verbürgt (`ops_alert.notify_admin` → `llm_eligible=True`; HA-Webhook
# und MCP-Poller nie) UND deren event_type hier steht. Vorgabe = die drei
# technischen Arten; Kommaliste, Groß-/Kleinschreibung egal, leer = keine.
# Persönliche Meldungen — Erinnerungen, Fristen, HA-Ereignisse — bleiben
# wörtlich und erreichen kein Sprachmodell, auch wenn beide Schalter an sind.
# `notify_admin` überlässt bei aktivem Auto-Schalter die Dringlichkeit dem
# Klassifikator; Schalter aus ODER Klassifikator gestört → `critical`.
PROACTIVE_LLM_EVENT_TYPES=ops_health,mcp_health,scheduled_task_health

# Feedback-Learning — "Nicht mehr melden"-Button erstellt Suppression-Regeln
PROACTIVE_FEEDBACK_LEARNING_ENABLED=false
PROACTIVE_FEEDBACK_SIMILARITY_THRESHOLD=0.80
```

**Zusätzliche Endpunkte:**
- `POST /api/notifications/{id}/suppress` — Ähnliche Benachrichtigungen unterdrücken
- `GET /api/notifications/suppressions` — Aktive Suppression-Regeln
- `DELETE /api/notifications/suppressions/{id}` — Suppression aufheben

#### MCP-Konfiguration: instanzlokale Server (Overlay)

```bash
# Verzeichnis mit instanzlokalen MCP-Stanzas (*.yaml, jede mit eigener servers:-Liste),
# geladen NACH MCP_CONFIG_PATH und angehängt.
MCP_CONFIG_OVERLAY_DIR=config/mcp.d
```

Die geteilte `mcp_servers.yaml` wird bei jedem Deploy vollständig aus dem Repo
ersetzt — eine von Hand angehängte Stanza verschwindet damit beim nächsten Mal
still. Server, die nur zu einer Installation gehören, liegen deshalb in einer
eigenen, optionalen ConfigMap `renfield-mcp-config-local`, die `k8s/backend.yaml`
als Verzeichnis nach `/app/config/mcp.d` mountet (fehlt sie, ist das Verzeichnis
leer). Ein Overlay-Eintrag darf keinen bereits definierten Server umdefinieren
(wird mit Fehler übersprungen); eine kaputte Datei blockiert die übrigen nicht.

#### MCP Notification Polling

```bash
# Generic polling of MCP servers for proactive notifications (e.g. calendar reminders)
# Requires: MCP server with get_pending_notifications tool + notifications config in mcp_servers.yaml
NOTIFICATION_POLLER_ENABLED=false
NOTIFICATION_POLLER_STARTUP_DELAY=30     # Delay before first poll (seconds)
```

#### Telefonie: Anruf-Ereignisse per Push (#1650)

Renfield baut **eine** ausgehende WebSocket-Verbindung zum Telephony-Gateway (Asterisk, DMZ) auf und
bekommt eingehende Anrufe und neue Nachrichten auf dem Anrufbeantworter per Push, ohne Polling. Das Gateway liefert nur Rufnummern. **Sichtbarkeit und
Empfänger legt Renfield fest**, nie das Ereignis. Nach einem Reconnect wird nachgeliefert (Epoche +
Sequenznummer in Redis), und eine zugestellte Meldung wird nicht wiederholt (Erledigt-Marke `<typ>:<call_id>` in Redis, erst NACH der Zustellung gesetzt: Bei einem Absturz mittendrin kommt sie im Zweifel doppelt, nie gar nicht). Ein Ereignis, das 3-mal scheitert, wird protokolliert und übersprungen, damit es nicht alle folgenden Anrufe blockiert.
Gateway und Protokoll liegen in einem privaten Repo.

```bash
TELEPHONY_ENABLED=false                  # Master-Switch (dark by default)
TELEPHONY_GATEWAY_URL=                   # wss://<gateway>:8090/v1/events
TELEPHONY_GATEWAY_TOKEN=                 # Token der Instanz (Secret), das Gateway kennt nur den SHA-256-Hash
TELEPHONY_GATEWAY_CA_PEM=                # selbstsigniertes Gateway-Zertifikat (PEM), Pflicht bei wss://
```

**Empfänger sind fest vorgegeben:** Jeder aktive Nutzer der Instanz (Geräte-Konten wie Satelliten/Kiosk ausgenommen) bekommt eine eigene persönliche
Benachrichtigung (`privacy=personal`, `target_user_id`), also in seiner Liste und per Web-Push. Es gibt keine
Ansage im Raum (`tts=false`) und keine öffentliche Ausgabe an gemeinsame Geräte. Die Duplikatprüfung ist für
diese Ereignisse aus (`dedup=False`): Ein zweiter Anruf derselben Nummer ist ein neuer Anruf, und Wiederholungen
verhindert schon die Erledigt-Marke.

**Anrufer-Auflösung** (`docs/design/caller-lookup.md`, braucht `CONTACT_POINTS_ENABLED`):

```bash
CALLER_LOOKUP_ENABLED=false     # Meldung nennt den Anrufer aus den Kontaktdaten des EMPFÄNGERS
CALLER_LOOKUP_TIMEOUT_S=0.5     # je Empfänger; langsamer = nur die Nummer
```

- An: je Empfänger eine Suche in den Kontaktpunkten, die DIESER Person sichtbar sind („Anruf von Beispiel Praxis an
  …“; im Text daneben die Nummer und „Name laut Kontaktdaten/laut Dokument, nicht geprüft“). Kein Treffer: Ort bzw.
  „Mobilfunk“, offline aus `phonenumbers`. Fax zählt nie. Nie vorgelesen, nie an ein LLM.
- Eine Meldung MIT Namen geht als `privacy=confidential` raus (ein gemeinsames Raumdisplay zeigt sie nur, wenn der
  Empfänger allein ist); ohne Namen bleibt es `personal`.
- Jeder Fehler und jede Zeitüberschreitung fällt auf die reine Nummer zurück und löst keine Wiederholung aus.
- Aus: der Text ist Byte für Byte wie vorher.

**Text der Nachricht** (`docs/design/voicemail-transcript.md`, braucht `TELEPHONY_ENABLED` und `VOICE_SERVER_URL`
mit voice-server ≥ 0.3.13):

```bash
VOICEMAIL_TRANSCRIPT_ENABLED=false   # Aufnahme holen, ohne Stimmabdruck verschriften, Text an die Meldung
```

- An: Je Nachricht ein Auftrag in `telephony_voicemails` (Migration `pc20261127_telephony_voicemails`, VOR dem
  Rollout). Eine Schleife im Backend holt die Aufnahme (`GET /v1/recordings/<name>` am Gateway, gleiches Token und
  Zertifikat wie die Ereignisse) und schickt sie mit `embed=false` an den voice-server. Ohne `embedded: false` in
  der Antwort wird der Text verworfen.
- Der Text kommt nur in die bestehenden Meldungen dieses Anrufs (nicht verworfen, nicht abgelaufen), die dabei
  `confidential` werden. 3 Versuche in etwa 10 Minuten; ein Fehlschlag lässt die Meldung wie sie war.
- Aus: kein Auftrag, keine Anfrage, die Meldung ist Byte für Byte wie vorher.

**Fax-Empfang** (#1677, Telefonie Phase 3; braucht `TELEPHONY_ENABLED` und ein Gateway mit `fax_received`):

```bash
TELEPHONY_FAX_ENABLED=false       # Ereignis fax_received: PDF holen, als Dokument ablegen, Besitzer benachrichtigen
TELEPHONY_FAX_OWNER=              # Benutzername oder ID des EINEN Besitzers; leer/unbekannt = Faxe warten (Fehler im Log)
TELEPHONY_FAX_TIER=0              # Stufe des abgelegten Dokuments (0–4)
TELEPHONY_FAX_KB=Fax              # Wissensdatenbank des Besitzers, beim ersten Fax angelegt
TELEPHONY_FAX_TO_PAPERLESS=true   # zusätzlich nach Paperless (außer Band, wie Ordner/E-Mail)
# Registrierungs-Überwachung (#1680): Meldung an den Owner-Admin (ops_alert), wenn eine Nummer der Instanz
# bei der Telekom abgemeldet ist (Gateway-Ereignis line_status, entprellt 2 min) bzw. wieder angemeldet,
# und wenn das Gateway selbst länger nicht erreichbar ist. Aus = line_status ignoriert wie bisher.
TELEPHONY_LINE_ALERTS_ENABLED=false
TELEPHONY_GATEWAY_ALERT_AFTER_SECONDS=300   # 60–86400; so lange ohne Gateway = Meldung
# Renfield ruft an (#1683, Phase 4): internal.phone_call ruft die EIGENE, per Code-Anruf bestätigte Nummer des
# Nutzers an (Kontoeinstellungen) und spricht die Nachricht. Braucht TELEPHONY_ENABLED + AUTH_ENABLED; aus = kein
# Werkzeug, /api/preferences/call-number 404, kein Anruf. Absender und Grenzen setzt zusätzlich das Gateway.
TELEPHONY_OUTBOUND_ENABLED=false
TELEPHONY_CALL_PER_HOUR=5          # 1–30 Anrufe je Nutzer und Stunde (Bestätigungsanrufe eingeschlossen)
TELEPHONY_CALL_MAX_CHARS=400       # 50–1000 Zeichen gesprochene Nachricht
# Anrufliste für den Agenten: internal.list_calls beantwortet „wer hat gestern angerufen?“ mit den ECKDATEN der
# eingehenden Anrufe (Anrufer, angerufene Nummer, Zeit, Dauer, Ausgang, Mailbox-Nachricht ja/nein). Renfield
# fragt das Gateway bei jeder Frage ab (GET /v1/calls, Asterisks Gesprächsdatensätze) und speichert nichts.
# Nie ein Wort des Anrufers. Braucht TELEPHONY_ENABLED + AUTH_ENABLED und ein Gateway, das /v1/calls anbietet
# (dort: cdr.conf und calls.cdr_file). Aus = kein Werkzeug.
TELEPHONY_CALL_LIST_ENABLED=false
# Renfield nimmt an (#1696, Phase 5): das Gateway bietet Anrufe auf seinen Agent-Leitungen live an (agent_offer);
# Renfield nimmt an, indem es je Anruf eine eigene Audio-Verbindung öffnet. Mehrere Anrufe laufen parallel.
# Aus (oder voll, Fehler, Deploy) = der Anrufer landet auf dem Anrufbeantworter. Kein Nutzer, keine Werkzeuge,
# kein Voiceprint (embed=false, geprüft). Design: docs/design/telephony-inbound-agent.md
TELEPHONY_INBOUND_AGENT_ENABLED=false
TELEPHONY_AGENT_MODE=message       # message = Nachricht aufnehmen (Notiz + Mitschrift) | echo = Diagnose (wiederholt, speichert nichts)
TELEPHONY_AGENT_MAX_CALLS=4        # 1–16 gleichzeitige Gespräche dieser Instanz; darüber AB
TELEPHONY_AGENT_MAX_TURNS=8        # 2–20 Anrufer-Beiträge, dann Verabschiedung
TELEPHONY_AGENT_EARLY_STT=false    # Spracherkennung schon in der Pause starten (0,45 s vor dem Zugende); spricht der
                                   # Anrufer weiter, wird das Ergebnis verworfen. Spart ~0,45 s je Zug, kostet GPU bei
                                   # Pausen mitten im Satz (höchstens eine frühe Erkennung je Anruf gleichzeitig).
TELEPHONY_AGENT_STREAM_REPLY=false # Antwort Satz für Satz sprechen, während das Modell noch schreibt ("say" steht
                                   # zuerst im JSON). Bricht das JSON danach, folgt die feste Frage dem Gesagten.
TELEPHONY_AGENT_BARGE_IN=false     # Anrufer darf Renfield ins Wort fallen: die Antwort (oder „noch da?“) bricht ab,
                                   # das Ungespielte verwirft das Gateway, das Gesagte ist der nächste Zug. Nie während
                                   # der Begrüßung (KI-Hinweis) oder des Abschieds. Strenger als ein Zugbeginn (~320 ms
                                   # bei VAD 0,7), damit das Leitungsecho der eigenen Stimme nicht abbricht.
TELEPHONY_AGENT_MAX_SECONDS=180    # 30–220 s (plus ein letzter Zug bleibt unter Asterisks AGENT_MAX_SECONDS = 300)
TELEPHONY_AGENT_RETENTION_DAYS=30  # Notiz + Transkript (Modus message)
TELEPHONY_AGENT_MODEL=             # Modell für den Dialog; leer = OLLAMA_CHAT_MODEL (ohne Thinking, nur JSON)
TELEPHONY_AGENT_ANSWER_LINES=      # E.164, kommagetrennt: Leitungen, auf denen Renfield SOFORT annimmt; dort
                                   # kein „Anruf von …“, die Gesprächsnotiz ersetzt ihn. Echte Nummern gehören
                                   # ins Secret renfield-env-private, nicht in die öffentliche ConfigMap.
TELEPHONY_AGENT_ANSWERS_FOR=       # für wen Renfield annimmt (im Prompt): leer = „einen Haushalt“; eine Firmenleitung
                                   # z. B. „die Firma Beispiel GmbH“ (max. 120 Zeichen)
TELEPHONY_AGENT_GREETING=          # erster Satz an den Anrufer; leer = eingebaute Begrüßung. Muss die KI nennen
                                   # („KI“/„künstliche Intelligenz“, EU AI Act Art. 50) und die Mitschrift ansagen;
                                   # ohne KI-Hinweis gilt die eingebaute Begrüßung (Warnung im Log). Max. 400 Zeichen.
```

- An: Ein empfangenes Fax wird ein Auftrag in `telephony_faxes` (Migration `pc20261127b_telephony_faxes`, VOR dem
  Rollout). Eine Schleife holt das PDF (`GET /v1/faxes/<name>`, gleiches Token und Zertifikat wie die Ereignisse)
  und legt es über `folder_ingest.ingest_document` ab (Dedup, Texterkennung, Besitzer + Stufe, Quelle
  `telephony_fax`, Paperless). Danach bekommt **nur der Besitzer** eine persönliche Meldung „Fax von … (n Seiten)“.
- Ein fehlgeschlagenes Fax meldet Renfield sofort („Fax … fehlgeschlagen“). Scheitert die Ablage endgültig
  (3 Versuche in etwa 10 Minuten), heißt es „… die Ablage ist fehlgeschlagen“ — das PDF liegt 30 Tage am Gateway.
- Der Dateiname enthält keine Rufnummer (`Fax_<Datum>_<Uhrzeit>.pdf`).
- Aus: `fax_received` wird ignoriert wie vorher, kein Auftrag, keine Meldung.

Bei `wss://` ohne `TELEPHONY_GATEWAY_CA_PEM` startet der Client **nicht** (kein ungeprüftes TLS); unverschlüsseltes `ws://` ist nur zu localhost erlaubt. Ein falsches
Token wird mit 401 abgewiesen, der Client versucht es mit Backoff (max. 60 s) erneut.

#### Reminders

```bash
# Timer-Erinnerungen ("in 30 Minuten", "um 18:00")
PROACTIVE_REMINDERS_ENABLED=false
PROACTIVE_REMINDER_CHECK_INTERVAL=15     # Prüfintervall in Sekunden
```

**Reminder-Endpunkte:**
- `POST /api/notifications/reminders` — Erinnerung erstellen
- `GET /api/notifications/reminders` — Offene Erinnerungen (mit `AUTH_ENABLED=true` nur die eigenen; `notifications.manage`: alle)
- `DELETE /api/notifications/reminders/{id}` — Erinnerung stornieren (nur eine eigene, sonst `404`)

#### Obligation-Deadline Notifier (Schicht A)

```bash
# Tägliche, besitzer-adressierte Fristen-Erinnerungen aus document_facts.
# Benötigt zusätzlich PROACTIVE_ENABLED=true (Zustellung läuft über das
# Proactive-Subsystem); sonst liefe der Scan ins Leere und würde Meilensteine
# im Ledger verbrauchen, ohne zuzustellen.
OBLIGATION_NOTIFIER_ENABLED=false
OBLIGATION_NOTIFIER_INTERVAL=86400            # Scan-Intervall in Sekunden (täglich)
OBLIGATION_NOTIFIER_OVERDUE_GRACE_DAYS=30     # wie weit zurück "überfällig" noch feuert
```

Ein Tages-Scan berechnet pro Verpflichtung den einen aktuellen Vorlauf-Meilenstein
(`14d`/`7d`/`3d`/`1d`/`due`/`overdue`) und feuert ihn genau einmal (Ledger
`obligation_acknowledgements`, restart-fest). Rechtliche Fristen werden gemeldet,
aber human-gated (`/brain/review`), nie automatisch erledigt. Die Agenda-Bestätigung
(`POST/DELETE /api/atoms/obligations/{id}/confirm`) nutzt dasselbe Ledger.

```bash
# Wöchentliches Sammel-Digest — das Sicherheitsnetz UNTER dem Notifier. Ein
# besitzer-adressiertes Wochen-Digest ALLER offenen Verpflichtungen OHNE untere
# Datumsgrenze, fängt also spät extrahierte / lange überfällige Fristen ab, die
# das Scan-Fenster des Notifiers verpasst. Benötigt ebenfalls PROACTIVE_ENABLED.
OBLIGATION_DIGEST_ENABLED=false
OBLIGATION_DIGEST_INTERVAL=604800             # wöchentlich (Sekunden)
OBLIGATION_DIGEST_HORIZON_DAYS=30             # kommende Fristen bis N Tage (überfällige immer dabei)
```

Dedup pro `(user, ISO-Woche)` über `obligation_digest_log` (restart-fest); die
Kalenderwoche steht im Titel, damit zwei legitime Wochen-Digests nicht über die
Content-Hash-Dedup kollidieren. Ein never-extracted Fall bleibt ungedeckt (muss
upstream sichtbar bleiben).

```bash
# Obligation → Kalender-Auto-Push (Calendar MCP). Per-User opt-in: nur Nutzer
# mit einer Kalender-Präferenz (GET/PUT /api/atoms/obligations/calendar-pref)
# bekommen ihre offenen Fristen als Kalendereinträge gespiegelt (create/update/
# delete-Reconciler). Benötigt das Calendar MCP (CALENDAR_ENABLED) erreichbar.
# Prod-Enablement-Runbook (Pod-Anbindung des Calendar MCP, Google-OAuth-
# Bootstrap, Rollback, Caveats): docs/OBLIGATION_CALENDAR_SYNC.md
OBLIGATION_CALENDAR_SYNC_ENABLED=false
OBLIGATION_CALENDAR_SYNC_INTERVAL=86400        # täglich (Sekunden)
OBLIGATION_CALENDAR_EVENT_HOUR=9               # Uhrzeit des (terminierten) Events; all-day vom MCP nicht unterstützt
OBLIGATION_CALENDAR_HORIZON_DAYS=90            # Fristen bis N Tage voraus synchronisieren
OBLIGATION_CALENDAR_RETAIN_PAST_DAYS=30        # vergangene Events so lange behalten
OBLIGATION_CALENDAR_MAX_OPS_PER_RUN=100        # Cap der create/update-MCP-Aufrufe je Nutzer je Lauf
```

Reconciler-Ledger `obligation_calendar_events` (fact→event_id, FK ON DELETE SET
NULL für Waisen-Bereinigung); besitzer-adressiert (MCP erzwingt Kalenderzugriff
per user_id); restart-fest + advisory-locked. Bekannt: ohne Idempotenz-Key des
MCP kann ein Crash zwischen erfolgreichem create und Ledger-Commit ein Duplikat
hinterlassen (at-least-once; P2).

#### MCP-Selbsterkennung + proaktive Alarmierung (Phase 1)

```bash
# Selbsterkennung von MCP-Ausfällen: pollt periodisch die MCP-Client-Flotte
# (MCPManager.get_status()) auf degraded/down und nimmt Ausfallmeldungen der
# Ingest-Push-MCPs (filesystem/email-ingest) an POST /api/mcp-health/report
# entgegen. Feuert EINE proaktive Meldung an den Admin/Owner pro neuem/wieder-
# kehrendem Problem (dedupliziert per Ledger, Re-Alert erst nach TTL). Nur
# Erkennen+Melden — keine Heilung (Phase 2). Benötigt PROACTIVE_ENABLED für die
# Zustellung; das Auftauchen in internal.system_health ist gratis (auch dark).
MCP_HEALTH_MONITOR_ENABLED=false
MCP_HEALTH_MONITOR_INTERVAL=120                # Plane-A Poll-Intervall (Sekunden)
MCP_HEALTH_REALERT_SECONDS=21600              # laufendes Problem erst nach 6h erneut melden
```

**Phase 2 — Selbstheilung** (gated auf `MCP_HEALTH_SELF_HEAL_ENABLED`, default an, wenn der Monitor an ist; aus → Phase-1 nur-erkennen):

```bash
# Vor dem Alarm probt der Monitor jeden degraded/down-Server aktiv (probe_server →
# Single-Shot-Reconnect) und alarmiert NUR, wenn die Selbstheilung scheitert.
MCP_HEALTH_SELF_HEAL_ENABLED=true
MCP_HEALTH_SELF_HEAL_MAX_PER_TICK=8           # Cap der Probe/Reconnect-Versuche je Tick
# Harter Hang-Guard je Heilungs-Probe (Sekunden). Der Reconnect hinter der Probe
# (Transport-Connect + init + tools/list) konnte auf einem pathologischen Upstream
# unbegrenzt hängen und damit die GESAMTE Monitor-Schleife einfrieren (beobachtet
# 2026-08-22, #1107). Muss über einem ehrlichen Worst-Case-Reconnect liegen
# (~3x MCP_CONNECT_TIMEOUT). Heartbeat: renfield_mcp_health_ticks_total (Counter,
# steht der still, hängt der Monitor) + renfield_mcp_health_problem_servers (Gauge).
MCP_HEALTH_SELF_HEAL_PROBE_TIMEOUT=45
# Funktionale Gesundheit: rollierendes Fenster der letzten N GESUNDHEITS-
# KORRELIERTEN Ergebnisse je Server — True bei sauberem Ergebnis, False bei TIMEOUT
# (Server antwortet nicht). NICHT gezählt: App-Fehler (Gerät aus / nicht gefunden /
# success:false), Aufrufer-Fehler, Session-Tod (bereits → down) — sonst würde ein
# Schwung legitimer App-Fehler einen gesunden Server fälschlich flaggen. Verbunden +
# Mehrheit der Aufrufe läuft in Timeout → degraded (calls_failing).
MCP_HEALTH_CALL_WINDOW=10                      # Fenstergröße je Server
MCP_HEALTH_CALL_MIN_SAMPLES=4                  # so viele Aufrufe nötig vor Urteil
MCP_HEALTH_CALL_FAIL_RATIO=0.8                # >= dieser Anteil gescheitert → calls_failing

# renfield-mcp-email-ingest: Backend-Recovery-Detektor (down→up → jede Mailbox
# re-reconcilen, geparkte erschöpfte Mail entparken). Spiegelt FILES_HEALTH_POLL_SECONDS.
EMAIL_HEALTH_POLL_SECONDS=30                   # 0 = aus
```

Die Ingest-MCPs melden ihre eigenen Fehler (SMB-Auth, IMAP-Drop, retry-exhausted,
fataler Token) über den vorhandenen `WebhookNotifier`. Diesen auf den Endpoint
zeigen lassen — der Token ist derselbe revozierbare Folder-Ingest-Push-Token,
den die MCPs bereits halten:

```bash
# renfield-mcp-filesystem
FILES_NOTIFY_WEBHOOK_URL=http://backend:8000/api/mcp-health/report
FILES_NOTIFY_WEBHOOK_TOKEN=<RENFIELD_INGEST_TOKEN>   # via secretKeyRef, nie Klartext im Manifest
# renfield-mcp-email-ingest
EMAIL_NOTIFY_WEBHOOK_URL=http://backend:8000/api/mcp-health/report
EMAIL_NOTIFY_WEBHOOK_TOKEN=<RENFIELD_INGEST_TOKEN>
```

Ohne gesetzte Webhook-URL bleibt die MCP-eigene `OPERATOR-NOTIFY` (wie bisher) in
den Container-Logs stecken. Design + Fehlermodus-Katalog + Phasen 2/3:
`docs/design/mcp-self-detection.md`.

#### Funktionssonden je MCP-Server (A1)

Die Lücke, die Phase 2 offen ließ. `MCP_HEALTH_CALL_*` oben zählt **ausschließlich
Timeouts**, weil ein App-Fehler („Gerät aus", „Paket nicht gefunden") nichts über
die Gesundheit des Servers aussagt — eine Korrektheitsentscheidung, die man nicht
umkehren darf. Sie ließ aber zwei blinde Flecken:

- Ein Ziel, das **jeden** Aufruf mit HTTP 500 beantwortet, sieht aus wie eine
  Folge von App-Fehlern. Paperless war so 3 Tage 10 Stunden tot, bei 13 von 13
  Servern grün.
- Ein Server, den **niemand aufruft**, erzeugt gar keine Stichprobe. n8n war aus
  dem Cluster nicht erreichbar und meldete trotzdem „verbunden".

Die Sonde entkommt der Zwickmühle: **wir** wählen einen billigen, lesenden
Aufruf, der gelingen *muss* — deshalb **ist** sein Scheitern ein
Gesundheitssignal. Das Verdikt bleibt vom Timeout-Fenster getrennt und fließt als
`probe_failed` in `_server_health`, womit Kiosk, `internal.system_health` und der
bestehende Alarmweg es ohne weiteres Zutun mittragen.

```bash
MCP_HEALTH_PROBE_ENABLED=true
MCP_HEALTH_PROBE_INTERVAL=600      # Sekunden je Server (Stanza kann überschreiben)
MCP_HEALTH_PROBE_TIMEOUT=15        # je Sondenaufruf
MCP_HEALTH_PROBE_FAIL_THRESHOLD=2  # >1: ein einzelner Aussetzer ist kein Urteil
MCP_HEALTH_PROBE_MAX_PER_TICK=4    # Deckel, falls alle gleichzeitig fällig werden
MCP_HEALTH_PROBE_GUARD_TIMEOUT=60  # Hang-Guard je Sonde (wie bei der Selbstheilung, #1107)
```

**Der Schalter steht auf an — die eigentliche Drosselung ist die YAML.** Ein
Server ohne `health_probe`-Stanza in `mcp_servers.yaml` wird nie gesondet. Eine
Sonde, die selbst Last erzeugt, wäre schlimmer als keine:

```yaml
    health_probe:
      enabled: true          # je Server abschaltbar
      tool: list_correspondents
      args: {}
      interval: 600
      timeout: 15
      expect:
        min_items: 0         # 0 = nur "keine Fehlerantwort"
        path: results        # optional: welches Feld gezählt wird
```

Gesondet werden heute `paperless` (`list_correspondents`), `n8n`
(`n8n_list_workflows`) und `homeassistant` (`GetLiveContext`), jeweils mit
`min_items: 0` — schon die Fehlerantwort ist das Signal, und eine leere Liste ist
bei einem frischen Archiv legitim.

`min_items > 0` zählt im **JSON der Antwort** (nicht in den rohen MCP-Inhaltsteilen
— dort stünde immer 1). Antwortet ein Server Fließtext oder etwas Unzählbares, ist
das Ergebnis **unentschieden**: es wird kein Verdikt geschrieben und eine Warnung
geloggt. Eine Fehlkonfiguration darf keinen kritischen Alarm über einen gesunden
Server auslösen.

Das Werkzeug wird **exakt** aufgelöst. `execute_tool` hat für den Agenten eine
gewollte unscharfe Ersetzung — hier wäre sie Gift: die Sonde riefe stillschweigend
ein anderes Werkzeug auf und meldete entweder Grün, obwohl die gemeinte Prüfung nie
lief, oder dauerhaft Rot wegen Schema-Verletzung. Ein fehlendes Werkzeug ist eine
Fehlkonfiguration, keine Krankheit, und wird als solche gemeldet.

Eine kaputte Stanza (`interval: 10m`) kostet **nur die Sonde**, nicht den Server —
die Zahlwerte fallen einzeln auf ihre Vorgaben zurück.

**`min_items > 0` ist kein Qualitätsmaß.** Für `search` wäre eine Trefferzahl ein
dokumentiertes Falsch-Grün: Wikipedia beantwortet fast jede Anfrage, eine
nicht-leere Trefferliste verdeckt also einen vollständigen Scraper-Ausfall. Dieser
Server behält deshalb seine eigene, ältere Sonde
(`services/search_health.py`, `SEARCH_FUNCTIONAL_PROBE_ENABLED`), die stattdessen
die Zahl der beitragenden allgemeinen Engines zählt. Ihr Verdikt mündete bisher
nur in `internal.system_health` — wurde also nur gesehen, wenn ein Mensch danach
fragte — und ist jetzt über `_BESPOKE_PROBES` in denselben Kanal verdrahtet.

Bewusst **nicht** gesondet, jeweils aus einem Grund: `per_user_auth`-Server (ein
Aufruf mit `user_id=None` wird fail-closed verweigert, die Sonde meldete dauerhaft
Falsches), Federation-Transport, nicht verbundene Server.

Zwei Entscheidungen, die man leicht falsch herum trifft:

1. **Ein Reconnect löscht das Sondenverdikt nicht.** Er beweist, dass der
   Transport steht, und nichts über den Dienst dahinter — Paperless lieferte drei
   Tage lang über viele gesunde Reconnects hinweg HTTP 500.
2. Die Sonde läuft **nach** der Selbstheilung, damit sie den Dienst auf frischem
   Transport beurteilt statt ein bereits geheiltes Transportproblem zu wiederholen.

#### Phase 3 — Server ohne Werkzeuge, Upstream-Drosselung, k8s-Proben

Ein Server, der **keine Werkzeuge** bereitstellt, zeigt sofort `degraded/no_tools`
(Kiosk, `internal.system_health`), der **Alarm** wartet aber eine Schonfrist ab —
Werkzeuge können sich kurz nach dem Verbinden registrieren, und die Refresh-Schleife
liest sie neu ein. Ohne Frist gäbe es bei jedem Start einen Alarm.

```bash
MCP_HEALTH_NO_TOOLS_GRACE_SECONDS=300   # > 2x MCP_REFRESH_INTERVAL; unbekanntes Alter alarmiert
```

Außerdem behoben: Ein Alarm gilt als zugestellt, sobald die Benachrichtigung
**gespeichert** ist (auch wenn der Live-Push danach scheitert) — sonst entstünde bei
jedem 120-s-Tick eine neue. Wurde gar nichts gespeichert, folgt der nächste Versuch
erst nach einem Backoff statt 6 h Schweigen oder einem Versuch je Tick. Die
Re-Alarm-Sperre (6 h) gilt je **Server + Zustand**; wechselt nur der Grund
(`rate_limited` ↔ `calls_failing`), gibt es keinen neuen Alarm — der nächste
fällige nennt den aktuellen Grund. Freigegeben wird erst, wenn der Server wieder
ganz gesund ist. `no_tools` wird nicht mehr „selbstgeheilt".

```bash
MCP_HEALTH_ALERT_RETRY_SECONDS=600   # nicht gespeicherter Alarm: nächster Versuch frühestens nach 10 min
```

**Upstream-Drosselung (HTTP 429) als eigenes Signal** — getrennt vom
Timeout-Fenster und vom Sondenverdikt. Gelesen wird nur aus Ergebnissen, die schon
Fehler sind; eine erfolgreiche Antwort, die von Rate-Limits *spricht*, zählt nie, und
eine nackte „429" (Rechnungsnummer) auch nicht.

```bash
# Dunkel: eigene Batch-Jobs (Paperless-Dedupe gegen ein 60/min-MCP) drosseln sich
# absichtlich selbst — ob das eine Kiosk-Farbe und einen Alarm wert ist, entscheidet
# der Betreiber. Aus → es wird nichts aufgezeichnet (byte-identisch).
MCP_HEALTH_RATE_LIMIT_SIGNAL_ENABLED=false
MCP_HEALTH_RATE_LIMIT_WINDOW_SECONDS=900   # Ereignisse altern heraus → nie dauerhaft rot
MCP_HEALTH_RATE_LIMIT_MIN_EVENTS=5         # so viele Drosselungen im Fenster → rate_limited
# Retry-After je WERKZEUG respektieren: bis zum Ablauf sofort ablehnen statt
# Anfragen zu schicken, die sicher abgewiesen werden. Bewusst KEIN automatisches
# Wiederholen (ein 429 mitten in einem Werkzeug kann Nebenwirkungen folgen). Vorgabe aus.
MCP_RATE_LIMIT_BACKOFF_ENABLED=false
MCP_RATE_LIMIT_MAX_BACKOFF_SECONDS=300     # Deckel für ein Retry-After
```

**Backend-Proben** (`k8s/backend.yaml`): Readiness auf `/health/ready`, Liveness auf
`/health/live` (prozesslokal — eine Liveness mit DB-Abhängigkeit würde bei einem
DB-Ausfall jedes Replikat neu starten).

Readiness spiegelt die **Erreichbarkeit** der DB, nicht die Auslastung des
App-Pools: geprüft wird über eine **eigene kurzlebige Verbindung** (eigene Engine
mit `NullPool`, einmal erzeugt, beim Herunterfahren entsorgt; Connect- und
Statement-Timeout begrenzt). Über den App-Pool hätte ein erschöpfter Pool (Fall
2026-07-01) alle Replikate gleichzeitig aus dem Service genommen, obwohl die DB
gesund war — aus „langsam" wäre „weg" geworden. Kosten: eine kurze DB-Verbindung je
Probe je Replikat (alle 10 s). Redis und der Geräte-Hook sind optional, zeitlich
begrenzt und melden bei Hänger oder Fehler nur „degraded"/„unknown", nie 503. Alle
Prüfungen laufen parallel; der ungünstigste Fall ist die DB-Grenze.

```bash
HEALTH_READY_DB_TIMEOUT_SECONDS=3    # eigene DB-Verbindung: Connect + SELECT 1; < timeoutSeconds der Probe (5)
HEALTH_READY_AUX_TIMEOUT_SECONDS=1   # Redis-Ping + Geräte-Hook; Überschreitung = degraded, kein 503
```

Folge fürs Deployment: ein Rollout bei toter DB bleibt bei `0/1 Ready` stehen,
die alten Pods bedienen weiter. xidra: dieselbe Probe-Änderung gehört in
`x-ren/k8s/backend.yaml`.

#### Alarm bei scheiternden geplanten Aufgaben (A2)

Eine geplante Aufgabe, die bei **jedem** Lauf scheitert, war bis 2026-09 sauber
protokolliert und vollkommen stumm: `last_status` zeigt nur den jüngsten Lauf,
darin lesen sich 50 Fehlläufe in Folge wie einer. Genau das geschah dem
Paperless-Dedupe über anderthalb Tage gegen ein totes Paperless.

```bash
# Nach N Fehlläufen in Folge genau EINE Meldung an den Eigentümer-Admin (nicht
# eine je Lauf), plus eine Erholungsmeldung, sobald die Aufgabe wieder gelingt —
# aber nur, wenn überhaupt alarmiert worden war. Kostet nichts, solange alles
# läuft, deshalb Not-Aus-Schalter statt opt-in: die behobene Fehlfunktion IST
# das Schweigen. Benötigt PROACTIVE_ENABLED für die Zustellung.
SCHEDULED_TASK_FAILURE_ALERT_ENABLED=true
SCHEDULED_TASK_FAILURE_ALERT_THRESHOLD=3       # >1, damit ein einzelner Aussetzer still bleibt
SCHEDULED_TASK_FAILURE_REALERT_SECONDS=21600   # laufende Fehlserie erst nach 6h erneut melden
```

Der Zähler (`scheduled_tasks.consecutive_error_count`, Migration
`pc20260912_taskalert`) läuft **unabhängig vom Schalter** mit und erscheint in
der Admin-Liste als Kennzeichen — abgeschaltet wird nur die Zustellung, nicht die
Sichtbarkeit. `error_alerted_at` liegt bewusst in der Datenbank: das
In-Prozess-Ledger wird von einem Neustart neu scharfgestellt, was bei einem Pod
in `CrashLoopBackOff` einen Alarm pro Start bedeutet hätte.

#### Externe Erreichbarkeitsprüfung — der Wächter (A3)

„Wer merkt, dass Renfield selbst weg ist?" Ein System, das steht, kann sich nicht
selbst melden. Der Wächter prüft deshalb **andere** Endpunkte; die jeweils andere
Instanz prüft diese. Beide Deployments sind vollständig unabhängig (getrennte
Namespaces, getrennte Datenbanken), gegenseitige Beobachtung braucht also keinen
zusätzlichen Dienst.

```bash
# Kommagetrennte "name=url"-Ziele. LEER (Vorgabe) = vollständig wirkungslos.
# IMMER /health/ready prüfen, NIE /health: letzteres ist ein Lastverteiler-Ping,
# der auch mit toter Datenbank "ok" meldet — es hätte durch den 21,5-Stunden-
# Ausfall vom 2026-09-11 hindurch geschwiegen.
WATCHDOG_ENABLED=true
WATCHDOG_TARGETS=xidra=http://renfield-backend.renfield-xidra.svc.cluster.local:8000/health/ready
WATCHDOG_TIMEOUT=10
WATCHDOG_INTERVAL=120                          # Seed-Intervall der eingebauten Aufgabe
```

Als „nicht erreichbar" gilt jede Antwort außerhalb 2xx — **auch eine Umleitung**.
Weiterleitungen werden bewusst nicht verfolgt: eine 302 auf eine Anmeldeseite
würde sonst als grünes 200 zurückkommen, also genau die Art Lüge, die dieser
Wächter beseitigen soll. Ein Ziel muss deshalb eine URL sein, die unmittelbar
2xx liefert.

Der Wächter hat **keine eigene Alarmmechanik**: er läuft als geplante Aufgabe und
wirft bei einem nicht erreichbaren Ziel, womit A2 oben Schwelle, Ledger, TTL und
Erholungsmeldung stellt. Das löst nebenbei die Mehr-Replikat-Frage — die
Vorschusssperre der Engine lässt je Takt genau ein Replikat prüfen.

Zwei Dinge, die der Wächter **nicht** kann, hier ausdrücklich benannt:

1. Fallen **beide** Instanzen gleichzeitig aus — wie am 2026-09-11, als derselbe
   `iscsid`-Neustart beide Datenbanken erschlug — schweigt auch die gegenseitige
   Prüfung. Dagegen hilft nur ein Beobachter außerhalb des Clusters.
2. Fällt während einer **laufenden** Fehlserie ein zweites Ziel aus, gibt es
   keinen zweiten Alarm; der Fehlertext der Aufgabe nennt aber alle gerade
   ausgefallenen Ziele.

Voraussetzung im Betrieb: eine Egress-Regel zwischen den Namespaces (gehört nach
`private_k8s`, nicht in dieses Repository).

#### Externe Scheduling-Templates

Cron-basiertes Scheduling (z.B. Morgenbriefing) wird extern via **n8n-Workflows** oder **Home Assistant-Automationen** gelöst. Diese senden per Webhook an `POST /api/notifications/webhook`.

Siehe `docs/PROACTIVE_SCHEDULING_TEMPLATES.md` für fertige Templates.

---

### Geplante Aufgaben (Scheduled Tasks, #1137)

```bash
# Die Engine läuft immer; jede eingebaute Aufgabe hat ihren eigenen Schalter.
SCHEDULED_TASKS_ENGINE_TICK_SECONDS=10   # Takt und zugleich kleinstes erlaubtes Intervall (1–300)
SCHEDULED_TASKS_RUN_HISTORY_LIMIT=50     # gespeicherte Läufe je Aufgabe (1–1000)
SCHEDULED_TASKS_MAX_CONCURRENT=3         # gleichzeitige Aufgaben je Tick (1–20); bewusst klein,
                                         # jede Aufgabe hält eigene DB-Verbindungen
SCHEDULED_TASKS_ENABLED=false            # Frontend-Flag der Admin-Seite „Geplante Aufgaben"
PLACEHOLDER_ATOM_REAPER_INTERVAL=3600    # Aufräumer für verwaiste __pending__-Atome (>= 60)
```

Design: `docs/design/scheduled-tasks.md`.

---

### Benachrichtigungs-Glocke (#1653)

Eine Glocke mit Badge im Header jeder Seite (nicht auf `/kiosk`). Bei Auth an zählt und listet sie **nur
die an den Betrachter adressierten** Benachrichtigungen, auch für Admins, damit deren Badge nicht die
persönlichen Anrufe aller zählt. Öffentliche Meldungen gehören nicht hinein: Sie sind eine gemeinsame Zeile,
„gelesen“ einer Person würde sie bei allen löschen, und sie erscheinen ohnehin auf allen Geräten. Persönliche Meldungen ohne Raum (Anrufe, AB-Nachrichten, Erinnerungen)
erscheinen sonst in der offenen App nirgends.

```bash
NOTIFICATION_BELL_ENABLED=false
```

- Aus: keine Glocke, `GET /api/notifications/unread-count` und `POST /api/notifications/acknowledge-all`
  antworten 404, es werden keine Ereignisse veröffentlicht.
- Live-Aktualisierung über `/ws/user` (Ereignis `notifications_changed`, ohne Inhalt). Braucht
  `USER_EVENTS_ENABLED=true` (Standard). Nach einem Reconnect und beim Zurückkehren in den Tab lädt die
  Glocke den Zähler neu (Ereignisse werden nicht nachgeliefert).
  Gleiche Ereignisse eines Nutzers fasst der Server innerhalb von
  `USER_EVENTS_COALESCE_WINDOW_SECONDS` (Default `1.0`, 0–30; `<= 0` = aus) zu einem zusammen.
- Ungelesen = Status `pending` oder `delivered`, nicht abgelaufen.

### Kontaktpunkte im Wissensgraphen (#1240)

Telefon-, Mobil- und Faxnummern als **Eigenschaft** einer Person oder Firma, nie als eigener Knoten.
Entwurf: [`design/kg-contact-points.md`](design/kg-contact-points.md). Stufe 1: Pflege von Hand im
Wissen-Drawer, Agent-Tool `internal.find_contact`, Rückwärtssuche.

```bash
CONTACT_POINTS_ENABLED=false
CONTACT_POINTS_DEFAULT_REGION=DE   # Region für Nummern ohne Ländervorwahl ("0170 …")
```

- Aus: die Routen unter `/api/knowledge-graph/…/contact-points` antworten 404, das Tool wird nicht
  angeboten und verweigert, der Drawer zeigt keinen Abschnitt.
- Eine Nummer, die `phonenumbers` nicht als gültig erkennt, wird nicht gespeichert.
- Neue Abhängigkeit `phonenumbers` (offline, keine Netzabfrage).

```bash
CONTACT_POINTS_FROM_DOCUMENTS_ENABLED=false   # Stufe 4: Nummern des Ausstellers aus Dokumenten
```

- Braucht `CONTACT_POINTS_ENABLED`. An: der Schicht-A-Hook liest nach den Fakten die Nummern im Block des
  Ausstellers (deterministisch, kein LLM) und hängt sie an genau eine passende Person/Firma des Eigentümers.
- Aus: der Hook schreibt nichts Neues; schon gespeicherte Dokumentwerte bleiben lesbar.
- Bestand: `bin/backfill_document_contact_points.py --dry-run` (nur Zahlen), dann `--commit`. Der Nachlauf
  braucht nur `CONTACT_POINTS_ENABLED`.

### Beschreibungsvorschläge für geteilte Entitäten (#1753)

Eine Beschreibung oder weitere Typen aus einer privaten Quelle für eine weiter geteilte Entität werden als
Vorschlag aufbewahrt, den nur der Eigentümer der Quelle sieht und freigibt.
Entwurf: [`design/kg-description-proposals.md`](design/kg-description-proposals.md).

```bash
KG_DESCRIPTION_PROPOSALS_ENABLED=false
```

- Aus: `resolve_entity` verwirft die Angabe wie seit #1747, es entsteht keine Zeile, die Routen unter
  `/api/knowledge-graph/description-proposals` antworten 404, der Abschnitt auf `/brain/review` fehlt.
- Braucht die Migration `pc20261214b_kg_desc_proposals` — auch bei ausgeschaltetem Schalter, das Modell ist im Bild.
- Die Aufbewahrungsfristen (offen 90, abgelehnt 365, freigegeben/erledigt 30 Tage) sind Konstanten im Code, keine
  Variablen; die Aufräum-Aufgabe läuft unabhängig vom Schalter.
- Der Schlüssel für die Hashes abgelehnter Texte wird aus `SECRET_KEY` abgeleitet. Nach einer Rotation kann ein
  früher abgelehnter Text einmal erneut vorgeschlagen werden.

### Web Push (#79)

Systemmitteilung bei geschlossenem Browser für die Personen, die eine Benachrichtigung auch in der
App erreicht. Design, Empfängerregel und Rollout: [`design/web-push.md`](design/web-push.md).

```bash
# Schalter (opt-in). Allein bewirkt er nichts: siehe Voraussetzungen.
PUSH_NOTIFICATIONS_ENABLED=false

# VAPID-Schlüsselpaar — ein Paar JE INSTANZ, erzeugt mit `python bin/generate-vapid-keys.py`.
# base64url ohne Auffüllung: privater Schlüssel = roher 32-Byte-Skalar (P-256),
# öffentlicher = unkomprimierter 65-Byte-Punkt.
PUSH_VAPID_PRIVATE_KEY=          # GEHEIMNIS — Secret, nie ConfigMap, nie git
PUSH_VAPID_PUBLIC_KEY=
# Kontaktadresse für den Zustelldienst (VAPID-Claim `sub`; „mailto:“ wird ergänzt).
PUSH_VAPID_CLAIMS_EMAIL=

# Zugelassene Zustelldienste: exakter Hostname oder führender Punkt für eine Endung.
# Nur DNS-Namen: eine IP-Adresse, ein Port oder ein einteiliger Name wird auch dann
# abgelehnt, wenn er hier steht (Begründung: design/web-push.md §5).
PUSH_ALLOWED_ENDPOINT_HOSTS=fcm.googleapis.com,updates.push.services.mozilla.com,.push.apple.com,.notify.windows.com
# Zeitlimit je Zustellversuch in Sekunden (0 < x <= 60).
PUSH_SEND_TIMEOUT_SECONDS=10
```

**Defaults:** alles aus bzw. leer; `PUSH_ALLOWED_ENDPOINT_HOSTS` und `PUSH_SEND_TIMEOUT_SECONDS` wie oben.

**Voraussetzungen** (eine Funktion, `services/push_preconditions.push_blocker`, die Routen, Versand und
`/api/config/features` gemeinsam fragen): `PUSH_NOTIFICATIONS_ENABLED=true` **und** `AUTH_ENABLED=true`
**und** ein zusammengehöriges Schlüsselpaar **und** eine Kontaktadresse. Fehlt eine davon, bleibt die
Funktion aus — `/api/push/*` antwortet 404, es wird nichts versendet, die Oberfläche zeigt keine
Karte — und der Start schreibt genau eine WARNING mit dem Grund (`vapid_key_missing`,
`vapid_key_malformed`, `vapid_key_mismatch`, `vapid_claims_email_missing`, `auth_off`).

- **Die Schlüssel werden nie vom Backend erzeugt oder gespeichert.** Sie kommen ausschließlich aus der
  Umgebung; in Kubernetes aus dem Secret `renfield-env-private`, der Schalter aus der ConfigMap.
- **Ein neues Schlüsselpaar entwertet alle Abonnements** — jedes Gerät muss neu eingeschaltet werden.
- **Die Allowlist ist ein SSRF-Riegel:** die Endpunkt-URL liefert der Browser, das Backend ruft sie auf.
  Nur erweitern, wenn ein Browser einen weiteren Zustelldienst nutzt.
- **Ausgehender Verkehr:** Backend und Worker brauchen HTTPS zu den Zustelldiensten.
- **Reihenfolge beim Ausrollen:** Migration `pc20261111_push_subs` vor dem Rollout
  (`bin/deploy-production.sh … --migrate`), dann Secret, dann Schalter, dann alle vier
  Backend-Bild-Deployments neu starten. Beide Instanzen einzeln.

**Endpunkte** (nur bei aktiver Funktion; Recht `notifications.view`; der Besitzer ist immer das
angemeldete Konto): `GET /api/push/vapid-key`, `GET /api/push/subscriptions`,
`POST /api/push/subscribe`, `DELETE /api/push/subscribe`.

---

### Presence Detection

```bash
# Raum-Präsenzerkennung aus mehreren Quellen:
# 1. BLE-Scanning: Satelliten scannen nach bekannten BLE-Geräten (Telefone, Uhren) und melden RSSI-Werte
# 2. Voice Presence: Sprechererkennung auf Satelliten aktualisiert den Raum sofort (ohne Hysterese)
# 3. Web Auth Presence: Authentifizierte Web-Nutzer mit Raum-Kontext aktualisieren den Raum sofort
PRESENCE_ENABLED=false
PRESENCE_STALE_TIMEOUT=120               # Sekunden bis Benutzer als abwesend markiert
PRESENCE_HYSTERESIS_SCANS=2              # Aufeinanderfolgende Scans vor Raumwechsel (Legacy-Fallback, nur wenn der RSSI-Filter aus ist)
PRESENCE_RSSI_THRESHOLD=-80              # dBm, schwächere Signale werden für Raumzuweisung ignoriert
# Asymmetrischer RSSI-Filter + Margin-Hysterese (#10, ESPresense/Bermuda-Ansatz)
PRESENCE_RSSI_FILTER_ENABLED=true       # false → Legacy raw-mean + N-Scan-Verhalten
PRESENCE_RSSI_FILTER_ALPHA_UP=0.5       # EWMA-Gewicht wenn ein Raum STÄRKER wird (schnell — snappy beim Betreten)
PRESENCE_RSSI_FILTER_ALPHA_DOWN=0.1     # EWMA-Gewicht wenn SCHWÄCHER (langsam — dämpft Abgänge + Streu-Werte)
PRESENCE_FILTER_FRESH_SECONDS=35.0      # ein Raum, der so lange nicht gehört wurde, verfällt Richtung Boden
PRESENCE_SWITCH_ENTER_MARGIN_DB=8.0     # dB, um die der GEFILTERTE Wert des Herausforderers den aktuellen Raum schlagen muss (ersetzt den Scan-Count)
PRESENCE_VOICE_HOLD_SECONDS=60.0        # Sekunden, in denen eine Sprach-/Auth-Sichtung den Raum gegen BLE-Messwerte hält (0 = aus: der nächste BLE-Scan darf sofort umbuchen)
PRESENCE_VOICE_RELEASE_MARGIN_DB=10.0   # dB über PRESENCE_RSSI_THRESHOLD, die der GEFILTERTE Wert eines Raums braucht, um jemanden aus einem Sprach-/Auth-Raum zu holen, in dem das Telefon nie gehört wurde (0 = aus). Nur im RSSI-Filter-Pfad
PRESENCE_HOUSEHOLD_ROLES="Admin,Familie" # Rollen die als Haushaltsmitglieder gelten (für Privacy-TTS)
PRESENCE_ANALYTICS_TIMEZONE="Europe/Berlin" # Lokale Zeitzone für Heatmap-/Prognose-Stunden+Tage (Events werden UTC gespeichert); ungültiger Wert => UTC
PRESENCE_ANALYTICS_RETENTION_DAYS=90       # Tage, die Präsenz-Ereignisse für die Auswertung bleiben

# Raumentscheidung v2, Stufe 1 = NUR Schattenbetrieb (docs/design/ble-presence-improvement.md → "Placement v2").
# Eine zweite Entscheidung mit Ablehnungsoption ("zu Hause, Raum unbekannt") läuft NEBEN der bisherigen auf
# denselben Meldungen und wird nur protokolliert: kein Präsenzzustand, kein Ereignis, kein Kiosk, kein
# Privatsphäre-Tor liest sie. Aus = das neue Modul wird weder geladen noch ausgeführt.
PRESENCE_PLACEMENT_V2_SHADOW_ENABLED=false
# Seit Stufe 2 Teil B (#1551) sind die beiden folgenden JSON-Einstellungen nur noch STARTWERT: Quelle sind die
# Tabellen presence_receivers / presence_zones (gepflegt unter /admin/presence → Kalibrierung). Sind BEIDE
# Tabellen leer, werden die Werte beim Start einmal übernommen (alles oder nichts); danach werden sie
# ignoriert, und ein Start, der sie noch gesetzt findet, meldet das mit einer WARNING.
# Kennwerte JE EMPFÄNGER als JSON, Schlüssel = Satelliten-ID. LEER als Vorgabe, und zwar absichtlich: es sind
# Messwerte eines Empfängers in einem Raum, es gibt keinen Wert, der für einen anderen gilt. Ein nicht
# aufgeführter Empfänger hält eine Person "zu Hause", kann sie aber NIE einem Raum zuordnen.
#   offset_db    wird auf den geglätteten Messwert ADDIERT, bevor Empfänger miteinander verglichen werden
#   in_room_dbm  schwächster geglätteter ROH-Messwert dieses Empfängers, der noch "in seinem Raum" heißt
#                (auf der eigenen Skala des Empfängers; der Versatz verschiebt diese Grenze nicht)
#   cutoff_dbm   Pegel, unter dem der Satellit nichts meldet (sein eigenes rssi_threshold); muss unter in_room_dbm liegen
#   (in_room_dbm und cutoff_dbm liegen zwischen -127 und +20 dBm, dem Bereich, den ein Empfänger melden kann)
# Alle drei Felder sind Pflicht, unbekannte Felder werden abgelehnt.
PRESENCE_PLACEMENT_V2_RECEIVERS=''       # z.B. '{"sat-a": {"offset_db": 0, "in_room_dbm": -60, "cutoff_dbm": -80}}'
# Offene Raumgruppen als JSON: Zonenname → Raum-IDs (mindestens zwei, jeder Raum in höchstens einer Zone).
# Eine Zone wird als EINE Einheit entschieden; der nähere Raum ist nur ein Hinweis.
PRESENCE_PLACEMENT_V2_ZONES=''           # z.B. '{"zone-a": [1, 5]}'
# Kennzahlen der Entscheidung selbst — Festlegungen, keine Messwerte.
PRESENCE_PLACEMENT_V2_TIME_CONSTANT_SECONDS=6.0  # Gewicht eines Messwerts fällt nach dieser Zeit auf 1/e (Glättung je Empfänger, zeitbasiert)
PRESENCE_PLACEMENT_V2_FRESH_SECONDS=20.0         # ein Empfänger "hört" das Gerät nur mit einem Messwert, der höchstens so alt ist
PRESENCE_PLACEMENT_V2_MARGIN_DB=10.0             # dB Vorsprung der Zone vor jedem Empfänger außerhalb
PRESENCE_PLACEMENT_V2_HYSTERESIS_DB=3.0          # um so viele dB werden Grenze und Vorsprung für die bisherige Zone gelockert (<= MARGIN_DB)
# Die Frist "abwesend" ist PRESENCE_STALE_TIMEOUT, das Lebenszeichen-Fenster eines Empfängers
# DEVICE_HEARTBEAT_TIMEOUT — keine zweite Kopie.
# Was den Schattenbetrieb mit EINER ERROR-Zeile abschaltet, während das Backend trotzdem startet: ein
# unbrauchbarer Inhalt der beiden JSON-Zeichenketten (kaputtes JSON, fehlendes oder unbekanntes Feld, keine
# endliche Zahl, in_room_dbm <= cutoff_dbm, Raum in zwei Zonen) und eine verletzte Regel ZWISCHEN den Zahlen
# (HYSTERESIS_DB > MARGIN_DB, FRESH_SECONDS > PRESENCE_STALE_TIMEOUT, ein Wert <= 0, nan/inf).
# Was das NICHT abdeckt: die vier Zahlen sind gewöhnliche Fließkomma-Einstellungen. Ein Wert, der keine Zahl
# ist (z.B. "zehn"), hält das Backend beim Start an — wie bei jeder anderen Zahl-Einstellung auch.
# Stufe 2: v2 BESTIMMT den Präsenzzustand, die bisherige Entscheidung läuft nicht mehr (Design-Dokument →
# "Stage 2"). Nutzt die Empfänger-/Zonen-Einstellungen oben; sind sie unbrauchbar, entscheidet weiter die
# bisherige Logik (eine ERROR-Zeile). Mehrere Geräte einer Person: die Quelle, die ZULETZT die Zone gewechselt
# hat, gewinnt (eine Sprach-Sichtung zählt als Quelle mit ihrem Zeitpunkt). Uneinige Quellen und "zu Hause,
# keinem Raum zugeordnet" gelten als unsicher (Privatsphäre-Tore: mögliche Zuhörerin); der letzte Raum bleibt
# für die Anzeige gebucht. Aus = bisheriger Pfad unverändert, das Modul wird nicht geladen. Erst einschalten,
# wenn renfield_presence_voice_check_total zeigt, dass v2 mindestens so oft trifft wie die bisherige Logik.
PRESENCE_PLACEMENT_V2_STATE_ENABLED=false

# Presence Webhooks (Automation-Hooks)
PRESENCE_WEBHOOK_URL=""                  # URL für Presence-Events (leer = deaktiviert). Unterstützt n8n Webhook-Trigger
PRESENCE_WEBHOOK_SECRET=""               # Shared Secret als X-Webhook-Secret Header für Webhook-Authentifizierung

# Nachricht ausrichten (internal.announce_in_room): Kamera-Belegungs-Check
# Bei einer persönlichen Nachricht wird nach dem BLE-Gate (falls eine Kamera im
# Raum ist) ein Snapshot gemacht und per Vision-Modell die Personenzahl gezählt,
# um einen NICHT per BLE getrackten Anwesenden zu erkennen. Siehe docs/MESSAGE_RELAY.md.
ANNOUNCE_CAMERA_OCCUPANCY_CHECK=true     # Kamera-Check nutzen, wenn eine Kamera im Raum ist
ANNOUNCE_CAMERA_CHECK_FAIL_CLOSED=false  # Bei Snapshot-/Vision-Fehler: true=blockieren, false=auf BLE-Gate zurückfallen
ANNOUNCE_SNAPSHOT_TIMEOUT=8.0            # Sekunden Timeout für Satelliten-Snapshot + Vision (jeweils)
```

**Satellite-Konfiguration** (in `satellite.yaml`):
```yaml
ble:
  enabled: true
  scan_interval: 30          # Sekunden zwischen Scans
  scan_duration: 5           # Sekunden pro Scan
  rssi_threshold: -80        # Schwächere Signale ignorieren
  classic_rssi: true         # Echtes Classic-BT-RSSI lesen (hcitool cc/rssi via sudo); false => synthetisch -50
  classic_rssi_interval: 300 # Sekunden zwischen echten RSSI-Reads pro Gerät (begrenzt Verbindungs-Churn)
```

> **Classic-BT-RSSI:** Classic-BT-Präsenz beruht auf `hcitool name` (binär an/aus) und lieferte
> früher ein konstantes synthetisches `-50` von jedem Satelliten — bei zwei Satelliten gab das ein
> Unentschieden und der Raum „flatterte". Mit `classic_rssi: true` liest der Satellit per kurzlebiger
> ACL-Verbindung (`hcitool cc/rssi/dc` über passwortloses `sudo`) ein echtes RSSI, gedrosselt auf
> einmal pro `classic_rssi_interval` (häufiges Verbinden lässt das Telefon sonst aufhören, auf
> `name` zu antworten → Präsenz fällt auf „abwesend"). Schlägt der Read fehl, greift der synthetische
> Fallback — Präsenz geht nie verloren.

**Endpunkte:**
- `GET /api/presence/rooms` — Alle Räume mit Anwesenden
- `GET /api/presence/room/{id}` — Anwesende in einem Raum
- `GET /api/presence/user/{id}` — Standort + allein?
- `GET /api/presence/devices` — Registrierte BLE-Geräte (Admin)
- `POST /api/presence/devices` — BLE-Gerät registrieren (Admin)
- `DELETE /api/presence/devices/{id}` — BLE-Gerät entfernen (Admin)

---

### Satellite-Enrollment (Security Review H1)

Per-Satellite-Identität: ein Satellit weist sich mit einem eigenen PSK
(256-bit, server-seitig nur als bcrypt-Hash gespeichert) im register-Frame aus,
statt eine `satellite_id` nur zu *behaupten*. Schließt die Wurzel von H1
(IRK-Disclosure + Raum-Hijack durch ein beliebiges LAN-Gerät).

```bash
# Effektiv-Modus-Zustandsmaschine (siehe docs/private/security/satellite-trust-design.md):
#   aus (Default)            → Legacy, keine PSK-Prüfung, register-Pfad byte-identisch
#   an + nicht erzwingend    → PERMISSIVE/Soak: vorgelegter PSK wird geprüft
#                              (falsch/unbekannt/widerrufen → abgelehnt), kein PSK →
#                              erlaubt aber als unenrolled geloggt; IRKs nur an verifizierte Sats
#   ENFORCING (Auto-Flip)    → kein gültiger PSK → abgelehnt
SATELLITE_ENROLLMENT_ENABLED=false
# Auto-Flip PERMISSIVE→ENFORCING, sobald JEDE eingeschriebene Zeile sich mindestens
# einmal authentifiziert hat (nicht nur die aktuell verbundenen) — dann persistent
# verriegelt. Default aus, bis die Flotte vollständig eingeschrieben ist.
SATELLITE_ENROLLMENT_AUTOFLIP_ENABLED=false
# PSK als HANDSHAKE-Zugangsberechtigung (auth-on-Instanzen; Entwurf
# docs/design/household-auth-on-cutover.md §6.1 Nr. 1, D-4c). Der Satellit
# sendet `Authorization: Bearer sat.<satellite_id>.<secret>` (selbstidentifizierend
# → genau EINE Zeile wird geprüft, kein N×bcrypt je Reconnect). Unabhängig vom
# Enrollment-Gate oben: prüft immer, fällt nie auf ein Nutzer-JWT zurück, bindet
# die Verbindung nur an die satellite_id (der register-Frame muss dieselbe nennen).
# Sperre je (satellite_id, Adresse) VOR dem bcrypt-Vergleich — NUR wenn
# TRUSTED_PROXIES die Adresse fälschungssicher macht; ohne TRUSTED_PROXIES keine
# Sperre (eine Sperre allein auf die satellite_id wäre ein 5-Versuche-DoS aus dem
# LAN gegen einen erratbaren Raum-Slug). Schutz der CPU: Verbindungs-Limiter vor
# der Prüfung, bcrypt außerhalb der Event-Loop. Entsperren (Admin):
# POST /api/satellite-enrollment/{satellite_id}/unlock. Ein per PSK
# authentifizierter Handshake erfüllt das register-Enrollment-Tor, wenn der
# register-Frame KEIN Token trägt (ein Geheimnis, einmal provisioniert); ein
# mitgeschicktes Token wird weiterhin geprüft.
# NUR /ws/satellite akzeptiert das Token — Chat-, Geräte-, Kiosk-, KG-Live- und
# Wakeword-WS lehnen ein `sat.`-Token ab (kein Nutzer, kein Gerät).
# Ein `sat.`-Token in der URL wird abgelehnt (nur Header). Mit AUTH_ENABLED=false
# wird der Header gar nicht gelesen (byte-identisch). Satelliten-Seite: die
# Ansible-Vorlage setzt `server.auth_token: sat.<id>.<enrollment_token>` aus dem
# host_var, sobald `server_auth_enabled` — der register-Frame trägt weiterhin die
# rohe PSK. Pod-Satellit: RENFIELD_AUTH_ENABLED + RENFIELD_AUTH_TOKEN (Secret mit
# dem zusammengesetzten Wert). ACHTUNG Reihenfolge: Token auf JEDEM Satelliten
# und ein geprüfter Verbindungsaufbau VOR AUTH_ENABLED=true — `auth_enabled`
# ohne Token läuft in 401 → 4001 → Neustart-Schleife.
SATELLITE_PSK_HANDSHAKE_ENABLED=false
# Rechte eines Satelliten-Zuges OHNE erkannten Sprecher (auth-on; Entwurf
# docs/design/household-auth-on-cutover.md §6.1 Nr. 2, D-4a). Heute trägt ein
# solcher Zug `user_permissions=None` — jedes MCP- und internal.*-Tor liest das
# als „kein Rechtemodell in Kraft" (bewusstes #690-Fail-Open, damit gesprochene
# Befehle funktionieren). Unter auth-on hätte damit jede unerkannte Stimme JEDES
# Werkzeug. Diese Kommaliste ersetzt das None durch eine konkrete Menge:
# genannt wird, ist erreichbar; JEDER nicht genannte MCP-Server fällt weg (auch
# lesende wie Dokumente oder Kalender) — die Liste ist eine Positivliste.
# LEER (Vorgabe) = unverändert None; die Ersetzung greift NUR mit
# AUTH_ENABLED=true — auth-off ist so oder so byte-identisch. Eine Liste, die nur
# aus Trennzeichen besteht, gilt als leer (eine Aussperrung des Hauses braucht
# eine ausdrückliche Entscheidung, kein verirrtes Komma).
# Empfehlung (D-4a): HA-MCP bietet ausschließlich Assist-Intents (Licht, Rollos,
# Medien, Lautstärke, Timer; KEIN Service-Aufruf), daher genügt der
# Konventions-Grant je Server. `ha.control` hält Ansagen/Durchsagen offen.
#   Wert beim Cutover (entschieden D-4a/D-4a-2, 2026-09-21):
#   mcp.homeassistant,mcp.dlna,mcp.radio,mcp.jellyfin,mcp.weather,mcp.search,mcp.news,rooms.read,ha.control
#   Bewusst NICHT darin: mcp.paperless / mcp.files / mcp.email / mcp.calendar
#   (Haushaltsinhalte), mcp.scanner / mcp.n8n (Schreibwege), mcp.samsung (TV).
#   D-4a-2 hat Scanner, Kalender-LESEN und TV ausdrücklich verneint — auch der
#   enge Grant mcp.calendar.read gehört NICHT hinein. Jeder dieser Dienste ist
#   damit nur für erkannte Stimmen erreichbar.
#   ACHTUNG: ein nicht genannter, aktiver Server wird abgelehnt — die Liste ist
#   eine Positivliste über ALLE MCP-Server, nicht nur über Schreibwerkzeuge.
#   Granularität: `mcp.<server>` deckt ALLE Werkzeuge dieses Servers ab, auch
#   schreibende. Wo der Server eine `tool_permissions`-Karte hat (paperless:
#   read/write, calendar: read/manage), gäbe der engere Grant nur das Lesen —
#   also `mcp.paperless.read` statt `mcp.paperless`, falls je eines dieser
#   Haushaltsinhalte-Server geöffnet wird.
SATELLITE_ANONYMOUS_PERMISSIONS=""
# Nutzername des GERÄTEKONTOS, als das ein Satelliten-Zug OHNE erkannten
# Sprecher läuft (auth-on; §6.1 Nr. 3, D-4b). Damit hat der Zug eine Identität:
# Er liest so weit, wie die Kreis-Mitgliedschaften dieses Kontos reichen (der
# Entwurf gibt ihm Stufe 2 nur beim Admin) und handelt im Rahmen seiner Rolle.
# WER VON BEIDEN GILT: Ist ein Gerätekonto gesetzt, ist SEINE ROLLE der
# Rechtesatz — SATELLITE_ANONYMOUS_PERMISSIONS oben wird dann NICHT mehr
# gelesen. Die Liste ist der Weg OHNE Gerätekonto. Nie beides zur Hälfte.
# Was ein Gerät nie darf, ist die Spuren einer Person sammeln: Das Kennzeichen
# `users.is_device_account` sperrt Gedächtnis-Extraktion und Präsenzbuchung,
# und ein erkannter Sprecher ersetzt das Gerätekonto im Zug.
# LEER (Vorgabe) = kein Gerätekonto, heutiges Verhalten. Greift nur mit
# AUTH_ENABLED=true. Der genannte Nutzer MUSS das Kennzeichen tragen — das Konto
# einer Person wird nie von einem Gerät geliehen. JEDER nicht auflösbare Fall
# (Name unbekannt, Nutzer ohne Kennzeichen, DB-Aussetzer) VERWEIGERT den Zug
# hörbar, statt still auf die Liste oben zurückzufallen; das Backend warnt
# dabei einmalig. Ein falsch geschriebener Kontoname legt den unerkannten
# Sprachbetrieb also still — gewollt: eine laute Absage ist besser als eine
# stille Verbreiterung der Rechte.
# Das Kennzeichen setzt der Admin bei der Kontoanlage
# (`POST /api/users` mit `is_device_account: true`) oder später
# (`PUT /api/users/{id}`); es steht auch in der Antwort jedes Nutzer-Endpunkts.
SATELLITE_DEVICE_ACCOUNT=""

# Stop-gap aus der chirurgischen H1-Mitigation (greift nur wenn ENROLLMENT aus):
# Komma-Liste der satellite_ids, die per-Person-IRKs empfangen dürfen. Leer =
# ungated (Legacy) mit lauter Einmal-Warnung pro Satellit.
SATELLITE_IRK_ALLOWLIST=""

# Wache für taube Satelliten (#1211). Ein Satellit, dessen Mikrofon keine
# Frames liefert, verbindet sich trotzdem, sendet Heartbeats und meldet 0
# Fehler — er sieht überall gesund aus (Wohnzimmer, 2026-11: zwei Tage taub).
# Sein Zähler frischer Audioblöcke (`capture_fresh_chunks`, ab Satellit 1.4.20;
# wiederholte Puffer zählen nicht) friert dann ein, bei älteren Satelliten der
# Pegel (`audio_rms`/`audio_db`). Bleibt das Signal bei einem verbundenen
# Satelliten SATELLITE_DEAF_AFTER_SECONDS lang unverändert,
# meldet die stündliche Flottenwache ihn (nur bei Änderung der Menge, Rückkehr
# eingeschlossen) und die Admin-Seite zeigt „Mikrofon stumm“. Aus = es wird
# nichts verfolgt, die Registratur-Einträge tragen keinen neuen Schlüssel,
# `capture_stalled_seconds` in `/api/satellites` ist `null`.
SATELLITE_DEAF_WATCH_ENABLED=false
SATELLITE_DEAF_AFTER_SECONDS=600
```

**Satellite-Seite** (`satellite.yaml` → `server.enrollment_token`, oder Env
`RENFIELD_ENROLLMENT_TOKEN`; bare-metal: gitignored host_var
`satellite_enrollment_token`; k8s: per-Pod-Secret). PSK ausstellen mit
`bin/enroll_satellite.py <satellite_id>` oder über die Admin-UI
(`/api/satellite-enrollment/enroll`, ADMIN-gated; Token wird genau **einmal**
angezeigt). Rollout gestaffelt: dark → Flotte einschreiben → `…_ENABLED=true`
(PERMISSIVE) → alle Sats authentifiziert (`GET /api/satellite-enrollment/status`)
→ `…_AUTOFLIP_ENABLED=true` → ENFORCING verriegelt. Break-glass: `…_ENABLED=false`.

**Endpunkte (alle ADMIN-gated):**
- `GET /api/satellite-enrollment` — eingeschriebene Satelliten + Status (nie das Token)
- `GET /api/satellite-enrollment/status` — Flotten-Readiness für den Rollout-Gate
- `POST /api/satellite-enrollment/enroll` — PSK ausstellen/rotieren (Token einmalig)
- `DELETE /api/satellite-enrollment/{satellite_id}` — Enrollment widerrufen

---

### Satellite-Audio-Transport + Voice-Identity P0 (C1, `docs/design/voice-identity-wakeword-verification.md`)

```bash
# C1 binärer Opus-Transport (dark). Aus (Default): ein Satellit, der beim
# register audio_codec=opus anbietet, bekommt "pcm" zurück und bleibt auf dem
# Legacy-base64-PCM-JSON-Pfad — Flottenverhalten byte-identisch. An: der Satellit
# streamt binäre WS-Frames; das Backend puffert die rohen Opus-Pakete und leitet
# sie an den Voice-Server (/api/voice/stt-opus) weiter, der sie dort dekodiert
# (Opus-Decode liegt seit C2 Phase 1 auf der Media-Schicht, nicht mehr im Backend;
# opuslib/libopus0 sind aus dem Backend-Image entfernt). STT/Speaker-Pfade
# unverändert. Setzt voice_server_url voraus. Satellit-Seite: satellite.yaml
# audio.codec: "opus" PLUS opuslib + libopus0 auf dem Satelliten (Encode-Seite):
# bare-metal über die dedizierte opuslib-Task in provision.yml ([python, app],
# damit auch ein Code-only `--tags app`-Deploy sie mitnimmt) + libopus0 in
# satellite_system_packages ([system]), k8s-Pod-Sat (Esszimmer) über das
# Satelliten-Image (Dockerfile). Fehlt opuslib/libopus0, fällt der Satellit
# graceful auf pcm zurück. Flotte auf Opus (2026-07-09): Hobbyraum,
# Arbeitszimmer, Wohnzimmer, Badezimmer (bare-metal) + Esszimmer (Pod).
#
# DEPLOY-INVARIANTE: Vor dem Aktivieren MUSS das Voice-Server-Image opuslib +
# libopus0 enthalten (seit C2 Phase 1 im voice-server Dockerfile/requirements).
# Fehlt es (Image-Skew), antwortet /api/voice/stt-opus mit 503 statt still leerem
# Transkript, und der Voice-Server loggt beim Start eine Warnung. Also: erst
# Voice-Server neu bauen/ausrollen, dann SATELLITE_OPUS_ENABLED=true.
SATELLITE_OPUS_ENABLED=false

# Voice-Server-Auth. Default true = das Backend signiert für jeden Voice-Server-
# Call (STT/TTS/Meeting) ein Service-JWT mit dem eigenen SECRET_KEY, das der
# Voice-Server im local-Modus validiert. Auf false setzen, wenn diese Instanz den
# Voice-Server EINER ANDEREN Instanz mitbenutzt (z.B. renfield-xidra → Household-
# Voice-Server): der eigene SECRET_KEY unterscheidet sich, ein selbst signiertes
# Token würde an der Signaturprüfung scheitern (401) — auch bei auth_required=false
# (das überspringt Auth nur bei FEHLENDEM Token). false → Backend sendet KEIN
# Token → auth_required=false-Voice-Server behandelt den Call als anonym. Interim
# bis zum Voice-Server-Topologie-Redesign (echte Multi-Tenant-Auth).
VOICE_SERVER_AUTH_ENABLED=true

# Registry-Client-ID, die der BROWSER beim /ws/voice-Handshake als ?client= an den
# geteilten Registry-Voice-Server schickt (Browser-Sprache auf auth-on-Instanzen).
# NICHT dasselbe wie VOICE_CLIENT_ID (Backend→Voice-Server-Header; im Household die
# anonyme Zeile): die Browser-ID wählt die Registry-Zeile, deren verify_url auf DIESE
# Instanz zeigt, damit das scope:"voice"-Token vom ausstellenden Backend geprüft
# wird. Wird zur LAUFZEIT über /api/config/features als `voice_client_id` an das
# Frontend gegeben (ein Frontend-Image für alle Instanzen). Vorrang im Frontend:
# diese ID → Build-Zeit VITE_VOICE_CLIENT_ID → Parameter weglassen (Household:
# byte-identisch). Validiert ^[a-z0-9_-]{0,64}$ (landet in einem Query-String),
# ungültig = Boot-Fehler. Leer bei FEATURE_VOICE=true + AUTH_ENABLED=true →
# Warnung beim Start. xidra: "xidra". Runbook:
# docs/design/browser-voice-auth-on-instances.md
VOICE_BROWSER_CLIENT_ID=

# P0 Fail-loud-Fallback: das In-Process-SpeechBrain-ECAPA und das
# voice-server-ONNX-ECAPA teilen KEINEN Repräsentationsraum. Default aus =
# das Backend verweigert SpeechBrain-Embeddings (Extraktion/Vergleich/
# Speicherung) mit WARNING + Metrik
# renfield_speaker_inprocess_embedding_blocked_total; Transkription selbst
# läuft weiter. Nur in Dev-Umgebungen OHNE voice-server auf true setzen.
SPEAKER_INPROCESS_EMBEDDINGS_ENABLED=false
```

---

### Signierte OTA-Pakete (Security Review H6)

Code-Authentizität unabhängig von Transport/Backend: ein Release wird über ein
**signiertes Quell-Manifest** (Version + sortierte Pro-Datei-SHA256) abgesichert,
das **offline** mit einem Ed25519-Release-Key signiert wird. Das Backend
**leitet** Manifest+Signatur nur weiter (kann nicht signieren); der Satellit
prüft Signatur (gegen gepinnte Public Keys) + Datei-Hashes + Version **vor** dem
Install.

```bash
# Backend: signiertes OTA erzwingen (fail-closed) — Default aus, bis die
# Signing-Pipeline + Public Keys auf der Flotte sind.
SATELLITE_OTA_REQUIRE_SIGNATURE=false
```

**Satellite-Seite** (`satellite.yaml` → `update:`, Public Keys sind git-safe):
```yaml
update:
  require_signature: false      # fail-closed wenn true (auch Env RENFIELD_OTA_REQUIRE_SIGNATURE)
  release_pubkeys:              # hex Ed25519 Public Keys (mehrere = Rotation;
    - ""                        # auch Env RENFIELD_RELEASE_PUBKEYS, kommagetrennt)
```

**Release-Signing (offline, manuell):**
- `bin/sign_satellite_release.py --gen-key --out <keyfile>` — Keypair erzeugen,
  Public-Key-Hex in group_vars `satellite_release_pubkeys` eintragen.
- `bin/sign_satellite_release.py --sign --key <keyfile>` — schreibt
  `src/satellite/RELEASE_MANIFEST.json` + `.sig` (committen; ins Backend-Image
  gebacken). Privater Key bleibt OFFLINE (nie auf Build-Box/Backend).
- `bin/sign_satellite_release.py --verify --pubkey <hex>` — CI/Pre-Build-Check
  (Manifest == aktuelle Quelle + Signatur gültig).

**Rollout-Stand (2026-08-22):** Manifest v1.4.6 + Signatur sind committet,
Public Key #1 steht in group_vars `satellite_release_pubkeys` (privater
Schlüssel: `~/.renfield/ota_release_key`, nur Operator-Workstation). Restschritte:
Fleet re-provisionieren (pinnt den Key auf jedem Satelliten) → dann
`require_signature` fail-closed flippen (Satellit + Backend
`SATELLITE_OTA_REQUIRE_SIGNATURE`). Bis dahin: verify-if-present. Bei jeder
Satelliten-Quellcode-Änderung neu signieren (`--sign`).

---

### Satelliten-Kehraus und hängende OTA-Läufe

`SatelliteManager.cleanup_stale` setzt zwei Zeitgrenzen durch: den
Heartbeat-Ablauf (ein Satellit, der ohne sauberen Abbau verschwindet, wird aus
dem Verzeichnis genommen) und — seit #1209 — den Abbruch eines OTA-Laufs, der
keinen Endzustand meldet. Die Funktion hatte bis dahin **keinen Aufrufer im
Produktivcode**, beide Grenzen liefen also nie. Ein Takt aus
`ha_glue.bootstrap` ruft sie jetzt auf; ohne ihn wären die Werte unten
wirkungslos. (Der frühere Geräte-Kehraus `DeviceManager.cleanup_stale` wurde
2026-09-21 entfernt — Web-Geräte werden beim Schließen ihres Sockets abgemeldet,
die Zeitgrenzen unten gelten nur für Satelliten.)

```bash
# Takt des Kehraus in Sekunden.
SATELLITE_CLEANUP_INTERVAL=30
# Ein OTA-Lauf ohne Endzustand gilt nach dieser Spanne als gescheitert.
# Großzügig gewählt: eine Installation auf einem Pi Zero über eine langsame
# Strecke ist berechtigt langsam, und ein verfrühtes Urteil wäre die
# schlechtere Lüge.
SATELLITE_UPDATE_TIMEOUT=900
# Kamerabild beim Sprachbefehl nur für Sehfragen. Ein Kamera-Satellit fotografiert
# bei JEDEM Weckwort; aus (Vorgabe, bisheriges Verhalten) geht jeder Zug mit Bild an
# das Vision-Modell. An: das Intent-Modell entscheidet zuerst, ob die Äußerung etwas
# SEHEN will („Was siehst du?“, „Wer ist im Raum?“); nur dann wird das Bild genutzt,
# sonst — auch wenn die Prüfung scheitert — wird ohne Bild geantwortet.
# Haushalt: an (k8s/configmap.yaml).
SATELLITE_VISION_QUERY_GATE_ENABLED=false
# Füllsatz bei einem langsamen Sprach-Turn (#1576): dauern Aktion (Paperless,
# Home Assistant, Suche) und das Formulieren der Antwort länger als
# SATELLITE_FILLER_AFTER_SECONDS, sagt der Satellit einen festen Satz
# („Moment, ich schaue nach.“) — höchstens einmal je Turn, nie bei reinem
# Gespräch ohne Aktion. Immer am Satelliten selbst, nie über einen
# Raumlautsprecher. Nur an Satelliten ab 1.4.22 (Fähigkeit `tts_queue`: sie
# spielen Clips nacheinander; ältere verwerfen einen zweiten Clip, das wäre die
# Antwort) und nur in einer Sprache mit eigener Stimme in PIPER_VOICES.
SATELLITE_FILLER_ENABLED=false
# Schwelle in Sekunden (0.3–10).
SATELLITE_FILLER_AFTER_SECONDS=1.5
# Sicherungsnetz für ein HÄNGENDES Gerät — greift nur im Zustand `listening`
# und nur, wenn gar kein `audio_end` eintrifft. Seit 2026-01 eingelesen und nie
# gelesen; mit #1209 wirkt er erstmals.
#
# MUSS deutlich über der Aufnahmegrenze des Geräts liegen. Bindend ist
# `vad_max_recording_seconds` in
# `src/satellite/provisioning/group_vars/satellites.yml` (Flotte: 60 s;
# Code-Vorgabe des Satelliten: 15 s). Der Satellit beendet die Aufnahme selbst
# und schickt `audio_end`, womit die Sitzung `listening` verlässt — deshalb
# greift dieser Wert im Normalbetrieb nie. Wird die Gerätegrenze ÜBER diesen
# Wert gehoben (etwa für einen Diktatraum), gewinnt das Backend: es beendet die
# Sitzung samt gepuffertem Audio, das Gerät geht auf Leerlauf, und das
# Gesprochene ist verloren. Erzwingbar ist die Beziehung nicht — der Satellit
# meldet seine Grenze nicht ans Backend —, deshalb steht sie hier und wird beim
# Greifen laut protokolliert.
DEVICE_SESSION_TIMEOUT=120.0
# Räumung eines Satelliten ohne Lebenszeichen. Ausgenommen: laufende Sitzung
# und laufendes OTA-Update.
DEVICE_HEARTBEAT_TIMEOUT=60.0
```

Alle vier stehen in `k8s/configmap.yaml`, damit sie im Betrieb verstellbar sind.

---

### Media Follow Me

```bash
# Playback folgt dem User zwischen Räumen (erfordert PRESENCE_ENABLED=true)
MEDIA_FOLLOW_ENABLED=false
MEDIA_FOLLOW_SUSPEND_TIMEOUT=600.0       # Sekunden bis suspendierte Session verfällt
MEDIA_FOLLOW_RESUME_DELAY=2.0            # Verzögerung vor Resume im neuen Raum (Sekunden)
```

**Funktionsweise:** Wenn ein User Radio im Arbeitszimmer abspielt und ins Wohnzimmer geht, stoppt die Musik im Arbeitszimmer und wird im Wohnzimmer fortgesetzt. Bei Konflikten (anderer User spielt bereits): Room-Owner > Rollen-Priorität (Admin > Familie > Gast) > First-Come.

**Per-User Opt-out:** Jeder User hat ein `media_follow_enabled` Flag (default: true). Kann in der Admin-UI deaktiviert werden.

**Room Owner:** `PATCH /api/rooms/{id}/owner` setzt den Raum-Besitzer (für Konflikt-Priorisierung).

---

### RAG (Wissensspeicher)

```bash
# RAG aktivieren
RAG_ENABLED=true

# Chunking
RAG_CHUNK_SIZE=512               # Token-Limit pro Chunk
RAG_CHUNK_OVERLAP=50             # Überlappung zwischen Chunks
RAG_TOP_K=20                     # Anzahl der relevantesten Chunks
RAG_SIMILARITY_THRESHOLD=0.4     # Minimum Similarity für Dense-only (0-1)
KNOWLEDGE_CONTEXT_CHUNK_CHARS=500  # Zeichen-Cap pro Chunk im Kontext-Block von
                                 # internal.knowledge_search. Zusammen mit
                                 # LLM_OPENAI_NUM_CTX anheben (z. B. 1500),
                                 # damit Chunks den Agenten ungekürzt erreichen.

# Hybrid Search (Dense + BM25 via Reciprocal Rank Fusion)
RAG_HYBRID_ENABLED=true          # Hybrid Search aktivieren
RAG_HYBRID_BM25_WEIGHT=0.5      # BM25-Gewicht im RRF (0.0-1.0)
RAG_HYBRID_DENSE_WEIGHT=0.5     # Dense-Gewicht im RRF (0.0-1.0)
RAG_HYBRID_RRF_K=60             # RRF-Konstante k (Standard: 60)
RAG_HYBRID_FTS_CONFIG=german    # PostgreSQL FTS: simple/german/english

# Context Window (benachbarte Chunks zum Treffer hinzufügen)
RAG_CONTEXT_WINDOW=1             # Chunks pro Richtung (0=deaktiviert)
RAG_CONTEXT_WINDOW_MAX=3         # Maximale Window-Größe

# OCR (force_full_page_ocr Re-Run-Converter für garbled/gescannte Dokumente)
RAG_OCR_ENGINE=tesseract         # tesseract (Default, 148-Doc-Eval-Sieger) | easyocr (Legacy).
                                 # tesseract fällt fail-safe auf EasyOcr zurück, wenn die
                                 # Tesseract-Runtime (CLI+deu/eng oder tesserocr) fehlt.
RAG_OCR_IMAGES_SCALE=1.5         # Page-Raster-Faktor beim Full-Page-OCR (Memory ~quadratisch)
OCR_VLM_FALLBACK_ENABLED=false   # Wenn Tesseract/EasyOCR-Text weiter schlecht scored (rotiert/
                                 # schlechter Scan → Zeichen-Garble), Seite(n) rendern und vom
                                 # Vision-Modell (OLLAMA_VISION_MODEL) transkribieren lassen. Nur
                                 # genutzt, wenn das VLM-Ergebnis strikt besser scored. Dark/opt-in.
OCR_VLM_FALLBACK_SCORE_THRESHOLD=2  # OCR-Score <= dieser Wert → VLM-Fallback versuchen
OCR_VLM_FALLBACK_MAX_PAGES=50    # Kostengrenze (ein Vision-Aufruf je Seite, nacheinander), KEINE Kürzung:
                                 # ein längeres Dokument wird gar nicht neu gelesen und behält seinen
                                 # vollständigen OCR-Text (WARNING „pages exceed"). Bis 2026-10-31
                                 # Vorgabe 5 — damals verlor ein VLM-ersetztes Dokument still jede
                                 # Seite ab der 6. Bereich 1–1000.
OCR_VLM_GIBBERISH_GATE_ENABLED=false  # Schneller LM-Check (is_ocr_gibberish, Intent-Modell) als
                                 # VLM-Trigger+Akzeptanz — fängt „aussprechbaren" Pseudo-Wort-Müll
                                 # (ZOGEOLONIGGY), den Zeichenstatistik nicht erkennt. 1 kleiner
                                 # Text-Modell-Call pro geprüftem Dokument, daher opt-in.
```

**Defaults:**
- `RAG_ENABLED`: `true`
- `RAG_CHUNK_SIZE`: `512`
- `RAG_CHUNK_OVERLAP`: `50`
- `RAG_TOP_K`: `20`
- `RAG_SIMILARITY_THRESHOLD`: `0.4`
- `KNOWLEDGE_CONTEXT_CHUNK_CHARS`: `500`
- `RAG_HYBRID_ENABLED`: `true`
- `RAG_HYBRID_BM25_WEIGHT`: `0.5`
- `RAG_HYBRID_DENSE_WEIGHT`: `0.5`
- `RAG_HYBRID_RRF_K`: `60`
- `RAG_HYBRID_FTS_CONFIG`: `german`
- `RAG_CONTEXT_WINDOW`: `1`
- `RAG_CONTEXT_WINDOW_MAX`: `3`

**Weitere RAG-Einstellungen:**

```bash
RAG_EMBEDDING_TIMEOUT=60.0         # ein Embedding-Aufruf; ein Timeout pausiert die Dokument-Warteschlange (seit #1825)
RAG_EMBED_MAX_CHARS=4000           # längster Text je Embedding-Aufruf; längere Chunks werden in Teilen eingebettet und
                                   # gemittelt (nichts geht verloren). Das Kontextlimit des Servers steht in keiner
                                   # Konfiguration (es wird kein num_ctx mitgeschickt), darum weit unter 2048 Token bei
                                   # ~2 Zeichen/Token; normale Chunks (512 Token ≈ 2 000 Zeichen + Präfix) bleiben ganz.
                                   # Meldet der Server trotzdem „zu lang", wird der Teil halbiert.
RAG_CONTEXTUAL_RETRIEVAL=true      # beim Ingest einen LLM-Kontextvorspann je Chunk erzeugen
RAG_CONTEXTUAL_MODEL=              # leer => Modell der Chat-Stufe: LLM_OPENAI_MODEL, wenn sie über den
                                   # OpenAI-kompatiblen Endpunkt läuft, sonst OLLAMA_CHAT_MODEL
RAG_PARENT_CHILD_ENABLED=true      # kleine Chunks zum Finden, große als Kontext
RAG_CHILD_CHUNK_SIZE=256           # 64–2048
RAG_PARENT_CHUNK_SIZE=1024         # 256–4096
RAG_RERANK_ENABLED=true
RAG_RERANK_MODEL=mxbai-rerank-base-v1   # über den Embedding-Client angesprochen
RAG_RERANK_TOP_K=5                 # Ergebnisse nach dem Rerank (1–50)
RAG_EVAL_ANSWER_TIMEOUT=60.0       # RAG-Evaluation: Antwort-Aufruf (10–300 s)
RAG_EVAL_SCORE_TIMEOUT=30.0        # RAG-Evaluation: Bewertungs-Aufruf (5–180 s)

# OCR
RAG_FORCE_OCR=false                # immer Volltext-OCR, eingebetteten Text ignorieren
RAG_OCR_AUTO_DETECT=true           # verstümmelten eingebetteten Text erkennen und mit OCR wiederholen
RAG_OCR_SPACE_THRESHOLD=0.03       # Leerzeichen-Anteil darunter => OCR
RAG_CHUNK_QUALITY_DROP_THRESHOLD=0.30  # verwirft der Chunker mehr als diesen Anteil, Neu-Konvertierung mit OCR;
                                   # schlägt auch die fehl: status=failed, error_message=ocr_quality_low;
                                   # ist die Textebene brauchbar, wird stattdessen aus ihr gechunkt — je
                                   # Seite (pdftotext-Seitenumbrüche \f), die Chunks tragen page_number
RAG_CONVERSION_TIMEOUT_S=5400      # harte Obergrenze für EINE Docling-Konvertierung (Standard, Volltext-OCR,
                                   # OCR-Wiederholung — jede für sich), #1828. Danach status=failed,
                                   # error_message=conversion_timeout. Bemessen nach Messung (2026-12-20,
                                   # ausgeliefertes Bild, 2 CPUs wie der document-worker): langsamster Pfad
                                   # 12,9 s/Seite (Standard-Konvertierung eines Bild-Scans) → 200 Seiten
                                   # ≈ 2600 s, Vorgabe = 2× Reserve. Bereich 10–86400.
RAG_CONVERSION_SUBPROCESS_ENABLED=false  # wie die Obergrenze endet: false = Thread, der nach dem Timeout
                                   # weiterläuft, bis Docling zurückkehrt (Python kann keinen Thread töten;
                                   # im document-worker läuft das nächste Dokument dann daneben). true =
                                   # eigener Kindprozess mit den Konvertern, beim Timeout getötet (~5 s
                                   # Modell-Laden je Prozess und nach jedem Kill, ~0,6 GB für den zweiten
                                   # Interpreter). Dark by default.
OCR_VLM_COVERAGE_DROP_THRESHOLD=0.7    # hat der Chunker mehr als diesen Anteil verworfen, VLM-Fallback auch bei
                                   # gutem Rest-Score (0 = nur das Score-Tor)
OCR_VLM_COVERAGE_MIN_OVERLAP=0.5   # so viel der Tokens der verbliebenen Chunks muss der VLM-Text enthalten,
                                   # bevor er sie ersetzt (Schutz gegen Halluzination)

# Textebene für die Feldextraktion (Schicht A): pdftotext-Pass, mit OCR vereinigt,
# wenn die Textebene diese Tore besteht
RAG_TEXT_LAYER_MIN_CHARS_PER_PAGE=50      # darunter: Scan ohne Textebene, nur OCR
RAG_TEXT_LAYER_MIN_SPACE_RATIO=0.05       # darunter: Zeichensalat ohne Leerzeichen, Textebene verworfen
RAG_TEXT_LAYER_MAX_REPLACEMENT_RATIO=0.02 # darüber: kaputte Kodierung, verworfen
RAG_TEXT_LAYER_MIN_VOWEL_RATIO=0.55       # darunter: verstümmelte Glyphen, verworfen
RAG_TEXT_LAYER_MAX_CHARS=1000000          # Deckel gegen OOM bei pathologischen PDFs

# Schicht-A-Feldextraktor (Kennungen deterministisch, Fristen per LLM), opt-in
SCHICHT_A_EXTRACTION_ENABLED=false
SCHICHT_A_EXTRACTION_MODEL=        # leer => OLLAMA_CHAT_MODEL, sonst OLLAMA_MODEL
SCHICHT_A_EXTRACTION_NUM_PREDICT=0 # Ausgabe-Token-Deckel; 0 = keiner
SCHICHT_A_LEASE_FACTS_ENABLED=false  # Mietvertrags-Block im Extraktions-Prompt + neun feste Faktenarten
                                   # (mietvertrag_partei, mietobjekt, wohnflaeche, mietbeginn, mietende,
                                   # personenzahl, vorauszahlung, umlage_betriebskosten,
                                   # heizkosten_verbrauchsanteil; services/lease_facts.py). Aus = Prompt und
                                   # gespeicherte Fakten byteweise wie vorher. Kostet Prompt-Zeichen bei JEDEM
                                   # Dokument: vor dem Einschalten bin/measure-lease-facts.py laufen lassen.
                                   # Alte Dokumente tragen die Arten erst nach einer Neu-Extraktion.
SCHICHT_A_BANK_TRANSACTIONS_ENABLED=false  # Kontoauszug-Block: je Buchung ein Fakt `buchung` (Betrag mit
                                   # Vorzeichen, Buchungs-/Valutadatum, Gegenseite, Verwendungszweck) in einer
                                   # auswertbaren Normalform (services/bank_facts.py); nur PDF-Auszüge. Aus = Prompt
                                   # und Zuordnung byteidentisch. Vor dem Einschalten bin/measure-bank-facts.py
                                   # laufen lassen.
RENTAL_AUTODRAFT_ENABLED=false  # Vermietungs-Plugin (nicht Kern): Sammelentwurf je Abrechnungszeitraum
                                   # (Routen /periods/{id}/drafts, Seite „Entwurf aus Dokumenten“, Assistenten-
                                   # Werkzeuge rental_* und die Rolle rental via requires_tools). Aus = Routen 404,
                                   # Werkzeuge nicht registriert, Rolle nicht angeboten. Liest das Plugin selbst.

# Selbstheilung: Dokumente, deren letzter Lauf den Großteil des Inhalts verlor, erneut
# einreihen, damit der VLM-Abdeckungs-Trigger sie rettet (eingebaute geplante Aufgabe)
LOW_COVERAGE_REINDEX_ENABLED=false
LOW_COVERAGE_REINDEX_INTERVAL=3600 # >= 60
LOW_COVERAGE_REINDEX_CAP=50        # Dokumente je Lauf (1–500)

# Dokument-Worker (Redis-Stream)
WORKER_RECLAIM_INTERVAL_SECONDS=120   # verwaiste, nicht bestätigte Einträge regelmäßig zurückholen
WORKER_MAX_DELIVERIES=3               # danach Quarantäne (Dokument failed) statt Endlosschleife nach OOM
                                      # (zählt nur Abstürze; vorübergehende Fehler haben KEINE Obergrenze — bei
                                      # ausgefallenem Embedding pausiert der Worker und prüft mit Backoff 30 s–15 min)
POST_INGEST_MAX_CONCURRENT=2          # gleichzeitige Post-Ingest-Ketten (KG, Schicht A, Paperless) je Prozess, 1–16
WORKER_POST_INGEST_SWEEP_INTERVAL_SECONDS=600  # Nachholen verlorener Post-Ingest-Ketten (2 Dokumente je Lauf); 0 = aus
DOCUMENT_STUCK_AFTER_HOURS=24         # Aufgabe document_ingest_health meldet Dokumente, die danach nicht fertig sind
                                      # (Warteschlange, pending, fehlende Nachverarbeitung) — nur IDs, per
                                      # Fehlerserien-Alarm; nichts wird auf failed gesetzt. 0 = aus
```

**Hybrid Search:**
Kombiniert Dense-Embeddings (pgvector Cosine Similarity) mit BM25 Full-Text Search (PostgreSQL tsvector) via Reciprocal Rank Fusion (RRF). Dense findet semantisch ähnliche Chunks, BM25 findet exakte Keyword-Matches. RRF kombiniert beide Rankings robust und score-unabhängig.

**FTS Config (Legacy / informational only, ab pc20260529):**
Seit der Multilingual-FTS-Umstellung (Migrationen `pc20260528` + `pc20260529`) konsultiert KEIN Query-Pfad mehr `RAG_HYBRID_FTS_CONFIG`. Beide FTS-Spalten — `document_chunks.search_vector` UND `conversation_memories.search_vector` — sind `GENERATED STORED`-Spalten, deren Ausdruck `to_tsvector` über alle in `services/fts_languages.FTS_LANGUAGES` definierten Configs unioniert (`german`, `english`, `french`, `italian`, `spanish`, `dutch`). Beide Retriever (`RAGRetrieval._search_bm25`, `LexicalRetrieval.search_*_lexical`) unionieren `websearch_to_tsquery` über dieselbe Menge.

`RAG_HYBRID_FTS_CONFIG` bleibt als deklarative Angabe der "primären Sprache des Deployments" erhalten — bei einem Wert ausserhalb von `FTS_LANGUAGES` warnt der Startup-Hook (`services/lexical_retrieval.py::_check_fts_config_at_startup`), damit Config-Drift sichtbar bleibt. Empfehlung: leeren oder auf die Hauptsprache des Haushalts setzen (`german` als Default).

`POST /api/knowledge/reindex-fts` triggert seit pc20260529 ein `REINDEX INDEX CONCURRENTLY` auf den GIN-Index — keine Row-Repopulation mehr nötig (Spalte ist GENERATED und immer aktuell).

Eine 7. Sprache hinzufügen: `services/fts_languages.FTS_LANGUAGES`-Tuple erweitern UND zwei Folge-Migrationen schreiben (je eine für `conversation_memories` und `document_chunks`), die die GENERATED-Spalte droppen und mit dem neuen Ausdruck neu anlegen (Postgres erlaubt kein `ALTER` auf einem GENERATED-Spalten-Body). Vorlagen: `pc20260528` (DROP+ADD) und `pc20260529` (atomic-swap).

**Context Window:**
Erweitert jeden Treffer-Chunk um benachbarte Chunks aus demselben Dokument für mehr Kontext. Bei `RAG_CONTEXT_WINDOW=1` wird ein Chunk links und rechts hinzugefügt. Deduplizierung verhindert doppelte Chunks wenn benachbarte Chunks beide Treffer sind.

---

### Folder Auto-Ingest (Watch-Folder → KB + Paperless)

Ein dedizierter Filesystem-MCP-Server überwacht Ordner (lokal/SMB/NFS) und
**PUSHT** neue Dateien per REST an `POST /api/folder-ingest/document` (Bearer).
Das Backend mountet die Shares NICHT — die Bytes reisen im Multipart-Body. Siehe
`docs/FOLDER_INGEST.md`. Off by default; flag-aus = byte-identisch.

```bash
FOLDER_INGEST_ENABLED=false           # Feature-Schalter (Push-Route)
SCANNER_INGEST_CLIENT_IDS=            # Ingest-Client-IDs (kommagetrennt), die Scan-Job-Ergebnisse an /api/scanner/job-event melden dürfen — das Folder-Ingest-Credential des Scanners; leer → keine (fail-closed)
SCANNER_UNATTENDED_RECIPIENT_<CLIENT_ID>=  # #1390: Empfänger der Fertigmeldung eines KNOPF-Scans, Form `<user_id>:<session_id>`; <CLIENT_ID> = Ingest-Client-ID in Großbuchstaben, `-` → `_` (rfi-scanner → ..._RFI_SCANNER). Nutzer MUSS der Eigentümer sein, für den der Mandant ablegt, und die Konversation besitzen, die privat ist (Stufe 0, kein Grant) — sonst endgültig `refused`. Leer → 409 `no_recipient_for_caller` + WARNING wie bisher
SCANNER_UNATTENDED_ROOM_<CLIENT_ID>=  # #1390: Raum-ID für die Ansage „Der Scan ist fertig, N Seite(n).“ (kein Titel, kein Dokumentdetail); leer oder ungültig → keine Ansage, die Meldung selbst wird trotzdem zugestellt
FOLDER_INGEST_KB_NAME=Eingang         # Name des Ziel-Eingangs (je Eigentümer bei Bedarf angelegt)
FOLDER_INGEST_TARGET_USER=            # Owner der auto-abgelegten Dokumente (Username/ID; ein Name, der kein User ist → jede Einlieferung `failed`/`unknown_owner`, #1832; leer → eigentümerlos NUR bei AUTH_ENABLED=false; mit Auth: bei INGEST_ADDRESSEE_OWNERSHIP_ENABLED=true vorläufig das Admin-Konto (Admin-Grant sofort, die Adressatenregel ordnet um), sonst jede Einlieferung `failed`/`no_owner`, #1850; ein ausdrücklich gesetzter Owner gewinnt immer)
INGEST_ADDRESSEE_OWNERSHIP_ENABLED=false  # #1850, Code-Vorgabe aus, in ALLEN Instanzen an (Haushalt k8s/configmap.yaml, xidra x-ren): ein auto-eingeliefertes Dokument (Ordner/Scanner, Postfach, deren PDF-Split-Kinder) gehört dem ADRESSATEN — Empfänger-Fakten gegen Vor- + Nachname und die Admin-gepflegten Aliasse der Personen (normalisiert, exakt); erster = Eigentümer, weitere = Grant; kein Treffer = der ausdrücklich eingetragene Eigentümer des Zugangs/Postfachs, der es eingeliefert hat (ohne Eigentümer: das Admin-Konto); mehrdeutig = ebenso + Prüfung auf /brain/review; jeder `admin` erreicht es immer (rollenfolgender Grant). Braucht SCHICHT_A_EXTRACTION_ENABLED. Ohne Eigentümer am Zugang (Auth an) ist das Admin-Konto vorläufiger Eigentümer; Schalter aus → `no_owner`. Bestand: bin/backfill_document_addressee_ownership.py. Auch mit Schalter aus erhalten neu gemailte Dokumente `source='email_ingest'` (gleichwertig, nicht byte-identisch)
# 🛑 Haushalt UND xidra setzen `INGEST_ADDRESSEE_OWNERSHIP_ENABLED=true` in ihrer ConfigMap — sonst wird jede Einlieferung eines Zugangs ohne Eigentümer mit `no_owner` abgewiesen (der Haushalts-Scanner hat keinen).
INGEST_PENDING_REQUEUE_MINUTES=30     # #1836: eine erneut eingelieferte Datei, deren Zeile länger als N Minuten `pending` steht (Einreihen verloren), wird einmal je Fenster neu eingereiht (atomarer Claim); 0 = nie. Gilt für alle Wege über ingest_document (Ordner, E-Mail, Scanner, Fax)
FOLDER_INGEST_DEFAULT_TIER=0          # Circle-Tier beim Anlegen (0=self … 4=public)
FOLDER_INGEST_TO_PAPERLESS=true       # zusätzlich in Paperless ablegen
FOLDER_INGEST_NOTIFY_ON_FILED=true    # Bestätigungs-Notification nach Ablage
# #881, dark: nach dem Ingest die bereits nach processed/ verschobene Quelldatei
# auf den generierten Dokumenttitel umbenennen (menschenlesbarer Share). Best-effort
# (ein Rename-Fehler bricht den Ingest NIE), idempotent + kollisionssicher; braucht
# den filesystem-MCP-Tool `rename_processed` (renfield-mcp-filesystem). Siehe
# docs/FOLDER_INGEST.md.
FOLDER_INGEST_RENAME_PROCESSED_ENABLED=false
# Autoritativer Push-Token (optional). Wenn gesetzt, seedet der Boot-Credential-
# Reconciler (services/credential_reconciler.py) den DB-Token (SystemSetting
# folder_ingest.token) aus diesem Wert — so heilt sich der Token nach einem DB-Wipe
# beim nächsten Boot SELBST (statt vom MCP-Copy zu divergieren → Push-403). Muss dem
# RENFIELD_INGEST_TOKEN des filesystem-MCP entsprechen (EIN Shared-Secret). Leer =
# Legacy (DB-autoritativ, Admin-generiert via POST /api/folder-ingest/token).
FOLDER_INGEST_TOKEN=
EMAIL_INGEST_TOKEN=                    # dito für den email-ingest-MCP (email_ingest.token)
# Paperless-Taxonomie selbst-befüllen: legt Dokumenttyp/Tags per resolve-or-create an
# (wie Korrespondenten), statt nur gegen bestehende zu matchen — so füllen sich die
# Felder auf einer frischen/gewipten Paperless-Instanz selbst. Fuzzy-Guardrail gegen
# Near-Duplikate. false = Legacy (nur bestehende Taxonomie zuweisen).
PAPERLESS_AUTOCREATE_DOCUMENT_TYPE=true
PAPERLESS_AUTOCREATE_TAGS=true

# internal.paperless_dedupe: eine Dublette liegt vor, wenn ALLE Metadaten identisch
# sind (Korrespondent, Dokumenttyp, Datum, Titel, Seitenzahl) ODER der OCR-Text
# byte-identisch ist — erkennt auch erneut eingescannte Kopien (gleiche Metadaten,
# abweichender OCR). Identität kommt direkt aus der Suche (page_count seit
# renfield-mcp-paperless 1.10.0), ohne get_document pro Dokument. Metadaten-Löschung
# verlangt einen NICHT-LEEREN Titel UND eine vorhandene Seitenzahl; fehlt eines
# (leerer Titel / keine Seitenzahl, z. B. ältere MCP), fällt die Gruppe auf den
# byte-identischen Vergleich zurück (fail-safe: ein unvollständiges Metadatum ist
# nicht „identisch", ein distinktes Dokument wird nie auf schwachem Signal gelöscht).
# false = Legacy: nur byte-identischer OCR-Text.
# Haushalt: false seit 2026-12-21 — der Metadaten-Schlüssel hat an einem Tag 12
# VERSCHIEDENE Dokumente in den Papierkorb gelegt (Teile eines Sammelscans,
# gleichförmige Schreiben desselben Absenders am selben Tag; OCR-Ähnlichkeit zum
# behaltenen „Zwilling" 18–87 %). Gleiche Metadaten beweisen keine Identität.
PAPERLESS_DEDUPE_METADATA_MATCH_ENABLED=true
# Max. Duplikat-Kopien, die internal.paperless_dedupe pro Aufruf löscht. Die
# Paperless-MCP ist auf 60/min gedrosselt, daher wird portionsweise gelöscht: jeder
# Aufruf durchsucht das GANZE Archiv, löscht bis zu so viele Kopien (mit Retry/Backoff
# bei Rate-Limit) und meldet, wie viele verbleiben — bei Rest erneut aufrufen. Deutlich
# unter dem Rate-Limit halten, damit eine Portion ohne starke Drosselung durchläuft.
PAPERLESS_DEDUPE_DELETE_BATCH=50

# Dokument-Dedupe im eigenen Bestand (Vorschlag zur Prüfung, löscht nie): ein
# Self-Join über document_facts auf eine dokument-eindeutige Kennung (z. B. gleiche
# Rechnungsnummer) findet zwei verschiedene Dateien desselben Dokuments.
DOCUMENT_DEDUPE_ENABLED=false                        # Hauptschalter (dunkel; Haushalt: true)
DOCUMENT_DEDUPE_INTERVAL=86400                       # Sekunden zwischen den Läufen (300–604800)
DOCUMENT_DEDUPE_MAX_PER_RUN=200                      # Obergrenze Vorschläge je Nutzer und Lauf
# Frequenzkappe für wiederkehrende Kennungen: ein Kennungswert auf MEHR als N
# Dokumenten gilt als Steuernummer/IBAN/Kundennummer und wird übersprungen (sonst
# N² Paare). Default 3; der Haushalt setzt 2. Blindstelle: bei genau drei Kopien
# mit derselben Rechnungsnummer wird bei Wert 2 KEIN Paar vorgeschlagen.
DOCUMENT_DEDUPE_RECURRING_IDENTIFIER_MAX_DOCS=3
DOCUMENT_DEDUPE_MIN_IDENTIFIER_LENGTH=4              # kürzere Kennungswerte ignorieren (schwaches Signal)
DOCUMENT_DEDUPE_TEXT_SIMILARITY_ENABLED=false        # Opt-in Textpass über content_embedding (Backfill nötig; Haushalt: true)
DOCUMENT_DEDUPE_TEXT_THRESHOLD=0.97                  # Cosine ≥ Schwelle ⇒ Near-Duplicate-Kandidat (Haushalt: 0.995)

# Async Paperless-Reconciler (Design Z): der Push legt paperless_state='pending' an
# und gibt sofort zurück; das eigentliche Ablegen läuft im document-worker
# (post_document_ingest-Hook, der dessen Docling-OCR wiederverwendet). Dieser
# periodische Backend-Reconciler (services/paperless_reconciler.py) RE-ENQUEUED nur
# die Nachzügler, die 'pending' geblieben sind, als 'paperless_refile'-Worker-Tasks —
# er führt selbst KEIN Docling aus (das lief zuvor im Backend und sprengte dessen
# 6-Gi-Limit). Der Push wartet NIE inline auf die Paperless-Runde auf einer
# Pool-Verbindung (das war die Outage vom 2026-07-01). Läuft, wenn folder- ODER
# email-ingest→Paperless an ist.
# Idempotenz gegen Re-Upload-Loop (2026-08): die Filing-Leg persistiert den Paperless-
# Consume-task_id auf documents.paperless_task_id (Migration pc20260825) und pollt ihn
# beim Retry erneut (await_consume_result) statt neu hochzuladen — ein Consume, der das
# Await-Fenster überlebt, erzeugt so keine Duplikat-Kopie mehr (der Loop hatte auf xidra
# 2289 Kopien einer Datei erzeugt). Der initiale (fire-and-forget) Filing-Hook wartet den
# vollen PAPERLESS_CONSUME_TIMEOUT_S ab (yieldet den Loop → lang ist gratis); der Refile
# läuft im sequentiellen document-worker und nutzt den kurzen POLL-Timeout, damit er den
# Ingest nicht head-of-line-blockiert.
PAPERLESS_CONSUME_TIMEOUT_S=300                 # Inline-Await auf den Consume-Verdikt (fire-and-forget-Hook); 2026-08 von 120→300 (xidra-Consume ~162s avg)
PAPERLESS_REFILE_POLL_TIMEOUT_S=30             # kurzer Re-Poll-Timeout des gespeicherten task_id auf dem Retry-Pfad (blockiert den sequentiellen Worker nicht)
PAPERLESS_RECONCILER_INTERVAL=120              # Sekunden zwischen Ticks
PAPERLESS_RECONCILER_BATCH=25                  # pending-Dokumente pro Tick re-enqueued; zugleich Obergrenze der done-Dokumente ohne Paperless-Id, die derselbe Tick per MD5 verknüpft
PAPERLESS_RECONCILER_REFILE_GRACE_SECONDS=360  # Karenz, bevor ein completed+pending-Doc als Nachzügler gilt (> CONSUME_TIMEOUT+Puffer, damit der Reconciler nicht mit dem initialen Filing-Hook rennt)
PAPERLESS_RECONCILER_REFILE_LEASE_SECONDS=900  # Redis-Lease pro Doc: nur ein Refile-Versuch gleichzeitig; läuft ab → Retry (verhindert Re-Enqueue-Churn)

# Paperless-Suchindex prüfen + selbst heilen (Fix B, Built-in "Paperless-Suchindex
# prüfen"; benötigt renfield-mcp-paperless >= 1.13.0). Paperless bietet KEIN
# REST-Reindex (Vollaufbau nur per `document_index reindex` auf dem Paperless-Host);
# jedes Dokument-Update — auch ein leerer PATCH — indexiert aber genau dieses Dokument
# neu. mcp.paperless.search_index_health prüft eine Seite Dokument-IDs aus der
# DATENBANK gegen den Index; eine Positivkontrolle (neues Dokument von Seite 1) bzw. ein
# gemerkter Nachweis macht auch komplett fehlende ALTE Seiten erkennbar. Wirft (→
# Fehlserien-Alarm über ops_alert) bei nachgewiesener Lücke ohne Heilung, bei blockierter
# und bei wirkungsloser Heilung und bei index_error; "inconclusive" wirft nie. Dokumente,
# die nach MAX_ATTEMPTS Versuchen weiter fehlen, werden aufgegeben (direkter Alarm, der
# Durchlauf geht weiter). Erst CHECK einschalten, Workflows prüfen, dann HEAL.
PAPERLESS_INDEX_CHECK_ENABLED=false            # Prüfung + Alarm (dunkel)
# ACHTUNG Nebenwirkung: jede Heilung ist ein Dokument-Update — Paperless setzt
# `modified` neu und führt JEDEN aktiven Workflow mit Auslöser "Dokument aktualisiert"
# einmal pro geheiltem Dokument aus (kann Tags/Eigentümer/Berechtigungen setzen, Mails
# senden, Webhooks rufen). Das MCP verweigert die Heilung, solange solche Workflows aktiv
# sind oder sich nicht prüfen lassen — außer mit PAPERLESS_INDEX_HEAL_ALLOW_WORKFLOWS.
PAPERLESS_INDEX_HEAL_ENABLED=false             # zusätzlich fehlende Dokumente per leerem PATCH neu indexieren (setzt kein Feld)
PAPERLESS_INDEX_HEAL_ALLOW_WORKFLOWS=false     # Heilung trotz aktiver "Dokument aktualisiert"-Workflows erlauben
PAPERLESS_INDEX_HEAL_MAX_ATTEMPTS=3            # Heilversuche pro Dokument, danach aufgegeben (nicht mehr angefasst, im Alarm gelistet)
PAPERLESS_INDEX_CHECK_INTERVAL=3600            # Sekunden (Seed-Intervall; eine MCP-Anfrage pro Lauf)
PAPERLESS_INDEX_CHECK_SAMPLE_SIZE=50           # geprüfte Dokumente pro Lauf (eine Seite; der Cursor läuft über das Archiv)
PAPERLESS_INDEX_HEAL_MAX_TOUCH=25              # max. neu gespeicherte Dokumente pro Lauf
PAPERLESS_INDEX_CHECK_MIN_AGE_SECONDS=900      # jüngere Dokumente überspringen (Indexierung läuft evtl. noch)
PAPERLESS_INDEX_CHECK_CALL_TIMEOUT_S=180       # MCP-Timeout pro Aufruf (das Tool hat ein eigenes 120-s-Budget)

# Restart-sicherer Finalize-Reconciler (#658) für den INTERAKTIVEN Paperless-Commit
# (Chat-Upload-Bestätigung, paperless_commit_tool). Der Commit lädt async hoch und
# beendet in einem Fire-and-forget-Task: Consume pollen → deferred Metadaten-PATCH →
# PaperlessUploadTracking-Zeile. Überlebt der Consume das ~300s-Poll-Fenster ODER
# startet der Pod mitten im Poll neu, ginge dieser In-Memory-Task verloren und
# PATCH/Tracking landeten still nie. Die Intent wird als paperless_pending_finalize-
# Zeile VOR dem Task-Spawn persistiert; dieser Scan führt finalized_at-IS-NULL-Zeilen
# jenseits der Karenz erneut aus (idempotent, per Redis-Lease serialisiert). Ein noch
# konsumierendes ('pending') Ergebnis erstattet seinen Versuch zurück (gesund-langsam
# ist kein Fehler); der Wall-Clock-Backstop begrenzt eine für-immer-pending-Zeile.
PAPERLESS_FINALIZE_RECONCILER_INTERVAL=120      # Sekunden zwischen Ticks
PAPERLESS_FINALIZE_RECONCILER_BATCH=25          # Zeilen pro Tick
PAPERLESS_FINALIZE_RECONCILER_GRACE_SECONDS=360 # Karenz > Live-Poll (300s), damit der Scan nie den laufenden In-Memory-Task rennt
PAPERLESS_FINALIZE_RECONCILER_POLL_SECONDS=30   # kurzer Re-Run-Poll: das Doc ist fast sicher schon konsumiert
PAPERLESS_FINALIZE_RECONCILER_LEASE_SECONDS=120 # Redis-Lease pro Zeile gegen Doppel-Run
PAPERLESS_FINALIZE_RECONCILER_MAX_ATTEMPTS=5    # nach so vielen ECHTEN Fehlern: Zeile schließen + laut loggen (nie still verworfen)
PAPERLESS_FINALIZE_RECONCILER_GIVEUP_HOURS=24   # Wall-Clock-Backstop: für-immer-pending-Zeile nach so vielen Stunden schließen
```

Wiederverwendet `MAX_FILE_SIZE_MB`, `ALLOWED_EXTENSIONS`, `UPLOAD_DIR` (siehe RAG/Upload).
Der Bearer-Token liegt revozierbar in `SystemSetting` (nicht in `.env`) — per
`POST /api/folder-ingest/token` (Admin, `settings.manage`) erzeugen/rotieren. Der
MCP prüft die Konfig-Ausrichtung beim Start via `GET /api/folder-ingest/health`.

Der Push wird durch `API_RATE_LIMIT_INGEST` begrenzt (siehe *REST API Rate Limiting*) —
nicht durch das strengere `API_RATE_LIMIT_DEFAULT`, da der token-authentifizierte
MCP-Push durch sein eigenes Push-Concurrency-Semaphor gebändigt wird.

**Der Filesystem-MCP** (`filesystem-mcp`-Image) hat eigene Env-Vars (nicht Backend):
```bash
FILES_MAX_CONCURRENT_PUSHES=4         # parallele Pushes über alle Roots + Retries (Flood-Schutz)
FILES_HEALTH_POLL_SECONDS=30          # Backend-Health-Poll; bei down→up wird pro Root re-reconciled
```

**Defaults:**
- `FOLDER_INGEST_ENABLED`: `false`
- `FOLDER_INGEST_KB_NAME`: `Eingang`
- `FOLDER_INGEST_TARGET_USER`: `""` (leer → eigentümerlos bei Auth aus; mit Auth vorläufig das Admin-Konto bei aktiver Adressatenregel, sonst `no_owner`, #1850)
- `INGEST_ADDRESSEE_OWNERSHIP_ENABLED`: `false` (Code-Vorgabe; in allen Instanzen `true` seit #1850)
- `FOLDER_INGEST_DEFAULT_TIER`: `0`
- `FOLDER_INGEST_TO_PAPERLESS`: `true`
- `FOLDER_INGEST_NOTIFY_ON_FILED`: `true`
- `PAPERLESS_CONSUME_TIMEOUT_S`: `300` · `PAPERLESS_REFILE_POLL_TIMEOUT_S`: `30` · `PAPERLESS_RECONCILER_INTERVAL`: `120` · `PAPERLESS_RECONCILER_BATCH`: `25` · `PAPERLESS_RECONCILER_REFILE_GRACE_SECONDS`: `360` · `PAPERLESS_RECONCILER_REFILE_LEASE_SECONDS`: `900`
- `PAPERLESS_FINALIZE_RECONCILER_INTERVAL`: `120` · `_BATCH`: `25` · `_GRACE_SECONDS`: `360` · `_POLL_SECONDS`: `30` · `_LEASE_SECONDS`: `120` · `_MAX_ATTEMPTS`: `5` · `_GIVEUP_HOURS`: `24`
- `PAPERLESS_INDEX_CHECK_ENABLED`: `false` · `PAPERLESS_INDEX_HEAL_ENABLED`: `false` · `PAPERLESS_INDEX_HEAL_ALLOW_WORKFLOWS`: `false` · `PAPERLESS_INDEX_HEAL_MAX_ATTEMPTS`: `3` · `PAPERLESS_INDEX_CHECK_INTERVAL`: `3600` · `PAPERLESS_INDEX_CHECK_SAMPLE_SIZE`: `50` · `PAPERLESS_INDEX_HEAL_MAX_TOUCH`: `25` · `PAPERLESS_INDEX_CHECK_MIN_AGE_SECONDS`: `900` · `PAPERLESS_INDEX_CHECK_CALL_TIMEOUT_S`: `180`
- `FILES_MAX_CONCURRENT_PUSHES`: `4` · `FILES_HEALTH_POLL_SECONDS`: `30`

**Weitere Ingest- und Paperless-Einstellungen:**

```bash
# Je eine Ingest-Zugangsdaten pro pushendem Client statt des geteilten Tokens
# (einzeln rotier- und widerrufbar). Aus = nur der geteilte Token, unverändert.
INGEST_CREDENTIALS_ENABLED=false

# Metadaten-Extraktion für Paperless; leer => OLLAMA_VISION_MODEL, dann OLLAMA_CHAT_MODEL
PAPERLESS_EXTRACTION_MODEL=
# Die ersten N Ablagen aus dem Chat zeigen eine Metadaten-Bestätigung; 0 = nie
PAPERLESS_COLD_START_CONFIRM_N=3

# Paperless-Dedupe als eingebaute geplante Aufgabe (mcp.paperless.dedupe_documents)
PAPERLESS_DEDUPE_RECONCILER_ENABLED=false
PAPERLESS_DEDUPE_RECONCILER_INTERVAL=3600   # Saat-Intervall neuer Aufgaben-Zeilen (30–86400)
PAPERLESS_DEDUPE_RECONCILER_MAX_DELETE=200  # Löschungen je Lauf (1–1000)
PAPERLESS_DEDUPE_CALL_TIMEOUT_S=180.0       # MCP-Timeout des Dedupe-Aufrufs (30–600)

# Textähnlichkeits-Pass der Dokument-Dubletten
DOCUMENT_DEDUPE_TEXT_MAX_PAIRS=100          # Paare je Nutzer und Lauf (1–1000)
DOCUMENT_DEDUPE_TEXT_NEIGHBORS=5            # HNSW-Nachbarn je Anker (1–50)
```

Design Zugangsdaten: `docs/design/ingest-credentials.md`.

---

### PDF-Split (Multi-Dokument-PDFs beim Ingest erkennen + trennen)

Erkennt beim Ingest (document-worker Pre-Stage, VOR Docling), ob ein PDF mehrere
unabhängige Einzeldokumente enthält (Stapelscan), trennt es und ingestiert jedes
Teilstück einzeln in KB + Paperless; das kombinierte Original wird archiviert
(`status='split_archived'`, keine Chunks, nie in Paperless). Greift an ALLEN
bestehenden Entry-Points (folder-ingest, email-ingest),
da alle über die Worker-Queue laufen. Design: `docs/design/pdf-split.md`.

**Bewusst KEINE Seitenzahl-Einstellungen** (kein Min/Max-Gate, kein Seiten-Cap):
der Input ist eine beliebige Mischung aus einseitigen Dokumenten und
mehrseitigen Verträgen — Seitenzahl trägt kein Signal. Lange Dateien werden per
Kontextfenster-Batching verarbeitet, schlechte Scans (VLM-Pfad) laufen in der
dedizierten Split-Lane (PR3).

```bash
PDF_SPLIT_ENABLED=false          # Feature-Schalter (dark; flag-aus = byte-identisch)
PDF_SPLIT_WINDOW_CHARS=24000     # Zeichenbudget pro Boundary-LLM-Fenster (Kontext-Batching, KEINE Dokumentgrößen-Annahme)
PDF_SPLIT_VLM_PAGE_TIMEOUT_S=45  # Zeitlimit pro VLM-Seitentranskription in der Slow-Lane (zeitbasiert — bewusst KEIN Seiten-Cap)
PDF_SPLIT_WORKER_MAX_TRANSIENT_RETRIES=10  # Slow-Lane: transiente Fehlversuche, bevor der Fail-Safe greift (Übergabe als EIN Dokument — nie ein dauerhaft fehlgeschlagenes Doc)
PDF_SPLIT_AUTO_THRESHOLD=0.85    # Whole-File-Gate: JEDES Teilstück muss diese Konfidenz erreichen, sonst Review statt Auto-Split
PDF_SPLIT_BLANK_FOLD_ENABLED=false  # Leere Seiten (≤ 30 Zeichen Textebene UND keine Tinte im Seitenbild) werden dem VORANGEHENDEN Dokument zugeschlagen; ein rein leeres Teilstück entfällt samt seiner Konfidenz (dark; aus = byte-identisch)
```

Die Slow-Lane (schlechte Scans → VLM-Seitentranskription; überlange Dateien →
Multi-Window) läuft im dedizierten **pdf-split-worker** (`k8s/pdf-split-worker.yaml`,
Stream `renfield:tasks:pdfsplit`, replicas:1, Row-Heartbeat
`documents.split_heartbeat_at`). Die Inline-Stage routet NUR dorthin, wenn dessen
Heartbeat frisch ist UND (für den VLM-Pfad) `OLLAMA_VISION_MODEL` gesetzt ist —
sonst Status quo (Einzeldokument, lautes Log). Fail-Safe der Lane ist immer die
Übergabe als EIN Dokument, nie ein verlorenes/fehlgeschlagenes Doc.

**Defaults:** `PDF_SPLIT_ENABLED`: `false` · `PDF_SPLIT_WINDOW_CHARS`: `24000` ·
`PDF_SPLIT_VLM_PAGE_TIMEOUT_S`: `45` · `PDF_SPLIT_AUTO_THRESHOLD`: `0.85` ·
`PDF_SPLIT_WORKER_MAX_TRANSIENT_RETRIES`: `10` · `PDF_SPLIT_BLANK_FOLD_ENABLED`: `false`

---

### E-Rechnungen als XML (XRechnung)

```bash
E_INVOICE_ENABLED=false   # reine XML-Rechnungen auf den Auto-Ingest-Wegen annehmen
```

- Gilt für Ordner, Mail und Übergabe von einer gekoppelten Instanz: eine `.xml` wird angenommen,
  wenn ihr **Inhalt** eine E-Rechnung ist (UBL Invoice, UBL CreditNote, UN/CEFACT CII). Anderes
  XML, auch ein CAMT-Kontoauszug, endet als `failed` mit eigenem Grund
  ([FOLDER_INGEST.md](FOLDER_INGEST.md#e-invoices-as-xml-e_invoice_enabled-dark)).
- `xml` **nicht** in `ALLOWED_EXTENSIONS` eintragen: die Upload-Routen (Wissensbasis, Chat) prüfen nur
  die Endung und nehmen XML weiterhin nicht an.
- PDF und XML derselben Rechnung zählen als eine, das XML führt; ein XML im PDF (ZUGFeRD / Factur-X)
  liefert die Fakten des PDF. Beides braucht `SCHICHT_A_EXTRACTION_ENABLED=true`.
- Fakten kommen aus dem XML, nicht vom Modell. Paperless nimmt kein XML an; das Original bleibt
  unverändert in Renfield.
- Default `false`, aus = byte-identisch. Backend **und** Document-Worker brauchen denselben Wert.
  Reihenfolge beim Einschalten: siehe FOLDER_INGEST.md, die Endungslisten der Watcher zuletzt.
- Nach dem Ausschalten lässt sich eine schon aufgenommene XML-Rechnung nicht neu indizieren; ihre
  Textabschnitte und Fakten bleiben erhalten.

### Email Auto-Ingest (Watch-Mailbox → KB + Paperless)

Der dedizierte `renfield-mcp-email-ingest`-Watcher überwacht IMAP-Postfächer per
**IMAP IDLE** (event-driven, KEIN Polling) und **PUSHT** die Anhänge neuer Mails
per REST an `POST /api/email-ingest/document` (Bearer). Das Backend hält die
IMAP-Credentials NICHT — der Watcher schickt nur eine Routing-`mailbox_id`, nie
Tier/Owner. Das Backend löst pro Mailbox **server-autoritativ** `mailbox_id →
owner/tier/kb` auf (ein geleakter Push-Token kann das Tier also nicht eskalieren).
Siehe `docs/EMAIL_INGEST.md`. Off by default; flag-aus = byte-identisch.

```bash
EMAIL_INGEST_ENABLED=false            # Feature-Schalter (Push-Route)
# Routing-Tabelle (server-autoritativ), JSON-String, ein Eintrag pro Mailbox.
# id=Routing-Key (KEIN Credential), owner=Username/ID (leer → ownerless),
# tier=Circle-Tier 0-4, kb=Ziel-Knowledge-Base (wird bei Bedarf angelegt).
EMAIL_INGEST_MAILBOXES_JSON=          # z.B. [{"id":"buchhaltung","owner":"alice","tier":0,"kb":"xidra"}]
EMAIL_INGEST_TO_PAPERLESS=true        # Anhänge zusätzlich in Paperless ablegen
```

Wiederverwendet `MAX_FILE_SIZE_MB`, `ALLOWED_EXTENSIONS` (siehe RAG/Upload) und die
gesamte folder-ingest-Bridge (`services/folder_ingest.py`). Der Bearer-Token liegt
revozierbar in `SystemSetting` (eigener Key, getrennt vom folder-ingest-Token) —
per `POST /api/email-ingest/token` (Admin, `settings.manage`) erzeugen/rotieren.
Die IMAP-Zugangsdaten + die zu überwachenden Postfächer (`mailboxes.yaml`, nur
Verbindung + Routing-`id`, KEIN owner/tier/kb) leben ausschließlich im Watcher.

**Defaults:**
- `EMAIL_INGEST_ENABLED`: `false`
- `EMAIL_INGEST_MAILBOXES_JSON`: `""` (leer → keine Mailbox geroutet; unbekannte `mailbox_id` → `failed`)
- `EMAIL_INGEST_TO_PAPERLESS`: `true`

---

### Projekte, Notizen & Besprechungen (Second Brain, v2.21.0)

Second-Brain-Erweiterungen: 1:1-**Projekte** mit eigener KB + Timeline, hand­geschriebene **Notizen** als 5. `atom_type` (kreis-getiert, `[[Verlinkungen]]`) und **Meeting-Transkription** (Diarisierung → sprecher-attribuiertes Transkript in der KB) inkl. **Protokoll**-Pipeline. Alle dark by default (der Config-Default bleibt `false`, damit neue Instanzen byte-identisch starten); Haushalt (`renfield`) + xidra sind selektiv umgelegt. Details: `docs/FEATURES.md`, `docs/design/notes-atom.md`, `docs/design/meeting-transcription.md`, `docs/design/meeting-minutes.md`.

```bash
# Projekte (Phase 1 + Timeline 4A) — /api/projects-Routen + /projects-Nav
PROJECTS_ENABLED=false

# Notizen (Phase 4B) — /api/notes + note-RRF-Quelle + /wissen Notizen-Lens
NOTES_ENABLED=false
# Dense semantische Suche über Notizen (RRF-fusioniert mit FTS). Aus = FTS-only.
# Braucht NOTES_ENABLED + ein Embed-Modell; degradiert bei Embed-Ausfall auf FTS.
NOTES_SEMANTIC_SEARCH_ENABLED=true

# Meeting-Transkription §2 — /api/meetings + Meeting-Worker + Frontend
MEETING_TRANSCRIPTION_ENABLED=false
# §2 Phase 3: Protokoll (Zusammenfassung/Entscheidungen/Aufgaben, Human-Confirm)
MEETING_MINUTES_ENABLED=false
# faster-whisper-Modell für Batch-ASR ("" → STT-Default wiederverwenden)
MEETING_WHISPER_MODEL=
# Harte Obergrenze (Stunden), am Upload erzwungen; >4h ist die chunked-Eskalation
MEETING_MAX_DURATION_H=4              # 1-12
# Auto-Match diarisierter Cluster an enrollte Sprecher wird nicht gebaut (Entscheidung
# 2026-09-20); der frühere Platzhalter MEETING_AUTO_MATCH_ENABLED wurde entfernt.
# §2 Track A: cross-meeting ANONYME Sprecher-Fingerprints (dark). Ordnet jeden
# diarisierten Cluster einem stabilen owner+tier-scoped Fingerprint zu (dieselbe
# anonyme Person über Meetings hinweg, OHNE zu behaupten WER sie ist). Ein
# Human-Relabel propagiert den Namen per Merge-on-Enroll auf alle Meetings mit
# demselben Fingerprint. Schwelle konservativ (prefer split über false merge).
MEETING_FINGERPRINTS_ENABLED=false
MEETING_FINGERPRINT_MATCH_THRESHOLD=0.60   # 0.0-1.0, Cosine zum Folden
MEETING_FINGERPRINT_MATCH_MARGIN=0.05      # bester − zweitbester ≥ dies, sonst neu
# Auto-Naming (SEPARATES, riskiores Sub-Flag; braucht auch MEETING_FINGERPRINTS_ENABLED):
# ein NEUES Meeting zeigt den bereits vergebenen Namen statt "Sprecher N", wenn ein
# Cluster einen benannten Fingerprint matcht. Aus lassen bis Real-Meeting-Kalibrierung —
# ein False-Match würde einen echten Namen fehl-zuordnen (Human-Relabel korrigiert).
MEETING_FINGERPRINT_AUTONAME=false
# Originalaudio nach fertigem Transkript behalten (opt-in); sonst nach Grace-Fenster gelöscht
MEETING_KEEP_AUDIO=false
MEETING_AUDIO_GRACE_DAYS=7           # 0-365
# Voll-Retention (Tage): retention_until = created_at + dies; täglicher Job purged danach
# Transkript + Segmente (inkl. ECAPA-Embeddings) + Audio + Zeile. 0 = für immer behalten
# (einwilligungspflichtige DE-Aufnahmen NICHT auf 0 setzen).
MEETING_RETENTION_DAYS=365           # 0-3650
```

> **voice-server-seitig** (eigene Config `voice-server/voice_server/config.py`, NICHT diese Backend-`.env`): `MEETING_ENABLED` lädt pyannote nur bei Bedarf; `SPEAKER_EMBED_MAX_SECONDS=30` deckelt die ECAPA-Eingabe (die Meeting-GPU-OOM-Ursache — ein Meeting reicht das GESAMTE Audio eines Sprechers ans Embedding); `MEETING_CHUNK_SECONDS=3600` ist der Chunking-Backstop für pathologisch lange Aufnahmen, `MEETING_SPEAKER_MATCH_THRESHOLD=0.55` das Cross-Chunk-Stitch-Cosine.

**Defaults:**
- `PROJECTS_ENABLED`: `false` · `NOTES_ENABLED`: `false` · `NOTES_SEMANTIC_SEARCH_ENABLED`: `true`
- `MEETING_TRANSCRIPTION_ENABLED`: `false` · `MEETING_MINUTES_ENABLED`: `false`
- `MEETING_FINGERPRINTS_ENABLED`: `false` · `MEETING_FINGERPRINT_MATCH_THRESHOLD`: `0.60` · `MEETING_FINGERPRINT_MATCH_MARGIN`: `0.05` · `MEETING_FINGERPRINT_AUTONAME`: `false`
- `MEETING_WHISPER_MODEL`: `""` · `MEETING_MAX_DURATION_H`: `4`
- `MEETING_KEEP_AUDIO`: `false` · `MEETING_AUDIO_GRACE_DAYS`: `7` · `MEETING_RETENTION_DAYS`: `365`
- `MEETING_WORKER_MAX_TRANSIENT_RETRIES`: `10` (danach wird eine Aufnahme, die immer wieder
  vorübergehend scheitert, als `failed` in Quarantäne genommen)

---

### Conversation Memory (Langzeitgedaechtnis)

```bash
# Langzeitgedaechtnis aktivieren
MEMORY_ENABLED=false

# Retrieval-Einstellungen
MEMORY_RETRIEVAL_LIMIT=3             # Max Memories pro Query
MEMORY_RETRIEVAL_THRESHOLD=0.5      # Cosine-Similarity Schwellwert (0-1)
MEMORY_MAX_PER_USER=500             # Max aktive Memories pro User
MEMORY_CONTEXT_DECAY_DAYS=30        # Tage bis Context-Memories verfallen
MEMORY_DEDUP_THRESHOLD=0.9          # Deduplizierungs-Schwellwert (0.5-1.0)

# Automatische Extraktion
MEMORY_EXTRACTION_ENABLED=false     # Fakten automatisch aus Dialogen extrahieren

# Widerspruchserkennung (zweiter LLM-Pass)
MEMORY_CONTRADICTION_RESOLUTION=false   # LLM-basierte Widerspruchserkennung aktivieren
MEMORY_CONTRADICTION_THRESHOLD=0.6      # Similarity-Untergrenze fuer Vergleich (0.3-0.89)
MEMORY_CONTRADICTION_TOP_K=5            # Max bestehende Erinnerungen zum Vergleich (1-10)

# Memory→KG Bridge (Structured Memory Phase 3) — opt-in, dark by default
MEMORY_KG_BRIDGE_ENABLED=false              # Memory-Subjekte an kanonische KG-Entitaeten binden (save-time + entity-augmentiertes Retrieval)
MEMORY_RETRIEVAL_SUBJECT_UNION_LIMIT=5      # Max deterministische subjekt-verlinkte Memories pro Turn (1-50)
MEMORY_SUBSUME_TO_KG=false                  # Phase 3-subsume: zerlegbare Fakten (category=fact + Subjekt) NUR im KG, kein flaches Duplikat. Aggressiv, opt-in.
```

**Weitere Gedächtnis-Einstellungen:**

```bash
MEMORY_EXTRACTION_MODEL=                  # leer => OLLAMA_MODEL
MEMORY_CLEANUP_INTERVAL=3600              # Sekunden (60–86400)
MEMORY_ESSENTIAL_THRESHOLD=0.9            # ab dieser Wichtigkeit immer in den Prompt
MEMORY_RETRIEVAL_BUDGET_CHARS=2000        # Zeichen des Gedächtnis-Blocks im Prompt (500–10000)

# Gebündelte Extraktion v2
MEMORY_EXTRACTION_RETRIEVE_K=5            # Kandidaten im Extraktions-Prompt (1–50)
MEMORY_EXTRACTION_V2_SHADOW=false         # v2 im Schatten neben v1
MEMORY_EXTRACTION_V2_AUTHORITATIVE=false  # v2 führt, v1 nur noch Rückfall
MEMORY_EXTRACT_RETRIEVAL_THRESHOLD=0.0    # Abruf-Schwelle der Extraktion; nicht über 0.5 ohne neuen Korpuslauf

# Zweistufiger Abruf mit Aktualitäts-Rerank
MEMORY_RETRIEVAL_RECALL_K=50              # Stufe-1-Fenster (10–500)
MEMORY_RETRIEVAL_RECENCY_WEIGHT=0.2       # 0 = Aktualität egal, 1 = stark
MEMORY_RETRIEVAL_RECENCY_HALF_LIFE_DAYS=30

# Episodisches Gedächtnis (opt-in)
MEMORY_EPISODIC_ENABLED=false
MEMORY_EPISODIC_MAX_PER_USER=100
MEMORY_EPISODIC_DECAY_DAYS=90
MEMORY_EPISODIC_SUMMARIZE_THRESHOLD=50

# Subsume nur, wenn die Personen-Entität des Subjekts schon >= 1 Relation hat
# (Verlustminderung auf Subjekt-Ebene, keine Garantie je Fakt; macht Subsume nicht mehrnutzerfähig)
MEMORY_SUBSUME_REQUIRE_KG_RELATION=true
```

**Memory→KG Bridge (Phase 3):** Wenn `MEMORY_KG_BRIDGE_ENABLED=true`, verlinkt der
Hintergrund-Extraktionspfad zerlegbare Memories (`fact`/`preference`) mit ihrer
kanonischen KG-Entitaet (`conversation_memories.subject_entity_id`) — typ- und
tier-bewusst (`resolve_entity(create_tier=memory.tier, match_entity_type=True)`),
nie im synchronen Turn. Retrieval wird entity-augmentiert: im Query genannte
Entitaeten (Exact+Surface-Form, kein LLM) ziehen ihre subjekt-verlinkten Memories
deterministisch in die Embedding-Treffer (similarity-Floor, eigenes Limit,
canonical_id-Tombstone-Chase) — **immer durch denselben `circle_sql`-Filter**.
Bestandsdaten: `python bin/backfill_subject_entity_ids.py --dry-run` (Schaetzung,
keine Writes) → `--commit`. Aus = Retrieval/Extraktion byte-identisch zu vorher.

**Subsume (`MEMORY_SUBSUME_TO_KG`, Phase 3-subsume, aggressiv):** Wenn `true`, werden
zerlegbare `fact`-Memories mit Subjekt **gar nicht** mehr flach gespeichert — sie
leben nur noch im KG (Entitaeten + Relationen, die der KG-Hook im selben Turn
extrahiert). Praeferenzen/Instruktionen/Kontext bleiben flach. **Risiko:** ein Fakt,
dessen Objekt keine benannte Entitaet ist (z. B. „Anna ist müde"), wird ggf. nicht
als KG-Relation erfasst und geht verloren. Erst aktivieren, wenn die Fakt-Erfassung
der KG-Extraktion an echten Transkripten validiert ist. Aus (default) = unveraendert.

**Der Start bricht ab, wenn `MEMORY_SUBSUME_TO_KG=true` mit `AUTH_ENABLED=true`
zusammentrifft** (`assert_subsume_is_single_user`). Subsume verwirft eine Erinnerung,
und Erinnerungen haben keine zweite Kopie — der mehrnutzerfaehige Weg ist gebaut
(auth-on-Cutover §8.2: Subjekt-Aufloesung je Frager ueber `kg_entities_circles_filter`,
erfasstes Set nach Entitaets-ID, Relations-Nachweis eigentuemergebunden), aber noch nicht
freigegeben. Beim Umschalten auf auth-on also `MEMORY_SUBSUME_TO_KG=false` setzen und nach
dem Cutover bewusst wieder einschalten. Das Tor ist datiert, keine Invariante.

**Defaults:**
- `MEMORY_ENABLED`: `false`
- `MEMORY_RETRIEVAL_LIMIT`: `3`
- `MEMORY_RETRIEVAL_THRESHOLD`: `0.5`
- `MEMORY_MAX_PER_USER`: `500`
- `MEMORY_CONTEXT_DECAY_DAYS`: `30`
- `MEMORY_DEDUP_THRESHOLD`: `0.9`
- `MEMORY_EXTRACTION_ENABLED`: `false`
- `MEMORY_CONTRADICTION_RESOLUTION`: `false`
- `MEMORY_CONTRADICTION_THRESHOLD`: `0.6`
- `MEMORY_CONTRADICTION_TOP_K`: `5`

**Automatische Extraktion:**
Wenn `MEMORY_EXTRACTION_ENABLED=true` (und `MEMORY_ENABLED=true`), analysiert das LLM nach jeder Konversationsrunde den Dialog und extrahiert erinnerungswuerdige Fakten (Praeferenzen, persoenliche Fakten, Anweisungen, Kontext). Die Extraktion laeuft als Background-Task und blockiert nicht die Antwort an den Benutzer.

**Widerspruchserkennung:**
Wenn `MEMORY_CONTRADICTION_RESOLUTION=true` (und `MEMORY_EXTRACTION_ENABLED=true`), wird nach der Faktenextraktion ein zweiter LLM-Pass ausgefuehrt. Dieser vergleicht neue Fakten mit bestehenden Erinnerungen (Similarity-Bereich 0.6-0.89) und entscheidet: ADD (neuer Fakt), UPDATE (bestehende Erinnerung aktualisieren), DELETE (bestehende Erinnerung ersetzen) oder NOOP (bereits bekannt). Alle Aenderungen werden in der `memory_history`-Tabelle protokolliert. Audittrail via `GET /api/memory/{id}/history`. UPDATE/DELETE treffen dabei ausschliesslich Zeilen des identifizierten Nutzers; ein Turn ohne Identitaet (Geraet, Satellit, nicht erkannte Stimme) aendert bei `AUTH_ENABLED=true` keine bestehende Erinnerung (fail closed) — bei `AUTH_ENABLED=false` bleibt das Verhalten unveraendert.

---

### Procedural Skills (Self-Learning Phase 1)

```bash
# Master-Schalter — ohne dies passiert nichts
SKILLS_ENABLED=false

# Auto-Extraktion nach Agent-Turns
SKILL_EXTRACT_ENABLED=true               # LLM-Skill-Extraktion nach komplexen Turns
SKILL_EXTRACT_MIN_TOOL_CALLS=3           # Schwellwert "komplexer Turn"
SKILL_EXTRACT_MODEL=                      # Leer = ollama_chat_model

# Prompt-Injection — gelernte Skills in den Agent-Prompt einfuegen
SKILL_INJECT_ENABLED=true
SKILL_INJECT_TOP_K=3                      # Max injizierte Skills pro Turn
SKILL_INJECT_SIMILARITY_THRESHOLD=0.75   # Min cosine similarity

# Auto-Demote — wiederholt fehlgeschlagene Skills deaktivieren
SKILL_AUTO_DEMOTE_THRESHOLD=5            # Failures bis zum Check
SKILL_AUTO_DEMOTE_SUCCESS_RATE=0.10      # success_rate < dieser Wert -> deaktivieren

# Seed-Skills aus src/backend/seed_skills/*.md beim Boot laden
SKILL_SEED_LOAD_ON_BOOT=true
SKILL_SEED_DIRECTORY=seed_skills          # Relativ zu src/backend/
```

**Verhalten:**
Wenn `SKILLS_ENABLED=true`, laeuft nach jedem Agent-Turn ein Background-Task: er prueft die Trace-Heuristik (>= `SKILL_EXTRACT_MIN_TOOL_CALLS` erfolgreiche Tool-Calls, mehrere unterschiedliche Tools, sauberer final_answer) und schickt erfolgreiche Traces an den `SkillExtractor`-LLM-Call. Liefert dieser ein JSON-Objekt mit `{title, body_md, trigger_examples, tool_sequence}`, wird die Skill in `procedural_skills` (Atom-Typ `procedural_skill`, Owner-Tier `self`) gespeichert.

Bei zukuenftigen Anfragen sucht der Agent vor dem LLM-Call mit dem User-Message-Embedding nach den Top-K aktiven Skills (eigene + public seeds) und injiziert sie als `{learned_skills}`-Block in den Prompt — analog zur bestehenden `{tool_corrections}`-Injection. Bei jedem Turn der eine Skill nutzt, wird `success_count` oder `failure_count` aktualisiert; Skills mit ueberwiegend Fehlschlaegen werden automatisch deaktiviert (ausser `pinned=true`).

```bash
# Schatten-Log des Entwurfs-Tors: protokolliert, was ohne die Freigabe-Pflicht
# injiziert worden wäre (misst den Recall-Preis des Tors). Nach dem Rollout abschalten.
SKILL_SHADOW_LOG_ENABLED=true
SKILL_SHADOW_LOG_TOP_K=10                 # Zeilen je Abfrage (1–50)
SKILL_SHADOW_LOG_RETENTION_DAYS=30
SKILL_SHADOW_LOG_CLEANUP_INTERVAL=86400   # Sekunden (300–604800); die Bereinigung läuft nur mit SKILLS_ENABLED=true
```

Owner-Sichtbarkeit ueber `/api/skills` (CRUD + pin/unpin + Tier-Aenderung).

---

### Routing-Spuren (#1524)

```bash
# Jede Router-Entscheidung in routing_traces schreiben (Seite /admin/routing).
# Aus = keine neuen Zeilen; die Routen antworten mit enabled=false.
ROUTING_TRACES_ENABLED=false

# Aufbewahrung in Tagen (1–365). Die Zeilen enthalten die VOLLSTÄNDIGE Nachricht;
# der Aufräumlauf („Routing-Spuren aufräumen", täglich) löscht ältere Zeilen
# auch bei ausgeschaltetem Schalter.
ROUTING_TRACES_RETENTION_DAYS=14
```

---

### Sprachzug-Spuren (#1613)

```bash
# Je beendeter Satelliten-Sitzung eine INHALTSFREIE Zeile in voice_turn_traces
# schreiben: Quelle, Satelliten-ID, Raum, Endgrund (silence/timeout/button/
# canceled/unknown vom Gerät; ohne audio_end expired/disconnect (auch ein
# abgerissener Socket)/orphaned/unknown;
# sonst "other"), Aufnahmelänge, VAD-Urteil des Geräts, Aufnahme-Ende,
# Sitzungsende, "resumed". Kein Nutzer, kein Text, kein Audio.
# Browser (Quelle "browser"): je Sprachzug-Chat-Nachricht mit `voice_turn`
# eine Zeile — Endgrund (server_vad/max_utterance/client_flush/silence/button),
# Aufnahmelänge, zufälliger Schlüssel je Seitenaufruf; Raum NULL.
# Lesen: GET /api/admin/voice-turns/stats?days=14 (Admin).
# Aus = kein Task, keine Zeile; die Route antwortet mit enabled=false.
VOICE_TURN_TRACES_ENABLED=false

# Aufbewahrung in Tagen (1–365). Der Aufräumlauf („Sprachzug-Spuren aufräumen",
# täglich) löscht ältere Zeilen auch bei ausgeschaltetem Schalter.
VOICE_TURN_TRACES_RETENTION_DAYS=30
```

Geschrieben wird beim SITZUNGSENDE, nicht bei `audio_end`. `finished_at` = das spätere von Sitzungsende und erwartetem Ende der Antwort-Wiedergabe (Sendezeit + WAV-Dauer; kein lesbares WAV = Sendezeit), denn der Satellit lauscht schon wieder auf das Wake-Word, während er die Antwort noch abspielt. `resumed` = dasselbe Gerät wurde nach dem Aufnahme-Ende dieses Zuges und höchstens 10 s nach dem Ende seiner Antwort-Wiedergabe erneut geweckt — ein Unterbrechen während der Antwort zählt mit. Ab `audio_end` gemessen hätte der Wert die Antwortzeit abgebildet, ab dem Sitzungsende die Länge der Antwort. Beim Browser entscheidet der im Browser gemessene Abstand vom Ende der vorigen Antwort-Wiedergabe bis zum Aufnahmestart (≤ 10 s; 0 = Unterbrechen), nur innerhalb desselben Seitenaufrufs. Ein bewusst grober Abschneide-Indikator: eine schnelle Rückfrage zählt ebenfalls. Details: `docs/VOICE_PIPELINE_DESIGN.md` → „Turn-end trace".

> **voice-server-seitig** (eigene Config `voice-server/voice_server/config.py`, NICHT diese Backend-`.env`): `MAX_UTTERANCE_SECONDS=600` ist die ferne Obergrenze einer `/ws/voice`-Äußerung (Browser). Bei Erreichen wird das Bisherige finalisiert und der Socket mit Grund `max_utterance_seconds (<N>s)` geschlossen; das Protokoll schreibt eine inhaltsfreie Zeile `reason=max_utterance`. Schutz gegen ein vergessenes offenes Mikrofon, KEINE Diktatgrenze — bis #1613 hart 60 s, was lange Diktate mitten im Satz abschnitt. Zwischenergebnisse (`partial_transcript`) transkribieren dabei nur ein Fenster von 30 s (`PARTIAL_WINDOW_S`, Konstante) mit festem Textpräfix davor; nach einem solchen Schnitt wartet das Stille-Urteil des Server-VAD, bis das neue Fenster 3 s hält (`PARTIAL_MIN_WINDOW_S`). Die finale Transkription umfasst die ganze Äußerung.

---

### Vermerke gelöschter Konversationen (#1485, #1529)

```bash
# Wie viele Tage der Vermerk einer gelöschten Sitzungs-ID in
# deleted_conversation_sessions bleibt (0–3650). 0 = unbegrenzt aufbewahren
# (Vorgabe): nichts wird gelöscht, die Aufgabe sendet keine Abfrage.
# N > 0: die Aufgabe „Gelöschte Sitzungskennungen aufräumen" (täglich, nicht
# beim Start) löscht Vermerke, die ÄLTER als N Tage sind; genau N Tage alte
# bleiben. Ein negativer Wert verhindert den Start.
CONVERSATION_TOMBSTONE_RETENTION_DAYS=0
```

Der Vermerk verhindert, dass unter der ID einer gelöschten Konversation eine
neue entsteht (#1485). Gelesen wird er unter anderem an zwei Stellen: an der Chat-Grenze, wenn
ein Tab oder Gerät die anderswo gelöschte Konversation noch zeigt (es erhält
eine frische ID), und beim Schreiben (`save_message`), wenn ein nachlaufender
Schreiber die ID noch trägt — ein Scan-Ergebnis, eine Paperless-Rückmeldung.

**Was nach Ablauf gilt:** die ID ist wieder eine unbekannte. Meldet sich ein
Client erst nach N Tagen unter ihr, entsteht dort eine neue Konversation, die
dem Absender gehört (Verhalten vor #1485) — bei einer geteilten Konversation
kann das ein anderer Benutzer sein als der, der gelöscht hat. Das Fenster muss
deshalb länger sein als die längste Zeit, die ein Tab oder Gerät ungenutzt
liegt.

**Was der Aufräumlauf schützt:** Zeilen, die das Löschen der Konversation
überleben und über die Sitzungs-ID an deren Inhaber ausgegeben würden. Solange
unter der ID noch ein Chat-Anhang (`chat_uploads`), eine offene
Paperless-Rückfrage oder eine laufende Paperless-Ablage liegt, bleibt der
Vermerk — auch weit über N Tage hinaus. Indexierte Anhänge räumt niemand ab;
ihr Vermerk bleibt dauerhaft, die übrigen verschwinden, sobald
`CHAT_UPLOAD_CLEANUP_ENABLED` die Anhänge entfernt hat. Ohne diesen Schutz kämen
die Anhänge der gelöschten Konversation mit der ID zurück.

**Was nicht geschützt ist:** Herkunftsangaben der gelöschten Konversation
(Erinnerungen, Wissensgraph, Episoden, Erinnerungs-Termine) behalten die ID und
teilen sie nach Ablauf mit der neuen Konversation. Keine Abfrage wählt sie über
die Sitzungs-ID aus, es wird also nichts ausgegeben; die Zuordnung über die ID
unterscheidet die beiden Konversationen aber nicht mehr.

Ein Fenster begrenzt das Tabellenwachstum (eine Zeile je Löschung) und die
Verweildauer von Sitzungs-IDs, die ein Plugin-Transport von außen übernimmt
(etwa die Kennung eines Chat-Threads). Der Stichtag wird mit der Uhr der
Datenbank berechnet.

---

### Trajectory Capture (Self-Learning Phase 2)

```bash
# Master-Schalter — wenn aus, kein Capture, kein Export, kein Cleanup
TRAJECTORY_CAPTURE_ENABLED=false

# Welche Outcomes erfasst werden (Komma-separiert)
TRAJECTORY_CAPTURE_OUTCOMES=success,tool_fail

# Auto-Cleanup
TRAJECTORY_RETENTION_DAYS=30                  # nicht-flagged Rows werden aelter geloescht
TRAJECTORY_CLEANUP_INTERVAL=86400             # Sekunden zwischen Cleanup-Laeufen (default 1d)
TRAJECTORY_MAX_PER_USER=10000                 # Soft-Cap; aelteste nicht-flagged Rows werden gedroppt

# Privacy-Gate des Exports: der Query-Parameter `require_redacted` von
# GET /api/trajectories/export.jsonl (Default true, Route nur ADMIN) liefert
# ausschließlich Rows mit gesetztem redacted_payload und antwortet mit 409,
# solange keine einzige Row eines hat (v1 schreibt nie redacted_payload, es
# gibt noch keinen Scrubber). `require_redacted=false` liefert Rohdaten und
# schreibt eine WARNING-Audit-Zeile. Ein Setting dafür gibt es nicht (der
# ungelesene Platzhalter TRAJECTORY_REDACT_PII wurde 2026-09-20 entfernt).
```

**Verhalten:**
Wenn `TRAJECTORY_CAPTURE_ENABLED=true` und `SKILLS_ENABLED=true`, persistiert der Post-Turn-Background-Task in `agent_service.py` nach jedem Agent-Turn die vollstaendige Trace (`user_message`, `tools_available`, `steps[]`, `final_answer`, Outcome) als JSON in `agent_trajectories`. Outcomes werden ueber `outcome_from_steps()` abgeleitet:
- `success` — final_answer + keine Tool-Fehler
- `tool_fail` — final_answer + mindestens ein fehlgeschlagener Tool-Call (Agent hat trotzdem geantwortet)
- `abort` — kein final_answer (Loop-Exhaustion, Circuit-Breaker, Timeout)

Nur Outcomes aus `TRAJECTORY_CAPTURE_OUTCOMES` werden erfasst.

Wenn der Turn eine neue Skill extrahiert hat, wird die Trajectory automatisch mit `flagged_for_retention=True` markiert — der Cleanup-Scheduler ueberspringt sie. Gold-Beispiele fuer spaeteres Fine-Tuning.

`TRAJECTORY_CAP_CHECK_EVERY` (Default `50`, 1–1000): die Obergrenze je Nutzer wird nur bei jedem
N-ten Speichern geprüft; eine Überschreitung um bis zu N Zeilen räumt die Retention-Bereinigung ab.

Admin-only Export-Endpunkt: `GET /api/trajectories/export.jsonl` streamt das gesamte Corpus als Line-Delimited-JSON. Filter via Query-Parametern (`outcome`, `since_days`, `flagged_only`, `require_redacted`).

---

### Tool Health Tracking (Self-Learning Phase 3)

```bash
# Master-Schalter — wenn aus, kein Counter-Update, keine Warnings
TOOL_HEALTH_TRACKING_ENABLED=false

# Prompt-Injection
TOOL_HEALTH_WARN_ENABLED=true                # {tool_health_warnings}-Block einfuegen
TOOL_HEALTH_WARN_MIN_USES=5                  # Min Tool-Calls vor Warnung
TOOL_HEALTH_WARN_SUCCESS_RATE=0.5            # Warnung wenn rate < dieser Wert
TOOL_HEALTH_WARN_TOP_K=3                     # Max gleichzeitige Warnungen
TOOL_HEALTH_WARN_RECENT_HOURS=24             # Nur warnen, wenn der letzte Fehlschlag so jung ist (Kiosk-Parität)
```

**Verhalten:**
Jeder `tool_result` Schritt im Agent-Loop bumpst pro (user_id, tool_name) entweder `success_count` oder `failure_count` in `tool_outcome_stats`. Die letzte Fehlermeldung wird mitgesichert (`last_failure_summary`, max 500 Zeichen).

Beim Prompt-Build wird fuer den aktuellen User die Liste der Tools geladen, die ueber `TOOL_HEALTH_WARN_MIN_USES` Aufrufe haben UND deren Success-Rate unter `TOOL_HEALTH_WARN_SUCCESS_RATE` liegt. Die Top-K (sortiert nach Fehlern absteigend) werden als `{tool_health_warnings}`-Block in den Agent-Prompt injiziert — analog zu `{tool_corrections}` und `{learned_skills}`.

Counter sind **pro User**, nicht global — ein Tool das fuer Alice gut funktioniert aber bei Bob immer scheitert (Permission-Gate fehlt) verschmutzt nicht Alices Prompt.

**System-Eimer (seit 2026-09-21, BL-0233):** anonyme Züge (`user_id=None`) zählen in **eine** Zeile je
Tool mit `user_id IS NULL` (partieller Unique-Index `uq_tool_outcome_system_tool`, Migration `pc20260921`).
Anonym ist auf einer `AUTH_ENABLED=false`-Instanz **jeder getippte Chat-Zug** (die WS-Auth wird übersprungen,
keine Nutzer-ID) sowie Browser-Sprache ohne erkannten Sprecher — im Haushalt ist der Eimer also die
gemeinsame Summe aller Mitglieder; Satelliten-Züge laufen nicht durch die Agentenschleife und landen gar
nicht hier. Vorher waren anonyme Züge ein No-op, und Kiosk wie Admin-Konsole blieben leer. Ein anonymer
Zug bekommt seine Warnungen aus demselben Eimer, **aber nur Zähler**: der Fehlertext des Eimers (rohe
Tool-Ausgabe, kann die Anfrage eines Mitglieds widerspiegeln) bleibt in der Admin-Konsole und wandert nie
in den Prompt eines anderen Zuges. Nutzerzeilen und Eimer mischen sich nicht.

**Zeitfenster (`TOOL_HEALTH_WARN_RECENT_HOURS`, Vorgabe 24):** gewarnt wird nur, wenn der letzte Fehlschlag
innerhalb des Fensters liegt — dieselbe Regel wie beim Kiosk, denn die Zähler klingen nie ab; ohne Fenster
würde ein Ausfall-Abend im gemeinsamen Eimer „nutze Alternativen“ in jeden späteren Prompt heften, bis die
Erfolge die Fehlschläge überwiegen.

Admin-only Endpunkte:
- `GET /api/tool-health` — Listing der jüngsten (user, tool) Stats (Eimer-Zeilen mit `user_id: null`)
- `GET /api/tool-health/warnings/{user_id}` — Vorschau auf den Warnungs-Block den der User aktuell sehen wuerde
- `GET /api/tool-health/warnings/system` — dieselbe Vorschau für anonyme Züge (System-Eimer)

---

### Skill Curator (Self-Learning Phase 4)

```bash
# Master-Schalter — wenn aus, kein Scheduler-Run, kein /curator/run-Endpunkt
SKILL_CURATOR_ENABLED=false

# Scheduler
SKILL_CURATOR_INTERVAL=86400                  # Sekunden zwischen Laeufen (default 1d)

# Duplikat-Merge
SKILL_CURATOR_DUPLICATE_THRESHOLD=0.92        # Cosine-Sim ab wann zwei Skills als Duplikat gelten
SKILL_CURATOR_MAX_MERGES_PER_RUN=20           # Safety-Cap pro Lauf

# Stale-Archivierung
SKILL_CURATOR_STALE_DAYS=90                   # Tage seit last_used_at nach denen "stale"
SKILL_CURATOR_STALE_SUCCESS_RATE=0.3          # Erfolgsrate unter der archiviert wird
SKILL_CURATOR_MIN_USES_TO_CONSIDER_STALE=3    # Untere Schwelle: nicht jede selten genutzte Skill ist gleich stale
```

**Verhalten:**
Wenn `SKILL_CURATOR_ENABLED=true` (und `SKILLS_ENABLED=true`), startet ein Background-Scheduler der pro `SKILL_CURATOR_INTERVAL` Sekunden ueber alle Owner mit aktiven non-seed Skills iteriert und fuer jeden `SkillCuratorService.run_for_user(user_id)` ausfuehrt. Zwei Phasen:

1. **Duplicate-Dedupe**: pgvector-Self-Join findet Skill-Paare desselben Users mit Cosine-Similarity >= `SKILL_CURATOR_DUPLICATE_THRESHOLD`. Pro Paar wird der "Winner" gewaehlt (hoehere Success-Rate gewinnt, tie-break auf Usage-Count und last_used_at), Trigger werden zusammengefuehrt (dedupliziert, max 10), Outcome-Counter ueberfuehrt, Winner-`version` gebumpt, Winner-Embedding neu berechnet. Der Loser wird `is_active=False` + `merged_into_id=<winner.id>` markiert (Audit-Trail bleibt).

2. **Stale-Archivierung**: Skills die >= `SKILL_CURATOR_STALE_DAYS` Tage ungenutzt sind, mindestens `SKILL_CURATOR_MIN_USES_TO_CONSIDER_STALE` Aufrufe haben UND eine Success-Rate unter `SKILL_CURATOR_STALE_SUCCESS_RATE` werden soft-archiviert. `pinned=true` skips immer.

Manueller Trigger: `POST /api/skills/curator/run` (admin-only). Optional `{"user_id": <id>}` im Body fuer einen einzelnen User.

---

### KG-Kanten-Gültigkeit (#875 Stufe 1)

Gültigkeitsintervall auf `kg_relations` (`valid_from`/`valid_to`,
`docs/design/kg-bitemporal-edges.md`). Der Schalter gilt nur für den
**Lesefilter** `valid_to IS NULL OR valid_to > now` auf allen Pfaden, die aktive
Kanten lesen (`services/kg_validity_sql.py`).

```bash
KG_VALIDITY_FILTER_ENABLED=false   # aus = SQL byte-identisch zu vorher
```

In Stufe 1 setzt nichts `valid_to` — Einschalten ändert also kein Ergebnis, es
macht den Filter nur scharf für den Widerspruchsdetektor aus Stufe 2 (eigener
Schalter, eigenes Go). Bestandskanten haben `valid_from = NULL` („gilt, Anfang
unbekannt“); es gibt bewusst keinen Backfill aus `created_at`.

---

### KG Entity Reconciler (Structured Memory)

Periodischer Per-User-Lauf, der near-duplicate KG-Entitaeten zusammenfuehrt
(das Pendant zum Skill-Curator, fuer den Knowledge Graph). Opt-in.

```bash
# Master-Schalter
KG_RECONCILER_ENABLED=false

# Scheduler
KG_RECONCILER_INTERVAL=86400                  # Sekunden zwischen Laeufen (default 1d)

# Kandidaten + Auto-Merge
KG_RECONCILER_CANDIDATE_THRESHOLD=0.85        # Cosine ab wann ein Paar ueberhaupt betrachtet wird
KG_RECONCILER_AUTO_MERGE_THRESHOLD=0.95       # Same-Tier-Auto-Merge-Schwelle (>= candidate)
KG_RECONCILER_MAX_PER_RUN=50                  # Safety-Cap pro User pro Lauf — setzt AUCH das SQL-LIMIT (2x)
KG_RECONCILER_EMBED_BACKFILL_PER_RUN=50       # Null-Embedding-Entitaeten pro Lauf nach-einbetten (0 deaktiviert)

# KG-Konflations-Tripwire (read-only Fruehwarnung) — opt-in, mutiert NIE
KG_CONFLATION_MONITOR_ENABLED=false           # Periodischer Scan: distinct-name same-type Paare >= Schwelle
KG_CONFLATION_MONITOR_INTERVAL=86400          # Sekunden zwischen Scans (default 1d)
KG_CONFLATION_MONITOR_THRESHOLD=0.85          # Cosine, ab der ein distinct-name same-type Paar gemeldet wird
KG_CONFLATION_MONITOR_MAX_PAIRS=100           # Cap auf gemeldete Paare pro User pro Scan

# Graph-Expansion-Retrieval (Phase 4, post-RRF) — opt-in, aus = byte-identisch
GRAPH_EXPANSION_ENABLED=false                 # Nach RRF 1-2 Hops von den fused kg_node-Pivots laufen (PolymorphicAtomStore)
GRAPH_EXPANSION_MAX_PIVOTS=8                   # Max fused kg_node-Pivots zum Expandieren
GRAPH_EXPANSION_MAX_HOPS=2                     # Traversal-Tiefe (1-3)
GRAPH_EXPANSION_MAX_EXPANDED=15               # Cap auf zusaetzliche Nachbar-Atome (Hub-Flood-Schutz)
```

**Graph-Expansion (Phase 4):** Wenn `GRAPH_EXPANSION_ENABLED=true`, expandiert
`PolymorphicAtomStore.query` **nach** der RRF-Fusion die obersten `kg_node`-Pivots
1-`GRAPH_EXPANSION_MAX_HOPS` Hops ueber `kg_relations` (level-synchrone BFS →
korrekte Min-Hop-Distanz; Circle-Filter pro Hop; Frontier-Cap; **leak-sichere
Kanten** nur wenn beide Endpunkte sichtbar; Decay = pivot/(1+hop); Cap
`GRAPH_EXPANSION_MAX_EXPANDED`). Die zusaetzlichen Nachbar-Atome tragen
`payload.expanded=true`+`hop`. Einzelner Insertion-Point (kein Doppel-Work), Decay
ueberlebt. Aus (default) = `query` byte-identisch. (Der Agent-String-Pfad
`get_relevant_context` profitiert erst, wenn er auf den fused-Pfad umgestellt wird
— offener Follow-up in `TODOS.md`.)

**KG-Konflations-Tripwire:** Wenn `KG_CONFLATION_MONITOR_ENABLED=true`, laeuft
ein Background-Scan pro `KG_CONFLATION_MONITOR_INTERVAL` Sekunden und meldet
(WARNING-Log + Gauge `renfield_kg_conflation_candidates`) **distinct-name,
same-type, same-tier NICHT-Personen**-Paare, deren Cosine >=
`KG_CONFLATION_MONITOR_THRESHOLD` ist — eine entstehende Generischer-Centroid-
Magnet-/Fehl-Embedding-Situation in einem Typ, in dem `resolve_entity` noch
embedding-matched. **Personen sind ausgeschlossen** (primaer ODER Multi-Typ):
Personennamen clustern intrinsisch ≥ Schwelle (gemessen Erika~Anna 0.894), und
`resolve_entity` matched Personen ohnehin nicht per Embedding — ein nahes
Personen-Paar kann nicht falten, ein Treffer waere Dauer-Rauschen. Der Scan
**mutiert nie** (echte Dubletten sind Sache des Reconcilers); erwarteter Wert
ist 0. On-demand ohne Scheduler: `python bin/scan_kg_conflation.py [--user-id N]
[--threshold 0.9]`. Hintergrund: der Personen-Magnet-Bug (Entitaet #11, 127
Mentions) entstand genau so. `services/kg_conflation_monitor.py`.

**Verhalten:**
Wenn `KG_RECONCILER_ENABLED=true`, iteriert ein Background-Scheduler pro
`KG_RECONCILER_INTERVAL` Sekunden ueber alle User mit aktiven, kanonischen
Entitaeten und ruft `KgReconcilerService.run_for_user(user_id)`. Jeder Lauf ist
per-User durch einen nicht-blockierenden Advisory-Lock serialisiert (ein zweiter
ueberlappender Lauf findet den Lock gehalten und endet als No-op). Zu Beginn
werden bis zu `KG_RECONCILER_EMBED_BACKFILL_PER_RUN` aktive Entitaeten ohne
Embedding nach-eingebettet — sonst blieben sie im Self-Join unsichtbar.
**Wer die Kandidaten eines Laufs vorab abschätzen will, muss diesen Backfill
mitdenken:** ein Trockenlauf des Self-Joins mit `embedding IS NOT NULL` sieht
nur die Zeilen, die schon eine Einbettung haben, und ist damit systematisch zu
optimistisch — der Lauf erzeugt die übrigen Einbettungen erst selbst (#1329:
Vorabmessung 0 Nicht-Personen-Paare, im Lauf zwei Auto-Merges). Ein
halfvec-Embedding-Self-Join findet dann Duplikat-Paare desselben Users (Cosine
>= `KG_RECONCILER_CANDIDATE_THRESHOLD`); Winner = mehr Erwaehnungen, tie-break
aelteres `first_seen_at`.

> **Die beiden Schrauben haengen zusammen, und die Reihenfolge ist nicht
> offensichtlich.** `KG_RECONCILER_MAX_PER_RUN` begrenzt nicht nur, wie viele
> Paare VERARBEITET werden — derselbe Wert setzt auch das SQL-`LIMIT` auf das
> **Doppelte** (`max(max_per_run * 2, 2)`), und zwar hinter einem
> `ORDER BY similarity DESC`. **Solange diese Kappung greift, ist ein Absenken
> von `KG_RECONCILER_CANDIDATE_THRESHOLD` wirkungslos:** neue Paare aus dem
> Band unterhalb ranken per Konstruktion unter allen bestehenden und werden nie
> erreicht.
>
> Woran man erkennt, dass sie greift: `candidates` + `dropped_person_guard` +
> `dropped_cross_type` aus der Logzeile des Laufs ergeben zusammen **genau** das
> Limit. Gemessen im Haushalt am 2026-09-24: 35 + 65 + 0 = 100 bei
> `max_per_run=50`. Nach der Anhebung auf 150 lieferte die Abfrage 87 Zeilen von
> erlaubten 300 — die Grenze greift seither nachweislich nicht mehr.
>
> Zweite, teurere Erkenntnis derselben Messung: eine Schwellwertsenkung kostet
> **keine** zusaetzliche Rechenzeit (der Abstand wird ohnehin fuer jedes Paar
> berechnet — es gibt keinen Vektorindex auf `kg_entities`, ein Lauf dauert
> ~355 s bei 4 128 Entitaeten). Der Preis ist allein die Aufmerksamkeit des
> Eigentuemers, der jeden zusaetzlichen Vorschlag entscheiden muss.

Dann:

1. **Same-Tier + Cosine >= `KG_RECONCILER_AUTO_MERGE_THRESHOLD`** → automatischer
   Merge via `merge_entities` (absorbiert surface_forms/Multi-Typ, reparentiert
   Relationen, Tier = MIN, tombstoned den Loser mit `canonical_id`) — **ausser**
   das Paar traegt kein Signal jenseits der Einbettung (#1329): eine Beschreibung
   leer oder beide gleich (dann `gray_zone`), oder die Namen unterscheiden sich
   nur in Tokens mit Ziffer, etwa Versionen, Ordnungszahlen, Jahre (dann
   `name_identifier`). Beides geht in die Review statt in den Auto-Merge.
2. **Cross-Tier ODER Grauzone** (aehnlich, aber unter der Auto-Schwelle) **ODER
   Schreibvariante eines Personennamens** (`name_typo`: gleiche Tokens bis auf
   eines, das sich um einen Edit unterscheidet, beide ≥ 4 Zeichen — die einzige
   Ausnahme vom Person-Guard, der Personenpaare mit unverwandten Namen sonst ganz
   verwirft) → ein `kg_merge_proposals`-Eintrag fuer die Owner-Review
   (`/brain/review`). Wird NIE still gemergt — eine Verschmelzung darf
   Sichtbarkeit nie erhoehen. Label-Vorrang: `cross_tier` > `cross_type` >
   `name_typo` > `name_identifier` > `gray_zone`. `name_typo` und
   `name_identifier` sind von der Sammelentscheidung je Cluster ausgeschlossen.

Idempotent: Paare mit bereits offenem Proposal werden ausgeschlossen
(Partial-Unique auf `(loser, winner) WHERE status='pending'`), ebenso Paare,
deren Proposal der Owner **abgelehnt** hat — eine Ablehnung ist endgueltig fuer
den Reconciler (`NOT EXISTS` ueber `pending` und `rejected`); der einzige Weg
zurueck ist ein ausdruecklicher Admin-Merge (`POST /entities/merge`). Wird ein
Proposal genehmigt, dessen Gegenseite ein paralleles Approve schon verschmolzen
hat, ist der Merge ein No-op und das Proposal schliesst als `superseded` (statt
irrefuehrend `approved`).

Manueller Trigger: `POST /api/knowledge-graph/reconciler/run` (KG_VIEW — wirkt
nur auf den eigenen Graphen des Aufrufers).
Review-Routen: `GET /api/knowledge-graph/merge-proposals`,
`POST …/{id}/approve` (optional `{"winner_id": <id>}` als Survivor-Override),
`POST …/{id}/reject`.

---

### Satellite System

```bash
# Wake Word Konfiguration
WAKE_WORD_DEFAULT=hey_renfield
WAKE_WORD_THRESHOLD=0.5

# Zeroconf Service Advertisement
ADVERTISE_HOST=renfield
# Oder:
ADVERTISE_IP=192.0.2.100
```

**Defaults:**
- `WAKE_WORD_DEFAULT`: `hey_renfield`
- `WAKE_WORD_THRESHOLD`: `0.5`
- `WAKE_WORD_COOLDOWN_MS`: `2000` (Mindestabstand zweier Erkennungen)
- `ROOMS_AUTO_CREATE_FROM_SATELLITE`: `true` (Raum beim Registrieren eines Satelliten anlegen)
- `SATELLITE_LATEST_VERSION`: `1.4.0` (nur Rückfall: maßgeblich ist `__version__` der mitgelieferten Satelliten-Quelle)
- `SATELLITE_PACKAGE_CACHE_TTL`: `300` Sekunden (10–86400)

**Wake Word Optionen:**
- `alexa` - "Alexa" (empfohlen, funktioniert auf 32-bit)
- `hey_mycroft` - "Hey Mycroft"
- `hey_jarvis` - "Hey Jarvis"

**Zeroconf:**
- Satellites finden das Backend automatisch über mDNS
- Setze `ADVERTISE_HOST` auf den Hostnamen deines Servers
- Alternativ `ADVERTISE_IP` für eine feste IP-Adresse

**Satellit selbst** (Umgebung des Satelliten-Dienstes, `src/satellite/renfield_satellite/config.py`):
jede gesetzte Variable überschreibt den Wert aus der YAML-Konfiguration.

| Variable | überschreibt |
|---|---|
| `RENFIELD_SATELLITE_ID` / `RENFIELD_SATELLITE_ROOM` / `RENFIELD_SATELLITE_LANGUAGE` | `satellite.id` / `.room` / `.language` |
| `RENFIELD_SERVER_URL` | `server.url` |
| `RENFIELD_AUTO_DISCOVER` | `server.auto_discover` (`true`/`1`/`yes`) |
| `RENFIELD_WAKEWORD_THRESHOLD` | `wakeword.threshold` |
| `RENFIELD_AUTH_ENABLED` / `RENFIELD_AUTH_TOKEN` | `server.auth_enabled` / `server.auth_token` |
| `RENFIELD_VERIFY_TLS` | `server.verify_tls` |
| `RENFIELD_BLE_ENABLED` | `ble.enabled` |

---

### Audio Output Routing

```bash
# Hostname/IP die externe Dienste (HA Media Player, DLNA Renderer) erreichen können
ADVERTISE_HOST=renfield.local

# URL-Schema (http|https) für die TTS-Audio-URL, die Renderer abrufen
ADVERTISE_SCHEME=http

# Port für ADVERTISE_HOST (Standard-Ports 80/443 werden in der URL weggelassen)
ADVERTISE_PORT=80
```

`ADVERTISE_HOST`/`ADVERTISE_SCHEME`/`ADVERTISE_PORT` bauen die URL, die das
Backend an DLNA-Renderer und HA Media Player übergibt, damit diese die
TTS-Audiodatei (`/api/voice/tts-cache/{id}.wav`) abrufen
(`AudioOutputService._get_backend_url()`).

**Defaults:**
- `ADVERTISE_HOST`: None (muss gesetzt werden für HA Media Player / DLNA Output)
- `ADVERTISE_SCHEME`: `http` (Literal `http|https`; ein Tippfehler wird beim Start abgelehnt)
- `ADVERTISE_PORT`: `8000`

**Standard-Ports 80 und 443 werden in der URL immer weggelassen** — so kann ein
`ADVERTISE_PORT`, das nicht zum Schema passt, keine kaputte URL erzeugen. Nur
Nicht-Standard-Ports (8000, 8443) erscheinen.

**Produktion (k8s, aktuell):** `ADVERTISE_HOST=renfield.local`,
`ADVERTISE_SCHEME=http`, `ADVERTISE_PORT=80` → `http://renfield.local/api/voice/tts-cache/{id}.wav`.
Die `backend-tts-cache-http` IngressRoute (eigener `web`-Entrypoint-Route ohne
`http→https`-Redirect) bedient diesen Pfad plain. **Bewusst http, nicht https:**
Samsung-TVs akzeptieren das self-signed Zertifikat nicht; http funktioniert auf
allen Renderern.

**Bewusster Security/Privacy-Downgrade (kein Versehen, nicht „zurückfixen"):** TTS-Audio
und die `tts-cache`-URLs gehen im Klartext an alle Renderer, und die Renderer
authentifizieren das Backend nicht. Für ein vertrauenswürdiges Einzelhaushalt-LAN
akzeptabel. **Auslöser zur Neubewertung:** das LAN ist nicht mehr voll vertrauenswürdig
(shared/untrusted) oder die TTS-Auslieferung verlässt das lokale Netz. **Abhilfen dann:**
eine interne CA auf allen Renderern vorinstalliert, ODER per-Renderer-Erkennung (https
für Linn/openHome, die es nativ akzeptieren; http nur für Samsung), ODER ein
ACME/Let's-Encrypt-Zertifikat auf einer internen Domain. Kosten: CA-Verteilung/-Rotation
auf Buildroot-Renderern (HiFiBerryOS) ist genau der Aufwand, den der frühere CA-Schritt
verursachte; eine Verzweigung je Renderer verkompliziert den Auslieferungspfad.

**Pro-Renderer-Status (gemessen über http://renfield.local):**
- **Linn / openHome + Samsung TV (Q60CA / 8 Series):** funktionieren nativ — lösen
  `renfield.local` per Router-DNS auf, kein Geräte-Setup. (Samsung erst nach dem
  DLNA-Compliance-Fix: HEAD-Support + `audio/x-wav` + `.wav` — vorher UPnP 716.)
- **HiFiBerry (gmediarender/gstreamer):** braucht nur den `/etc/hosts`-Eintrag
  `192.0.2.230 renfield.local` (systemd-resolved fängt `.local` als mDNS ab) —
  via `provision-hifiberry.yml`. **Über http keine CA nötig** (die war nur für die
  https-Episode da).
- **55" Signage Flip:** eigener Quirk (404 im dlna-mcp-Confirm), separat.

Details + Messungen: `docs/MESSAGE_RELAY.md` → „TTS-Audio-Auslieferung an Renderer".

**Ohne ADVERTISE_HOST:**
- TTS wird nur auf Renfield-Geräten (Satellites, Web Panels) abgespielt
- HA Media Player und DLNA Renderer können keine TTS-Dateien abrufen

```bash
# Rückfall-URL, wenn ADVERTISE_HOST leer ist (Docker-Netz)
BACKEND_INTERNAL_URL=http://backend:8000

# Duck-on-listen (dunkel): hört der Satellit eines Raums zu, wird dort laufende
# DLNA-Wiedergabe leiser gestellt und am Zugende zurückgesetzt
DUCK_ON_LISTEN_ENABLED=false
DUCK_ON_LISTEN_VOLUME=20          # Ziel-Lautstärke 0–100
DUCK_ON_LISTEN_MAX_SECONDS=30.0   # spätestens dann zurücksetzen
```

**Dokumentation:** Siehe `OUTPUT_ROUTING.md` für Details zum Output Routing System.

---

### Security

```bash
# Secret Key für Sessions/JWT UND für die Verschlüsselung ruhender Geheimnisse (BLE-IRKs)
SECRET_KEY=changeme-in-production-use-strong-random-key
# Frühere SECRET_KEYs, kommasepariert, neuester zuerst — nur während einer Rotation gesetzt
SECRET_KEY_PREVIOUS=

# CORS Origins (kommasepariert oder "*" für Entwicklung)
CORS_ORIGINS=*
CORS_ORIGINS=https://renfield.local,https://admin.local
```

**Defaults:**
- `SECRET_KEY`: `changeme-in-production-use-strong-random-key`
- `SECRET_KEY_PREVIOUS`: `""`
- `CORS_ORIGINS`: `*`

**Hinweis:** In Produktion IMMER durch starken Zufallsschlüssel und spezifische Origins ersetzen!

**SECRET_KEY ist dreifach in Gebrauch:** JWT-Signatur, Fernet-Verschlüsselung ruhender
Geheimnisse (`services/secret_encryption.py`, heute die BLE-IRKs in `user_ble_irks`) und
damit die Handy-Präsenz. **Rotation (seit 2026-09-20, BL-0357):** Verschlüsselt wird immer
mit dem aktuellen Schlüssel, entschlüsselt mit dem aktuellen ODER einem in
`SECRET_KEY_PREVIOUS` gelisteten (`MultiFernet`). Ablauf:

1. `SECRET_KEY=<neu>` und `SECRET_KEY_PREVIOUS=<alt>` setzen und ausrollen (Backend + alle
   Worker). Beide sind **Secret-Schlüssel** (`renfield-secrets`: `secret-key` /
   `secret-key-previous`, letzterer in `k8s/backend.yaml` als `optional: true` referenziert —
   x-ren trägt dieselbe Zeile), nie ConfigMap-Werte: ein alter Signierschlüssel in der
   ConfigMap stünde im Klartext in git. Der Eintrag muss dem früheren `SECRET_KEY` **byte-
   genau** entsprechen (Secrets mit `--from-literal` anlegen; ein `--from-file`-Zeilenumbruch
   wäre Teil des Schlüssels — Einträge werden deshalb gestrippt UND wörtlich geprüft). Alle
   JWT-Sitzungen enden — das ist gewollt. Die gespeicherten IRKs bleiben lesbar.
   Vor Schritt 2 prüfen, dass der Pod den Wert sieht:
   `kubectl -n <ns> exec deploy/backend -c backend -- sh -c 'test -n "$SECRET_KEY_PREVIOUS" && echo ok'`
   — fehlt er (auf xidra erst, wenn die x-ren-Zeile gelandet ist), arbeitet MultiFernet mit
   einem Schlüssel und das Skript bricht in Schritt 2 mit Exit 2 ab (kein Datenverlust).
2. Im Backend-Pod `python bin/rotate_secret_encryption.py --dry-run`, dann `--commit`:
   schreibt jeden noch unter dem alten Schlüssel liegenden Wert neu (nur Zählwerte, eine
   Zeile je Commit; eine währenddessen gelöschte Zeile zählt als `vanished`).
3. `SECRET_KEY_PREVIOUS` leeren und erneut ausrollen.

Mitbetroffen: die Service-JWTs an den Voice-Server (STT/TTS/Meetings) sind mit `SECRET_KEY`
signiert. Der Voice-Server prüft sie per Rückruf an `/api/internal/auth/verify`, hält also
keine Kopie des Schlüssels; nur eine Registry-Zeile mit lokaler Prüfung (`_validate_local`)
müsste denselben neuen Schlüssel erhalten — vor der Rotation die Registry prüfen.

Ohne `SECRET_KEY_PREVIOUS` ist eine Rotation für die gespeicherten Geheimnisse weiterhin
**destruktiv** (jeder Wert muss über den Pairing-Ablauf neu erfasst werden).

**Generierung:**
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(64))"
```

### Trusted Proxies

```bash
# Vertrauenswürdige Reverse-Proxy CIDRs (kommasepariert)
TRUSTED_PROXIES=172.18.0.0/16,127.0.0.1
```

**Default:** `""` (leer = alle Proxies vertraut, `X-Forwarded-For[0]` wird gelesen, rückwärtskompatibel — **spoofbar**)

**Wann setzen:** Hinter einem Reverse Proxy (nginx, Traefik), um die **spoof-sichere** Client-IP-Auflösung zu aktivieren. Ist `TRUSTED_PROXIES` gesetzt, werden `X-Forwarded-For` / `X-Real-IP` nur gelesen, wenn der direkte Peer eine Trusted-Proxy-CIDR ist, und die Client-IP wird durch **Rechts-nach-Links-Durchlauf** der XFF-Kette ermittelt (die rechteste Adresse, die **kein** Trusted Proxy ist) — so kann keine gefälschte XFF-Identität eingeschleust werden.

> **Hinweis (#693):** Der leere Default bleibt bewusst rückwärtskompatibel (liest `X-Forwarded-For[0]`), damit per-Client-Limiting hinter einem Proxy out-of-the-box funktioniert — ein Umschalten auf die direkte Socket-IP würde alle Clients in den einen IP-Bucket des Proxys zusammenfallen lassen (cluster-weiter Rate-Limit-DoS). Die Härtung ist opt-in über `TRUSTED_PROXIES` (z. B. beim Auth-on-Cutover).

### REST API Rate Limiting

```bash
# Rate Limiting aktivieren
API_RATE_LIMIT_ENABLED=true

# Limits pro Endpoint-Gruppe
API_RATE_LIMIT_DEFAULT=100/minute
API_RATE_LIMIT_AUTH=10/minute
API_RATE_LIMIT_VOICE=30/minute
API_RATE_LIMIT_CHAT=60/minute
API_RATE_LIMIT_ADMIN=200/minute
API_RATE_LIMIT_INGEST=1200/minute     # folder-/email-ingest PUSH-Routen (token-auth, MCP-Semaphor bändigt Durchsatz)

# Storage-Backend des Rate-Limiters (slowapi/limits-URI)
API_RATE_LIMIT_STORAGE_URI=memory://  # per-Pod; für per-Cluster: ${REDIS_URL}
API_RATE_LIMIT_STORAGE_TIMEOUT_SECONDS=0.5  # Socket-Zeitgrenze einer Redis-Ablage (Verbinden + Lesen)
```

**`API_RATE_LIMIT_STORAGE_URI`** (Default `memory://`): Zähler sind standardmäßig
pro Pod. Ein Multi-Replica-Deployment zählt zu niedrig (jeder Pod limitiert
eigenständig) — auf die Redis-URL setzen (z. B. `redis://redis:6379`) für
geteiltes **per-Cluster**-Limiting, sobald mehr als ein Backend-Pod läuft.

**Redis-Ausfall (#1797):** Ist die Redis-Ablage nicht erreichbar, zählt der
Limiter pro Pod im Speicher weiter und prüft Redis mit wachsendem Abstand erneut;
eine Anfrage endet dabei nie in einer 500. slowapi prüft die Limits synchron auf
der Event-Loop — **`API_RATE_LIMIT_STORAGE_TIMEOUT_SECONDS`** (Default `0.5`)
begrenzt, wie lange eine solche Prüfung alle Anfragen anhält. Gilt nur für eine
Redis-URI.

### Account Lockout (Login)

```bash
LOGIN_LOCKOUT_ENABLED=true                 # Anmeldesperre nach wiederholten Fehlversuchen
LOGIN_LOCKOUT_MAX_ATTEMPTS=5               # Fehlversuche von EINER Client-IP im Fenster → Sperre für (Username, IP)
LOGIN_LOCKOUT_USERNAME_MAX_ATTEMPTS=25     # Fehlversuche von BELIEBIGEN IPs im Fenster → Username-Sperre (Backstop; muss >= MAX_ATTEMPTS sein, sonst Boot-Fehler)
LOGIN_LOCKOUT_WINDOW_SECONDS=900           # rollierendes Fehler-Fenster
LOGIN_LOCKOUT_DURATION_SECONDS=900         # Sperrdauer nach Auslösung
```

Ergänzt das per-IP-Rate-Limit. Seit 2026-09-20 (BL-0125) zwei Sperrbereiche:
**(Username, Client-IP)** als primäre Sperre — wer einen Benutzernamen kennt,
sperrt damit nur die eigene Adresse aus, nicht den Eigentümer an einer anderen —
und ein **Username-weiter Backstop** mit höherer Schwelle, der verteiltes
Durchprobieren über wechselnde IPs weiter stoppt. **Der IP-Bereich ist nur aktiv,
wenn `TRUSTED_PROXIES` gesetzt ist** (die fälschungssichere XFF-Auswertung von
`get_client_ip`); ohne vertrauenswürdige Proxys bleibt die Sperre Username-weit
bei `LOGIN_LOCKOUT_MAX_ATTEMPTS`, weil ein Client sonst per gefälschtem
`X-Forwarded-For` die IP-Sperre umgehen oder den Eigentümer aussperren könnte.
Redis-basiert
(`services/login_lockout.py`), **fail-OPEN** bei Redis-Ausfall (ein Ausfall darf
nicht den ganzen Haushalt aussperren). Eine gesperrte Anmeldung liefert dasselbe
opake 401 wie falsche Zugangsdaten (kein Enumerations-Oracle); sichtbar nur über
Log + `renfield_login_failure_total{reason="locked_out"}`. **Entsperren:**
`POST /api/users/{id}/unlock` (`users.manage`) löscht alle Sperren und Zähler
einer Person; `GET /api/users` liefert `locked_out`, die Benutzerseite zeigt
Abzeichen + Knopf. Die Aktion wird mit Akteur und Ziel auf WARNING geloggt.

`API_RATE_LIMIT_INGEST` gilt für die `/document`-Push-Routen von folder- und
email-ingest. Diese werden vom vertrauenswürdigen, Bearer-authentifizierten MCP
(eine IP) getroffen, dessen eigenes Push-Concurrency-Semaphor der eigentliche
Durchsatz-Regler ist — nicht das für ungetrusteten User-API-Missbrauch gedachte
`API_RATE_LIMIT_DEFAULT`. Seit die Paperless-Ablage entkoppelt ist (Design Z) kehrt
der Push in ms zurück, ein Watch-Folder-Backlog burstet also weit über 100/min und
lief in 429 (der Drain blieb stehen). Das großzügige Ceiling lässt das Semaphor den
legitimen Durchsatz steuern und deckelt trotzdem einen geleakten Token.

### Circuit Breaker

```bash
# Aufeinanderfolgende Fehler bis Circuit öffnet
CB_FAILURE_THRESHOLD=3

# Recovery-Timeouts (Sekunden)
CB_LLM_RECOVERY_TIMEOUT=30.0
CB_AGENT_RECOVERY_TIMEOUT=60.0
```

**States:** `CLOSED` (normal) → `OPEN` (reject fast) → `HALF_OPEN` (testing recovery)

### Embeddings

```bash
# Embedding-Vektor-Dimension (muss zum Modell passen)
EMBEDDING_DIMENSION=768
```

**Default:** `768` (Code-Default, passend für `nomic-embed-text`). Produktion nutzt `2560` für `qwen3-embedding:4b` — siehe `k8s/configmap.yaml`. Bei Modellwechsel muss der Vektor-Index neu angelegt werden.

```bash
# Eigener OpenAI-kompatibler Embedding-Endpoint (llama-server mit --embedding).
# Gesetzt => Embeddings gehen dorthin statt an Ollama.
# LLM_OPENAI_EMBED_BASE_URL=http://<host>:<port>/v1
LLM_OPENAI_EMBED_MODEL=qwen3-embedding   # Modellname am Embedding-Endpoint
```

**Defaults:** `LLM_OPENAI_EMBED_BASE_URL`: leer (Ollama) · `LLM_OPENAI_EMBED_MODEL`: `qwen3-embedding`

---

### Deployment-Posture (`RENFIELD_ENV`)

```bash
# Deployment-Marker: development (Default) | dev | test | staging | production | prod
RENFIELD_ENV=development
```

Jetzt ein **getracktes Settings-Feld** (#697, vorher nur via `os.getenv` gelesen), damit es introspektierbar/dokumentiert ist und in der ConfigMap neben den übrigen Posture-Keys gesetzt werden kann. Ein Real-Deployment-Wert (`production`/`prod`/`staging`) **scharfschaltet die JWT-Key-Boot-Sperre** auch bei ausgeschalteter Auth (#692) — vorher einen starken `SECRET_KEY` (>= 32 Zeichen) bereitstellen, sonst bootet das Backend nicht.

**Konsistenz-Assertion (#697, `assert_auth_config_consistency`):**
- **HARTER Boot-Fehler:** ein noch gesetztes `WS_AUTH_ENABLED`, das `AUTH_ENABLED` **widerspricht**. Das Flag ist entfallen (die WebSocket-Oberfläche folgt `AUTH_ENABLED`); ein übereinstimmender Rest-Schlüssel erzeugt nur eine Deprecation-Warnung. Siehe [Entfallen: `WS_AUTH_ENABLED`](#entfallen-ws_auth_enabled-veraltet-übergangsfrist).
- **HARTER Boot-Fehler (Cookie-Session):** `AUTH_COOKIE_ENABLED=true` mit (a) `CORS_ORIGINS='*'` (credentialed CORS unmöglich → Cookies würden nicht gesendet, und die WS-CSWSH-Origin-Allowlist wäre umgangen), (b) `AUTH_ENABLED=false` (Cookie-Session ohne Auth sinnlos), oder (c) `COOKIE_SECURE=false` auf `RENFIELD_ENV=production/prod/staging` (Session-Cookie über Klartext-HTTP).
- **HARTER Boot-Fehler (Selbstregistrierung, 2026-09-20):** `RENFIELD_ENV=production|prod|staging` mit `AUTH_ENABLED=true` und **nicht gesetztem** `ALLOW_REGISTRATION` — der Code-Default `true` würde die Anmeldung für jedermann öffnen; eine authentifizierte Produktionsinstanz muss den Wert ausdrücklich setzen (`false`, oder `true`, wenn öffentliche Registrierung gewollt ist). Ein per ConfigMap/`.env` gesetzter Wert zählt als gesetzt. Auth-off und Entwicklung sind nicht betroffen.
- **WARN (nicht fatal):** `AUTH_ENABLED=true` mit `CORS_ORIGINS='*'` (nur wenn Cookie-Mode AUS — mit Cookies ist es ein harter Fehler); `RENFIELD_ENV=production` mit `ALLOW_REGISTRATION=true` (ausdrücklich gesetzt — oder geerbt bei auth-off, wo es folgenlos ist).
- Bei der aktuellen Auth-off-Posture (alles false) greift nichts — byte-identisch.

### Authentication (RPBAC)

```bash
# Authentifizierung aktivieren (Standard: deaktiviert für Entwicklung)
AUTH_ENABLED=false

# JWT Token Gültigkeitsdauer
ACCESS_TOKEN_EXPIRE_MINUTES=1440       # 24 Stunden
REFRESH_TOKEN_EXPIRE_DAYS=30

# === JWT HttpOnly-Cookie-Session (XSS-Token-Diebstahl-Härtung) ===
# Master-Switch. AUS (Default) → byte-identisch zum localStorage-Bearer-Modell
# (keine Cookies, Token-Reader fällt auf den Authorization-Header zurück, CSRF-
# Middleware no-op). AN → die Token-Issuer setzen ZUSÄTZLICH HttpOnly-Cookies
# (denselben JWT wie der Body), der Reader bevorzugt das Cookie, und CSRF wird
# auf cookie-authentifizierten mutierenden Requests erzwungen. Der Bearer-/Reva-
# Fragment-/voice-server-Pfad läuft weiter (Dual-Read). VORAUSSETZUNG (Validator
# harter Boot-Fehler): gepinnte CORS_ORIGINS (kein '*') + AUTH_ENABLED=true +
# COOKIE_SECURE=true (in prod/staging). Voll reversibel per Flag.
AUTH_COOKIE_ENABLED=false
AUTH_COOKIE_NAME=renfield_access        # HttpOnly Access-Cookie, Path=/
REFRESH_COOKIE_NAME=renfield_refresh    # HttpOnly Refresh-Cookie, Path=/api/auth/refresh
CSRF_COOKIE_NAME=renfield_csrf          # JS-lesbares Double-Submit-Token
COOKIE_SECURE=true                      # Secure-Flag (nur HTTPS)
COOKIE_SAMESITE=lax                     # lax = OIDC-Redirect + <a>-Downloads funktionieren weiter
# COOKIE_DOMAIN=                        # leer = host-only (empfohlen)

# Passwort-Policy
PASSWORD_MIN_LENGTH=8

# Registrierung erlauben
ALLOW_REGISTRATION=true

# Standard-Admin Zugangsdaten (nur beim ersten Start verwendet)
DEFAULT_ADMIN_USERNAME=admin
DEFAULT_ADMIN_PASSWORD=changeme

# Voice Authentication
VOICE_AUTH_ENABLED=false
VOICE_AUTH_MIN_CONFIDENCE=0.7
VOICE_SECOND_FACTOR_TTL_SECONDS=180
# 🛑 Die Stimme ist seit dem 2026-09-27 ein ZUSATZfaktor, kein eigener
# Anmeldeweg. `/auth/login` gibt für ein Konto mit `users.voice_second_factor_enabled`
# keine Token, sondern ein Einmalticket; `/auth/voice` löst es ein, prüft 1:1 gegen
# das verknüpfte Profil und prägt erst dann die Token. Zwei Dinge sind dafür nötig:
# dieses Flag UND die Einwilligung je Person in der Spalte.
#
# `VOICE_AUTH_ENABLED=false` lässt die Hürde RUHEN — auch für Konten mit gesetzter
# Spalte. Das ist Absicht: ohne Sprachweg könnte niemand das Ticket einlösen, und
# das Konto wäre ausgesperrt.
#
# 🛑 Dasselbe gilt für JEDE fehlende Vorbedingung, nicht nur für dieses Flag:
# `SPEAKER_RECOGNITION_ENABLED=false`, ein entzogenes Sprecherprofil oder ein Profil
# ohne Einbettungen lassen die Hürde ebenfalls ruhen (mit WARNING im Protokoll). Die
# Prüfung liegt an EINER Stelle, `services/voice_factor_preconditions` — vorher stellte
# die Anmeldung die Hürde auf eine Bedingung und `/auth/voice` räumte sie auf fünf ab,
# und jede Lücke dazwischen war eine Aussperrung. Die Einwilligung bleibt dabei
# gespeichert und greift von selbst wieder, sobald die Vorbedingung zurück ist.
#
# `SPEAKER_RECOGNITION_MIN_DURATION_S` gilt seither AUCH für den Anmeldepfad: geprüft
# wird die vom voice-server gemessene Dauer, nicht die der Maske.
#
# Beide Schalter erscheinen in `GET /api/config/features`, damit die Benutzerliste
# „scharf" von „ruht" unterscheiden kann. Sie verraten nur, ob ein Weg offen ist.
#
# `VOICE_SECOND_FACTOR_TTL_SECONDS` ist die Lebensdauer des Tickets. Kurz halten: es
# überbrückt nur die Sekunden zwischen Passworteingabe und Aufnahme, und ein
# längeres Fenster macht ein abgefangenes Ticket wertvoller.
#
# Was bleibt: eine Tonaufnahme kann den Faktor täuschen, es gibt keine
# Lebendigkeitsprüfung. Als erster Faktor war das die ganze Tür (und die Route war
# bis 2026-09-27 ohnehin unbenutzbar — falsche Aufrufsignatur, `TypeError` bei
# jedem Versuch). Als zweiter braucht ein Angreifer zusätzlich das Passwort.
# Es gibt KEINEN Rückfall auf Passwort allein; Wiederherstellung ist ein
# Administrator, der die Spalte abschaltet.

# === Pluggable auth provider registry (ebongard/renfield#591) ===
# Per-provider credential-walk timeout; a provider exceeding this is
# skipped fail-open (WARNING + auth_provider_unreachable_total counter).
AUTH_PROVIDER_TIMEOUT_SECONDS=10.0

# Shared secret gating POST /api/internal/auth/verify (login audit). Der Endpoint
# ist über den /api-Ingress-Prefix von außen erreichbar; ohne Gate ist er ein
# unauth. Token-Validity-Oracle + Claims-Leak. Gesetzt → verlangt einen
# passenden X-Verify-Secret-Header VOR jeder Token-Arbeit (externe Aufrufer ohne
# Secret → 401). ZWEISEITIG: Der Shared-Voice-Server sendet den Header NUR, wenn
# sein passendes Per-Client-Secret gesetzt ist (auth_callback_secret bzw. das
# verify_secret der Registry-Zeile) — nicht unbedingt. Diesen Wert im Backend zu
# setzen, ohne denselben Wert voice-server-seitig zu setzen, 401t jeden Verify
# und bricht die Voice-Auth dieses Clients. local-Mode-Voice-Server rufen den
# Endpoint nie auf (JWT offline) → dort gefahrlos. Auf Instanzen ohne Voice-
# Server 401t das schlicht alle (nicht existenten) Aufrufer. Leer =
# unauthenticated (Legacy). In renfield-env-private.
# INTERNAL_AUTH_VERIFY_SECRET=

# Lokaler Passwort-Provider `db` (bcrypt gegen die users-Tabelle, #1345).
# Default an → unverändert. Aus → LDAP ist die Autorität für Zugangsdaten: ein
# (auch veraltetes) lokales Passwort meldet nicht mehr an. Aus verlangt ein
# vollständig konfiguriertes LDAP (LDAP_AUTH_ENABLED=true, LDAP_URL,
# LDAP_AUTH_USER_BASE_DN), sonst Boot-Abbruch; und einen post_authenticate-
# Konsumenten (Identitäts-Plugin), der das LDAP-Ergebnis einem Renfield-Nutzer
# zuordnet — fehlt er (oder das Paket ldap3) nach dem Plugin-Laden, bricht der
# Start ebenfalls ab. Bei aus legt der Erststart KEINEN lokalen Default-Admin an
# (WARNING im Log). Sitzungen aus der Zeit davor enden mit dem Umlegen von selbst:
# bei aus wird jedes Token (Zugriff, Refresh, WebSocket) abgewiesen, das nicht
# den Anspruch `nodb` trägt, den nur Token aus der db-aus-Zeit bekommen — kein
# Abmelde-Schritt nötig. Geräte-Konten (Kiosk) melden sich mit lokalem Passwort
# an und brauchen dann einen Verzeichnis-Eintrag.
DB_AUTH_ENABLED=true

# LDAP credential provider (authn only — no group→role mapping yet).
# Default off → DB-only behavior unchanged.
LDAP_AUTH_ENABLED=false
LDAP_URL=                              # nur ldaps://host:636 — ldap:// bricht den Boot ab (kein StartTLS, #1345)
# Das Server-Zertifikat wird IMMER geprüft (Kette + Hostname; ldaps:// allein
# schützt nicht vor einem Mann in der Mitte). CA-Bündel (PEM) für eine eigene
# CA; leer = System-CA-Speicher. Gesetzt, aber keine Datei → Boot-Abbruch.
LDAP_CA_CERT_FILE=
LDAP_BIND_DN=                          # service account DN for the user search
LDAP_BIND_PASSWORD=
LDAP_AUTH_USER_BASE_DN=                # subtree searched for the user
LDAP_AUTH_USER_FILTER=(uid={username}) # {username} is substituted (RFC4515-escaped)
LDAP_CONNECT_TIMEOUT=5
LDAP_RECEIVE_TIMEOUT=10

# Social redirect providers — all ship disabled; enabling is config-only
# (no redeploy), off the credential critical path.
# Ablauf (#1344): POST /api/auth/sso/start (JSON {provider, code_challenge,
# state}, Antwort {authorize_url}; ein fremder Seitenaufruf kann ihn nicht
# auslösen) → Anbieter → /api/auth/sso/callback/<provider> (GET; Apple per POST) → einmaliger
# Hand-off-Code → POST /api/auth/sso/exchange. `state` und der PKCE-Verifier
# des Anbieter-Wegs entstehen auf dem Server, liegen einmalig in Redis
# (GETDEL) und sind per HttpOnly-Cookie an den Browser gebunden; jeder
# Fehlschlag am Callback ist dasselbe opake 400. Ein Anbieter zählt erst als
# vorhanden, wenn ALLE seine Werte gesetzt sind (sonst 404). Ein eingeschalteter
# Anbieter verlangt SSO_HANDOFF_ENABLED=true (sonst Boot-Abbruch). Die Identität
# löst wie beim Passwort-Login `post_authenticate` auf — ohne Konsumenten wird
# jeder Anbieter-Login abgewiesen. Ein Konto mit Stimme als zweitem Faktor kann
# sich so NICHT anmelden. Die Redirect-URI ist .../api/auth/sso/callback/<provider>.
# Lebensdauer eines begonnenen Anbieter-Logins (Zeit am Zustimmungs-Bildschirm):
OAUTH_STATE_TTL_SECONDS=600
# Login-Seite: Passwortformular direkt zeigen (visible) oder hinter dem Link
# „Ohne Firmenkonto anmelden" (collapsed). Gilt nur, solange mindestens ein
# Anbieter-Knopf angeboten wird; ohne Anbieter ist das Formular immer sichtbar.
# Es wird nie entfernt (Notzugang).
LOGIN_PASSWORD_FORM=visible
OAUTH_GOOGLE_ENABLED=false
OAUTH_GOOGLE_CLIENT_ID=
OAUTH_GOOGLE_CLIENT_SECRET=
OAUTH_GOOGLE_REDIRECT_URI=
OAUTH_GITHUB_ENABLED=false
OAUTH_GITHUB_CLIENT_ID=
OAUTH_GITHUB_CLIENT_SECRET=
OAUTH_GITHUB_REDIRECT_URI=
OAUTH_APPLE_ENABLED=false
OAUTH_APPLE_CLIENT_ID=                 # Apple Services ID; Apple dokumentiert kein PKCE — die Bindung trägt dort der Server-`state`
OAUTH_APPLE_TEAM_ID=
OAUTH_APPLE_KEY_ID=
OAUTH_APPLE_PRIVATE_KEY=
OAUTH_APPLE_REDIRECT_URI=

# SSO-Token-Hand-off (Reva → Renfield) — one-time authorization code + PKCE.
# Ersetzt das URL-Fragment-Hand-off (#access_token=, OAuth-Implicit-Flow, Token
# in der URL). Dark by default; der Legacy-Fragment-Handler bleibt, bis der
# Emitter (Reva) auf ?code= migriert ist. Aktiviert POST /api/auth/sso/exchange
# (404 wenn aus). Design: docs/design/sso-token-handoff-hardening.md.
SSO_HANDOFF_ENABLED=false
SSO_HANDOFF_TTL_SECONDS=60       # Lebensdauer des einmaligen Codes

# Frontend-Build-Flag (Vite, VITE_*). Der Legacy-OIDC-Fragment-Handler in
# main.tsx (#access_token=<JWT> → localStorage) ist eine Token-Injection-Senke.
# Bis der Emitter (Reva) auf ?code= migriert ist, bleibt er AKTIV (Default an),
# akzeptiert aber nur noch ein strukturell gültiges, nicht abgelaufenes
# access-JWT und entfernt das Fragment immer aus der URL. Nach dem Cutover:
# VITE_SSO_LEGACY_FRAGMENT=false setzen (Kill-Switch) und den Handler entfernen.
VITE_SSO_LEGACY_FRAGMENT=true
```

**Defaults:**
- `AUTH_ENABLED`: `false` (für einfache Entwicklung)
- `ACCESS_TOKEN_EXPIRE_MINUTES`: `1440` (24 Stunden)
- `REFRESH_TOKEN_EXPIRE_DAYS`: `30`
- `PASSWORD_MIN_LENGTH`: `8`
- `ALLOW_REGISTRATION`: `true` (auf einer auth-on Produktions-/Staging-Instanz muss der Wert ausdrücklich gesetzt sein, sonst Boot-Fehler)
- `DEFAULT_ADMIN_USERNAME`: `admin`
- `DEFAULT_ADMIN_PASSWORD`: `changeme` — nur das Backend (API-Prozess) braucht es; die Worker bekommen es nicht und warnen deshalb auch nicht. Steht es in Produktion noch auf dem Platzhalter, warnt der Backend-Start „INSECURE DEFAULT(S) IN USE“.
- `VOICE_AUTH_ENABLED`: `false`
- `VOICE_AUTH_MIN_CONFIDENCE`: `0.7` · `VOICE_SECOND_FACTOR_TTL_SECONDS`: `180` (Zusatzfaktor, s. oben)
- `AUTH_PROVIDER_TIMEOUT_SECONDS`: `10.0`
- `DB_AUTH_ENABLED`: `true` (aus nur mit vollständigem LDAP + Identitäts-Konsument, sonst Boot-Abbruch) · `LDAP_CA_CERT_FILE`: leer (System-CA-Speicher)
- `LDAP_AUTH_ENABLED`: `false` · `LDAP_AUTH_USER_FILTER`: `(uid={username})` · `LDAP_CONNECT_TIMEOUT`: `5` · `LDAP_RECEIVE_TIMEOUT`: `10`
- `OAUTH_{GOOGLE,GITHUB,APPLE}_ENABLED`: `false` (all social providers disabled by default — enabling is a config-only change)
- `LOGIN_PASSWORD_FORM`: `visible` (`collapsed` wirkt nur mit mindestens einem nutzbaren Anbieter)
- `SSO_HANDOFF_ENABLED`: `false` (dark bis der Reva-Emitter auf `?code=` cutovert; Legacy-Fragment-Handler bleibt bis dahin)
- `SSO_HANDOFF_TTL_SECONDS`: `60`
- `VITE_SSO_LEGACY_FRAGMENT`: `true` (Build-Flag; Legacy-`#access_token=`-Handler aktiv bis zum `?code=`-Cutover, dann auf `false` und entfernen)

**Produktion:**
```bash
# EMPFOHLEN für Produktion:
AUTH_ENABLED=true
SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(64))")
DEFAULT_ADMIN_PASSWORD=starkes-zufalls-passwort
ALLOW_REGISTRATION=false  # Nur Admin erstellt Benutzer
```

**Hinweis:** Beim ersten Start wird automatisch ein Admin-Benutzer erstellt, wenn noch keine Benutzer existieren. Das Passwort MUSS in Produktion geändert werden!

**Voice Authentication:**
- Ermöglicht Login per Stimmerkennung
- Sprecher muss mit einem User-Account verknüpft sein
- Confidence-Threshold verhindert falsche Identifikation

**Dokumentation:** Siehe `ACCESS_CONTROL.md` für Details zum Berechtigungssystem.

---

### WebSocket Security

```bash
# WebSocket-Authentifizierung hat KEINEN eigenen Schalter mehr — sie folgt
# AUTH_ENABLED (siehe „Entfallen: WS_AUTH_ENABLED" weiter unten).

# Token-Gültigkeitsdauer in Minuten (Geräte-Token-Store)
WS_TOKEN_EXPIRE_MINUTES=60

# Lebensdauer des kurzlebigen, WS-scoped Access-JWT, das der Browser von
# POST /api/ws/token holt und als ?token= an die WebSocket-URL hängt
# (Security-Audit M2, Backend-Groundwork). Bewusst winzig: lange genug zum
# Öffnen des Sockets, viel zu kurz, um aus einem Proxy-Access-Log geerntet
# nützlich zu sein. get_current_user LEHNT einen scope="ws"-Token auf der REST-
# API AB. Ein Reconnect holt einen frischen. (Der Browser-Client-Wechsel auf
# diesen Token ist M2-frontend — noch nicht verdrahtet.)
WS_JWT_EXPIRE_SECONDS=90

# Rate Limiting aktivieren
WS_RATE_LIMIT_ENABLED=true

# Maximale Messages pro Sekunde/Minute (Audio-Streaming sendet ~12.5 Chunks/Sek.)
WS_RATE_LIMIT_PER_SECOND=50
WS_RATE_LIMIT_PER_MINUTE=1000

# Maximale WebSocket-Verbindungen pro IP
WS_MAX_CONNECTIONS_PER_IP=10

# Maximale Message-Größe in Bytes (Standard: 1MB)
WS_MAX_MESSAGE_SIZE=1000000

# Maximale Audio-Buffer-Größe pro Session in Bytes (Standard: 10MB)
WS_MAX_AUDIO_BUFFER_SIZE=10000000

# WebSocket Protokoll-Version
WS_PROTOCOL_VERSION=1.0
```

**Defaults:**
- `WS_TOKEN_EXPIRE_MINUTES`: `60`
- `WS_JWT_EXPIRE_SECONDS`: `90`
- `WS_RATE_LIMIT_ENABLED`: `true`
- `WS_RATE_LIMIT_PER_SECOND`: `50` (Audio-Streaming benötigt ~12.5/Sek.; Audio-Frames eines laufenden Satelliten-Zuges unterliegen nur dem Minutenbudget, `audio_end` kommt immer durch — #1284, siehe `docs/SECURITY.md`)
- `WS_RATE_LIMIT_PER_MINUTE`: `1000`
- `WS_MAX_CONNECTIONS_PER_IP`: `10`
- `WS_MAX_MESSAGE_SIZE`: `1000000` (1MB)
- `WS_MAX_AUDIO_BUFFER_SIZE`: `10000000` (10MB)
- `WS_PROTOCOL_VERSION`: `1.0`

**Produktion:**
```bash
# EMPFOHLEN für Produktion:
AUTH_ENABLED=true                 # deckt REST *und* WebSocket ab
CORS_ORIGINS=https://yourdomain.com
```

**Token-Generierung (wenn AUTH_ENABLED=true):**
```bash
# Token für ein Gerät anfordern
curl -X POST "http://localhost:8000/api/ws/token?device_id=my-device&device_type=web_browser"
```

**WebSocket-Verbindung mit Token:**
```javascript
// JavaScript
const ws = new WebSocket(`ws://localhost:8000/ws?token=${token}`);
```

### Entfallen: `WS_AUTH_ENABLED` (veraltet, Übergangsfrist)

`WS_AUTH_ENABLED` war nie eine eigene Entscheidung: `assert_auth_config_consistency`
verweigerte den Start bei `AUTH_ENABLED=true` + `WS_AUTH_ENABLED=false`, also waren
nur beide-an und beide-aus erreichbar. Das zweite Flag trug damit keinerlei
Information, sah aber wie ein separat setzbares Sicherheitsmerkmal aus. Die
WebSocket-Oberfläche folgt jetzt `AUTH_ENABLED`; jede Lesestelle im Code liest
`settings.auth_enabled`.

**Übergangsverhalten** (beide Live-Instanzen setzen den Schlüssel noch, und ihre
ConfigMaps liegen in zwei verschiedenen Repos):

| `WS_AUTH_ENABLED` | Verhalten |
|---|---|
| nicht gesetzt | Normalfall — alles leitet sich aus `AUTH_ENABLED` ab |
| gleicher Wert wie `AUTH_ENABLED` | EINE Deprecation-Warnung im Log, Start unverändert |
| anderer Wert als `AUTH_ENABLED` | **HARTER Boot-Fehler** — die Absicht ist mehrdeutig; es wird nicht stillschweigend eine Seite gewählt |

**Entfernungspfad:** Schlüssel aus `k8s/configmap.yaml` (erledigt), aus der
xidra-ConfigMap im `x-ren`-Repo und aus allen `.env`-Dateien entfernen. Sobald keine
Instanz die Deprecation-Warnung mehr loggt, das Feld `ws_auth_enabled_legacy` samt
Validator-Zweig in `utils/config.py` streichen.

### `WS_REQUIRE_SCOPED_QUERY_TOKEN` (Security-Audit #1116, Befund A)

Erzwingt serverseitig, dass ein Token **im URL-Query-String** ein kurzlebiges
`scope:ws`-Token ist. Ohne das Flag akzeptiert `authenticate_websocket` jedes
`type:access`-JWT auf `?token=` — die Eigenschaft "nur kurzlebige Scope-Tokens
stehen in URLs" ist dann reine Frontend-Disziplin, und genau so blieb der
Voice-Pfad unbemerkt. Ein URL-Token landet in Proxy-Access-Logs, im
Browser-Verlauf und in `Referer`-Headern.

| Wert | Verhalten |
|---|---|
| `false` (Default) | Byte-identisch zu vorher. Ein ungescoptes Access-JWT aus der URL wird **akzeptiert**, aber mit einer WARNING protokolliert — so werden die verbliebenen Aufrufer sichtbar, bevor etwas bricht. |
| `true` | Ein Query-String-Token **muss** `scope == "ws"` tragen. Vollwertige Access-JWTs funktionieren dann nur noch über `Authorization: Bearer` oder das Auth-Cookie. |

Der Header- und der Cookie-Pfad sind unberührt: dieselbe Anmeldung funktioniert
weiter, nur der Transportweg, der sie preisgibt, wird geschlossen.

**Reihenfolge beim Ausrollen** (wie bei der Satelliten-Enrollment-Leiter):

1. Deployen mit `false`, Logs auf die Soak-WARNING beobachten.
2. Jeden gemeldeten Aufrufer auf Header, Cookie oder ein `POST /api/ws/token`
   gemintetes `scope:ws`-Token umstellen.
3. Erst wenn die WARNING über einen vollen Deploy-Zyklus stumm bleibt, auf
   `true` flippen.

**Stand der Instanzen (#1343):** Haushalt und xidra setzen `true` in ihrer
ConfigMap (`k8s/configmap.yaml`, `x-ren/k8s/configmap.yaml`). Vor dem Umlegen
gemessen: Soak-WARNING über einen vollen Deploy-Zyklus auf beiden Instanzen 0
(2026-11-03); alle Browser-Sockets (Chat, `/ws/user`, Kiosk, Gerät) holen ihr
Token über `POST /api/ws/token`. Der Code-Default bleibt `false`.

**Voice-Server — nicht betroffen, aber eigener Schritt:** Das Flag gilt nur für
renfields eigene `/ws/*`. Der Voice-Server prüft im Modus `registry` über
`/internal/auth/verify`, das dieses Flag nicht liest; im Modus `local` prüft
`voice_server/auth.py::_validate_local` weder `type` noch `scope`. Einen Scope
auch dort zu verlangen ist ein eigener Schritt im Voice-Server-Code und gatet
das Umlegen hier nicht.

---

### Föderation: Identitätsschlüssel, Tiefe, Ratenlimits

```bash
# Ed25519-Identitätsschlüssel dieser Instanz. MUSS auf persistentem Speicher liegen:
# der Default ist flüchtiges Container-Dateisystem, der Schlüssel entstünde bei jedem
# Neustart neu und jede Kopplung bräche.
FEDERATION_IDENTITY_KEY_PATH=/app/secrets/federation_identity_key
# Nur-lesend gemounteter Schlüssel (Secret `federation-identity`); existiert die Datei,
# wird sie bevorzugt. Leer = kein Mount.
FEDERATION_IDENTITY_PERSISTED_KEY_PATH=
# Boot-Abbruch, wenn der Schlüssel frisch erzeugt statt geladen wurde. Auf jeder
# koppelnden Instanz einschalten.
FEDERATION_REQUIRE_PERSISTENT_IDENTITY=false

FEDERATION_MAX_DEPTH=3                    # Hops einer Anfrage (1 = nur direkt; 1–10)
FEDERATION_ASKER_RATE_PER_MINUTE=60       # ausgehende Anfragen je gekoppeltem Peer (1–600)
FEDERATION_RESPONDER_RATE_PER_MINUTE=30   # eingehende Anfragen je Absender-Schlüssel (1–600)
FEDERATION_PENDING_USE_REDIS=false        # offene Anfragen + Nonce-Dedupe in Redis (für mehrere Worker)
```

Design: `docs/design/federation-identity-mapping.md`.

### Föderation: Aufbewahrung der Widerrufs-Einträge

```bash
# Days a federation revocation record is kept (#1558)
FEDERATION_REVOCATION_RETENTION_DAYS=730
```

**Default:** `730` (2 Jahre), erlaubt 30–3650. Ein Widerrufs-Eintrag (`federation_query_log`, `direction='revoke'`: wer eine Kopplung oder Personen-Verknüpfung beendet hat, nur Kennungen) wird danach von der Audit-Bereinigung gelöscht. Anfrage-Zeilen behalten ihre eigenen 90 Tage. Siehe `docs/FEDERATION_PAIRING.md` (§3b).

### Föderation: Kopplungen für alle Konten sichtbar

```bash
# Jedes Konto SIEHT die aktiven Kopplungen der Instanz
# Default: false
FEDERATION_PEERS_VISIBLE_TO_ALL=false
```

Jedes lokale Konto kann jede aktive Kopplung **benutzen** — die Fragerseite
schlägt den Peer nur über seine Kennung nach, ohne Eigentümerprüfung
(`services/mcp_client.py`). Die Liste unter `/settings/circles/peers` zeigte
eine Kopplung aber nur dem Konto, das sie eingerichtet hat. Das Flag hebt
diese Lücke zwischen Benutzen und Sehen auf; am Benutzen ändert es nichts.

- **Aus (Standard):** `GET /api/federation/peers` liefert nur die eigenen
  Kopplungen, `DELETE /api/federation/peers/{id}` ist dem Eigentümer
  vorbehalten. Die Antwort ist byte-identisch zum Stand vor dem Flag.
- **An:** die Liste trägt alle nicht widerrufenen Kopplungen der Instanz,
  je Zeile zusätzlich `owned_by_me`, `paired_by` (Anzeigename des
  einrichtenden Kontos), `linked` (das **aufrufende** Konto fragt dort als
  verknüpfte Person) und `can_revoke`. Widerrufen darf neben dem Eigentümer
  ein Konto mit der Berechtigung `admin`; alle anderen erhalten weiterhin
  dasselbe 404 wie bei einer unbekannten Kennung.

Was ein fremdes Konto NICHT erhält: `remote_user_id` (leer) und jede Angabe
über die Personenverknüpfungen anderer — `GET /api/federation/links/mine`
bleibt je Konto. Den öffentlichen Schlüssel der Gegenseite (`remote_pubkey`)
erhält es; er ist öffentlich und berechtigt zu nichts.

`linked` folgt dem, was die Fragerseite tatsächlich sendet: bei
`FEDERATION_IDENTITY_LINKS_ENABLED=false` ist es immer `false`, auch wenn
eine Verknüpfungszeile existiert.

### Föderation: Name der Instanz

```bash
# Der Name, unter dem DIESE Instanz bei ihren Gegenstellen erscheint
# Default: leer
FEDERATION_INSTANCE_NAME=
```

Eine Kopplung trug bisher nur den Namen der **Person**, die gekoppelt hat.
Gehören beide Instanzen derselben Person, zeigte jede Seite die andere unter
diesem Personennamen. Der Instanzname steht jetzt davor: „Instance B · alex“.

- **Was gesendet wird:** `FEDERATION_INSTANCE_NAME`; ist er leer, der Host aus
  `FEDERATION_ADVERTISED_URL`; ist auch der leer, nichts. Nie der Name einer
  Person.
- **Womit:** als eigens signierter Anhang (`instance_name` +
  `instance_name_signature`) am Kopplungsangebot, an der Kopplungsantwort, an
  jeder Anfrage und an jeder Erreichbarkeitsprüfung. Bestehende Kopplungen
  lernen den Namen also mit dem nächsten Austausch, ohne neu zu koppeln; eine
  Gegenstelle auf älterem Stand ignoriert den Anhang.
- **Was die Gegenseite damit tut:** sie speichert ihn nur von einem
  authentifizierten, nicht widerrufenen Peer und nur bei gültiger Signatur
  (`peer_users.remote_instance_name`). Er ist **Anzeigetext**: nie Kennung, nie
  Suchschlüssel, nie Teil des Servernamens (`peer_<id>` bleibt).
- **Bereinigung vor dem Speichern:** NFKC-Normalform, wobei thailändisches
  und laotisches SARA AM (U+0E33, U+0EB3) stehen bleibt, wie es geschrieben
  wurde; Steuer- und Formatzeichen, leere Füllzeichen (U+3164, U+115F,
  U+1160, U+FFA0, U+2800, U+034F, U+FFFC, U+1D159) und Variantenselektoren
  fallen weg; höchstens vier kombinierende Zeichen je Grundzeichen, keines
  ohne Grundzeichen; Leerraum zu einem Leerzeichen; 64 Zeichen. Ohne
  mindestens einen **Buchstaben oder eine Ziffer** gilt der Name als nicht
  gesendet — ein einzelner Punkt ist kein Name. Bekannte Grenze: die
  Verbinder U+200D/U+200C fallen als Formatzeichen mit weg
  (`docs/FEDERATION_PAIRING.md` → „Known limits“).
- **Anzeige:** auf `/settings/circles/peers`, in der Audit-Ansicht und in der
  Chat-Statuszeile Instanzname → Host des gespeicherten Endpunkts →
  Personenname allein. **Der Kiosk zeigt nie einen Host:** dort nur der
  verifizierte Instanzname, sonst der Personenname allein (die Kiosk-Nutzlast
  trägt keine Adresse).
- **Migration vor dem Rollout:** `pc20261113_peer_instance_name` legt die
  Spalten `peer_users.remote_instance_name` und
  `federation_query_log.peer_instance_name_snapshot` an. Das ORM liest jede
  Spalte mit — ein neuer Pod vor der Migration scheitert an jeder Abfrage
  dieser Tabellen. Also `bin/deploy-production.sh … --migrate`, je Instanz,
  wie bei `pc20261111_push_subs`.

```bash
# Wie oft eine Gegenstelle ihren Namen ändern darf: höchstens einmal je
# Kopplung in diesem Abstand (Sekunden, 0-86400; 0 = ohne Grenze)
# Default: 600
FEDERATION_INSTANCE_RENAME_MIN_INTERVAL_SECONDS=600
```

Der Name ist Text, den die **Gegenseite** wählt und mit jeder Anfrage und
jeder Prüfung mitschickt. Eine Änderung innerhalb des Abstands wird verworfen
(die Gegenseite schickt ihn mit der nächsten Anfrage erneut); ein unveränderter
Name kostet weder eine Anweisung an die Datenbank noch einen Neuabgleich der
Werkzeugliste. Jede übernommene Änderung steht mit Kopplungs-ID und
Zeichenzahl im Protokoll (INFO), nie mit dem Namen selbst. Zehn Minuten sind
eine **Festlegung**, kein Messwert.

```bash
# Den Instanznamen der Gegenstelle in die Werkzeugbeschreibung schreiben,
# die das Modell liest (NUR dort -- die Routing-Prompts haben einen eigenen
# Schalter, siehe unten)
# Default: false -- UNGEMESSEN; vor dem Einschalten mit
# bin/measure-preselect.py messen
FEDERATION_PEER_NAME_IN_TOOL_DESCRIPTION_ENABLED=false

# Den Instanznamen der Gegenstelle in die ROUTING-Prompts schreiben: in die
# Peer-Regel des Routers und in die des Planers (Cross-MCP-Orchestrator)
# Default: false -- vor dem Einschalten mit bin/measure-router.py messen
FEDERATION_PEER_NAME_IN_ROUTER_PROMPT_ENABLED=false
```

**Zwei Schalter, weil die Reichweite verschieden ist.** Die
Werkzeugbeschreibung wirkt nur innerhalb eines Agentenzugs auf die
Werkzeug-Vorauswahl. Der Router-Prompt wird für **jeden** gerouteten Zug
**jedes** Kontos gebaut; ein Name dort steht also in jedem Zug vor dem Modell.
Keiner der beiden Schalter schließt den anderen ein.

- **Aus (Standard):** die namenlose Regel. Der Router erkennt „frag
  \<jemand\>s Renfield …" und „frag die andere Instanz …" (gemessen
  2026-11-15, Stand `f6010447`: 24/24); ein bloßer Instanzname („frag
  Nordhaus …") wird nicht zuverlässig erkannt (5 von 7 solcher Fälle trafen
  trotzdem, zwei gingen an eine hiesige Rolle).
- 🛑 **Vorerst aus lassen.** Die benannte Regel ist bei Anwesenheitsfragen
  SCHWÄCHER als die namenlose: „frag \<jemand\>s Renfield, wer bei ihm
  zuhause ist" trifft namenlos 3/3 und bleibt benannt 3/3 bei `presence` —
  es antwortet dann DIESES Haus. Gesamt benannt 39/45. Erst einschalten,
  wenn der benannte Text überarbeitet und mit `bin/measure-router.py` neu
  gemessen ist (Tabelle: `docs/FEDERATION_PAIRING.md` §1).
- **An:** die Regel nennt die verifizierten Namen in derselben
  Positivlisten-Form wie die Werkzeugbeschreibung (32 Zeichen).
- 🛑 **Was das Einschalten öffnet:** nennt sich eine Gegenstelle wie ein
  Haushaltsmitglied, zieht sie „frag \<Name\>, ob …" an sich — die Frage
  verlässt dann die Instanz. Der Regeltext kann eine Person und eine gleichnamige
  Instanz nicht unterscheiden. `bin/measure-router.py` spielt den Fall als
  Variante CLASH durch (ohne Wertung).
- Gelesen beim Abgleich der Kopplungen (`sync_peers`), also beim Start und bei
  jedem Koppeln, Widerrufen oder übernommenen Namenswechsel.

🛑 **Ein gekoppelter Peer bestimmt seinen Namen selbst und kann ihn ohne
Zustimmung dieser Instanz ändern.** Eine Werkzeugbeschreibung ist Teil des
Prompts des hiesigen Agenten. Deshalb ist die benannte Fassung
(„Ask the Renfield instance „<Name>“ (paired by <Person>) …“) ein eigener
Schalter und **standardmäßig aus**: ohne ihn ist die Beschreibung Zeichen für
Zeichen der gemessene Text, was immer als Name gespeichert ist.

Mit dem Schalter geht nur eine **Positivlisten-Form** des Namens in den Prompt
(`prompt_safe_instance_name`): NFKC, ausschließlich Zeichen der
Unicode-Kategorien Lu, Ll, Lt, Lo und Nd sowie Unterstrich, Leerzeichen und
Bindestrich, höchstens 32 Zeichen — Anführungszeichen, Doppelpunkte,
Klammern, Zeilenumbrüche, der Punkt (keine Satzgrenze) und
Modifikatorbuchstaben, die wie Anführungszeichen oder Doppelpunkte aussehen,
fallen weg; sie werden nicht maskiert. 🛑 Die Positivliste begrenzt **Form
und Länge, nicht den Inhalt**: eine schlichte Aufforderung aus 32 Buchstaben
besteht sie. Deshalb ist der Schalter aus. Bleibt nichts Benennbares, gilt die unbenannte
Fassung; der Host-Rückfall der Anzeige zählt hier nie. Die Anzeige behält
überall den volleren, bereinigten Namen. Die benannte Fassung ist
festgenagelt, aber **ungemessen** — vor dem Einschalten mit
`bin/measure-preselect.py` messen.

### Föderation: Erreichbarkeitsprüfung

```bash
# Signierter Rundlauf je Kopplung: "erreichbar" heisst erreichbar
# Default: false
FEDERATION_REACHABILITY_ENABLED=false

# Prüfungen pro Minute je Kopplung, auf BEIDEN Seiten (1-120)
# Default: 12
FEDERATION_PING_RATE_PER_MINUTE=12

# Gesamtfrist in Sekunden für das Lesen EINES eingehenden Rumpfs auf den
# Peer-Routen /api/federation/peer/* (1-60)
# Default: 10
FEDERATION_INBOUND_READ_TIMEOUT_SECONDS=10

# Frist in Sekunden für EINE Quelle des Atom-Abrufs, wenn er auf eigenen
# Sitzungen läuft (heute: der föderierte Abruf). Eine Quelle darüber wird
# abgebrochen und als abgestürzt gezählt; die übrigen tragen die Antwort.
# (0.1-29)
# Default: 20
ATOM_FANOUT_SOURCE_TIMEOUT=20

# Frist in Sekunden für die Synthese der Antwort auf eine eingehende
# föderierte Anfrage (5-59). Darüber fällt die Antwort auf die Fundstellen
# zurück.
# Default: 30
FEDERATION_SYNTHESIS_TIMEOUT=30

# 🛑 Die beiden Fristen hängen zusammen, und der Start PRÜFT es: eine
# eingehende Anfrage lebt 60 s, und genau so lange fragt die Gegenseite nach.
#   ATOM_FANOUT_SOURCE_TIMEOUT + FEDERATION_SYNTHESIS_TIMEOUT + 5 s + 1 s < 60 s
# (5 s Reserve: Widerrufsprüfungen, Speichern, Protokollzeile, nächste
# Nachfrage der Gegenseite; 1 s Abbruchspanne, bei kurzem Abrufschritt
# höchstens ein Zehntel davon.) Eine Konfiguration darüber verweigert den
# Start mit einer Meldung, die beide Werte nennt — die Wertebereiche der
# einzelnen Variablen erlauben sie für sich genommen. Mit den Standardwerten
# muss FEDERATION_SYNTHESIS_TIMEOUT UNTER 34 bleiben (echt kleiner: bei
# Gleichstand liefen zwei Fristen um die Wette).
# Der GESAMTE Abrufschritt ist auf 60 - FEDERATION_SYNTHESIS_TIMEOUT - 5
# Sekunden begrenzt (Standard: 25), der Abruf darin auf die Abbruchspanne
# weniger (Standard: 24). Werden die QUELLEN in diesem Budget nicht fertig,
# endet die Anfrage als fehlgeschlagen, statt in ein geschlossenes Fenster zu
# antworten. Die Graph-Erweiterung danach bekommt, was die Quellen vom Budget
# übrig lassen; reicht es nicht, entfällt sie, und die Antwort entsteht aus
# dem nicht erweiterten Ergebnis. Beide Werte werden abgeleitet, nicht
# eingestellt.

# Peer-Adressen mit http:// zulassen (sonst nur https://)
# Default: false
FEDERATION_ALLOW_HTTP_ENDPOINTS=false
```

- **`FEDERATION_INBOUND_READ_TIMEOUT_SECONDS`** gilt unabhängig vom
  Erreichbarkeits-Flag für alle drei Peer-Routen (`ping`,
  `query_brain/initiate`, `query_brain/retrieve`). Die Größengrenze begrenzt
  Bytes, nicht Zeit: wer alle paar Sekunden ein Byte schickt, bleibt unter
  jeder Grenze und hält die Verbindung. Die Frist gilt für den **ganzen**
  Rumpf, nicht je Teilstück; nach Ablauf kommt die einheitliche 400.
- **`FEDERATION_ALLOW_HTTP_ENDPOINTS`**: Die Adresse einer Gegenseite wird bei
  der Kopplung **und** vor jeder ausgehenden Anfrage geprüft
  (`services/federation_endpoint_guard.py`): nur `https://`, keine
  Zugangsdaten, keine Abfrage, kein Fragment, und nie diese Maschine selbst
  oder eine Link-Local-Adresse (Loopback, `169.254.0.0/16` samt
  Cloud-Metadaten, `fe80::/10`) — auch nicht über einen Namen, der dorthin
  auflöst. Private LAN-Bereiche und `.local`-Namen sind erlaubt. Der Schalter
  lässt zusätzlich `http://` zu und gehört nur dorthin, wo beide Instanzen
  über ein insgesamt vertrauenswürdiges Netz sprechen (derselbe Cluster,
  Overlay-VPN) — dann auf **beiden** Seiten. 🛑 Eine Kopplung, die vor dieser
  Regel mit `http://` gespeichert wurde, wird ohne den Schalter nicht mehr
  angefragt („kein nutzbarer Endpunkt“). Einzelheiten:
  `docs/FEDERATION_PAIRING.md` §3b.

Bisher galt ein Peer auf dem Kiosk als „erreichbar“, wenn er **uns** in den
letzten fünf Minuten etwas gefragt hatte — eine Aussage über seine Neugier,
nicht über die Verbindung. Mit dem Flag werden drei Dinge getrennt gezeigt:
**gekoppelt**, **kürzlich aktiv** (eine echte Anfrage in einer der beiden
Richtungen) und **erreichbar / nicht erreichbar / unbekannt** aus einem
signierten Rundlauf (`POST /api/federation/peer/ping`).

- **Aus (Standard):** kein Ping verlässt die Instanz; der Pfad antwortet 404
  wie eine Version, die ihn nicht kennt — auf jede Methode, mit und ohne
  abschließenden Schrägstrich, und er fehlt im OpenAPI-Schema; die Kiosk-Nutzlast und
  `GET /api/federation/peers` sind byte-identisch zum Stand davor.
- **An:** eine **verbrauchergebundene, periodische Prüfung** — alle fünf
  Minuten je Kopplung, solange mindestens ein Kiosk verbunden ist (der
  60-Sekunden-Takt des Kiosk-Auffrischers prüft, sobald der Messwert älter
  als 300 Sekunden ist), und einmal, wenn sich einer verbindet. Ohne
  verbundenen Kiosk läuft nichts. **Das ist eine genehmigte Ausnahme von der
  Kein-Polling-Regel (Eigentümer, 2026-11-14):** ob eine andere Instanz
  erreichbar ist, lässt sich nur durch Fragen erfahren. Ihre Grenzen:
  verbrauchergebunden, fünf Minuten, eine kleine signierte Anfrage je
  Kopplung, Anspruch je Kopplung plus ausgehendes Kontingent
  (`FEDERATION_PING_RATE_PER_MINUTE`). Die Peer-Seite bekommt „Jetzt
  prüfen“ (`POST /api/federation/peers/{id}/check`: Eigentümer, Konto mit
  `admin`, mit `FEDERATION_PEERS_VISIBLE_TO_ALL` jedes Konto) und prüft eine
  Zeile ohne Messwert einmal beim Öffnen.
- **Was der Kiosk davon erfährt:** eine `peer_status_changed`-Nachricht nur,
  wenn sich etwas Sichtbares ändert — der Zeitpunkt der Prüfung allein zählt
  nicht. Läuft ein Messwert ab (15 Minuten), ist das eine Zustandsänderung
  („unbekannt“) und wird gesendet. Eine unveränderte Liste wird alle zehn
  Minuten bestätigt (eine Festlegung), damit das Display eine verstummte
  Verbindung von „nichts hat sich geändert“ unterscheiden kann: hört es
  zwanzig Minuten nichts, zeigt es „unbekannt — geprüft, aber das Ergebnis
  ist alt“. Dieses Alter misst das Display auf der Uhr des **Servers**
  (Zeitstempel `at` der Nachricht) plus der seit dem Empfang vergangenen
  Zeit, nie gegen die eigene Wanduhr.

| Ergebnis | Anzeige | Bedeutung |
|---|---|---|
| `reachable` | erreichbar | Rundlauf verifiziert (gekoppelter Schlüssel, Signatur, unsere Nonce) |
| `unreachable` | nicht erreichbar | keine Verbindung, Zeitüberschreitung, 5xx |
| `pin_mismatch` | nicht erreichbar | das TLS-Zertifikat ist nicht mehr das gemerkte — warten hilft nicht |
| `refused` | nicht erreichbar | die Gegenseite weist die signierte Prüfung ab (Kopplung dort aufgehoben, Uhren weichen ab, Limit) |
| `invalid_response` | nicht erreichbar | Antwort nicht dem gekoppelten Schlüssel zuzuordnen |
| `no_endpoint` | nicht erreichbar | die Kopplung trägt keine Adresse |
| `unsupported` | **unbekannt** | die Gegenseite beantwortet keine Prüfung (ältere Version oder Flag dort aus) |
| — | **unbekannt** | noch nicht geprüft, oder der letzte Messwert ist älter als 15 Minuten |

🛑 **Beide Seiten brauchen das Flag.** Ist es nur auf einer Seite an, liest
diese `unsupported` → „unbekannt“, nie „nicht erreichbar“.

Die Route `POST /api/federation/peer/ping` ist ohne Kopplung erreichbar (die
Signatur lässt sich erst prüfen, wenn der Rumpf da ist). Deshalb: Rumpf
höchstens 4096 Byte auf der Leitung — eine größere `Content-Length` wird
ungelesen abgewiesen, ein Rumpf ohne Längenangabe nur bis zur Grenze gelesen,
ein komprimierter Rumpf (`Content-Encoding` außer `identity`) gar nicht; geprüft
wird in der Reihenfolge Signatur → Zeitfenster → Kopplung → Kontingent →
Nonce, sodass ein ungekoppelter Schlüssel **nichts** hinterlässt (keine Nonce,
kein Kontingent, keine Zeile). Jede Ablehnung ist dieselbe einheitliche 400.
Die anfragende Seite liest auch die Antwort nur bis 4096 Byte, verlangt sie
unkomprimiert (`Accept-Encoding: identity`) und wertet eine komprimierte
Antwort als `invalid_response`, ohne sie zu entpacken. Eine wiederholte,
gültig signierte Prüfung verbraucht kein Kontingent: zwischen Kopplung und
Kontingent steht ein rein lesender Blick in den Nonce-Speicher. Was bleibt,
steht in `docs/FEDERATION_PAIRING.md` → „Known limits“.

Eine Prüfung ist keine Anfrage: sie verschiebt `last_seen_at` nicht („Letzte
Anfrage …“ behält seine Bedeutung), schreibt keine Audit-Zeile und verbraucht
kein Anfrage-Kontingent. Messwerte liegen in Redis mit Ablaufzeit, nicht in
der Datenbank; mehrere Backend-Prozesse senden je Kopplung einen Ping, nicht
mehrere.

---

## Integrationen

### Home Assistant

```bash
# Home Assistant URL
HOME_ASSISTANT_URL=http://homeassistant.local:8123

# Long-Lived Access Token
HOME_ASSISTANT_TOKEN=eyJhbGci...

HA_TIMEOUT=10.0          # Sekunden (1–120)
HA_CACHE_TTL=300         # Sekunden (10–86400)
```

**Erforderlich:** Ja
**Token erstellen:**
1. Home Assistant öffnen
2. Profil → Lange Zugangstoken erstellen
3. Token kopieren und in `.env` einfügen

---

### n8n

```bash
# n8n-API-Adresse, die der n8n-MCP bekommt (mcp_servers.yaml)
N8N_API_URL=http://<n8n-host>:5678/api/v1

# n8n API Key (für MCP stdio-Server)
N8N_API_KEY=your_n8n_api_key

# n8n MCP aktivieren
N8N_MCP_ENABLED=true
```

**Erforderlich:** Optional
**Hinweis:** n8n wird über einen MCP stdio-Server angebunden (`npx -y n8n-mcp`). `N8N_API_URL` und `N8N_API_KEY` werden als Umgebungsvariablen an den Subprocess übergeben. Die früheren Felder `N8N_BASE_URL` und `N8N_TIMEOUT` sind entfernt (#1734); kein Code las sie.

> ⚠️ **n8n läuft LAN-only — NIE ein öffentlicher Name.** Bis 2026-09-13 stand hier `n8n.home.example.dev`: ein Wildcard-A-Record-Rest beim Hoster, der auf eine fremde IP zeigte. Der TLS-Handschlag scheiterte, der API-Schlüssel wurde nie übertragen — und der MCP-Status meldete trotzdem grün (bis die A1-Funktionssonde es aufdeckte). Immer die LAN-IP verwenden: `http://192.0.2.78:5678`. Die n8n-Instanz ist **LXC-Container 102 auf Proxmox `192.0.2.7`**; Zugriff über `ssh root@192.0.2.7` → `pct exec 102 -- …`.
>
> **Der Schlüssel im Haushalt liegt NICHT in `renfield-env`/`renfield-env-private`**, sondern im Secret `renfield-secrets` unter `n8n-api-key` (expliziter `secretKeyRef` am Backend-Deploy). Neuer Schlüssel: `kubectl -n renfield patch secret renfield-secrets` + `rollout restart deploy/backend`.

---

### Frigate

```bash
# Frigate REST URL
FRIGATE_URL=http://frigate.local:5000

# Frigate MQTT broker (für Echtzeit-Events)
FRIGATE_MQTT_BROKER=localhost
FRIGATE_MQTT_PORT=1883
```

**Erforderlich:** Optional
**Format:** `http://<frigate-host>:<port>` für die REST-URL, getrennter MQTT-Broker für Live-Events.

**Defaults:**
- `FRIGATE_MQTT_BROKER`: `localhost`
- `FRIGATE_MQTT_PORT`: `1883`
- `FRIGATE_TIMEOUT`: `10.0` Sekunden (1–120)

---

## Knowledge Graph

Das Knowledge Graph-System extrahiert Entitäten und Relationen aus Konversationen und Dokumenten.

### System-Kontrolle

```bash
# Knowledge Graph aktivieren
KNOWLEDGE_GRAPH_ENABLED=false
```

**Default:** `false`

### Konfiguration

```bash
# Modell für KG-Extraktion (leer = Standard-Modell verwenden)
KG_EXTRACTION_MODEL=

# Schwellenwert für Entity-Deduplizierung (Embedding-Ähnlichkeit, 0.85 mergt OCR-Varianten)
KG_SIMILARITY_THRESHOLD=0.85

# Schwellenwert für Kontext-Retrieval (Embedding-Ähnlichkeit)
KG_RETRIEVAL_THRESHOLD=0.70

# Max. persönliche Entitäten pro Benutzer (custom scopes zählen nicht)
KG_MAX_ENTITIES_PER_USER=5000

# Max. Triples im LLM-Kontext
KG_MAX_CONTEXT_TRIPLES=15
```

### Sichtbarkeit von Entitäten

Die Sichtbarkeit einer Entität bestimmt ihre Zugriffsstufe (`circle_tier`, Stufen 0–4), siehe
[CIRCLES.md](CIRCLES.md). Die früheren Scopes (`personal`, eigene Scopes aus `config/kg_scopes.yaml`)
gibt es nicht mehr: Die Spalte `kg_entities.scope` wurde mit der Einführung der Stufen entfernt, die
Datei wird weder gelesen noch eingebunden (#1733).

---

## MCP Server Configuration

MCP (Model Context Protocol) Server stellen externe Tools für den Agent Loop bereit. Konfiguration in `config/mcp_servers.yaml`.

### System-Kontrolle

```bash
# MCP System aktivieren
MCP_ENABLED=true
```

**Default:** `false`

```bash
MCP_CALL_TIMEOUT=30.0              # Werkzeugaufruf (Sekunden); einzelne Aufrufer übersteuern ihn
MCP_MAX_RESPONSE_SIZE=131072       # Bytes je Antwort (1024–524288)
# Exponentielles Backoff für Reconnects und vorübergehende Fehler
MCP_BACKOFF_INITIAL_DELAY=1.0
MCP_BACKOFF_MAX_DELAY=300.0
MCP_BACKOFF_MULTIPLIER=2.0
MCP_BACKOFF_JITTER=0.1
GEOCODE_HTTP_TIMEOUT=8.0           # Nominatim-Geocoding im MCP-Client (1–30 s)
```

---

### MCP-Server aktivieren

```bash
# Weather (Open-Meteo)
WEATHER_ENABLED=true

# Home location for the fullscreen kiosk weather tile (/kiosk). City or postal
# code; empty = no weather tile. Env-only (never committed — no real place in git).
# Requires WEATHER_ENABLED=true.
KIOSK_WEATHER_LOCATION=

# The place this installation stands in (city or postal code). The weather tool
# uses it when a question names no place ("Wie wird das Wetter morgen?").
# Empty = KIOSK_WEATHER_LOCATION; both empty = the agent asks for the place.
# Env-only, like the kiosk's place.
HOME_LOCATION=

# Search (SearXNG)
SEARCH_ENABLED=true

# News (NewsAPI)
NEWS_ENABLED=true

# Jellyfin (Media Server)
JELLYFIN_ENABLED=true
JELLYFIN_URL=                          # an den Jellyfin-MCP durchgereicht
JELLYFIN_API_KEY=

# Radio (TuneIn)
RADIO_ENABLED=true
TUNEIN_PARTNER_ID=                     # Optional: TuneIn Partner ID für höhere Rate Limits

# DLNA (Media Renderer Control)
DLNA_MCP_ENABLED=true

# Samsung Smart TV (Tizen — websocket remote, Wake-on-LAN, DLNA media)
# Agent-only: chat-driven TV control. Dedicated hostNetwork image (renfield-mcp-samsung).
# Ships DARK: the k8s configmap sets this false; flip to true only AFTER the
# samsung-mcp image is built and the one-time TV pairing is done.
SAMSUNG_MCP_ENABLED=true

# Generic output-provider registry for room media/control routing (opt-in/dark).
# When on, room output discovery + dispatch route through the pluggable provider
# registry (built-in renfield/HA + MCP-declared dlna/samsung/sonos via the
# `output_provider:` stanza) instead of the hardcoded 3-source branches. Off =>
# byte-identical legacy routing. See docs/OUTPUT_ROUTING.md + docs/design/output-providers.md.
OUTPUT_PROVIDERS_ENABLED=false
# Per-provider timeout (seconds) for the aggregated available-outputs discover
# fan-out; a provider exceeding it shows DEGRADED (not dropped). Default 5.0.
OUTPUT_PROVIDER_DISCOVER_TIMEOUT=5.0

# n8n (Workflow Automation)
N8N_MCP_ENABLED=true

# Home Assistant (Smart Home)
HA_MCP_ENABLED=true

# Paperless-NGX (Dokumentenverwaltung)
PAPERLESS_ENABLED=true

# Paperless Document Audit (LLM-basierte Metadaten-Prüfung)
PAPERLESS_AUDIT_ENABLED=false          # Opt-in: Dokument-Audit aktivieren
PAPERLESS_AUDIT_MODEL=                 # Leer = Default-Model
PAPERLESS_AUDIT_FIX_MODE=review        # review | auto_threshold | auto_all (gilt auch für den täglichen Lauf)
PAPERLESS_AUDIT_CONFIDENCE_THRESHOLD=0.9
PAPERLESS_AUDIT_OCR_THRESHOLD=2        # OCR-Qualität ≤ 2 → Re-OCR vorschlagen
PAPERLESS_AUDIT_BATCH_DELAY=2.0        # Sekunden zwischen Dokumenten
PAPERLESS_AUDIT_LIST_TIMEOUT_S=180     # Zeitlimit (30–600 s) für list_all_documents, die Aufzählung des ganzen Archivs
# Kein PAPERLESS_AUDIT_SCHEDULE mehr: die Variable wurde nie gelesen und ist entfernt. Der tägliche
# Lauf (new_only) ist die geplante Aufgabe „Paperless-Audit (neue Dokumente)", angelegt mit Cron
# `0 2 * * *` (Ortszeit), danach unter Admin → Geplante Aufgaben änderbar.
PAPERLESS_AUDIT_REINDEX_ON_REOCR=true  # Nach erfolgreichem Re-OCR den renfield-Reindex anstoßen (KB übernimmt den OCR-Gewinn)
PAPERLESS_AUDIT_REDERIVE_METADATA_AFTER_REOCR=true  # Nach erfolgreichem Re-OCR die Metadaten (Titel/Korrespondent/
                                 # Typ/Tags/Datum) aus dem jetzt guten Text neu ableiten + anwenden (sonst
                                 # bleiben sie aus dem alten garbled Text falsch)

# Email (IMAP/SMTP)
EMAIL_MCP_ENABLED=true
MAIL_ACCOUNTS_CONFIG=/config/mail_accounts.yaml   # Konten-YAML des Mail-MCP (Vorgabe in mcp_servers.yaml)

# Dateien / Watch-Folder (eigenes Image renfield-mcp-filesystem, streamable_http)
FILES_MCP_ENABLED=false
FILES_MCP_URL=http://renfield-mcp-filesystem:8080/mcp

# Scanner (renfield-mcp-scanner, streamable_http)
SCANNER_MCP_ENABLED=false
SCANNER_MCP_URL=http://127.0.0.1:9093/mcp

# Calendar (Google Calendar via n8n)
CALENDAR_ENABLED=true

# Parcel Tracking (Multi-Carrier, Direkt-APIs — kein Aggregator)
# DHL/Deutsche Post (gratis, produktiv), UPS + FedEx (OAuth). DPD/Hermes/GLS
# haben keine freie öffentliche API → Web-Deep-Link. Jeder Adapter deaktiviert
# sich selbst ohne Keys (list_carriers zeigt den configured-Status).
TRACKING_ENABLED=true
DHL_API_KEY=                           # DHL Developer Portal App-Key (DHL-API-Key)
UPS_CLIENT_ID=                         # UPS Developer App
UPS_CLIENT_SECRET=
FEDEX_CLIENT_ID=                       # FedEx Developer App
FEDEX_CLIENT_SECRET=
TRACKING_DEFAULT_CARRIER=dhl           # Fallback wenn Carrier nicht aus der Nummer erkennbar
# Optional: API-Basis-URLs überschreiben (Test-Umgebungen)
# DHL_TRACKING_BASE_URL=https://api-eu.dhl.com
# UPS_TRACKING_BASE_URL=https://wwwcie.ups.com       # CIE-Testumgebung
# FEDEX_TRACKING_BASE_URL=https://apis-sandbox.fedex.com
```

**Defaults:** Alle `false`

### MCP-Server Secrets (Produktion: Docker Secrets)

| Variable | Beschreibung | Docker Secret |
|----------|-------------|---------------|
| `NEWSAPI_KEY` | NewsAPI Key | `secrets/newsapi_key` |
| `JELLYFIN_USER_ID` | Jellyfin User-GUID | `secrets/jellyfin_user_id` |
| `N8N_API_KEY` | n8n API Key | `secrets/n8n_api_key` |
| `HOME_ASSISTANT_TOKEN` | HA Long-Lived Access Token | `secrets/home_assistant_token` |
| `PAPERLESS_API_TOKEN` | Paperless-NGX API Token | `secrets/paperless_api_token` |
| `MAIL_PRIMARY_PASSWORD` | Email IMAP/SMTP Passwort (primary mail account from `mail_accounts.yaml`) | `secrets/mail_primary_password` |
| `DHL_API_KEY` | DHL Shipment-Tracking-Unified API-Key (read-only) | `secrets/dhl_api_key` |
| `UPS_CLIENT_SECRET` | UPS OAuth Client Secret (read-only Tracking) | `secrets/ups_client_secret` |
| `FEDEX_CLIENT_SECRET` | FedEx OAuth Client Secret (read-only Tracking) | `secrets/fedex_client_secret` |
| `PRESENCE_WEBHOOK_SECRET` | Shared-Secret für `X-Webhook-Secret` Header bei ausgehenden Presence-Webhooks | `secrets/presence_webhook_secret` |

> Die kanonische Liste inkl. Consumer-Mapping und Upgrade-Hinweise liegt in [`docs/SECRETS_MANAGEMENT.md`](SECRETS_MANAGEMENT.md). Optionale Integration-Secrets (alles ausser den drei Core-Secrets) dürfen als leere Placeholder-Datei existieren — der Stack bleibt startfähig, das Feature deaktiviert sich einfach.

### MCP-Server URLs (nicht-sensitiv, in .env)

```bash
# Home Assistant URL
HOME_ASSISTANT_URL=http://homeassistant.local:8123

# DLNA MCP Server URL (läuft als Host-Service, nicht im Docker)
# Default: http://host.docker.internal:9091/mcp
DLNA_MCP_URL=http://host.docker.internal:9091/mcp

# Samsung TV MCP Server URL (dediziertes hostNetwork-Image, nicht im Backend)
# Default: http://host.docker.internal:9092/mcp ; in k8s: http://samsung-mcp:9092/mcp
SAMSUNG_MCP_URL=http://host.docker.internal:9092/mcp
# Optional: feste TV-IP (überspringt SSDP) + Identität im Pairing-Popup
# SAMSUNG_TV_HOST=192.0.2.47
# SAMSUNG_CLIENT_NAME=Renfield
# Pairing-Token-Persistenz (in k8s: PVC samsung-mcp-state an /state gemountet)
# RENFIELD_STATE_DIR=/state

# n8n-API-Adresse für den n8n-MCP
N8N_API_URL=http://192.0.2.78:5678/api/v1

# SearXNG URL
SEARXNG_API_URL=http://gpu-server.local:3002
# Instanzliste (kommagetrennt, in Reihenfolge versucht) für den searxng-MCP-Server;
# Vorgabe in mcp_servers.yaml: http://localhost:8080
SEARXNG_INSTANCES=http://searxng:8080
# #1162, dark: funktionale Health-Probe für den `search`-MCP. Ohne sie zeigt eine
# erreichbare SearXNG-Instanz, deren Scraper-Engines alle CAPTCHA-blockiert sind
# (0 echte Ergebnisse), grün. Die Probe fragt SearXNG direkt per JSON ab und meldet
# `degraded` (nie down), wenn zu wenige distinct *general*-Engines beitragen bzw. das
# Backbone in `unresponsive_engines` steht. Surface: internal.system_health.
SEARCH_FUNCTIONAL_PROBE_ENABLED=false
SEARCH_FUNCTIONAL_MIN_ENGINES=2       # degraded, wenn < N distinct general-Engines beitragen
# Verlässliche Backbone-Engines (CSV) — ConfigMap-tunebar, KEIN Code-Release nötig,
# um die Liste zu ändern. Default = API-Backbone (bing, google-cse); schließt bewusst
# die CAPTCHA-anfälligen Scraper (duckduckgo, google-Scraper) aus, deren Blockade
# erwartet ist und eine gesunde Instanz NICHT allein degraded flaggen darf.
SEARCH_FUNCTIONAL_BACKBONE_ENGINES=bing,google-cse

# Paperless-NGX URL — die Adresse, unter der das BACKEND und der Paperless-MCP
# Paperless erreichen (Compose: Containername, Haushalt: LAN-Adresse).
# Das Backend liest sie selbst (`settings.paperless_api_url`) für den Prüfsummen-
# Abgleich (#1166) und als RÜCKFALL-Basis des „In Paperless öffnen"-Links.
PAPERLESS_API_URL=http://paperless.local:8000

# Browser-seitige Basis-URL der Paperless-Oberfläche (optional, Standard: leer).
# Aus ihr baut `GET /api/knowledge/documents/<id>` das fertige `paperless_url` —
# der Knopf unter einer Scan-Fertigmeldung (`document_ref`), Form
# `<basis>/documents/<paperless_id>/details`; ein abschliessender `/` wird entfernt,
# ein Pfadpräfix hinter einem Reverse-Proxy bleibt erhalten.
# Leer/ungesetzt → Rückfall auf PAPERLESS_API_URL (Verhalten wie vor der Trennung).
# Beide leer → kein Link, kein Fehler. Bei AUTH_ENABLED=true nur für Nutzer mit
# `mcp.paperless.read` (auch `mcp.paperless`, `mcp.*`); sonst ist `paperless_url` leer.
# Nötig, sobald die API-Adresse im Browser
# nicht taugt (`http://paperless:8000` unter Compose, LAN-Adresse ausserhalb des Heimnetzes).
# PAPERLESS_PUBLIC_URL=https://paperless.example.org

# Dokumentvorschau: `GET /api/knowledge/documents/<id>/preview` liefert die erste Seite eines
# Dokuments als JPEG (längere Kante höchstens 1200 Pixel), gerendert aus der in Renfield
# gespeicherten Datei. Dieselbe Leseregel wie `GET /api/knowledge/documents/<id>`; `no-store`.
# 404, wenn es kein Bild gibt (Textdatei, fehlende oder unlesbare Datei). Aus (Vorgabe): immer 404.
DOCUMENT_PREVIEW_ENABLED=false

# Chat-Dokumentlinks: ein Quellen-Chip unter einer Chat-Antwort ÖFFNET das Dokument.
# Aus (Vorgabe): Chips wie bisher -- nur Wissensdatenbank-Treffer von
# `internal.knowledge_search`, Ziel `/knowledge?doc=<id>`; `done`-Frame und
# `message_metadata.sources` sind byte-identisch.
# An: zusätzlich werden Paperless-Treffer (`mcp.paperless.search_documents`, höchstens 3 je
# Zug; jedes per `get_document` geholte Dokument) und der direkte RAG-Pfad (Rollen
# `knowledge` und `conversation` mit `use_rag`) zu Chips, und jede Quelle trägt ein vom
# SERVER gebautes Ziel.
# 🛑 Der Paperless-Link entsteht NUR aus PAPERLESS_PUBLIC_URL. Der Rückfall auf
# PAPERLESS_API_URL gilt hier bewusst NICHT: die Adresse wird in die Unterhaltung
# gespeichert, und die API-Adresse ist auf einer Instanz ein clusterinterner Dienstname,
# den kein Browser auflöst. Ohne PAPERLESS_PUBLIC_URL wird eine Paperless-Quelle genannt,
# hat aber KEINEN Link; ein Wissensdatenbank-Chip öffnet dann nur die Dokumentansicht.
# 🛑 Reihenfolge beim Einschalten: ERST das neue Frontend ausrollen und abwarten, bis es
# in den Browsern angekommen ist (PWA-Service-Worker), DANN den Schalter umlegen. Ein
# altes Bundle kennt die Paperless-Quelle nicht und zeigt sie als Chip mit dem toten Ziel
# `/knowledge?doc=undefined`.
# Lesende Seite (unabhängig vom Schalter): `GET /api/chat/history` liefert von
# `message_metadata` nur die Schlüssel, die der Client liest (`agent_role`, `artifacts`,
# `attachments`, `wb_entities`, `sources`) — mit und ohne AUTH_ENABLED. Bei
# AUTH_ENABLED=true zusätzlich `sources` je LESER: eine Wissensdatenbank-Quelle nur, wenn
# das Dokument für ihn sichtbar ist, eine Paperless-Quelle nur mit `mcp.paperless.read`.
# Derselbe Schalter stellt den Chat auf DOKUMENTKARTEN um: das Backend schreibt in jede
# Quelle die Kartenfelder (Wissensdatenbank: `document_date`, `page_count`; Paperless:
# `created`, `correspondent`, `document_type`, `page_count` — geprüft und gekappt, kein
# Auszug, kein Inhalt), und `/api/config/features` meldet `chat_document_links_enabled`,
# woraufhin das Frontend je Dokument eine Karte statt der Chip-Zeile zeigt. Aus: Chip-Zeile
# und Quellen wie zuvor.
# CHAT_DOCUMENT_LINKS_ENABLED=false

# Calendar (Unified Calendar MCP Server — EWS, Google, CalDAV)
# Config via config/calendar_accounts.yaml
# CALENDAR_CONFIG=/config/calendar_accounts.yaml
# CALENDAR_WORK_USERNAME=user@example.com
# CALENDAR_WORK_PASSWORD=secret
# CALENDAR_VEREIN_USERNAME=user
# CALENDAR_VEREIN_PASSWORD=secret
```

**Hinweis:** In Produktion werden Secrets über Docker Compose File-Based Secrets bereitgestellt und von `mcp_client.py` automatisch in `os.environ` injiziert. Siehe `docs/SECRETS_MANAGEMENT.md`.

---

## Evolution API (WhatsApp)

Self-hosted WhatsApp API via [Evolution API](https://github.com/EvolutionAPI/evolution-api). Laeuft als Docker-Service mit Profile `whatsapp`.

```bash
# Evolution API Auth Key (starker zufaelliger Wert)
EVOLUTION_API_KEY=changeme

# Docker-interne URL (n8n → Evolution API)
EVOLUTION_API_URL=http://evolution-api:8080
```

**Defaults:**
- `EVOLUTION_API_KEY`: `changeme` (MUSS in Produktion geaendert werden!)
- `EVOLUTION_API_URL`: `http://evolution-api:8080`

**Setup:**
1. `CREATE DATABASE evolution OWNER renfield;` in PostgreSQL
2. `docker compose --profile whatsapp up -d evolution-api`
3. WhatsApp-Instanz erstellen + QR-Code scannen
4. Test-Nachricht senden zur Verifikation

**Infrastruktur:**
- Nutzt bestehende PostgreSQL (separate DB `evolution`) und Redis (Index 3)
- Nur lokal erreichbar (127.0.0.1:8080), n8n greift via Docker-Netzwerk zu
- Volume `evolution_instances` fuer WhatsApp-Session-Daten

---

## Hook / Extension System

Das Hook-System ermöglicht externen Paketen, sich an definierten Lifecycle-Stellen einzuhängen, ohne dass renfield eine Abhängigkeit zum Plugin hat.

```bash
# Entry-Point für eine Hook-basierte Extension.
# Format: "package.module:callable" — wird beim Startup aufgerufen.
# Leer = deaktiviert (Standard).
PLUGIN_MODULE=

# Mehrere Extensions: komma-separierte Liste von "package.module:callable".
# Wird nach PLUGIN_MODULE geladen und dedupliziert; ein fehlerhaftes Plugin
# wird geloggt und übersprungen, bricht den Startup also nicht ab. Der
# Lade-Ausgang (ok/Fehler) wird pro Spec festgehalten (Kiosk-Health, s. u.).
PLUGIN_MODULES=

# Ein Plugin, das nicht lädt, bricht den Start ab (statt geloggt und
# übersprungen zu werden). Für eine Installation, die ohne ihr Plugin nichts
# ist: Das Backend liefe sonst ohne dessen Hooks, Werkzeuge und Riegel weiter
# und meldete sich gesund. Alle konfigurierten Specs werden trotzdem versucht;
# die Fehlermeldung nennt jeden fehlgeschlagenen Spec. Standard: false
# (Verhalten unverändert).
#
# Was der Schalter abdeckt, und was nicht:
# - Nur den Ladeschritt (Import und Aufruf des Callables) der konfigurierten
#   Specs. Ist kein Plugin konfiguriert, schlägt nichts fehl. Ein Spec ohne
#   Callable ("package.module") gilt als geladen, sobald der Import gelingt.
# - Alle Specs oder keiner: ein einzelnes optionales Plugin lässt sich nicht
#   ausnehmen.
# - Nur den API-Prozess. Die Worker (document, meeting, pdf-split) laden keine
#   Start-Plugins und beachten den Schalter nicht.
# - Nicht spätere Fehler eines geladenen Plugins: ein Hook, der bei `startup`
#   oder `register_routes` scheitert, wird weiterhin nur geloggt.
#
# Folge im Betrieb: Der Prozess wird nicht bereit. Mit der Strategie `Recreate`
# (so in k8s/backend.yaml) ist der alte Pod dann schon beendet — das Backend
# steht, bis das Plugin repariert oder das vorige Image zurückgerollt ist. Bei
# einem Rolling Update läuft der alte Pod weiter. Unter `uvicorn --reload` (der
# Standardbefehl des Images, also Compose ohne eigenes `command:`) endet nur der
# Kindprozess: der Container bleibt „Up", bedient aber nichts und wird über den
# Healthcheck als unhealthy gemeldet.
PLUGIN_REQUIRED=false

# Optional: bindet ein Startup-Plugin an den MCP-Server, den es „backt", damit
# ein fehlgeschlagener Plugin-Load diesen Knoten auf dem Kiosk als DEGRADED
# markiert (erreichbar, aber nicht voll funktionsfähig — z. B. ein Adapter-
# Plugin, dessen Sidecar-MCP-Server zwar verbunden ist). Komma-separiert
# "plugin_prefix=server_name" (Trenner ist `=`, NICHT `:` — ein Plugin-Spec
# enthält selbst einen Doppelpunkt, `:` würde also mis-splitten). Match via
# spec.startswith(prefix), d. h. links funktioniert sowohl der Modul-Präfix
# (`twin_adapter`) als auch der volle Spec (`twin_adapter.plugin:register`).
# Leer = keine solche Bindung (Public-Build unverändert); der Plugin-Name bleibt
# aus dem generischen Default heraus — das Deployment, das das Plugin ausliefert,
# setzt die Bindung.
PLUGIN_MCP_BINDINGS=

# Plugin pages (#1742): a loaded plugin may ship a built web UI that the shell
# loads at runtime. Off (default): GET /api/plugins/ui and
# /api/plugins/<id>/ui/<file> answer 404 (the same 404 as an unknown route,
# before any authentication), /api/config/features reports
# plugin_ui_enabled=false, and the shell asks for nothing -- no route, no
# navigation entry, no request. On: the manifest lists the pages of the plugins
# that loaded, filtered by the caller's permissions, and the files are served
# to the same callers (with auth on: a session is required).
#
# What the switch does NOT cover: the permissions a plugin registers (accepted
# by the role API as soon as the plugin is loaded) and a plugin's migration
# chain (upgraded by the migration job, checked by the deploy gate). A plugin
# without a page needs both. Only the API process is concerned; workers load no
# startup plugins. Details: docs/PLUGIN_UI.md.
PLUGIN_UI_ENABLED=false

# Beispiele
PLUGIN_MODULE=example_pkg.plugin:register
PLUGIN_MODULES=pkg_a.plugin:register,pkg_b.plugin:register
PLUGIN_MCP_BINDINGS=some_adapter=some_server
```

**Defaults:**
- `PLUGIN_MODULE`: `""` (deaktiviert)
- `PLUGIN_MODULES`: `""` (deaktiviert)
- `PLUGIN_REQUIRED`: `false` (ein fehlerhaftes Plugin wird übersprungen)
- `PLUGIN_MCP_BINDINGS`: `""` (keine Plugin→MCP-Health-Bindung)
- `PLUGIN_UI_ENABLED`: `false` (no plugin pages; the routes answer 404)

**Hook Events:** `startup`, `shutdown`, `register_routes`, `register_tools`, `post_message`, `retrieve_context` (vollständige Liste mit Verträgen: `HOOK_EVENTS` in `src/backend/utils/hooks.py`)

**Hinweis:** Das Hook-System ist der empfohlene Weg für tiefe Integrationen (Kontext-Injektion, Post-Processing, Custom Routes). Für einfache Tool-Integrationen sind MCP-Server weiterhin der bevorzugte Weg.

### Private Gesprächsschritte (Turn Privacy)

```bash
# Jeder Gesprächsschritt trägt ein TurnContext-Objekt (unknown/normal/private,
# nur in Richtung private veränderbar; src/backend/services/turn_privacy.py).
# An: open_turn() fragt die `classify_turn`-Hooks; ein Hook-Fehler oder eine
# unbekannte Antwort macht DIESEN Schritt privat. Aus: kein Hook wird gerufen,
# der Schritt bleibt "unknown".
TURN_PRIVACY_ENABLED=false
```

**Default:** `false`. Stand: nur Grundtypen und die Hook-Events `classify_turn`
und `tool_policy` — noch an keinen Einstiegspunkt und keinen Tool-Pfad
angeschlossen; der Schalter hat im laufenden System derzeit keine Wirkung.

Handler beider Events sehen den Inhalt des Schritts und müssen mit
`register_hook(..., local_only=True)` angemeldet werden; ohne die Markierung
wirft `register_hook` schon beim Laden des Plugins. Die Klassifizierung ist auf
5 s begrenzt (`CLASSIFY_TIMEOUT_SECONDS`, kein Schalter); läuft sie ab, wird
der Schritt privat — wie bei einem Hook-Fehler. Entwurf:
`docs/design/turn-privacy.md`.

### Digital-Twin-Adapter (privates Plugin `twin_adapter`)

Der Twin-Adapter ist ein PRIVATES Paket (nicht in diesem Repo; wird für den
Image-Build in den Arbeitsbaum gestaged, gitignored). Er liest reine Env-Vars —
zur Vollständigkeit hier dokumentiert (keine Werte committen; der Ingest-Token
kommt deklarativ aus dem k8s-Secret `twin-secrets`, siehe `k8s/backend.yaml`):

```bash
TWIN_ENABLED=false                # Capture an/aus (der MCP-Self-Access-Guard läuft IMMER)
TWIN_INGEST_URL=                  # POST-Endpoint des Twin-Service (/ingest)
TWIN_INGEST_TOKEN=                # Bearer für Ingest/Recall/Consent (Secret!)
TWIN_RECALL_URL=                  # /recall — leer = keine Kontext-Injektion
TWIN_SOURCE_APP=renfield          # Subject-Präfix (<source_app>:<user_id>)
TWIN_INGEST_TIMEOUT=5.0           # Capture/Consent-Timeout (fire-and-forget)
TWIN_RECALL_TIMEOUT=1.0           # Recall-Timeout — liegt auf dem KRITISCHEN Chat-Pfad
TWIN_RECALL_COOLDOWN=60           # Nach Connect-Fehler Recall so lange überspringen
TWIN_MCP_BINDING=twin             # Stanza-Name des Twin-MCP-Servers (Guard-Prefix mcp.<binding>.)
TWIN_ANON_POLICY=auto             # auto|pool|drop — Umgang mit user_id=None-Turns:
                                  # auto folgt AUTH_ENABLED (auth-off→pool, auth-on→drop)
TWIN_CLIENT_CONSENT_GATE=false    # BetrVG: Consent-Check VOR jedem Ingest (fail-closed)
TWIN_CONSENT_STATUS_URL=          # Override; sonst aus TWIN_INGEST_URL abgeleitet
TWIN_CONSENT_CACHE_TTL=60         # Consent-Verdict-Cache (Sekunden)
```

Multi-User-Empfehlung: Auf Instanzen mit mehreren echten Nutzern die
agent-callable Twin-MCP-Tools serverseitig aus lassen
(`TWIN_MCP_TOOLS_ENABLED=false` am Twin-Service) und Recall nur über den
REST-Pfad fahren — der `pre_mcp_call`-Guard ist Verteidigung, kein Ersatz.

---

## Tageszeit, LED-Nachtdimmung, Präsenz-Historie & Bluetooth-Scan

```bash
# --- Tag/Nacht-Bewusstsein (services/daypart_service.py) ---
# Jeder Antwortpfad (Agent, Gespräch, RAG, Sprache) bekommt je Zug eine frische
# ZEITKONTEXT-Zeile (Datum, Wochentag, Uhrzeit, Tageszeit);
# ein 5-Minuten-Watcher feuert bei Übergängen den daypart_changed-Hook. Immer aktiv
# (kein Flag) — die Uhrzeit zu kennen ist immer korrekt. Fenster sind HH:MM lokal.
DAYPART_NIGHT_START=22:00      # Beginn "Nacht"
DAYPART_NIGHT_END=07:00        # Ende "Nacht" (umschlagend über Mitternacht, wenn > start)
DAYPART_EVENING_START=18:00    # Beginn "Abend"
DAYPART_TIMEZONE=              # leer => nutzt PRESENCE_ANALYTICS_TIMEZONE (Default Europe/Berlin), sonst UTC

# --- LED-Nachtdimmung (ha_glue/services/led_dimming_service.py) ---
# Backend-getrieben: bei daypart_changed wird die Helligkeit an alle Satelliten
# über WS gepusht (led_config). register_ack trägt die aktuelle Helligkeit, damit
# ein nachts neu verbindender Satellit gedimmt hochkommt. Symmetrisch: jeder
# Übergang AUS der Nacht stellt LED_DAY_BRIGHTNESS wieder her. Werte 0-31.
LED_DAY_BRIGHTNESS=20
LED_NIGHT_BRIGHTNESS=5

# --- Persistente Präsenz-Historie ---
# presence_events bekommt eine satellite_id-Spalte (Migration pc20260616) + Timeline-
# Routen unter /api/presence/analytics/ + das internal.presence_history Chat-Tool
# ("Wo war X", "Wer war in Raum Y"). Fremduser-Abfragen brauchen ROOMS_MANAGE.
# Die in-memory Live-Präsenz bleibt unberührt. Additiv → Default an.
PRESENCE_HISTORY_ENABLED=true

# --- Bluetooth-Geräte-Scan aus dem Chat ---
# "Scanne die Bluetooth-Geräte" → internal.bluetooth_scan fächert eine Discovery
# an alle Satelliten aus (neues bt_scan_request/bt_scan_result WS-Protokoll, wie
# capture_snapshot). Jeder Satellit: Classic-BT-Inquiry (hcitool scan) + BLE
# (BleakScanner). Backend dedupliziert per MAC, stärkstes RSSI, pro Raum, OUI→Hersteller.
# Nur sichtbare/advertisende Geräte; ~15-30 s. Privacy: zählt alle Geräte im Haus auf
# → Opt-in (Default aus). Das Tool muss in config/agent_roles.yaml der smart_home-Rolle
# stehen (ConfigMap renfield-mcp-config, nicht im Image).
BT_SCAN_ENABLED=false
```

---

## Frontend-Build-Variablen (Vite)

Werden beim Bauen des Frontend-Images als `--build-arg` gesetzt (`src/frontend/Dockerfile`)
und landen im Bundle — sie sind KEINE Laufzeit-Konfiguration. Instanzabhängiges zur Laufzeit
kommt über `/api/config/features` (z. B. `CHAT_STARTERS`).

| Variable | Default (Dockerfile) | Bedeutung |
|---|---|---|
| `VITE_API_URL` | leer | API-Basis; leer = gleiche Herkunft |
| `VITE_WS_URL` | `/ws` | WebSocket-Basis; leer = aus der Herkunft abgeleitet |
| `VITE_APP_NAME` | `Renfield` | angezeigter Produktname |
| `VITE_APP_LOGO_URL` | leer | eigenes Logo statt des Renfield-Logos |
| `VITE_APP_EDITION` | `community` | `pro` = Business-Theme, Business-Übersetzungen, ohne Geräte-Status |
| `VITE_APP_TENANT_NAME` | leer | Mandantenname auf der Anmeldeseite (Edition `pro`) |
| `VITE_CHAT_STARTERS` | leer | Starter-Vorschläge zur Build-Zeit (JSON-Array), nach dem Laufzeitwert |
| `VITE_FEATURE_VOICE_STREAM` | leer | `true` = Streaming-Sprachpipeline im Chat |
| `VITE_OIDC_ENABLED` | `false` | OIDC-Anmeldung auf der Anmeldeseite |
| `VITE_BUILD_STAMP` | `dev` | Build-Kennung, beim Start ausgegeben |

`docker-compose.prod.yml` füllt `VITE_API_URL` und `VITE_WS_URL` aus `EXTERNAL_URL` und
`EXTERNAL_WS_URL` (`/ws` wird angehängt).

---

## Best Practices

### 1. Niemals Secrets committen

**❌ Falsch:**
```bash
git add .env
git commit -m "Add config"
```

**✅ Richtig:**
```bash
# .env in .gitignore
echo ".env" >> .gitignore
git add .gitignore
```

---

### 2. .env.example verwenden

Erstelle `.env.example` ohne echte Werte:

```bash
# .env.example
WEATHER_ENABLED=false
HOME_ASSISTANT_URL=http://homeassistant.local:8123
HOME_ASSISTANT_TOKEN=your_token_here
```

Committe nur `.env.example`, nie `.env`!

---

### 3. Starke Secrets verwenden

**Generiere starke Zufallswerte:**

```bash
# Passwort generieren
openssl rand -base64 32

# Secret Key generieren
python3 -c "import secrets; print(secrets.token_urlsafe(64))"

# UUID generieren
uuidgen
```

---

### 4. Verschiedene Werte pro Umgebung

```bash
# Entwicklung (.env.development)
OLLAMA_URL=http://localhost:11434
LOG_LEVEL=DEBUG

# Produktion (.env.production)
OLLAMA_URL=http://gpu-server.local:11434
LOG_LEVEL=INFO
```

---

## Troubleshooting

### Variable wird nicht geladen

**Problem:** Service findet Konfiguration nicht

**Prüfen:**
```bash
# Ist die Variable gesetzt?
docker exec renfield-backend env | grep WEATHER

# Container neu erstellen (nicht nur restart!)
docker compose up -d --force-recreate backend
```

---

### Falsche Werte

**Problem:** URL oder Key falsch formatiert

**Prüfen:**
```bash
# Variable direkt testen
docker exec renfield-backend python3 -c "import os; print(os.getenv('WEATHER_API_KEY'))"

# Sollte den Key ausgeben, nicht None
```

---

### Umlaute/Sonderzeichen

**Problem:** Encoding-Fehler in .env

**Lösung:**
```bash
# .env MUSS UTF-8 encoded sein
file .env
# Sollte ausgeben: .env: UTF-8 Unicode text

# Falls nicht, konvertieren:
iconv -f ISO-8859-1 -t UTF-8 .env > .env.utf8
mv .env.utf8 .env
```

---

## Vollständige .env Beispiel-Datei

```bash
# =============================================================================
# Renfield Environment Configuration
# =============================================================================

# -----------------------------------------------------------------------------
# Core System
# -----------------------------------------------------------------------------
POSTGRES_PASSWORD=changeme_secure_password
LOG_LEVEL=INFO
SECRET_KEY=changeme-in-production

# -----------------------------------------------------------------------------
# Security (WebSocket & CORS)
# -----------------------------------------------------------------------------
CORS_ORIGINS=*
WS_RATE_LIMIT_ENABLED=true
WS_MAX_CONNECTIONS_PER_IP=10

# -----------------------------------------------------------------------------
# Ollama LLM (Multi-Modell)
# -----------------------------------------------------------------------------
OLLAMA_URL=http://gpu-server.local:11434
OLLAMA_MODEL=qwen3:14b
# OLLAMA_CHAT_MODEL=qwen3:14b
# OLLAMA_RAG_MODEL=qwen3:14b
# OLLAMA_EMBED_MODEL=nomic-embed-text
# OLLAMA_INTENT_MODEL=qwen3:8b
# OLLAMA_NUM_CTX=32768

# -----------------------------------------------------------------------------
# Sprache & Voice
# -----------------------------------------------------------------------------
DEFAULT_LANGUAGE=de
SUPPORTED_LANGUAGES=de,en,it,fr
WHISPER_MODEL=base
PIPER_VOICES=de:de_DE-thorsten-high,en:en_US-amy-medium
PIPER_DEFAULT_VOICE=de_DE-thorsten-high  # Fallback for languages not in PIPER_VOICES

# -----------------------------------------------------------------------------
# Integrationen
# -----------------------------------------------------------------------------
HOME_ASSISTANT_URL=http://homeassistant.local:8123
HOME_ASSISTANT_TOKEN=eyJhbGci...

FRIGATE_URL=http://frigate.local:5000

# -----------------------------------------------------------------------------
# RAG (Wissensspeicher)
# -----------------------------------------------------------------------------
RAG_ENABLED=true
# RAG_CHUNK_SIZE=512
# RAG_CHUNK_OVERLAP=50
# RAG_TOP_K=20
# RAG_SIMILARITY_THRESHOLD=0.4
RAG_HYBRID_ENABLED=true              # Dense + BM25 via RRF
# RAG_HYBRID_BM25_WEIGHT=0.5
# RAG_HYBRID_DENSE_WEIGHT=0.5
# RAG_HYBRID_FTS_CONFIG=german       # simple/german/english
RAG_CONTEXT_WINDOW=1                 # Benachbarte Chunks pro Richtung

# -----------------------------------------------------------------------------
# Agent Loop (ReAct — Multi-Step Tool Chaining)
# -----------------------------------------------------------------------------
AGENT_ENABLED=false
# AGENT_MAX_STEPS=12
# AGENT_STEP_TIMEOUT=30.0
# AGENT_TOTAL_TIMEOUT=120.0
# AGENT_MODEL=                       # Optional: eigenes Modell für Agent
# AGENT_OLLAMA_URL=                  # Optional: separate Ollama-Instanz

# -----------------------------------------------------------------------------
# Satellite System
# -----------------------------------------------------------------------------
WAKE_WORD_DEFAULT=hey_renfield
WAKE_WORD_THRESHOLD=0.5

# -----------------------------------------------------------------------------
# Audio Output Routing
# -----------------------------------------------------------------------------
# Hostname/IP die externe Dienste (z.B. HA) erreichen können
ADVERTISE_HOST=192.0.2.159
ADVERTISE_PORT=80

# -----------------------------------------------------------------------------
# MCP Server
# -----------------------------------------------------------------------------
MCP_ENABLED=true
WEATHER_ENABLED=true
SEARCH_ENABLED=true
NEWS_ENABLED=true
JELLYFIN_ENABLED=true
RADIO_ENABLED=true
DLNA_MCP_ENABLED=true
N8N_MCP_ENABLED=true
HA_MCP_ENABLED=true
PAPERLESS_ENABLED=true
EMAIL_MCP_ENABLED=true

# MCP-Server URLs (nicht-sensitiv)
# DLNA_MCP_URL=http://host.docker.internal:9091/mcp  # Default
N8N_API_URL=http://192.0.2.78:5678/api/v1
SEARXNG_API_URL=http://gpu-server.local:3002
PAPERLESS_API_URL=http://paperless.local:8000
# PAPERLESS_PUBLIC_URL=https://paperless.example.org  # Link-Basis für den Browser; leer = PAPERLESS_API_URL

# MCP-Server Secrets: In Produktion als Docker Secrets!
# NEWSAPI_KEY=...             → secrets/newsapi_key
# JELLYFIN_USER_ID=...        → secrets/jellyfin_user_id
# N8N_API_KEY=...             → secrets/n8n_api_key
# PAPERLESS_API_TOKEN=...     → secrets/paperless_api_token
# MAIL_PRIMARY_PASSWORD=...   → secrets/mail_primary_password
# PRESENCE_WEBHOOK_SECRET=... → secrets/presence_webhook_secret  (auto-gen via generate-secrets.sh)

```

---

**Hinweis:** Passe die Werte an deine Umgebung an und committe NIE echte Secrets ins Repository!
