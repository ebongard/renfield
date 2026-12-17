/**
 * PluginPage (issue #1742): the generic page that loads a plugin's module at
 * runtime. The two browser primitives -- `import()` of a URL and a
 * stylesheet's load event -- do not exist in jsdom, so `pluginAssets` is
 * replaced; everything else (host API, loader, i18n, the page) is real.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, screen, waitFor } from '@testing-library/react';
import { useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { renderWithRouter, userEvent } from '../test-utils';
import PluginPage from '../../../../src/frontend/src/plugins/PluginPage';
import { hostApi } from '../../../../src/frontend/src/plugins/hostApi';
import { resetPluginLoadAttempts } from '../../../../src/frontend/src/plugins/loader';
import { HOST_API_VERSION } from '../../../../src/frontend/src/plugins/types';
import {
  ensurePluginStylesheet,
  importPluginModule,
} from '../../../../src/frontend/src/plugins/pluginAssets';
import i18n from '../../../../src/frontend/src/i18n';
import { buildEntry } from './fixtures';

vi.mock('../../../../src/frontend/src/plugins/pluginAssets', () => ({
  importPluginModule: vi.fn(),
  ensurePluginStylesheet: vi.fn(),
}));

const mockedImport = vi.mocked(importPluginModule);
const mockedStylesheet = vi.mocked(ensurePluginStylesheet);

/** A plugin component that uses a hook and the plugin's own translations. */
function SamplePlugin() {
  const { t } = useTranslation('plugin-sample');
  const [count, setCount] = useState(0);
  return (
    <div>
      <h1>{t('title')}</h1>
      <button type="button" onClick={() => setCount((n) => n + 1)}>
        {t('counter', { count })}
      </button>
    </div>
  );
}

