---
paths:
  - "src/backend/utils/plugin_registry.py"
  - "src/backend/utils/plugin_migrations.py"
  - "src/backend/utils/plugin_db_revisions.py"
  - "src/backend/api/routes/plugin_ui.py"
  - "bin/lib/plugin-migration-gate.sh"
---
# Plugin pages, permissions, migration chains (#1742)

Reference: `docs/PLUGIN_UI.md`. The shell half lives in `src/frontend/src/plugins/` (`types.ts` is the contract).

## Invariants
- **Only what loaded contributes.** `load_plugin_spec` runs the entry callable inside `loading(spec)`; if it raises,
  everything it registered is rolled back. Never add a registration path that bypasses it.
- **Entry file, stylesheet and `api_version` come from the BUILT `manifest.json`**, never from a Python argument:
  the shell refuses a foreign host-API version on the manifest's word alone, before it fetches the module.
- **A broken UI does not fail the plugin load** (its API stays up) — `ui_error` is set and the deploy gate refuses
  the image. An invalid id, permission or migration declaration DOES fail it (`PLUGIN_REQUIRED` judges that).
- **Flag off = the 404 of an unknown route, before authentication** (`_caller` resolves the flag first). The flag
  gates the two routes only; permissions and migration chains work without it.
- **Files and manifest entry have ONE visibility rule** (`may_see`): auth on needs a session and the exact
  permission. `admin` implies nothing in the backend — do not add a wildcard here while the plugin's own routes
  use `require_permission`, or admins get a page that only shows 403s.
- **Served: regular files below the registered directory with an allow-listed extension.** No dot segments, no
  symlink out, no HTML (a same-origin document under `/api`). `immutable` only for the manifest's entry and
  stylesheet, and only when the hex in `<stem>-<hex>.<ext>` is the start of the file's SHA-256 (checked at
  registration) — a name that merely looks hashed (a date) is `no-cache`.
- **Plugin permissions are `<id>.<name>`, accepted by the role API only while the plugin is loaded** — not a
  prefix rule like `mcp.`. On update a role keeps a string it already carries only if it is plugin-shaped
  (`is_plugin_permission_shaped`: no core prefix); any other unknown string is a 400, as before plugins.
- **A plugin chain has its own version table and never enters the core chain.** After `upgrade` the declared
  table must hold the head, otherwise the command fails (a name that differs from the plugin's `env.py`).
- **`plugin_db_revisions.py` is piped into the OLD pod by the deploy gate**: SQLAlchemy + `utils.config` only,
  no other project import. Table names are validated before they become identifiers.
- **The gate's judgement is one file** (`bin/lib/plugin-migration-gate.sh`) for k8s and compose; every line the
  CLI means starts with `RENFIELD_PLUGIN_`, and a missing closing line is a refusal, never a pass.

## Traps
- The role editor ALWAYS reads plugin entries from `/api/roles/permissions/all` (`usePluginPermissionsQuery`,
  not tied to `plugin_ui_enabled`): the flag gates pages only, and a plugin without a page needs its permissions
  assignable too. Do not hide them behind the flag on either side.
- A bearer-only client (auth on, cookie session off; the mobile app) cannot `import()` a plugin file — 401.
- `describe` runs in a bare container: an entry callable that needs instance configuration to register stops
  the deploy. One that registers its chain only behind its own flag registers NOTHING there and passes the
  k8s gate unseen — register unconditionally, gate behaviour (routes, hooks) on the flag.
- A retired core permission family goes into `_RETIRED_CORE_PREFIXES` (`plugins` since #133): stored roles may
  still carry the old strings, and a plugin with that id would inherit them.
