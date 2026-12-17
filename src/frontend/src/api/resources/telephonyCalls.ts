import { useQueryClient } from '@tanstack/react-query';

import apiClient from '../../utils/axios';
import { useApiMutation, useApiQuery } from '../hooks';
import { keys, STALE } from '../keys';

/** A call Renfield answered itself (#1696). Mirrors CallSummary in api/routes/telephony_calls.py.
 *  name / reason / callback are what the CALLER said: unverified third-party text. */
export interface TelephonyCall {
  id: number;
  started_at: string;
  ended_at: string | null;
  end_reason: string | null;
  caller: string | null;
  line: string | null;
  name: string | null;
  reason: string | null;
  callback: string | null;
  expires_at: string;
}

export interface CallTurn {
  speaker: 'caller' | 'renfield';
  text: string;
}

export interface TelephonyCallDetail extends TelephonyCall {
  transcript: CallTurn[];
}

async function fetchCalls(): Promise<TelephonyCall[]> {
  const response = await apiClient.get<TelephonyCall[]>('/api/telephony/calls');
  return Array.isArray(response.data) ? response.data : [];
}

async function fetchCall(id: number): Promise<TelephonyCallDetail> {
  const response = await apiClient.get<TelephonyCallDetail>(`/api/telephony/calls/${id}`);
  return response.data;
}

async function deleteCallRequest(id: number): Promise<void> {
  await apiClient.delete(`/api/telephony/calls/${id}`);
}

export function useTelephonyCalls() {
  return useApiQuery(
    { queryKey: keys.telephonyCalls.list(), queryFn: fetchCalls, staleTime: STALE.LIVE },
    'calls.failedToLoad',
  );
}

export function useTelephonyCall(id: number | null) {
  return useApiQuery(
    {
      queryKey: keys.telephonyCalls.detail(id ?? 0),
      queryFn: () => fetchCall(id as number),
      staleTime: STALE.LIVE,
      enabled: id != null,
    },
    'calls.failedToLoad',
  );
}

export function useDeleteTelephonyCall() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: deleteCallRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.telephonyCalls.all });
        // The call's notifications are deleted with it: refresh the bell too.
        queryClient.invalidateQueries({ queryKey: keys.notifications.all });
      },
    },
    'calls.failedToDelete',
  );
}
