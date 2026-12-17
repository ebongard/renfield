/**
 * `usePluginUi` when the wiring chunk itself cannot be fetched (issue #1742):
 * no plugin pages for now, and the next attempt asks for the chunk again
 * instead of living with the remembered failure.
 *
 * This is the "network was down" case, where the same file name becomes
 * reachable again. A rollout is a different case -- the old name never comes
 * back -- and is prevented rather than recovered from: the wiring chunk is
 * precached together with the main chunk that names it (contract.test.ts).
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

const wiringChunk = vi.hoisted(() => ({ attempts: 0, failing: true }));
vi.mock('../../../../src/frontend/src/plugins/PluginWiring', async (importOriginal) => {
  wiringChunk.attempts += 1;
  if (wiringChunk.failing) throw new TypeError('Failed to fetch dynamically imported module');
  return importOriginal();
});

const BASE_URL = TEST_CONFIG.API_BASE_URL;

describe('usePluginUi: the wiring chunk cannot be fetched', () => {
  beforeEach(() => {
    vi.mocked(useAuth).mockReturnValue(buildAuth());
    vi.spyOn(console, 'error').mockImplementation(() => {});
    server.use(
      http.get(`${BASE_URL}/api/config/features`, () =>
        HttpResponse.json({ chat_starters: [], plugin_ui_enabled: true }),
      ),
      http.get(`${BASE_URL}/api/plugins/ui`, () => HttpResponse.json({ plugins: [buildRawEntry()] })),
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('reports the failure, then recovers on retry', async () => {
    const queryClient = createTestQueryClient();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => usePluginUi(), { wrapper });

    await waitFor(() => expect(queryClient.getQueryState(['plugins', 'ui', 7])?.status).toBe('error'));
    expect(wiringChunk.attempts).toBe(1);
    await waitFor(() => expect(result.current.pending).toBe('failed'));
    expect(result.current).toMatchObject({ entries: [], wiring: null });

    // The chunk is reachable again (the user is back online).
    wiringChunk.failing = false;
    // The retry the placeholder notice offers asks for chunk and manifest again.
    act(() => result.current.retry());

    await waitFor(() => expect(result.current.entries).toEqual([buildEntry()]));
    expect(result.current.pending).toBeNull();
    expect(wiringChunk.attempts).toBe(2);
    expect(result.current.wiring).not.toBeNull();
  });
});
