import { useTranslation } from 'react-i18next';
import { Receipt } from 'lucide-react';
import Alert from './Alert';
import TransferNote from './knowledge/TransferNote';
import { isMoving, useDocumentTransfersQuery, useMoveTargets, type DocumentTransfer } from '../api/resources/documentTransfer';
import { useEmailTriageQuery, useResolveEmailTriage, type TriageChoice } from '../api/resources/emailTriage';

interface Props {
  /** From the `email_triage_enabled` feature flag. */
  enabled: boolean;
}

interface ChoicesProps {
  canMove: boolean;
  disabled: boolean;
  onChoose: (choice: TriageChoice) => void;
}

/** File it here, hand it to a connected instance, or drop it. */
function Choices({ canMove, disabled, onChoose }: ChoicesProps) {
  const { t } = useTranslation();
  const targets = useMoveTargets();
  return (
    <div className="flex flex-wrap gap-2">
      <button
        type="button" className="btn-primary text-sm" disabled={disabled}
        onClick={() => onChoose({ action: 'import' })}
      >
        {t('emailTriage.import')}
      </button>
      {canMove && targets.map((target) => (
        <button
          key={target.id} type="button" className="btn-secondary text-sm" disabled={disabled}
          onClick={() => onChoose({ action: 'move', peerId: target.id })}
        >
          {t('emailTriage.moveTo', { instance: target.label })}
        </button>
      ))}
      <button
        type="button" className="btn-secondary text-sm" disabled={disabled}
        onClick={() => onChoose({ action: 'reject' })}
      >
        {t('emailTriage.reject')}
      </button>
    </div>
  );
}

/** How far the last hand-over got, on the other side too, and why it came back. */
function Handover({ transfer }: { transfer: DocumentTransfer | undefined }) {
  const { t, i18n } = useTranslation();
  const targets = useMoveTargets();
  if (!transfer) return null;
  const instance = targets.find((target) => target.id === transfer.peer_id)?.label;
  const time = (value: string | null) => (value ? new Date(`${value}Z`).toLocaleString(i18n.language) : '–');
  return (
    <div className="space-y-1">
      <TransferNote transfer={transfer} />
      <p className="text-xs text-gray-600 dark:text-gray-400">
        {t('emailTriage.handover', {
          instance: instance ?? t('documentTransfer.heading'),
          started: time(transfer.created_at),
          checked: time(transfer.updated_at),
        })}
        {isMoving(transfer) && ` ${t('emailTriage.handoverHint')}`}
      </p>
    </div>
  );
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
  // Newest first, so the first one of an attachment is its last try.
  const transfers = useDocumentTransfersQuery(enabled).data ?? [];
  const lastTry = (id: number) => transfers.find((one) => one.triage_item_id === id && one.status !== 'done');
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
            <Handover transfer={lastTry(item.id)} />
            {item.status === 'pending' && (
              <Choices
                canMove={item.can_move}
                disabled={resolve.isPending}
                onChoose={(choice) => resolve.mutate({ id: item.id, ...choice })}
              />
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
