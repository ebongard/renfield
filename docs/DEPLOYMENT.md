# Produktives Deployment von Renfield

Diese Anleitung beschreibt das Deployment von Renfield auf einem Server mit NVIDIA GPU.

**Zielserver:** `renfield.local`

---

## Voraussetzungen

- Ubuntu 22.04 LTS (oder vergleichbar)
- Docker und Docker Compose
- NVIDIA GPU mit installierten Treibern
- Mindestens 8GB RAM
- Mindestens 50GB Festplattenspeicher

---

## Schritt 1: Server vorbereiten

### 1.1 SSH-Verbindung herstellen

```bash
ssh user@renfield.local
```

### 1.2 System aktualisieren

```bash
sudo apt update && sudo apt upgrade -y
```

### 1.3 NVIDIA-Treiber prüfen

```bash
nvidia-smi
```

Sollte GPU-Informationen anzeigen. Falls nicht installiert:

```bash
sudo apt install nvidia-driver-535 -y
sudo reboot
```

---

## Schritt 2: NVIDIA Container Toolkit installieren

```bash
# GPG Key hinzufügen
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | \
  sudo gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg

# Repository hinzufügen
curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | \
  sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' | \
  sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list

# Toolkit installieren
sudo apt update
sudo apt install -y nvidia-container-toolkit

# Docker für NVIDIA konfigurieren
sudo nvidia-ctk runtime configure --runtime=docker

# Docker neu starten
sudo systemctl restart docker
```

### 2.1 GPU-Zugriff in Docker testen

```bash
   docker run  --rm --gpus all nvidia/cuda:12.9.0-runtime-ubuntu22.04  nvidia-smi
```

Sollte die GPU-Informationen anzeigen.

---

## Schritt 3: Renfield Repository klonen

```bash
# Projektverzeichnis erstellen
sudo mkdir -p /opt/renfield
sudo chown $USER:$USER /opt/renfield
cd /opt/renfield

# Repository klonen
git clone https://github.com/ebongard/renfield.git .
```

---

## Schritt 4: Umgebungsvariablen konfigurieren

### 4.1 .env-Datei erstellen

```bash
cp .env.example .env
nano .env
```

### 4.2 Wichtige Einstellungen anpassen

