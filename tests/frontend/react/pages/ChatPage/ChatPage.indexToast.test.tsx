/**
 * The quick-action toast for "add to knowledge base" (#1829): the manual
 * index route now QUEUES the upload for the document worker, so the toast
 * says it is being added (status "queued") or that the knowledge base already
 * holds it ("duplicate"), or that a failed copy is retried ("requeued") —
 * not "added" before the worker ran. A result
 * without a status (an older server) keeps the old text.
 *
 * Harness as in ChatPage.hapticsHandlers.test.tsx: the real ChatPage, only
 * the quick-action result replaced.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '../../mocks/server';
import { BASE_URL } from '../../mocks/handlers';
import ChatPage from '../../../../../src/frontend/src/pages/ChatPage';
import { renderWithProviders } from '../../test-utils';
import type { AuthContextValue } from '../../../../../src/frontend/src/context/AuthContext';
import type { UseWakeWordResult } from '../../../../../src/frontend/src/hooks/useWakeWord';
import { adminAuthMock } from '../../test-auth-mock';

type HooksModule = typeof import('../../../../../src/frontend/src/pages/ChatPage/hooks');
type QuickActionResult = ReturnType<HooksModule['useQuickActions']>['actionResult'];

const quickAction: { result: QuickActionResult } = { result: null };

vi.mock('../../../../../src/frontend/src/pages/ChatPage/hooks', async () => {
  const actual = await vi.importActual<HooksModule>(
    '../../../../../src/frontend/src/pages/ChatPage/hooks',
  );
  const useAudioRecording: HooksModule['useAudioRecording'] = () => {
    return {
      recording: false,
      audioLevel: 0,
      silenceTimeRemaining: 0,
      processing: false,
      startRecording: async () => {},
      stopRecording: () => {},
      toggleRecording: () => {},
    };
  };
  const useQuickActions: HooksModule['useQuickActions'] = () => ({
    ...actual.useQuickActions(),
    actionResult: quickAction.result,
  });
  return { ...actual, useAudioRecording, useQuickActions };
});

vi.mock('../../../../../src/frontend/src/context/AuthContext', async () => {
  const actual = await vi.importActual<typeof import('../../../../../src/frontend/src/context/AuthContext')>(
    '../../../../../src/frontend/src/context/AuthContext',
  );
  return {
    ...actual,
    useAuth: (): AuthContextValue => ({
      ...adminAuthMock,
      features: { voice: true },
      isFeatureEnabled: () => true,
    }),
  };
});

const wakeWordMock: UseWakeWordResult = {
  isEnabled: false,
  isListening: false,
  isLoading: false,
  isReady: false,
  isAvailable: false,
  lastDetection: null,
  error: null,
  settings: { enabled: false, keyword: 'hey_jarvis', threshold: 0.5, audioFeedback: false },
  enable: async () => {},
  disable: async () => {},
  toggle: async () => {},
  pause: async () => {},
  resume: async () => {},
  setKeyword: async () => {},
  toggleKeyword: async () => {},
  setThreshold: () => {},
  availableKeywords: [{ id: 'hey_jarvis', label: 'Hey Jarvis', model: 'hey_jarvis_v0.1', description: 'pre-trained' }],
};

vi.mock('../../../../../src/frontend/src/hooks/useWakeWord', () => ({
  useWakeWord: (): UseWakeWordResult => wakeWordMock,
}));

// A socket that opens and swallows what it is sent.
class MockWebSocket {
  static OPEN = 1;
  readyState = 1;
  onopen: ((ev: Event) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  constructor(_url: string | URL) {
    setTimeout(() => this.onopen?.(new Event('open')), 0);
  }
  send(_data: string): void {}
  close(): void {}
}
(globalThis as unknown as { WebSocket: typeof WebSocket }).WebSocket =
  MockWebSocket as unknown as typeof WebSocket;

describe('ChatPage quick-action toast — index status', () => {
  beforeEach(() => {
    quickAction.result = null;
    server.use(
      http.get(`${BASE_URL}/api/knowledge/bases`, () => HttpResponse.json([])),
    );
  });

  it('queued: says the file is being added', async () => {
    quickAction.result = { type: 'indexing', success: true, message: 'Queued for indexing', indexStatus: 'queued' };
    renderWithProviders(<ChatPage />);
    expect(await screen.findByText('Wird zur Wissensdatenbank hinzugefügt …')).toBeInTheDocument();
    expect(screen.queryByText('Zur Wissensdatenbank hinzugefügt')).not.toBeInTheDocument();
  });

  it('requeued: says a new attempt is under way', async () => {
    quickAction.result = { type: 'indexing', success: true, message: 'Queued again', indexStatus: 'requeued' };
    renderWithProviders(<ChatPage />);
    expect(await screen.findByText('Neuer Versuch: wird zur Wissensdatenbank hinzugefügt …')).toBeInTheDocument();
  });

  it('duplicate: says the knowledge base already holds it', async () => {
    quickAction.result = { type: 'indexing', success: true, message: 'Already in this knowledge base', indexStatus: 'duplicate' };
    renderWithProviders(<ChatPage />);
    expect(await screen.findByText('Bereits in der Wissensdatenbank')).toBeInTheDocument();
  });

  it('no status: keeps the plain success text', async () => {
    quickAction.result = { type: 'indexing', success: true, message: 'ok' };
    renderWithProviders(<ChatPage />);
    expect(await screen.findByText('Zur Wissensdatenbank hinzugefügt')).toBeInTheDocument();
  });
});
