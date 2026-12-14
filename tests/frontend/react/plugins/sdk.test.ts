/**
 * The plugin SDK (packages/plugin-sdk, issue #1742) against the shell it
 * builds for. Three kinds of checks:
 *
 *  - the SDK's copies of the contract (version, global, attribute, id rule,
 *    manifest shape, host API types) equal the shell's originals;
 *  - the parts of the preset do what they promise (shims, scoping, theme);
 *  - a real build of the sample plugin through the SDK yields what the shell
 *    accepts, and the SDK refuses what the shell would break on.
 *
 * Builds and type checks run in child processes: they are what a plugin
 * author runs, and Vite does not belong into a jsdom test worker.
 */
import { describe, it, expect, vi, beforeAll, afterAll } from 'vitest';
import { execFileSync, spawnSync } from 'node:child_process';
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import postcss from 'postcss';

import {
  HOST_API_GLOBAL as SDK_HOST_API_GLOBAL,
  HOST_API_MODULE,
  HOST_API_VERSION as SDK_HOST_API_VERSION,
  HOST_MODULES,
  PLUGIN_ID_PATTERN,
  PLUGIN_META_MODULE,
  PLUGIN_ROOT_ATTRIBUTE as SDK_PLUGIN_ROOT_ATTRIBUTE,
  TOKEN_LAYER,
  createManifest,
  hostShims,
  readHostExports,
  scopeCss,
  themeSource,
} from '../../../../packages/plugin-sdk/index.mjs';
import type { PluginDescription } from '../../../../packages/plugin-sdk/index.mjs';
import {
  HOST_API_GLOBAL,
  HOST_API_VERSION,
  PLUGIN_ROOT_ATTRIBUTE,
} from '../../../../src/frontend/src/plugins/types';
import { parsePluginManifest } from '../../../../src/frontend/src/plugins/manifest';
import hostExports from '../../../../src/frontend/src/plugins/sdk/host-exports.json';

const REPO = path.resolve(__dirname, '../../../..');
const FRONTEND = path.join(REPO, 'src/frontend');
const SDK = path.join(REPO, 'packages/plugin-sdk');
const SAMPLE = path.join(REPO, 'tests/frontend/plugin-sample');
const TSC = path.join(FRONTEND, 'node_modules/typescript/bin/tsc');

const DESCRIPTION: PluginDescription = {
  id: 'sample',
  version: '0.1.0',
  nav: { label: { de: 'Beispiel-Erweiterung', en: 'Sample extension' }, icon: 'puzzle', section: 'main' },
  permission: 'sample.view',
};

