/**
 * Authentication Context
 *
 * Provides global authentication state and methods for login/logout.
 * Handles JWT token storage and automatic refresh.
 */
import { createContext, useContext, useState, useEffect, useCallback, useRef, ReactNode } from 'react';
import apiClient, { PASSWORD_CHANGE_REQUIRED_EVENT } from '../utils/axios';
import { queryClient } from '../api/queryClient';
import {
  notePushSessionUser,
  releasePushOnLogout,
  releasePushOnSessionEnd,
} from '../api/resources/push';
import { mayHoldPushSubscription } from '../utils/webPush';
import { ACCESS_TOKEN_KEY, REFRESH_TOKEN_KEY } from '../utils/authTokens';
import { leavePage } from '../utils/leavePage';
import {
  clearLoginProvider,
  takeIdpLogoutUrl,
  type PasswordFormMode,
  type SsoProvider,
} from '../utils/ssoLogin';
import type { User, LoginResponse } from '../types/api';
// Value import, not `import type`: `SecondFactorRequired` is a class that is
// thrown at runtime.
import { SecondFactorRequired } from '../types/api';

// Auth user with permissions
export interface AuthUser extends User {
  permissions?: string[];
}

// Context value type
export interface AuthContextValue {
  user: AuthUser | null;
  loading: boolean;
  authEnabled: boolean;
  allowRegistration: boolean;
  /** Usable redirect providers (login-page buttons); [] when SSO is off. */
  ssoProviders: SsoProvider[];
  /** Whether the password form is shown directly or behind a link. */
  passwordForm: PasswordFormMode;
  isAuthenticated: boolean;
  features: Record<string, boolean>;
  isFeatureEnabled: (feature: string) => boolean;
  login: (username: string, password: string) => Promise<LoginResponse>;
  logout: () => void;
  register: (username: string, password: string, email?: string | null) => Promise<User>;
  changePassword: (currentPassword: string, newPassword: string) => Promise<{ message: string }>;
  fetchUser: () => Promise<AuthUser | null>;
  hasPermission: (permission: string) => boolean;
  hasAnyPermission: (permissions: string[]) => boolean;
  isAdmin: () => boolean;
  getAccessToken: () => string | null;
}

const AuthContext = createContext<AuthContextValue | null>(null);

/**
 * True when a failed auth call says nothing about the session: no response
 * (network), a 5xx (503 = the backend cannot verify right now, e.g. Redis down),
 * 429 or 408. Only an answer the server RULED on (401, 403, any other 4xx) ends
 * the session — dropping it on an outage logged every user out (#1797).
 */
export function isTransientAuthFailure(error: unknown): boolean {
  const status =
    error && typeof error === 'object' && 'response' in error
      ? (error as { response?: { status?: number } }).response?.status
      : undefined;
  if (status === undefined) return true;
  return status >= 500 || status === 429 || status === 408;
}

/** Outcome of a refresh attempt: only `rejected` means the session is over. */
type RefreshOutcome = 'refreshed' | 'rejected' | 'unavailable';

interface AuthProviderProps {
  children: ReactNode;
}

