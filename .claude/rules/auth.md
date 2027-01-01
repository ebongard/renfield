---
paths:
  - "src/backend/auth/**"
  - "src/backend/services/auth_service.py"
  - "src/backend/services/sso_handoff_store.py"
  - "src/backend/services/oauth_state_store.py"
  - "src/backend/api/routes/auth_oauth.py"
  - "src/backend/services/websocket_auth.py"
  - "src/backend/api/routes/auth.py"
  - "src/backend/api/routes/internal_auth.py"
  - "src/frontend/src/context/AuthContext.tsx"
  - "src/frontend/src/utils/axios.ts"
  - "src/frontend/src/pages/AuthCallback.tsx"
  - "src/frontend/src/pages/ChatPage/hooks/useVoiceStream.ts"
  - "src/backend/services/secret_encryption.py"
---
# Auth: login flow, SSO hand-off, cookie session

Loaded only when an auth file is read. Long form: `docs/design/auth-cookie-session.md`,
`docs/design/sso-token-handoff-hardening.md`, `docs/design/browser-voice-auth-on-instances.md`,
`docs/runbooks/cookie-auth-flag-flip-xidra.md`, env list `docs/ENVIRONMENT_VARIABLES.md`.

## Flags
- **`AUTH_ENABLED` is the SINGLE auth flag** (REST + WebSocket). `WS_AUTH_ENABLED` is retired; a leftover that
  CONTRADICTS `AUTH_ENABLED` fails boot (a matching leftover only warns).