describe('SDK constants', () => {
  it('equal the shell\'s', () => {
    expect(SDK_HOST_API_VERSION).toBe(HOST_API_VERSION);
    expect(SDK_HOST_API_GLOBAL).toBe(HOST_API_GLOBAL);
    expect(SDK_PLUGIN_ROOT_ATTRIBUTE).toBe(PLUGIN_ROOT_ATTRIBUTE);
  });

  it('name the token layer the shell declares first', () => {
    const indexCss = readFileSync(path.join(FRONTEND, 'src/index.css'), 'utf8');
    const firstLayer = indexCss.replace(/\/\*[\s\S]*?\*\//g, '').match(/@layer\s+([a-z-]+)\s*;/)?.[1];
    expect(firstLayer).toBe(TOKEN_LAYER);
  });

  it('read the shell\'s list of lent members', async () => {
    expect(await readHostExports()).toEqual(hostExports);
  });

  // The shell has no exported pattern; its judgement is asked through the manifest.
  it.each(['sample', 'rental', 'a', 'a-b-2', 'x'.repeat(40), 'Sample', '2fast', '-a', 'a_b', '../x', '', 'x'.repeat(41)])(
    'judge the plugin id %j like the shell does',
    (id) => {
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      const entry = {
        id,
        version: '1',
        api_version: HOST_API_VERSION,
        entry: `/api/plugins/${id}/ui/plugin.js`,
        css: null,
        route: `/plugins/${id}`,
        nav: { label: { de: 'A' }, icon: null, section: 'main' },
        permission: null,
      };
      const shellAccepts = parsePluginManifest({ plugins: [entry] }).length === 1;
      expect(PLUGIN_ID_PATTERN.test(id)).toBe(shellAccepts);
      warn.mockRestore();
    },
  );
});

describe('createManifest', () => {
  const files = { entryFile: 'plugin-0123456789.js', cssFile: 'plugin-abcdef0123.css' };

  it('writes an entry the shell accepts unchanged', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const manifest = createManifest({ ...DESCRIPTION, ...files });

    expect(manifest).toEqual({
      id: 'sample',
      version: '0.1.0',
      api_version: HOST_API_VERSION,
      entry: '/api/plugins/sample/ui/plugin-0123456789.js',
      css: '/api/plugins/sample/ui/plugin-abcdef0123.css',
      route: '/plugins/sample',
      nav: { label: { de: 'Beispiel-Erweiterung', en: 'Sample extension' }, icon: 'puzzle', section: 'main' },
      permission: 'sample.view',
    });
    // The shell's validation drops nothing and changes nothing.
    expect(parsePluginManifest({ plugins: [manifest] })).toEqual([manifest]);
    expect(warn).not.toHaveBeenCalled();
    warn.mockRestore();
  });

  it('fills the optional fields the way the shell reads them', () => {
    const manifest = createManifest({ id: 'bare', nav: { label: { en: 'Bare' } }, entryFile: 'plugin-0123456789.js' });
    expect(manifest).toMatchObject({ version: '', css: null, permission: null, nav: { icon: null, section: 'main' } });
    expect(parsePluginManifest({ plugins: [manifest] })).toEqual([manifest]);
  });

  it('survives a round trip through JSON, as the backend reads it from disk', () => {
    const manifest = createManifest({ ...DESCRIPTION, ...files });
    expect(parsePluginManifest({ plugins: [JSON.parse(JSON.stringify(manifest))] })).toEqual([manifest]);
  });

  // Everything the shell (or the backend) would refuse fails the build instead.
  it.each<[string, Record<string, unknown>]>([
    ['an id in upper case', { id: 'Sample' }],
    ['an id with a path separator', { id: '../evil' }],
    ['a version that is not text', { version: 2 }],
    ['no navigation entry', { nav: undefined }],
    ['a navigation entry without a label', { nav: { label: {} } }],
    ['an empty label', { nav: { label: { de: '   ' } } }],
    ['a label that is not text', { nav: { label: { de: 5 } } }],
    ['labels that are not a map', { nav: { label: 'Sample' } }],
    ['an unknown section', { nav: { label: { de: 'A' }, section: 'footer' } }],
    ['an icon that is markup', { nav: { label: { de: 'A' }, icon: { svg: '<svg/>' } } }],
    ['an empty permission', { permission: '' }],
    ['a permission that is not text', { permission: 7 }],
    ['an entry in a sub directory', { entryFile: 'js/plugin.js' }],
    ['an entry that climbs out', { entryFile: '../plugin.js' }],
    ['a hidden entry file', { entryFile: '.plugin.js' }],
    ['an entry that is no script', { entryFile: 'plugin.css' }],
    ['a stylesheet that is no stylesheet', { cssFile: 'plugin.js' }],
    ['a missing entry', { entryFile: undefined }],
  ])('refuses %s', (_what, overrides) => {
    const options = { ...DESCRIPTION, ...files, ...overrides } as Parameters<typeof createManifest>[0];
    expect(() => createManifest(options)).toThrow(/^Plugin manifest: /);
  });
});

