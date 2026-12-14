import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import type { ReactNode } from 'react';
import { waitFor, renderHook, act } from '@testing-library/react';
import { QueryClientProvider, useQuery } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { BASE_URL } from '../mocks/handlers';
import { AuthProvider, useAuth } from '../../../../src/frontend/src/context/AuthContext';
import { queryClient } from '../../../../src/frontend/src/api/queryClient';

// #1744: data cached for one account must not outlive that account's session.

const CACHED_KEY = ['rental', 'tenants'];
const TOKENS = { access_token: 'a', refresh_token: 'r', token_type: 'bearer', expires_in: 3600 };

function serveSession(me: () => Response) {
  server.use(
    http.get(`${BASE_URL}/api/auth/status`, () =>
      HttpResponse.json({ auth_enabled: true, allow_registration: false }),
    ),
    http.get(`${BASE_URL}/api/auth/me`, me),
    http.post(`${BASE_URL}/api/auth/login`, () => HttpResponse.json(TOKENS)),
    http.post(`${BASE_URL}/api/auth/logout`, () => HttpResponse.json({ ok: true })),
  );
}

const meAs = (id: number) => () =>
  HttpResponse.json({ id, username: `user${id}`, role: 'User', permissions: [] });

async function signedIn(id: number) {
  serveSession(meAs(id));
  const view = renderHook(() => useAuth(), { wrapper: AuthProvider });
  await waitFor(() => expect(view.result.current.loading).toBe(false));
  await act(async () => {
    await view.result.current.login(`user${id}`, 'pw');
  });
  expect(view.result.current.user?.id).toBe(id);
  return view;
}

describe('AuthContext and the query cache', () => {
  beforeEach(() => {
    server.resetHandlers();
    localStorage.clear();
    queryClient.clear();
  });

  afterEach(() => {
    localStorage.clear();
    queryClient.clear();
  });

  it('keeps what was cached before the first sign-in', async () => {
    queryClient.setQueryData(CACHED_KEY, ['public']);
    await signedIn(7);
    expect(queryClient.getQueryData(CACHED_KEY)).toEqual(['public']);
  });

  it('keeps the cache when the same user is read again', async () => {
    const { result } = await signedIn(7);
    queryClient.setQueryData(CACHED_KEY, ['of user 7']);
    await act(async () => {
      await result.current.fetchUser();
    });
    expect(result.current.user?.id).toBe(7);
    expect(queryClient.getQueryData(CACHED_KEY)).toEqual(['of user 7']);
  });

  it('empties the cache on sign-out', async () => {
    const { result } = await signedIn(7);
    queryClient.setQueryData(CACHED_KEY, ['of user 7']);
    act(() => {
      result.current.logout();
    });
    await waitFor(() => expect(result.current.user).toBeNull());
    expect(queryClient.getQueryData(CACHED_KEY)).toBeUndefined();
  });

  it('empties the cache when the session ends without a sign-out', async () => {
    const { result } = await signedIn(7);
    queryClient.setQueryData(CACHED_KEY, ['of user 7']);
    server.use(
      http.get(`${BASE_URL}/api/auth/me`, () => new HttpResponse(null, { status: 401 })),
      http.post(`${BASE_URL}/api/auth/refresh`, () => new HttpResponse(null, { status: 401 })),
    );
    await act(async () => {
      await result.current.fetchUser();
    });
    expect(result.current.user).toBeNull();
    expect(queryClient.getQueryData(CACHED_KEY)).toBeUndefined();
  });

  it('empties the cache when another user takes over the tab', async () => {
    const { result } = await signedIn(7);
    queryClient.setQueryData(CACHED_KEY, ['of user 7']);
    server.use(http.get(`${BASE_URL}/api/auth/me`, meAs(8)));
    await act(async () => {
      await result.current.fetchUser();
    });
    expect(result.current.user?.id).toBe(8);
    expect(queryClient.getQueryData(CACHED_KEY)).toBeUndefined();
  });

  // The cache is emptied without telling its observers, so WHEN it happens
  // decides what a component that stays on screen shows: emptied after the
  // render, it would keep the previous account's data and never ask again.
  it('makes a mounted query ask again for the user who took over', async () => {
    serveSession(meAs(7));
    let owner = 7;
    const wrapper = ({ children }: { children: ReactNode }) => (
      <AuthProvider>
        <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
      </AuthProvider>
    );
    const { result } = renderHook(
      () => ({
        auth: useAuth(),
        tenants: useQuery({ queryKey: CACHED_KEY, queryFn: async () => `of user ${owner}` }),
      }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.auth.loading).toBe(false));
    await act(async () => {
      await result.current.auth.login('user7', 'pw');
    });
    await waitFor(() => expect(result.current.tenants.data).toBe('of user 7'));

    owner = 8;
    server.use(http.get(`${BASE_URL}/api/auth/me`, meAs(8)));
    await act(async () => {
      await result.current.auth.fetchUser();
    });
    expect(result.current.auth.user?.id).toBe(8);
    await waitFor(() => expect(result.current.tenants.data).toBe('of user 8'));
  });
});