```bash
# =============================================================================
# PRODUKTION - renfield.local
# =============================================================================

# -----------------------------------------------------------------------------
# Datenbank-Passwort, SECRET_KEY, Admin-Passwort und HA-Token
# -----------------------------------------------------------------------------
# NICHT hier setzen: docker-compose.prod*.yml liest sie als Docker-Secrets aus
# secrets/ (./bin/generate-secrets.sh, Schritt 7). Ein Wert in .env überschreibt
# die Secret-Datei — beim Postgres-Passwort nur im Backend, nicht im
# Postgres-Container (POSTGRES_PASSWORD_FILE), und die Verbindung scheitert.

# -----------------------------------------------------------------------------
# Security
# -----------------------------------------------------------------------------
CORS_ORIGINS=https://renfield.local,http://renfield.local

# -----------------------------------------------------------------------------
# Authentifizierung
# -----------------------------------------------------------------------------
AUTH_ENABLED=true
ALLOW_REGISTRATION=false
DEFAULT_ADMIN_USERNAME=admin
# DEFAULT_ADMIN_PASSWORD -> secrets/default_admin_password

# WebSocket Security (Authentifizierung folgt AUTH_ENABLED — kein eigener Schalter)
WS_RATE_LIMIT_ENABLED=true

# -----------------------------------------------------------------------------
# Ollama LLM (lokal mit GPU)
# -----------------------------------------------------------------------------
OLLAMA_URL=http://ollama:11434
OLLAMA_CHAT_MODEL=qwen3:14b
OLLAMA_RAG_MODEL=qwen3:14b
OLLAMA_EMBED_MODEL=qwen3-embedding:4b
OLLAMA_INTENT_MODEL=qwen3:8b
OLLAMA_NUM_CTX=32768

# -----------------------------------------------------------------------------
# Sprache & Voice
# -----------------------------------------------------------------------------
DEFAULT_LANGUAGE=de
SUPPORTED_LANGUAGES=de,en
WHISPER_MODEL=base
PIPER_VOICES=de:de_DE-thorsten-high,en:en_US-amy-medium
PIPER_DEFAULT_VOICE=de_DE-thorsten-high

# -----------------------------------------------------------------------------
# Home Assistant Integration
# -----------------------------------------------------------------------------
HOME_ASSISTANT_URL=http://homeassistant.local:8123
# HOME_ASSISTANT_TOKEN -> secrets/home_assistant_token

# -----------------------------------------------------------------------------
# Zeroconf/mDNS für Satellites
# -----------------------------------------------------------------------------
ADVERTISE_HOST=renfield.local
ADVERTISE_SCHEME=http   # http|https; http for DLNA-renderer TTS (Samsung can't do self-signed)
ADVERTISE_PORT=8000     # k8s prod uses 80 for the DLNA-TTS URL (see docs/OUTPUT_ROUTING.md)

# -----------------------------------------------------------------------------
# Frigate (optional)
# -----------------------------------------------------------------------------
# FRIGATE_URL=http://frigate.local:5000

# -----------------------------------------------------------------------------
# n8n (optional, via MCP)
# -----------------------------------------------------------------------------
# N8N_MCP_ENABLED=true
# N8N_API_URL=http://n8n.local:5678/api/v1
# N8N_API_KEY -> secrets/n8n_api_key

# -----------------------------------------------------------------------------
# RAG (Knowledge Base)
# -----------------------------------------------------------------------------
RAG_ENABLED=true
UPLOAD_DIR=/app/data/uploads
MAX_FILE_SIZE_MB=50

# -----------------------------------------------------------------------------
# MCP Server (optional)
# -----------------------------------------------------------------------------
MCP_ENABLED=true
# WEATHER_ENABLED=true
# SEARCH_ENABLED=true
# HA_MCP_ENABLED=true

# -----------------------------------------------------------------------------
# Logging
# -----------------------------------------------------------------------------
LOG_LEVEL=INFO
```

### 4.3 Sichere Werte generieren

`./bin/generate-secrets.sh` (Schritt 7) erzeugt Postgres-Passwort, `secret_key` und
Admin-Passwort selbst. Von Hand, z.B. für eine einzelne Secret-Datei:

```bash
# Secret Key generieren
python3 -c "import secrets; print(secrets.token_urlsafe(64))"

# Passwort generieren
openssl rand -base64 32
```

---

## Schritt 5: SSL-Zertifikate erstellen

### Option A: Selbstsigniertes Zertifikat (schnell)

```bash
mkdir -p config/ssl

# Zertifikat erstellen
openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
  -keyout config/ssl/key.pem \
  -out config/ssl/cert.pem \
  -subj "/CN=renfield.local"
```

### Option B: Let's Encrypt (empfohlen für öffentliche Server)

```bash
# Certbot installieren
sudo apt install certbot -y

# Zertifikat anfordern (Port 80 muss erreichbar sein)
sudo certbot certonly --standalone -d renfield.local

# Zertifikate kopieren
sudo cp /etc/letsencrypt/live/renfield.local/fullchain.pem config/ssl/cert.pem
sudo cp /etc/letsencrypt/live/renfield.local/privkey.pem config/ssl/key.pem
sudo chown $USER:$USER config/ssl/*.pem
```

---

## Schritt 6: Nginx-Konfiguration anpassen (optional)

Falls nur HTTP (kein SSL) gewünscht:

```bash
nano config/nginx.conf
```

Ersetze den Inhalt mit:

```nginx
events {
    worker_connections 1024;
}

http {
    upstream backend {
        server backend:8000;
    }

    upstream frontend {
        server frontend:80;
    }

    server {
        listen 80;
        server_name renfield.local;

        # Frontend
        location / {
            proxy_pass http://frontend;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        }

        # Backend API
        location /api {
            proxy_pass http://backend;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            client_max_body_size 100M;
        }

        # WebSocket
        location /ws {
            proxy_pass http://backend;
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection "upgrade";
            proxy_set_header Host $host;
            proxy_read_timeout 86400;
        }

        # Health Check
        location /health {
            proxy_pass http://backend;
            access_log off;
        }
    }
}
```

