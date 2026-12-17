/**
 * Description proposals on the review page (#1753).
 *
 * A private source suggested a text for an entity that is shared more widely.
 * The section shows the caller's own open proposals, one decision per card,
 * and never swallows a refusal.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { screen, fireEvent, waitFor, within } from '@testing-library/react';
import { server } from '../mocks/server';
import { renderWithProviders } from '../test-utils';
import DescriptionProposalsSection from '../../../../src/frontend/src/components/DescriptionProposalsSection';
import { TEST_CONFIG } from '../config';

const URL = `${TEST_CONFIG.API_BASE_URL}/api/knowledge-graph/description-proposals`;

const TEXT = 'Ort der Behandlung';

function proposal(overrides: Record<string, unknown> = {}) {
  return {
    id: 7,
    entity: { id: 3, name: 'Bonn', entity_type: 'place', circle_tier: 2 },
    proposed_description: TEXT,
    proposed_types: ['treatment site', 'city'],
    source: { kind: 'turn', readable: true, title: null, date: '2026-12-01T10:00:00' },
    created_at: '2026-12-01T10:00:00',
    updated_at: '2026-12-01T10:00:00',
    ...overrides,
  };
}

/** Serves the queue and records every decision that reaches the backend. */
function mockQueue(
  proposals: unknown[],
  approve: () => Response = () => HttpResponse.json({ id: 3 }),
) {
  const calls: { listed: number; approved: unknown[]; rejected: number[] } = {
    listed: 0, approved: [], rejected: [],
  };
  server.use(
    http.get(URL, () => {
      calls.listed += 1;
      return HttpResponse.json({ proposals });
    }),
    http.post(`${URL}/:id/approve`, async ({ request }) => {
      calls.approved.push(await request.json());
      return approve();
    }),
    http.post(`${URL}/:id/reject`, ({ params }) => {
      calls.rejected.push(Number(params.id));
      return HttpResponse.json({ status: 'rejected' });
    }),
  );
  return calls;
}

