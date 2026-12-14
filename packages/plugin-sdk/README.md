# Renfield plugin SDK

Build preset and host API types for **plugin pages**: pages that a Renfield
backend plugin contributes to the web interface at runtime (issue #1742).

A plugin page is built in the plugin's own repository, travels inside the
plugin's Python package, is served by the backend below
`/api/plugins/<id>/ui/` and is loaded by the shell (the Renfield frontend) when
the user opens it. The shell is never rebuilt for a plugin and never sees its
source.

This package is private and not published. It is used **by path** from a
Renfield checkout — it reads parts of the contract from the shell's sources
next to it (`src/frontend/src/plugins/sdk/`, `src/frontend/src/theme/`), so it
only works inside that checkout. It has no dependencies of its own; the build
tools come from the plugin project.

Background and the decision behind this design:
`docs/design/gui-contribution-model.md` §15. Design rules for a plugin page:
`DESIGN.md` (§Plugin pages).

## What a built plugin page consists of

```
<python package>/ui/
  manifest.json            what the backend reports through GET /api/plugins/ui
  plugin-<hash>.js         one ES module (entry)
  plugin-<hash>.css        one stylesheet (absent if the page has none)
```

**One module, always.** Code a plugin splits with `lazy(() => import('./X'))`
is inlined into the entry; the build never writes a second chunk. A chunk would
be a file the manifest does not name: the backend serves it without the
entry's immutable caching, a later build would not remove it, and the shell's
retry after a failed load re-imports the entry only. A build that emits a
second script anyway — a worker (`new Worker(new URL('./w.ts', import.meta.url))`)
is the known case — fails, and leaves none of its files behind.

**The built output is committed** into the plugin's Python package under a
`ui/` directory. The backend image is built from the Python package alone —
there is no Node toolchain in that build — and the deploy gate refuses an image
whose plugin declares a UI but carries no `manifest.json` or entry file.
Rebuild and commit `ui/` whenever the page's sources change.

On the Python side the plugin points the backend at that directory when it
registers itself (`register_plugin(..., ui_dir=...)`, see the backend's plugin
registry). Everything about the page — entry file, stylesheet, host API
version, navigation entry, permission — is read from `manifest.json`, never
passed in Python, so module and bundle cannot disagree.

## Workflow

### 1. Project layout

A plugin's UI project is a directory with its own `package.json` and
`node_modules`:

```
ui-src/
  package.json
  plugin-ui.json
  tsconfig.json
  src/
    index.tsx
    style.css
    ...
```

`package.json` needs the build tools and the type packages as
`devDependencies`, in the versions the shell uses (see `peerDependencies` in
this package's `package.json`): `vite`, `tailwindcss`, `@tailwindcss/postcss`,
`typescript`, `@types/react`, `@types/react-dom`, and — for types only —
`react-router`, `@tanstack/react-query`, `react-i18next`, `i18next`, `axios`.
None of the runtime libraries ends up in the bundle.

### 2. Describe the plugin: `plugin-ui.json`

```json
{
  "id": "rental",
  "version": "0.1.0",
  "entry": "src/index.tsx",
  "outDir": "../renfield_plugin_rental/ui",
  "nav": {
    "label": { "de": "Nebenkosten", "en": "Utility costs" },
    "icon": "receipt",
    "section": "main"
  },
  "permission": "rental.manage"
}
```

| Field | Meaning |
|---|---|
| `id` | Plugin id: lower-case letters, digits, `-`; at most 40 characters. It is the URL segment (`/plugins/<id>`), the i18n namespace suffix and the permission prefix. Must equal the id the plugin registers in the backend. |
| `version` | The plugin's own version (informational). |
| `entry` | Entry module, relative to the project (default `src/index.tsx`). |
| `outDir` | Where the build writes, relative to the project: the `ui/` directory of the Python package. |
| `nav.label` | Label of the navigation entry per language. The plugin's own translations are not loaded yet when the navigation renders, so the label lives here. At least one language; the shell falls back to German, then English. |
| `nav.icon` | A name from the shell's icon allowlist (`src/frontend/src/plugins/icons.ts`: `building`, `calculator`, `document`, `home`, `puzzle`, `receipt`, `wallet`). The manifest carries a name, never markup; an unknown name gets the default icon. |
| `nav.section` | `main` or `admin`. |
| `permission` | Permission a user needs to see the page, or `null` for every signed-in user. It must be a permission the plugin registers in the backend (`<id>.<name>`) or a core permission. |

### 3. The entry module

```tsx
// src/index.tsx
import './style.css';

export { default } from './Page';          // the page component
export { resources } from './locales';     // optional: translations per language
export { meta } from '@renfield/plugin-meta';
```

The three exports are the module contract the shell checks:

- `default` — a React component. It is rendered inside the shell's layout and
  providers and owns every path below `/plugins/<id>` (use `<Routes>` with
  relative routes for sub-pages).
- `meta` — `{ id, apiVersion }`. Always re-export it from
  `@renfield/plugin-meta`: the build generates it from the same values it
  writes into the manifest.
- `resources` — `{ de: {...}, en: {...} }`, registered as i18n namespace
  `plugin-<id>`. Use it with `useTranslation(namespace)`.

Write the page as ordinary React code:

```tsx
import { useState } from 'react';
import { Link, Route, Routes } from 'react-router';
import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { apiClient, useAuth, usePortalTarget } from '@renfield/plugin-host';
import { apiRoot, namespace, pluginId } from '@renfield/plugin-meta';
```

### 4. The stylesheet

```css
/* src/style.css */
@import '@renfield/plugin-sdk/theme.css';
@source './';
```

The first line is mandatory (the build fails without it). It makes the
stylesheet compile against the shell's design tokens. Use Tailwind utilities
with the shell's tokens (`bg-accent-50`, `text-primary-700`, `dark:` variants);
never hardcode colors. Every user-facing string goes through i18n; every
surface needs its `dark:` variant.

### 5. TypeScript

```json
{
  "extends": "<renfield>/packages/plugin-sdk/tsconfig.plugin.json",
  "include": ["src", "<renfield>/packages/plugin-sdk/types"]
}
```

The base configuration resolves the type imports of the SDK's declarations
from the plugin project's own `node_modules`. `types/` declares the two modules
that exist only in a plugin build (`@renfield/plugin-host`,
`@renfield/plugin-meta`) and `*.css` imports. The host API's types are
importable as `import type { HostApi, HostAuth } from '<renfield>/packages/plugin-sdk/types'`.

### 6. Build

```sh
node <renfield>/packages/plugin-sdk/cli.mjs --root ui-src
```

`--out <dir>` overrides `outDir`; `--toolchain <dir>` names another directory
whose `node_modules` holds Vite and Tailwind. The build replaces the files of
an earlier build in the output directory (`plugin-*.js`, `plugin-*.css`,
`manifest.json`) and leaves everything else there alone.

From a script: `import { buildPluginUi } from '<renfield>/packages/plugin-sdk/index.mjs'`.

Then commit the output directory.

### 7. Try it

`tests/frontend/plugin-sample/` in the Renfield tree is a complete plugin page
built with this SDK, and `harness.mjs` next to it serves a production build of
the shell together with built plugins on `127.0.0.1`, under the Content
Security Policy of `src/frontend/nginx.conf`. Its header comment lists the
options (an incompatible plugin, a forbidden one, an instance without plugin
pages, fault injection).

## What the host lends

A plugin bundle contains **none** of the libraries below. Their imports resolve
to the shell's own instances, so there is exactly one React, one router, one
query client and one i18n instance on the page. A second copy would break
hooks and contexts.

| Import in the plugin | Lent |
|---|---|
| `react` | the members listed in `src/frontend/src/plugins/sdk/host-exports.json` (components, hooks, `createElement`, …) |
| `react/jsx-runtime` | `jsx`, `jsxs`, `Fragment` (what compiled JSX needs) |
| `react-dom` | `createPortal`, `flushSync`, `useFormStatus` |
| `react-router` | links, routes and the routing hooks |
| `@tanstack/react-query` | the query and mutation hooks, `keepPreviousData`, `skipToken` |
| `react-i18next` | `useTranslation`, `Trans` |
| `@renfield/plugin-host` | `apiClient` (the shell's axios instance: session cookie, CSRF header, 401 refresh), `queryClient`, `useAuth`, `i18n`, `usePortalTarget`, `apiVersion` |

Each library is lent as an **explicit list of members** — that list is the
contract. `host-exports.json` is the authoritative list; the build generates
the redirects from it.

- Importing a member that is not on the list **fails the build**
  (`... is not exported by ...`) instead of yielding `undefined` in the browser.
- Importing another entry point of a lent library (`react-dom/client`,
  `react/jsx-dev-runtime`, …) fails the build too: it would bundle a second copy.
- Any other library (a date picker, a chart library, icons) is bundled into the
  plugin as usual. If it depends on React it must import React the normal way,
  so that the redirect applies to it as well.

`useAuth()` promises to a plugin what `HostAuth` declares: the user, the
loading and signed-in state, feature flags and the permission checks. Use
`apiClient` for every request to the backend; do not build your own client and
never read tokens.

From the stylesheet side the host lends the **component classes** listed in
`src/frontend/src/plugins/sdk/contract-classes.json`: `.card`, `.input`,
`.input-error`, `.btn`, `.btn-primary`, `.btn-secondary`, `.btn-danger`,
`.btn-success`, `.btn-ghost`. They come from the shell's stylesheet at runtime;
do not define or copy them. No other class of the shell may be relied on.

## The portal rule

**Never portal into `document.body`.** Use the element the host hands out:

```tsx
import { createPortal } from 'react-dom';
import { usePortalTarget } from '@renfield/plugin-host';

function Dialog({ children }) {
  const target = usePortalTarget();
  return createPortal(<div role="dialog">{children}</div>, target);
}
```

Why: every rule of a plugin's stylesheet is scoped to elements below
`[data-renfield-plugin="<id>"]` (see below). The page's root element carries
that attribute — `document.body` does not. A dialog, menu or toast portalled
into `document.body` would lose every utility only the plugin's stylesheet
defines. The portal target is a direct child of `document.body` (so it escapes
the page's overflow and stacking contexts like a body portal does) that carries
the same attribute. It exists as long as the page is mounted and is in the
document before the page's first `autoFocus` or layout effect runs.

For a library with its own portal (a headless dialog, a popover), pass the
target as the library's portal container option.

`usePortalTarget()` throws outside a plugin page.

## How the stylesheet is isolated

The plugin's stylesheet is a second, separately compiled Tailwind output in the
same document as the shell's. Two things keep the two apart:

- **Scoping.** Every rule is prefixed with
  `:where([data-renfield-plugin="<id>"])`. It matches only inside the plugin's
  page element (and portal target) and adds no specificity. Without it a
  plugin's `.bg-white` would land after the shell's `.dark:bg-gray-800` in the
  same cascade layer and turn the shell white in dark mode.
  `:root` and `:host` are no exception: `:root .card` becomes
  `:root :where([data-renfield-plugin="<id>"]) .card`, and a bare
  `:root { … }` a rule on the plugin's own element. State on the document
  element still works (`:root.dark .x`).
- **Token fallbacks.** The values of the tokens the plugin uses are emitted
  into the cascade layer `renfield-plugin-tokens`, which the shell declares
  first — the lowest priority. They apply only to tokens the shell's own
  stylesheet does not contain and can never override a shell token. That
  token block (`:root, :host` holding nothing but custom properties, in that
  layer, also inside `@media`/`@supports` there) is the only rule left
  unscoped; a `:root` rule with any other declaration is scoped like the rest.
  A pseudo-element of the document (`:root::selection`,
  `:root::view-transition-old(…)`) cannot be scoped and fails the build.
- **Keyframe names.** `@keyframes` names are global, and the shell has its own
  (`pulse-slow`, `fadeSlideIn`, `spin`, …). The build renames every keyframe
  the stylesheet declares to `<id>-<name>` (`pulse-slow` → `rental-pulse-slow`;
  a name that already starts with `<id>-` is kept) and rewrites the references
  in the same stylesheet: `animation`, `animation-name` and Tailwind's
  `--animate-*` tokens. Write the plain name in your CSS. A keyframe name
  referenced from anywhere else — an inline `style`, a custom property other
  than `--animate-*`, script — is not rewritten: write the prefixed name there.
  The build fails on a keyframe name it could not rewrite unambiguously: an
  animation keyword (`infinite`, `ease`, `both`, …), a name that is no plain
  identifier, or `x` next to `<id>-x`. A `--animate-*` token the shell defines
  too (`--animate-spin`, …) keeps the shell's value at runtime, so that
  utility plays the shell's animation; name your own token differently.

**Global at-rules.** `@font-face` and `@property` cannot be scoped and apply to
the whole document. A `@font-face` with a family name the shell uses replaces
the shell's font; give a plugin font a family name that starts with the plugin
id, or better, use the shell's fonts. `@property` registrations are
first-come: Tailwind's own (`--tw-*`) are identical to the shell's and
harmless; register custom properties of your own only under a name that starts
with `--<id>-`.

The stylesheet contains no reset: the shell's is already in the document.

## The version rule

`HOST_API_VERSION` (currently **1**) names the contract: the members the host
lends, the module exports the shell expects, the manifest shape, the lent
component classes and the tokens.

- A plugin is built against **exactly one** host API version — the one of the
  Renfield checkout whose SDK built it. The build writes it into
  `manifest.json` (`api_version`) and into the module (`meta.apiVersion`) from
  one constant.
- The shell loads a plugin only if that version **equals** its own. A plugin
  announced with another version is neither fetched nor run; the user sees a
  message naming both versions.
- **Adding** to the contract (a new lent member, a new lent class) is
  compatible and does not change the version. A plugin that uses the addition
  then needs a shell that has it — rebuild against the newer checkout and
  deploy the shell first.
- **Removing or changing** anything is a new version. Every plugin page must
  then be rebuilt with the new SDK and its `ui/` directory committed again; the
  shell refuses the old builds until that happened.

Plugin UI and plugin API ship in the same backend image, so they cannot drift
apart. Only shell and plugin can, and that is what the version guards.

## Limits to know

- Plugin pages are **network-only**: not available offline or while the backend
  restarts. The shell shows a retry state — also on a deep link or a reload of
  `/plugins/<id>` while the plugin list, or the feature flags that announce
  it, cannot be fetched.
- The backend serves the files to the same callers that see the page (session
  cookie). A client that authenticates with a bearer header only cannot
  `import()` them.
- Plugin code runs with the **full authority of the user's session**. This
  mechanism is for first-party plugins; there is no sandbox.
- The source language of a plugin page is English; UI strings are translated
  (at least German and English).

## Package contents

| Path | What |
|---|---|
| `cli.mjs` | builds a plugin project from its `plugin-ui.json` |
| `index.mjs` / `index.d.mts` | `buildPluginUi`, `createManifest` and the parts of the preset |
| `src/hostShims.mjs` | Vite plugin: redirects the lent libraries to the host API |
| `src/scopeCss.mjs` | PostCSS plugin: scopes the stylesheet, moves token values into the fallback layer, renames keyframes |
| `src/theme.mjs`, `theme.css` | the shared theme entry of a plugin stylesheet |
| `src/manifest.mjs` | writes `manifest.json` in the shape the shell validates |
| `src/contract.mjs` | host API version and the other constants of the contract |
| `types/` | host API types and the declarations of the build-only modules |
| `tsconfig.plugin.json` | base TypeScript configuration for a plugin project |

The SDK is tested from the Renfield tree:
`tests/frontend/react/plugins/sdk.test.ts` (constants and manifest against the
shell, the preset's parts, real builds including a project outside the tree,
and the host API types against the shell's object).
