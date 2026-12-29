import { useTranslation } from 'react-i18next';

import { isMoving, type DocumentTransfer } from '../../api/resources/documentTransfer';

// Reasons the user can do something about; every other code reads as "failed".
const KNOWN = ['not_accepting', 'refused', 'unpaired', 'certificate_changed', 'unreachable', 'remote_incomplete'];

/** Where a document's move to a connected instance stands. */
export default function TransferNote({ transfer }: { transfer: DocumentTransfer }) {
  const { t } = useTranslation();
  if (transfer.status === 'done') return null;
  const reason = transfer.error && KNOWN.includes(transfer.error) ? transfer.error : null;
  if (isMoving(transfer)) {
    return (
      <span role="status" className="text-xs text-primary-600 dark:text-primary-400">
        {t(reason ? `documentTransfer.reason.${reason}` : `documentTransfer.status.${transfer.status}`)}
      </span>
    );
  }
  return (
    <span role="alert" className="text-xs text-red-600 dark:text-red-400">
      {t('documentTransfer.status.failed')} {reason ? t(`documentTransfer.reason.${reason}`) : ''}
    </span>
  );
}