export function AuthProvider({ children }: AuthProviderProps) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [loading, setLoading] = useState(true);
  const [authEnabled, setAuthEnabled] = useState(false);
  const [allowRegistration, setAllowRegistration] = useState(false);
  const [ssoProviders, setSsoProviders] = useState<SsoProvider[]>([]);
  const [passwordForm, setPasswordForm] = useState<PasswordFormMode>('visible');
  // logout() is memoized; it reads the provider list through a ref.
  const ssoProvidersRef = useRef<SsoProvider[]>([]);
  const [features, setFeatures] = useState<Record<string, boolean>>({});
  // HttpOnly-cookie session mode (JWT cookie migration), learned from
  // /api/auth/status. A ref (not state) so fetchUser/refresh — defined below and
  // memoized — read the current value without re-creating on every render. When
  // on, "logged in?" is discovered via /me (the cookie isn't JS-readable) and
  // refresh relies on the HttpOnly refresh cookie; off → legacy localStorage gates.
  const cookieAuthRef = useRef(false);

  // Cached query data belongs to the account it was loaded for (#1744). Every
  // way a session ends or changes hands goes through `applyUser`, which empties
  // the cache whenever the identity moves AWAY from a signed-in user: sign-out,
  // an expired session, another account on the same tab. The first sign-in and
  // a re-read of the same user keep it.
  //
  // Emptied BEFORE the state changes, not in an effect: `clear()` tells no
  // observer, so a component that stays mounted across a direct user change
  // would otherwise render, and stay attached to, the previous account's data.
  const signedInIdRef = useRef<number | null>(null);
  const applyUser = useCallback((next: AuthUser | null) => {
    const nextId = next?.id ?? null;
    if (signedInIdRef.current !== null && signedInIdRef.current !== nextId) {
      queryClient.clear();
    }
    signedInIdRef.current = nextId;
    setUser(next);
  }, []);

  // Get stored tokens
  const getAccessToken = useCallback(() => localStorage.getItem(ACCESS_TOKEN_KEY), []);
  const getRefreshToken = useCallback(() => localStorage.getItem(REFRESH_TOKEN_KEY), []);

  // Store tokens
  const setTokens = useCallback((accessToken?: string, refreshToken?: string) => {
    // Cookie mode: NEITHER token is persisted to localStorage — the session
    // lives entirely in the HttpOnly cookies, so an XSS has nothing to steal.
    // (The voice WS now fetches its own short-lived scope:"voice" faucet token,
    // so it no longer needs the access token here; the SPA's own requests use the
    // cookie; the Reva fragment path writes its own token independently.)
    // Flag off (legacy / rollback) → persist both as before.
    if (cookieAuthRef.current) {
      return;
    }
    if (accessToken) {
      localStorage.setItem(ACCESS_TOKEN_KEY, accessToken);
    }
    if (refreshToken) {
      localStorage.setItem(REFRESH_TOKEN_KEY, refreshToken);
    }
  }, []);

  // Clear tokens
  const clearTokens = useCallback(() => {
    localStorage.removeItem(ACCESS_TOKEN_KEY);
    localStorage.removeItem(REFRESH_TOKEN_KEY);
  }, []);

  // Check if user has a specific permission
  const hasPermission = useCallback((permission: string): boolean => {
    if (!user) return false;
    if (!authEnabled) return true; // Auth disabled = full access
    return user.permissions?.includes(permission) || user.permissions?.includes('admin') || false;
  }, [user, authEnabled]);

  // Check if user has any of the specified permissions
  const hasAnyPermission = useCallback((permissions: string[]): boolean => {
    if (!user) return false;
    if (!authEnabled) return true;
    if (user.permissions?.includes('admin')) return true;
    return permissions.some(p => user.permissions?.includes(p));
  }, [user, authEnabled]);

  // Check if user is admin
  const isAdmin = useCallback((): boolean => {
    return hasPermission('admin');
  }, [hasPermission]);

  // Check if a feature is enabled (default true if unknown)
  const isFeatureEnabled = useCallback((feature: string): boolean => {
    return features[feature] !== false;
  }, [features]);

  // Refresh access token
  const tryRefresh = useCallback(async (): Promise<RefreshOutcome> => {
    const refreshToken = getRefreshToken();
    // Cookie mode: no localStorage refresh token, but the HttpOnly refresh cookie
    // rides the request (backend dual-reads). Legacy mode: bail early without a
    // token (byte-identical to before).
    if (!refreshToken && !cookieAuthRef.current) return 'rejected';

    try {
      // No body in cookie mode (send undefined, NOT {}): a present `{}` would
      // 422 at FastAPI validation before the handler reads the refresh cookie.
      const response = await apiClient.post(
        '/api/auth/refresh',
        refreshToken ? { refresh_token: refreshToken } : undefined
      );
      setTokens(response.data.access_token, response.data.refresh_token);
      return 'refreshed';
    } catch (error: unknown) {
      // Not refreshed, but the session is only over when the server said so.
      if (isTransientAuthFailure(error)) return 'unavailable';
      clearTokens();
      applyUser(null);
      // The session is over; its provider marker must not steer the IdP logout
      // of whoever signs in next on this browser.
      clearLoginProvider();
      // Web Push (#79): a session that ends without a logout gives the
      // device's subscription back as well -- see `releasePushOnSessionEnd`.
      releasePushOnSessionEnd();
      return 'rejected';
    }
  }, [getRefreshToken, setTokens, clearTokens, applyUser]);

  const refreshAccessToken = useCallback(
    async (): Promise<boolean> => (await tryRefresh()) === 'refreshed',
    [tryRefresh],
  );

  // Fetch current user info
  const fetchUser = useCallback(async (): Promise<AuthUser | null> => {
    // Cookie mode: the session lives in an HttpOnly cookie JS can't read, so we
    // must ASK /me rather than gate on a localStorage token. Legacy mode: keep
    // the token-present short-circuit (no wasted /me on the logged-out login page).
    const token = getAccessToken();
    if (!token && !cookieAuthRef.current) {
      applyUser(null);
      // The token is gone (cleared elsewhere, another tab): no session, so no
      // subscription either.
      releasePushOnSessionEnd();
      return null;
    }

    try {
      // No explicit Authorization header: the axios interceptor attaches the
      // localStorage Bearer if present, else the cookie carries auth.
      const response = await apiClient.get('/api/auth/me');
      applyUser(response.data);
      // A subscription another account made in this browser is released.
      if (typeof response.data?.id === 'number') notePushSessionUser(response.data.id);
      return response.data;
    } catch (error: unknown) {
      // Outage, not a verdict: keep whatever session state we have (#1797).
      if (isTransientAuthFailure(error)) return null;
      // Token might be expired, try to refresh
      const axiosError = error as { response?: { status?: number } };
      if (axiosError.response?.status === 401) {
        const outcome = await tryRefresh();
        if (outcome === 'refreshed') {
          return fetchUser();
        }
        // The refresh could not run: the session may well be valid.
        if (outcome === 'unavailable') return null;
      }
      clearTokens();
      applyUser(null);
      releasePushOnSessionEnd();
      return null;
    }
  }, [getAccessToken, clearTokens, tryRefresh, applyUser]);

  // Login
  const login = useCallback(async (username: string, password: string): Promise<LoginResponse> => {
    // A password login does not begin at an IdP: no IdP logout for it later.
    clearLoginProvider();
    const formData = new URLSearchParams();
    formData.append('username', username);
    formData.append('password', password);

    const response = await apiClient.post('/api/auth/login', formData, {
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' }
    });

    // 🛑 Do NOT set tokens blindly. For an account with
    // `voice_second_factor_enabled`
    // `/auth/login` deliberately returns no tokens but a ticket for
    // `POST /api/auth/voice`. Without this branch `setTokens(undefined,
    // undefined)` would run here -- the UI would believe it is signed in and
    // every follow-up request would come back unauthenticated.
    if (response.data?.second_factor) {
      throw new SecondFactorRequired(
        response.data.second_factor,
        response.data.second_factor_ticket ?? '',
      );
    }

    setTokens(response.data.access_token, response.data.refresh_token);
    await fetchUser();
    return response.data;
  }, [setTokens, fetchUser]);

  // Register
  const register = useCallback(async (username: string, password: string, email: string | null = null): Promise<User> => {
    const response = await apiClient.post('/api/auth/register', {
      username,
      password,
      email
    });
    return response.data;
  }, []);

  // Logout
  const logout = useCallback(() => {
    // Security audit H4: tell the backend to REVOKE this session's tokens (both
    // the access token AND the refresh token in the body) so they can't be
    // replayed after logout. The Authorization header is attached EXPLICITLY
    // here: the axios request interceptor reads localStorage asynchronously, so
    // if we relied on it the clearTokens() below (synchronous) would wipe the
    // access token before the interceptor runs → the POST would ship
    // unauthenticated → 401 → nothing revoked. clearTokens() moves into
    // .finally() so it runs only after the request has been dispatched.
    const accessToken = getAccessToken();
    const refreshToken = getRefreshToken();
    // A session that began at an IdP with an end-session endpoint ends there
    // too, AFTER renfield's own revoke (navigating away earlier would abort it).
    // The IdP asks the person to confirm; no token travels in that URL.
    const idpLogoutUrl = takeIdpLogoutUrl(ssoProvidersRef.current);
    applyUser(null);
    const authHeaders = accessToken ? { Authorization: `Bearer ${accessToken}` } : undefined;
    const revokeSession = () => {
      void apiClient
        .post(
          '/api/auth/logout',
          refreshToken ? { refresh_token: refreshToken } : {},
          authHeaders ? { headers: authHeaders } : undefined,
        )
        .catch(() => {
          /* already logging out locally; a failed revoke is retried on next login churn */
        })
        .finally(() => {
          clearTokens();
          if (idpLogoutUrl) leavePage(idpLogoutUrl);
        });
    };
    // Web Push (#79): a browser that holds a subscription gives it back BEFORE
    // the session is revoked (the removal needs the session) -- otherwise this
    // device kept announcing "new notification" for an account that has logged
    // out. The check is synchronous and false wherever push was never switched
    // on, so that logout is the single call it always was.
    if (mayHoldPushSubscription()) {
      void releasePushOnLogout(authHeaders).finally(revokeSession);
    } else {
      revokeSession();
    }
  }, [clearTokens, getAccessToken, getRefreshToken, applyUser]);

  // Change password
  const changePassword = useCallback(async (currentPassword: string, newPassword: string): Promise<{ message: string }> => {
    // Attach the localStorage Bearer only if present (legacy); in cookie mode
    // there is no JS-readable token and the HttpOnly cookie carries auth — don't
    // send a literal "Bearer null" header (mirrors logout).
    const token = getAccessToken();
    const response = await apiClient.post('/api/auth/change-password', {
      current_password: currentPassword,
      new_password: newPassword
    }, token ? { headers: { Authorization: `Bearer ${token}` } } : undefined);
    // Security audit H3: the backend bumps the user's token_epoch on a password
    // change (revoking every OTHER outstanding session) and returns a fresh token
    // pair carrying the new epoch. Store them so THIS device stays logged in;
    // without this our now-stale current tokens would 401 on the next request.
    if (response.data?.access_token) {
      setTokens(response.data.access_token, response.data.refresh_token);
    }
    return response.data;
  }, [getAccessToken, setTokens]);

  // Check auth status on mount
  // A forced rotation flagged DURING the session shows up only as 403s. Re-read
  // /auth/me so `must_change_password` reaches the user object and
  // ProtectedRoute sends them to the change-password screen.
  //
  // Only while auth is ON. With auth off the provider installs a pseudo-admin
  // user, and `fetchUser()` wouldshort-circuit to applyUser(null) — every
  // permission-gated affordance would vanish until a page reload, for an event
  // that on an auth-off instance can only be a false positive anyway.
  //
  // De-duplicated while a read is in flight: on a reload every query 403s at
  // once, and one /auth/me per 403 would re-render every consumer N times.
  const rotationCheckRef = useRef(false);
  useEffect(() => {
    if (!authEnabled) return undefined;
    const onRequired = (): void => {
      if (rotationCheckRef.current || user?.must_change_password) return;
      rotationCheckRef.current = true;
      void fetchUser().finally(() => { rotationCheckRef.current = false; });
    };
    window.addEventListener(PASSWORD_CHANGE_REQUIRED_EVENT, onRequired);
    return () => window.removeEventListener(PASSWORD_CHANGE_REQUIRED_EVENT, onRequired);
  }, [authEnabled, fetchUser, user?.must_change_password]);

  useEffect(() => {
    const checkAuthStatus = async () => {
      try {
        const response = await apiClient.get('/api/auth/status');
        setAuthEnabled(response.data.auth_enabled);
        setAllowRegistration(response.data.allow_registration);
        const providers: SsoProvider[] = Array.isArray(response.data.sso_providers)
          ? response.data.sso_providers
          : [];
        ssoProvidersRef.current = providers;
        setSsoProviders(providers);
        setPasswordForm(
          response.data.password_form === 'collapsed' && providers.length > 0
            ? 'collapsed'
            : 'visible',
        );
        setFeatures(response.data.features || {});
        cookieAuthRef.current = !!response.data.auth_cookie_enabled;

        if (response.data.auth_enabled) {
          await fetchUser();
        } else {
          // Auth disabled - create a pseudo-admin user for UI purposes
          applyUser({
            id: 0,
            username: 'anonymous',
            role: { id: 0, name: 'Admin', permissions: ['admin'], created_at: '', updated_at: '' },
            permissions: ['admin'],
            is_active: true,
            role_id: 0,
            created_at: '',
            updated_at: ''
          });
        }
      } catch (error) {
        console.error('Failed to check auth status:', error);
      } finally {
        setLoading(false);
      }
    };

    checkAuthStatus();
  }, [fetchUser, applyUser]);

  // Setup axios interceptor for auth header
  // NOTE: the request interceptor that attaches the access token now lives at
  // module scope in utils/axios.ts, so it is registered before any component
  // mounts and cannot race the app's first authenticated queries. (It used to
  // be registered here in a useEffect, which children's query effects could
  // beat → 401 → feature flags cached false on auth-on instances.)

  // Setup response interceptor for token refresh
  useEffect(() => {
    const interceptor = apiClient.interceptors.response.use(
      (response) => response,
      async (error) => {
        const originalRequest = error.config;

        // Never attempt refresh-on-401 for the refresh endpoint itself: a 401
        // from /api/auth/refresh (logged out / expired refresh cookie) would
        // otherwise recurse into another refresh POST on every 401 until the
        // auth rate-limiter 429s — which then blocks the user's legitimate login.
        const isRefreshCall = (originalRequest?.url || '').includes('/api/auth/refresh');

        if (error.response?.status === 401 && !originalRequest._retry && authEnabled && !isRefreshCall) {
          originalRequest._retry = true;
          const refreshed = await refreshAccessToken();
          if (refreshed) {
            // Legacy: re-attach the fresh Bearer. Cookie mode: the Set-Cookie
            // from /refresh already re-armed the session; don't set "Bearer null".
            const fresh = getAccessToken();
            if (fresh) {
              originalRequest.headers.Authorization = `Bearer ${fresh}`;
            }
            return apiClient(originalRequest);
          }
        }

        return Promise.reject(error);
      }
    );

    return () => {
      apiClient.interceptors.response.eject(interceptor);
    };
  }, [authEnabled, refreshAccessToken, getAccessToken]);

  const value: AuthContextValue = {
    user,
    loading,
    authEnabled,
    allowRegistration,
    ssoProviders,
    passwordForm,
    isAuthenticated: !!user,
    features,
    isFeatureEnabled,
    login,
    logout,
    register,
    changePassword,
    fetchUser,
    hasPermission,
    hasAnyPermission,
    isAdmin,
    getAccessToken
  };

  return (
    <AuthContext.Provider value={value}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
}

export default AuthContext;
