import { useState, useCallback } from 'react';
import type { AxiosError } from 'axios';
import apiClient from '../../../utils/axios';

type ActionKind = 'indexing' | 'paperless' | 'email' | 'both' | 'simba' | 'paperless_simba';

/** Outcome of POST /upload/{id}/index: handed to the document worker, handed
 * to it again (the knowledge base's copy of the same file had failed), or the
 * file is already in the knowledge base. Indexing itself finishes later and is
 * pushed over the chat WebSocket (document_ready / document_error). */
export type IndexStatus = 'queued' | 'requeued' | 'duplicate';

interface ActionResult {
  type: ActionKind;
  success: boolean;
  message: string;
  indexStatus?: IndexStatus;
}

type ActionLoading = Record<string, ActionKind>;

interface ActionResponse {
  message: string;
}

interface IndexActionResponse extends ActionResponse {
  status?: IndexStatus | null;
}

const detailFromError = (error: unknown, fallback: string): string => {
  const axiosErr = error as AxiosError<{ detail?: string }> | undefined;
  return axiosErr?.response?.data?.detail ?? fallback;
};

export function useQuickActions() {
  const [actionLoading, setActionLoading] = useState<ActionLoading>({});
  const [actionResult, setActionResult] = useState<ActionResult | null>(null);

  const indexToKb = useCallback(async (uploadId: string, knowledgeBaseId: string | number) => {
    setActionLoading((prev) => ({ ...prev, [uploadId]: 'indexing' }));
    try {
      const response = await apiClient.post<IndexActionResponse>(`/api/chat/upload/${uploadId}/index`, {
        knowledge_base_id: knowledgeBaseId,
      });
      setActionResult({
        type: 'indexing',
        success: true,
        message: response.data.message,
        indexStatus: response.data.status ?? undefined,
      });
    } catch (error) {
      const axiosErr = error as AxiosError<{ detail?: string }> | undefined;
      const status = axiosErr?.response?.status;
      const detail = detailFromError(error, 'Unknown error');
      if (status === 409) {
        // Already indexed (e.g. by auto-index) — treat as success
        setActionResult({ type: 'indexing', success: true, message: detail, indexStatus: 'duplicate' });
      } else {
        setActionResult({ type: 'indexing', success: false, message: detail });
      }
    } finally {
      setActionLoading((prev) => {
        const next = { ...prev };
        delete next[uploadId];
        return next;
      });
    }
  }, []);

  const sendToPaperless = useCallback(async (uploadId: string) => {
    setActionLoading((prev) => ({ ...prev, [uploadId]: 'paperless' }));
    try {
      const response = await apiClient.post<ActionResponse>(`/api/chat/upload/${uploadId}/paperless`);
      setActionResult({ type: 'paperless', success: true, message: response.data.message });
    } catch (error) {
      setActionResult({ type: 'paperless', success: false, message: detailFromError(error, 'Unknown error') });
    } finally {
      setActionLoading((prev) => {
        const next = { ...prev };
        delete next[uploadId];
        return next;
      });
    }
  }, []);

  const sendToBoth = useCallback(
    async (uploadId: string, knowledgeBaseId: string | number) => {
      // Forward the same upload to BOTH Paperless and the KB in parallel.
      // The two backend endpoints operate on independent state (Paperless
      // task queue vs. RAG document index), so they can run concurrently.
      // We report success only if both succeed; on partial failure the
      // listener sees the error message naming which side failed and can
      // retry the failed one via the per-action menu items below.
      setActionLoading((prev) => ({ ...prev, [uploadId]: 'both' }));
      try {
        const [paperlessRes, indexRes] = await Promise.allSettled([
          apiClient.post<ActionResponse>(`/api/chat/upload/${uploadId}/paperless`),
          apiClient.post<IndexActionResponse>(`/api/chat/upload/${uploadId}/index`, {
            knowledge_base_id: knowledgeBaseId,
          }),
        ]);

        const paperlessOk = paperlessRes.status === 'fulfilled';
        // 409 from /index means the doc is already indexed (auto-index ran);
        // treat as success consistent with the standalone indexToKb branch.
        const indexOk =
          indexRes.status === 'fulfilled' ||
          (indexRes.status === 'rejected' &&
            (indexRes.reason as AxiosError | undefined)?.response?.status === 409);

        if (paperlessOk && indexOk) {
          setActionResult({ type: 'both', success: true, message: '' });
        } else {
          const failures: string[] = [];
          if (!paperlessOk) {
            failures.push(
              detailFromError(
                (paperlessRes as PromiseRejectedResult).reason,
                'Paperless failed',
              ),
            );
          }
          if (!indexOk) {
            failures.push(
              detailFromError(
                (indexRes as PromiseRejectedResult).reason,
                'Indexing failed',
              ),
            );
          }
          setActionResult({ type: 'both', success: false, message: failures.join(' | ') });
        }
      } finally {
        setActionLoading((prev) => {
          const next = { ...prev };
          delete next[uploadId];
          return next;
        });
      }
    },
    [],
  );

  const sendViaEmail = useCallback(
    async (uploadId: string, to: string, subject: string, body: string) => {
      setActionLoading((prev) => ({ ...prev, [uploadId]: 'email' }));
      try {
        const response = await apiClient.post<ActionResponse>(`/api/chat/upload/${uploadId}/email`, {
          to,
          subject,
          body,
        });
        setActionResult({ type: 'email', success: true, message: response.data.message });
      } catch (error) {
        setActionResult({ type: 'email', success: false, message: detailFromError(error, 'Unknown error') });
      } finally {
        setActionLoading((prev) => {
          const next = { ...prev };
          delete next[uploadId];
          return next;
        });
      }
    },
    [],
  );

  const sendToSimba = useCallback(
    async (uploadId: string, category: string, type: string) => {
      setActionLoading((prev) => ({ ...prev, [uploadId]: 'simba' }));
      try {
        const response = await apiClient.post<ActionResponse>(`/api/chat/upload/${uploadId}/simba`, {
          category,
          type,
        });
        setActionResult({ type: 'simba', success: true, message: response.data.message });
      } catch (error) {
        setActionResult({ type: 'simba', success: false, message: detailFromError(error, 'Simba failed') });
      } finally {
        setActionLoading((prev) => {
          const next = { ...prev };
          delete next[uploadId];
          return next;
        });
      }
    },
    [],
  );

  const sendToPaperlessAndSimba = useCallback(
    async (uploadId: string, category: string, type: string) => {
      // Forward to BOTH Paperless (OCR/archive) and Simba (tax accountant) in
      // parallel — independent backends. Success only if both succeed; on partial
      // failure the message names which side failed so the user can retry it.
      setActionLoading((prev) => ({ ...prev, [uploadId]: 'paperless_simba' }));
      try {
        const [paperlessRes, simbaRes] = await Promise.allSettled([
          apiClient.post<ActionResponse>(`/api/chat/upload/${uploadId}/paperless`),
          apiClient.post<ActionResponse>(`/api/chat/upload/${uploadId}/simba`, { category, type }),
        ]);
        const paperlessOk = paperlessRes.status === 'fulfilled';
        const simbaOk = simbaRes.status === 'fulfilled';
        if (paperlessOk && simbaOk) {
          setActionResult({ type: 'paperless_simba', success: true, message: '' });
        } else {
          const failures: string[] = [];
          if (!paperlessOk) {
            failures.push(detailFromError((paperlessRes as PromiseRejectedResult).reason, 'Paperless failed'));
          }
          if (!simbaOk) {
            failures.push(detailFromError((simbaRes as PromiseRejectedResult).reason, 'Simba failed'));
          }
          setActionResult({ type: 'paperless_simba', success: false, message: failures.join(' | ') });
        }
      } finally {
        setActionLoading((prev) => {
          const next = { ...prev };
          delete next[uploadId];
          return next;
        });
      }
    },
    [],
  );

  const clearResult = useCallback(() => {
    setActionResult(null);
  }, []);

  return {
    actionLoading,
    actionResult,
    clearResult,
    indexToKb,
    sendToPaperless,
    sendToBoth,
    sendToSimba,
    sendToPaperlessAndSimba,
    sendViaEmail,
  };
}
