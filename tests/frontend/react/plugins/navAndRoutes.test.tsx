/**
 * Plugin pages in the shell's navigation and routing (issue #1742).
 *
 * The promise under test: an empty manifest contributes nothing -- no
 * navigation entry, no route -- and an entry is gated by its permission
 * exactly like the shell's own pages.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { Component, useState } from 'react';
import type { ReactNode } from 'react';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Link, MemoryRouter, Route, Routes } from 'react-router';
import { I18nextProvider } from 'react-i18next';
import { Puzzle, Receipt } from 'lucide-react';

import i18n from '../../../../src/frontend/src/i18n';
import { pluginNavItems, pluginNavLabel } from '../../../../src/frontend/src/plugins/nav';
import { pluginRoutes } from '../../../../src/frontend/src/plugins/routes';
import { resolvePluginIcon } from '../../../../src/frontend/src/plugins/icons';
import { useAuth } from '../../../../src/frontend/src/context/AuthContext';
import type { PluginUiEntry } from '../../../../src/frontend/src/plugins/types';
import { buildAuth, buildEntry } from './fixtures';

vi.mock('../../../../src/frontend/src/context/AuthContext', () => ({
  useAuth: vi.fn(),
}));

// The page itself is covered by PluginPage.test.tsx; here only its place in
// the route tree matters. Like the real page, the stand-in holds state: it
// remembers the plugin it was first mounted for.
vi.mock('../../../../src/frontend/src/plugins/PluginPage', () => ({
  default: function PluginPageStub({ entry }: { entry: PluginUiEntry }) {
    const [mountedFor] = useState(entry.id);
    // A defect of the shell's own page, as opposed to a chunk that failed to load.
    if (entry.id === 'broken-shell') throw new Error('PluginPage is broken');
    return (
      <div data-testid="plugin-page" data-mounted-for={mountedFor}>
        {entry.id}
      </div>
    );
  },
}));

const mockedUseAuth = vi.mocked(useAuth);

describe('pluginNavItems', () => {
  it('yields nothing for an empty manifest', () => {
    expect(pluginNavItems([], 'main', 'de')).toEqual([]);
    expect(pluginNavItems([], 'admin', 'de')).toEqual([]);
  });

  it('turns an entry into a navigation item of its section', () => {
    const items = pluginNavItems([buildEntry()], 'main', 'de');
    expect(items).toEqual([
      {
        name: 'Beispiel-Erweiterung',
        href: '/plugins/sample',
        icon: Puzzle,
        permission: ['plugins.sample'],
        matchPrefix: true,
      },
    ]);
    // Negative control: the same entry is not in the other section.
    expect(pluginNavItems([buildEntry()], 'admin', 'de')).toEqual([]);
  });

  it('puts an admin entry into the admin section only', () => {
    const entry = buildEntry({ nav: { label: { de: 'Verwaltung' }, icon: null, section: 'admin' } });
    expect(pluginNavItems([entry], 'admin', 'de').map((item) => item.name)).toEqual(['Verwaltung']);
    expect(pluginNavItems([entry], 'main', 'de')).toEqual([]);
  });

  it('carries no permission for an entry open to every signed-in user', () => {
    const [item] = pluginNavItems([buildEntry({ permission: null })], 'main', 'de');
    expect(item).not.toHaveProperty('permission');
  });
});

describe('pluginNavLabel', () => {
  const labels = { de: 'Beispiel', en: 'Sample' };

  it('uses the UI language', () => {
    expect(pluginNavLabel(labels, 'en')).toBe('Sample');
    expect(pluginNavLabel(labels, 'de')).toBe('Beispiel');
  });

  it('uses the base language of a regional variant', () => {
    expect(pluginNavLabel(labels, 'en-GB')).toBe('Sample');
  });

  it('falls back to German, then English, then whatever exists', () => {
    expect(pluginNavLabel(labels, 'fr')).toBe('Beispiel');
    expect(pluginNavLabel({ en: 'Sample', it: 'Esempio' }, 'fr')).toBe('Sample');
    expect(pluginNavLabel({ it: 'Esempio' }, 'fr')).toBe('Esempio');
    expect(pluginNavLabel({}, 'fr')).toBe('');
  });
});

describe('resolvePluginIcon', () => {
  it('maps an allowlisted name to its icon', () => {
    expect(resolvePluginIcon('receipt')).toBe(Receipt);
  });

  it.each([null, 'no-such-icon', 'constructor', 'toString', '__proto__'])(
    'falls back to the default icon for %j',
    (name) => {
      expect(resolvePluginIcon(name)).toBe(Puzzle);
    },
  );
});

describe('pluginRoutes', () => {
  function renderAt(path: string, entries: PluginUiEntry[]) {
    return render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/tasks" element={<div data-testid="tasks-page" />} />
            {pluginRoutes(entries)}
            <Route path="*" element={<div data-testid="no-route" />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );
  }

  beforeEach(async () => {
    mockedUseAuth.mockReturnValue(buildAuth());
    // German is the production default; the assertions below read German text.
    await i18n.changeLanguage('de');
  });

  it('contributes no route for an empty manifest', async () => {
    expect(pluginRoutes([])).toEqual([]);
    renderAt('/plugins/sample', []);
    expect(await screen.findByTestId('no-route')).toBeInTheDocument();
    expect(screen.queryByTestId('plugin-page')).not.toBeInTheDocument();
  });

  it('mounts the plugin page at its route', async () => {
    renderAt('/plugins/sample', [buildEntry()]);
    expect(await screen.findByTestId('plugin-page')).toHaveTextContent('sample');
    expect(screen.queryByTestId('no-route')).not.toBeInTheDocument();
  });

  it('hands every path below the route to the plugin', async () => {
    renderAt('/plugins/sample/unit/3', [buildEntry()]);
    expect(await screen.findByTestId('plugin-page')).toHaveTextContent('sample');
  });

  it('does not claim another plugin\'s path or a shell route', async () => {
    const { unmount } = renderAt('/plugins/other', [buildEntry()]);
    expect(await screen.findByTestId('no-route')).toBeInTheDocument();
    unmount();

    renderAt('/tasks', [buildEntry()]);
    expect(await screen.findByTestId('tasks-page')).toBeInTheDocument();
    expect(screen.queryByTestId('plugin-page')).not.toBeInTheDocument();
  });

  it('routes each plugin to its own page', async () => {
    const other = buildEntry({ id: 'other', entry: '/api/plugins/other/ui/p.js', css: null, route: '/plugins/other' });
    renderAt('/plugins/other', [buildEntry(), other]);
    expect(await screen.findByTestId('plugin-page')).toHaveTextContent('other');
  });

  it('mounts a fresh page when the user goes from one plugin to another', async () => {
    const user = userEvent.setup();
    const other = buildEntry({ id: 'other', entry: '/api/plugins/other/ui/p.js', css: null, route: '/plugins/other' });
    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/plugins/sample']}>
          <Link to="/plugins/other">to other</Link>
          <Link to="/plugins/sample/unit/3">to sample detail</Link>
          <Routes>{pluginRoutes([buildEntry(), other])}</Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );
    const samplePage = await screen.findByTestId('plugin-page');
    expect(samplePage).toHaveAttribute('data-mounted-for', 'sample');

    // Negative control: moving inside one plugin keeps its page (and its state).
    await user.click(screen.getByRole('link', { name: 'to sample detail' }));
    expect(screen.getByTestId('plugin-page')).toBe(samplePage);

    await user.click(screen.getByRole('link', { name: 'to other' }));
    const otherPage = await screen.findByTestId('plugin-page');
    expect(otherPage).toHaveTextContent('other');
    // Not the first plugin's page instance re-used with a new entry.
    expect(otherPage).toHaveAttribute('data-mounted-for', 'other');
  });

  it('passes an error that is not a failed chunk on to the boundary above', async () => {
    // The route's own boundary exists for ONE failure: the loader chunk that
    // could not be fetched. Anything else is not answered with "reload".
    class Outer extends Component<{ children: ReactNode }, { message: string | null }> {
      state = { message: null as string | null };
      static getDerivedStateFromError(error: Error) {
        return { message: error.message };
      }
      render() {
        return this.state.message ? <div data-testid="outer-boundary">{this.state.message}</div> : this.props.children;
      }
    }
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    const broken = buildEntry({ id: 'broken-shell', entry: '/api/plugins/broken-shell/ui/p.js', css: null, route: '/plugins/broken-shell' });
    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/plugins/broken-shell']}>
          <Outer>
            <Routes>{pluginRoutes([broken])}</Routes>
          </Outer>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByTestId('outer-boundary')).toHaveTextContent('PluginPage is broken');
    expect(screen.queryByRole('button', { name: 'Oberfläche neu laden' })).not.toBeInTheDocument();
    error.mockRestore();
  });

  it('refuses a user without the entry\'s permission', async () => {
    mockedUseAuth.mockReturnValue(
      buildAuth({ hasPermission: () => false, hasAnyPermission: () => false }),
    );
    renderAt('/plugins/sample', [buildEntry()]);

    expect(await screen.findByText('Zugriff verweigert')).toBeInTheDocument();
    expect(screen.queryByTestId('plugin-page')).not.toBeInTheDocument();
  });

  it('admits any signed-in user to an entry without a permission', async () => {
    mockedUseAuth.mockReturnValue(
      buildAuth({ hasPermission: () => false, hasAnyPermission: () => false }),
    );
    renderAt('/plugins/sample', [buildEntry({ permission: null })]);

    expect(await screen.findByTestId('plugin-page')).toBeInTheDocument();
  });

  it('sends a signed-out visitor to the login page', async () => {
    mockedUseAuth.mockReturnValue(buildAuth({ user: null, isAuthenticated: false }));
    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/plugins/sample']}>
          <Routes>
            <Route path="/login" element={<div data-testid="login-page" />} />
            {pluginRoutes([buildEntry()])}
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByTestId('login-page')).toBeInTheDocument();
    expect(screen.queryByTestId('plugin-page')).not.toBeInTheDocument();
  });
});
