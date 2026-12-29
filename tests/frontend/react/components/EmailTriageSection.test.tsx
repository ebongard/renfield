/**
 * EmailTriageSection — invoice triage on /brain/review. The resource module is
 * mocked wholesale: hidden without the flag or without anything judged, trial
 * verdicts are read-only, a held attachment can be imported or discarded.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent } from '@testing-library/react';
import { renderWithRouter } from '../test-utils';
import type { TriageItem, TriageList } from '../../../../src/frontend/src/api/resources/emailTriage';

const mutate = vi.fn();
const data: TriageList = { items: [], skipped: 0 };

vi.mock('../../../../src/frontend/src/api/resources/emailTriage', () => ({
  useEmailTriageQuery: () => ({ data }),
  useResolveEmailTriage: () => ({ mutate, isPending: false, errorMessage: null }),
}));

vi.mock('../../../../src/frontend/src/api/resources/documentTransfer', () => ({
  useMoveTargets: () => [{ id: 3, label: 'Home · alex' }],
}));

import EmailTriageSection from '../../../../src/frontend/src/components/EmailTriageSection';

function item(over: Partial<TriageItem> = {}): TriageItem {
  return {
    id: 5,
    mailbox_id: 'alice',
    verdict: 'unsure',
    status: 'pending',
    sender: 'Shop <shop@example.org>',
    subject: 'Ihr Beleg',
    filename: 'beleg.pdf',
    created_at: '2026-12-28T09:00:00',
    can_move: true,
    ...over,
  };
}

describe('EmailTriageSection', () => {
  beforeEach(() => {
    mutate.mockClear();
    data.items = [];
    data.skipped = 0;
  });

  it('renders nothing when disabled or when nothing was judged', () => {
    const { container: empty } = renderWithRouter(<EmailTriageSection enabled />);
    expect(empty.firstChild).toBeNull();
    data.items = [item()];
    const { container: off } = renderWithRouter(<EmailTriageSection enabled={false} />);
    expect(off.firstChild).toBeNull();
  });

  it('shows trial verdicts without any action', () => {
    data.items = [item({ status: 'trial', verdict: 'invoice' })];
    data.skipped = 2;
    renderWithRouter(<EmailTriageSection enabled />);
    expect(screen.getByText('beleg.pdf')).toBeInTheDocument();
    expect(screen.getByText(/Rechnung · Probelauf/)).toBeInTheDocument();
    expect(screen.getByText('2 weitere Anhänge wurden nicht als Rechnung eingestuft.')).toBeInTheDocument();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it("does not offer to move somebody else's attachment", () => {
    data.items = [item({ can_move: false })];
    renderWithRouter(<EmailTriageSection enabled />);
    expect(screen.getAllByRole('button').map((b) => b.textContent)).toEqual(['Importieren', 'Verwerfen']);
  });

  it('imports or discards a held attachment', () => {
    data.items = [item()];
    renderWithRouter(<EmailTriageSection enabled />);
    fireEvent.click(screen.getByRole('button', { name: 'Importieren' }));
    expect(mutate).toHaveBeenCalledWith({ id: 5, action: 'import' });
    fireEvent.click(screen.getByRole('button', { name: 'An Home · alex' }));
    expect(mutate).toHaveBeenCalledWith({ id: 5, action: 'move', peerId: 3 });
    fireEvent.click(screen.getByRole('button', { name: 'Verwerfen' }));
    expect(mutate).toHaveBeenCalledWith({ id: 5, action: 'reject' });
  });
});