---

## Schritt 7: Renfield starten

Vor dem ersten Start (und vor jedem Backend-Neubau nach Änderungen an `src/satellite/` oder
`data/wakeword-models/`) den Build-Kontext vorbereiten und die Secrets anlegen:

```bash
./bin/generate-secrets.sh      # secrets/* — ohne diese Dateien startet compose nicht
./bin/stage-backend-build.sh   # Satelliten-Quellen + Wakeword-Modelle nach src/backend/ (#1359)
```

### 7.1 Mit lokalem Ollama (GPU)

```bash
docker compose -f docker-compose.prod.yml --profile ollama-gpu up -d

# Whisper läuft dabei im Backend auf der CPU. Für Whisper auf der GPU die Override-Datei
# dazunehmen (stellt den Dienst backend auf Dockerfile.gpu um, braucht das NVIDIA Container Toolkit):
docker compose -f docker-compose.prod.yml -f docker-compose.gpu.yml --profile ollama-gpu up -d --build
```

### 7.2 Ohne GPU (CPU only)

```bash
docker compose -f docker-compose.prod-cpu.yml up -d
```

### 7.3 Ohne Ollama (externe Instanz)

Falls Ollama auf einem anderen Server läuft:

```bash
# In .env setzen:
# OLLAMA_URL=http://gpu-server.local:11434

docker compose -f docker-compose.prod.yml up -d
```

### 7.4 Build-Prozess verfolgen

```bash
docker compose -f docker-compose.prod.yml logs -f
```

---

## Schritt 8: Ollama-Modelle herunterladen

```bash
# In den Ollama-Container
docker exec -it renfield-ollama ollama pull qwen3:14b
docker exec -it renfield-ollama ollama pull qwen3:8b
docker exec -it renfield-ollama ollama pull qwen3-embedding:4b

# Modelle prüfen
docker exec -it renfield-ollama ollama list
```

---

## Schritt 9: Installation prüfen

### 9.1 Container-Status

```bash
docker compose -f docker-compose.prod.yml ps
```

Alle Container sollten "Up" sein.

### 9.2 Health-Check

```bash
curl http://renfield.local/health
```

Sollte `{"status":"ok","prompt_hashes":{...}}` zurückgeben. Abhängigkeiten (Datenbank, Redis, Ollama) prüft `/health/ready` am Backend.

### 9.3 GPU-Nutzung prüfen

```bash
# Auf dem Host
nvidia-smi

# Im Backend-Container
docker exec renfield-backend python -c "import torch; print(f'CUDA available: {torch.cuda.is_available()}')"
```

---

## Schritt 10: Erster Login

1. Browser öffnen: `http://renfield.local` (oder `https://`)
2. Mit Admin-Credentials anmelden:
   - Username: `admin` (oder wie in .env konfiguriert)
   - Passwort: wie in .env konfiguriert
3. **WICHTIG:** Admin-Passwort sofort ändern!

---

## Schritt 11: Systemd-Service (optional)

Für automatischen Start bei Systemboot:

```bash
sudo nano /etc/systemd/system/renfield.service
```

```ini
[Unit]
Description=Renfield AI Assistant
Requires=docker.service
After=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/opt/renfield
ExecStart=/usr/bin/docker compose -f docker-compose.prod.yml up -d
ExecStop=/usr/bin/docker compose -f docker-compose.prod.yml down
TimeoutStartSec=0

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable renfield
```

---

## Wartung

### Logs anzeigen

```bash
cd /opt/renfield
docker compose -f docker-compose.prod.yml logs -f backend
docker compose -f docker-compose.prod.yml logs -f --tail=100
```

### Neustart

```bash
docker compose -f docker-compose.prod.yml restart
```

### Update

```bash
cd /opt/renfield
git pull
docker compose -f docker-compose.prod.yml up -d --build
```

