/**
 * Moving a document to a connected instance from its row: only one's own
 * pairings are offered, it is confirmed first, and the row says how it goes.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { http, HttpResponse } from 'msw';
import { screen, fireEvent, within, waitFor } from '@testing-library/react';
import { server } from '../mocks/server';
import { renderWithProviders } from '../test-utils';
import KnowledgePage from '../../../../src/frontend/src/pages/KnowledgePage';
import { TEST_CONFIG } from '../config';

const BASE = TEST_CONFIG.API_BASE_URL;
const peer = (id: number, name: string, owned: boolean) => ({
  id, remote_display_name: 'alex', remote_pubkey: 'a', circle_tier: 2, instance_name: name, owned_by_me: owned,
});

let transfers: object[] = [];
const posted = vi.fn();

describe('KnowledgePage — move to a connected instance', () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    transfers = [];
    posted.mockClear();
    server.use(
      http.get(`${BASE}/api/knowledge/documents`, () => HttpResponse.json([{
        id: 11, filename: 'Beleg.pdf', title: 'Beleg', display_name: 'Beleg', status: 'completed',
        file_type: 'pdf', chunk_count: 1, page_count: 1, knowledge_base_id: null, created_at: '2026-11-01T00:00:00',
      }])),
      http.get(`${BASE}/api/knowledge/bases`, () => HttpResponse.json([])),
      http.get(`${BASE}/api/knowledge/stats`, () => HttpResponse.json({
        document_count: 1, completed_documents: 1, chunk_count: 1, knowledge_base_count: 0,
      })),
      http.get(`${BASE}/api/config/features`, () => HttpResponse.json({})),
      http.get(`${BASE}/api/federation/peers`, () => HttpResponse.json({
        peers: [peer(3, 'Home', true), peer(4, 'Elsewhere', false)],
      })),
      http.get(`${BASE}/api/knowledge/transfers`, () => HttpResponse.json(transfers)),
      http.post(`${BASE}/api/knowledge/documents/11/transfer`, async ({ request }) => {
        posted(await request.json());
        const row = { id: 1, document_id: 11, peer_id: 3, status: 'queued', error: null, created_at: null };
        transfers = [row];
        return HttpResponse.json(row, { status: 202 });
      }),
    );
  });

  it('moves after a confirmation and shows the progress in the row', async () => {
    renderWithProviders(<KnowledgePage />);
    fireEvent.click(await screen.findByTitle('Verschieben'));
    expect(screen.queryByText(/Elsewhere/)).toBeNull();
    fireEvent.click(await screen.findByRole('button', { name: 'Home · alex' }));

    const dialog = await screen.findByRole('dialog');
    expect(dialog).toHaveTextContent('Das Dokument wird an Home · alex übergeben');
    expect(posted).not.toHaveBeenCalled();
    const buttons = within(dialog).getAllByRole('button');
    fireEvent.click(buttons[buttons.length - 1]);

    await waitFor(() => expect(posted).toHaveBeenCalledWith({ peer_id: 3 }));
    expect(await screen.findByText('Wird übergeben')).toBeInTheDocument();
  });
});