describe('hostShims', () => {
  const plugin = hostShims({ hostExports, pluginId: 'sample' });
  const context = {
    error(message: string): never {
      throw new Error(message);
    },
  };
  const resolve = (source: string) => plugin.resolveId?.call(context, source) ?? null;
  const load = (source: string) => plugin.load?.(resolve(source) ?? '') ?? '';

  it.each(Object.keys(HOST_MODULES))('redirects %s to the host API and exports exactly the lent members', (source) => {
    const code = load(source);
    expect(code).toContain(`globalThis.${HOST_API_GLOBAL}`);
    expect(code).toContain(`const lib = host.${HOST_MODULES[source]};`);
    const exported = [...code.matchAll(/^export const (\w+) = lib\.\1;$/gm)].map((match) => match[1]);
    expect(exported.sort()).toEqual([...hostExports[source as keyof typeof hostExports]].sort());
  });

  it('covers every library the shell lends', () => {
    expect(Object.keys(HOST_MODULES).sort()).toEqual(Object.keys(hostExports).sort());
  });

  it('exposes the host API itself', () => {
    const code = load(HOST_API_MODULE);
    for (const member of ['apiVersion', 'apiClient', 'queryClient', 'useAuth', 'i18n', 'usePortalTarget']) {
      expect(code).toContain(`export const ${member} = host.${member};`);
    }
  });

  it('generates the plugin\'s identity from the build\'s own values', () => {
    const code = load(PLUGIN_META_MODULE);
    expect(code).toContain('export const pluginId = "sample";');
    expect(code).toContain('export const namespace = "plugin-sample";');
    expect(code).toContain('export const apiRoot = "/api/plugins/sample";');
    expect(code).toContain(`apiVersion: ${HOST_API_VERSION}`);
  });

  it.each(['react-dom/client', 'react/jsx-dev-runtime', 'react-router/dom'])(
    'refuses %s: it would bundle a second copy',
    (source) => {
      expect(() => resolve(source)).toThrow(/not provided by the Renfield host API/);
    },
  );

  it('leaves every other import alone', () => {
    // Negative control for the refusal: only entry points of lent libraries are judged.
    expect(resolve('lucide-react')).toBeNull();
    expect(resolve('./SamplePage')).toBeNull();
    expect(resolve('reactive-lib')).toBeNull();
  });

  it('refuses a list of lent members that misses a library', () => {
    const { react: _react, ...incomplete } = hostExports;
    expect(() => hostShims({ hostExports: incomplete as Record<string, string[]>, pluginId: 'sample' })).toThrow(
      /lists no members for "react"/,
    );
  });

  it('refuses a member name that is not an identifier', () => {
    const broken = hostShims({ hostExports: { ...hostExports, react: ['useState', 'x; alert(1)'] }, pluginId: 'sample' });
    expect(() => broken.load?.(broken.resolveId?.call(context, 'react') ?? '')).toThrow(/Invalid host export names/);
  });
});

