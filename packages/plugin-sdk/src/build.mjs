/**
 * Builds a plugin page the way the shell expects it: one ES module and at
 * most one stylesheet with content-hashed names, plus `manifest.json`.
 *
 * ONE module, also for a plugin that splits its code (`lazy(() =>
 * import('./X'))`): dynamic imports are inlined into the entry. A second chunk
 * would be a file the manifest does not name -- the backend serves it without
 * the entry's immutable caching, a later build would not clean it up, and the
 * shell's retry after a failed load re-imports only the entry, never a chunk.
 * A build that emits more than one script anyway fails.
 *
 * The libraries the shell lends (React, router, query client, i18n) are not
 * bundled: their imports resolve to shims over the host API. The stylesheet is
 * compiled by Tailwind against the shell's design tokens and scoped to the
 * plugin's root element.
 *
 * Vite and Tailwind are taken from the plugin project (`toolchainRoot`), not
 * from this package: the SDK is used by path and has no dependencies of its
 * own installed.
 */
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { mkdir, readdir, readFile, rename, rm, rmdir, stat, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

import { readHostExports } from './contract.mjs';
import { hostShims } from './hostShims.mjs';
import { createManifest } from './manifest.mjs';
import { scopeCss } from './scopeCss.mjs';
import { pluginTheme, THEME_SPECIFIER } from './theme.mjs';

/** Files a build leaves in the output directory; older ones are replaced. */
const OUTPUT_PATTERN = /^(plugin-[0-9a-f]{10}\.(js|css)|plugin\.(js|css)|manifest\.json)$/;

async function exists(file) {
  try {
    await stat(file);
    return true;
  } catch {
    return false;
  }
}

/** Renames a build output to carry its content hash; null when it was not emitted. */
async function hashedName(dir, file) {
  if (!(await exists(path.join(dir, file)))) return null;
  const content = await readFile(path.join(dir, file));
  const hash = createHash('sha256').update(content).digest('hex').slice(0, 10);
  const extension = path.extname(file);
  const name = `${path.basename(file, extension)}-${hash}${extension}`;
  await rename(path.join(dir, file), path.join(dir, name));
  return name;
}

/** What a Vite build emitted, from what `build()` resolved with. */
function emittedFiles(result) {
  return (Array.isArray(result) ? result : [result]).flatMap((entry) => entry.output);
}

/**
 * Refuses a build that emitted more than one script, after removing every file
 * that build wrote, so that no half of it is left to be committed.
 */
async function assertSingleScript(outputDir, result) {
  const written = emittedFiles(result);
  // Chunks and `.js`/`.mjs` assets (a worker, for example): the shell loads exactly one.
  const scripts = written
    .filter((file) => file.type === 'chunk' || /\.m?js$/.test(file.fileName))
    .map((file) => file.fileName);
  if (scripts.length === 1) return;
  for (const file of written) {
    await rm(path.join(outputDir, file.fileName), { force: true });
    // A sub directory the build created for it goes too, if nothing else is in it.
    for (let dir = path.dirname(file.fileName); dir !== '.'; dir = path.dirname(dir)) {
      await rmdir(path.join(outputDir, dir)).catch(() => {});
    }
  }
  throw new Error(
    `The build emitted ${scripts.length} scripts (${scripts.join(', ')}); a plugin page must be ONE module. ` +
      'Dynamic imports are inlined; a worker or another separately emitted script is not supported.',
  );
}

/** Removes what an earlier build wrote -- and nothing else -- from the output directory. */
async function clearOutputs(outDir) {
  await mkdir(outDir, { recursive: true });
  for (const name of await readdir(outDir)) {
    if (OUTPUT_PATTERN.test(name)) await rm(path.join(outDir, name));
  }
}

/**
 * @param {object} options
 * @param {string} options.root            the plugin's UI project directory
 * @param {string} options.outDir          output directory (relative to `root` or absolute)
 * @param {string} [options.entry]         entry module, relative to `root` (default `src/index.tsx`)
 * @param {object} options.plugin          `{ id, version, nav, permission }`, see `createManifest`
 * @param {string} [options.toolchainRoot] directory whose `node_modules` holds vite and
 *                                         tailwind (default: `root`)
 * @param {boolean} [options.scope]        `false` leaves the stylesheet unscoped. For the
 *                                         negative control of the scoping test only: an
 *                                         unscoped plugin stylesheet restyles the shell.
 * @returns {Promise<object>} the manifest entry that was written
 */
export async function buildPluginUi({
  root,
  outDir,
  entry = 'src/index.tsx',
  plugin,
  toolchainRoot = root,
  scope = true,
}) {
  if (!root || !outDir) throw new Error('buildPluginUi needs "root" and "outDir"');
  const rootDir = path.resolve(root);
  const outputDir = path.resolve(rootDir, outDir);
  // Validates the plugin's description before anything is built or removed.
  createManifest({ ...plugin, entryFile: 'plugin.js' });

  const require = createRequire(path.join(path.resolve(toolchainRoot), 'package.json'));
  const viteEntry = path.join(path.dirname(require.resolve('vite/package.json')), 'dist/node/index.js');
  const { build } = await import(pathToFileURL(viteEntry).href);
  const tailwind = require('@tailwindcss/postcss');
  const theme = pluginTheme({ resolvePackageFile: (specifier) => require.resolve(specifier) });

  await clearOutputs(outputDir);
  const result = await build({
    configFile: false,
    root: rootDir,
    logLevel: 'warn',
    plugins: [hostShims({ hostExports: await readHostExports(), pluginId: plugin.id }), theme],
    // Always the production JSX runtime, whatever NODE_ENV the caller runs
    // under: the host lends `react/jsx-runtime`, not the development one.
    esbuild: { jsx: 'automatic', jsxDev: false },
    define: { 'process.env.NODE_ENV': JSON.stringify('production') },
    css: {
      postcss: {
        plugins: [tailwind({ base: rootDir }), ...(scope ? [scopeCss({ pluginId: plugin.id })] : [])],
      },
    },
    build: {
      outDir: outputDir,
      emptyOutDir: false,
      copyPublicDir: false,
      cssCodeSplit: false,
      minify: true,
      // The shims re-export every member of a shared library; reading a member
      // has no side effect, so the ones this plugin does not use are dropped.
      rollupOptions: {
        treeshake: { propertyReadSideEffects: false },
        // One module: code split with `import()` stays inside the entry.
        output: { inlineDynamicImports: true },
      },
      lib: {
        entry: path.resolve(rootDir, entry),
        formats: ['es'],
        fileName: () => 'plugin.js',
        cssFileName: 'plugin',
      },
    },
  });

  await assertSingleScript(outputDir, result);
  const entryFile = await hashedName(outputDir, 'plugin.js');
  if (entryFile === null) throw new Error('The build produced no plugin.js');
  const cssFile = await hashedName(outputDir, 'plugin.css');
  if (cssFile !== null && !theme.wasUsed()) {
    throw new Error(
      `The plugin's stylesheet does not import the theme entry. It must start with: @import '${THEME_SPECIFIER}';`,
    );
  }
  const manifest = createManifest({ ...plugin, entryFile, cssFile });
  await writeFile(path.join(outputDir, 'manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`);
  return manifest;
}
