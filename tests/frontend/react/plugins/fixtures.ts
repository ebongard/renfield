/**
 * Shared fixtures for the plugin-page tests: a valid manifest entry and an
 * auth value, both overridable per test.
 */
import { vi } from 'vitest';

import type { useAuth } from '../../../../src/frontend/src/context/AuthContext';
import type { PluginUiEntry } from '../../../../src/frontend/src/plugins/types';

export type AuthValue = ReturnType<typeof useAuth>;

export function buildEntry(overrides: Partial<PluginUiEntry> = {}): PluginUiEntry {
  return {
    id: 'sample',
    version: '0.1.0',
    api_version: 1,
    entry: '/api/plugins/sample/ui/plugin-abc123.js',
    css: '/api/plugins/sample/ui/plugin-abc123.css',
    route: '/plugins/sample',
    nav: { label: { de: 'Beispiel-Erweiterung', en: 'Sample extension' }, icon: 'puzzle', section: 'main' },
    permission: 'plugins.sample',
    ...overrides,
  };
}

/** The wire form of an entry, as the backend sends it. */
export function buildRawEntry(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return { ...buildEntry(), ...overrides };
}

export function buildAuth(overrides: Partial<AuthValue> = {}): AuthValue {
  return {
    user: {
      id: 7,
      username: 'kim.brandis',
      is_active: true,
      role_id: 2,
      permissions: ['plugins.sample'],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    },
    loading: false,
    authEnabled: true,
    allowRegistration: false,
    ssoProviders: [],
    passwordForm: 'visible',
    isAuthenticated: true,
    features: {},
    isFeatureEnabled: () => true,
    login: vi.fn(),
    logout: vi.fn(),
    register: vi.fn(),
    changePassword: vi.fn(),
    fetchUser: vi.fn(),
    hasPermission: (permission: string) => permission === 'plugins.sample',
    hasAnyPermission: (permissions: string[]) => permissions.includes('plugins.sample'),
    isAdmin: () => false,
    getAccessToken: () => null,
    ...overrides,
  };
}
