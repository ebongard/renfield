/**
 * useQuickActions.indexToKb — the manual "add to knowledge base" action now
 * QUEUES the upload for the document worker (#1829). The hook carries the
 * server's `status` ("queued" / "duplicate") into the action result so the
 * toast does not claim "added" before the worker has run; a 409 (already
 * linked) is reported as a duplicate.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';

import { useQuickActions } from '../../../../../src/frontend/src/pages/ChatPage/hooks/useQuickActions';
import apiClient from '../../../../../src/frontend/src/utils/axios';

vi.mock('../../../../../src/frontend/src/utils/axios', () => ({
  default: {
    post: vi.fn(),
    get: vi.fn(),
  },
}));

const mockedPost = vi.mocked(apiClient.post);

describe('useQuickActions.indexToKb — index status', () => {
  beforeEach(() => {
    mockedPost.mockReset();
  });

  it('carries "queued" from the response into the result', async () => {
    mockedPost.mockResolvedValueOnce({
      data: { success: true, status: 'queued', message: 'Queued for indexing', document_id: 5 },
    });
    const { result } = renderHook(() => useQuickActions());

    await act(async () => {
      await result.current.indexToKb('12', 3);
    });

    expect(mockedPost).toHaveBeenCalledWith('/api/chat/upload/12/index', { knowledge_base_id: 3 });
    expect(result.current.actionResult).toEqual({
      type: 'indexing',
      success: true,
      message: 'Queued for indexing',
      indexStatus: 'queued',
    });
  });

  it('carries "duplicate" from the response into the result', async () => {
    mockedPost.mockResolvedValueOnce({
      data: { success: true, status: 'duplicate', message: 'Already in this knowledge base' },
    });
    const { result } = renderHook(() => useQuickActions());

    await act(async () => {
      await result.current.indexToKb('12', 3);
    });

    expect(result.current.actionResult?.indexStatus).toBe('duplicate');
    expect(result.current.actionResult?.success).toBe(true);
  });

  it('carries "requeued" from the response into the result', async () => {
    mockedPost.mockResolvedValueOnce({
      data: { success: true, status: 'requeued', message: 'Queued again after a failed attempt' },
    });
    const { result } = renderHook(() => useQuickActions());

    await act(async () => {
      await result.current.indexToKb('12', 3);
    });

    expect(result.current.actionResult?.indexStatus).toBe('requeued');
  });

  it('reports a 409 (already linked) as a duplicate success', async () => {
    mockedPost.mockRejectedValueOnce({ response: { status: 409, data: { detail: 'Already indexed' } } });
    const { result } = renderHook(() => useQuickActions());

    await act(async () => {
      await result.current.indexToKb('12', 3);
    });

    expect(result.current.actionResult).toEqual({
      type: 'indexing',
      success: true,
      message: 'Already indexed',
      indexStatus: 'duplicate',
    });
  });

  it('reports a worker outage (503) as a failure with its detail', async () => {
    mockedPost.mockRejectedValueOnce({
      response: { status: 503, data: { detail: 'Document worker unavailable' } },
    });
    const { result } = renderHook(() => useQuickActions());

    await act(async () => {
      await result.current.indexToKb('12', 3);
    });

    expect(result.current.actionResult).toEqual({
      type: 'indexing',
      success: false,
      message: 'Document worker unavailable',
    });
  });

  it('sendToBoth counts a queued index as success', async () => {
    mockedPost
      .mockResolvedValueOnce({ data: { success: true, message: 'sent' } })
      .mockResolvedValueOnce({ data: { success: true, status: 'queued', message: 'Queued for indexing' } });
    const { result } = renderHook(() => useQuickActions());

    await act(async () => {
      await result.current.sendToBoth('12', 3);
    });

    expect(mockedPost).toHaveBeenCalledWith('/api/chat/upload/12/index', { knowledge_base_id: 3 });
    expect(result.current.actionResult).toEqual({ type: 'both', success: true, message: '' });
  });
});
