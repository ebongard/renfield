# Plugin pages, plugin permissions, plugin migrations

How a Python plugin package ships a page of its own, a permission of its own
and tables of its own (issue #1742, phase 0b). This is the backend half; the
shell's loader and the host API a page is written against are described with
the SDK.

Everything here builds on the hook system (`PLUGIN_MODULES`, see
[FEATURES.md → Hook System](FEATURES.md#hook-system-extension-api)): a plugin is
a Python package in the backend image, named by an entry point
`package.module:callable` that the API process calls once at startup. An
instance that does not name the plugin carries none of what follows — no route,
no navigation entry, no permission, no table.

| What | Where |
|---|---|
| Registration, manifest reading, file resolution | `src/backend/utils/plugin_registry.py` |
| Manifest endpoint and file serving | `src/backend/api/routes/plugin_ui.py` |
| Migration command line | `src/backend/utils/plugin_migrations.py` |
| Revision probe (also piped into the old pod by the deploy gate) | `src/backend/utils/plugin_db_revisions.py` |
| The gate's judgement, shared by both deploy scripts | `bin/lib/plugin-migration-gate.sh` |
| Obligations a plugin contributes (hook `collect_obligations`) | `src/backend/services/obligation_plugin_sources.py` |

## Registration

The plugin calls `register_plugin` from its entry callable, next to its
`register_hook` calls:

```python
from pathlib import Path

from utils.hooks import register_hook
from utils.plugin_registry import PluginMigrations, register_plugin

from . import migrate            # the plugin's own Alembic wrapper
from .routes import register_routes


def register() -> None:
    register_hook("register_routes", register_routes)
    register_plugin(
        plugin_id="sample",
        version="0.3.0",
        permissions={"sample.use": "Use the sample extension"},
        ui_dir=Path(__file__).parent / "ui" / "dist",
        migrations=PluginMigrations(
            alembic_config=migrate.make_config,
            version_table="alembic_version_sample",
        ),
    )
```

| Argument | Rule |
|---|---|
| `plugin_id` | `[a-z][a-z0-9-]{0,39}`. It is the URL segment (`/api/plugins/<id>/…`, `/plugins/<id>`), the i18n namespace suffix and the prefix of the plugin's permissions. Reserved: `ui`, `mcp` and every first segment of a core permission (`admin`, `kb`, `roles`, …). |
| `version` | The plugin's own version, informational. |
| `permissions` | A mapping `permission → description` or a list. Every string must be `<plugin_id>.<name>`. Optional. |
| `ui_dir` | Directory inside the installed package that holds the built UI and its `manifest.json`. Optional. |
| `migrations` | The plugin's own Alembic chain. Optional. |

An invalid id, permission or migration declaration raises
`PluginRegistrationError`: the plugin fails to load, which is what
`PLUGIN_REQUIRED` judges. Whatever a plugin registered before its entry callable
raised is rolled back — a plugin that failed to load contributes nothing. An id
cannot be taken over by a second plugin; the same plugin may register again
(entry callables are idempotent).

A declared UI that is missing or unusable does **not** fail the load. The
plugin's API stays up, the page is not served, the reason is logged
(`Plugin <id>: UI not served -- …`) and the deploy gate refuses an image in that
state (see below).

A plugin package is staged into the image as a directory; nothing installs what
its `pyproject.toml` declares. A Python dependency of a plugin must therefore be
in `src/backend/requirements.txt` (as `fpdf2` is, for plugins that write PDF). A
plugin should import such a dependency while it loads, so that an image without
it fails the load — and with it the deploy gate — instead of one route at run
time.

## The built UI and its manifest

`ui_dir` holds the output of the plugin's UI build: one ES module, optionally a
stylesheet and further files, and `manifest.json`. The SDK build always writes
exactly one module — code split with `import()` is inlined, and a build that
emits a second script (a worker) fails — because only the manifest's entry is
served as immutable and the shell's retry re-imports only the entry. Its
stylesheet is scoped to the plugin's element, `:root`/`:host` rules included,
and its `@keyframes` are renamed to `<id>-<name>`; `@font-face` and
`@property` stay global (`packages/plugin-sdk/README.md`, "How the stylesheet
is isolated"). **Entry file, stylesheet and
host-API version are read from that file and cannot be passed in Python**, so
the module and the bundle cannot disagree. The shell decides on the manifest's
`api_version` whether it fetches the module at all; a version retyped by hand
would let a bundle built for another host API run.

```json
{
  "id": "sample",
  "version": "0.3.0",
  "api_version": 1,
  "entry": "plugin-0123456789.js",
  "css": "plugin-abcdef0123.css",
  "nav": { "label": { "de": "Beispiel", "en": "Sample" }, "icon": "puzzle", "section": "main" },
  "permission": "sample.use"
}
```

| Field | Rule |
|---|---|
| `id` | Optional; if present it must equal the registered id. |
| `version` | Optional; falls back to the registered version. |
| `api_version` | Positive integer: the host API version the bundle was built against. |
| `entry` | A `.js`/`.mjs` file below the directory. The bare relative path or the URL the shell will request (`/api/plugins/<id>/ui/<file>`) — both name the same file. It must exist. |
| `css` | Optional `.css` file, same rule. |
| `nav.label` | Language code → label; at least one usable entry. The plugin's own translations are not loaded yet when the navigation is drawn. |
| `nav.icon` | A name from the shell's icon list; anything else becomes the default icon. |
| `nav.section` | `main` (default) or `admin`. |
| `permission` | The permission a viewer needs, or `null` for any signed-in user. It must be one the plugin registered or a core permission. |

A `route` key, as the build may write it, is ignored: the route is always
`/plugins/<id>`.

## What the shell gets: `GET /api/plugins/ui`

```json
{ "plugins": [ {
  "id": "sample", "version": "0.3.0", "api_version": 1,
  "entry": "/api/plugins/sample/ui/plugin-0123456789.js",
  "css": "/api/plugins/sample/ui/plugin-abcdef0123.css",
  "route": "/plugins/sample",
  "nav": { "label": { "de": "Beispiel", "en": "Sample" }, "icon": "puzzle", "section": "main" },
  "permission": "sample.use"
} ] }
```

Listed are the plugins that loaded and registered a usable UI, ordered by id,
and of those only the entries the caller may see:

| Situation | Result |
|---|---|
| `PLUGIN_UI_ENABLED=false` | 404 — the answer of a route that does not exist, before any authentication |
| Auth on, no or invalid session | 401 |
| Auth on, `permission` is `null` | listed for every signed-in user |
| Auth on, `permission` set | listed only if the caller's role carries exactly that string |
| Auth off (single-user mode) | everything is listed |

`admin` implies nothing in the backend (`PERMISSION_HIERARCHY`), so an admin
whose role does not carry the plugin's permission gets no entry. That matches
the plugin's API, which answers such an admin with 403 — a page that only shows
errors would be worse than no page. Give the Admin role the permission.

## Serving: `GET /api/plugins/<id>/ui/<path>`

| | |
|---|---|
| Which files | Regular files below the registered directory. Refused with 404: any path that is not made of `[A-Za-z0-9._-]` segments, any segment starting with a dot (dotfiles, `..`), a directory, a missing file, and a file whose real location lies outside the directory (a symlink pointing out). |
| Which types | `.js`/`.mjs` (`text/javascript`), `.css` (`text/css`), `.json`, `.map`, `.svg`, `.png`, `.jpg`/`.jpeg`, `.gif`, `.webp`, `.avif`, `.ico`, `.woff`, `.woff2`. Anything else is 404 — in particular no HTML, which would be a same-origin document under `/api`. |
| Headers | `X-Content-Type-Options: nosniff` on every file. An SVG additionally gets a `Content-Security-Policy` with `sandbox`, so it is inert when opened as a document. |
| Caching | The manifest's entry and stylesheet are `max-age=31536000, immutable` (`private` with auth on, `public` with auth off) when their name is `<stem>-<hex>.<ext>` and the hex digits (8 or more) are the leading digits of the file's own SHA-256 — the form the SDK build writes. The backend verifies this against the content when the plugin registers. Every other file is `no-cache`: `manifest.json`, any further file, and a name that only looks hashed (`locale-20270101.json`), because nothing guarantees that such a name changes when the content does. |
| Unknown plugin, plugin without a usable UI, plugin the caller may not see | 404, indistinguishable |

### Does a file need a session?

**Yes, with auth on.** A file is served to exactly the callers that get the
plugin's manifest entry.

The bundle is code, not data, and a first-party bundle holds no secret. It is
still not public: new routes fail closed when auth is on and static files are
no exception; the bundle of a private plugin would otherwise be readable by
anyone who reaches the instance; and it would reveal which plugins an instance
runs.

The shell's `import()` and its `<link rel="stylesheet">` are same-origin
requests and carry the session cookie, so an instance with the HttpOnly cookie
session (`AUTH_COOKIE_ENABLED`, both current instances) works without further
ado.

**Open risk, decided in favour of the closed door:** a client that
authenticates with a bearer header only — an instance with auth on and
`AUTH_COOKIE_ENABLED=false`, or the mobile app shell on another origin — gets
401 on a plain `import()`, because a module import cannot carry a header. Such a
client has to fetch the file through the API client and import a blob URL (the
CSP allows `blob:` scripts); relative imports inside a bundle do not work that
way, so a plugin page for those clients must be a single module. Until the
shell does that, plugin pages need the cookie session.

## Permissions

Plugin permissions are ordinary permission strings on a role:

- The role API (`POST`/`PATCH /api/roles`) accepts a string a **loaded** plugin
  registered. This is not a prefix rule like `mcp.`: `sample.use` is accepted
  while the plugin that declares it is loaded, a made-up `sample.other` is
  refused with `400 Invalid permission`.
- `GET /api/roles/permissions/all` lists them with the declaring plugin's id in
  a `plugin` field (core and MCP entries carry no such field); the role editor
  builds one category per plugin from it.
- Grant-only-what-you-hold applies unchanged: a role manager who does not hold
  the permission cannot hand it out; an admin can.
- A check is an exact match (`require_permission("sample.use")`). Nothing
  implies a plugin permission, `admin` included.
- A role keeps a permission whose plugin is no longer loaded: on an update, a
  string the role already carries is accepted if it has the form of a plugin
  permission (`<id>.<name>`, where the id is not a core prefix such as `kb` or
  `mcp`), so the role stays editable. Such a string cannot be added to another
  role until the plugin is back. This is the one change to the role API that
  also shows on an instance without any plugin: a role that already carries an
  unknown string of that form (for example `rental.manage`, written before
  the plugin was removed) no longer answers `400` on `PATCH`. Every other
  unknown string is refused as before, whether the role carries it or not.

Permissions do not depend on `PLUGIN_UI_ENABLED`; a plugin without a page
needs them too.

## Migrations

A plugin with tables brings its own Alembic chain with its **own version
table**. Plugin revisions never enter the core chain: they would give it
several heads, which the deploy gate aborts on.

```python
PluginMigrations(alembic_config=migrate.make_config, version_table="alembic_version_sample")
```

- `alembic_config` returns the chain's `alembic.config.Config`. The core reads
  heads and history from its script directory and runs `upgrade head` through
  it, so the plugin's own `env.py` stays in charge of the connection.
- `version_table` is the table that `env.py` configures. The core reads the
  current revision from it — also from a pod that does not carry the plugin.
  After every upgrade the core checks that this table holds the head; a name
  that differs from `env.py` fails the upgrade instead of reading "behind" on
  every deploy from then on. Two plugins cannot share a table, and none may
  use the core's `alembic_version`.

```
python -m utils.plugin_migrations describe   # chains and UI bundles in this image; no database
python -m utils.plugin_migrations current    # the revision each chain's version table holds
python -m utils.plugin_migrations upgrade    # every registered chain to its head
```

The commands load the plugins named in `PLUGIN_MODULE`/`PLUGIN_MODULES` exactly
as the API does, without an application: hook handlers are registered and never
run. With no plugin, or none with a chain, they report `chains=0` and do
nothing. `upgrade` treats a plugin that does not load the way the startup does:
reported and skipped, fatal with `PLUGIN_REQUIRED=true`.

**Where it runs**

| | Core chain | Plugin chains |
|---|---|---|
| Migration job (`k8s/alembic-upgrade-job.yaml`) | `alembic upgrade head` | then `python -m utils.plugin_migrations upgrade`; the job fails when either does |
| `bin/deploy-production.sh` gate | head in the built image vs. `alembic current` in the running pod | per chain: head in the built image vs. the version table in the live database |
| `bin/update-compose-instance.sh` | same gate, `alembic upgrade head` with `--migrate` | same gate per chain, `plugin_migrations upgrade` with `--migrate` |

The gate asks the **new image** which chains the instance's plugins bring
(`describe`, no database) and the **live database** which revision each version
table holds. On Kubernetes the second question goes through the pod that still
runs the previous image, which may predate plugin chains or not carry the
plugin — so the probe script is piped in from the checkout. Then, per chain:

| Finding | Verdict |
|---|---|
| Table at the head | go on |
| Table missing or empty, or at a revision that lies in the image's chain (behind) | abort without `--migrate`; with it the chain is upgraded before the rollout |
| Table at a revision the image does not know (rollback to an older plugin) | warning, go on |
| Several heads in the chain, several rows in the table | abort |
| A plugin the instance names does not load in the image; a chain's scripts cannot be read; the probe did not answer | abort — when in doubt nothing is rolled out |
| A registered UI directory without a usable manifest or entry file | abort — build the plugin's UI before building the image |
| The instance names no plugin, or none registers a chain | nothing is asked of the database, nothing changes |

`--skip-migration-gate` bypasses both halves. The gate never migrates by itself.

The image-side question runs in a bare container (`docker run`, only
`PLUGIN_MODULES` set). A plugin whose entry callable needs the instance's
environment to *register* cannot answer there and stops the deploy; registering
must not depend on configuration (reading it later, in a hook, is fine).

The same holds for the silent variant: a plugin that registers its chain only
when one of its own flags is on (`if not settings.x_enabled: return` before
`register_plugin(...)`) registers nothing in the bare container, and the gate
reports "no plugin with a migration chain" although the running instance will
have one. The k8s gate cannot see that case; the compose updater, which asks
with the instance's environment, can. So: **register unconditionally** — id,
permissions, page and chain — and gate the plugin's *behaviour* on its flag
(routes that answer 404, hooks that return early). Tables of a switched-off
plugin are harmless; a chain the gate never saw is not.

## Obligations of a plugin

A plugin may have deadlines that belong to no document — a billing deadline of
a period, say. It must not write `document_facts`. Instead it registers a
handler under its source and is asked, per user, what is open right now
(#1748, hook `collect_obligations`). Independent of `PLUGIN_UI_ENABLED`.

```python
from datetime import date
from services.obligation_plugin_sources import register_obligation_source

async def collect_obligations(*, user_id: int, today: date, **_) -> list[dict]:
    return [{
        "key": "period:2025",           # stable identity: [A-Za-z0-9._:-]{1,128}
        "due": date(2026, 12, 31),      # a date, or "YYYY-MM-DD"
        "title": "Billing deadline 2025",
        "detail": "The statement must be sent by 31.12.2026.",   # optional
    }]

# source = the plugin's id: [a-z][a-z0-9_-]{0,31}
register_obligation_source("billing", collect_obligations)
```

- **One handler speaks for one source.** `register_obligation_source` raises
  on a malformed source, on a source that already has another handler, on a
  handler that already speaks for another source and on a handler that is not
  `async def` — a wrong declaration fails the plugin's load. Registering the
  same handler for the same source again changes nothing. Plain
  `register_hook("collect_obligations", …)` raises as well: this event is
  registered through `register_obligation_source` only. An item may repeat
  its `source`; one that names another source is dropped.
- **A handler that fails must raise**, never return `[]` or `None`: an empty
  answer means "nothing open", and the reminders recorded for that source are
  forgotten.
- **The answer is the user's complete open set from this plugin.** Nothing is
  stored in the core: an obligation the handler no longer returns is gone from
  every surface, and the reminders recorded for it are forgotten. Only a
  source that answered, without a dropped item, is forgotten this way — a
  plugin that failed or is not loaded keeps its record.
- **Owner-scoped.** The handler is asked for one user and the result is shown
  to that user only. Deciding whose obligation it is belongs to the plugin;
  the core applies no circle filter to it. Asked are active accounts of
  people (no device accounts).
- **Plain text.** `title` and `detail` are reduced to one line (control
  characters and line breaks become spaces), capped at 160 and 500 characters,
  and rendered as text everywhere — never as HTML and never handed to a model.
- **A handler cannot hurt the run.** One that raises (a `CancelledError` of
  its own included) is logged and skipped; one that takes longer than 5 s is
  cut off and not asked again in that run. A malformed item (not a dict, a bad
  `key`/`due`, an empty title) is dropped and logged without its content; the
  items next to it are kept. At most 200 items per handler and user. The
  core's database session holds no open transaction while a handler runs.
- **Register behind the plugin's own flag if it has one**, like routes and
  other hooks; no handler registered means the core behaves exactly as without
  the plugin.

| Consumer | What it does with a plugin obligation |
|---|---|
| Deadline notifier | The same lead-time buckets (`14d`…`overdue`) and window as for a document obligation, once per `(source, key, user, bucket)` (table `obligation_plugin_reminders`), in a pass of its own after all document obligations. Message: `Frist: <title>`, the detail appended. Not subject to the notification content dedup: two look-alike obligations are two reminders. |
| Weekly digest | Listed by title in the user's one summary, counted in its totals. |
| Agenda (`/brain/fristen`) | `GET /api/atoms/obligations/plugin` — shown in the urgency groups, without "Bestätigen" and without a source document. If the request fails the page says so in a line of its own and keeps the document obligations. |
| `.ics` export | One all-day event, `UID:obligation:<source>:<key>@renfield`. |
| Calendar auto-push | **Not included.** Its ledger maps a document fact to a calendar event. |

The notifier and the digest only run where their switches are on
(`OBLIGATION_NOTIFIER_ENABLED`, `OBLIGATION_DIGEST_ENABLED`, each with
`PROACTIVE_ENABLED`); the agenda and the export need none.

## Private turns (preparation)

The core carries the types for a turn that must stay on this host
(`services/turn_privacy.py`, #1718), dark behind `TURN_PRIVACY_ENABLED` and not
yet wired to any entry point. A plugin may already register for the two hook
events: `classify_turn` (decide whether a turn is private) and `tool_policy`
(refuse a tool on a turn). Both receive the turn's content, so both must be
registered with `register_hook(event, fn, local_only=True)` — without the mark
the registration raises at plugin load. A classifier that raises, answers
something other than `"private"`/`"normal"`/None, or takes longer than 5 s
makes the turn private. Design and the follow-up plan:
`docs/design/turn-privacy.md`.

## Security model

- **A plugin page runs with the full authority of the session.** It is loaded
  into the shell's document, shares its origin, its cookies and its API client,
  and can call every route the signed-in user can. There is no sandbox. Install
  first-party plugins only; a plugin is as trusted as the backend image it
  ships in.
- The page and the API of a plugin ship in the same image and cannot drift
  apart. Only shell and page can, which is what `api_version` guards.
- A permission on the manifest hides the page; it protects nothing by itself.
  The plugin's API routes must check it (`require_permission`), and must scope
  every query to the caller.
- Plugin pages need the network: they are not part of the shell's offline
  cache and are unavailable while the backend restarts.
- The manifest and the files are data from the instance's own backend. The
  shell still validates every manifest entry before it imports anything.

## Checklist for a plugin with a page

1. Build the UI into the package (`<package>/ui/dist/`) with hashed file names
   and a `manifest.json`.
2. Call `register_plugin` from the entry callable.
3. Stage the package into the backend image (`RENFIELD_BACKEND_EXTRA_PACKAGES`)
   and name it in `PLUGIN_MODULES`; its Python dependencies go into
   `src/backend/requirements.txt`.
4. Deploy with `--migrate` when the plugin's chain has new revisions.
5. Grant the plugin's permission to the roles that should use it — the Admin
   role included.
6. Set `PLUGIN_UI_ENABLED=true`.
