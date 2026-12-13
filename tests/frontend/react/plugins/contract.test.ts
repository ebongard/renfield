/**
 * Promises of the plugin contract that live in the shell's BUILD rather than
 * in its code (issue #1742):
 *
 *  1. The component classes plugin pages rely on (.card, .input, .btn-primary,
 *     ...) are in the shell's stylesheet even when no shell source uses them.
 *     Checked on the stylesheet as the build compiles it (same PostCSS plugin,
 *     same index.css), with a source set that uses NONE of them.
 *  2. Of the two lazily loaded plugin chunks, the page loader stays out of the
 *     service worker's precache (the exclusion in vite.config.ts names the
 *     module, so renaming one without the other must fail here) and the
 *     wiring stays IN it: the precached main chunk names the wiring chunk, so
 *     the two must come from the same build.
 *  3. Nothing in the main bundle imports plugin code except the hook and the
 *     placeholder route for a manifest that is not there yet -- and neither
 *     of them pulls in the loader, the wiring or the host API.
 */
import { describe, it, expect, beforeAll } from 'vitest';
import { createRequire } from 'node:module';
import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

import contractClasses from '../../../../src/frontend/src/plugins/sdk/contract-classes.json';

const FRONTEND = path.resolve(__dirname, '../../../../src/frontend');
const SRC = path.join(FRONTEND, 'src');
const INDEX_CSS = path.join(SRC, 'index.css');

// The shell's own toolchain: what `vite build` compiles the stylesheet with.
const requireFromShell = createRequire(path.join(FRONTEND, 'package.json'));

interface CssRule {
  selectors?: string[];
}
interface CssRoot {
  walkRules(callback: (rule: CssRule) => void): void;
}

/** Compiles `css` as the shell's index.css, scanning `sourceRoot` for class names. */
async function compileShellStylesheet(css: string, sourceRoot: string): Promise<Set<string>> {
  const postcss = requireFromShell('postcss') as (plugins: unknown[]) => {
    process(input: string, options: { from: string }): Promise<{ root: CssRoot }>;
  };
  const tailwind = requireFromShell('@tailwindcss/postcss') as (options: { base: string; optimize: boolean }) => unknown;
  const result = await postcss([tailwind({ base: sourceRoot, optimize: false })]).process(css, { from: INDEX_CSS });
  const classes = new Set<string>();
  result.root.walkRules((rule) => {
    for (const selector of rule.selectors ?? []) {
      for (const match of selector.matchAll(/\.((?:\\.|[A-Za-z0-9_-])+)/g)) classes.add(match[1]);
    }
  });
  return classes;
}

const SAFELIST = /@source\s+inline\("([^"]*)"\);/;

describe('contract classes in the shell stylesheet', () => {
  const indexCss = readFileSync(INDEX_CSS, 'utf8');
  let withSafelist: Set<string>;
  let withoutSafelist: Set<string>;

  beforeAll(async () => {
    // Source trees in which no class is used at all: the worst case of "the
    // shell stopped using it". One per compile -- the Tailwind plugin caches
    // its compiler per input file and source root, not per content.
    const emptyRoots = [0, 1].map(() => mkdtempSync(path.join(tmpdir(), 'renfield-contract-css-')));
    try {
      withSafelist = await compileShellStylesheet(indexCss, emptyRoots[0]);
      withoutSafelist = await compileShellStylesheet(indexCss.replace(SAFELIST, ''), emptyRoots[1]);
    } finally {
      for (const root of emptyRoots) rmSync(root, { recursive: true, force: true });
    }
  }, 60_000);

  it('promises the classes DESIGN.md names as shared', () => {
    for (const name of ['card', 'input', 'btn-primary', 'btn-secondary']) {
      expect(contractClasses).toContain(name);
    }
  });

  it('safelists exactly the classes of the contract', () => {
    const safelisted = indexCss.match(SAFELIST)?.[1].split(/\s+/).filter(Boolean) ?? [];
    expect([...safelisted].sort()).toEqual([...contractClasses].sort());
  });

  it.each(contractClasses)('keeps .%s in the compiled stylesheet although no source uses it', (name) => {
    expect(withSafelist.has(name)).toBe(true);
  });

  it('really compiled without any source: a class outside the contract is gone', () => {
    // Negative control for the test above. These are defined exactly like
    // .card (@utility) and are used all over the shell's real sources.
    for (const name of ['card-elevated', 'tier-badge', 'empty-state']) {
      expect(contractClasses).not.toContain(name);
      expect(withSafelist.has(name)).toBe(false);
    }
  });

  it('would lose the @utility classes of the contract without the safelist', () => {
    // Negative control for the safelist itself.
    expect(withoutSafelist.has('card')).toBe(false);
    expect(withoutSafelist.has('input')).toBe(false);
    expect(withSafelist.has('card')).toBe(true);
  });
});

/** Source without comments: prose about an import is not an import. */
function stripComments(source: string): string {
  return source.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
}

