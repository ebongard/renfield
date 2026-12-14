/**
 * `usePluginUi` (issue #1742): the hook that decides whether the shell asks
 * for plugin pages at all, and -- with the placeholder route -- the only
 * plugin code in the main bundle.
 *
 * The load-bearing promise: without the backend's `plugin_ui_enabled` flag the
 * shell makes NO request and loads NO plugin code -- it behaves as before.
 * With the flag, the wiring chunk and the manifest arrive together, and until
 * they did the hook says why (`pending`), so a plugin path is not left blank.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';

import { server } from '../mocks/server';
import { TEST_CONFIG } from '../config';
import { createTestQueryClient } from '../test-utils';
import { usePluginUi } from '../../../../src/frontend/src/plugins/usePluginUi';
import { useAuth } from '../../../../src/frontend/src/context/AuthContext';
import { buildAuth, buildEntry, buildRawEntry } from './fixtures';

vi.mock('../../../../src/frontend/src/context/AuthContext', () => ({
  useAuth: vi.fn(),
}));

// Counts how often the wiring chunk is evaluated. The factory runs when the
// hook first imports the module, i.e. never while the flag is off.
const wiringChunk = vi.hoisted(() => ({ evaluations: 0 }));
vi.mock('../../../../src/frontend/src/plugins/PluginWiring', async (importOriginal) => {
  wiringChunk.evaluations += 1;
  return importOriginal();
});
// The page loader chunk must stay out of it: only opening a plugin page asks for it.
const pageChunk = vi.hoisted(() => ({ evaluations: 0 }));
vi.mock('../../../../src/frontend/src/plugins/PluginPage', () => {
  pageChunk.evaluations += 1;
  return { default: () => null };
});

const mockedUseAuth = vi.mocked(useAuth);
const BASE_URL = TEST_CONFIG.API_BASE_URL;

/** No plugin pages and nothing pending: what an instance without plugin pages sees. */
const NOTHING = { entries: [], wiring: null, pending: null, retry: expect.any(Function) };
/** No plugin pages yet, because the manifest is still being asked for. */
const LOADING = { ...NOTHING, pending: 'loading' };
/** No plugin pages, because the manifest request failed. */
const FAILED = { ...NOTHING, pending: 'failed' };

