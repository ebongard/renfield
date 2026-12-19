/**
 * "Continue last conversation" on the empty state of a new chat.
 *
 * Dark behind chat_continue_last_enabled. Shown only when the user has a
 * conversation OTHER than the current session whose last activity lies within
 * chat_continue_last_window_minutes. A click switches to it (switchConversation)
 * and sends nothing.
 */
import { describe, it, expect, vi, beforeAll, afterEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { http, HttpResponse } from 'msw';

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
});

import ChatMessages from '../../../../src/frontend/src/pages/ChatPage/ChatMessages';
import { recentOtherConversation, parseServerTime } from '../../../../src/frontend/src/pages/ChatPage/ContinueLastConversation';
import { renderWithRouter } from '../test-utils';
import {
  useChatContext,
  type ChatContextValue,
} from '../../../../src/frontend/src/pages/ChatPage/context/ChatContext';
import type { Conversation } from '../../../../src/frontend/src/types/chat';
import { buildChatContextValue } from '../test-chat-mock';
import { server } from '../mocks/server';
import i18n from '../../../../src/frontend/src/i18n';

const BASE_URL = 'http://localhost:8000';

vi.mock('../../../../src/frontend/src/pages/ChatPage/context/ChatContext', async () => {
  const actual = await vi.importActual<
    typeof import('../../../../src/frontend/src/pages/ChatPage/context/ChatContext')
  >('../../../../src/frontend/src/pages/ChatPage/context/ChatContext');
  return { ...actual, useChatContext: vi.fn<() => ChatContextValue>() };
});

function features(enabled: boolean, windowMinutes = 60): void {
  server.use(
    http.get(`${BASE_URL}/api/config/features`, () =>
      HttpResponse.json({
        schicht_a_extraction_enabled: false,
        wissen_workspace_enabled: false,
        chat_starters: ['Starter A'],
        command_palette_enabled: false,
        role_surfacing_enabled: false,
        message_search_enabled: false,
        chat_continue_last_enabled: enabled,
        chat_continue_last_window_minutes: windowMinutes,
        artifacts_typed_enabled: false,
        room_handoff_enabled: false,
        chat_branching_enabled: false,
        projects_enabled: false,
        notes_enabled: false,
        meeting_transcription_enabled: false,
        meeting_minutes_enabled: false,
      }),
    ),
  );
}

function conv(session_id: string, minutesAgo: number, preview = `Gespräch ${session_id}`): Conversation {
  const at = new Date(Date.now() - minutesAgo * 60_000).toISOString();
  return { session_id, preview, message_count: 4, created_at: at, updated_at: at };
}

function emptyChat(conversations: Conversation[], sessionId: string | null = 'new-session') {
  const switchConversation = vi.fn(async () => {});
  const sendMessage = vi.fn(async () => {});
  vi.mocked(useChatContext).mockReturnValue(
    buildChatContextValue({ messages: [], conversations, sessionId, switchConversation, sendMessage }),
  );
  return { switchConversation, sendMessage };
}

const label = (title: string) => i18n.t('chat.continueLast', { title });

afterEach(() => vi.clearAllMocks());

describe('ChatMessages — continue last conversation', () => {
  it('offers the most recent other conversation and switches to it without sending', async () => {
    const { switchConversation, sendMessage } = emptyChat([
      conv('older', 30, 'Älteres Gespräch'),
      conv('recent', 5, 'Heizung im Bad'),
    ]);
    features(true);
    renderWithRouter(<ChatMessages />);

    const button = await screen.findByRole('button', { name: label('Heizung im Bad') });
    fireEvent.click(button);

    expect(switchConversation).toHaveBeenCalledWith('recent');
    expect(sendMessage).not.toHaveBeenCalled();
  });

  it('is not shown while the flag is off', async () => {
    emptyChat([conv('recent', 5, 'Heizung im Bad')]);
    features(false);
    renderWithRouter(<ChatMessages />);

    // Wait until the features have arrived (the starters come from them).
    await waitFor(() => expect(screen.getByText('Starter A')).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: label('Heizung im Bad') })).not.toBeInTheDocument();
  });

  it('is not shown when the only other conversation is older than the window', async () => {
    emptyChat([conv('stale', 90, 'Altes Thema')]);
    features(true, 60);
    renderWithRouter(<ChatMessages />);

    await waitFor(() => expect(screen.getByText('Starter A')).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: label('Altes Thema') })).not.toBeInTheDocument();
  });

  it('is not shown when the only recent conversation is the current session', async () => {
    emptyChat([conv('current', 1, 'Dieses Gespräch')], 'current');
    features(true);
    renderWithRouter(<ChatMessages />);

    await waitFor(() => expect(screen.getByText('Starter A')).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: label('Dieses Gespräch') })).not.toBeInTheDocument();
  });
});

describe('recentOtherConversation', () => {
  const now = Date.parse('2026-12-19T10:00:00Z');
  const at = (iso: string, id: string): Conversation => ({
    session_id: id, preview: id, message_count: 1, created_at: iso, updated_at: iso,
  });

  it('picks the newest conversation inside the window, skipping the current one', () => {
    const list = [
      at('2026-12-19T09:59:00Z', 'current'),
      at('2026-12-19T09:30:00Z', 'b'),
      at('2026-12-19T09:50:00Z', 'a'),
    ];
    expect(recentOtherConversation(list, 'current', 60, now)?.session_id).toBe('a');
  });

  it('includes the window edge and excludes anything older or unparseable', () => {
    expect(recentOtherConversation([at('2026-12-19T09:00:00Z', 'edge')], null, 60, now)?.session_id)
      .toBe('edge');
    expect(recentOtherConversation([at('2026-12-19T08:59:59Z', 'old')], null, 60, now)).toBeNull();
    expect(recentOtherConversation([at('not a date', 'bad')], null, 60, now)).toBeNull();
  });
});

describe('parseServerTime', () => {
  const savedTz = process.env.TZ;
  afterEach(() => { process.env.TZ = savedTz; });

  it('reads a zoneless backend timestamp as UTC, also in a non-UTC browser zone', () => {
    process.env.TZ = 'Europe/Berlin';
    expect(parseServerTime('2026-12-19T09:00:00')).toBe(Date.parse('2026-12-19T09:00:00Z'));
    expect(parseServerTime('2026-12-19T09:00:00.123456')).toBe(Date.parse('2026-12-19T09:00:00.123Z'));
  });

  it('keeps an explicit zone', () => {
    process.env.TZ = 'Europe/Berlin';
    expect(parseServerTime('2026-12-19T09:00:00Z')).toBe(Date.parse('2026-12-19T09:00:00Z'));
    expect(parseServerTime('2026-12-19T10:00:00+01:00')).toBe(Date.parse('2026-12-19T09:00:00Z'));
  });

  it('counts a zoneless conversation from five minutes ago as recent', () => {
    process.env.TZ = 'Europe/Berlin';
    const now = Date.parse('2026-12-19T10:00:00Z');
    const naive = '2026-12-19T09:55:00';  // what GET /conversations sends
    const conv = { session_id: 'a', preview: 'a', message_count: 1, created_at: naive, updated_at: naive };
    expect(recentOtherConversation([conv], null, 60, now)?.session_id).toBe('a');
  });
});