describe('scopeCss', () => {
  async function scoped(css: string): Promise<string> {
    const plugin = scopeCss({ pluginId: 'sample' }) as unknown as postcss.AcceptedPlugin;
    return (await postcss([plugin]).process(css, { from: undefined })).css;
  }
  const SCOPE = ':where([data-renfield-plugin="sample"])';

  it('prefixes every rule with the plugin\'s root element, without adding specificity', async () => {
    const css = await scoped('@layer utilities{.bg-white{background:#fff}.a,.b:hover{color:red}}');
    expect(css).toContain(`${SCOPE} .bg-white{`);
    expect(css).toContain(`${SCOPE} .a,${SCOPE} .b:hover{`);
  });

  it('moves the token values into the fallback layer and leaves them on :root', async () => {
    const css = await scoped('@layer theme{:root,:host{--color-accent-600:#00ba98}}@layer utilities{.x{color:red}}');
    expect(css).toContain(`@layer ${TOKEN_LAYER}{:root,:host{--color-accent-600:#00ba98}}`);
    expect(css).not.toContain('@layer theme{');
    // Negative control: only the theme layer is renamed.
    expect(css).toContain('@layer utilities{');
  });

  it('keeps the layer order statement, keyframe bodies and nested rules as they are', async () => {
    const css = await scoped(
      '@layer theme, base, components, utilities;@keyframes spin{to{transform:rotate(360deg)}}.a{&:hover{color:red}}',
    );
    expect(css).toContain('@layer theme, base, components, utilities;');
    expect(css).toContain('@keyframes sample-spin{to{transform:rotate(360deg)}}');
    expect(css).toContain(`${SCOPE} .a{&:hover{color:red}}`);
  });

  // `:root` and `:host` name the document: outside the token block they are scoped too.
  it.each([
    [':root .card{display:none}', `:root ${SCOPE} .card{display:none}`],
    [':root{font-size:30px}', `:root ${SCOPE}{font-size:30px}`],
    ['@layer base{:root{font-size:30px}}', `@layer base{:root ${SCOPE}{font-size:30px}}`],
    [':host .card{display:none}', `:host ${SCOPE} .card{display:none}`],
    [':root.dark .x{color:red}', `:root.dark ${SCOPE} .x{color:red}`],
    [':root[data-theme="a b"] > .x{color:red}', `:root[data-theme="a b"] ${SCOPE} > .x{color:red}`],
    [':host(.a)>.b{color:red}', `:host(.a) ${SCOPE} >.b{color:red}`],
    ['@media (min-width:1px){:root .x{color:red}}', `@media (min-width:1px){:root ${SCOPE} .x{color:red}}`],
    ['@layer theme{.x{color:red}}', `@layer ${TOKEN_LAYER}{${SCOPE} .x{color:red}}`],
    ['@layer theme{:root .x{color:red}}', `@layer ${TOKEN_LAYER}{:root ${SCOPE} .x{color:red}}`],
    [':rootish{color:red}', `${SCOPE} :rootish{color:red}`],
  ])('scopes %s', async (input, expected) => {
    expect(await scoped(input)).toBe(expected);
  });

  it('exempts only the token block in the token layer, unchanged', async () => {
    const tokens = ':root,:host{--color-accent-600:#00ba98;--animate-spin:spin 1s linear infinite}';
    const css = await scoped(`@layer theme{${tokens}}`);
    expect(css).toBe(`@layer ${TOKEN_LAYER}{${tokens}}`);
  });

  it('renames the keyframes it declares into the plugin\'s namespace, references included', async () => {
    const css = await scoped(
      '@layer theme{:root,:host{--animate-pulse-slow:pulse-slow 3s infinite}}' +
        '@keyframes pulse-slow{50%{opacity:.5}}' +
        '@media (prefers-reduced-motion:no-preference){@-webkit-keyframes fadeSlideIn{to{opacity:1}}}' +
        '.a{animation:pulse-slow 2s ease-in-out infinite,fadeSlideIn .2s}' +
        '.b{animation-name:pulse-slow;-webkit-animation:fadeSlideIn 1s}',
    );
    expect(css).toContain('@keyframes sample-pulse-slow{');
    expect(css).toContain('@-webkit-keyframes sample-fadeSlideIn{');
    expect(css).not.toMatch(/keyframes (pulse-slow|fadeSlideIn)\b/);
    expect(css).toContain('--animate-pulse-slow:sample-pulse-slow 3s infinite');
    expect(css).toContain('animation:sample-pulse-slow 2s ease-in-out infinite,sample-fadeSlideIn .2s');
    expect(css).toContain('animation-name:sample-pulse-slow;');
    expect(css).toContain('-webkit-animation:sample-fadeSlideIn 1s');
  });

  it('leaves names alone that it does not declare, and names already in its namespace', async () => {
    const css = await scoped(
      '@keyframes sample-wiggle{to{rotate:3deg}}' +
        '.a{animation:typingBounce 1s, sample-wiggle 2s}' +
        // Not an animation reference, although the word matches a renamed keyframe.
        '@keyframes ping{to{opacity:0}}.b{transition-property:ping;--other:ping}',
    );
    expect(css).toContain('@keyframes sample-wiggle{');
    expect(css).toContain('animation:typingBounce 1s, sample-wiggle 2s');
    expect(css).toContain('@keyframes sample-ping{');
    expect(css).toContain('transition-property:ping;--other:ping');
  });

  it('keeps a token block in the fallback layer, also inside a condition', async () => {
    const css = await scoped(
      '@layer theme{:root,:host{--color-x:white}' +
        '@media (prefers-color-scheme:dark){:root,:host{--color-x:black}}}',
    );
    expect(css).toContain('@layer renfield-plugin-tokens{:root,:host{--color-x:white}');
    expect(css).toContain('@media (prefers-color-scheme:dark){:root,:host{--color-x:black}}');
    expect(css).not.toContain(SCOPE);
  });

  it('scopes a rule on the document that only poses as a token block', async () => {
    const css = await scoped('@layer theme{:root{display:none}:root{--a:1;font-size:30px}}');
    expect(css).toContain(`:root ${SCOPE}{display:none}`);
    expect(css).toContain(`:root ${SCOPE}{--a:1;font-size:30px}`);
  });

  it('refuses a pseudo-element of the document, which nothing could limit to the page', async () => {
    await expect(scoped(':root::view-transition-old(root),.x{opacity:0}')).rejects.toThrow(/pseudo-element/);
    // A pseudo-element further down is the plugin's own business.
    expect(await scoped(':root .x::before{content:""}')).toContain(`:root ${SCOPE} .x::before{`);
  });

  it('takes the quotes off a keyframe name written as a string', async () => {
    const css = await scoped('@keyframes "glow"{to{opacity:0}}.a{animation:glow 1s}');
    expect(css).toContain('@keyframes sample-glow{');
    expect(css).toContain('animation:sample-glow 1s');
  });

  it.each([
    ['an animation keyword', '@keyframes infinite{to{opacity:0}}.a{animation:infinite 1s infinite}'],
    ['a timing keyword', '@keyframes ease{to{opacity:0}}.a{animation:ease 1s}'],
    ['a name that is no plain identifier', '@keyframes "two words"{to{opacity:0}}'],
    ['a name that collides once prefixed', '@keyframes x{to{opacity:0}}@keyframes sample-x{to{opacity:1}}'],
  ])('refuses %s as a keyframe name instead of guessing', async (_what, source) => {
    await expect(scoped(source)).rejects.toThrow(/@keyframes/);
  });
});

