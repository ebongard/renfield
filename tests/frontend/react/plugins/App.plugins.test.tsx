/**
 * Plugin pages in the application itself (issue #1742): `App` asks for the
 * manifest and mounts one route per entry inside the shell's layout. The
 * pieces have their own tests (manifest hook, `pluginRoutes`, `PluginPage`,
 * `Layout`); this file holds the wiring in `App.tsx` that joins them -- without
 * it a navigation entry would lead to a blank page.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { I18nextProvider } from 'react-i18next';
import { http, HttpResponse } from 'msw';

import { server } from '../mocks/server';
import { TEST_CONFIG } from '../config';
import i18n from '../../../../src/frontend/src/i18n';
import App from '../../../../src/frontend/src/App';
import { queryClient } from '../../../../src/frontend/src/api/queryClient';
import { useAuth } from '../../../../src/frontend/src/context/AuthContext';
import type { PluginUiEntry } from '../../../../src/frontend/src/plugins/types';
import { buildAuth, buildRawEntry } from './fixtures';

function Passthrough({ children }: { children: ReactNode }) {
  return <>{children}</>;
}

vi.mock('../../../../src/frontend/src/context/AuthContext', () => ({
  useAuth: vi.fn(),
  AuthProvider: ({ children }: { children: ReactNode }) => <Passthrough>{children}</Passthrough>,
}));
vi.mock('../../../../src/frontend/src/context/DeviceContext', () => ({
  DeviceProvider: ({ children }: { children: ReactNode }) => <Passthrough>{children}</Passthrough>,
  useDevice: vi.fn(),
}));
vi.mock('../../../../src/frontend/src/context/ThemeContext', () => ({
  ThemeProvider: ({ children }: { children: ReactNode }) => <Passthrough>{children}</Passthrough>,
  useTheme: () => ({ theme: 'light', isDark: false, setTheme: vi.fn(), toggleTheme: vi.fn() }),
}));
vi.mock('@tanstack/react-query-devtools', () => ({ ReactQueryDevtools: () => null }));
// The layout and the page have their own tests; here they only mark their place.
vi.mock('../../../../src/frontend/src/components/Layout', () => ({
  default: ({ children }: { children: ReactNode }) => <div data-testid="layout">{children}</div>,
}));
vi.mock('../../../../src/frontend/src/plugins/PluginPage', () => ({
  default: ({ entry }: { entry: PluginUiEntry }) => <div data-testid="plugin-page">{entry.id}</div>,
}));

const mockedUseAuth = vi.mocked(useAuth);
const BASE_URL = TEST_CONFIG.API_BASE_URL;

describe('App: plugin routes', () => {
  let manifestRequests = 0;

  /** `announced: false` is a backend without plugin UI support: it does not send the flag at all. */
  function serve(manifest: () => Response, { announced = true }: { announced?: boolean } = {}) {
    server.use(
      http.get(`${BASE_URL}/api/config/features`, () =>
        HttpResponse.json({ chat_starters: [], ...(announced ? { plugin_ui_enabled: true } : {}) }),
      ),
      http.get(`${BASE_URL}/api/plugins/ui`, () => {
        manifestRequests += 1;
        return manifest();
      }),
    );
  }

  function renderAppAt(path: string) {
    return render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={[path]}>
          <App />
        </MemoryRouter>
      </I18nextProvider>,
    );
  }

  beforeEach(() => {
    manifestRequests = 0;
    // App uses the application's own query client; start every test without a cache.
    queryClient.clear();
    mockedUseAuth.mockReturnValue(buildAuth());
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.spyOn(console, 'warn').mockImplementation(() => {});
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('mounts the page of a manifest entry at its route, inside the layout', async () => {
    serve(() => HttpResponse.json({ plugins: [buildRawEntry()] }));
    renderAppAt('/plugins/sample');

    const page = await screen.findByTestId('plugin-page');
    expect(page).toHaveTextContent('sample');
    expect(screen.getByTestId('layout')).toContainElement(page);
  });

  it('hands the paths below the route to the plugin', async () => {
    serve(() => HttpResponse.json({ plugins: [buildRawEntry()] }));
    renderAppAt('/plugins/sample/unit/3');

    expect(await screen.findByTestId('plugin-page')).toHaveTextContent('sample');
  });

  it('has no plugin route, and no notice, for an empty manifest', async () => {
    serve(() => HttpResponse.json({ plugins: [] }));
    renderAppAt('/plugins/sample');

    await waitFor(() => expect(manifestRequests).toBe(1));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.getByTestId('layout')).toBeInTheDocument();
    expect(screen.queryByTestId('plugin-page')).not.toBeInTheDocument();
    // A loaded manifest is an answer: the path matches nothing, like any unknown path.
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('shows nothing for a path that names no plugin of a loaded manifest', async () => {
    serve(() => HttpResponse.json({ plugins: [buildRawEntry()] }));
    renderAppAt('/plugins/other');

    await waitFor(() => expect(manifestRequests).toBe(1));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.getByTestId('layout')).toBeEmptyDOMElement();
  });

  it('shows a spinner on a plugin path while the manifest is being asked for', async () => {
    let answer: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
      answer = resolve;
    });
    server.use(
      http.get(`${BASE_URL}/api/config/features`, () => HttpResponse.json({ chat_starters: [], plugin_ui_enabled: true })),
      http.get(`${BASE_URL}/api/plugins/ui`, async () => {
        manifestRequests += 1;
        await answered;
        return HttpResponse.json({ plugins: [buildRawEntry()] });
      }),
    );
    renderAppAt('/plugins/sample');

    expect(await screen.findByRole('status', { name: i18n.t('plugins.loading') })).toBeInTheDocument();
    answer();
    expect(await screen.findByTestId('plugin-page')).toHaveTextContent('sample');
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('shows a retry notice on a plugin path when the manifest request fails, and recovers on retry', async () => {
    // A deep link or a reload while the backend restarts.
    let available = false;
    serve(() =>
      available ? HttpResponse.json({ plugins: [buildRawEntry()] }) : HttpResponse.json({ detail: 'boom' }, { status: 500 }),
    );
    renderAppAt('/plugins/sample');

    const notice = await screen.findByRole('alert');
    expect(screen.getByTestId('layout')).toContainElement(notice);
    expect(notice).toHaveTextContent(i18n.t('plugins.loadFailedTitle'));
    expect(screen.queryByTestId('plugin-page')).not.toBeInTheDocument();
    const failedRequests = manifestRequests;
    expect(failedRequests).toBeGreaterThanOrEqual(1);

    available = true;
    fireEvent.click(screen.getByRole('button', { name: i18n.t('plugins.retry') }));
    expect(await screen.findByTestId('plugin-page')).toHaveTextContent('sample');
    expect(manifestRequests).toBe(failedRequests + 1);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('keeps the notice off the paths that are not plugin pages', async () => {
    serve(() => HttpResponse.json({ detail: 'boom' }, { status: 500 }));
    renderAppAt('/elsewhere');

    await waitFor(() => expect(manifestRequests).toBeGreaterThanOrEqual(1));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('sends a signed-out visitor of a plugin path to the login page', async () => {
    serve(() => HttpResponse.json({ plugins: [buildRawEntry()] }));
    mockedUseAuth.mockReturnValue(buildAuth({ user: null, isAuthenticated: false }));
    renderAppAt('/plugins/sample');

    // The login page renders outside the layout.
    await waitFor(() => expect(screen.queryByTestId('layout')).not.toBeInTheDocument());
    expect(manifestRequests).toBe(0);
  });

  it('neither asks for the manifest nor has a plugin route when the backend does not announce plugin pages', async () => {
    serve(() => HttpResponse.json({ plugins: [buildRawEntry()] }), { announced: false });
    renderAppAt('/plugins/sample');

    await waitFor(() => expect(queryClient.getQueryData(['config', 'features'])).toBeDefined());
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(manifestRequests).toBe(0);
    expect(screen.getByTestId('layout')).toBeInTheDocument();
    expect(screen.queryByTestId('plugin-page')).not.toBeInTheDocument();
    // As before plugin pages existed: an unknown path, no spinner, no notice.
    expect(screen.getByTestId('layout')).toBeEmptyDOMElement();
  });
});
