/**
 * UsersPage — the admin-maintained addressee aliases (#1850). Shown in the
 * EDIT modal only (one per line), sent as the whole list on save, and a
 * single-word alias is refused before any request, folded like the server
 * folds it (a salutation is no word), and a refusal the server still sends is
 * shown translated. Hidden where the addressee rule is off.
 */
import { createElement, Fragment } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { BASE_URL } from '../mocks/handlers';
import UsersPage from '../../../../src/frontend/src/pages/UsersPage';
import { renderWithProviders } from '../test-utils';
import { useAuth, type AuthContextValue } from '../../../../src/frontend/src/context/AuthContext';
import { adminAuthMock } from '../test-auth-mock';
import type { ModalProps } from '../../../../src/frontend/src/components/Modal';
import type { UseConfirmDialogResult } from '../../../../src/frontend/src/components/ConfirmDialog';
import type { AdminUser, UpdateUserInput } from '../../../../src/frontend/src/api/resources/users';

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
  default: ({ isOpen, title, children }: ModalProps) => {
    if (!isOpen) return null;
    return (
      <div data-testid="modal">
        <h2>{title}</h2>
        {children}
      </div>
    );
  },
}));

const person: AdminUser = {
  id: 5,
  username: 'erika',
  first_name: 'Erika',
  last_name: 'Musterfrau',
  email: null,
  role_id: 2,
  role_name: 'User',
  is_active: true,
  speaker_id: null,
  addressee_aliases: ['Familie Musterfrau', 'Erika Beispiel'],
};

function serveUsers(flag = true) {
  server.use(
    http.get(`${BASE_URL}/api/users`, () =>
      HttpResponse.json({ users: [person], total: 1, page: 1, page_size: 20 }),
    ),
    http.get(`${BASE_URL}/api/config/features`, () =>
      HttpResponse.json({ ingest_addressee_ownership_enabled: flag }),
    ),
  );
}

async function openEdit() {
  const user = userEvent.setup();
  renderWithProviders(<UsersPage />);
  await waitFor(() => expect(screen.getByText('Erika Musterfrau')).toBeInTheDocument());
  await user.click(screen.getAllByTitle('Benutzer bearbeiten')[0]);
  const modal = await screen.findByTestId('modal');
  return { user, modal };
}

describe('UsersPage addressee aliases', () => {
  beforeEach(() => {
    server.resetHandlers();
    vi.mocked(useAuth).mockReturnValue(adminAuthMock);
    serveUsers();
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('shows the stored aliases one per line in the edit modal', async () => {
    const { modal } = await openEdit();
    const field = await within(modal).findByLabelText('Weitere Namen als Adressat');
    expect(field).toHaveValue('Familie Musterfrau\nErika Beispiel');
  });

  it('is not part of the create modal', async () => {
    const user = userEvent.setup();
    renderWithProviders(<UsersPage />);
    await waitFor(() => expect(screen.getByText('Erika Musterfrau')).toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: /benutzer erstellen/i }));
    const modal = await screen.findByTestId('modal');
    expect(within(modal).queryByLabelText('Weitere Namen als Adressat')).toBeNull();
  });

  it('sends the whole list, blank lines dropped', async () => {
    let patch: UpdateUserInput['patch'] | null = null;
    server.use(
      http.patch(`${BASE_URL}/api/users/5`, async ({ request }) => {
        patch = (await request.json()) as UpdateUserInput['patch'];
        return HttpResponse.json({ ...person, ...patch });
      }),
    );
    const { user, modal } = await openEdit();
    const field = await within(modal).findByLabelText('Weitere Namen als Adressat');
    await user.clear(field);
    await user.type(field, 'Familie Musterfrau{enter}{enter}  Erika Muster-Beispiel  ');
    await user.click(within(modal).getByRole('button', { name: 'Benutzer aktualisieren' }));
    await waitFor(() => expect(patch).not.toBeNull());
    expect(patch!.addressee_aliases).toEqual(['Familie Musterfrau', 'Erika Muster-Beispiel']);
  });

  it('refuses a single-word alias before any request', async () => {
    let called = false;
    server.use(
      http.patch(`${BASE_URL}/api/users/5`, () => {
        called = true;
        return HttpResponse.json(person);
      }),
    );
    const { user, modal } = await openEdit();
    const field = await within(modal).findByLabelText('Weitere Namen als Adressat');
    await user.clear(field);
    await user.type(field, 'Musterfrau');
    await user.click(within(modal).getByRole('button', { name: 'Benutzer aktualisieren' }));
    expect(await within(modal).findByText('Jeder Name braucht mindestens zwei Wörter.')).toBeInTheDocument();
    expect(called).toBe(false);
  });

  it('folds salutations like the server: "Herr Muster" is one word', async () => {
    let called = false;
    server.use(
      http.patch(`${BASE_URL}/api/users/5`, () => {
        called = true;
        return HttpResponse.json(person);
      }),
    );
    const { user, modal } = await openEdit();
    const field = await within(modal).findByLabelText('Weitere Namen als Adressat');
    await user.clear(field);
    await user.type(field, 'Herr Musterfrau{enter}Dr. Erika Musterfrau');
    await user.click(within(modal).getByRole('button', { name: 'Benutzer aktualisieren' }));
    expect(await within(modal).findByText('Jeder Name braucht mindestens zwei Wörter.')).toBeInTheDocument();
    expect(called).toBe(false);
  });

  it("shows the server's refusal translated", async () => {
    server.use(
      http.patch(`${BASE_URL}/api/users/5`, () =>
        HttpResponse.json(
          { detail: [{ loc: ['body', 'addressee_aliases'], msg: 'Value error, alias_too_long', type: 'value_error' }] },
          { status: 422 },
        ),
      ),
    );
    const { user, modal } = await openEdit();
    const field = await within(modal).findByLabelText('Weitere Namen als Adressat');
    await user.clear(field);
    await user.type(field, 'Erika Musterfrau');
    await user.click(within(modal).getByRole('button', { name: 'Benutzer aktualisieren' }));
    expect(await within(modal).findByText('Ein Name darf höchstens 100 Zeichen lang sein.')).toBeInTheDocument();
  });

  it('is hidden and not sent where the addressee rule is off', async () => {
    serveUsers(false);
    let patch: UpdateUserInput['patch'] | null = null;
    server.use(
      http.patch(`${BASE_URL}/api/users/5`, async ({ request }) => {
        patch = (await request.json()) as UpdateUserInput['patch'];
        return HttpResponse.json(person);
      }),
    );
    const { user, modal } = await openEdit();
    expect(within(modal).queryByLabelText('Weitere Namen als Adressat')).toBeNull();
    await user.click(within(modal).getByRole('button', { name: 'Benutzer aktualisieren' }));
    await waitFor(() => expect(patch).not.toBeNull());
    expect(patch!).not.toHaveProperty('addressee_aliases');
  });
});