- `WS_REQUIRE_SCOPED_QUERY_TOKEN` is `true` on both instances (#1343): a `?token=` on renfield's `/ws/*` must be
  `scope:ws` (minted by `POST /api/ws/token`); a new WS client that puts a full access JWT in the URL is refused.
- `SSO_HANDOFF_ENABLED` dark · `AUTH_COOKIE_ENABLED` dark — flag off stays byte-identical to the localStorage-Bearer model.
- **`SECRET_KEY` is tri-purpose (JWT + Fernet-at-rest + BLE IRKs).** A rotation is DESTRUCTIVE for the stored
  secrets UNLESS the old key is listed in `SECRET_KEY_PREVIOUS` first (MultiFernet: encrypt current, decrypt any),
  then `bin/rotate_secret_encryption.py --commit`, then drop the list — runbook in `docs/ENVIRONMENT_VARIABLES.md`.
  JWT sessions always end on rotation. No key split yet.

## Login flow (`auth/login_flow.py::resolve_login`, called by `/auth/login`)
1. The legacy `authenticate` hook first — a plugin returning a `User` is authoritative.
2. Provider registry walk (`auth/registry.py`): ascending `priority`, multi-active, per-provider `enabled` gate,
   **first non-None wins**. A provider that raises or exceeds `auth_provider_timeout_seconds` is skipped **FAIL-OPEN**:
   WARNING + `auth_provider_unreachable_total{provider_id}` + continue the walk.
3. On a `ProviderResult` the single `post_authenticate` hook fires **exactly once, BEFORE the JWT is minted**.
- 0 handlers → JWT from the `db` provider's subject. ≥1 handler but none resolves → login **DENIED** (no half-bound token).
- **Lockout** (`services/login_lockout.py`) runs BEFORE the walk and answers the same opaque 401. Scoped per
  **(username, client IP)** at `LOGIN_LOCKOUT_MAX_ATTEMPTS`, plus a username-wide backstop at
  `LOGIN_LOCKOUT_USERNAME_MAX_ATTEMPTS`; the IP scope is used ONLY when `client_ip_is_spoof_resistant()`
  (TRUSTED_PROXIES set) — else username-only at the strict threshold. A success clears the
  backstop + that address only — never another address's lock. Admin unlock = `POST /api/users/{id}/unlock`
  (`users.manage`, logged WARNING with actor). Fail-OPEN on Redis errors, always.
- Cross-repo contract = `auth/provider_contract.py` (`ProviderResult`, `AuthProvider`, `PROVIDER_RESULT_CONTRACT_VERSION`).
  Built-ins: `db` (priority 100, `DB_AUTH_ENABLED`, default on), `ldap` (50, authn-only — never creates a local user),
  `google`/`github`/`apple` (`enabled=False` by default, enabling is config-only).
- **`DB_AUTH_ENABLED=false` = LDAP is the authority** (no local password logs in). Fail-closed twice: the config
  validator refuses it without a complete LDAP (enabled + `LDAP_URL` + `LDAP_AUTH_USER_BASE_DN`), and
  `registry.assert_login_possible()` aborts the boot AFTER plugin load without ldap3 or without a
  `post_authenticate`/`authenticate` hook (standalone denies every non-`db` result). The default-admin bootstrap is
  then SKIPPED (WARNING) — never a local password beside the directory.
- Pre-switch sessions die by themselves: with db off `decode_token` refuses every token without the `nodb` claim,
  which only tokens minted while db is off carry (no directory link on `users` to key on, no operator step).
- LDAP transport: `ldaps://` only (`ldap://` fails boot, the provider declines too) AND the certificate is verified
  (`_verifying_tls`: `CERT_REQUIRED` + hostname) — ldap3's default `Tls()` verifies NOTHING; never drop `tls=`.

## SSO hand-off (`services/sso_handoff_store.py`, `POST /api/auth/sso/exchange`)
Single-use 60 s Redis code = a session *reference*, bound to an S256 `code_challenge` + `state`; burned by atomic
`GETDEL`; PKCE + state compared constant-time; the user is re-validated and the JWTs are **minted at EXCHANGE time** —
no token ever in Redis or a URL. 404 when the flag is off. Redirects carry only `?code=&state=`.

## `post_login_granted` (#341)
Fires once per GRANTED login via `login_flow.notify_login_granted` — the only caller: password path before the
tokens, voice step after both factors (the ticket carries the first factor's `provider_id`), SSO callback after the
hand-off code is stored. Never on a refusal or a pending second factor. Notification only (`run_hooks`, never
raises) — never make it a gate; identity stays in `post_authenticate`. A new grant site must call it too.

## Login page provider list (`GET /api/auth/status`)
`sso_providers` (id, `display_name` or the id, `logout_url`) = the providers `/sso/start` would accept (same gate:
`SSO_HANDOFF_ENABLED` + `registry.redirect_provider`); a raising `logout_url` lists the provider with `logout_url: null` + WARNING.
`password_form` = `LOGIN_PASSWORD_FORM` (`visible`|`collapsed`), forced `visible` while the list is empty — the form
is never hidden when it is the only way in, and never removed. Button order follows the configured mode, not the
open state: `visible` → form, one "oder", provider buttons, Microsoft; `collapsed` → providers lead. `RedirectProvider.logout_url(channel)` (default None)
is the IdP end-session URL; the SPA goes there AFTER its own revoke only for a session that began at that provider
(`renfield_login_provider` in localStorage, set by `AuthCallback`, cleared by a password login).

## OAuth redirect providers (`api/routes/auth_oauth.py`, #1344)
`POST /api/auth/sso/start` (JSON XHR, answers `{authorize_url}`; never a forgeable top-level GET) → IdP → `GET|POST /api/auth/sso/callback/{provider}` → hand-off code above. The IdP
`state` + PKCE verifier are made SERVER-side (`services/oauth_state_store`), single-use (`GETDEL`), TTL
`OAUTH_STATE_TTL_SECONDS`, bound to the browser by the HttpOnly `renfield_oauth_bind` cookie (only its hash in Redis)
and to the provider. A provider never invents a `state`; it only builds the URL and `exchange_code`s.
- Every callback failure = the SAME opaque 400. Gate BEFORE input validation (no 422/405 while dark). 404 unless `SSO_HANDOFF_ENABLED` AND the provider is enabled AND
  fully configured (`registry.redirect_provider`); an enabled provider without the hand-off fails boot.
- Identity resolves ONLY via `login_flow.resolve_provider_result` (same `post_authenticate` as a password login;
  standalone denies). An account needing the voice second factor is REFUSED here (fail closed), never bypassed.
- Apple returns with a cross-site form POST: binding cookie `SameSite=None; Secure`, callback CSRF-exempt by prefix.
  ID tokens are trusted only from the token endpoint's TLS back channel, with `iss`/`aud`/`exp` checked.

## Cookie session + CSRF
- Reader: `oauth2_scheme` is rebound to `_cookie_or_bearer_token` — **cookie first, then the `Authorization` header**
  (all five auth deps). Keep the dual read: the Bearer path and the voice-server (`internal_auth.verify`) rely on it.
- Issuers: `_set_auth_cookies` on login/refresh/change-password/sso-exchange, `_clear_auth_cookies` on logout; the JSON
  body stays. Refresh dual-reads (cookie → body). Rotation/reuse-detection/blacklist/`token_epoch` key on the JWT.
- 🛑 Revocation store down = **503, never 401** (#1797): `is_blacklisted` RAISES `RevocationCheckUnavailable` (never returns
  True/False on an error); a new caller rejects (fail closed) via `revocation_status_or_503`. `get_optional_user`
  passes the 503 through (never "anonymous"); only `/auth/status` reads it as anonymous (`_status_user`). The SPA drops a session only
  on 401/403/other 4xx (`isTransientAuthFailure`) — a 401 on an outage logged every user out.
- `CSRFMiddleware` (`main.py`, inner of CORS): `X-CSRF-Token` == the `renfield_csrf` cookie, constant-time, enforced
  **ONLY on cookie-authed mutating requests**. A Bearer request (no auth cookie) is structurally immune → exempt; that
  covers first login, the refresh bootstrap and `/api/internal/*` (exempt by prefix).
- WS Strategy-0 reads `websocket.cookies` — safe **ONLY because the `_ws_origin_allowed` CSWSH allowlist runs first**.
- Validator hard-fails (`config.py`): `AUTH_COOKIE_ENABLED=true` with `CORS_ORIGINS='*'`, with `AUTH_ENABLED=false`, or
  with `COOKIE_SECURE=false` on a prod/staging env.
- Frontend cookie mode: `AuthContext.setTokens` persists NEITHER token to localStorage; "logged in?" comes from `/me`.

## Stimme als zweiter Faktor
Eigene Rule: `.claude/rules/voice-second-factor.md` (lädt bei den Stimm-Dateien).
Was hier zählt: `/auth/login` gibt für ein Konto mit `users.voice_second_factor_enabled`
**keine Token**, sondern ein Einmalticket — die Vorbedingungen dafür stehen NUR in
`services/voice_factor_preconditions`, nie daneben im Login.

## Ein Zug auf einem WebSocket braucht die Rechte seines Nutzers
- Die Anmeldung am Handshake ist nur die Tür. Jeder Zug reicht `user_permissions` + `user_id` an den
  `ActionExecutor` — 🛑 `None` heißt an jedem MCP- und internen Tor „kein Rechtemodell“, also alles erlaubt.
- `/ws/device` reichte `None`. Jetzt (`device_handler._turn_identity`): Nutzer des Tokens mit den Rechten seiner
  Rolle; ohne aktiven Nutzer läuft unter Auth KEIN Werkzeug (nicht `[]` + `user_id=None`).
- 🛑 `[]` verweigert am MCP-Tor, aber NICHT überall: manche `internal.*`-Werkzeuge prüfen keine Rechte, und
  `user_id=None` heißt beim Besitzer-Rückfall „erster Nutzer“. Ein gesperrter Nutzer las damit MEHR als vorher.
- 🛑 Der Intent-Name ist Modellausgabe. Die Einstufung prüft ihn nicht, der `ActionExecutor` führt jedes
  `internal.*` aus. Ein Pfad ohne Agent führt nur aus, was der Einstufung ANGEBOTEN wurde
  (`intent_registry.is_offered`: Registry oder `mcp.*`) — Gerät, REST-Chat, Altpfad im Chat, Satellit ohne
  Schleife (`AGENT_ENABLED=false`, Kamerabild).
- 🛑 Ein Sprachzug läuft sonst durch die Agent-Schleife (`voice_agent_turn.run_voice_turn_on_loop`) mit GENAU der
  Identität, die der Handler aufgelöst hat. Was eine unerkannte Stimme erreicht, begrenzt allein die Rolle des
  Gerätekontos — jedes Recht dort gilt für jede Stimme im Haus.
- Eine `session_id` aus einem Frame gehört zum Gerät des Sockets (`_owns_session`), sonst läuft fremde Sprache
  unter der eigenen Identität.
- Ein neuer Handler, der Werkzeuge ausführt, löst die Identität je ZUG auf, nicht je Verbindung.

## Tokens never in logs
Bearer mode carries the (~90 s, ws-scoped) JWT as `/ws?token=`; uvicorn logs that URL (access line AND `WebSocket … [accepted]`,
which `--no-access-log` leaves on). `utils/log_safety.install_uvicorn_url_redaction()` (in `main.py`) redacts credential
params (add new ones to `SECRET_QUERY_PARAMS` AND the voice-server's pinned copy) on `uvicorn.access` + `uvicorn.error`, names percent-decoded first (`%74oken` authenticates too). Every nginx (frontend,
`config/nginx*.conf`) logs the path cut off `$request_uri`, never `$request`/`$uri`. Gaps + detail: `docs/SECURITY.md`.

## Query cache follows the identity (#1744)
`AuthContext.applyUser` calls `queryClient.clear()` BEFORE `setUser` when the id moves away from a signed-in user (`clear()` tells no observer; in an effect a mounted query kept the old account's data). Every session end or swap goes through `applyUser`, never `setUser` directly.
