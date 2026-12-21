/**
 * AddresseeReviewSection — the /brain/review queue of documents whose
 * addressee is ambiguous (#1850). The resource module is mocked wholesale:
 * hidden when the flag is off or nothing is pending (a non-admin gets an empty
 * list from the API), one card per review with the reason, one button per
 * candidate, and a click resolves the review for that person. German default.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent } from '@testing-library/react';
import { renderWithRouter } from '../test-utils';
import type { AddresseeReview } from '../../../../src/frontend/src/api/resources/addresseeReviews';

const resolveMutate = vi.fn();
const reviews: AddresseeReview[] = [];
const resolveState: { isPending: boolean; errorMessage: string | null } = { isPending: false, errorMessage: null };

vi.mock('../../../../src/frontend/src/api/resources/addresseeReviews', () => ({
  useAddresseeReviewsQuery: () => ({ data: reviews }),
  useResolveAddresseeReview: () => ({ mutate: resolveMutate, ...resolveState }),
}));

import AddresseeReviewSection from '../../../../src/frontend/src/components/AddresseeReviewSection';

function review(over: Partial<AddresseeReview> = {}): AddresseeReview {
  return {
    id: 3,
    document_id: 41,
    document_name: 'Brief Stadtwerke',
    reason: 'alias_claimed_by_several',
    created_at: '2026-12-20T09:00:00',
    candidates: [
      { id: 7, username: 'erika', name: 'Erika Musterfrau' },
      { id: 8, username: 'max', name: 'Max Mustermann' },
    ],
    ...over,
  };
}

describe('AddresseeReviewSection', () => {
  beforeEach(() => {
    resolveMutate.mockClear();
    reviews.length = 0;
    resolveState.isPending = false;
    resolveState.errorMessage = null;
  });

  it('renders nothing when disabled or when nothing is pending', () => {
    reviews.push(review());
    const { container: off } = renderWithRouter(<AddresseeReviewSection enabled={false} />);
    expect(off.firstChild).toBeNull();

    reviews.length = 0;
    const { container: empty } = renderWithRouter(<AddresseeReviewSection enabled={true} />);
    expect(empty.firstChild).toBeNull();
  });

  it('shows the document, the reason and one button per candidate', () => {
    reviews.push(review());
    renderWithRouter(<AddresseeReviewSection enabled={true} />);
    expect(screen.getByText('Adressat unklar')).toBeInTheDocument();
    expect(screen.getByText('Brief Stadtwerke')).toBeInTheDocument();
    expect(screen.getByText('Der Name passt zu mehreren Personen.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Gehört Erika Musterfrau' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Gehört Max Mustermann' })).toBeInTheDocument();
  });

  it('falls back to the document id and names the recipient-line reason', () => {
    reviews.push(review({ document_name: null, reason: 'recipient_names_several' }));
    renderWithRouter(<AddresseeReviewSection enabled={true} />);
    expect(screen.getByText('Dokument 41')).toBeInTheDocument();
    expect(screen.getByText('Die Empfängerzeile nennt mehrere Personen.')).toBeInTheDocument();
  });

  it('resolves the review for the picked person', () => {
    reviews.push(review());
    renderWithRouter(<AddresseeReviewSection enabled={true} />);
    fireEvent.click(screen.getByRole('button', { name: 'Gehört Max Mustermann' }));
    expect(resolveMutate).toHaveBeenCalledWith({ id: 3, userId: 8 });
  });

  it('disables the buttons while a resolution runs and shows its error', () => {
    reviews.push(review());
    resolveState.isPending = true;
    resolveState.errorMessage = 'Konflikt';
    renderWithRouter(<AddresseeReviewSection enabled={true} />);
    expect(screen.getByRole('button', { name: 'Gehört Erika Musterfrau' })).toBeDisabled();
    expect(screen.getByText('Konflikt')).toBeInTheDocument();
  });
});