function sampleModule(overrides: Record<string, unknown> = {}) {
  return {
    default: SamplePlugin,
    meta: { id: 'sample', apiVersion: HOST_API_VERSION },
    resources: {
      de: { title: 'Beispiel-Erweiterung', counter: 'Zähler: {{count}}' },
      en: { title: 'Sample extension', counter: 'Counter: {{count}}' },
    },
    ...overrides,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe('PluginPage', () => {
  beforeEach(() => {
    mockedImport.mockReset();
    mockedStylesheet.mockReset();
    mockedStylesheet.mockResolvedValue(undefined);
    // Which module URL a load asks for is remembered per document (loader.ts).
    resetPluginLoadAttempts();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    i18n.removeResourceBundle('de', 'plugin-sample');
    i18n.removeResourceBundle('en', 'plugin-sample');
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('shows a spinner while the module is on its way, then the plugin', async () => {
    const pending = deferred<unknown>();
    mockedImport.mockReturnValue(pending.promise);
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    expect(screen.getByRole('status', { name: 'Seite wird geladen' })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Beispiel-Erweiterung' })).not.toBeInTheDocument();

    await act(async () => {
      pending.resolve(sampleModule());
    });

    expect(await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' })).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('imports the entry URL of the manifest and adds its stylesheet', async () => {
    mockedImport.mockResolvedValue(sampleModule());
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' });
    expect(mockedImport).toHaveBeenCalledExactlyOnceWith('/api/plugins/sample/ui/plugin-abc123.js');
    expect(mockedStylesheet).toHaveBeenCalledExactlyOnceWith('sample', '/api/plugins/sample/ui/plugin-abc123.css');
  });

  it('adds no stylesheet for a plugin without one', async () => {
    mockedImport.mockResolvedValue(sampleModule());
    renderWithRouter(<PluginPage entry={buildEntry({ css: null })} />);

    await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' });
    expect(mockedStylesheet).not.toHaveBeenCalled();
  });

  it('publishes the host API before the module is imported', async () => {
    let seenAtImport: unknown = 'import never ran';
    mockedImport.mockImplementation(async () => {
      seenAtImport = globalThis.__RENFIELD_PLUGIN_HOST__;
      return sampleModule();
    });
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' });
    expect(seenAtImport).toBe(hostApi);
  });

  it('wraps the plugin in the element its stylesheet is scoped to', async () => {
    mockedImport.mockResolvedValue(sampleModule());
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    const heading = await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' });
    expect(heading.closest('[data-renfield-plugin]')).toHaveAttribute('data-renfield-plugin', 'sample');
  });

  it('runs the plugin component on the shell\'s React and i18n', async () => {
    const user = userEvent.setup();
    mockedImport.mockResolvedValue(sampleModule());
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    // State: the hook of the plugin component works.
    await user.click(await screen.findByRole('button', { name: 'Zähler: 0' }));
    expect(screen.getByRole('button', { name: 'Zähler: 1' })).toBeInTheDocument();

    // Translations: registered under the plugin's namespace, following the UI language.
    expect(i18n.getResource('en', 'plugin-sample', 'title')).toBe('Sample extension');
    await act(async () => {
      await i18n.changeLanguage('en');
    });
    expect(screen.getByRole('heading', { name: 'Sample extension' })).toBeInTheDocument();
    await act(async () => {
      await i18n.changeLanguage('de');
    });
  });

  it('offers a retry when the module cannot be fetched, and loads it on retry', async () => {
    const user = userEvent.setup();
    mockedImport.mockRejectedValueOnce(new TypeError('Failed to fetch dynamically imported module'));
    mockedImport.mockResolvedValueOnce(sampleModule());
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    expect(await screen.findByRole('alert')).toHaveTextContent('Seite konnte nicht geladen werden');
    expect(screen.queryByRole('heading', { name: 'Beispiel-Erweiterung' })).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Erneut versuchen' }));

    expect(await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    // A browser remembers the failed fetch of a module URL, so the retry must
    // ask for a URL it has not asked for before.
    expect(mockedImport.mock.calls.map(([url]) => url)).toEqual([
      '/api/plugins/sample/ui/plugin-abc123.js',
      '/api/plugins/sample/ui/plugin-abc123.js?retry=1',
    ]);
  });

  it('imports the URL that worked again when the user returns to a retried page', async () => {
    const user = userEvent.setup();
    mockedImport.mockRejectedValueOnce(new TypeError('Failed to fetch dynamically imported module'));
    mockedImport.mockResolvedValue(sampleModule());
    const first = renderWithRouter(<PluginPage entry={buildEntry()} />);
    await user.click(await screen.findByRole('button', { name: 'Erneut versuchen' }));
    await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' });

    // The user leaves the page and comes back: a new mount, fresh component state.
    first.unmount();
    renderWithRouter(<PluginPage entry={buildEntry()} />);
    await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' });

    // The browser still answers the original URL with the remembered failure,
    // and a third URL would evaluate the plugin a second time.
    expect(mockedImport.mock.calls.map(([url]) => url)).toEqual([
      '/api/plugins/sample/ui/plugin-abc123.js',
      '/api/plugins/sample/ui/plugin-abc123.js?retry=1',
      '/api/plugins/sample/ui/plugin-abc123.js?retry=1',
    ]);
  });

  it('asks for a fresh URL when the user returns to a page that failed without retrying', async () => {
    mockedImport.mockRejectedValueOnce(new TypeError('Failed to fetch dynamically imported module'));
    mockedImport.mockResolvedValue(sampleModule());
    const first = renderWithRouter(<PluginPage entry={buildEntry()} />);
    await screen.findByRole('alert');

    first.unmount();
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    expect(await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' })).toBeInTheDocument();
    expect(mockedImport).toHaveBeenLastCalledWith('/api/plugins/sample/ui/plugin-abc123.js?retry=1');
  });

  it('keeps the remembered URL per entry: another plugin starts at its own original URL', async () => {
    mockedImport.mockRejectedValueOnce(new TypeError('Failed to fetch dynamically imported module'));
    mockedImport.mockResolvedValue({ default: () => <h1>Other plugin</h1>, meta: { id: 'other', apiVersion: HOST_API_VERSION } });
    const first = renderWithRouter(<PluginPage entry={buildEntry()} />);
    await screen.findByRole('alert');
    first.unmount();

    renderWithRouter(
      <PluginPage
        entry={buildEntry({ id: 'other', entry: '/api/plugins/other/ui/p.js', css: null, route: '/plugins/other' })}
      />,
    );
    await screen.findByRole('heading', { name: 'Other plugin' });
    expect(mockedImport).toHaveBeenLastCalledWith('/api/plugins/other/ui/p.js');
  });

  it('does not spend a module URL on a failure that is not a failed import', async () => {
    const user = userEvent.setup();
    mockedImport.mockResolvedValue(sampleModule());
    mockedStylesheet.mockRejectedValueOnce(new Error('Plugin stylesheet failed to load'));
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    await user.click(await screen.findByRole('button', { name: 'Erneut versuchen' }));
    await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' });

    // The module itself loaded both times; importing it under a new URL would
    // evaluate it twice.
    expect(mockedImport.mock.calls.map(([url]) => url)).toEqual([
      '/api/plugins/sample/ui/plugin-abc123.js',
      '/api/plugins/sample/ui/plugin-abc123.js',
    ]);
  });

  it('stays in the failed state when the retry fails too', async () => {
    const user = userEvent.setup();
    mockedImport.mockRejectedValue(new TypeError('Failed to fetch dynamically imported module'));
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    await user.click(await screen.findByRole('button', { name: 'Erneut versuchen' }));

    await waitFor(() => expect(mockedImport).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole('alert')).toHaveTextContent('Seite konnte nicht geladen werden');
  });

  it('treats a stylesheet that fails to load as a failed page', async () => {
    mockedImport.mockResolvedValue(sampleModule());
    mockedStylesheet.mockRejectedValue(new Error('Plugin stylesheet failed to load'));
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    expect(await screen.findByRole('alert')).toHaveTextContent('Seite konnte nicht geladen werden');
    expect(screen.queryByRole('heading', { name: 'Beispiel-Erweiterung' })).not.toBeInTheDocument();
  });

  it.each<[string, Record<string, unknown> | null]>([
    ['is not a module object', null],
    ['has no meta', { meta: undefined }],
    ['has a meta without an id', { meta: { apiVersion: HOST_API_VERSION } }],
    ['identifies itself as another plugin', { meta: { id: 'other', apiVersion: HOST_API_VERSION } }],
    ['has no default export', { default: undefined }],
    ['exports something that is not a component', { default: { render: 'no' } }],
  ])('fails the page when the module %s', async (_name, overrides) => {
    mockedImport.mockResolvedValue(overrides === null ? null : sampleModule(overrides));
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    expect(await screen.findByRole('alert')).toHaveTextContent('Seite konnte nicht geladen werden');
    expect(screen.queryByRole('heading', { name: 'Beispiel-Erweiterung' })).not.toBeInTheDocument();
  });

  it('loads a plugin that ships no translations', async () => {
    function Bare() {
      return <h1>Bare plugin</h1>;
    }
    mockedImport.mockResolvedValue(sampleModule({ default: Bare, resources: undefined }));
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    expect(await screen.findByRole('heading', { name: 'Bare plugin' })).toBeInTheDocument();
    expect(i18n.hasResourceBundle('de', 'plugin-sample')).toBe(false);
  });

  it('skips a translation bundle that is not an object', async () => {
    mockedImport.mockResolvedValue(
      sampleModule({ resources: { de: { title: 'Beispiel-Erweiterung', counter: 'Zähler: {{count}}' }, en: 'English' } }),
    );
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    expect(await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' })).toBeInTheDocument();
    expect(i18n.hasResourceBundle('de', 'plugin-sample')).toBe(true);
    expect(i18n.hasResourceBundle('en', 'plugin-sample')).toBe(false);
  });

  it('refuses a plugin announced for another host API version without importing it', async () => {
    mockedImport.mockResolvedValue(sampleModule());
    renderWithRouter(<PluginPage entry={buildEntry({ api_version: HOST_API_VERSION + 1 })} />);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Erweiterung nicht kompatibel');
    expect(alert).toHaveTextContent(`Schnittstellenversion ${HOST_API_VERSION + 1}`);
    expect(alert).toHaveTextContent(`bietet Version ${HOST_API_VERSION}`);
    expect(alert).toHaveTextContent('sample');
    // A retry cannot fix a version mismatch.
    expect(screen.queryByRole('button', { name: 'Erneut versuchen' })).not.toBeInTheDocument();
    expect(mockedImport).not.toHaveBeenCalled();
    expect(mockedStylesheet).not.toHaveBeenCalled();
  });

  it('refuses a module built for another host API version even if the manifest claims otherwise', async () => {
    mockedImport.mockResolvedValue(sampleModule({ meta: { id: 'sample', apiVersion: 99 } }));
    renderWithRouter(<PluginPage entry={buildEntry()} />);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Erweiterung nicht kompatibel');
    expect(alert).toHaveTextContent('Schnittstellenversion 99');
    expect(screen.queryByRole('heading', { name: 'Beispiel-Erweiterung' })).not.toBeInTheDocument();
    // Its translations are not registered either: nothing of the module is used.
    expect(i18n.hasResourceBundle('de', 'plugin-sample')).toBe(false);
  });

  it('contains an error thrown while the plugin renders and recovers on retry', async () => {
    const user = userEvent.setup();
    function Broken(): never {
      throw new Error('plugin render exploded');
    }
    mockedImport.mockResolvedValueOnce(sampleModule({ default: Broken }));
    mockedImport.mockResolvedValueOnce(sampleModule());
    renderWithRouter(
      <div>
        <p>shell content</p>
        <PluginPage entry={buildEntry()} />
      </div>,
    );

    expect(await screen.findByRole('alert')).toHaveTextContent('Seite konnte nicht geladen werden');
    // The failure stays inside the page: the shell around it is still there.
    expect(screen.getByText('shell content')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Erneut versuchen' }));

    expect(await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  describe('portal target', () => {
    const PORTAL = '[data-renfield-plugin-portal]';

    /** A plugin page with a dialog it portals out of the page element. */
    function PortalPlugin() {
      const target = hostApi.usePortalTarget();
      const [open, setOpen] = useState(false);
      return (
        <div>
          <button type="button" onClick={() => setOpen(true)}>
            open dialog
          </button>
          {open && hostApi.ReactDOM.createPortal(<div role="dialog">dialog content</div>, target)}
        </div>
      );
    }

    it('gives the plugin an element outside the page that carries the plugin scope', async () => {
      const user = userEvent.setup();
      mockedImport.mockResolvedValue(sampleModule({ default: PortalPlugin }));
      renderWithRouter(<PluginPage entry={buildEntry()} />);

      await user.click(await screen.findByRole('button', { name: 'open dialog' }));
      const dialog = screen.getByRole('dialog');

      // In the scope the plugin's stylesheet is written for ...
      const scope = dialog.closest('[data-renfield-plugin]');
      expect(scope).toHaveAttribute('data-renfield-plugin', 'sample');
      // ... but not inside the page element: a direct child of <body>.
      expect(scope).toHaveAttribute('data-renfield-plugin-portal');
      expect(scope?.parentElement).toBe(document.body);
      const pageRoot = screen.getByRole('button', { name: 'open dialog' }).closest('[data-renfield-plugin]');
      expect(pageRoot).not.toBe(scope);
      expect(pageRoot).not.toContainElement(dialog);
    });

    it('has the element in the document before a dialog opened in the first render focuses or measures', async () => {
      // What a dialog does when it mounts: `autoFocus` and a layout effect
      // that measures. React runs both for the children BEFORE any layout
      // effect of the provider around them, so the target must already be
      // attached by then -- otherwise focus is lost and every measure is 0.
      const seen: { connected?: boolean; focusedInLayoutEffect?: Element | null } = {};
      function DialogOnMount() {
        const target = hostApi.usePortalTarget();
        const box = useRef<HTMLDivElement>(null);
        useLayoutEffect(() => {
          seen.connected = box.current?.isConnected;
          seen.focusedInLayoutEffect = document.activeElement;
        }, []);
        return hostApi.ReactDOM.createPortal(
          <div role="dialog" ref={box}>
            <button type="button" autoFocus>
              close
            </button>
          </div>,
          target,
        );
      }
      mockedImport.mockResolvedValue(sampleModule({ default: DialogOnMount }));
      renderWithRouter(<PluginPage entry={buildEntry()} />);

      const close = await screen.findByRole('button', { name: 'close' });
      expect(seen.connected).toBe(true);
      expect(close).toHaveFocus();
      expect(seen.focusedInLayoutEffect).toBe(close);
      expect(document.querySelectorAll(PORTAL)).toHaveLength(1);
    });

    it('removes the element when the page goes away', async () => {
      mockedImport.mockResolvedValue(sampleModule({ default: PortalPlugin }));
      const view = renderWithRouter(<PluginPage entry={buildEntry()} />);
      await screen.findByRole('button', { name: 'open dialog' });
      expect(document.querySelectorAll(PORTAL)).toHaveLength(1);

      view.unmount();
      expect(document.querySelectorAll(PORTAL)).toHaveLength(0);
    });

    it('creates no element while nothing is loaded', async () => {
      mockedImport.mockRejectedValue(new TypeError('Failed to fetch dynamically imported module'));
      renderWithRouter(<PluginPage entry={buildEntry()} />);
      await screen.findByRole('alert');
      expect(document.querySelectorAll(PORTAL)).toHaveLength(0);
    });

    it('refuses to hand out a target outside a plugin page', () => {
      function Stray() {
        hostApi.usePortalTarget();
        return null;
      }
      expect(() => renderWithRouter(<Stray />)).toThrow('usePortalTarget() can only be used inside a plugin page');
    });
  });

  it('ignores a module that arrives after the page moved on to another plugin', async () => {
    function Other() {
      return <h1>Other plugin</h1>;
    }
    const slow = deferred<unknown>();
    mockedImport.mockReturnValueOnce(slow.promise);
    mockedImport.mockResolvedValueOnce({ default: Other, meta: { id: 'other', apiVersion: HOST_API_VERSION } });
    const { rerender } = renderWithRouter(<PluginPage entry={buildEntry()} />);

    rerender(
      <PluginPage
        entry={buildEntry({ id: 'other', entry: '/api/plugins/other/ui/p.js', css: null, route: '/plugins/other' })}
      />,
    );
    expect(await screen.findByRole('heading', { name: 'Other plugin' })).toBeInTheDocument();

    // The first plugin's module arrives late; it must not replace the current page.
    await act(async () => {
      slow.resolve(sampleModule());
    });
    expect(screen.getByRole('heading', { name: 'Other plugin' })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Beispiel-Erweiterung' })).not.toBeInTheDocument();
  });

  it('does not reload the plugin when the manifest is refetched with the same content', async () => {
    mockedImport.mockResolvedValue(sampleModule());
    const { rerender } = renderWithRouter(<PluginPage entry={buildEntry()} />);
    await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' });

    rerender(<PluginPage entry={buildEntry()} />);
    await screen.findByRole('heading', { name: 'Beispiel-Erweiterung' });
    expect(mockedImport).toHaveBeenCalledTimes(1);

    // Negative control: a new build of the plugin (new entry URL) IS loaded.
    rerender(<PluginPage entry={buildEntry({ entry: '/api/plugins/sample/ui/plugin-def456.js' })} />);
    await waitFor(() => expect(mockedImport).toHaveBeenCalledTimes(2));
    expect(mockedImport).toHaveBeenLastCalledWith('/api/plugins/sample/ui/plugin-def456.js');
  });
});
