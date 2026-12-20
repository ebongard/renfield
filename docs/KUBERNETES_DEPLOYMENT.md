# Kubernetes Deployment

Renfield on the private K8s cluster (`my-cluster` context) with GPU-accelerated LLM inference.

## Cluster Inventory

| Node | IP | Role | GPU |
|------|-----|------|-----|
| control-plane | 192.0.2.213 | Control plane | — |
| gpu-node-1 | 192.0.2.180 | Worker | 1× RTX 5070 Ti (16 GB) |
| gpu-node-2 | 192.0.2.148 | Worker | **none** — the name is historical, no passthrough |
| gpu-node-3 | 192.0.2.254 | Worker | 1× RTX 4060 Ti (16 GB), voice-server |

Re-measured 2026-09-18. The second card in gpu-node-1 (RTX 5060 Ti) died with **Xid 79**
and is gone, so there is no free GPU slot. Full inventory, what runs where, and the two
compatibility limits that decide which cards can be bought at all:
[`GPU_TOPOLOGY.md`](GPU_TOPOLOGY.md).

**Infrastructure:**

- K8s v1.35.3, containerd, Calico CNI
- Storage: Longhorn (default `longhorn` SC, 3 replicas on the two worker disks)
- Load Balancer: MetalLB L2 mode, IP pool `192.0.2.230–240`; Traefik LB at `192.0.2.230` on ports 80 and 443
- Ingress: Traefik v3.3 with both the `kubernetesingress` and `kubernetescrd` providers enabled (lives in the sibling `private_k8s/` repo)
- GPU: NVIDIA device plugin DaemonSet on gpu-node-3 (`nvidia.com/gpu: 1`); gpu-node-1 allocates via a **DRA claim** (`ollama-gpu-5070ti`) because the plugin could no longer allocate after the Xid 79 failure; gpu-node-2 has none
- LLM models: NFS `192.0.2.9:/mnt/data/llm` → `/mnt/llm` on both workers, hostPath-mounted into Ollama pods
- Chat/vision LLM: **not in the cluster** — llama.cpp on the 5090 host `gpu-server.local:8081` (systemd unit in `deploy/cuda-host/`, see `GPU_TOPOLOGY.md` §2); the backend's `wait-for-deps` init container waits for the `/health` of the configured `LLM_OPENAI_BASE_URL` (and, always time-bounded, for `OLLAMA_EMBED_URL`)
- GPU fallback: Host D (V100 + RTX 4060 Ti) takes over the 5090, the cluster Ollama or the voice-server by hand — `bin/gpu-failover.sh`, runbook [`GPU_FAILOVER.md`](GPU_FAILOVER.md).

Cluster-wide Traefik changes (entrypoints, TLS, CRDs) are tracked in `../private_k8s/traefik.yaml` and `../private_k8s/traefik-crds.yaml`; this document only covers the renfield-namespace workload.

## Architecture

```
                        LAN (192.0.2.0/24)
                               │
                 ┌─────────────┼─────────────┐
          mDNS announce       LB IP       Satellites / browsers
       renfield.local  ←──  .230  ──►  wss://renfield.local/ws/satellite
                               │              https://renfield.local/
                               ▼
                         ┌───────────┐
                         │  Traefik  │ :80 → RedirectScheme → :443
                         │  (ingress)│ :443 → TLS (renfield-tls)
                         └─────┬─────┘ (:80 /api/voice/tts-cache stays http)
              /api,/ws,/health │ /
                  ┌────────────┴───┐
                  ▼                ▼
           ┌────────────┐  ┌───────────┐
           │  Backend   │  │  Frontend │
           │  (FastAPI) │  │  (Nginx)  │
           │   :8000    │  │    :80    │
           └─┬────┬────┬┘  └───────────┘
             │    │    │
      ┌──────┘    │    └──────────┐
      │           │               │
      ▼           ▼               ▼
 ┌────────┐  ┌────────┐     ┌──────────┐
 │Postgres│  │ Redis  │     │  Ollama  │
 │CNPG 3× │  │ (PVC)  │     │ 1 pod,   │
 │ -r1-rw │  └────────┘     │ DRA GPU  │
 └────────┘       ▲         └──────────┘
      ▲           │ Streams
      └─────┬─────┘
  document-worker, pdf-split-worker (same image, no ingress)

  Backend ──http──► llama-server gpu-server.local:8081 (chat + vision,
                    outside the cluster, see GPU_TOPOLOGY.md §2)

  Backend calls:
      ▲           ▲               ▲
      │ http      │ 9091/mcp      │ 9092/mcp   (streamable-http)
  SearXNG    ┌────┴───────┐  ┌────┴────────┐
  (cluster)  │ DLNA-MCP   │  │ Samsung-MCP │  both hostNetwork (LAN
             └────────────┘  └─────────────┘  discovery / TV control)
             ┌────────────┐
             │ mDNS       │ hostNetwork → publishes renfield.local
             │ Responder  │ to LAN (singleton)
             └────────────┘
```

