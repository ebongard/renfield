#!/usr/bin/env node
/**
 * Local harness for plugin pages (issue #1742).
 *
 * Serves, on 127.0.0.1 only:
 *
 *  - the PRODUCTION build of the shell (`--shell <dist dir>`), every response
 *    carrying exactly the Content-Security-Policy of src/frontend/nginx.conf
 *    (read from that file, never retyped) plus `X-Content-Type-Options:
 *    nosniff`, as nginx sends them;
 *  - one or more built sample plugins (`--plugin <dir>`, repeatable; each dir
 *    is an output of build.mjs) below `/api/plugins/<id>/ui/`, the way the
 *    plugin's backend will serve them: JavaScript MIME type, immutable caching;
 *  - `GET /api/plugins/ui`, the manifest, assembled from the plugins'
 *    manifest.json files;
 *  - the few API answers the shell needs to render a signed-in page. Every
 *    other `/api` request gets a 404, as an unknown backend route would.
 *
 * The signed-in user is synthetic and NOT an admin, so permission gating is
 * observable: the user holds the permission each loaded plugin's manifest
 * names (and `--grant <permission>`).
 *
 * Extra manifest entries for the refusal and gating cases:
 *   --with-incompatible   adds "sample-future": the first plugin's files,
 *                         announced with host API version 99
 *   --with-forbidden      adds "sample-forbidden": requires a permission the
 *                         user does not hold
 *   --no-plugin-ui        the backend does not announce plugin pages (no
 *                         `plugin_ui_enabled` flag): the shell must then ask
 *                         for neither the manifest nor any plugin chunk
 *
 * Fault injection (no auth -- the harness is local):
 *   GET /__harness/fail-entry?count=N   the next N requests for a plugin
 *                                       script answer 503 (the retry state)
 *   GET /__harness/fail-shell-chunk?count=N
 *                                       the next N requests for the shell's own
 *                                       PluginPage chunk answer 404, as after a
 *                                       frontend rollout that renamed it (the
 *                                       reload notice)
 *   GET /__harness/state                counters (requests per plugin asset)
 *
 * Usage:
 *   node tests/frontend/plugin-sample/harness.mjs --shell <dist> --plugin <dir> [--port 4173]
 */
import { createServer } from 'node:http';
import { readFile, stat } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HOST = '127.0.0.1';
const here = path.dirname(fileURLToPath(import.meta.url));
const NGINX_CONF = path.resolve(here, '../../../src/frontend/nginx.conf');

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.webmanifest': 'application/manifest+json',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.wasm': 'application/wasm',
  '.onnx': 'application/octet-stream',
  '.txt': 'text/plain; charset=utf-8',
};

function parseArgs(argv) {
  const args = { shell: null, plugins: [], port: 4173, grants: [], incompatible: false, forbidden: false, announce: true };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--shell') args.shell = argv[(i += 1)];
    else if (arg === '--plugin') args.plugins.push(argv[(i += 1)]);
    else if (arg === '--port') args.port = Number(argv[(i += 1)]);
    else if (arg === '--grant') args.grants.push(argv[(i += 1)]);
    else if (arg === '--with-incompatible') args.incompatible = true;
    else if (arg === '--with-forbidden') args.forbidden = true;
    else if (arg === '--no-plugin-ui') args.announce = false;
    else throw new Error(`Unknown argument: ${arg}`);
  }
  if (!args.shell) throw new Error('Missing --shell <dist dir>');
  if (args.plugins.length === 0) throw new Error('Missing --plugin <dir>');
  if (!Number.isInteger(args.port) || args.port <= 0) throw new Error('Invalid --port');
  return args;
}

/** The enforced policy, taken from the `map $host $csp { default "..."; }` block. */
async function readCsp() {
  const conf = await readFile(NGINX_CONF, 'utf8');
  const match = conf.match(/map\s+\$host\s+\$csp\s*\{\s*default\s+"([^"]+)";/);
  if (!match) throw new Error(`No $csp map found in ${NGINX_CONF}`);
  return match[1];
}

