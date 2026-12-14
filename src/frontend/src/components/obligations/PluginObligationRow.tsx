import { useTranslation } from 'react-i18next';

import type { PluginObligation } from '../../api/resources/brain';
import { fristLabel } from '../../utils/fristLabel';

/**
 * One obligation a plugin contributes (#1748), in the agenda next to the
 * document obligations: title · frist-distance, the detail below. Title and
 * detail are plain text from the plugin and are rendered as text. No
 * Bestätigen and no source document — it ends when the plugin says so.
 */
interface PluginObligationRowProps {
  obligation: PluginObligation;
  now: Date;
}

export default function PluginObligationRow({ obligation, now }: PluginObligationRowProps) {
  const { t, i18n } = useTranslation();
  const locale = i18n.language === 'de' ? 'de-DE' : 'en-US';
  const label = fristLabel(obligation.due, now, t, locale);

  return (
    <div className="flex-1 min-w-0 space-y-1">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
        <span className="font-medium text-gray-900 dark:text-white">{obligation.title}</span>
        {label && (
          <>
            <span aria-hidden="true" className="text-gray-300 dark:text-gray-600">·</span>
            <span className="text-gray-500 dark:text-gray-400">{label}</span>
          </>
        )}
      </div>
      {obligation.detail && (
        <p className="text-xs text-gray-500 dark:text-gray-400">{obligation.detail}</p>
      )}
    </div>
  );
}
