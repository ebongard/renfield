import { useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { FileText, MessageSquare } from 'lucide-react';
import TierBadge from './TierBadge';
import { formatDate } from '../utils/datetime';
import type { DescriptionProposal } from '../api/resources/knowledgeGraph';

/**
 * One description proposal in the /brain/review queue (#1753).
 *
 * A private source (a conversation turn, a private document) suggested a
 * description and/or extra types for an entity that is shared more widely than
 * that source. Only the owner of the source gets this card; approving it makes
 * the text readable by everyone who can read the entity — the card says so in
 * words, next to the tier (symbol + label, never colour alone).
 *
 * Presentational: the section owns the mutations and the error notice. The
 * proposed text is rendered as text (React escapes it); nothing here is HTML.
 */
export interface DescriptionProposalDecision {
  /** Set only when the owner changed the text. */
  description?: string;
  types: string[];
}

interface DescriptionProposalCardProps {
  proposal: DescriptionProposal;
  onApprove: (decision: DescriptionProposalDecision) => void;
  onReject: () => void;
  busy?: boolean;
}

export default function DescriptionProposalCard({
  proposal, onApprove, onReject, busy = false,
}: DescriptionProposalCardProps) {
  const { t, i18n } = useTranslation();
  const textId = useId();
  const proposed = proposal.proposed_description ?? '';
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(proposed);
  const [chosen, setChosen] = useState<Set<string>>(() => new Set(proposal.proposed_types));

  const { entity, source } = proposal;
  const tierLabel = t(`circles.tier.${entity.circle_tier}`);
  const hasText = proposed !== '';
  const edited = hasText && draft.trim() !== proposed.trim();
  // Nothing to take over: the offered text was emptied (the backend refuses an
  // empty description), or there is no text and no type left chosen.
  const nothingChosen = hasText ? draft.trim() === '' : chosen.size === 0;

  const toggleType = (type: string): void => {
    setChosen((prev) => {
      const next = new Set(prev);
      if (next.has(type)) next.delete(type);
      else next.add(type);
      return next;
    });
  };

  const sourceText = (): string => {
    if (source.kind === 'document') {
      return source.readable && source.title
        ? t('circles.descriptionProposals.source.documentTitled', { title: source.title })
        : t('circles.descriptionProposals.source.document');
    }
    return source.readable && source.date
      ? t('circles.descriptionProposals.source.turnDated', {
        date: formatDate(source.date, i18n.language),
      })
      : t('circles.descriptionProposals.source.turn');
  };

  const SourceIcon = source.kind === 'document' ? FileText : MessageSquare;

  return (
    <li className="merge-proposal-card animate-fade-slide-in flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium text-gray-900 dark:text-white">{entity.name}</span>
        <span className="text-xs text-gray-500 dark:text-gray-400">{entity.entity_type}</span>
        <TierBadge tier={entity.circle_tier} />
        <span className="text-xs text-gray-600 dark:text-gray-300">
          {t('circles.descriptionProposals.visibleTo', { tier: tierLabel })}
        </span>
      </div>

      {hasText && (
        <div className="flex flex-col gap-1">
          <div className="flex items-center justify-between gap-2">
            <label
              htmlFor={editing ? textId : undefined}
              id={`${textId}-label`}
              className="text-xs font-medium text-gray-600 dark:text-gray-300"
            >
              {t('circles.descriptionProposals.proposedText')}
            </label>
            {editing ? (
              <button
                type="button"
                className="btn btn-ghost text-xs"
                onClick={() => { setDraft(proposed); setEditing(false); }}
                disabled={busy}
              >
                {t('circles.descriptionProposals.resetEdit')}
              </button>
            ) : (
              <button
                type="button"
                className="btn btn-ghost text-xs"
                onClick={() => setEditing(true)}
                disabled={busy}
              >
                {t('circles.descriptionProposals.edit')}
              </button>
            )}
          </div>
          {editing ? (
            <textarea
              id={textId}
              className="input w-full text-sm"
              rows={3}
              maxLength={1000}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              disabled={busy}
              aria-label={t('circles.descriptionProposals.editLabel', { name: entity.name })}
            />
          ) : (
            <p
              aria-labelledby={`${textId}-label`}
              className="whitespace-pre-wrap break-words text-sm text-gray-900 dark:text-gray-100"
            >
              {proposed}
            </p>
          )}
        </div>
      )}

      {proposal.proposed_types.length > 0 && (
        <div
          role="group"
          aria-label={t('circles.descriptionProposals.proposedTypes')}
          className="flex flex-col gap-1"
        >
          <span className="text-xs font-medium text-gray-600 dark:text-gray-300">
            {t('circles.descriptionProposals.proposedTypes')}
          </span>
          <div className="flex flex-wrap gap-1">
            {proposal.proposed_types.map((type) => {
              const on = chosen.has(type);
              return (
                <button
                  key={type}
                  type="button"
                  aria-pressed={on}
                  aria-label={t(
                    on ? 'circles.descriptionProposals.typeOn' : 'circles.descriptionProposals.typeOff',
                    { type },
                  )}
                  onClick={() => toggleType(type)}
                  disabled={busy}
                  className={`inline-flex items-center gap-1 rounded-full px-3 py-1 text-xs font-medium transition-colors ${
                    on
                      ? 'bg-primary-600 text-white'
                      : 'bg-gray-100 text-gray-600 line-through hover:bg-gray-200 dark:bg-gray-700 dark:text-gray-300 dark:hover:bg-gray-600'
                  }`}
                >
                  <span aria-hidden="true">{on ? '✓' : '–'}</span>
                  <span>{type}</span>
                </button>
              );
            })}
          </div>
        </div>
      )}

      <p className="flex items-center gap-2 text-xs text-gray-500 dark:text-gray-400">
        <SourceIcon className="h-4 w-4" aria-hidden="true" />
        <span>{sourceText()}</span>
      </p>

      <p className="merge-notice" role="note">
        <span aria-hidden="true">⚠</span>
        <span>
          {t(hasText
            ? 'circles.descriptionProposals.afterApproval'
            : 'circles.descriptionProposals.afterApprovalTypes')}
        </span>
      </p>

      {/* Sharing is the consequential act: Ablehnen first in the DOM, no nudge towards Freigeben. */}
      <div className="flex flex-row justify-end gap-2">
        <button type="button" className="btn btn-secondary" onClick={onReject} disabled={busy}>
          {t('circles.descriptionProposals.reject')}
        </button>
        <button
          type="button"
          className="btn btn-secondary"
          onClick={() => onApprove({
            ...(edited ? { description: draft.trim() } : {}),
            types: proposal.proposed_types.filter((type) => chosen.has(type)),
          })}
          disabled={busy || nothingChosen}
        >
          {t('circles.descriptionProposals.approve')}
        </button>
      </div>
    </li>
  );
}
