/**
 * #1797: a short backend outage (Redis down → the backend answers 503) must not
 * end the session. Only an answer the server RULED on (401/403/other 4xx) does.
 * Each "keeps the session" case has its negative control ("server refused").
 */
import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { renderHook, waitFor, act } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { BASE_URL } from '../mocks/handlers';
import {
  AuthProvider,
  useAuth,
  isTransientAuthFailure,
} from '../../../../src/frontend/src/context/AuthContext';
import apiClient from '../../../../src/frontend/src/utils/axios';

const ACCESS_TOKEN_KEY = 'renfield_access_token';
const REFRESH_TOKEN_KEY = 'renfield_refresh_token';

const ME = { id: 1, username: 'admin', role: 'Admin', permissions: ['admin'] };

function signedIn() {
  localStorage.setItem(ACCESS_TOKEN_KEY, 'access');
  localStorage.setItem(REFRESH_TOKEN_KEY, 'refresh');
}

async function renderSignedIn() {
  const hook = renderHook(() => useAuth(), { wrapper: AuthProvider });
  await waitFor(() => expect(hook.result.current.user?.username).toBe('admin'));
  return hook;
}

function meAnswers(status: number) {
  server.use(
    http.get(`${BASE_URL}/api/auth/me`, () =>
      status === 200 ? HttpResponse.json(ME) : HttpResponse.json({ detail: 'x' }, { status })),
  );
}

function refreshAnswers(status: number) {
  server.use(
    http.post(`${BASE_URL}/api/auth/refresh`, () =>
      status === 200
        ? HttpResponse.json({ access_token: 'new-a', refresh_token: 'new-r' })
        : HttpResponse.json({ detail: 'x' }, { status })),
  );
}

describe('isTransientAuthFailure', () => {
  const answer = (status: number) => ({ response: { status } });

  it('treats no response, 5xx, 429 and 408 as transient', () => {
    expect(isTransientAuthFailure(new Error('Network Error'))).toBe(true);
    for (const status of [500, 502, 503, 504, 429, 408]) {
      expect(isTransientAuthFailure(answer(status))).toBe(true);
    }
  });

  it('treats 401, 403 and other 4xx as a verdict', () => {
    for (const status of [400, 401, 403, 404, 422]) {
      expect(isTransientAuthFailure(answer(status))).toBe(false);
    }
  });
});

describe('AuthContext during a backend outage (#1797)', () => {
  beforeEach(() => {
    server.resetHandlers();
    localStorage.clear();
    signedIn();
  });

  afterEach(() => {
    localStorage.clear();
  });

  it('keeps the session when /me answers 503', async () => {
    const { result } = await renderSignedIn();
    meAnswers(503);

    await act(async () => { await result.current.fetchUser(); });

    expect(result.current.user?.username).toBe('admin');
    expect(localStorage.getItem(ACCESS_TOKEN_KEY)).toBe('access');
    expect(localStorage.getItem(REFRESH_TOKEN_KEY)).toBe('refresh');
  });

  it('keeps the session when /me answers 401 but the refresh answers 503', async () => {
    const { result } = await renderSignedIn();
    meAnswers(401);
    refreshAnswers(503);

    await act(async () => { await result.current.fetchUser(); });

    expect(result.current.user?.username).toBe('admin');
    expect(localStorage.getItem(REFRESH_TOKEN_KEY)).toBe('refresh');
  });

  it('negative control: ends the session when the refresh is refused (401)', async () => {
    const { result } = await renderSignedIn();
    meAnswers(401);
    refreshAnswers(401);

    await act(async () => { await result.current.fetchUser(); });

    await waitFor(() => expect(result.current.user).toBeNull());
    expect(localStorage.getItem(ACCESS_TOKEN_KEY)).toBeNull();
    expect(localStorage.getItem(REFRESH_TOKEN_KEY)).toBeNull();
  });

  it('negative control: ends the session when /me answers 403 (account refused)', async () => {
    const { result } = await renderSignedIn();
    meAnswers(403);

    await act(async () => { await result.current.fetchUser(); });

    await waitFor(() => expect(result.current.user).toBeNull());
    expect(localStorage.getItem(ACCESS_TOKEN_KEY)).toBeNull();
  });

  it('keeps the session when a request 401s and the refresh behind it answers 503', async () => {
    const { result } = await renderSignedIn();
    server.use(
      http.get(`${BASE_URL}/api/probe`, () => HttpResponse.json({ detail: 'x' }, { status: 401 })),
    );
    refreshAnswers(503);

    await act(async () => {
      await apiClient.get('/api/probe').catch(() => undefined);
    });

    expect(result.current.user?.username).toBe('admin');
    expect(localStorage.getItem(REFRESH_TOKEN_KEY)).toBe('refresh');
  });

  it('negative control: a request 401 with a refused refresh ends the session', async () => {
    const { result } = await renderSignedIn();
    server.use(
      http.get(`${BASE_URL}/api/probe`, () => HttpResponse.json({ detail: 'x' }, { status: 401 })),
    );
    refreshAnswers(401);

    await act(async () => {
      await apiClient.get('/api/probe').catch(() => undefined);
    });

    await waitFor(() => expect(result.current.user).toBeNull());
    expect(localStorage.getItem(REFRESH_TOKEN_KEY)).toBeNull();
  });
});
