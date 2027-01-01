import { describe, it, expect } from 'vitest';
import { screen } from '@testing-library/react';
import { renderWithRouter } from '../../test-utils';
import TransferNote from '../../../../../src/frontend/src/components/knowledge/TransferNote';
import type { DocumentTransfer } from '../../../../../src/frontend/src/api/resources/documentTransfer';

const row = (over: Partial<DocumentTransfer>): DocumentTransfer => ({
  id: 1, document_id: 2, triage_item_id: null, peer_id: 3, status: 'queued', error: null, created_at: null, updated_at: null, ...over,
});

describe('TransferNote', () => {
  it('says where the move stands', () => {
    renderWithRouter(<TransferNote transfer={row({ status: 'sent' })} />);
    expect(screen.getByRole('status')).toHaveTextContent('Wird dort eingelesen');
  });

  it('says that an unreachable instance is tried again', () => {
    renderWithRouter(<TransferNote transfer={row({ error: 'unreachable' })} />);
    expect(screen.getByRole('status')).toHaveTextContent('wird erneut versucht');
  });

  it('says that a failed move left the document here, and why if known', () => {
    renderWithRouter(<TransferNote transfer={row({ status: 'failed', error: 'not_accepting' })} />);
    expect(screen.getByRole('alert')).toHaveTextContent('noch hier. Die andere Instanz nimmt keine Dokumente an.');
  });

  it('never shows a raw reason code', () => {
    renderWithRouter(<TransferNote transfer={row({ status: 'failed', error: 'remote_create_error' })} />);
    expect(screen.getByRole('alert')).not.toHaveTextContent('remote_create_error');
  });
});
