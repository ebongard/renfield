import type { TFunction } from 'i18next';

import { daysUntil } from './frist';

/**
 * The agenda's distance label for a deadline ("in 3 Tagen · 09.06.2026"),
 * shared by document obligations and the ones a plugin contributes. Empty for
 * a missing date; the bare date when the ISO string cannot be read.
 */
export function fristLabel(iso: string | null | undefined, now: Date, t: TFunction, locale: string): string {
  if (!iso) return '';
  const days = daysUntil(iso, now);
  const absDate = new Date(`${iso.slice(0, 10)}T00:00:00`).toLocaleDateString(locale, {
    dateStyle: 'medium',
  });
  if (Number.isNaN(days)) return absDate;
  if (days < 0) return t('obligations.frist.overdue', { count: -days, date: absDate });
  if (days === 0) return t('obligations.frist.today', { date: absDate });
  return t('obligations.frist.future', { count: days, date: absDate });
}
