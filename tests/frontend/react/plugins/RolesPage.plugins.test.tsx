/**
 * The role editor and plugin permissions (issue #1742).
 *
 * The editor's categories are a fixed list in the frontend. A plugin's
 * permissions cannot be in it: they exist only on an instance that loads the
 * plugin. The editor therefore shows what `GET /api/roles/permissions/all`
 * reports for loaded plugins (entries carrying a `plugin` id), one category
 * per plugin. That does not depend on `plugin_ui_enabled`: a plugin without a
 * page has permissions too, and the backend reports them regardless of the
 * flag. On an instance without plugins the answer carries no such entry and
 * the editor looks as before.
 */
import { createElement, Fragment } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

import { server } from '../mocks/server';
import { TEST_CONFIG } from '../config';
import { renderWithProviders } from '../test-utils';
import { adminAuthMock } from '../test-auth-mock';
import RolesPage from '../../../../src/frontend/src/pages/RolesPage';
import { parsePluginPermissions } from '../../../../src/frontend/src/api/resources/roles';
import { useAuth, type AuthContextValue } from '../../../../src/frontend/src/context/AuthContext';
import type { ModalProps } from '../../../../src/frontend/src/components/Modal';
import type { UseConfirmDialogResult } from '../../../../src/frontend/src/components/ConfirmDialog';

vi.mock('../../../../src/frontend/src/context/AuthContext', async () => {
  const actual = await vi.importActual<typeof import('../../../../src/frontend/src/context/AuthContext')>(
    '../../../../src/frontend/src/context/AuthContext',
  );
  return { ...actual, useAuth: vi.fn<() => AuthContextValue>() };
});
vi.mock('../../../../src/frontend/src/components/ConfirmDialog', () => {
  const result: UseConfirmDialogResult = {
    confirm: () => Promise.resolve(true),
    ConfirmDialogComponent: createElement(Fragment),
  };
  return { useConfirmDialog: (): UseConfirmDialogResult => result };
});
vi.mock('../../../../src/frontend/src/components/Modal', () => ({
  default: ({ isOpen, title, children }: ModalProps) =>
    isOpen ? (
      <div data-testid="modal">
        <h2>{title}</h2>
        {children}
      </div>
    ) : null,
}));

const BASE_URL = TEST_CONFIG.API_BASE_URL;

/** What the backend reports: core and MCP permissions, and two plugins' own. */
const REPORTED = [
  { value: 'kb.own', name: 'KB_OWN', description: 'Zugriff nur auf eigene Wissensdatenbanken' },
  { value: 'tasks.view', name: 'TASKS_VIEW', description: 'Task-Queue ansehen' },
  { value: 'mcp.search', name: 'MCP_SEARCH', description: "Zugriff auf MCP-Server 'search' (3 Tools)" },
  { value: 'rental.manage', name: 'PLUGIN_RENTAL_MANAGE', description: 'Abrechnungen bearbeiten', plugin: 'rental' },
  { value: 'rental.view', name: 'PLUGIN_RENTAL_VIEW', description: 'Abrechnungen ansehen', plugin: 'rental' },
  { value: 'sample.view', name: 'PLUGIN_SAMPLE_VIEW', description: 'Beispielseite ansehen', plugin: 'sample' },
];