describe('usePluginUi', () => {
  let manifestRequests: number;

  function serve(options: { flag?: boolean; manifest?: () => Response } = {}) {
    const { flag, manifest = () => HttpResponse.json({ plugins: [buildRawEntry()] }) } = options;
    server.use(
      http.get(`${BASE_URL}/api/config/features`, () =>
        HttpResponse.json(flag === undefined ? { chat_starters: [] } : { chat_starters: [], plugin_ui_enabled: flag }),
      ),
      http.get(`${BASE_URL}/api/plugins/ui`, () => {
        manifestRequests += 1;
        return manifest();
      }),
    );
  }

  function renderManifestHook() {
    const queryClient = createTestQueryClient();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    return { queryClient, ...renderHook(() => usePluginUi(), { wrapper }) };
  }

  /** Resolves once the feature flags have arrived, i.e. once the hook has decided. */
  async function flagsLoaded(queryClient: ReturnType<typeof createTestQueryClient>) {
    await waitFor(() => expect(queryClient.getQueryData(['config', 'features'])).toBeDefined());
  }

  beforeEach(() => {
    manifestRequests = 0;
    mockedUseAuth.mockReturnValue(buildAuth());
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  // These come first: once one test of this file has loaded the wiring chunk it
  // stays loaded (as in a browser), and "not loaded" could no longer be told.
  it('makes no request and loads no plugin code when the backend does not send the flag', async () => {
    serve({ flag: undefined });
    const { result, queryClient } = renderManifestHook();

    await flagsLoaded(queryClient);
    // Give a wrongly enabled query the chance to fire before asserting silence.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(manifestRequests).toBe(0);
    expect(wiringChunk.evaluations).toBe(0);
    expect(result.current).toEqual(NOTHING);
  });

  it('makes no request and loads no plugin code when the flag is off', async () => {
    serve({ flag: false });
    const { result, queryClient } = renderManifestHook();

    await flagsLoaded(queryClient);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(manifestRequests).toBe(0);
    expect(wiringChunk.evaluations).toBe(0);
    expect(result.current).toEqual(NOTHING);
  });

  it('makes no request and loads no plugin code for a signed-out visitor of an auth-on instance', async () => {
    serve({ flag: true });
    mockedUseAuth.mockReturnValue(buildAuth({ user: null, isAuthenticated: false }));
    const { result, queryClient } = renderManifestHook();

    await flagsLoaded(queryClient);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(manifestRequests).toBe(0);
    expect(wiringChunk.evaluations).toBe(0);
    // Still pending: the route's sign-in guard, not this hook, answers a
    // signed-out visitor of a plugin path.
    expect(result.current).toEqual(LOADING);
  });

  it('returns the validated entries and the wiring when the backend announces plugin UI support', async () => {
    serve({ flag: true });
    const { result } = renderManifestHook();

    await waitFor(() => expect(result.current.entries).toEqual([buildEntry()]));
    expect(manifestRequests).toBe(1);
    // Negative control for the three tests above: now the chunk has been evaluated ...
    expect(wiringChunk.evaluations).toBe(1);
    expect(result.current.wiring?.pluginRoutes(result.current.entries)).toHaveLength(1);
    expect(result.current.wiring?.pluginNavItems(result.current.entries, 'main', 'de')).toHaveLength(1);
    // ... but not the page loader: nobody opened a plugin page.
    expect(pageChunk.evaluations).toBe(0);
  });

  it('hands out the same object while nothing changes', async () => {
    serve({ flag: true });
    const { result, rerender } = renderManifestHook();

    await waitFor(() => expect(result.current.entries).toHaveLength(1));
    const first = result.current;
    rerender();
    expect(result.current).toBe(first);
  });

  it('reports no plugin pages, no wiring and nothing pending for an empty manifest', async () => {
    serve({ flag: true, manifest: () => HttpResponse.json({ plugins: [] }) });
    const { result } = renderManifestHook();

    await waitFor(() => expect(manifestRequests).toBe(1));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(result.current).toEqual(NOTHING);
  });

  it('waits for the auth state before asking', async () => {
    serve({ flag: true });
    mockedUseAuth.mockReturnValue(buildAuth({ loading: true }));
    const { result, queryClient, rerender } = renderManifestHook();

    await flagsLoaded(queryClient);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(manifestRequests).toBe(0);
    expect(result.current).toEqual(LOADING);

    mockedUseAuth.mockReturnValue(buildAuth());
    rerender();
    await waitFor(() => expect(result.current.entries).toEqual([buildEntry()]));
  });

  it('asks on an instance without auth', async () => {
    serve({ flag: true });
    mockedUseAuth.mockReturnValue(buildAuth({ authEnabled: false, isAuthenticated: false }));
    const { result } = renderManifestHook();

    await waitFor(() => expect(result.current.entries).toEqual([buildEntry()]));
  });

  it('reports a failed manifest request as such, and asks again on retry', async () => {
    const backend = { up: () => {} };
    const backendBack = new Promise<void>((resolve) => {
      backend.up = resolve;
    });
    let available = false;
    server.use(
      http.get(`${BASE_URL}/api/config/features`, () => HttpResponse.json({ chat_starters: [], plugin_ui_enabled: true })),
      http.get(`${BASE_URL}/api/plugins/ui`, async () => {
        manifestRequests += 1;
        if (!available) return HttpResponse.json({ detail: 'boom' }, { status: 503 });
        await backendBack;
        return HttpResponse.json({ plugins: [buildRawEntry()] });
      }),
    );
    const { result } = renderManifestHook();

    await waitFor(() => expect(result.current).toEqual(FAILED));
    expect(manifestRequests).toBe(1);

    // Loading again while the retry asks ...
    available = true;
    act(() => result.current.retry());
    await waitFor(() => expect(result.current).toEqual(LOADING));
    expect(manifestRequests).toBe(2);

    // ... and the pages once the backend answers.
    backend.up();
    await waitFor(() => expect(result.current.entries).toEqual([buildEntry()]));
    expect(result.current.pending).toBeNull();
  });

  // A reload on a plugin page while the backend restarts: the flags request
  // fails before any manifest is asked for. That must not read as "no plugin
  // pages here".
  it('reports failed feature flags as a failure, and asks for them again on retry', async () => {
    let available = false;
    let flagRequests = 0;
    server.use(
      http.get(`${BASE_URL}/api/config/features`, () => {
        flagRequests += 1;
        if (!available) return HttpResponse.json({ detail: 'boom' }, { status: 503 });
        return HttpResponse.json({ chat_starters: [], plugin_ui_enabled: true });
      }),
      http.get(`${BASE_URL}/api/plugins/ui`, () => {
        manifestRequests += 1;
        return HttpResponse.json({ plugins: [buildRawEntry()] });
      }),
    );
    const { result } = renderManifestHook();

    // Unknown at first, not "none" ...
    expect(result.current).toEqual(LOADING);
    await waitFor(() => expect(result.current).toEqual(FAILED));
    expect(manifestRequests).toBe(0);

    // ... and the retry asks for the flags, then for the manifest.
    const asked = flagRequests;
    available = true;
    act(() => result.current.retry());
    await waitFor(() => expect(result.current.entries).toEqual([buildEntry()]));
    expect(flagRequests).toBe(asked + 1);
    expect(result.current.pending).toBeNull();
  });

  it('reports no plugins when the manifest is malformed', async () => {
    serve({ flag: true, manifest: () => HttpResponse.json(['not', 'a', 'manifest']) });
    const { result } = renderManifestHook();

    await waitFor(() => expect(manifestRequests).toBe(1));
    await new Promise((resolve) => setTimeout(resolve, 50));
    // A manifest that arrived but holds nothing usable is an answer, not a failure.
    expect(result.current).toEqual(NOTHING);
  });

  it('keeps one cache entry per user', async () => {
    serve({ flag: true });
    const { result, queryClient } = renderManifestHook();

    await waitFor(() => expect(result.current.entries).toHaveLength(1));
    expect(queryClient.getQueryData(['plugins', 'ui', 7])).toEqual([buildEntry()]);
    expect(queryClient.getQueryData(['plugins', 'ui', 8])).toBeUndefined();
  });
});
