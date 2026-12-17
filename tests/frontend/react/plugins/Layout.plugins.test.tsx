/**
 * Plugin pages in the shell's sidebar (issue #1742): `Layout` shows one entry
 * per manifest item the user may see, and nothing at all for an empty manifest.
 *
 * The widgets in the header have their own tests and their own network
 * traffic; they are replaced by stubs so that this file is about navigation.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, within } from '@testing-library/react';

import { renderWithRouter } from '../test-utils';
import Layout from '../../../../src/frontend/src/components/Layout';
import { useAuth } from '../../../../src/frontend/src/context/AuthContext';
import * as wiring from '../../../../src/frontend/src/plugins/PluginWiring';
import { usePluginUi } from '../../../../src/frontend/src/plugins/usePluginUi';
import type { PluginUiEntry } from '../../../../src/frontend/src/plugins/types';
import { buildAuth, buildEntry } from './fixtures';

vi.mock('../../../../src/frontend/src/context/AuthContext', () => ({
  useAuth: vi.fn(),
}));
vi.mock('../../../../src/frontend/src/plugins/usePluginUi', () => ({
  usePluginUi: vi.fn(),
}));
vi.mock('../../../../src/frontend/src/components/DeviceStatus', () => ({ default: () => null }));
vi.mock('../../../../src/frontend/src/components/ThemeToggle', () => ({ default: () => null }));
vi.mock('../../../../src/frontend/src/components/LanguageSwitcher', () => ({ default: () => null }));
vi.mock('../../../../src/frontend/src/components/NotificationToast', () => ({ default: () => null }));
vi.mock('../../../../src/frontend/src/components/ScanJobToast', () => ({ default: () => null }));
vi.mock('../../../../src/frontend/src/components/NotificationBell', () => ({ default: () => null }));
vi.mock('../../../../src/frontend/src/hooks/useOpenPushedNotification', () => ({
  useOpenPushedNotification: () => {},
}));
vi.mock('../../../../src/frontend/src/api/resources/skills', () => ({
  useDraftCountQuery: () => ({ data: 0 }),
}));
vi.mock('../../../../src/frontend/src/api/resources/wissensbasis', () => ({
  useWissensbasisAvailable: () => false,
}));

const mockedUseAuth = vi.mocked(useAuth);
const mockedPluginUi = vi.mocked(usePluginUi);

/** What the hook reports for these manifest entries: with the wiring, or nothing at all. */
function withEntries(entries: PluginUiEntry[]) {
  const retry = vi.fn();
  mockedPluginUi.mockReturnValue(
    entries.length > 0 ? { entries, wiring, pending: null, retry } : { entries: [], wiring: null, pending: null, retry },
  );
}

function renderLayout(route = '/') {
  renderWithRouter(
    <Layout>
      <div>page content</div>
    </Layout>,
    { route },
  );
  return screen.getByRole('dialog', { name: 'Hauptnavigation' });
}

/** hrefs of all sidebar links, in order. */
function sidebarLinks(sidebar: HTMLElement): string[] {
  return within(sidebar)
    .getAllByRole('link')
    .map((link) => link.getAttribute('href') ?? '');
}

describe('Layout: plugin navigation entries', () => {
  beforeEach(() => {
    mockedUseAuth.mockReturnValue(buildAuth());
    withEntries([]);
  });

  it('shows no plugin entry for an empty manifest', () => {
    const sidebar = renderLayout();

    expect(sidebarLinks(sidebar).filter((href) => href.startsWith('/plugins/'))).toEqual([]);
    // Negative control for the selector: the shell's own entries are found.
    expect(sidebarLinks(sidebar)).toContain('/tasks');
  });

  it('shows the entry of a plugin page with its label from the manifest', () => {
    withEntries([buildEntry()]);
    const sidebar = renderLayout();

    const link = within(sidebar).getByRole('link', { name: 'Beispiel-Erweiterung' });
    expect(link).toHaveAttribute('href', '/plugins/sample');
    expect(link).not.toHaveAttribute('aria-current');
  });

  it('leaves the shell\'s own entries untouched when a plugin entry is added', () => {
    const without = sidebarLinks(renderLayout());
    document.body.innerHTML = '';

    withEntries([buildEntry()]);
    const withPlugin = sidebarLinks(renderLayout());

    expect(withPlugin.filter((href) => href !== '/plugins/sample')).toEqual(without);
    expect(withPlugin).toContain('/plugins/sample');
  });

  it('hides the entry from a user without its permission', () => {
    withEntries([buildEntry()]);
    mockedUseAuth.mockReturnValue(buildAuth({ hasPermission: () => false, hasAnyPermission: () => false }));
    const sidebar = renderLayout();

    expect(within(sidebar).queryByRole('link', { name: 'Beispiel-Erweiterung' })).not.toBeInTheDocument();
    expect(sidebarLinks(sidebar)).toContain('/tasks');
  });

  it('shows an entry without a permission to every signed-in user', () => {
    withEntries([buildEntry({ permission: null })]);
    mockedUseAuth.mockReturnValue(buildAuth({ hasPermission: () => false, hasAnyPermission: () => false }));
    const sidebar = renderLayout();

    expect(within(sidebar).getByRole('link', { name: 'Beispiel-Erweiterung' })).toBeInTheDocument();
  });

  it('marks the entry as current on the plugin\'s route and on every path below it', () => {
    withEntries([buildEntry()]);

    let sidebar = renderLayout('/plugins/sample');
    expect(within(sidebar).getByRole('link', { name: 'Beispiel-Erweiterung' })).toHaveAttribute('aria-current', 'page');
    document.body.innerHTML = '';

    sidebar = renderLayout('/plugins/sample/unit/3');
    expect(within(sidebar).getByRole('link', { name: 'Beispiel-Erweiterung' })).toHaveAttribute('aria-current', 'page');
    document.body.innerHTML = '';

    // A path that merely starts with the same characters is another page.
    sidebar = renderLayout('/plugins/sample-other');
    expect(within(sidebar).getByRole('link', { name: 'Beispiel-Erweiterung' })).not.toHaveAttribute('aria-current');
  });

  it('puts an admin-section entry below the admin heading, not into the main list', () => {
    mockedUseAuth.mockReturnValue(buildAuth({ hasPermission: () => true, hasAnyPermission: () => true, isAdmin: () => true }));
    withEntries([
      buildEntry({ nav: { label: { de: 'Erweiterungs-Verwaltung' }, icon: 'wallet', section: 'admin' } }),
    ]);
    const sidebar = renderLayout();

    const links = sidebarLinks(sidebar);
    // The admin list follows the main list; /settings/account is the last
    // main entry, /admin/users an admin entry.
    expect(links.indexOf('/plugins/sample')).toBeGreaterThan(links.indexOf('/admin/users'));
    expect(links.indexOf('/plugins/sample')).toBeGreaterThan(links.indexOf('/settings/account'));
  });
});