describe('RolesPage: permissions of loaded plugins', () => {
  let permissionRequests: number;
  let savedRole: { permissions: string[] } | null;

  function serve({ pluginPages, reported = REPORTED }: { pluginPages: boolean; reported?: unknown }) {
    server.use(
      http.get(`${BASE_URL}/api/config/features`, () =>
        HttpResponse.json({ chat_starters: [], ...(pluginPages ? { plugin_ui_enabled: true } : {}) }),
      ),
      http.get(`${BASE_URL}/api/roles/permissions/all`, () => {
        permissionRequests += 1;
        return HttpResponse.json(reported as never);
      }),
      http.post(`${BASE_URL}/api/roles`, async ({ request }) => {
        savedRole = (await request.json()) as { permissions: string[] };
        return HttpResponse.json({ id: 9, name: 'Verwaltung', description: null, ...savedRole, is_system: false });
      }),
    );
  }

  async function openCreateDialog() {
    const user = userEvent.setup();
    renderWithProviders(<RolesPage />);
    await screen.findByText('Admin');
    await user.click(screen.getByRole('button', { name: /rolle erstellen/i }));
    return { user, modal: await screen.findByTestId('modal') };
  }

  beforeEach(() => {
    permissionRequests = 0;
    savedRole = null;
    vi.mocked(useAuth).mockReturnValue(adminAuthMock);
  });

  it('shows one category per loaded plugin with the permissions the API reports', async () => {
    serve({ pluginPages: true });
    const { modal } = await openCreateDialog();

    expect(await within(modal).findByText('Erweiterung „rental“')).toBeInTheDocument();
    expect(within(modal).getByText('Erweiterung „sample“')).toBeInTheDocument();
    for (const [permission, description] of [
      ['rental.manage', 'Abrechnungen bearbeiten'],
      ['rental.view', 'Abrechnungen ansehen'],
      ['sample.view', 'Beispielseite ansehen'],
    ]) {
      expect(within(modal).getByText(permission)).toBeInTheDocument();
      expect(within(modal).getByText(description)).toBeInTheDocument();
    }
    expect(permissionRequests).toBe(1);
  });

  it('adds nothing for the core and MCP permissions the same answer contains', async () => {
    serve({ pluginPages: true });
    const { modal } = await openCreateDialog();
    await within(modal).findByText('rental.manage');

    // Not in the editor's fixed categories and not a plugin's: still not shown.
    expect(within(modal).queryByText('tasks.view')).not.toBeInTheDocument();
    expect(within(modal).queryByText('mcp.search')).not.toBeInTheDocument();
    // In a fixed category: shown once, not a second time.
    expect(within(modal).getAllByText('kb.own')).toHaveLength(1);
  });

  it('saves a role with a plugin permission', async () => {
    serve({ pluginPages: true });
    const { user, modal } = await openCreateDialog();

    await user.type(within(modal).getAllByRole('textbox')[0], 'Verwaltung');
    const row = (await within(modal).findByText('rental.manage')).closest('label');
    expect(row).not.toBeNull();
    await user.click(within(row as HTMLElement).getByRole('checkbox'));
    await user.click(within(modal).getByRole('button', { name: /rolle erstellen/i }));

    await vi.waitFor(() => expect(savedRole).not.toBeNull());
    expect(savedRole?.permissions).toEqual(['rental.manage']);
  });

  it('counts and selects within a plugin category like within the fixed ones', async () => {
    serve({ pluginPages: true });
    const { user, modal } = await openCreateDialog();

    const header = (await within(modal).findByText('Erweiterung „rental“')).closest('button') as HTMLElement;
    expect(within(header).getByText('0/2')).toBeInTheDocument();
    const category = header.parentElement as HTMLElement;
    await user.click(within(category).getByRole('button', { name: 'Alle auswählen' }));
    expect(within(header).getByText('2/2')).toBeInTheDocument();
    // The other plugin's category is untouched.
    const other = within(modal).getByText('Erweiterung „sample“').closest('button') as HTMLElement;
    expect(within(other).getByText('0/1')).toBeInTheDocument();
  });

  it('shows plugin permissions on an instance that serves no plugin pages', async () => {
    // A plugin without a page, or PLUGIN_UI_ENABLED still off: the backend
    // reports and accepts the permission, so the editor must offer it.
    serve({ pluginPages: false });
    const { modal } = await openCreateDialog();

    expect(await within(modal).findByText('Erweiterung „rental“')).toBeInTheDocument();
    expect(within(modal).getByText('rental.manage')).toBeInTheDocument();
    expect(permissionRequests).toBe(1);
  });

  it('looks as before on an instance without plugins', async () => {
    serve({ pluginPages: false, reported: REPORTED.filter((entry) => !('plugin' in entry)) });
    const { modal } = await openCreateDialog();

    await vi.waitFor(() => expect(permissionRequests).toBe(1));
    // Let the answer reach the editor before asserting that it added nothing.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(within(modal).queryByText(/Erweiterung „/)).not.toBeInTheDocument();
    expect(within(modal).queryByText('rental.manage')).not.toBeInTheDocument();
    expect(within(modal).queryByText('tasks.view')).not.toBeInTheDocument();
    // Negative control for the queries above: the fixed categories are there.
    expect(within(modal).getByText('kb.own')).toBeInTheDocument();
  });

  it('keeps its fixed categories when the permission request fails', async () => {
    serve({ pluginPages: true });
    server.use(
      http.get(`${BASE_URL}/api/roles/permissions/all`, () => {
        permissionRequests += 1;
        return HttpResponse.json({ detail: 'boom' }, { status: 500 });
      }),
    );
    const { modal } = await openCreateDialog();

    await vi.waitFor(() => expect(permissionRequests).toBeGreaterThan(0));
    expect(within(modal).getByText('kb.own')).toBeInTheDocument();
    expect(within(modal).queryByText(/Erweiterung „/)).not.toBeInTheDocument();
  });
});

describe('parsePluginPermissions', () => {
  it('keeps the entries a plugin declares and nothing else', () => {
    expect(parsePluginPermissions(REPORTED)).toEqual([
      { value: 'rental.manage', description: 'Abrechnungen bearbeiten', plugin: 'rental' },
      { value: 'rental.view', description: 'Abrechnungen ansehen', plugin: 'rental' },
      { value: 'sample.view', description: 'Beispielseite ansehen', plugin: 'sample' },
    ]);
  });

  it('falls back to the permission itself for a missing description', () => {
    expect(parsePluginPermissions([{ value: 'rental.view', plugin: 'rental' }])).toEqual([
      { value: 'rental.view', description: 'rental.view', plugin: 'rental' },
    ]);
  });

  it.each([
    ['no list', { permissions: [] }],
    ['null', null],
    ['an entry that is not an object', ['rental.view', null, 3]],
    ['an entry without a value', [{ plugin: 'rental' }]],
    ['an empty value', [{ value: '', plugin: 'rental' }]],
    ['an empty plugin id', [{ value: 'rental.view', plugin: '' }]],
    ['a plugin id that is not text', [{ value: 'rental.view', plugin: 7 }]],
  ])('yields nothing for %s', (_what, raw) => {
    expect(parsePluginPermissions(raw)).toEqual([]);
  });

  it('keeps only the first of two entries for the same permission', () => {
    expect(
      parsePluginPermissions([
        { value: 'rental.view', plugin: 'rental', description: 'first' },
        { value: 'rental.view', plugin: 'other', description: 'second' },
      ]),
    ).toEqual([{ value: 'rental.view', plugin: 'rental', description: 'first' }]);
  });
});
