/**
 * Stylesheet injection and the host API global (issue #1742).
 *
 * jsdom never fires a stylesheet's load event, so the tests dispatch it -- the
 * behaviour under test is what the shell does around that event.
 */
import { describe, it, expect, beforeEach } from 'vitest';

import {
  ensurePluginStylesheet,
  importPluginModule,
} from '../../../../src/frontend/src/plugins/pluginAssets';
import { hostApi, installHostApi } from '../../../../src/frontend/src/plugins/hostApi';
import { HOST_API_VERSION, pluginNamespace } from '../../../../src/frontend/src/plugins/types';
import i18n from '../../../../src/frontend/src/i18n';
import apiClient from '../../../../src/frontend/src/utils/axios';
import { queryClient } from '../../../../src/frontend/src/api/queryClient';

const HREF = '/api/plugins/sample/ui/plugin-abc123.css';

function pluginLinks(): HTMLLinkElement[] {
  return Array.from(document.head.querySelectorAll<HTMLLinkElement>('link[data-renfield-plugin-css]'));
}

/** Whether the promise has settled, without waiting for it. */
async function settled(promise: Promise<unknown>): Promise<boolean> {
  const pending = Symbol('pending');
  const winner = await Promise.race([promise.then(() => 'done', () => 'done'), Promise.resolve(pending)]);
  return winner !== pending;
}

describe('ensurePluginStylesheet', () => {
  beforeEach(() => {
    pluginLinks().forEach((link) => link.remove());
  });

  it('adds one stylesheet link for the plugin and resolves when it has loaded', async () => {
    const loaded = ensurePluginStylesheet('sample', HREF);

    const [link] = pluginLinks();
    expect(pluginLinks()).toHaveLength(1);
    expect(link.rel).toBe('stylesheet');
    expect(link.getAttribute('href')).toBe(HREF);
    expect(link.getAttribute('data-renfield-plugin-css')).toBe('sample');
    // Not resolved before the browser reports the stylesheet as applied.
    expect(await settled(loaded)).toBe(false);

    link.dispatchEvent(new Event('load'));
    await expect(loaded).resolves.toBeUndefined();
  });

  it('does not add the stylesheet a second time once it is loaded', async () => {
    const first = ensurePluginStylesheet('sample', HREF);
    pluginLinks()[0].dispatchEvent(new Event('load'));
    await first;

    await expect(ensurePluginStylesheet('sample', HREF)).resolves.toBeUndefined();
    expect(pluginLinks()).toHaveLength(1);
  });

  it('waits for a stylesheet that is still loading instead of adding another', async () => {
    const first = ensurePluginStylesheet('sample', HREF);
    const second = ensurePluginStylesheet('sample', HREF);

    expect(pluginLinks()).toHaveLength(1);
    expect(await settled(second)).toBe(false);

    pluginLinks()[0].dispatchEvent(new Event('load'));
    await expect(first).resolves.toBeUndefined();
    await expect(second).resolves.toBeUndefined();
  });

  it('rejects and removes the link when the stylesheet fails to load', async () => {
    const loaded = ensurePluginStylesheet('sample', HREF);
    pluginLinks()[0].dispatchEvent(new Event('error'));

    await expect(loaded).rejects.toThrow('Plugin stylesheet failed to load');
    // Removed, so that a retry starts with a fresh request.
    expect(pluginLinks()).toHaveLength(0);

    const retried = ensurePluginStylesheet('sample', HREF);
    expect(pluginLinks()).toHaveLength(1);
    pluginLinks()[0].dispatchEvent(new Event('load'));
    await expect(retried).resolves.toBeUndefined();
  });

  it('replaces the stylesheet of an older build of the same plugin', async () => {
    const first = ensurePluginStylesheet('sample', HREF);
    pluginLinks()[0].dispatchEvent(new Event('load'));
    await first;

    const newer = '/api/plugins/sample/ui/plugin-def456.css';
    const second = ensurePluginStylesheet('sample', newer);
    expect(pluginLinks().map((link) => link.getAttribute('href'))).toEqual([newer]);
    pluginLinks()[0].dispatchEvent(new Event('load'));
    await second;
  });

  it('keeps the stylesheets of different plugins apart', async () => {
    const sample = ensurePluginStylesheet('sample', HREF);
    const other = ensurePluginStylesheet('other', '/api/plugins/other/ui/plugin.css');

    expect(pluginLinks().map((link) => link.getAttribute('data-renfield-plugin-css'))).toEqual(['sample', 'other']);
    pluginLinks().forEach((link) => link.dispatchEvent(new Event('load')));
    await Promise.all([sample, other]);
  });
});

describe('importPluginModule', () => {
  it('imports a module by URL at runtime', async () => {
    const source = 'export default "loaded"; export const meta = { id: "sample", apiVersion: 1 };';
    const module = (await importPluginModule(`data:text/javascript,${encodeURIComponent(source)}`)) as {
      default: string;
      meta: { id: string };
    };
    expect(module.default).toBe('loaded');
    expect(module.meta.id).toBe('sample');
  });

  it('rejects when the module cannot be loaded', async () => {
    await expect(importPluginModule('data:text/javascript,this is not javascript(')).rejects.toThrow();
  });
});

describe('host API', () => {
  it('lends the shell\'s own instances, not copies', async () => {
    expect(hostApi.apiVersion).toBe(HOST_API_VERSION);
    expect(hostApi.i18n).toBe(i18n);
    expect(hostApi.apiClient).toBe(apiClient);
    expect(hostApi.queryClient).toBe(queryClient);
    expect(hostApi.React.useState).toBe((await import('react')).useState);
    expect(hostApi.jsxRuntime.jsx).toBe((await import('react/jsx-runtime')).jsx);
    expect(hostApi.router.useNavigate).toBe((await import('react-router')).useNavigate);
    expect(hostApi.reactQuery.useQuery).toBe((await import('@tanstack/react-query')).useQuery);
    expect(hostApi.reactI18next.useTranslation).toBe((await import('react-i18next')).useTranslation);
    expect(typeof hostApi.ReactDOM.createPortal).toBe('function');
    expect(typeof hostApi.useAuth).toBe('function');
  });

  it('is frozen: a plugin cannot swap a member for the next plugin', () => {
    expect(Object.isFrozen(hostApi)).toBe(true);
    expect(() => {
      'use strict';
      (hostApi as { apiClient: unknown }).apiClient = null;
    }).toThrow(TypeError);
    expect(hostApi.apiClient).toBe(apiClient);
  });

  it('is published under a global that can be neither replaced nor removed', () => {
    expect(installHostApi()).toBe(hostApi);
    expect(globalThis.__RENFIELD_PLUGIN_HOST__).toBe(hostApi);

    expect(() => {
      'use strict';
      globalThis.__RENFIELD_PLUGIN_HOST__ = undefined;
    }).toThrow(TypeError);
    expect(Reflect.deleteProperty(globalThis, '__RENFIELD_PLUGIN_HOST__')).toBe(false);
    expect(globalThis.__RENFIELD_PLUGIN_HOST__).toBe(hostApi);

    // Installing again is a no-op, not an error.
    expect(installHostApi()).toBe(hostApi);
  });

  it('names a plugin\'s translation namespace after its id', () => {
    expect(pluginNamespace('sample')).toBe('plugin-sample');
  });
});
