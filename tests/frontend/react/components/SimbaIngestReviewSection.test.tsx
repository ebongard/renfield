/** The Simba queue says when uploads still wait for their outcome from the portal. */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';

import SimbaIngestReviewSection from '../../../../src/frontend/src/components/SimbaIngestReviewSection';
import { renderWithProviders } from '../test-utils';
import apiClient from '../../../../src/frontend/src/utils/axios';
import i18n from '../../../../src/frontend/src/i18n';

vi.mock('../../../../src/frontend/src/utils/axios', () => ({
  default: { get: vi.fn(), post: vi.fn() },
  extractApiError: (_e: unknown, fallback: string) => fallback,
}));
const mockedGet = vi.mocked(apiClient.get);

function answer(queue: object) {
  mockedGet.mockImplementation(async (url: string) =>
    ({ data: url === '/api/simba-ingest' ? queue : { categories: {} } }) as never,
  );
}

beforeEach(() => vi.clearAllMocks());

describe('SimbaIngestReviewSection', () => {
  it('shows the note even when nothing is left to confirm', async () => {
    answer({ proposals: [], outcome_unknown: 2 });
    renderWithProviders(<SimbaIngestReviewSection enabled />);
    expect(await screen.findByRole('status')).toHaveTextContent(
      i18n.t('simbaReview.outcomeUnknown', { count: 2 }),
    );
  });

  it.each([['inSimba', true], ['notInSimba', false]])('lets the owner decide: %s', async (label, inSimba) => {
    answer({ proposals: [], outcome_unknown: 1, undecided: [{ id: 7, filename: 'r.pdf', description: 'Muster' }] });
    renderWithProviders(<SimbaIngestReviewSection enabled />);
    fireEvent.click(await screen.findByRole('button', { name: i18n.t(`simbaReview.${label}`) }));
    await waitFor(() =>
      expect(apiClient.post).toHaveBeenCalledWith('/api/simba-ingest/7/decide', { in_simba: inSimba }),
    );
  });

  it('stays hidden with an empty queue, also from an older backend', async () => {
    answer({ proposals: [] });
    const { container } = renderWithProviders(<SimbaIngestReviewSection enabled />);
    await waitFor(() => expect(mockedGet).toHaveBeenCalledWith('/api/simba-ingest'));
    expect(container.querySelector('section')).toBeNull();
  });
});
