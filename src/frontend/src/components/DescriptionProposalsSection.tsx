import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { FilePenLine } from 'lucide-react';
import DescriptionProposalCard, { type DescriptionProposalDecision } from './DescriptionProposalCard';
import {
  useApproveDescriptionProposal,
  useDescriptionProposalsQuery,
  useRejectDescriptionProposal,
  type DescriptionProposal,
} from '../api/resources/knowledgeGraph';

interface Props {
  enabled: boolean;
}

/** Codes the backend refuses an approval with, each with its own sentence. */
const KNOWN_CODES: ReadonlySet<string> = new Set([
  'description_present', 'entity_gone', 'description_generic', 'description_empty',
  'description_too_long', 'nothing_to_apply', 'edit_not_allowed',
]);

/** The proposal is closed for good after these: the card must not come back. */
const FINAL_CODES: ReadonlySet<string> = new Set(['not_found', 'entity_gone']);

function refusalCode(err: unknown): string {
  const response = (err as { response?: { status?: number; data?: { detail?: unknown } } })?.response;
  if (response?.status === 404) return 'not_found';
  const detail = response?.data?.detail;
  const code = typeof detail === 'object' && detail !== null
    ? (detail as { code?: unknown }).code
    : undefined;
  return typeof code === 'string' && KNOWN_CODES.has(code) ? code : 'generic';
}

/**
 * "Beschreibungs-Vorschläge" on /brain/review, directly under the merge queue (#1753).
 *
 * Shows the caller's OWN open proposals — the backend never returns anyone
 * else's — and nothing at all while the queue is empty or the feature is off.
 * One decision per card, on purpose: approving shares a text from a private
 * source with everyone who can read the entity, so there is no bulk action and
 * no undo window that would let a click pass unnoticed.
 */
export default function DescriptionProposalsSection({ enabled }: Props) {
  const { t } = useTranslation();
  const query = useDescriptionProposalsQuery(enabled);
  const approve = useApproveDescriptionProposal();
  const reject = useRejectDescriptionProposal();

  const [dismissedIds, setDismissedIds] = useState<Set<number>>(() => new Set());
  const [notice, setNotice] = useState<string | null>(null);

  if (!enabled) return null;

  const proposals: DescriptionProposal[] = query.data ?? [];
  const visible = proposals.filter((p) => !dismissedIds.has(p.id));
  if (visible.length === 0 && !notice) return null;

  const dismiss = (id: number): void => setDismissedIds((prev) => new Set(prev).add(id));
  const restore = (id: number): void => setDismissedIds((prev) => {
    const next = new Set(prev);
    next.delete(id);
    return next;
  });

  // A refusal is never silent. A proposal that is gone stays gone; anything
  // else puts the card back, and the refetch (the mutation invalidates on
  // success AND failure) brings its current state.
  const failed = (id: number) => (err: unknown): void => {
    const code = refusalCode(err);
    if (!FINAL_CODES.has(code)) restore(id);
    setNotice(t(`circles.descriptionProposals.errors.${code}`));
  };

  const handleApprove = (proposal: DescriptionProposal, decision: DescriptionProposalDecision): void => {
    setNotice(null);
    dismiss(proposal.id);
    void approve.mutateAsync({ id: proposal.id, ...decision }).catch(failed(proposal.id));
  };

  const handleReject = (proposal: DescriptionProposal): void => {
    setNotice(null);
    dismiss(proposal.id);
    void reject.mutateAsync(proposal.id).catch(failed(proposal.id));
  };

  const busy = approve.isPending || reject.isPending;

  return (
    <section aria-labelledby="description-proposals-heading" className="space-y-3">
      <h2
        id="description-proposals-heading"
        className="flex items-center gap-2 text-sm font-medium text-gray-700 dark:text-gray-300"
      >
        <FilePenLine className="w-4 h-4" aria-hidden="true" />
        {t('circles.descriptionProposals.sectionTitle')}
      </h2>

      {visible.length > 0 && (
        <p className="text-xs text-gray-500 dark:text-gray-400">
          {t('circles.descriptionProposals.intro')}
        </p>
      )}

      {notice && (
        <p className="merge-notice" role="alert">
          <span aria-hidden="true">⚠</span>
          <span>{notice}</span>
        </p>
      )}

      <ul className="space-y-3 animate-stagger">
        {visible.map((p) => (
          <DescriptionProposalCard
            // The key carries the offer itself: when a refetch brings the same
            // row with its text lapsed, the card starts over instead of keeping
            // an edit of a text that is no longer on offer.
            key={`${p.id}-${p.updated_at}`}
            proposal={p}
            busy={busy}
            onApprove={(decision) => handleApprove(p, decision)}
            onReject={() => handleReject(p)}
          />
        ))}
      </ul>
    </section>
  );
}
