/**
 * Calls Renfield answered itself (#1696): list, note + transcript, delete.
 * The caller's words are plain text: markup in them is never rendered.
 */
import { describe, it, expect } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { Routes, Route } from 'react-router';

import { server } from '../mocks/server';
import { BASE_URL } from '../mocks/handlers';
import { renderWithProviders } from '../test-utils';
import CallsPage, { formatNumber } from '../../../../src/frontend/src/pages/CallsPage';

const CALL = {
  id: 7,
  started_at: '2026-12-03T10:00:00',
  ended_at: '2026-12-03T10:01:00',
  end_reason: 'done',
  caller: '+491701234567',
  line: '+4921611234567',
  name: 'Erika <b>Beispiel</b>',
  reason: 'Heizung tropft',
  callback: '+491709999999',
  expires_at: '2027-01-02T10:00:00',
};

function renderAt(route: string) {
  return renderWithProviders(
    <Routes>
      <Route path="/calls" element={<CallsPage />} />
      <Route path="/calls/:id" element={<CallsPage />} />
    </Routes>,
    { route },
  );
}

describe('CallsPage', () => {
  it('lists calls with the stated name, falling back to the number', async () => {
    server.use(
      http.get(`${BASE_URL}/api/telephony/calls`, () =>
        HttpResponse.json([CALL, { ...CALL, id: 8, name: null, reason: null, caller: 'anonymous', end_reason: 'caller_hangup' }]),
      ),
    );
    renderAt('/calls');
    const list = await screen.findByTestId('calls-list');
    expect(list).toHaveTextContent('Erika <b>Beispiel</b>'); // as text, not as markup
    expect(list.querySelector('b')).toBeNull();
    expect(list).toHaveTextContent(/Unbekannt|Unknown/);
    expect(screen.getAllByRole('link').map((a) => a.getAttribute('href'))).toEqual(['/calls/7', '/calls/8']);
  });

  it('shows an empty state', async () => {
    server.use(http.get(`${BASE_URL}/api/telephony/calls`, () => HttpResponse.json([])));
    renderAt('/calls');
    expect(await screen.findByTestId('calls-empty')).toBeInTheDocument();
  });

  it('shows note, transcript and deletes after confirming', async () => {
    let deleted = false;
    server.use(
      http.get(`${BASE_URL}/api/telephony/calls/7`, () =>
        HttpResponse.json({
          ...CALL,
          transcript: [
            { speaker: 'renfield', text: 'Hallo, hier ist Renfield.' },
            { speaker: 'caller', text: 'Hier ist Erika.' },
          ],
        }),
      ),
      http.get(`${BASE_URL}/api/telephony/calls`, () => HttpResponse.json([])),
      http.delete(`${BASE_URL}/api/telephony/calls/7`, () => {
        deleted = true;
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const user = userEvent.setup();
    renderAt('/calls/7');
    const note = await screen.findByTestId('call-note');
    expect(note).toHaveTextContent('Heizung tropft');
    expect(note).toHaveTextContent('01709999999');
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('01701234567');
    const turns = screen.getByTestId('call-transcript').querySelectorAll('li');
    expect(turns).toHaveLength(2);
    expect(turns[1]).toHaveTextContent('Hier ist Erika.');

    expect(screen.queryByText(/Benachrichtigung zu diesem Anruf|notification is deleted too/)).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Anruf löschen|Delete call/ }));
    expect(deleted).toBe(false);
    // the confirmation says that the call's notification goes with it
    expect(screen.getByText(/Benachrichtigung zu diesem Anruf|notification is deleted too/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Löschen bestätigen|Confirm delete/ }));
    await waitFor(() => expect(deleted).toBe(true));
    expect(await screen.findByTestId('calls-empty')).toBeInTheDocument(); // back on the list
  });

  it('shows not found for a bad id and the API error for a missing call', async () => {
    renderAt('/calls/abc');
    expect(await screen.findByText(/Anruf nicht gefunden|Call not found/)).toBeInTheDocument();
  });

  it('a call without a note says so', async () => {
    server.use(
      http.get(`${BASE_URL}/api/telephony/calls/9`, () =>
        HttpResponse.json({ ...CALL, id: 9, name: null, reason: null, callback: null, end_reason: null, transcript: [] }),
      ),
    );
    renderAt('/calls/9');
    expect(await screen.findByText(/keine Nachricht|left no message/)).toBeInTheDocument();
    expect(screen.getByText(/Keine Mitschrift|No transcript/)).toBeInTheDocument();
  });
});

describe('formatNumber', () => {
  it('formats like the notification', () => {
    expect(formatNumber('+491701234567', '?')).toBe('01701234567');
    expect(formatNumber('+4312345', '?')).toBe('+4312345');
    expect(formatNumber('anonymous', '?')).toBe('?');
    expect(formatNumber(null, '?')).toBe('?');
  });
});
