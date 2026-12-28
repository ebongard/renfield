import { useTranslation } from 'react-i18next';
import { Receipt } from 'lucide-react';
import Alert from './Alert';
import { useEmailTriageQuery, useResolveEmailTriage } from '../api/resources/emailTriage';

interface Props {
  /** From the `email_triage_enabled` feature flag. */
  enabled: boolean;
}

/**
 * Invoice triage on /brain/review: attachments of a general mailbox the local
 * model could not decide wait here for the owner. While the mailbox is on
 * trial nothing is imported and the list shows the verdicts read-only.
 */
export default function EmailTriageSection({ enabled }: Props) {
  const { t, i18n } = useTranslation();
  const query = useEmailTriageQuery(enabled);
  const resolve = useResolveEmailTriage();
  const items = query.data?.items ?? [];
  const skipped = query.data?.skipped ?? 0;

  if (!enabled || (items.length === 0 && skipped === 0)) return null;

  return (
    <section aria-labelledby="email-triage-heading" className="space-y-3">
      <h2
        id="email-triage-heading"
        className="flex items-center gap-2 text-sm font-medium text-gray-700 dark:text-gray-300"
      >
        <Receipt className="h-4 w-4" aria-hidden="true" />
        {t('emailTriage.title')}
      </h2>
      {items.some((i) => i.status === 'trial') && (
        <p className="text-sm text-gray-600 dark:text-gray-400">{t('emailTriage.trialHint')}</p>
      )}
      <p className="text-sm text-gray-600 dark:text-gray-400">{t('emailTriage.skipped', { count: skipped })}</p>

      {resolve.errorMessage && <Alert variant="error">{resolve.errorMessage}</Alert>}

      <ul className="space-y-3">
        {items.map((item) => (
          <li key={item.id} className="card space-y-2">
            <p className="font-medium text-gray-900 dark:text-white break-words">{item.filename}</p>
            <p className="text-sm text-gray-600 dark:text-gray-400 break-words">
              {item.sender}
              {item.subject ? ` · ${item.subject}` : ''}
            </p>
            <p className="text-sm text-gray-600 dark:text-gray-400">
              {t(`emailTriage.verdict.${item.verdict}`)} · {t(`emailTriage.status.${item.status}`)}
              {item.created_at ? ` · ${new Date(`${item.created_at}Z`).toLocaleString(i18n.language)}` : ''}
            </p>
            {item.status === 'pending' && (
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  className="btn-primary text-sm"
                  disabled={resolve.isPending}
                  onClick={() => resolve.mutate({ id: item.id, action: 'import' })}
                >
                  {t('emailTriage.import')}
                </button>
                <button
                  type="button"
                  className="btn-secondary text-sm"
                  disabled={resolve.isPending}
                  onClick={() => resolve.mutate({ id: item.id, action: 'reject' })}
                >
                  {t('emailTriage.reject')}
                </button>
              </div>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
