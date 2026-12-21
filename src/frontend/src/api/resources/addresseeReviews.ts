import { useQueryClient } from '@tanstack/react-query';

import apiClient from '../../utils/axios';
import { useApiQuery, useApiMutation } from '../hooks';
import { keys, STALE } from '../keys';

// Addressee reviews (#1850): an auto-ingested document whose addressee is
// ambiguous waits under the admin account until an admin names the person on
// /brain/review. Resolving re-homes the document through the addressee rule.

export type AddresseeReviewReason = 'recipient_names_several' | 'alias_claimed_by_several';

export interface AddresseeCandidate {
  id: number;
  username: string;
  name: string;
}

export interface AddresseeReview {
  id: number;
  document_id: number;
  document_name: string | null;
  reason: AddresseeReviewReason;
  created_at: string | null;
  candidates: AddresseeCandidate[];
}

async function fetchAddresseeReviews(): Promise<AddresseeReview[]> {
  const response = await apiClient.get<{ reviews: AddresseeReview[] }>('/api/addressee-reviews');
  return response.data.reviews;
}

async function resolveAddresseeReviewRequest(input: { id: number; userId: number }): Promise<void> {
  await apiClient.post(`/api/addressee-reviews/${input.id}/resolve`, { user_id: input.userId });
}

export function useAddresseeReviewsQuery(enabled = true) {
  return useApiQuery(
    {
      queryKey: keys.addresseeReviews.list(),
      queryFn: fetchAddresseeReviews,
      staleTime: STALE.DEFAULT,
      enabled,
    },
    'common.error',
  );
}

export function useResolveAddresseeReview() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: resolveAddresseeReviewRequest,
      onSuccess: () => queryClient.invalidateQueries({ queryKey: keys.addresseeReviews.all }),
    },
    'common.error',
  );
}