/** Module names of the relative dynamic imports in a source file: each becomes a chunk of that name. */
function lazyChunkNames(source: string): string[] {
  const names = [...stripComments(source).matchAll(/import\(\s*['"]\.\/([A-Za-z0-9_]+)['"]\s*\)/g)].map(
    (match) => match[1],
  );
  // `typeof import('./X')` next to `import('./X')` is still one chunk.
  return [...new Set(names)];
}

/** The `globIgnores` patterns of the service worker configuration. */
function precacheIgnores(viteConfig: string): string[] {
  const list = stripComments(viteConfig).match(/globIgnores:\s*\[([^\]]*)\]/)?.[1] ?? '';
  return [...list.matchAll(/['"]([^'"]+)['"]/g)].map((match) => match[1]);
}

describe('plugin chunks and the service worker precache', () => {
  const viteConfig = readFileSync(path.join(FRONTEND, 'vite.config.ts'), 'utf8');
  const ignores = precacheIgnores(viteConfig);
  const routes = readFileSync(path.join(SRC, 'plugins/routes.tsx'), 'utf8');
  const hook = readFileSync(path.join(SRC, 'plugins/usePluginUi.ts'), 'utf8');

  it('finds the two lazily loaded plugin modules', () => {
    expect(lazyChunkNames(routes)).toEqual(['PluginPage']);
    expect(lazyChunkNames(hook)).toEqual(['PluginWiring']);
  });

  it('excludes the page loader chunk from the precache', () => {
    for (const name of lazyChunkNames(routes)) {
      const module = ['.tsx', '.ts'].map((extension) => path.join(SRC, 'plugins', name + extension));
      expect(module.some((file) => existsSync(file)), `src/plugins/${name}`).toBe(true);
      // Rollup names the chunk of a dynamic import after its module.
      expect(ignores).toContain(`**/assets/${name}-*.js`);
    }
  });

  it('keeps the wiring chunk in the precache', () => {
    // The main chunk is precached and names the wiring chunk by its hash. A
    // returning visitor is served that OLD main chunk by the service worker
    // after a rollout; without the wiring next to it in the precache the
    // import asks the server for a file name that no longer exists, and the
    // plugin routes and navigation entries are silently gone for the visit.
    for (const name of lazyChunkNames(hook)) {
      expect(ignores.filter((pattern) => pattern.includes(name))).toEqual([]);
    }
  });

  it('excludes nothing but the page loader chunk', () => {
    expect(ignores).toEqual(lazyChunkNames(routes).map((name) => `**/assets/${name}-*.js`));
  });

  it('notices a renamed module that the exclusion does not follow', () => {
    // Negative control: the same check on a source whose lazy module was renamed.
    const renamed = routes.split('./PluginPage').join('./PluginScreen');
    expect(lazyChunkNames(renamed)).toEqual(['PluginScreen']);
    expect(ignores).not.toContain('**/assets/PluginScreen-*.js');
  });

  it('ignores an import that is only mentioned in a comment', () => {
    expect(lazyChunkNames("// see import('./Elsewhere')\n/* import('./Other') */\nconst x = 1;")).toEqual([]);
  });
});

/** Every .ts/.tsx file below a directory. */
function sourceFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const file = path.join(dir, name);
    if (statSync(file).isDirectory()) return sourceFiles(file);
    return /\.tsx?$/.test(name) ? [file] : [];
  });
}

/** Specifiers of the static (non-type) imports of a source file. */
function staticImports(source: string): string[] {
  return [...stripComments(source).matchAll(/^\s*import\s+(?!type\b)[^;]*?from\s+['"]([^'"]+)['"]/gm)].map(
    (match) => match[1],
  );
}

describe('plugin code in the main bundle', () => {
  const pluginsDir = path.join(SRC, 'plugins');

  /** The plugin modules the rest of the shell may import statically. */
  const MAIN_BUNDLE_MODULES = ['plugins/usePluginUi', 'plugins/PluginPending'];

  it('is reached from the rest of the shell only through usePluginUi and PluginPending', () => {
    const offenders: string[] = [];
    let found = 0;
    for (const file of sourceFiles(SRC)) {
      if (file.startsWith(pluginsDir + path.sep)) continue;
      for (const specifier of staticImports(readFileSync(file, 'utf8'))) {
        if (!/(^|\/)plugins\//.test(specifier)) continue;
        found += 1;
        if (!MAIN_BUNDLE_MODULES.some((module) => specifier.endsWith(module))) {
          offenders.push(`${path.relative(SRC, file)} -> ${specifier}`);
        }
      }
    }
    expect(offenders).toEqual([]);
    // Negative control: the scan does find the imports it judges (App, Layout).
    expect(found).toBeGreaterThanOrEqual(2);
  });

  it('keeps the hook itself free of static imports of plugin code', () => {
    const hook = readFileSync(path.join(pluginsDir, 'usePluginUi.ts'), 'utf8');
    expect(staticImports(hook).filter((specifier) => specifier.startsWith('./'))).toEqual([]);
    // Negative control: it does have static imports, just not of plugin modules.
    expect(staticImports(hook)).toContain('@tanstack/react-query');
  });

  it('keeps the placeholder route down to the presentational notice', () => {
    // A deep link on /plugins/<id> must show a spinner or a retry notice even
    // when the wiring chunk did not load, so the placeholder is in the main
    // bundle -- and with it only the notice, which itself imports no plugin code.
    const pending = readFileSync(path.join(pluginsDir, 'PluginPending.tsx'), 'utf8');
    expect(staticImports(pending).filter((specifier) => specifier.startsWith('./'))).toEqual(['./Notice']);
    const notice = readFileSync(path.join(pluginsDir, 'Notice.tsx'), 'utf8');
    expect(staticImports(notice).filter((specifier) => specifier.startsWith('.'))).toEqual([]);
    // Negative control: the scan sees the placeholder's other imports.
    expect(staticImports(pending)).toContain('../components/ProtectedRoute');
  });
});
