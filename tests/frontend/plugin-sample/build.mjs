#!/usr/bin/env node
/**
 * Builds the sample plugin page (issue #1742) with the plugin SDK
 * (packages/plugin-sdk), the way a plugin repository builds its UI.
 *
 *   node tests/frontend/plugin-sample/build.mjs --out <dir> [--id sample] [--no-scope]
 *
 * Differences to a real plugin, both for the harness:
 *  - nothing is installed for the sample: Vite and Tailwind come from the
 *    packages installed for the shell (src/frontend/node_modules);
 *  - `--id` builds the same page under another plugin id, and `--no-scope`
 *    leaves the stylesheet unscoped -- that build exists solely as the
 *    negative control that shows why scoping is needed.
 */
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { buildPluginUi } from '../../../packages/plugin-sdk/index.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));

function parseArgs(argv) {
  const args = { id: null, scope: true, out: null };
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--out') args.out = argv[(i += 1)];
    else if (argv[i] === '--id') args.id = argv[(i += 1)];
    else if (argv[i] === '--no-scope') args.scope = false;
    else throw new Error(`Unknown argument: ${argv[i]}`);
  }
  if (!args.out) throw new Error('Missing --out <dir>');
  return args;
}

const args = parseArgs(process.argv.slice(2));
const { entry, ...plugin } = JSON.parse(await readFile(path.join(here, 'plugin-ui.json'), 'utf8'));

const manifest = await buildPluginUi({
  root: here,
  outDir: path.resolve(args.out),
  entry,
  // A plugin's permissions carry its id as prefix (the backend refuses others).
  plugin: args.id ? { ...plugin, id: args.id, permission: `${args.id}.view` } : plugin,
  toolchainRoot: path.resolve(here, '../../../src/frontend'),
  scope: args.scope,
});
console.log(`Built plugin "${manifest.id}" into ${path.resolve(args.out)}: ${manifest.entry}, ${manifest.css}`);
