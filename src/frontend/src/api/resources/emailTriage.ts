import { useQueryClient } from '@tanstack/react-query';

import apiClient from '../../utils/axios';
import { useApiQuery, useApiMutation } from '../hooks';
import { keys, STALE } from '../keys';

// Invoice triage of a general mailbox: the local model judges each attachment.
// Held ones are decided here; on trial the list only shows the verdicts.

export type TriageVerdict = 'invoice' | 'credit_note' | 'unsure' | 'not_company';
export type TriageStatus = 'trial' | 'pending' | 'importing' | 'failed';

export interface TriageItem {
  id: number;
  mailbox_id: string;
  verdict: TriageVerdict;
  status: TriageStatus;
  sender: string | null;
  subject: string | null;
  filename: string | null;
  created_at: string | null;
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
    },
    'common.error',
  );
}

export function useResolveEmailTriage() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: async ({ id, action }: { id: number; action: 'import' | 'reject' }): Promise<void> => {
        await apiClient.post(`/api/email-triage/${id}/${action}`);
      },
      onSettled: () => queryClient.invalidateQueries({ queryKey: keys.emailTriage.all }),
    },
    'common.error',
  );
}
