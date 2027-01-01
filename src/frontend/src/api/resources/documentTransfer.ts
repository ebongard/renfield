import { useQueryClient } from '@tanstack/react-query';

import apiClient from '../../utils/axios';
import { formatPeerLabel } from '../../utils/peerLabel';
import { useApiQuery, useApiMutation } from '../hooks';
import { keys, STALE } from '../keys';
import { useFederationPeersQuery } from './federation';

// Moving a document to a connected instance: queued here, built up there, and
// deleted here only after the other side has confirmed it.

export type TransferStatus = 'queued' | 'sent' | 'done' | 'failed';

export interface DocumentTransfer {
  id: number;
  document_id: number | null;
  /** An attachment held by the invoice triage, moved instead of a document. */
  triage_item_id: number | null;
  peer_id: number | null;
  status: TransferStatus;
  /** A reason code; also set while a queued or sent move is being retried. */
  error: string | null;
  created_at: string | null;
  /** The last step, or the last time the other instance was asked. */
  updated_at: string | null;
}

export const isMoving = (transfer: DocumentTransfer): boolean =>
  transfer.status === 'queued' || transfer.status === 'sent';

export function useDocumentTransfersQuery(enabled = true) {
  return useApiQuery(
    {
      queryKey: keys.knowledge.transfers(),
      queryFn: async (): Promise<DocumentTransfer[]> =>
        (await apiClient.get<DocumentTransfer[]>('/api/knowledge/transfers')).data ?? [],
      staleTime: STALE.DEFAULT,
      enabled,
      refetchInterval: (query) => (query.state.data?.some(isMoving) ? 10_000 : false),
    },
    'common.error',
  );
}

export function useTransferDocument() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: async ({ documentId, peerId }: { documentId: number; peerId: number }) =>
        (await apiClient.post<DocumentTransfer>(
          `/api/knowledge/documents/${documentId}/transfer`, { peer_id: peerId },
        )).data,
      onSettled: () => queryClient.invalidateQueries({ queryKey: keys.knowledge.transfers() }),
    },
    'documentTransfer.startFailed',
  );
}

export interface MoveTarget {
  id: number;
  label: string;
}

/** The instances the user paired with. Absent `owned_by_me` means "mine". */
export function useMoveTargets(): MoveTarget[] {
  const { data } = useFederationPeersQuery();
  return (data ?? [])
    .filter((peer) => peer.owned_by_me !== false)
    .map((peer) => ({ id: peer.id, label: formatPeerLabel(peer.instance_name, peer.remote_display_name) }));
}
