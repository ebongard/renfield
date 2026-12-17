#!/usr/bin/env node
/**
 * Builds a plugin page from its description file.
 *
 *   node <renfield>/packages/plugin-sdk/cli.mjs [--root <dir>] [--out <dir>] [--toolchain <dir>]
 *
 *   --root       the plugin's UI project (default: the current directory); it
 *                holds `plugin-ui.json` and the sources
 *   --out        output directory; overrides `outDir` of plugin-ui.json
 *   --toolchain  directory whose node_modules holds vite and tailwind
 *                (default: --root)
 *
 * plugin-ui.json:
 *   { "id": "...", "version": "...", "entry": "src/index.tsx", "outDir": "...",
 *     "nav": { "label": { "de": "...", "en": "..." }, "icon": "...", "section": "main" },
 *     "permission": "..." }
 */
import { readFile } from 'node:fs/promises';
import path from 'node:path';

import { buildPluginUi } from './src/build.mjs';

function parseArgs(argv) {
  const args = { root: process.cwd(), out: null, toolchain: null };
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--root') args.root = argv[(i += 1)];
    else if (argv[i] === '--out') args.out = argv[(i += 1)];
    else if (argv[i] === '--toolchain') args.toolchain = argv[(i += 1)];
    else throw new Error(`Unknown argument: ${argv[i]}`);
  }
  return args;
}

const args = parseArgs(process.argv.slice(2));
const root = path.resolve(args.root);
const { entry, outDir, ...plugin } = JSON.parse(await readFile(path.join(root, 'plugin-ui.json'), 'utf8'));
const out = args.out ?? outDir;
if (!out) throw new Error('No output directory: pass --out or set "outDir" in plugin-ui.json');

const manifest = await buildPluginUi({
  root,
  outDir: out,
  ...(entry ? { entry } : {}),
  plugin,
  ...(args.toolchain ? { toolchainRoot: args.toolchain } : {}),
});
console.log(`Built plugin "${manifest.id}" (host API ${manifest.api_version}) into ${path.resolve(root, out)}`);