describe('themeSource', () => {
  it('turns every import of the theme entry into an existing absolute file', async () => {
    const requested: string[] = [];
    const css = await themeSource((specifier) => {
      requested.push(specifier);
      return path.join(FRONTEND, 'node_modules', specifier);
    });

    const imports = [...css.matchAll(/@import\s+'([^']+)'/g)].map((match) => match[1]);
    expect(imports).toHaveLength(3);
    for (const file of imports) {
      expect(path.isAbsolute(file), file).toBe(true);
      expect(existsSync(file), file).toBe(true);
    }
    // Tailwind comes from the plugin's toolchain, the tokens from the shell.
    expect(requested).toEqual(['tailwindcss/theme.css', 'tailwindcss/utilities.css']);
    expect(imports[2]).toBe(path.join(FRONTEND, 'src/theme/tokens.css'));
    // No preflight: the shell's reset is already in the document.
    expect(css).not.toContain('preflight');
    expect(css).toContain('@layer theme, base, components, utilities;');
  });
});

describe('host API types', () => {
  function typeCheck(project: string) {
    const result = spawnSync(process.execPath, [TSC, '--noEmit', '-p', project], { cwd: REPO, encoding: 'utf8' });
    return { status: result.status, output: `${result.stdout}${result.stderr}` };
  }

  it('declare what the shell really publishes (tests/frontend/plugin-sample/typecheck)', () => {
    const { status, output } = typeCheck(path.join(SAMPLE, 'typecheck'));
    expect(output).toBe('');
    expect(status).toBe(0);
  }, 120_000);

  it('are enough to type-check a plugin without the shell\'s sources', () => {
    const { status, output } = typeCheck(SAMPLE);
    expect(output).toBe('');
    expect(status).toBe(0);
  }, 120_000);
});