describe('DescriptionProposalsSection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('is absent and asks nothing while the feature is off', async () => {
    const calls = mockQueue([proposal()]);
    const { container } = renderWithProviders(<DescriptionProposalsSection enabled={false} />);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(container).toBeEmptyDOMElement();
    expect(calls.listed).toBe(0);
  });

  it('disappears when the flag goes off, although the queue is already loaded', async () => {
    mockQueue([proposal()]);
    const { rerender } = renderWithProviders(<DescriptionProposalsSection enabled />);
    expect(await screen.findByText(TEXT)).toBeInTheDocument();
    rerender(<DescriptionProposalsSection enabled={false} />);
    expect(screen.queryByText(TEXT)).not.toBeInTheDocument();
    expect(screen.queryByRole('heading')).not.toBeInTheDocument();
  });

  it('is absent when nothing is open', async () => {
    const calls = mockQueue([]);
    const { container } = renderWithProviders(<DescriptionProposalsSection enabled />);
    await waitFor(() => expect(calls.listed).toBe(1));
    expect(container).toBeEmptyDOMElement();
  });

  it('shows the entity, who will see it, the text, the types and the source', async () => {
    mockQueue([proposal()]);
    renderWithProviders(<DescriptionProposalsSection enabled />);

    expect(await screen.findByRole('heading', { name: 'Beschreibungs-Vorschläge' })).toBeInTheDocument();
    const card = screen.getByRole('listitem');
    expect(within(card).getByText('Bonn')).toBeInTheDocument();
    expect(within(card).getByText('place')).toBeInTheDocument();
    // Reach in words AND as a badge with its symbol — never colour alone.
    expect(within(card).getByText('Sichtbar für: Haushalt')).toBeInTheDocument();
    expect(within(card).getByText('○')).toBeInTheDocument();
    expect(within(card).getByText(TEXT)).toBeInTheDocument();
    expect(within(card).getByRole('button', { name: /treatment site – wird übernommen/ }))
      .toHaveAttribute('aria-pressed', 'true');
    expect(within(card).getByText(/aus einem Gespräch vom /)).toBeInTheDocument();
    expect(within(card).getByRole('note'))
      .toHaveTextContent('Nach Freigabe sehen alle, die diese Entität sehen, den Text.');
    // One decision per card: there is no bulk action anywhere in the section.
    expect(screen.getAllByRole('button', { name: 'Freigeben' })).toHaveLength(1);
    expect(screen.queryByRole('button', { name: /alle/i })).not.toBeInTheDocument();
  });

  it('names only the kind of a source the caller can no longer read', async () => {
    mockQueue([proposal({ source: { kind: 'document', readable: false, title: null, date: null } })]);
    renderWithProviders(<DescriptionProposalsSection enabled />);
    expect(await screen.findByText('aus einem Dokument')).toBeInTheDocument();
  });

  it('names a readable document by its title', async () => {
    mockQueue([proposal({ source: { kind: 'document', readable: true, title: 'Arztbrief', date: null } })]);
    renderWithProviders(<DescriptionProposalsSection enabled />);
    expect(await screen.findByText('aus dem Dokument „Arztbrief“')).toBeInTheDocument();
  });

  it('renders the proposed text as text, never as markup', async () => {
    mockQueue([proposal({ proposed_description: '<img src=x onerror=alert(1)><b>fett</b>' })]);
    const { container } = renderWithProviders(<DescriptionProposalsSection enabled />);
    expect(await screen.findByText('<img src=x onerror=alert(1)><b>fett</b>')).toBeInTheDocument();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
  });

  it('approves the text as proposed with every type, sending no description', async () => {
    const calls = mockQueue([proposal()]);
    renderWithProviders(<DescriptionProposalsSection enabled />);
    fireEvent.click(await screen.findByRole('button', { name: 'Freigeben' }));
    await waitFor(() => expect(calls.approved).toEqual([{ types: ['treatment site', 'city'] }]));
    expect(calls.rejected).toEqual([]);
  });

  it('sends the edited text and only the types left switched on', async () => {
    const calls = mockQueue([proposal()]);
    renderWithProviders(<DescriptionProposalsSection enabled />);

    fireEvent.click(await screen.findByRole('button', { name: 'Bearbeiten' }));
    const box = screen.getByRole('textbox', { name: /Beschreibung für Bonn bearbeiten/ });
    expect(box).toHaveValue(TEXT);
    fireEvent.change(box, { target: { value: '  Stadt der Behandlung  ' } });
    fireEvent.click(screen.getByRole('button', { name: /city – wird übernommen/ }));
    expect(screen.getByRole('button', { name: /city – wird nicht übernommen/ }))
      .toHaveAttribute('aria-pressed', 'false');

    fireEvent.click(screen.getByRole('button', { name: 'Freigeben' }));
    await waitFor(() => expect(calls.approved).toEqual([
      { description: 'Stadt der Behandlung', types: ['treatment site'] },
    ]));
  });

  it('does not offer to approve an emptied text', async () => {
    mockQueue([proposal()]);
    renderWithProviders(<DescriptionProposalsSection enabled />);
    fireEvent.click(await screen.findByRole('button', { name: 'Bearbeiten' }));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '   ' } });
    expect(screen.getByRole('button', { name: 'Freigeben' })).toBeDisabled();
    // Zurücksetzen brings the proposed text back.
    fireEvent.click(screen.getByRole('button', { name: 'Zurücksetzen' }));
    expect(screen.getByText(TEXT)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Freigeben' })).toBeEnabled();
  });

  it('rejects with one call and no approval', async () => {
    const calls = mockQueue([proposal()]);
    renderWithProviders(<DescriptionProposalsSection enabled />);
    fireEvent.click(await screen.findByRole('button', { name: 'Ablehnen' }));
    await waitFor(() => expect(calls.rejected).toEqual([7]));
    expect(calls.approved).toEqual([]);
    await waitFor(() => expect(screen.queryByText(TEXT)).not.toBeInTheDocument());
  });

  it('says so on 404 and does not bring the card back', async () => {
    mockQueue([proposal()], () =>
      HttpResponse.json({ detail: 'Description proposal not found' }, { status: 404 }));
    renderWithProviders(<DescriptionProposalsSection enabled />);
    fireEvent.click(await screen.findByRole('button', { name: 'Freigeben' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Dieser Vorschlag ist nicht mehr offen.');
    expect(screen.queryByText(TEXT)).not.toBeInTheDocument();
    expect(screen.queryByText(/not found/i)).not.toBeInTheDocument();   // no backend English
  });

  it('says so on 409 description_present and keeps the proposal reachable', async () => {
    mockQueue([proposal()], () =>
      HttpResponse.json({ detail: { code: 'description_present' } }, { status: 409 }));
    renderWithProviders(<DescriptionProposalsSection enabled />);
    fireEvent.click(await screen.findByRole('button', { name: 'Freigeben' }));

    expect(await screen.findByRole('alert'))
      .toHaveTextContent('Die Entität hat inzwischen eine Beschreibung. Der Text wurde nicht übernommen.');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Freigeben' })).toBeInTheDocument());
  });

  it.each([
    ['description_generic', 422, /sagt nichts über die Person aus/],
    ['description_too_long', 422, /zu lang/],
    ['entity_gone', 409, /gibt es nicht mehr/],
    ['edit_not_allowed', 403, /nur unverändert freigeben oder ablehnen/],
    ['a_code_from_a_newer_backend', 422, /konnte nicht übernommen werden/],
  ])('translates the refusal %s', async (code, status, expected) => {
    mockQueue([proposal()], () => HttpResponse.json({ detail: { code } }, { status }));
    renderWithProviders(<DescriptionProposalsSection enabled />);
    fireEvent.click(await screen.findByRole('button', { name: 'Freigeben' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(expected);
  });

  it('offers a types-only proposal without a text block', async () => {
    const calls = mockQueue([proposal({ proposed_description: null, proposed_types: ['city'] })]);
    renderWithProviders(<DescriptionProposalsSection enabled />);
    expect(await screen.findByRole('note'))
      .toHaveTextContent('Nach Freigabe sehen alle, die diese Entität sehen, die Arten.');
    expect(screen.queryByRole('button', { name: 'Bearbeiten' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /city – wird übernommen/ }));
    expect(screen.getByRole('button', { name: 'Freigeben' })).toBeDisabled();   // nothing chosen
    fireEvent.click(screen.getByRole('button', { name: /city – wird nicht übernommen/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Freigeben' }));
    await waitFor(() => expect(calls.approved).toEqual([{ types: ['city'] }]));
  });
});
