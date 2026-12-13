/**
 * The plugin UI manifest (issue #1742): validation of what the network sends.
 * The hook that decides whether the shell asks at all is in usePluginUi.test.tsx.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

import { parsePluginManifest } from '../../../../src/frontend/src/plugins/manifest';
import { buildEntry, buildRawEntry } from './fixtures';

describe('parsePluginManifest', () => {
  let warn: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  });

  afterEach(() => {
    warn.mockRestore();
  });

  it('accepts a valid entry unchanged', () => {
    expect(parsePluginManifest({ plugins: [buildRawEntry()] })).toEqual([buildEntry()]);
    expect(warn).not.toHaveBeenCalled();
  });

  it('fills the optional fields of a minimal entry', () => {
    const minimal = buildRawEntry({ nav: { label: { de: 'Beispiel' } } });
    delete minimal.css;
    delete minimal.permission;
    delete minimal.version;
    expect(parsePluginManifest({ plugins: [minimal] })).toEqual([
      buildEntry({
        css: null,
        permission: null,
        version: '',
        nav: { label: { de: 'Beispiel' }, icon: null, section: 'main' },
      }),
    ]);
  });

  it('keeps the admin section and falls back to main for anything else', () => {
    const admin = buildRawEntry({ nav: { label: { de: 'A' }, section: 'admin' } });
    const odd = buildRawEntry({ id: 'other', entry: '/api/plugins/other/ui/p.js', css: null, route: '/plugins/other', nav: { label: { de: 'B' }, section: 'footer' } });
    const [first, second] = parsePluginManifest({ plugins: [admin, odd] });
    expect(first.nav.section).toBe('admin');
    expect(second.nav.section).toBe('main');
  });

  // Each row is one way an entry can be wrong. The entry is about to become a
  // route and an import of code, so every one of them must be dropped.
  it.each<[string, Record<string, unknown>]>([
    ['an id with a path separator', { id: '../evil' }],
    ['an id in upper case', { id: 'Sample' }],
    ['a missing api_version', { api_version: undefined }],
    ['a non-integer api_version', { api_version: 1.5 }],
    ['an api_version given as text', { api_version: '1' }],
    ['a script on another origin', { entry: 'https://example.org/api/plugins/sample/ui/plugin.js' }],
    ['a protocol-relative script', { entry: '//example.org/api/plugins/sample/ui/plugin.js' }],
    ['a script outside the plugin UI root', { entry: '/assets/plugin.js' }],
    ['a script in another plugin\'s directory', { entry: '/api/plugins/other/ui/plugin.js' }],
    ['a script path that climbs out', { entry: '/api/plugins/sample/ui/../../../auth/me.js' }],
    ['a script URL with a query', { entry: '/api/plugins/sample/ui/plugin.js?x=1' }],
    ['an entry that is not a script', { entry: '/api/plugins/sample/ui/plugin.json' }],
    ['an entry that is not text', { entry: 42 }],
    ['a hidden file as script', { entry: '/api/plugins/sample/ui/.plugin.js' }],
    ['a stylesheet on another origin', { css: 'https://example.org/plugin.css' }],
    ['a stylesheet that is not a stylesheet', { css: '/api/plugins/sample/ui/plugin.js' }],
    ['a route outside the plugin namespace', { route: '/admin/users' }],
    ['a route of another plugin', { route: '/plugins/other' }],
    ['a missing nav', { nav: undefined }],
    ['a nav without a label', { nav: { label: {} } }],
    ['a nav label that is plain text', { nav: { label: 'Beispiel' } }],
    ['a nav whose labels are blank', { nav: { label: { de: '  ' } } }],
    ['a permission that is not text', { permission: 42 }],
    ['an empty permission', { permission: '' }],
  ])('drops an entry with %s', (_name, overrides) => {
    // Negative control for the whole table: the same entry without the
    // override is accepted, so each row fails for its override alone.
    expect(parsePluginManifest({ plugins: [buildRawEntry()] })).toHaveLength(1);

    expect(parsePluginManifest({ plugins: [buildRawEntry(overrides)] })).toEqual([]);
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it('drops an entry that is not an object but keeps its valid neighbour', () => {
    expect(parsePluginManifest({ plugins: ['sample', null, buildRawEntry()] })).toEqual([buildEntry()]);
    expect(warn).toHaveBeenCalledTimes(2);
  });

  it('keeps only the first of two entries with the same id', () => {
    const second = buildRawEntry({ version: '9.9.9' });
    const result = parsePluginManifest({ plugins: [buildRawEntry(), second] });
    expect(result).toHaveLength(1);
    expect(result[0].version).toBe('0.1.0');
  });

  it.each([null, undefined, 'plugins', 42, [], {}, { plugins: 'sample' }, { plugins: null }])(
    'treats the malformed response %j as "no plugins"',
    (response) => {
      expect(parsePluginManifest(response)).toEqual([]);
    },
  );
});
