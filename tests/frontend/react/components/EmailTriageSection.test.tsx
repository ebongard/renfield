/**
 * EmailTriageSection — invoice triage on /brain/review. The resource module is
 * mocked wholesale: hidden without the flag or without anything judged, trial
 * verdicts are read-only, a held attachment can be imported or discarded.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent } from '@testing-library/react';
import { renderWithRouter } from '../test-utils';
import type { DocumentTransfer } from '../../../../src/frontend/src/api/resources/documentTransfer';
import type { TriageItem, TriageList } from '../../../../src/frontend/src/api/resources/emailTriage';

const mutate = vi.fn();
const data: TriageList = { items: [], skipped: 0 };

vi.mock('../../../../src/frontend/src/api/resources/emailTriage', () => ({
  useEmailTriageQuery: () => ({ data }),
  useResolveEmailTriage: () => ({ mutate, isPending: false, errorMessage: null }),
}));

let transfers: Partial<DocumentTransfer>[] = [];

vi.mock('../../../../src/frontend/src/api/resources/documentTransfer', () => ({
  isMoving: (one: DocumentTransfer) => one.status === 'queued' || one.status === 'sent',
  useDocumentTransfersQuery: () => ({ data: transfers }),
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
    transfers = [];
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

  it('says how far a hand-over got on the other side and when that was checked', () => {
    data.items = [item({ status: 'moving' })];
    transfers = [
      { id: 9, triage_item_id: 5, peer_id: 3, status: 'sent', error: null, created_at: '2026-12-28T10:00:00', updated_at: '2026-12-28T10:04:00' },
      { id: 8, triage_item_id: 5, peer_id: 3, status: 'failed', error: 'remote_incomplete' },
    ];
    renderWithRouter(<EmailTriageSection enabled />);
    expect(screen.getByRole('status')).toHaveTextContent('Wird dort eingelesen');
    expect(screen.getByText(/An Home · alex seit .*, zuletzt geprüft .*Bis dahin wird nichts gelöscht/)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull(); // the earlier try is over
  });

  it('says why a hand-over came back, next to the choices', () => {
    data.items = [item(), item({ id: 6, filename: 'andere.pdf' })];
    transfers = [{ id: 8, triage_item_id: 5, peer_id: 3, status: 'failed', error: 'remote_incomplete' }];
    renderWithRouter(<EmailTriageSection enabled />);
    expect(screen.getByRole('alert')).toHaveTextContent(/fehlgeschlagen.*nicht vollständig auswerten/);
    expect(screen.getAllByRole('button', { name: 'An Home · alex' })).toHaveLength(2);
  });
});