describe('building with the SDK', () => {
  let work: string;

  beforeAll(() => {
    work = mkdtempSync(path.join(tmpdir(), 'renfield-plugin-sdk-'));
  });

  afterAll(() => {
    rmSync(work, { recursive: true, force: true });
  });

  /** A minimal plugin project outside the Renfield tree, built through the SDK's CLI. */
  function buildProject(name: string, files: Record<string, string>) {
    const root = path.join(work, name);
    for (const [file, content] of Object.entries(files)) {
      mkdirSync(path.dirname(path.join(root, file)), { recursive: true });
      writeFileSync(path.join(root, file), content);
    }
    writeFileSync(path.join(root, 'plugin-ui.json'), JSON.stringify({ ...DESCRIPTION, id: name, permission: `${name}.view` }));
    const result = spawnSync(
      process.execPath,
      [path.join(SDK, 'cli.mjs'), '--root', root, '--out', 'ui', '--toolchain', FRONTEND],
      { cwd: work, encoding: 'utf8' },
    );
    return { status: result.status, output: `${result.stdout}${result.stderr}`, out: path.join(root, 'ui') };
  }

  const ENTRY = `
    import { useState } from 'react';
    import './style.css';
    export { meta } from '@renfield/plugin-meta';
    export default function Page() {
      const [n] = useState(0);
      return <p className="card text-accent-900 dark:text-accent-50">{n}</p>;
    }
  `;
  const STYLE = "@import '@renfield/plugin-sdk/theme.css';\n@source './';\n";

  it('builds the sample plugin into a module, a stylesheet and a manifest the shell accepts', () => {
    const out = path.join(work, 'sample');
    execFileSync(process.execPath, [path.join(SAMPLE, 'build.mjs'), '--out', out], { cwd: REPO, stdio: 'pipe' });

    const manifest = JSON.parse(readFileSync(path.join(out, 'manifest.json'), 'utf8'));
    expect(parsePluginManifest({ plugins: [manifest] })).toEqual([manifest]);
    expect(manifest.api_version).toBe(HOST_API_VERSION);
    expect(manifest.permission).toBe('sample.view');

    // Exactly the three files, the two assets under content-hashed names.
    const entryFile = path.basename(manifest.entry);
    const cssFile = path.basename(manifest.css);
    expect(readdirSync(out).sort()).toEqual([entryFile, cssFile, 'manifest.json'].sort());
    expect(entryFile).toMatch(/^plugin-[0-9a-f]{10}\.js$/);
    expect(cssFile).toMatch(/^plugin-[0-9a-f]{10}\.css$/);

    const js = readFileSync(path.join(out, entryFile), 'utf8');
    // The lent libraries are read from the host, not bundled: a bundled React
    // alone is several times this size.
    expect(js).toContain(`globalThis.${HOST_API_GLOBAL}`);
    expect(js.length).toBeLessThan(40_000);
    expect(js).not.toContain('react.production');
    // The module's own word about its version is the manifest's.
    expect(js).toMatch(new RegExp(`apiVersion:\\s*${HOST_API_VERSION}\\b`));

    const css = readFileSync(path.join(out, cssFile), 'utf8');
    // (The minifier drops the quotes around the attribute value.)
    expect(css).toMatch(/:where\(\[data-renfield-plugin="?sample"?\]\) \.bg-accent-50\{/);
    expect(css).toContain(`@layer ${TOKEN_LAYER}`);
    // Component classes come from the shell; the plugin's stylesheet defines none.
    expect(css).not.toMatch(/\.card\b/);
    expect(css).not.toMatch(/\.btn-primary\b/);
  }, 120_000);

  it('builds a plugin project that lives outside the Renfield tree', () => {
    const { status, output, out } = buildProject('outside', { 'src/index.tsx': ENTRY, 'src/style.css': STYLE });
    expect(output).toContain('Built plugin "outside"');
    expect(status).toBe(0);
    const manifest = JSON.parse(readFileSync(path.join(out, 'manifest.json'), 'utf8'));
    expect(parsePluginManifest({ plugins: [manifest] })).toEqual([manifest]);
    const css = readFileSync(path.join(out, path.basename(manifest.css)), 'utf8');
    expect(css).toMatch(/:where\(\[data-renfield-plugin="?outside"?\]\) \.text-accent-900\{/);
    // Negative control: the other project's scope is not in this stylesheet.
    expect(css).not.toMatch(/data-renfield-plugin="?sample/);
  }, 120_000);

  it('type-checks a plugin project outside the Renfield tree with the SDK\'s tsconfig and types', () => {
    const root = path.join(work, 'typed');
    mkdirSync(path.join(root, 'src'), { recursive: true });
    // The project's own node_modules (here: the packages installed for the shell).
    symlinkSync(path.join(FRONTEND, 'node_modules'), path.join(root, 'node_modules'));
    writeFileSync(
      path.join(root, 'tsconfig.json'),
      JSON.stringify({ extends: path.join(SDK, 'tsconfig.plugin.json'), include: ['src', path.join(SDK, 'types')] }),
    );
    const page = (authMembers: string) => `
      import { useState } from 'react';
      import { Link } from 'react-router';
      import { useQuery } from '@tanstack/react-query';
      import { useTranslation } from 'react-i18next';
      import { apiClient, useAuth, usePortalTarget } from '@renfield/plugin-host';
      import { apiRoot, namespace } from '@renfield/plugin-meta';
      import './style.css';
      export { meta } from '@renfield/plugin-meta';
      export default function Page() {
        const { t } = useTranslation(namespace);
        const { ${authMembers} } = useAuth();
        const target: HTMLElement = usePortalTarget();
        const [n] = useState(0);
        const ping = useQuery({
          queryKey: ['ping'],
          queryFn: async () => (await apiClient.get<{ ok: boolean }>(apiRoot + '/ping')).data,
        });
        return <Link to="..">{t('title')} {user?.username} {n} {String(ping.data?.ok)} {target.tagName}</Link>;
      }
    `;
    const check = () => {
      const result = spawnSync(process.execPath, [TSC, '--noEmit', '-p', root], { cwd: work, encoding: 'utf8' });
      return { status: result.status, output: `${result.stdout}${result.stderr}` };
    };

    writeFileSync(path.join(root, 'src/index.tsx'), page('user'));
    expect(check()).toEqual({ status: 0, output: '' });

    // Negative control: the types are really applied -- a member of the
    // shell's auth hook that the contract does not promise is an error.
    writeFileSync(path.join(root, 'src/index.tsx'), page('user, logout'));
    const refused = check();
    expect(refused.status).not.toBe(0);
    expect(refused.output).toContain("Property 'logout' does not exist on type 'HostAuth'");
  }, 120_000);

  it('replaces the files of an earlier build and leaves other files alone', () => {
    const first = buildProject('rebuild', { 'src/index.tsx': ENTRY, 'src/style.css': STYLE });
    expect(first.status).toBe(0);
    writeFileSync(path.join(first.out, 'README.txt'), 'kept');
    const before = readdirSync(first.out);

    const second = buildProject('rebuild', { 'src/index.tsx': ENTRY.replace('useState(0)', 'useState(1)') });
    expect(second.status).toBe(0);
    const after = readdirSync(second.out);
    expect(after).toContain('README.txt');
    // One script, one stylesheet, one manifest: the old hashed script is gone.
    expect(after.filter((name) => name.endsWith('.js'))).toHaveLength(1);
    expect(after.filter((name) => name.endsWith('.js'))).not.toEqual(before.filter((name) => name.endsWith('.js')));
    expect(after).toHaveLength(4);
  }, 120_000);

  it('builds a plugin that splits its code with import() into ONE module', () => {
    const { status, output, out } = buildProject('lazy', {
      'src/index.tsx': `
        import { Suspense, lazy } from 'react';
        export { meta } from '@renfield/plugin-meta';
        const Heavy = lazy(() => import('./Heavy'));
        export default function Page() {
          return <Suspense fallback={null}><Heavy /></Suspense>;
        }
      `,
      'src/Heavy.tsx': "export default function Heavy() { return <p>LAZY_MARKER_7f3a</p>; }\n",
    });
    expect(output).toContain('Built plugin "lazy"');
    expect(status).toBe(0);
    const manifest = JSON.parse(readFileSync(path.join(out, 'manifest.json'), 'utf8'));
    // One script, the entry, holding the lazily imported module too.
    expect(readdirSync(out).filter((name) => /\.m?js$/.test(name))).toEqual([path.basename(manifest.entry)]);
    expect(readdirSync(out).sort()).toEqual([path.basename(manifest.entry), 'manifest.json'].sort());
    const js = readFileSync(path.join(out, path.basename(manifest.entry)), 'utf8');
    expect(js).toContain('LAZY_MARKER_7f3a');
    // Not a relative import of a chunk the manifest does not name.
    expect(js).not.toMatch(/import\(\s*["']\.\//);
  }, 120_000);

  it('fails the build, and leaves none of it behind, when a second script is emitted anyway', () => {
    const { status, output, out } = buildProject('worker', {
      'src/index.tsx': `${ENTRY}\nexport const start = () => new Worker(new URL('./work.ts', import.meta.url), { type: 'module' });`,
      'src/work.ts': "self.postMessage('ready');\n",
      'src/style.css': STYLE,
    });
    expect(status).not.toBe(0);
    expect(output).toMatch(/The build emitted 2 scripts \(plugin\.js, assets\/work-[\w-]+\.js\); a plugin page must be ONE module/);
    // Nothing to commit by mistake: no manifest, no script, no stylesheet, no assets directory.
    expect(readdirSync(out)).toEqual([]);
  }, 120_000);

  it('renames the plugin\'s keyframes so that the shell\'s animations of the same name survive', () => {
    const { status, output, out } = buildProject('motion', {
      'src/index.tsx': `${ENTRY}\nexport const spin = <span className="animate-spin" />;`,
      'src/style.css': `${STYLE}@keyframes pulse-slow { 50% { opacity: .5; } }\n.pulse { animation: pulse-slow 3s infinite; }\n`,
    });
    expect(output).toContain('Built plugin "motion"');
    expect(status).toBe(0);
    const manifest = JSON.parse(readFileSync(path.join(out, 'manifest.json'), 'utf8'));
    const css = readFileSync(path.join(out, path.basename(manifest.css)), 'utf8');
    // pulse-slow is one of the shell's own animations (index.css).
    const declared = [...css.matchAll(/@keyframes\s+([\w-]+)/g)].map((match) => match[1]).sort();
    expect(declared).toEqual(['motion-pulse-slow', 'motion-spin']);
    expect(css).toMatch(/animation:\s*motion-pulse-slow 3s infinite/);
    expect(css).toMatch(/--animate-spin:\s*motion-spin 1s linear infinite/);
  }, 120_000);

  it('builds a plugin without a stylesheet and says so in the manifest', () => {
    const { status, out } = buildProject('plain', {
      'src/index.tsx': "export { meta } from '@renfield/plugin-meta';\nexport default function Page() { return <p>plain</p>; }\n",
    });
    expect(status).toBe(0);
    const manifest = JSON.parse(readFileSync(path.join(out, 'manifest.json'), 'utf8'));
    expect(manifest.css).toBeNull();
    expect(parsePluginManifest({ plugins: [manifest] })).toEqual([manifest]);
  }, 120_000);

  it('fails the build for an import that would bundle a second React', () => {
    const { status, output, out } = buildProject('second-react', {
      'src/index.tsx': `import { createRoot } from 'react-dom/client';\n${ENTRY}\nexport const root = createRoot;`,
      'src/style.css': STYLE,
    });
    expect(status).not.toBe(0);
    expect(output).toContain('"react-dom/client" is not provided by the Renfield host API');
    expect(existsSync(path.join(out, 'manifest.json'))).toBe(false);
  }, 120_000);

  it('fails the build for a member the shell does not lend', () => {
    const { status, output } = buildProject('not-lent', {
      'src/index.tsx': `import { unstable_batchedUpdates } from 'react-dom';\n${ENTRY}\nexport const x = unstable_batchedUpdates;`,
      'src/style.css': STYLE,
    });
    expect(status).not.toBe(0);
    expect(output).toContain('unstable_batchedUpdates');
  }, 120_000);

  it('fails the build for a stylesheet that does not start from the theme entry', () => {
    const { status, output, out } = buildProject('no-theme', {
      'src/index.tsx': ENTRY,
      'src/style.css': '.mine { color: red; }\n',
    });
    expect(status).not.toBe(0);
    expect(output).toContain("@import '@renfield/plugin-sdk/theme.css';");
    expect(existsSync(path.join(out, 'manifest.json'))).toBe(false);
  }, 120_000);

  it('fails before building anything for an invalid plugin description', () => {
    const root = path.join(work, 'invalid');
    mkdirSync(path.join(root, 'src'), { recursive: true });
    writeFileSync(path.join(root, 'src/index.tsx'), ENTRY);
    writeFileSync(path.join(root, 'plugin-ui.json'), JSON.stringify({ ...DESCRIPTION, id: 'Invalid Id' }));
    const result = spawnSync(
      process.execPath,
      [path.join(SDK, 'cli.mjs'), '--root', root, '--out', 'ui', '--toolchain', FRONTEND],
      { cwd: work, encoding: 'utf8' },
    );
    expect(result.status).not.toBe(0);
    expect(result.stderr).toContain('Plugin manifest: invalid id');
    expect(existsSync(path.join(root, 'ui'))).toBe(false);
  }, 120_000);
});