/** Resolves a URL path below a root directory; null when it would leave the root. */
function resolveBelow(root, urlPath) {
  const target = path.resolve(root, `.${path.posix.normalize(`/${urlPath}`)}`);
  return target === root || target.startsWith(root + path.sep) ? target : null;
}

async function isFile(file) {
  try {
    return (await stat(file)).isFile();
  } catch {
    return false;
  }
}

const args = parseArgs(process.argv.slice(2));
const shellDir = path.resolve(args.shell);
const csp = await readCsp();

/** id -> { dir, manifest } */
const plugins = new Map();
for (const dir of args.plugins) {
  const pluginDir = path.resolve(dir);
  const manifest = JSON.parse(await readFile(path.join(pluginDir, 'manifest.json'), 'utf8'));
  plugins.set(manifest.id, { dir: pluginDir, manifest });
}

const manifestEntries = [...plugins.values()].map((plugin) => plugin.manifest);
const first = manifestEntries[0];
/** Serve the first plugin's files under an alias id. */
function aliasOf(id, overrides) {
  plugins.set(id, { dir: plugins.get(first.id).dir, manifest: null });
  const rebase = (url) => url.replace(`/api/plugins/${first.id}/`, `/api/plugins/${id}/`);
  return { ...first, id, entry: rebase(first.entry), css: rebase(first.css), route: `/plugins/${id}`, ...overrides };
}
if (args.incompatible) {
  manifestEntries.push(
    aliasOf('sample-future', {
      api_version: 99,
      nav: { ...first.nav, label: { de: 'Erweiterung von morgen', en: 'Extension from tomorrow' } },
    }),
  );
}
if (args.forbidden) {
  manifestEntries.push(
    aliasOf('sample-forbidden', {
      permission: 'sample-forbidden.view',
      nav: { ...first.nav, label: { de: 'Gesperrte Erweiterung', en: 'Locked extension' } },
    }),
  );
}

