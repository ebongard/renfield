/**
 * SimbaSendModal — the doc-page "send to Simba" overlay (xidra).
 * Verifies the natural inline flow + the P0 safety fixes:
 * - opening creates/reuses the proposal and PREFILLS the form (category/type/Bezeichnung),
 * - the irreversible upload is gated by a styled TWO-STEP confirm (not window.confirm),
 * - a successful upload shows an explicit POSITIVE confirmation (no silent vanish),
 * - the confirm POST carries force:false on the normal path.
 *
 * apiClient is mocked directly (mirrors AuditReviewRow.test.tsx).
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import SimbaSendModal from '../../../../src/frontend/src/components/simba/SimbaSendModal';
import { renderWithProviders } from '../test-utils';
import apiClient from '../../../../src/frontend/src/utils/axios';
import i18n from '../../../../src/frontend/src/i18n';

vi.mock('../../../../src/frontend/src/utils/axios', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    patch: vi.fn(),
  },
  extractApiError: (_e: unknown, fallback: string) => fallback,
  extractFieldErrors: () => ({}),
}));

const mockedGet = vi.mocked(apiClient.get);
const mockedPost = vi.mocked(apiClient.post);

beforeEach(() => {
  vi.clearAllMocks();
  mockedGet.mockResolvedValue({
    data: { categories: { Belege: ['Eingangsrechnung', 'Ausgangsrechnung'] } },
  } as never);
});

function renderModal() {
  return renderWithProviders(
    <SimbaSendModal documentId={5} filename="Rechnung Arkadon.pdf" enabled onClose={vi.fn()} />,
  );
}

describe('SimbaSendModal', () => {
  it('creates the proposal, prefills, two-step-confirms, and shows a success acknowledgement', async () => {
    const user = userEvent.setup();
    mockedPost.mockImplementation(async (url: string) => {
      if (url === '/api/simba-ingest/from-document/5') {
        return {
          data: {
            success: true,
            message: 'created',
            proposal_id: 42,
            suggested_category: 'Belege',
            suggested_type: 'Eingangsrechnung',
            suggested_description: 'Rechnung Arkadon',
            suggested_month: 3,
            suggested_year: 2026,
          },
        } as never;
      }
      if (url === '/api/simba-ingest/42/confirm') {
        return { data: { success: true, message: 'Übertragen: 1' } } as never;
      }
      throw new Error(`unexpected POST ${url}`);
    });

    renderModal();

    // Proposal is created on open from the document.
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith('/api/simba-ingest/from-document/5'),
    );

    // Form prefills the Bezeichnung from the suggestion.
    const label = (await screen.findByDisplayValue('Rechnung Arkadon')) as HTMLInputElement;
    expect(label).toBeInTheDocument();

    // First click = arm the styled confirm (NOT an immediate upload).
    await user.click(screen.getByRole('button', { name: /Übertragen/i }));
    expect(mockedPost).not.toHaveBeenCalledWith(
      '/api/simba-ingest/42/confirm',
      expect.anything(),
    );

    // Second click on the explicit yes = perform the irreversible upload.
    await user.click(screen.getByRole('button', { name: /Ja, übertragen/i }));

    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        '/api/simba-ingest/42/confirm',
        expect.objectContaining({
          category: 'Belege',
          type: 'Eingangsrechnung',
          force: false,
          month: 3, // prefilled from the document date (#1167), not the current month
          year: 2026,
        }),
      ),
    );

    // Positive confirmation is shown (the P0 gap): the filename success message.
    expect(
      await screen.findByText(/wurde an die Steuerkanzlei übertragen/i),
    ).toBeInTheDocument();
  });

  it('names an oversized file and offers no confirm (#1609)', async () => {
    mockedPost.mockResolvedValue({
      data: {
        success: true,
        message: 'already_pending',
        proposal_id: 42,
        suggested_category: 'Belege',
        suggested_type: 'Eingangsrechnung',
        suggested_description: 'Rechnung Arkadon',
        upload_blocked: {
          code: 'too_large', size_mb: 16.2, max_mb: 15, category: 'Belege', type: 'Eingangsrechnung',
        },
      },
    } as never);

    renderModal();

    // The finding is rendered from the data, in the viewer's language.
    expect(await screen.findByRole('alert')).toHaveTextContent('16,2 MB');
    expect(screen.getByRole('alert')).toHaveTextContent('15 MB');
    // There is nothing to confirm: the file can never land.
    expect(screen.queryByRole('button', { name: /Übertragen/i })).not.toBeInTheDocument();
    expect(mockedPost).not.toHaveBeenCalledWith(
      expect.stringContaining('/confirm'),
      expect.anything(),
    );
  });

  it('offers the confirm when the file fits (negative control)', async () => {
    mockedPost.mockResolvedValue({
      data: {
        success: true,
        message: 'created',
        proposal_id: 42,
        suggested_category: 'Belege',
        suggested_type: 'Eingangsrechnung',
        suggested_description: 'Rechnung Arkadon',
        upload_blocked: null,
      },
    } as never);

    renderModal();

    expect(await screen.findByRole('button', { name: /Übertragen/i })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('renders a refused send in the viewer\'s language, not the German fallback (#1609)', async () => {
    // from-document creates no proposal for an oversized file: a 422 with the finding.
    mockedPost.mockRejectedValue({
      response: {
        status: 422,
        data: {
          detail: {
            code: 'too_large', size_mb: 16.2, max_mb: 15, category: 'Belege', type: 'Eingangsrechnung',
            message: 'GERMAN-FALLBACK-SENTENCE',
          },
        },
      },
    });
    await i18n.changeLanguage('en');
    try {
      renderModal();
      expect(await screen.findByText(/the Simba portal accepts at most 15 MB/)).toBeInTheDocument();
      expect(screen.getByText(/16\.2 MB/)).toBeInTheDocument();
      expect(screen.queryByText(/GERMAN-FALLBACK-SENTENCE/)).not.toBeInTheDocument();
    } finally {
      await i18n.changeLanguage('de');
    }
  });

  it('turns a confirm refused for size into the finding and drops the confirm (#1609)', async () => {
    // The list had no finding yet (e.g. the portal answered too slowly).
    const user = userEvent.setup();
    mockedPost.mockImplementation(async (url: string) => {
      if (url === '/api/simba-ingest/from-document/5') {
        return {
          data: {
            success: true, message: 'created', proposal_id: 42,
            suggested_category: 'Belege', suggested_type: 'Eingangsrechnung',
            suggested_description: 'Rechnung Arkadon', upload_blocked: null,
          },
        } as never;
      }
      throw {
        response: {
          status: 422,
          data: {
            detail: {
              code: 'too_large', size_mb: 16.2, max_mb: 15, category: 'Belege', type: 'Eingangsrechnung',
              message: 'GERMAN-FALLBACK-SENTENCE',
            },
          },
        },
      };
    });

    renderModal();
    await user.click(await screen.findByRole('button', { name: /Übertragen/i }));
    await user.click(screen.getByRole('button', { name: /Ja, übertragen/i }));

    expect(await screen.findByRole('alert')).toHaveTextContent('16,2 MB');
    expect(screen.queryByRole('button', { name: /Übertragen/i })).not.toBeInTheDocument();
  });

  it('keeps the confirm for a selection the finding was not judged for', async () => {
    // The portal states its limit per Kategorie + Typ: a finding for another
    // context says nothing about this one -- the confirm judges it.
    mockedPost.mockResolvedValue({
      data: {
        success: true, message: 'already_pending', proposal_id: 42,
        suggested_category: 'Belege', suggested_type: 'Eingangsrechnung',
        suggested_description: 'Rechnung Arkadon',
        upload_blocked: {
          code: 'too_large', size_mb: 16.2, max_mb: 15, category: 'Belege', type: 'Ausgangsrechnung',
        },
      },
    } as never);

    renderModal();

    expect(await screen.findByRole('button', { name: /Übertragen/i })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  /** Opens the form with a suggestion and answers each confirm with the next of `answers`. */
  async function confirmWith(...answers: object[]) {
    const user = userEvent.setup();
    mockedPost.mockImplementation(async (url: string) => {
      if (url.endsWith('/confirm')) return { data: answers.shift() } as never;
      return {
        data: {
          success: true, message: 'created', proposal_id: 42,
          suggested_category: 'Belege', suggested_type: 'Eingangsrechnung',
          suggested_description: 'Rechnung Arkadon', upload_blocked: null,
        },
      } as never;
    });
    renderModal();
    await user.click(await screen.findByRole('button', { name: /Übertragen/i }));
    await user.click(screen.getByRole('button', { name: /Ja, übertragen/i }));
    return user;
  }
  const confirms = () => mockedPost.mock.calls.filter(([url]) => url.endsWith('/confirm')).map(([, body]) => body);

  it('sends a document that seems to be in Simba only when asked again', async () => {
    const user = await confirmWith(
      { success: false, message: 'already_in_simba', already_in_simba: true, existing: 'Rechnung 03/2026' },
      { success: true, message: 'Übertragen: 1' },
    );
    expect(await screen.findByText(/Rechnung 03\/2026/)).toBeInTheDocument();
    expect(confirms()).toHaveLength(1);
    await user.click(screen.getByRole('button', { name: i18n.t('simbaReview.forceUpload') }));
    expect(await screen.findByText(/wurde an die Steuerkanzlei übertragen/i)).toBeInTheDocument();
    expect(confirms().map((body) => (body as { force: boolean }).force)).toEqual([false, true]);
  });

  it('says that Simba has not answered, not that it failed', async () => {
    await confirmWith({ success: false, message: 'x', outcome_unknown: true });
    expect(await screen.findByText(i18n.t('simbaReview.outcomeUnknown', { count: 1 }))).toBeInTheDocument();
    expect(screen.queryByText(/wurde an die Steuerkanzlei übertragen/i)).not.toBeInTheDocument();
  });

  it('sends what was edited, wants a type for a new category, and can be called off', async () => {
    const user = userEvent.setup();
    mockedGet.mockResolvedValue({
      data: { categories: { Belege: ['Eingangsrechnung'], Bank: ['Kontoauszug'] } },
    } as never);
    mockedPost.mockImplementation(async (url: string) => ({
      data: url.endsWith('/confirm')
        ? { success: false, message: 'Portal sagt nein' }
        : {
            success: true, message: 'created', proposal_id: 42, suggested_category: 'Belege',
            suggested_type: 'Eingangsrechnung', suggested_description: 'Alt', suggested_month: 3, suggested_year: 2020,
          },
    }) as never);
    renderModal();
    const text = await screen.findByDisplayValue('Alt');
    await user.clear(text);
    await user.type(text, 'Neu');
    await screen.findByRole('option', { name: 'Bank' });
    const [category, type, month, year] = screen.getAllByRole('combobox');
    await user.selectOptions(category, 'Bank');
    await user.click(screen.getByRole('button', { name: /Übertragen/i }));
    expect(screen.getByText(i18n.t('simbaReview.needCategoryType'))).toBeInTheDocument();
    await user.selectOptions(type, 'Kontoauszug');
    await user.selectOptions(month, '7');
    await user.selectOptions(year, String(new Date().getFullYear()));
    await user.click(screen.getByRole('button', { name: /Übertragen/i }));
    await user.click(screen.getAllByRole('button', { name: i18n.t('common.cancel') })[0]);
    expect(confirms()).toHaveLength(0);
    await user.click(screen.getByRole('button', { name: /Übertragen/i }));
    await user.click(screen.getByRole('button', { name: /Ja, übertragen/i }));
    expect(await screen.findByText('Portal sagt nein')).toBeInTheDocument();
    expect(confirms()).toEqual([
      expect.objectContaining({
        category: 'Bank', type: 'Kontoauszug', description: 'Neu', month: 7, year: new Date().getFullYear(),
      }),
    ]);
  });

  it('does not upload when the create step fails', async () => {
    mockedPost.mockResolvedValue({
      data: { success: false, message: 'not_found', proposal_id: null },
    } as never);

    renderModal();

    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith('/api/simba-ingest/from-document/5'),
    );
    // No confirm/upload call is ever made.
    expect(mockedPost).not.toHaveBeenCalledWith(
      expect.stringContaining('/confirm'),
      expect.anything(),
    );
  });
});