## Container Images

| Service | Image | Notes |
|---------|-------|-------|
| Backend | `your-registry.example/renfield/backend:latest` | CPU image (~3.5 GB). Includes wake-word models and the satellite sources (OTA) |
| Frontend | `your-registry.example/renfield/frontend:latest` | Nginx serving React SPA (vite-plugin-pwa PWA). `nginx.conf` serves `sw.js`/`registerSW.js`/`index.html`/manifest `no-cache` and content-hashed bundles `immutable` — required for new deploys to reach the browser; see deploy-production skill → "Frontend PWA cache propagation" |
| PostgreSQL | `pgvector/pgvector:pg16` | pgvector for embedding search. Single-node StatefulSet, now only for Paperless + the digital twin; the app DB runs on the HA CloudNativePG cluster — see "Postgres HA (CloudNativePG)" below |
| Redis | `redis:7-alpine` | Message queue + cache (AOF enabled) |
| Ollama | `ollama/ollama:latest` | LLM inference, requires GPU |
| SearXNG | `searxng/searxng` (digest-pinned, == `2026.8.29`) | In-cluster metasearch. Engine set tuned for a datacenter egress IP (scraper engines CAPTCHA-block → backbone is Bing + Google-CSE, the rest best-effort; limiter stays OFF — it rejects the backend's `format=json`). **Per-instance — see note below.** |
| DLNA-MCP | `your-registry.example/renfield/dlna-mcp:v0.1.1` | Dedicated small image; ENTRYPOINT `renfield-mcp-dlna` (streamable-http) |
| Samsung-MCP | `your-registry.example/renfield/samsung-mcp:v0.1.0` | hostNetwork Samsung TV MCP |
| mDNS responder | `debian:bookworm-slim` | Installs avahi at container start; small, runs once per lifecycle |

Harbor is the registry. A `harbor-pull-secret` of type `kubernetes.io/dockerconfigjson` lives in the renfield namespace and is referenced by every pod that pulls from there.

**SearXNG is per-instance.** Each Renfield instance runs its **own** dedicated SearXNG in its own namespace so web search is isolated (independent lifecycle, no shared engine-suspension state): the household in `renfield` (`k8s/searxng.yaml`), and the **xidra business instance** in `renfield-xidra` (its manifest lives in the private **`x-ren`** repo, `x-ren/k8s/searxng.yaml` (moved there 2026-09-13 — it used to sit in the gitignored `k8s/xidra/`, i.e. versioned nowhere)). Each backend points at its local instance via `SEARXNG_API_URL`/`SEARXNG_INSTANCES` (household → `searxng.renfield.svc`; xidra → `searxng.renfield-xidra.svc`). An engine-config change must be mirrored to **both** manifests. The public `searxng/searxng` image needs no `harbor-pull-secret`.

### Why torch+cpu via constraints

**Second constraint file (#1788):** every heavy layer also installs under `src/backend/constraints.lock.txt`, the generated full package set of a known-good image. A rebuild therefore reproduces the tested set instead of moving ~30 packages across open lower bounds; `bin/deploy-production.sh` checks every built image against its own lock before the push (step 2a), and `bin/refresh-backend-lock.sh` is the only way to change it (full suite in the image + pip-audit first). `constraints.txt` stays hand-written — it carries the torch `+cpu` pins and the `transformers<5` cap with their rationale. A lock refresh rebuilds all layers.

The backend image had ballooned to 7.5 GB because transitive deps in `docling`, `easyocr`, and `transformers` upgraded torch to a CUDA build, dragging in `nvidia/*` wheels (2.7 GB) and `triton` (641 MB). `src/backend/constraints.txt` pins `torch`/`torchaudio`/`torchvision` to `+cpu` wheels from the PyTorch CPU index so pip's resolver cannot upgrade. Final image: ~3.5 GB, which pushes through Harbor's proxy without the 504 timeouts that the old layer had.

**`transformers` must stay capped `<5`** (`requirements.txt`). Since the torch pin holds at the **2.6.0 +cpu** wheel, an unbounded `transformers` resolves to a 5.x release that references `torch.float8_e8m0fnu` (added only in torch ≥ 2.7). That breaks the Docling import chain at runtime (`AttributeError: module 'torch' has no attribute 'float8_e8m0fnu'` → `Could not import module 'AutoProcessor'` → "Docling nicht installiert"), so **every** document fails processing (`status=failed`). `transformers>=4.47.0,<5` resolves to 4.57.x (with `huggingface_hub` 0.36.x), which `docling-ibm-models` (`>=4.42`) accepts and which keeps `rt_detr_v2` support. Only the **document-worker** runs Docling, so a worker-only image roll fixes this with zero API downtime. Reprocess already-failed docs by moving them from the watch-share `processed/` back to `incomming/` (the folder-ingest D2 matrix re-ingests a `failed` row on re-push).

## Manifest Structure

```
k8s/
├── namespace.yaml                  Namespace renfield
├── secrets.yaml.example            16 app secret keys + harbor-pull-secret (TEMPLATE)
├── configmap.yaml                  Env vars (endpoints, models, feature flags)
├── postgres.yaml                   StatefulSet + Service + PVC (single-node; still
│                                    serves Paperless + digital-twin DBs)
├── cnpg/                            HA CloudNativePG track for the app DB (applied
│                                    by hand, NOT in kustomization) — see below
├── redis.yaml                      Deployment + Service + PVC
├── ollama.yaml                     Deployment (1 replica, pinned to one GPU node, GPU
│                                    via the DRA claim) + Service
├── ollama-model-prepull-job.yaml   One-shot model pre-pull Job (by hand, NOT in
│                                    kustomization)
├── searxng.yaml                    Deployment + Service + settings ConfigMap
├── dlna-mcp.yaml                   hostNetwork Deployment + ClusterIP Service
├── samsung-mcp.yaml                Samsung TV MCP Deployment + Service
├── mdns-responder.yaml             hostNetwork Deployment (Avahi singleton)
├── backend.yaml                    Deployment + Service + PVC; mounts the
│                                    renfield-mcp-config ConfigMap over
│                                    /app/config/{mcp_servers,agent_roles,mail_accounts}.yaml
├── document-worker.yaml            Document worker (see DOCUMENT_WORKER_SPLIT.md)
├── pdf-split-worker.yaml           PDF-split worker
├── meeting-worker.yaml             Meeting-transcription worker (NOT in kustomization)
├── shared-pvcs.yaml                RWX NFS PVCs shared by backend + workers
├── redis-postgres-netpol.yaml      NetworkPolicy: only app pods reach Redis/Postgres
├── frontend.yaml                   Deployment + Service
├── ingress.yaml                    Two Ingresses: renfield-http (redirect) and
│                                    renfield-https (TLS termination + routing)
├── middleware-https-redirect.yaml  Traefik Middleware CRD (namespace-scoped)
├── backend-tts-cache-route.yaml    Plain-http IngressRoute for the DLNA TTS cache
├── alembic-upgrade-job.yaml        Opt-in Job (NOT applied by default) for
│                                   incremental migrations. Carries NO namespace:
│                                   field — one would override -n and migrate the
│                                   WRONG instance. Pass -n explicitly.
├── legacy-postgres-dump-cronjob.yaml  Nightly pg_dump of the legacy StatefulSet DBs
│                                    (NOT in kustomization)
├── kokoro-tts.yaml / speaches.yaml  Optional TTS/STT services (NOT in kustomization;
│                                    speaches at replicas: 0)
├── ami-embedding-eval-job.yaml     One-shot speaker-embedding eval Job (by hand)
├── redis-auth.secret.example.yaml  Redis password Secret (TEMPLATE)
├── renfield-env-private.secret.example.yaml  Per-instance private config (TEMPLATE)
├── node-iscsi-update-guard.sh      Holds open-iscsi on Longhorn nodes (see incident)
└── kustomization.yaml              `kubectl apply -k k8s/`
```

## Bootstrap vs. Migration — Fresh Install Story

> **As of 2026-12-08:** superseded. `init_db()` (`src/backend/services/database.py`) no
> longer runs `create_all`. An **empty** database is stamped to the revision before the
> schema baseline (`pc20260926_schema_baseline`) and then run through `alembic upgrade head`,
> so the baseline creates tables and raw-SQL indexes alike. An **existing** database is
> never migrated at startup: migrations run as their own Job **before** the rollout
> (`bin/deploy-production.sh … --migrate`, which runs the alembic-upgrade Job with the
> new image). The text below is the earlier state.

Renfield's database bootstrap is **not** `alembic upgrade head`. Old prod used `Base.metadata.create_all()` at startup to materialise the schema from SQLAlchemy models, and applied individual alembic migrations later on top of an already-populated DB. The 41-migration history cannot replay from an empty DB because the baseline revision (`9a0d8ccea5b0`) is an empty stub — all subsequent migrations assume a rich pre-existing schema.

For K8s this means:

- The backend bootstraps itself on first boot: `init_db()` → `Base.metadata.create_all()` → `_ensure_alembic_baseline()` stamps `alembic_version` to the current head if empty.
- **No `migrate` init container** on the backend deployment. Adding one that runs `alembic upgrade head` on a fresh DB would re-expose the broken chain.
- Incremental migrations (when a new version of the backend ships a new migration) are applied by hand, using the opt-in `k8s/alembic-upgrade-job.yaml`:

  ```bash
  kubectl -n <namespace> apply -f k8s/alembic-upgrade-job.yaml   # renfield | renfield-xidra
  kubectl -n renfield logs -f job/alembic-upgrade
  kubectl -n renfield delete job alembic-upgrade
  ```

A follow-up that consolidates all 41 migrations into a single clean baseline is tracked separately.

## Postgres HA (CloudNativePG)

The app database runs on a 3-instance **CloudNativePG (CNPG)** cluster with
streaming replication, quorum-based synchronous commit, automatic failover, and
external S3 PITR backups. Manifests + the full phased runbook live in
**`k8s/cnpg/`** (`README.md` there is the source of truth).

Scope + status:

- **Scope is the renfield app DB only.** Paperless (`paperlessdb`) and the
  digital-twin DB stay on the legacy `postgres` StatefulSet, which keeps running
  for them.
- **LIVE on both instances.** Household (`ns renfield`) cut over 2026-08-25,
  xidra (`ns renfield-xidra`) the same day (Phase 6). `DATABASE_URL` points at
  `@renfield-pg-r1-rw` (services: `<cluster>-rw`/`-ro`/`-r`). Applied by hand,
  phase by phase — the `k8s/cnpg/` files are deliberately **not** in
  `kustomization.yaml`.
- **Cluster name carries an `-r1` suffix** on both instances since the
  2026-09-12 recovery (below). Decided: no rename back — a rename is a restore,
  and an outage for a cosmetic name is not worth it. `-r1` is the name.
- **pgvector image:** the stock CNPG operand has no pgvector, so a thin custom
  image (`k8s/cnpg/Dockerfile.pgvector`) adds `postgresql-16-pgvector`.
- **Backups:** base backups + WAL archiving go to the Garage S3 server on the NAS
  (`renfield-pg-backups` / `xidra-pg-backups`) for PITR, plus a nightly
  `pg_dump` → NFS fallback. **Restore procedure:
  `k8s/cnpg/90-recovery-cluster.yaml`** — a Cluster manifest with the runbook in
  its header comment. Rehearsed 2026-08-25, used in anger 2026-09-12.
- **Known ceiling:** the single control-plane node bounds real availability until
  the control plane is also HA (separate track).

### Incident 2026-09-11 — `unattended-upgrades` restarting iscsid

Both clusters went down for ~21.5 h. Worth reading before touching node packages
or the WAL sizing:

1. `apt-daily-upgrade` restarted `iscsid` on gpu-node-1 and gpu-node-2
   (06:17:44 / 06:19:39 UTC). Longhorn attaches **every** volume through that
   initiator, so the sessions tore down and replicas faulted seconds later.
2. `longhorn-pg` runs `numberOfReplicas: 1` (PG replicates at its own layer), so
   there was no second copy — instance `renfield-pg-3` died in BOTH namespaces.
3. Its CNPG HA replication slot then pinned WAL on the primary, because
   `max_slot_wal_keep_size` was unset (= unlimited).
4. `archive_timeout: 5min` forces a WAL segment switch every 5 minutes, so the
   cluster generates ~4.6 GB WAL/day **even while idle**. The dedicated 2Gi WAL
   volume filled in ~10 hours and both primaries hit
   `PANIC: could not write to file "pg_wal/xlogtemp": No space left on device`.

Fixes applied: **`k8s/node-iscsi-update-guard.sh`** (run on every Longhorn
storage node — holds `open-iscsi` and blacklists it in unattended-upgrades; it
also documents how to upgrade that package deliberately), `max_slot_wal_keep_size:
2GB` in both Cluster manifests, WAL volumes 2Gi → 8Gi, and the worker VM disks
grown to 140G/140G/160G (they were 100% allocated, which is what left Longhorn
unable to reschedule the faulted replica in the first place).

Still open: **alerting**. Nothing noticed for 21.5 hours. That gap matters more
than any of the above.

*As of 2026-12-08:* the scheduled-task engine now alerts once per streak of
consecutive task failures (with a recovery notice), and the built-in task
"Externe Erreichbarkeitsprüfung" (`watchdog`, targets in `WATCHDOG_TARGETS`)
probes configured endpoints and feeds that alerting. See
`.claude/rules/scheduled-tasks.md`.

> **Auth-on instances (`AUTH_ENABLED=true` / `RENFIELD_ENV=production`):** the v2.20.0 boot
> guard (`fail_closed_on_insecure_jwt_key`) validates `SECRET_KEY` at `Settings()` init, which
> fires for *every* backend-image workload — not just the API, but the `document-worker` and the
> `alembic-upgrade` Job (they import the config). All three manifests inject `secret-key` from
> `renfield-secrets` (`optional: true` → inject-if-present, so auth-off installs are unaffected).
> Any new backend-image Job/CronJob must do the same or it crashes with *"SECRET_KEY is insecure:
> still the placeholder default"*. Provision a strong `secret-key` (≥32 random chars) **before**
> arming `RENFIELD_ENV=production`, and flip `AUTH_ENABLED` (it covers the WebSocket
> surface too — the separate `WS_AUTH_ENABLED` is retired).

## Secrets

The `renfield-secrets` Secret holds:

| Key | Purpose |
|-----|---------|
| `postgres-password` | PostgreSQL password |
| `secret-key` | FastAPI session signing key |
| `default-admin-password` | Initial admin password (surface once; rotate on first login) |
| `home-assistant-token` | HA long-lived access token |
| `newsapi-key` | NewsAPI |
| `jellyfin-api-key` / `jellyfin-user-id` | Jellyfin |
| `n8n-api-key` | n8n workflow API |
| `paperless-api-token` | Paperless-ngx |
| `mail-regfish-password` | Email (Regfish) |
| `mail-primary-password` | Primary mail account (IMAP/SMTP, read by the backend + mail MCP) |
| `internal-auth-verify-secret` | Optional; gates `POST /api/internal/auth/verify` — must match the voice-server side (see `SECRETS_MANAGEMENT.md`) |
| `llm-openai-api-key` | Optional; key for an OpenAI-compatible LLM endpoint (llama-server accepts any non-empty string) |
| `secret-key-previous` | Optional; previous signing key during a `SECRET_KEY` rotation |
| `presence-webhook-secret` | Shared secret signed into the `X-Webhook-Secret` header when the backend dispatches presence events to `PRESENCE_WEBHOOK_URL` — only required if presence webhooks are enabled |

Apply imperatively with real values rather than committing `secrets.yaml`:

```bash
kubectl -n renfield create secret generic renfield-secrets \
  --from-literal=postgres-password="…" \
  --from-literal=secret-key="$(openssl rand -hex 32)" \
  …
```

## ConfigMap

Environment variables in `renfield-env` (excerpt):

```yaml
DATABASE_URL: postgresql+asyncpg://renfield:…@renfield-pg-r1-rw:5432/renfield   # CNPG primary
OLLAMA_URL: http://ollama:11434
REDIS_URL: redis://redis:6379
DLNA_MCP_URL: http://dlna-mcp:9091/mcp
SEARXNG_API_URL: http://searxng:8080   # this instance's own SearXNG (xidra → searxng.renfield-xidra.svc)
HOME_ASSISTANT_URL: http://192.0.2.80:8123
JELLYFIN_URL: http://192.0.2.123:8096
OLLAMA_CHAT_MODEL: qwen3:14b
OLLAMA_EMBED_MODEL: qwen3-embedding:4b
# + feature flags (AGENT_ENABLED, MCP_ENABLED, *_MCP_ENABLED, RAG_ENABLED, …)
# + satellite version (SATELLITE_LATEST_VERSION)
```

A separate ConfigMap `renfield-mcp-config` provides the runtime versions of `mcp_servers.yaml`, `agent_roles.yaml`, and `mail_accounts.yaml` mounted at `/app/config/`. The image no longer ships duplicates of these files (#437) — the ConfigMap is the only source on the cluster, the top-level `config/` directory is the only source in the repo. On a first install the ConfigMap is created from `config/*.yaml`. On an existing cluster never rebuild it from files (the live `mail_accounts.yaml` is not the committed default): swap only the changed key, as described in the `deploy-production` skill.

> **`kg_scopes.yaml`:** no longer mounted (#1733). The code stopped reading it earlier; a ConfigMap of an existing cluster may still carry the key, which is harmless and can be removed once every deployment runs the manifests without the mount.

## TLS / HTTPS

- Self-signed cert generated locally (CN=`renfield.local`, SANs include `*.renfield.local` and `192.0.2.230`) stored as `renfield-tls`.
- Traefik's `websecure` entrypoint on `:443` is configured cluster-wide (`private_k8s/traefik.yaml`).
- `renfield-http` ingress matches only the `web` entrypoint and attaches the `https-redirect` Middleware (`RedirectScheme { scheme: https, permanent: true }`).
- `renfield-https` ingress matches only `websecure` and carries the `spec.tls` block + `router.tls: "true"` annotation.
- Cluster-wide HTTP→HTTPS would break other ingresses (Longhorn, Traefik dashboard) that serve plain `.test.local` hosts — hence the per-ingress middleware approach.

A follow-up will introduce cert-manager with Let's Encrypt.

## LAN DNS

Satellites and browsers resolve `renfield.local` via multicast DNS. The `mdns-responder` pod runs Avahi on a worker's host network and publishes `renfield.local → 192.0.2.230`; it is a singleton (only one Avahi per name on the LAN).

For clients whose resolvers bypass mDNS (e.g., `getent hosts renfield.local` via DNS-only on some systems), the site's upstream DNS also carries the record.

## Cross-cluster service exposure (LLM / voice)

Some GPU-backed services in the `renfield` namespace are exposed to **other clusters** on the LAN over Traefik `*.test.local` hostnames (VIP `192.0.2.230`), not just to in-cluster pods. Today the external consumer is the **Reva** prod cluster (`10.0.0.0/24`), which uses this cluster as its router/embeddings + voice tier:

| Hostname | Backend Service | Port | External consumer |
|---|---|---|---|
| `ollama.test.local` | `ollama` | 11434 | Reva router / embeddings |
| `voice.test.local` | `voice-server` (namespace `voice`) | 8080 | Reva voice (`VOICE_SERVER_URL`) |

The former `llama-agent.test.local` ingress (`llm-agent-external` → `llama-server-agent`) and the in-cluster
`llama-server-agent` / `llama-server-embed` Deployments were retired on 2026-11-18: both sat at 0/0, the agent could
not schedule (it requested 2 GPUs on gpu-node-1, which allocates none) and embeddings had long moved to Ollama. The
chat/vision LLM runs **outside the cluster** on the 5090 host `gpu-server.local:8081` (see `docs/GPU_TOPOLOGY.md` §2).

> In-cluster Renfield (`backend`) reaches these same services via ClusterIP Services and does **not** use these ingresses: `ollama:11434`, and the shared voice-server through its anonymous listener `voice-server-anon.voice:8081` (the household's `VOICE_SERVER_URL` in `k8s/configmap.yaml`; fenced by a NetworkPolicy in namespace `voice`).
>
> The voice ingress routes the **whole** path `/` of port 8080. That is why the voice-server's Prometheus metrics (#1642) are not a route there but have their own port 9100 and their own Service `voice-server-metrics`, which no ingress points at; a NetworkPolicy admits only the Prometheus agent's namespace `renfield-monitoring`. The manifests are in the private cluster repository, directory `voice-server/`.

**Security — IP allowlist.** `ollama` and `voice-server` have no built-in auth, so these ingresses are gated by a Traefik `IPAllowList` middleware (`llm-ingress-allowlist`; one copy in namespace `renfield` for `ollama`, one in namespace `voice` for `voice-server`) restricting the source to the consuming cluster's subnet — otherwise any LAN host could drive unauthenticated, uncapped inference on the GPU (DoS / cost-abuse).

```yaml
apiVersion: traefik.io/v1alpha1
kind: Middleware
metadata: { name: llm-ingress-allowlist, namespace: renfield }
spec:
  ipAllowList:
    sourceRange:
      - 10.0.0.0/24      # placeholder — the real consumer-cluster subnet (append more here)
```
Attached per-ingress via `traefik.ingress.kubernetes.io/router.middlewares: renfield-llm-ingress-allowlist@kubernetescrd`.

**Prerequisite:** `traefik-web-service` must run `externalTrafficPolicy: Local`. With MetalLB-L2 + the default `Cluster` policy, kube-proxy SNATs the client to a node IP before Traefik sees it, so `IPAllowList` (which matches the direct TCP remote) would gate node IPs and fail silently. The consuming cluster appears by its **node** LAN IP (Calico `natOutgoing` SNATs the pod IP), so allowlist on the node subnet, not pod IPs.

Manifests live in the cluster repo (`private_k8s/renfield-llm-voice-ingress.yaml`, `private_k8s/traefik.yaml`). Cross-referenced from Reva at `docs/operations/security-hardening.md` §11.

## Deploy Sequence

```bash
# 1. Namespace
kubectl apply -f k8s/namespace.yaml

# 2. Harbor pull secret (from a docker config with harbor auth)
cat ~/.docker/config.json | kubectl -n renfield create secret generic \
  harbor-pull-secret --type=kubernetes.io/dockerconfigjson \
  --from-file=.dockerconfigjson=/dev/stdin

# 3. App secrets (real values)
kubectl -n renfield create secret generic renfield-secrets \
  --from-literal=postgres-password=… \
  --from-literal=secret-key="$(openssl rand -hex 32)" \
  …

# 4. TLS secret (self-signed for now)
openssl req -x509 -nodes -newkey rsa:2048 -keyout tls.key -out tls.crt -days 3650 \
  -subj "/CN=renfield.local/O=Renfield" \
  -addext "subjectAltName=DNS:renfield.local,DNS:*.renfield.local,IP:192.0.2.230"
kubectl -n renfield create secret tls renfield-tls --cert=tls.crt --key=tls.key
rm tls.{crt,key}

# 5. MCP / agent config ConfigMap
# `mail_accounts.default.yaml` is renamed to `mail_accounts.yaml` in the
# ConfigMap — the mail MCP expects that exact filename. Swap in a real
# accounts file here if you have one.
kubectl -n renfield create configmap renfield-mcp-config \
  --from-file=config/mcp_servers.yaml \
  --from-file=config/agent_roles.yaml \
  --from-file=mail_accounts.yaml=config/mail_accounts.default.yaml

# 6. Everything else via kustomize
kubectl apply -k k8s/

# 7. Watch rollout
kubectl -n renfield get pods -w

# 8. Smoke test
curl -sk https://renfield.local/health          # → {"status":"ok"}
curl -sI http://renfield.local/                 # → 308 → https
```

## Updating

For a new backend image:

```bash
kubectl -n renfield rollout restart deploy/backend
# or pin a specific version
kubectl -n renfield set image deploy/backend backend=your-registry.example/renfield/backend:v1.3.1
```

When the new version contains migrations, the normal path is `bin/deploy-production.sh … --migrate` (it runs the Job below with the NEW image before the rollout and aborts when the image's head and the live revision diverge without `--migrate`). By hand:

```bash
kubectl -n <namespace> apply -f k8s/alembic-upgrade-job.yaml
kubectl -n renfield logs -f job/alembic-upgrade
kubectl -n renfield delete job alembic-upgrade
```

The Job has two steps: `alembic upgrade head` for the core chain, then `python -m utils.plugin_migrations upgrade` for the chain of every plugin the instance loads (`PLUGIN_MODULES`; a plugin with tables has its own Alembic chain and version table). It fails when either step does. An instance without such a plugin gets `RENFIELD_PLUGIN_UPGRADE_OK chains=0` from the second step and nothing else happens. The Job mounts the optional Secret `renfield-env-private` as well, because that is where an instance may keep `PLUGIN_MODULES`. The deploy script's gate checks every plugin chain the same way it checks the core chain — head in the built image against the version table in the live database. Details: [`PLUGIN_UI.md`](PLUGIN_UI.md#migrations).

When the new version changes the MCP config set (new file in
`config/`, new ConfigMap key referenced by a manifest), the
`renfield-mcp-config` ConfigMap has to be rewritten before the
manifests are applied — otherwise the pods get stuck in
`ContainerCreating` on a missing subPath. The pattern:

```bash
kubectl -n renfield create configmap renfield-mcp-config \
  --from-file=config/mcp_servers.yaml \
  --from-file=config/agent_roles.yaml \
  --from-file=mail_accounts.yaml=config/mail_accounts.default.yaml \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n renfield rollout restart deploy/backend
```

When retiring a PVC that's attached to a running Deployment (e.g. the
`renfield-data` removal post-#388), roll the Deployment first so the
PVC becomes unbound, then delete it:

```bash
kubectl apply -k k8s/                         # manifest no longer mounts it
kubectl -n renfield rollout status deploy/backend
kubectl -n renfield delete pvc renfield-data  # now unbound
```

Ollama model pulls: drop the model into the NFS share at `192.0.2.9:/mnt/data/llm/.ollama/` and it becomes visible to the Ollama pod; the `ollama-model-prepull` Job can also be re-applied to pull a specific list.

## Not Yet Included

- **cert-manager / real TLS certs** — current deploy uses self-signed
- **HPA** — horizontal scaling for backend
- **NetworkPolicy** — only Redis/Postgres ingress is restricted (`redis-postgres-netpol.yaml`); other pod-to-pod traffic is not
- **Backup** — the app DB has real backups on CNPG (Barman base backups + WAL
  archiving to Garage S3 for PITR, plus a nightly `pg_dump` → NFS) — see
  "Postgres HA (CloudNativePG)". The databases left on the legacy StatefulSet get a
  nightly `pg_dump -Fc` to NFS (`legacy-postgres-dump-cronjob.yaml`), no PITR.
- **Evolution API / WhatsApp** — optional profile
- **Satellite management CRDs** — rollout orchestration for Pi Zero fleet
