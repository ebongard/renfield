import { useTranslation } from 'react-i18next';
import { UserCheck } from 'lucide-react';
import Alert from './Alert';
import {
  useAddresseeReviewsQuery,
  useResolveAddresseeReview,
  type AddresseeReview,
} from '../api/resources/addresseeReviews';

interface Props {
  enabled: boolean;
}

/**
 * Addressee reviews on /brain/review (#1850). An auto-ingested document whose
 * addressee is ambiguous waits under the admin account; an admin picks the
 * person here and the backend re-homes the document through the addressee
 * rule. The API lists nothing for a non-admin, so the section stays hidden for
 * them. Gated on the ingest_addressee_ownership_enabled feature flag.
 */
export default function AddresseeReviewSection({ enabled }: Props) {
  const { t } = useTranslation();
  const query = useAddresseeReviewsQuery(enabled);
  const resolve = useResolveAddresseeReview();
  const reviews: AddresseeReview[] = query.data ?? [];

  if (!enabled || reviews.length === 0) {
    return null;
  }

  return (
    <section aria-labelledby="addressee-reviews-heading" className="space-y-3">
      <h2
        id="addressee-reviews-heading"
        className="flex items-center gap-2 text-sm font-medium text-gray-700 dark:text-gray-300"
      >
        <UserCheck className="h-4 w-4" aria-hidden="true" />
        {t('addresseeReviews.sectionTitle')}
      </h2>

      {resolve.errorMessage && <Alert variant="error">{resolve.errorMessage}</Alert>}

      <ul className="space-y-3 animate-stagger">
        {reviews.map((review) => (
          <li key={review.id} className="card space-y-3">
            <div>
              <p className="font-medium text-gray-900 dark:text-white">
                {review.document_name || t('addresseeReviews.documentFallback', { id: review.document_id })}
              </p>
              <p className="text-sm text-gray-600 dark:text-gray-400">
                {t(`addresseeReviews.reason.${review.reason}`)}
              </p>
            </div>
            <div className="flex flex-wrap gap-2" role="group" aria-label={t('addresseeReviews.pickLabel')}>
              {review.candidates.map((candidate) => (
                <button
                  key={candidate.id}
                  type="button"
                  className="btn-secondary text-sm"
                  disabled={resolve.isPending}
                  onClick={() => resolve.mutate({ id: review.id, userId: candidate.id })}
                >
                  {t('addresseeReviews.assignTo', { name: candidate.name })}
                </button>
              ))}
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}
