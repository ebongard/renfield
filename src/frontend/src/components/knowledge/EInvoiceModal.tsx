import { useTranslation } from 'react-i18next';

import Alert from '../Alert';
import { useConfirmDialog } from '../ConfirmDialog';
import Modal from '../Modal';
import { useEInvoiceQuery, useSeparateEInvoicePair } from '../../api/resources/knowledge';

interface EInvoiceModalProps {
  documentId: number;
  onClose: () => void;
}

/** An XML e-invoice as readable text (never the XML itself), and the PDF it is
 * counted together with. The owner can undo that pair here. */
export default function EInvoiceModal({ documentId, onClose }: EInvoiceModalProps) {
  const { t } = useTranslation();
  const query = useEInvoiceQuery(documentId);
  const separate = useSeparateEInvoicePair();
  const { confirm, ConfirmDialogComponent } = useConfirmDialog();
  const pair = query.data?.pair;

  const handleSeparate = async () => {
    const confirmed = await confirm({
      title: t('knowledge.eInvoice.separate'),
      message: t('knowledge.eInvoice.separateConfirm'),
      confirmLabel: t('knowledge.eInvoice.separate'),
      cancelLabel: t('common.cancel'),
    });
    if (confirmed) separate.mutate(documentId);
  };

  return (
    <>
      <Modal isOpen onClose={onClose} title={t('knowledge.eInvoice.title')} maxWidth="max-w-2xl">
        {query.isLoading && <p className="text-sm text-gray-500 dark:text-gray-400">{t('common.loading')}</p>}
        {query.errorMessage && <Alert variant="error">{t('knowledge.eInvoice.failed')}</Alert>}
        {pair && (
          <div className="mb-4 flex flex-wrap items-center gap-3 text-sm text-gray-600 dark:text-gray-300">
            <span className="break-words min-w-0">
              {t('knowledge.eInvoice.pairedWith', { name: pair.display_name })}
            </span>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={handleSeparate}
              disabled={separate.isPending}
            >
              {t('knowledge.eInvoice.separate')}
            </button>
          </div>
        )}
        {separate.errorMessage && <Alert variant="error">{separate.errorMessage}</Alert>}
        {query.data?.text && (
          <pre className="whitespace-pre-wrap break-words font-sans text-sm text-gray-900 dark:text-gray-100 max-h-[60vh] overflow-y-auto">
            {query.data.text}
          </pre>
        )}
      </Modal>
      {ConfirmDialogComponent}
    </>
  );
}
