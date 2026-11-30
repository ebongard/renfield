import { KeyboardEvent, useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';

import type { CircleTier } from './TierBadge';
import { TIER_CLASS, TIER_SYMBOLS } from './TierBadge';

/**
 * 5-segment tier selector — symbol + label per segment. Keyboard-navigable
 * (arrow keys move selection AND focus); follows DESIGN.md tier visual language.
 */
interface TierPickerProps {
  value?: CircleTier | number;
  onChange: (tier: CircleTier) => void;
  disabled?: boolean;
  className?: string;
  /**
   * Render as a compact native <select> instead of a 5-pill radiogroup.
   * Used in dense list contexts (e.g. the review queue) where the 5-pill
   * row wraps onto two lines per atom and inflates the row height. The
   * pill version stays the default for the settings page where one
   * picker per page reads clearly.
   */
  variant?: 'pills' | 'compact';
  /**
   * Lowest tier offered. A federation pairing passes 1: tier 0 ("self") is
   * owner-only and must never be granted to another instance.
   */
  minTier?: CircleTier;
}

const ALL_TIERS: CircleTier[] = [0, 1, 2, 3, 4];

export default function TierPicker({ value, onChange, disabled = false, className = '', variant = 'pills', minTier = 0 }: TierPickerProps) {
  const { t } = useTranslation();
  const tiers = ALL_TIERS.filter((tier) => tier >= minTier);
  // A value below the floor (e.g. a parent's 0 with minTier=1) is shown as
  // the floor: no blank select, and one pill stays reachable by Tab.
  const shown: CircleTier = Math.max(minTier, value ?? minTier) as CircleTier;
  const buttonRefs = useRef<Array<HTMLButtonElement | null>>([]);

  // Track which tier *we* just moved to via keyboard so we can restore focus
  // after React re-renders with the new selection. Without this, roving-tabindex
  // leaves focus on the previously-selected (now tabindex=-1) button and the
  // user can't arrow past the end.
  const pendingFocusTier = useRef<CircleTier | null>(null);

  useEffect(() => {
    if (pendingFocusTier.current != null) {
      const tier = pendingFocusTier.current;
      pendingFocusTier.current = null;
      buttonRefs.current[tier]?.focus();
    }
  }, [value]);

  // 🛑 EVERY hook stands BEFORE this exit. Until 2026-09-27
  // `pendingFocusTier` and the `useEffect` STOOD BEHIND it: with
  // `variant="compact"` the component used to return early and call two fewer
  // hooks. React tracks hooks by call order, not by name -- if an instance
  // switches variant, the whole hook state shifts and React throws "Rendered
  // fewer hooks than expected". It only stayed latent because all four call
  // sites set the variant as a literal (PairInitiatorModal,
  // PairResponderModal, TierControlPopover: "pills"; WissenDetailDrawer:
  // "compact"). The first variable variant would be a crash.
  if (variant === 'compact') {
    const current: CircleTier = shown;
    return (
      <select
        aria-label={t('circles.tierPickerLabel')}
        value={current}
        disabled={disabled}
        onChange={(e) => onChange(Number(e.target.value) as CircleTier)}
        className={`text-xs font-medium px-2 py-1 rounded-md border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-800 text-gray-900 dark:text-gray-100 focus:outline-hidden focus:ring-2 focus:ring-primary-500 disabled:opacity-50 disabled:cursor-not-allowed ${className}`}
      >
        {tiers.map((tier) => (
          <option key={tier} value={tier}>
            {TIER_SYMBOLS[tier]} {t(`circles.tier.${tier}`)}
          </option>
        ))}
      </select>
    );
  }

  const move = (newTier: number): void => {
    if (disabled) return;
    const clamped = Math.max(minTier, Math.min(4, newTier)) as CircleTier;
    pendingFocusTier.current = clamped;
    onChange(clamped);
  };

  const handleKey = (e: KeyboardEvent<HTMLButtonElement>, tier: CircleTier): void => {
    if (disabled) return;
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
      e.preventDefault();
      move(tier + 1);
    } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
      e.preventDefault();
      move(tier - 1);
    } else if (e.key === 'Home') {
      e.preventDefault();
      move(minTier);
    } else if (e.key === 'End') {
      e.preventDefault();
      move(4);
    } else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      onChange(tier);
    }
  };

  // Roving tabindex: only one button is tabbable. Default to the selected
  // one, or the lowest offered tier if `value` is undefined.
  const focusedTier: CircleTier = shown;

  return (
    <div
      role="radiogroup"
      aria-label={t('circles.tierPickerLabel')}
      className={`flex flex-wrap gap-2 ${className}`}
    >
      {tiers.map((tier) => {
        const selected = value === tier;
        return (
          <button
            key={tier}
            ref={(el) => { buttonRefs.current[tier] = el; }}
            type="button"
            role="radio"
            aria-checked={selected}
            disabled={disabled}
            onClick={() => !disabled && onChange(tier)}
            onKeyDown={(e) => handleKey(e, tier)}
            tabIndex={tier === focusedTier ? 0 : -1}
            className={`tier-badge ${TIER_CLASS[tier]} cursor-pointer
                        ${selected ? 'ring-2 ring-accent-500 ring-offset-1 dark:ring-offset-gray-900' : ''}
                        ${disabled ? 'opacity-50 cursor-not-allowed' : 'hover:scale-105 transition-transform'}`}
          >
            <span aria-hidden="true" className="font-bold">{TIER_SYMBOLS[tier]}</span>
            <span>{t(`circles.tier.${tier}`)}</span>
          </button>
        );
      })}
    </div>
  );
}