**Compose-Instanz aus fertigen Bildern.** Eine Einzelhost-Instanz, die ihre Bilder von der
Baubox bezieht, erreicht `bin/deploy-production.sh` nicht — sie fällt still zurück. Aktualisiert wird sie mit
`bin/update-compose-instance.sh`: Sicherung (`pg_dump -Fc` + `.env`, ein Zeitstempel), Bildkopie Baubox → Ziel,
neue Marken in die `.env`, dann dasselbe Migrations-Tor wie im Cluster (Kopf im NEUEN Bild gegen `alembic current`;
ohne `--migrate` Abbruch und alte `.env` zurück, eine unlesbare Abfrage besteht nie), Neustart mit Gesundheitsprüfung.
`--prune-old` behält neben den neuen Bildern das jüngste andere je Art als Rückfallziel; `--rollback <zeitstempel>`
setzt die gesicherte `.env` zurück (die Datenbank nicht — der passende Dump wird genannt); `--dry-run` zeigt nur.

```bash
bin/update-compose-instance.sh --target <host> --dir '~/renfield-<instanz>' \
  --compose-file docker-compose.<instanz>.yml --env-script env.sh \
  --backend-tag <datum-marke> --frontend-tag <datum-marke> --migrate
```

### Backup

```bash
# Datenbank-Backup
docker exec renfield-postgres pg_dump -U renfield renfield > backup_$(date +%Y%m%d).sql

# Volumes sichern
docker run --rm -v renfield_postgres_data:/data -v $(pwd):/backup alpine \
  tar czf /backup/postgres_data_$(date +%Y%m%d).tar.gz /data
```

### Datenbank wiederherstellen

```bash
docker exec -i renfield-postgres psql -U renfield renfield < backup_YYYYMMDD.sql
```

---

## Troubleshooting

### Container startet nicht

```bash
docker compose -f docker-compose.prod.yml logs backend
```

### GPU nicht erkannt

```bash
# NVIDIA Container Runtime prüfen
docker info | grep -i nvidia

# GPU im Container testen
docker run --rm --gpus all nvidia/cuda:12.9.0-runtime-ubuntu22.04 nvidia-smi
```

### Whisper/Piper laden langsam

Beim ersten Start lädt faster-whisper das Whisper-Modell herunter (Hugging-Face-Cache,
Volume `huggingface_cache`). Das kann einige Minuten dauern. Die Piper-Stimmen sind ins
Image gebacken.

```bash
# Whisper-Modelle prüfen
docker exec renfield-backend ls -la /root/.cache/huggingface/hub/

# Piper-Stimmen prüfen
docker exec renfield-backend ls -la /usr/share/piper/voices/
```

### WebSocket-Verbindungsfehler

```bash
# Nginx-Logs prüfen
docker logs renfield-nginx

# WebSocket-Konfiguration in nginx.conf prüfen
```

### Ollama nicht erreichbar

```bash
# Ollama-Container prüfen
docker logs renfield-ollama

# Verbindung testen
docker exec renfield-backend curl http://ollama:11434/api/tags
```

---

## Sicherheitshinweise

1. **Passwörter:** Alle Default-Passwörter in `.env` ändern
2. **Firewall:** Nur Port 80/443 von außen erreichbar machen
3. **SSL:** In Produktion immer HTTPS verwenden
4. **Updates:** Regelmäßig `git pull` und Container rebuilden
5. **Backups:** Datenbank regelmäßig sichern
6. **Monitoring:** Container-Logs überwachen

---

## Ressourcenverbrauch

| Komponente | RAM | GPU-VRAM | CPU |
|------------|-----|----------|-----|
| PostgreSQL | ~200MB | - | niedrig |
| Redis | ~50MB | - | niedrig |
| Backend | ~2GB | ~2-4GB | mittel |
| Frontend | ~100MB | - | niedrig |
| Ollama | ~4-8GB | ~4-8GB | hoch bei Inferenz |
| Nginx | ~20MB | - | niedrig |
| **Gesamt** | **~7-11GB** | **~6-12GB** | - |

---

## Nächste Schritte

1. [ ] Home Assistant Token erstellen und in .env eintragen
2. [ ] Satellites einrichten (siehe `src/satellite/README.md`)
3. [ ] Wissensbasis mit Dokumenten füllen
4. [ ] Weitere Benutzer anlegen
5. [ ] Räume konfigurieren

---

Bei Fragen: https://github.com/ebongard/renfield/issues