const USER = {
  id: 7,
  username: 'kim.brandis',
  first_name: 'Kim',
  last_name: 'Brandis',
  email: 'kim.brandis@example.org',
  is_active: true,
  role_id: 2,
  role: { id: 2, name: 'Member', permissions: [], created_at: '', updated_at: '' },
  permissions: [
    ...new Set([...plugins.values()].map((plugin) => plugin.manifest?.permission).filter(Boolean)),
    ...args.grants,
  ],
  must_change_password: false,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

const state = { failEntry: 0, failShellChunk: 0, manifestRequests: 0, requests: {} };

/** The shell's lazily loaded chunk that renders plugin pages (src/plugins/routes.tsx). */
const SHELL_PLUGIN_CHUNK = /^\/assets\/PluginPage-[^/]+\.js$/;

/** The API answers a signed-in shell page needs. */
const API_STUBS = {
  '/api/auth/status': {
    auth_enabled: true,
    auth_cookie_enabled: true,
    allow_registration: false,
    sso_providers: [],
    password_form: 'visible',
    features: {},
  },
  '/api/auth/me': USER,
  '/api/config/features': { ...(args.announce ? { plugin_ui_enabled: true } : {}), chat_starters: [] },
  '/api/plugins/ui': { plugins: manifestEntries },
};

function send(res, status, headers, body) {
  res.writeHead(status, headers);
  res.end(body);
}

function sendJson(res, status, value) {
  send(res, status, { 'Content-Type': MIME['.json'], 'Cache-Control': 'no-store' }, JSON.stringify(value));
}

async function servePluginAsset(res, id, rest) {
  const plugin = plugins.get(id);
  const file = plugin ? resolveBelow(plugin.dir, rest) : null;
  const extension = file ? path.extname(file) : '';
  if (!file || !['.js', '.css'].includes(extension) || !(await isFile(file))) {
    return sendJson(res, 404, { detail: 'Not Found' });
  }
  const key = `${id}/${rest}`;
  state.requests[key] = (state.requests[key] ?? 0) + 1;
  if (extension === '.js' && state.failEntry > 0) {
    state.failEntry -= 1;
    return sendJson(res, 503, { detail: 'Service Unavailable (injected by the harness)' });
  }
  return send(
    res,
    200,
    {
      'Content-Type': MIME[extension],
      'Cache-Control': 'public, max-age=31536000, immutable',
      'X-Content-Type-Options': 'nosniff',
    },
    await readFile(file),
  );
}

async function serveApi(req, res, url) {
  const assetMatch = url.pathname.match(/^\/api\/plugins\/([a-z][a-z0-9-]*)\/ui\/(.+)$/);
  if (assetMatch && req.method === 'GET') return servePluginAsset(res, assetMatch[1], assetMatch[2]);
  const pingMatch = url.pathname.match(/^\/api\/plugins\/([a-z][a-z0-9-]*)\/ping$/);
  if (pingMatch && req.method === 'GET' && plugins.has(pingMatch[1])) {
    return sendJson(res, 200, { message: `pong from ${pingMatch[1]}` });
  }
  if (url.pathname === '/api/plugins/ui') state.manifestRequests += 1;
  if (req.method === 'GET' && Object.hasOwn(API_STUBS, url.pathname)) {
    return sendJson(res, 200, API_STUBS[url.pathname]);
  }
  return sendJson(res, 404, { detail: 'Not Found' });
}

async function serveShell(res, url) {
  if (SHELL_PLUGIN_CHUNK.test(url.pathname) && state.failShellChunk > 0) {
    state.failShellChunk -= 1;
    return send(res, 404, { 'Content-Type': MIME['.txt'], 'Cache-Control': 'no-store' }, 'Not Found');
  }
  const requested = resolveBelow(shellDir, decodeURIComponent(url.pathname));
  const file = requested && (await isFile(requested)) ? requested : path.join(shellDir, 'index.html');
  const extension = path.extname(file);
  return send(
    res,
    200,
    {
      'Content-Type': MIME[extension] ?? 'application/octet-stream',
      'Cache-Control': 'no-cache, must-revalidate',
      'X-Content-Type-Options': 'nosniff',
      'Content-Security-Policy': csp,
    },
    await readFile(file),
  );
}

const server = createServer((req, res) => {
  const url = new URL(req.url ?? '/', `http://${HOST}`);
  let handled;
  if (url.pathname === '/__harness/fail-entry') {
    state.failEntry = Math.max(0, Number(url.searchParams.get('count') ?? 1) || 0);
    handled = Promise.resolve(sendJson(res, 200, state));
  } else if (url.pathname === '/__harness/fail-shell-chunk') {
    state.failShellChunk = Math.max(0, Number(url.searchParams.get('count') ?? 1) || 0);
    handled = Promise.resolve(sendJson(res, 200, state));
  } else if (url.pathname === '/__harness/state') {
    handled = Promise.resolve(sendJson(res, 200, state));
  } else if (/^\/(api|ws)(\/|$)/.test(url.pathname)) {
    handled = serveApi(req, res, url);
  } else if (req.method === 'GET' || req.method === 'HEAD') {
    handled = serveShell(res, url);
  } else {
    handled = Promise.resolve(send(res, 405, {}, ''));
  }
  handled.catch((error) => {
    console.error(error);
    if (!res.headersSent) send(res, 500, {}, '');
    else res.end();
  });
});

server.listen(args.port, HOST, () => {
  console.log(`Harness on http://${HOST}:${args.port}`);
  console.log(`  shell:   ${shellDir}`);
  console.log(`  plugins: ${manifestEntries.map((entry) => `${entry.id} (api ${entry.api_version})`).join(', ')}`);
  console.log(`  CSP:     ${csp}`);
});

for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => server.close(() => process.exit(0)));
}
