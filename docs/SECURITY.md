# Security Documentation

This document describes the security measures implemented in Renfield.

## Security Headers

Both the backend (FastAPI) and frontend (Vite) implement OWASP-recommended security headers.

### Implemented Headers

| Header | Value | Purpose |
|--------|-------|---------|
| `X-Content-Type-Options` | `nosniff` | Prevents MIME type sniffing |
| `X-Frame-Options` | `DENY` | Prevents clickjacking attacks |
| `X-XSS-Protection` | `1; mode=block` | Legacy XSS protection for older browsers |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | Controls referrer information |
| `Permissions-Policy` | See below | Restricts browser features |
| `Cross-Origin-Opener-Policy` | `same-origin` | Spectre/Meltdown protection |
| `Cross-Origin-Embedder-Policy` | `require-corp` | Cross-origin isolation (WASM/SharedArrayBuffer) |
| `Cross-Origin-Resource-Policy` | `same-origin` | Cross-origin isolation |
| `Content-Security-Policy` | See below | XSS and injection prevention |

### Permissions Policy

```
accelerometer=(), camera=(), geolocation=(), gyroscope=(),
magnetometer=(), microphone=(self), payment=(), usb=()
```

- Microphone is allowed for voice input functionality
- All other sensitive APIs are disabled

### Content Security Policy

```
default-src 'self';
script-src 'self' 'unsafe-inline';
style-src 'self' 'unsafe-inline';
img-src 'self' data: blob:;
font-src 'self' data:;
connect-src 'self' ws: wss:;
media-src 'self' blob:;
frame-ancestors 'none';
```

- `unsafe-inline` is required for React's inline styles and Vite-injected scripts
- WebSocket connections (`ws:`, `wss:`) are needed for chat, device, and satellite communication
- `frame-ancestors 'none'` prevents embedding (equivalent to `X-Frame-Options: DENY`)

## Dependency Security

### Supply-chain posture (#684)

Three layers, chosen deliberately for a self-hosted LAN deploy with heavy ML deps:

1. **Immutable source pins.** The in-process `renfield-mcp-*` servers are installed from `archive/<commit-sha>.tar.gz` tarballs, **not** moving `heads/main` (`src/backend/requirements.txt`) — closing the mutable-git-ref hole (a force-push/compromise upstream could otherwise land in the image; this pattern had already shipped stale code via CDN lag). `python-jose[cryptography]` is upper-bounded (`<4`). The frontend ships a committed `package-lock.json`.
2. **A generated lock, refreshed on purpose (#1788, since 2026-12).** `requirements.txt` keeps its `>=` ranges as the *declaration*, but every build installs under `src/backend/constraints.lock.txt` — `name==version` for the whole set of a known-good image (direct-URL archives and pip/setuptools/wheel excluded; no hashes). This **reverses** the earlier "auto-patching ranges" posture (2026-08-24): two outages (2026-10-04 sqlalchemy 2.1, 2026-12 FastAPI's included routers) were its price, and the dev test container could never see the floated set. A deploy is no longer a dependency update: `bin/deploy-production.sh` refuses to push an image whose set differs from its lock. Patches now arrive through **`bin/refresh-backend-lock.sh --upgrade`** — build with an empty lock, full suite IN the image, pip-audit, freeze, review the printed diff, commit. Run it at least **monthly** and whenever pip-audit reports a new advisory; `--keep` after adding a requirement. Design: `docs/design/backend-dependency-lock.md`.
3. **pip-audit gate.** `bin/pip-audit.sh` (or `make audit-backend`) runs `pip-audit` against the **built** backend image — from its own venv inside the container, auditing the image's site-packages by path, so installing the tool cannot upgrade the set it audits — it catches a set that carries a known advisory. It runs inside every lock refresh (a finding blocks the new lock) and should run on every release. A NEW finding is answered by a lock refresh (`--upgrade`, or a raised floor + `--keep`), no longer by "it floats in on the next rebuild". Reviewed-accepted advisories are ignored in the script so it only alarms on something new.

```bash
make audit-backend                 # pip-audit the built backend image (#684)
bin/pip-audit.sh <image-ref>       # audit a specific tag
cd src/frontend && npm audit       # frontend
```

### Known / accepted advisories

Re-review each on the relevant dependency bump.

| Package | Advisory | Status | Notes |
|---------|----------|--------|-------|
| ecdsa | CVE-2024-23342 / PYSEC-2026-1325 | Not exercised | ECDSA side-channel; renfield signs+verifies JWTs with **HS256 (HMAC) only** (`auth_service.ALGORITHM`), so the ECDSA path is never hit. Transitive dep of python-jose. |
| transformers | PYSEC-2025-217, PYSEC-2026-2288/2289/2290 | Fix blocked | Fixes ship only in transformers 5.x, but `transformers<5` is pinned (5.x needs torch≥2.7; prod CPU torch is 2.6 — see requirements.txt). Renfield loads its **own** models (docling / rt_detr_v2), never user-supplied, so the model-deserialization surface is unreachable. Drop the ignore once the torch floor can move. |
| transformers | CVE-2026-9856 / PYSEC-2026-3929 | Fix blocked, not reachable | Path traversal (arbitrary file write) in `save_pretrained()` of tokenizers/processors via `chat_template` dict keys. Fixed only in 5.10.0 — no 4.x backport, blocked by the same `transformers<5` pin. The sink is *saving* a tokenizer/processor; nothing in the backend image does that (renfield, docling, docling-ibm-models, easyocr, speechbrain have no `save_pretrained` caller). Reviewed 2026-09-14; lift with the row above. |
| accelerate | CVE-2026-69112 / PYSEC-2026-3804 | No fix released, not reachable | Path traversal / DoS via sharded-checkpoint `weight_map` in `load_checkpoint_in_model` / `load_checkpoint_and_dispatch`. OSV/GHSA: `<= 1.14.0`, **no patched version**; fix PRs accelerate#4070/#4138 unmerged; 1.15.0 still has the unchecked join (bumping would only silence pip-audit). Only a docling-extras transitive dep: renfield never imports accelerate and transformers 4.57.6 never calls either sink. Reviewed 2026-09-14; lift once a fixed release ships (bring it in with `bin/refresh-backend-lock.sh --upgrade`). |

## OWASP ZAP Testing

Run OWASP ZAP baseline scans:

```bash
# Frontend scan
docker run --rm -t --network host ghcr.io/zaproxy/zaproxy:stable \
  zap-baseline.py -t http://localhost:3000 -I

# Backend API scan
docker run --rm -t --network host ghcr.io/zaproxy/zaproxy:stable \
  zap-baseline.py -t http://localhost:8000 -I
```

### Expected Results

- **Frontend:** 60+ PASS, 0 FAIL
- **Backend:** 64+ PASS, 0 FAIL

## Authentication & Authorization

See [ACCESS_CONTROL.md](ACCESS_CONTROL.md) for details on:
- JWT-based authentication
- Role-Permission Based Access Control (RPBAC)
- Voice as a second factor after the password (per-person consent, `users.voice_second_factor_enabled`)

Both reference instances run with `AUTH_ENABLED=true` and the HttpOnly cookie session + CSRF double-submit
(`AUTH_COOKIE_ENABLED=true`, `k8s/configmap.yaml`). `AUTH_ENABLED` is the single auth flag for REST and WebSocket.

**Tool execution carries the turn's identity.** Every turn on a WebSocket hands the executor the permissions and
`user_id` of its user, resolved per turn: on `/ws/device` that is the user of the handshake token with the rights of
that user's role, and under auth a turn without an active user runs no tool. On the paths without the agent loop
(device socket, REST chat, the legacy chat path, and the satellite when `AGENT_ENABLED=false` or the turn carries a
camera snapshot) only intents that were offered to the classifier are executed (`intent_registry.is_offered`). A
spoken satellite turn otherwise runs through the agent loop like a typed one, with the identity the handler resolved
for the voice: what it reaches is bounded by the permissions of that identity (the device account's role for an
unrecognised voice), no longer by the classifier's list. Internal tools behind `admin` / `rag.manage` and tools that read the caller's
own data refuse a turn with no identified person behind it (`services/tool_gate.py`; table in
[INTERNAL_TOOLS.md](INTERNAL_TOOLS.md)).

## Rate Limiting

### REST API (slowapi)

Rate limiting is enabled by default (`API_RATE_LIMIT_ENABLED=true`) using slowapi with per-IP tracking.

| Endpoint Group | Default Limit | Setting |
|----------------|---------------|---------|
| Most endpoints | 100/minute | `API_RATE_LIMIT_DEFAULT` |
| Auth (login, register) | 10/minute | `API_RATE_LIMIT_AUTH` |
| Voice (STT, TTS) | 30/minute | `API_RATE_LIMIT_VOICE` |
| Chat | 60/minute | `API_RATE_LIMIT_CHAT` |
| Admin | 200/minute | `API_RATE_LIMIT_ADMIN` |

**Storage backend (`API_RATE_LIMIT_STORAGE_URI`, default `memory://`).** Counters are per-pod by default. A multi-replica deploy under-counts (each pod limits independently), so set this to the Redis URL (e.g. `${REDIS_URL}`) for shared **per-cluster** limiting once more than one backend pod runs.

**Storage outage (#1797).** With a Redis storage the limiter keeps limiting during an outage, per pod in memory (`in_memory_fallback_enabled`), and re-probes Redis with exponential backoff; a storage error never becomes a 500. slowapi checks limits synchronously on the event loop, so every Redis call is bounded by `API_RATE_LIMIT_STORAGE_TIMEOUT_SECONDS` (default 0.5 s) — before, one unreachable Redis stalled all requests for ~45 s.

### Account Lockout

Beyond the per-IP request cap, repeated failed logins lock the login target (`LOGIN_LOCKOUT_ENABLED=true`). Since 2026-09-20 (BL-0125) the lock has **two scopes**:

| Setting | Default | Description |
|---------|---------|-------------|
| `LOGIN_LOCKOUT_ENABLED` | true | Enable the lockout |
| `LOGIN_LOCKOUT_MAX_ATTEMPTS` | 5 | Failures from **one client IP** within the window → that (username, IP) pair is locked |
| `LOGIN_LOCKOUT_USERNAME_MAX_ATTEMPTS` | 25 | Failures from **any** IPs within the window → the username is locked outright (backstop) |
| `LOGIN_LOCKOUT_WINDOW_SECONDS` | 900 | Rolling failure window |
| `LOGIN_LOCKOUT_DURATION_SECONDS` | 900 | Lock duration once tripped |

- **(username, IP)** is the primary scope: a stranger who knows a username can lock out only their own address; the owner logging in from another address is unaffected **as long as the username-wide backstop is not reached** (25 failures from ≥5 addresses still lock the account for the duration — the DoS is re-priced from 5 requests/1 address to 25/5, not removed; an admin unlock ends it). **The per-IP scope is active only when `TRUSTED_PROXIES` is set** (the spoof-resistant XFF walk of `get_client_ip`); on the legacy empty setting a client could rotate a forged `X-Forwarded-For` to dodge the per-IP lock or forge the owner's address, so the lockout then stays username-only at the strict `LOGIN_LOCKOUT_MAX_ATTEMPTS`. Both instances set `TRUSTED_PROXIES` (the household since its auth-on cutover, 2026-09-23).
- **username-wide backstop** at the higher threshold still stops credential-stuffing that rotates source IPs against one account.
- Redis-backed (`services/login_lockout.py`), **fails OPEN** on a Redis outage (a blip must not lock out the household; the per-IP limit remains the backstop). A successful login clears the username backstop and that address's counters — never another address's lock.
- A locked login returns the **same opaque 401** as bad credentials (no username-enumeration oracle). The event is surfaced via logging + the `login_failure_total{reason="locked_out"}` metric.
- Keys: the username segment is percent-encoded (a `|` or a glob character in a username can neither alias another user's per-IP scope nor widen the unlock SCAN); a **global** IPv6 client is keyed by its /64 (one ISP prefix per household, so per-address rotation is not free); ULA/link-local addresses keep host granularity, because on a LAN owner and attacker would share one /64.
- **Admin unlock:** `POST /api/users/{id}/unlock` (`users.manage`) removes every lock and counter of a user; the user list (`GET /api/users`) carries `locked_out` and the Users page shows a badge + unlock button. The action is logged at WARNING with actor and target (audit). Unlike the login path, unlock does NOT fail open: with Redis unreachable it answers **503** rather than a false "cleared".
- Residual trade-off: a hostile address can still lock itself out of an account for the duration, and 25 distributed failures still lock the account until the duration elapses or an admin unlocks it (bounded, env-disable-able).

### WebSocket

WebSocket rate limiting uses a sliding window algorithm (`WS_RATE_LIMIT_ENABLED=true`):

| Limit | Default | Notes |
|-------|---------|-------|
| Per second | 50 | Accommodates audio streaming (~12.5 chunks/s) |
| Per minute | 1000 | Allows longer recordings |
| Max connections per IP | 10 | `WS_MAX_CONNECTIONS_PER_IP` |
| Max message size | 1 MB | `WS_MAX_MESSAGE_SIZE` |
| Max audio buffer | 10 MB | `WS_MAX_AUDIO_BUFFER_SIZE` |

**Satellite voice turns (#1284).** On `/ws/satellite` a frame the limiter refuses gets a
second look when it belongs to a session that is live AND owned by the sending
satellite: audio answers to the per-minute budget only (a Pi whose event loop stalled
flushes its queued chunks in one burst, while its sustained rate is physically bounded
at ~12.5 chunks/s), and `audio_end` always passes (at most one per session; dropping it
stranded the session in `listening` until the cleanup sweep discarded the recording
unanswered). An unregistered sender, a foreign session and every other frame type are
refused exactly as before — without being parsed. The second look itself runs against
its own per-minute budget, so refused frames cannot be parsed without limit, and only a
FINAL refusal counts as a violation. The byte cap above still bounds a session. On the satellite, `RATE_LIMITED` means one dropped frame, not a failed
session: it no longer resets a running turn.

## Trusted Proxies

When behind a reverse proxy (nginx, Traefik), configure `TRUSTED_PROXIES` so rate limiting uses the real client IP instead of the proxy IP:

```bash
TRUSTED_PROXIES=172.18.0.0/16,127.0.0.1
```

- **When `TRUSTED_PROXIES` is configured** (spoof-resistant, #693): reads `X-Forwarded-For` / `X-Real-IP` only when the direct peer is a trusted proxy, and resolves the client by walking the `X-Forwarded-For` chain **right-to-left, returning the right-most address that is NOT a trusted proxy** (the genuine client from our trust boundary). An attacker cannot inject an untrusted address to the right of our own proxy hop, so `X-Forwarded-For` cannot be spoofed to change rate-limit identity.
- **When `TRUSTED_PROXIES` is empty (default):** legacy backwards-compatible behavior — all proxies are trusted and `X-Forwarded-For[0]` (the left-most entry) is used. This preserves per-client keying behind a proxy out of the box, but **is spoofable** (a client can forge `X-Forwarded-For[0]`). Set `TRUSTED_PROXIES` to the proxy's network to get the spoof-resistant walk above. (Flipping the empty default to "use the direct socket IP" would collapse every client into the proxy's single IP bucket — a cluster-wide rate-limit DoS — so the default stays legacy; hardening is opt-in via `TRUSTED_PROXIES` at the auth-on cutover.)

## Auth Observability

Failed logins and authorization denials emit structured logs and Prometheus counters (`METRICS_ENABLED=true`) so credential-stuffing and privilege-probing are visible to monitoring. Responses stay opaque; only the telemetry distinguishes cases.

| Metric | Labels | Fires on |
|--------|--------|----------|
| `renfield_login_failure_total` | `reason` (`bad_credentials`, `inactive`, `locked_out`) | Each failed `/auth/login` |
| `renfield_authz_denied_total` | `permission` (required perm, or `inactive_account` / `password_change_required`) | Each 403 from `require_permission` / `require_any_permission` / the disabled-account + forced-rotation gates |

Labels are low-cardinality strings — never the username or token.

## Forced Password Rotation

A user with `must_change_password=true` is enforced server-side in `get_current_user` (#694): every authenticated route returns `403 password_change_required` **except** an allowlist (`/api/auth/change-password`, `/api/auth/me`, `/api/auth/status`, `/api/auth/logout`), until the password is rotated via `/api/auth/change-password` (which clears the flag). Enforcement uses DB truth, so a token minted before the flag was set is still blocked. The `/auth/login` response carries `must_change_password` so the client redirects straight to the change form (`ProtectedRoute` → `/change-password`, which is exempt from the redirect so there is no loop).

The **bootstrap admin ALWAYS starts `must_change_password=true`** (`ensure_admin_user`), even when `DEFAULT_ADMIN_PASSWORD` is operator-set — otherwise a weak/shared env password becomes a permanent standing credential (login audit 2026-08). To make that rotation real rather than ceremonial, `/api/auth/change-password` **rejects reuse**: the new password must differ from the current one AND must not equal `DEFAULT_ADMIN_PASSWORD` (both compared constant-time over UTF-8 bytes — a `str` compare would 500 on a non-ASCII/umlaut password).

## Login & User-Management Audit Hardening (2026-07-21)

A dedicated adversarial audit of the login/user-management surface (the first auth-on multi-user instance) landed these fixes. Full write-up: TODOS.md → "🔐 Full security audit — login & user management".

- **Session revocation via `token_epoch`.** Access + refresh JWTs carry an `epoch` claim = the user's `users.token_epoch` (migration `pc20260722`). `get_current_user`, `/api/auth/refresh`, `authenticate_websocket`, and the internal `/auth/verify` all reject a token whose `epoch` is older than the DB value. **Password change** (`/change-password` — bumps epoch, re-issues the caller a fresh pair so only OTHER sessions die) and **admin password reset** (`/users/{id}/reset-password` — bumps epoch + sets `must_change_password`) therefore invalidate every outstanding token for that user. Default 0 + missing-claim→0 means no mass logout on deploy.
- **Logout revokes BOTH tokens.** `/api/auth/logout` blacklists the access-token jti AND the refresh-token jti (sent in the body; refresh revoked first), and returns **503** rather than a misleading 200 if the revocation store write fails (`token_blacklist.add` reports success). The WS handshake now also honors the blacklist.
- **An unreachable revocation store rejects, but never as "logged out" (#1797).** `token_blacklist.is_blacklisted` raises `RevocationCheckUnavailable` instead of answering "revoked": `get_current_user` and `/api/auth/refresh` answer **503 + `Retry-After`** (`auth_service.revocation_status_or_503`), the internal `/auth/verify` 503 (the voice-server accepts only 200), the WS handshake refuses. `get_optional_user` passes the 503 through instead of downgrading to anonymous (which answered 401 on optional-auth routes); only `/auth/status` reads it as anonymous, since the SPA needs that answer to render. Still fail-closed (#698) — no unverifiable token is honoured, a refresh token is not spent — but the frontend keeps the session: `AuthContext` ends a session only on an answer the server ruled on (401/403/other 4xx), never on a 5xx/429/408 or a network error (`isTransientAuthFailure`).
- **The browser's query cache follows the identity (#1744).** `AuthContext` empties the shared React Query client whenever the signed-in identity moves away from a signed-in user: sign-out, a session that ends without one, another account on the same tab. It does so before the new identity is rendered, so a component that stays mounted asks again instead of keeping the old data. Data loaded for one account is therefore never shown from cache to the next. The first sign-in and a re-read of the same user keep the cache. A page or plugin needs no protection of its own.
- **Grant-only-what-you-hold** (`models/permissions.py::missing_grantable_permissions`). A `roles.manage`/`users.manage` holder can only grant a role/user permissions the caller themselves holds (`admin` is a superset; MCP wildcards + hierarchy honored), and cannot change their own role — closing self-escalation to Admin. Editing a **system role's** permission set additionally requires `admin`. Auth-off (`user=None`) skips these caller-authority checks.
- **Last-admin lockout guards.** Demoting / deactivating / deleting the final active admin, or stripping `admin` from the only admin-granting role, is refused (400). (Known: the guard is TOCTOU-racy under concurrent admin edits — P2 in TODOS.)
- **Login timing equalization.** `authenticate_user` runs one bcrypt round against a fixed dummy hash on the user-not-found branch, so response latency no longer distinguishes real from unknown usernames.
- **Short-lived WS-scoped token (M2).** `POST /api/ws/token` returns a ~90s `scope:"ws"` access JWT (`WS_JWT_EXPIRE_SECONDS`) that `get_current_user`/`/auth/verify` reject on the REST/voice surfaces, so a WS token harvested from a proxy log is useless there. The **chat + kiosk** browser sockets now fetch it (`utils/wsToken.ts::fetchWsToken`) instead of putting the full 24h JWT in `?token=`; the **voice** socket keeps the full JWT (separate voice-server auth) pending the voice-server auth redesign. (As of 2026-12-08: the browser voice socket fetches its own short-lived `scope:"voice"` token, `utils/wsToken.ts::fetchVoiceToken`; the device and user-event sockets use `fetchWsToken` too.) The legacy `#access_token=` fragment handler is now behind the `VITE_SSO_LEGACY_FRAGMENT` kill switch and only accepts a valid unexpired access JWT (`utils/ssoFragment.ts`) — removal awaits the SSO `?code=` cutover (TODOS). (As of 2026-12-08: the code exchange `POST /api/auth/sso/exchange` exists; the fragment handler is still present, kill switch default on, `main.tsx`.)
- **No database-error content in logs.** A database error carries its statement, the bound parameters and the offending row in its message (`[SQL: …] [parameters: …]`, `DETAIL:`). Every `except` handler in `src/backend/` outside `services/`, and every handler around database work inside it, logs `utils/log_safety.error_text_without_content(e)` (cut at the first of `[SQL:`, `DETAIL:`, `HINT:`, `CONTEXT:`, capped at 200 characters) and, instead of a traceback, `frames_without_content(e)` (`file:line in function`, nothing else). The loguru sink is installed by `install_log_sink` with `diagnose=False` — the default prints the variable values of every frame into a traceback — in `main.py` and in each worker's `__main__` block. A catch-all handler that answers with `HTTPException` passes the cut text as `detail`, as does the orchestrator's sub-agent `error` field. Held by `tests/backend/test_log_safety_structure.py` (structural, with negative controls) and `test_log_safety_pg.py` (against errors Postgres raises itself). **Not covered:** an exception that never passes a handler (uvicorn logs it with its traceback, raw message included; likewise an `asyncio` task's unretrieved exception); a value inside the PRIMARY message (`invalid input syntax for type …: "<value>"`); raw log lines in `services/` whose `try` has no session in sight; the same text in other sinks (WebSocket error frames, tool results, `error_message` columns, `HTTPException` details of handlers for a named exception type).
- **No user content in log lines (#1565).** A log call names a chat message, a transcription, a title, a query or an entity name only through `utils/log_safety.logged_content(...)` — its length (`<87 chars>`) unless the per-instance debugging switch `LOG_CONTENT=true` is set — or as `len(...)`. Held by `tests/backend/test_log_content_structure.py`, by NAME (`text`, `title`, `query`, `subject`, `content`, …, with a negative control). The same names read by key count too (`c["text"]`, `result.get("message")`), a method call on one is the content itself (`text.strip()`, not a route through like `body.client_id`), and every name-like identifier -- `x.name`, a bare `name`, `*_name` -- counts as content unless classified as configuration: `.name` per file and receiver, a bare one per file and identifier (`_NOT_CONTENT_HERE`: rooms, roles, MCP servers, seed files, time zones), and a few configuration names everywhere (`_NAME_LIKE_NOT_CONTENT`: `tool_name`, `room_name`, …). An unclassified one fails, and every classification must still let a real line through, so the former blind spot (entity, speaker, KB, document and federation-peer names) is closed. 2026-11-21 wrapped about 90 such values (#1606), among them speaker names in every voice path, MCP error texts, notification titles, a dropped entity description, a chunk preview, the geocoded weather location and an e-mail recipient. **A whole payload is content too** (2026-11-22): an identifier such as `result`, `data`, `entry` or `value` formatted as a value prints all of it -- an upload envelope logged file name, target and the remote error, a malformed mailbox routing entry its owner and knowledge-base name, the Paperless commit and folder-ingest paths correspondent and tag names, an email forward its MCP answer. `_WHOLE_VALUE_NAMES` makes such an identifier content unless classified per file (`_NOT_CONTENT_HERE`); reading a key or attribute of it stays a route, a test of it (`if res`, `res is None`) prints a boolean. A read of such a payload by key or attribute (`r.get("result")`, `resp.data`) is still all of it; an Enum's `.value` is not. `error_text_without_content` / `frames_without_content` are NOT a free pass: they print the exception's primary message (`str(x)`, cut at SQL, 200 chars), so handed a payload they print the payload -- only an exception passes through them; an exception in a generally named variable is exempted by line. The ~40 lines that logged such content on 2026-11-19 were converted, the KG conflation tripwire logs entity ids only. The first name list knew `text` but not `message`/`response_text`; the post-deploy smoke test of 2026-11-20 found ~35 more lines (router decisions quoting the message, raw LLM answers at DEBUG, reminder texts, document file names), now converted and the list extended (`message`, `response_text`, `response`, `prompt`, `filename`, …). This applies at DEBUG too: a raw model answer is no longer "text at DEBUG only" (#1381) but text only with `LOG_CONTENT`. Content-free helpers (`_response_fingerprint`, `_describe_unparsable`, `bool`, `type`) pass; the few lines where such a name holds no user content (a configured MCP setting, the OTA progress text) are exempted by their source text with a reason (`_NOT_CONTENT`). **stdlib `logging` reaches the same sink:** `install_log_sink` puts one `_StdlibToLoguru` handler on the root logger (root level stays WARNING, so library INFO stays silent); before, the 19 backend modules on stdlib logged past it through `logging.lastResort`. The backend's own packages (`APP_LOGGER_PACKAGES`: `api`, `services`, `utils`, `ha_glue`, …) are set to the sink's level, so their INFO lines show too (they were swallowed until 2026-12-03, #1696).
- **No URL credential in access logs (#1441).** `utils/log_safety.UrlSecretRedactingFilter` sits on `uvicorn.access` and `uvicorn.error` (installed at import in `main.py`) and replaces the value of every `SECRET_QUERY_PARAMS` parameter (including `code`, the OAuth authorization code on `/api/auth/sso/callback/{provider}`, #1344 — the voice-server never sees that URL, its pinned copy needs no `code`); the name is percent-decoded before the match, because Starlette decodes it too (`?%74oken=` authenticates). The frontend nginx and the compose reverse proxy (`config/nginx.conf`, `config/nginx-dev.conf`) log the request path and the Referer without their query string. Not covered: nginx's error log (an upstream failure prints the full request line), uvicorn `trace` level (`uvicorn.asgi` prints the scope), and the cluster's Traefik access log. The voice-server (`/ws/voice?token=`, ~90 s voice-scoped) carries a test-pinned copy (`voice-server/voice_server/log_safety.py`, installed at import in `voice_server/main.py`, #1452); it takes effect with the next voice-server release.
- **Auth-audit remediation (2026-08).** A read-only auth/login audit drove: a per-document ACL (`api/routes/knowledge.py::check_document_access`) that closes a KB-less/orphaned-KB **document IDOR** (owner resolved via `Document.atom_id → atoms.owner_user_id`) and a source-ownership check on `POST /documents/move`; **presence** read/analytics endpoints (`/rooms`, `/room/{id}`, `/user/{id}`, `/analytics/*`) gated on `ROOMS_READ`/`ROOMS_MANAGE` with a per-user IDOR guard (were unauthenticated); and an auth gate on the previously-open `/ws/wakeword`. The account-lockout-DoS finding was reviewed and **left as an accepted tradeoff** (username lockout can't prevent targeted-lockout-DoS without weakening brute-force protection — needs a dedicated 2FA/unlock design).
- **`/api/internal/auth/verify` shared-secret gate (2026-08, login audit).** The voice-server verify endpoint was unauthenticated and reachable through the `/api` ingress prefix — an external token-validity **oracle** + claims leak for anyone with network reach. Optional `INTERNAL_AUTH_VERIFY_SECRET`: when set, the endpoint requires a matching `X-Verify-Secret` header (constant-time, UTF-8 bytes) **before any token work**, and a missing/wrong secret returns the same opaque `401 unauthorized` as every other rejection path (no distinguishable oracle). Unset = legacy unauthenticated (byte-identical, backward-compatible). **Two-sided coupling:** the shared voice-server sends the header only when its own per-client secret is configured (`auth_callback_secret` / registry-row `verify_secret`), so setting this on the backend without the matching voice-server value 401s every verify; `local`-mode voice-servers validate JWTs offline and never call the endpoint (household is thus safe to gate). A deployment-layer ingress/NetworkPolicy allowlist stays the belt-and-suspenders option.
- **Default-admin hardening (2026-08, login audit).** Bootstrap admin always starts `must_change_password=true` + change-password reuse rejection — see [Forced Password Rotation](#forced-password-rotation) above.

## Auth Config Posture

The deployment posture is set **explicitly** in the ConfigMap (`k8s/configmap.yaml`) rather than left to code defaults, so the running state is auditable (#697): `RENFIELD_ENV`, `AUTH_ENABLED`, `ALLOW_REGISTRATION`, `CORS_ORIGINS`, `TRUSTED_PROXIES`, `API_RATE_LIMIT_STORAGE_URI`. As of 2026-12-08 the ConfigMap carries the auth-on posture set at the household cutover of 2026-09-23 (`RENFIELD_ENV=production`, `AUTH_ENABLED=true`, `ALLOW_REGISTRATION=false`, pinned `CORS_ORIGINS`, `TRUSTED_PROXIES`, Redis-backed rate-limit storage) plus `AUTH_COOKIE_ENABLED=true` (2026-11-27).

A startup validator (`assert_auth_config_consistency` in `utils/config.py`) **refuses to boot** on an incoherent combo:

- **Hard fail:** a leftover `WS_AUTH_ENABLED` that **contradicts** `AUTH_ENABLED`. The separate WebSocket flag is **retired** — `AUTH_ENABLED` governs the REST *and* the WebSocket surface. It was never an independent control: the validator already refused `AUTH_ENABLED=true` + `WS_AUTH_ENABLED=false` (the phantom-control case, where `authenticate_websocket` short-circuits and the WS session-ownership check (#657) becomes a no-op), so only both-on/both-off were reachable. A leftover key that agrees logs one deprecation warning; one that disagrees fails the boot rather than silently picking a side. Removal path in [ENVIRONMENT_VARIABLES.md](ENVIRONMENT_VARIABLES.md#entfallen-ws_auth_enabled-veraltet-übergangsfrist).
- **Hard fail (2026-09-20):** a production/staging `RENFIELD_ENV` with `AUTH_ENABLED=true` and `ALLOW_REGISTRATION` **not set** — the code default (`true`) would open self-registration to anyone; an authenticated real deployment must decide explicitly (`false`, or `true` if public signup is intended; a value from the ConfigMap/`.env` counts as set).
- **Hard fail:** `AUTH_COOKIE_ENABLED=true` with `CORS_ORIGINS='*'`, with `AUTH_ENABLED=false`, with `COOKIE_SECURE=false` on a production/staging `RENFIELD_ENV`, or with an invalid `COOKIE_SAMESITE`.
- **Warn:** `AUTH_ENABLED=true` with wildcard `CORS_ORIGINS='*'` (cookie mode off); a production `RENFIELD_ENV` with `ALLOW_REGISTRATION=true` (explicit — or inherited while auth is off, where it is harmless).

`RENFIELD_ENV` is a tracked setting; a real-deployment value (production/prod/staging) also arms the insecure-`SECRET_KEY` boot guard (#692), so a strong key must be provisioned before the auth-on cutover. The ConfigMap carries a commented **AUTH-ON CUTOVER** checklist of the values to flip together.

## Circuit Breaker

The circuit breaker protects against cascading failures when the LLM or agent loop is unavailable.

**States:** `CLOSED` (normal) → `OPEN` (failing, reject fast) → `HALF_OPEN` (testing recovery)

| Setting | Default | Description |
|---------|---------|-------------|
| `CB_FAILURE_THRESHOLD` | 3 | Consecutive failures to open circuit |
| `CB_LLM_RECOVERY_TIMEOUT` | 30s | Wait before testing LLM recovery |
| `CB_AGENT_RECOVERY_TIMEOUT` | 60s | Wait before testing agent recovery |

Implementation: `src/backend/utils/circuit_breaker.py`

## Cross-Cluster LLM/Voice Ingress Allowlist

When GPU services in the `renfield` namespace are exposed to **other clusters** over Traefik `*.test.local` ingresses (e.g. acting as the LLM/voice tier for a Reva prod cluster — see [KUBERNETES_DEPLOYMENT.md](KUBERNETES_DEPLOYMENT.md#cross-cluster-service-exposure-llm--voice)), those endpoints must be IP-restricted. `ollama` / `llama-server` have **no built-in auth**, so an open `*.test.local` ingress lets any LAN host drive unauthenticated, uncapped inference on the GPU (DoS / cost-abuse).

**Control:** a Traefik `IPAllowList` middleware (`llm-ingress-allowlist`) on each external LLM/voice ingress, `sourceRange` = the consuming cluster's node subnet.

**Prerequisite:** `traefik-web-service` must use `externalTrafficPolicy: Local`. With MetalLB-L2 + the default `Cluster` policy, kube-proxy SNATs the client to a node IP before Traefik sees it, defeating any source-IP allowlist. Because Calico `natOutgoing` SNATs the consumer's pod IP to its node IP, allowlist the **node** subnet (not pod CIDRs — clusters often share the `172.16/16` pod range).

> In-cluster consumers use the ClusterIP Services directly and are unaffected by this gate.

## Secrets Management

Production uses Docker Compose file-based secrets (`/run/secrets/`) instead of `.env` for sensitive values. See [SECRETS_MANAGEMENT.md](SECRETS_MANAGEMENT.md) for details.

## Security Best Practices

1. **Secrets:** Use Docker secrets in production, never `.env` for sensitive values. See [SECRETS_MANAGEMENT.md](SECRETS_MANAGEMENT.md).
2. **HTTPS:** Use HTTPS in production (configured in nginx).
3. **Rate Limiting:** API and WebSocket rate limiting is enabled by default.
4. **Input Validation:** All API inputs are validated with Pydantic.
5. **SQL Injection:** SQLAlchemy ORM prevents SQL injection.
6. **XSS:** React's JSX escaping + CSP headers prevent XSS.
7. **CORS:** Configurable via `CORS_ORIGINS` (default `*` for development, restrict in production).

## Reporting Security Issues

Please report security vulnerabilities privately via GitHub Security Advisories.
