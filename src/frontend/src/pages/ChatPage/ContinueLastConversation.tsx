import { useTranslation } from 'react-i18next';
import { History } from 'lucide-react';
import { useFeatureFlags } from '../../api/resources/brain';
import { useChatContext } from './context/ChatContext';
import type { Conversation } from '../../types/chat';

const DEFAULT_WINDOW_MINUTES = 60;

/**
 * The user's most recent conversation other than `currentSessionId`, when its
 * last activity lies within `windowMinutes` of `now`. Otherwise null.
 */
export function recentOtherConversation(
  conversations: Conversation[],
  currentSessionId: string | null,
  windowMinutes: number,
  now: number,
): Conversation | null {
  const cutoff = now - windowMinutes * 60_000;
  let best: Conversation | null = null;
  let bestAt = -Infinity;
  for (const conv of conversations) {
    if (conv.session_id === currentSessionId) continue;
    const at = Date.parse(conv.updated_at);
    if (Number.isNaN(at) || at < cutoff) continue;
    if (at > bestAt) {
      best = conv;
      bestAt = at;
    }
  }
  return best;
}

/**
 * "Continue last conversation" on the empty state of a new chat (dark behind
 * CHAT_CONTINUE_LAST_ENABLED). A click only switches to that conversation —
 * the same path as the sidebar, so the session_id is reused and the server
 * checks ownership. It sends nothing and copies nothing into the new chat.
 */
export default function ContinueLastConversation() {
  const { t } = useTranslation();
  const { data: features } = useFeatureFlags();
  const { conversations, sessionId, switchConversation } = useChatContext();

  if (!features?.chat_continue_last_enabled) return null;
  const windowMinutes = features.chat_continue_last_window_minutes ?? DEFAULT_WINDOW_MINUTES;
  const last = recentOtherConversation(conversations, sessionId, windowMinutes, Date.now());
  if (!last) return null;

  const title = last.preview || t('chat.newConversation');
  return (
    <div className="flex justify-center mb-4">
      <button
        type="button"
        onClick={() => { void switchConversation(last.session_id); }}
        className="btn-secondary min-h-[44px] max-w-full text-sm"
      >
        <History className="w-4 h-4 shrink-0" aria-hidden="true" />
        <span className="truncate">{t('chat.continueLast', { title })}</span>
      </button>
    </div>
  );
}
