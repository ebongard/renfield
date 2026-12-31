/** The readable view of an XML e-invoice and the undo of its pair. Invented data. */
import { describe, it, expect, vi } from 'vitest';
import { http, HttpResponse } from 'msw';
import { screen, fireEvent, waitFor } from '@testing-library/react';
import { server } from '../mocks/server';
import { renderWithProviders } from '../test-utils';
import EInvoiceModal from '../../../../src/frontend/src/components/knowledge/EInvoiceModal';
import { TEST_CONFIG } from '../config';

const URL = `${TEST_CONFIG.API_BASE_URL}/api/knowledge/documents/7/e-invoice`;

describe('EInvoiceModal', () => {
  it('shows the text as text and separates only after a confirmation', async () => {
    let paired = true;
    const deleted: string[] = [];
    server.use(
      http.get(URL, () => HttpResponse.json({
        document_id: 7,
        text: 'Rechnung (E-Rechnung)\nAussteller: <b>Muster</b>',
        pair: paired ? { document_id: 8, display_name: 'Rechnung.pdf', leads: false } : null,
      })),
      http.delete(`${URL}/pair`, ({ request }) => {
        paired = false;
        deleted.push(request.url);
        return new HttpResponse(null, { status: 204 });
      }),
    );
    renderWithProviders(<EInvoiceModal documentId={7} onClose={vi.fn()} />);
    expect(await screen.findByText(/Aussteller: <b>Muster<\/b>/)).toBeInTheDocument();
    expect(screen.getByText(/Rechnung\.pdf/)).toBeInTheDocument();

    const name = /^(Trennen|Separate)$/;
    fireEvent.click(screen.getByRole('button', { name }));
    await waitFor(() => expect(screen.getAllByRole('button', { name })).toHaveLength(2));
    expect(deleted).toHaveLength(0);
    fireEvent.click(screen.getAllByRole('button', { name })[1]);
    await waitFor(() => expect(deleted).toHaveLength(1));
    await waitFor(() => expect(screen.queryByText(/Rechnung\.pdf/)).not.toBeInTheDocument());
  });

  it('says so when the invoice cannot be loaded', async () => {
    server.use(http.get(URL, () => HttpResponse.json({ detail: 'x' }, { status: 404 })));
    renderWithProviders(<EInvoiceModal documentId={7} onClose={vi.fn()} />);
    expect(await screen.findByText(/konnte nicht geladen werden|could not be loaded/)).toBeInTheDocument();
  });
});
