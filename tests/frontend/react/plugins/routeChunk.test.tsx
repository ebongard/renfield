/**
 * A plugin route whose loader chunk cannot be fetched (issue #1742).
 *
 * The shell's own chunk `PluginPage-*.js` is deliberately not precached. A tab
 * that was open during a frontend rollout asks for a chunk name the server no
 * longer has; `React.lazy` remembers the rejection, so nothing short of a
 * reload recovers. The route must say so INSIDE the layout -- not let the
 * error reach the app-wide boundary, which replaces the whole shell.
 *
 * Here the chunk's import rejects: the module factory below throws, which is
 * what `import('./PluginPage')` turns into a rejected promise.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { Component } from 'react';
import type { ReactNode } from 'react';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Link, MemoryRouter, Route, Routes } from 'react-router';
import { I18nextProvider } from 'react-i18next';

import i18n from '../../../../src/frontend/src/i18n';
import { PluginChunkError, pluginRoutes } from '../../../../src/frontend/src/plugins/routes';
import { reloadShell } from '../../../../src/frontend/src/plugins/reload';
import { useAuth } from '../../../../src/frontend/src/context/AuthContext';
import { buildAuth, buildEntry } from './fixtures';

vi.mock('../../../../src/frontend/src/context/AuthContext', () => ({
  useAuth: vi.fn(),
}));
vi.mock('../../../../src/frontend/src/plugins/reload', () => ({
  reloadShell: vi.fn(() => Promise.resolve()),
}));
vi.mock('../../../../src/frontend/src/plugins/PluginPage', () => {
  throw new TypeError('Failed to fetch dynamically imported module: /assets/PluginPage-old.js');
});

/** Stands in for the app-wide boundary above the layout. */
class AppBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? <div data-testid="app-boundary">whole shell replaced</div> : this.props.children;
  }
}

function renderShell(path: string) {
  return render(
    <I18nextProvider i18n={i18n}>
      <MemoryRouter initialEntries={[path]}>
        <AppBoundary>
          <div data-testid="layout">
            <Link to="/tasks">to tasks</Link>
            <Link to="/plugins/sample">to plugin</Link>
            <Routes>
              <Route path="/tasks" element={<div data-testid="tasks-page" />} />
              {pluginRoutes([buildEntry()])}
            </Routes>
          </div>
        </AppBoundary>
      </MemoryRouter>
    </I18nextProvider>,
  );
}

describe('plugin route: the loader chunk cannot be fetched', () => {
  let consoleError: ReturnType<typeof vi.spyOn>;

  beforeEach(async () => {
    vi.mocked(useAuth).mockReturnValue(buildAuth());
    vi.mocked(reloadShell).mockClear();
    consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    await i18n.changeLanguage('de');
  });

  afterEach(() => {
    consoleError.mockRestore();
  });

  it('explains inside the layout that a reload is needed, and offers it', async () => {
    const user = userEvent.setup();
    renderShell('/plugins/sample');

    const notice = await screen.findByRole('alert');
    expect(notice).toHaveTextContent('Neu laden erforderlich');
    expect(notice).toHaveTextContent('Lade die Oberfläche neu');
    // The shell around the route is still there ...
    expect(screen.getByTestId('layout')).toContainElement(notice);
    // ... and the app-wide boundary was not reached.
    expect(screen.queryByTestId('app-boundary')).not.toBeInTheDocument();

    expect(reloadShell).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Oberfläche neu laden' }));
    expect(reloadShell).toHaveBeenCalledTimes(1);
  });

  it('reports the cause of the failed import', async () => {
    renderShell('/plugins/sample');
    await screen.findByRole('alert');

    const report = consoleError.mock.calls.find(
      (call: unknown[]) => typeof call[0] === 'string' && call[0].includes('loader chunk failed to load'),
    );
    expect(report).toBeDefined();
    // What `import('./PluginPage')` rejected with travels along as the cause.
    expect(report?.[1]).toBeInstanceOf(Error);
  });

  it('leaves the rest of the shell usable and shows the notice again on return', async () => {
    const user = userEvent.setup();
    renderShell('/plugins/sample');
    await screen.findByRole('alert');

    await user.click(screen.getByRole('link', { name: 'to tasks' }));
    expect(screen.getByTestId('tasks-page')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    // The failed import is remembered for the lifetime of the document.
    await user.click(screen.getByRole('link', { name: 'to plugin' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Neu laden erforderlich');
    expect(screen.queryByTestId('app-boundary')).not.toBeInTheDocument();
  });

  it('shows no notice on a route that needs no plugin chunk', async () => {
    // Negative control: the failing chunk alone does not disturb the shell.
    renderShell('/tasks');
    expect(await screen.findByTestId('tasks-page')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('keeps what the import rejected with', () => {
    const reason = new TypeError('gone');
    const error = new PluginChunkError(reason);
    expect(error).toBeInstanceOf(Error);
    expect(error.name).toBe('PluginChunkError');
    expect(error.reason).toBe(reason);
  });
});
