import { useQueryClient } from '@tanstack/react-query';

import apiClient from '../../utils/axios';
import { useApiQuery, useApiMutation } from '../hooks';
import { keys, STALE } from '../keys';

// Invoice triage of a general mailbox: the local model judges each attachment.
// Held ones are decided here; on trial the list only shows the verdicts.

export type TriageVerdict = 'invoice' | 'credit_note' | 'unsure' | 'private' | 'no_recipient';
export type TriageStatus = 'trial' | 'pending' | 'importing' | 'moving' | 'failed';

export interface TriageItem {
  id: number;
  mailbox_id: string;
  verdict: TriageVerdict;
  status: TriageStatus;
  sender: string | null;
  subject: string | null;
  filename: string | null;
  created_at: string | null;
  /** Only the owner may hand it to a connected instance; admins merely see it. */
  can_move: boolean;
}

export interface TriageList {
  items: TriageItem[];
  /** Attachments judged "not an invoice" — a count, the backend keeps no details. */
  skipped: number;
}

export function useEmailTriageQuery(enabled = true) {
  return useApiQuery(
    {
      queryKey: keys.emailTriage.list(),
      queryFn: async (): Promise<TriageList> => (await apiClient.get<TriageList>('/api/email-triage')).data,
      staleTime: STALE.DEFAULT,
      enabled,
      // What is on its way settles in the background: gone when done, back to be decided when not.
      refetchInterval: (query) =>
        query.state.data?.items.some((i) => i.status === 'moving' || i.status === 'importing') ? 10_000 : false,
    },
    'common.error',
  );
}

export type TriageChoice = { action: 'import' | 'reject' } | { action: 'move'; peerId: number };

export function useResolveEmailTriage() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: async ({ id, ...choice }: { id: number } & TriageChoice): Promise<void> => {
        const body = choice.action === 'move' ? { peer_id: choice.peerId } : undefined;
        await apiClient.post(`/api/email-triage/${id}/${choice.action}`, body);
      },
      onSettled: () =>
        Promise.all([
          queryClient.invalidateQueries({ queryKey: keys.emailTriage.all }),
          queryClient.invalidateQueries({ queryKey: keys.knowledge.transfers() }),
        ]),
    },
    'common.error',
  );
}
