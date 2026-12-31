import { useQueryClient } from '@tanstack/react-query';

import apiClient from '../../utils/axios';
import { useApiQuery, useApiMutation } from '../hooks';
import { keys, STALE } from '../keys';
import type { DocPages } from '../../components/knowledge/StatusBadge';

export type DocStatus =
  | 'pending'
  | 'processing'
  | 'completed'
  | 'failed'
  | 'split_pending'
  | 'split_review'
  | 'split_archived';
export type StatusFilter = DocStatus | 'all';

/** The caller's standing on a KB: `owner`, a share level, or null (public read). */
export type KbPermission = 'owner' | KbShareLevel;

export interface KnowledgeBaseRow {
  id: number;
  name: string;
  description?: string | null;
  document_count?: number;
  owner_id?: number | null;
  owner_username?: string | null;
  permission?: KbPermission | null;
  /** May delete DOCUMENTS here: owner, kb.all, or a share with the delete switch. */
  can_delete?: boolean;
  /** May delete the KB itself (and set the delete switch): owner or kb.all only. */
  can_delete_kb?: boolean;
}

export type KbShareLevel = 'read' | 'write' | 'admin';

/**
 * One row of a KB's share list (`GET /bases/{id}/permissions`); `id` is the
 * grantee's user id. `kind` tells a real KB share (absent = `kb_share`) from a
 * grantee who holds only per-document grants on documents of the KB
 * (`document_grants`, `documents` of them): no KB level, never the switch.
 */
export interface KbShare {
  id: number;
  user_id: number;
  username: string;
  permission: KbShareLevel | null;
  granted_by: number | null;
  granted_by_username: string | null;
  created_at: string;
  can_delete: boolean;
  kind?: 'kb_share' | 'document_grants';
  documents?: number;
}

/** A real KB share — the row carries a level. */
export type KbLevelShare = KbShare & { permission: KbShareLevel };

export function isKbLevelShare(share: KbShare): share is KbLevelShare {
  return share.kind !== 'document_grants' && share.permission !== null;
}

export interface KnowledgeStats {
  document_count: number;
  completed_documents: number;
  chunk_count: number;
  knowledge_base_count: number;
}

export interface SearchChunk {
  content: string;
  page_number?: number | null;
  section_title?: string | null;
}

export interface SearchResultDocument {
  id: number;
  filename: string;
}

export interface SearchResultChunk {
  document: SearchResultDocument;
  chunk: SearchChunk;
  similarity: number;
}

export interface DocumentRow {
  id: number;
  filename: string;
  status: DocStatus;
  stage?: string | null;
  pages?: DocPages | null;
  queue_position?: number | null;
  file_type?: string;
  knowledge_base_id?: number;
  error_message?: string;
  size_bytes?: number;
  file_size?: number;
  page_count?: number;
  chunk_count?: number;
  title?: string;
  // UI display name from the backend: LLM-synthesized facts title → metadata
  // title → filename. Prefer this over title/filename when rendering.
  display_name?: string;
  created_at?: string;
  /** The document's own date (invoice/letter date) for the Dokumentdatum sort;
   *  null when none derivable. Distinct from created_at (import). */
  document_date?: string | null;
  /** Ready-made link to the document in Paperless; null while filing is
   *  still running, and permanently null for a duplicate (which has no id of
   *  its own). The backend composes it -- the frontend does not know the
   *  Paperless address. */
  paperless_url?: string | null;
  /** Integration upload status for the per-row icons. */
  in_paperless?: boolean;
  /** Filed in Paperless, but the link is withheld (no `mcp.paperless.read`). */
  paperless_link_withheld?: boolean;
  in_simba?: boolean;
  // Circle visibility (tier-control UX). circle_tier is the document's tier
  // (0 self … 4 public); atom_id is its atoms-row UUID (null on legacy docs).
  circle_tier?: number;
  atom_id?: string | null;
  /** Whether the caller may delete this document (the document list computes
   *  the backend's per-document rule); absent where an endpoint does not. */
  can_delete?: boolean | null;
}

export type DocSortKey = 'name' | 'imported' | 'document_date';
export type SortOrder = 'asc' | 'desc';

interface DocsFilter {
  knowledgeBaseId: number | null;
  statusFilter: StatusFilter;
  /** Ranked hybrid document search (name + facts + content). Empty → recency list. */
  q?: string;
  /** Sort key + direction; default (undefined) = recency. */
  sortBy?: DocSortKey | null;
  sortOrder?: SortOrder;
}

async function fetchDocuments({ knowledgeBaseId, statusFilter, q, sortBy, sortOrder }: DocsFilter): Promise<DocumentRow[]> {
  const params: Record<string, unknown> = {};
  if (knowledgeBaseId) params.knowledge_base_id = knowledgeBaseId;
  if (statusFilter !== 'all') params.status = statusFilter;
  if (q && q.trim()) params.q = q.trim();
  if (sortBy) {
    params.sort = sortBy;
    params.order = sortOrder ?? 'desc';
  }
  const response = await apiClient.get<DocumentRow[]>('/api/knowledge/documents', { params });
  return response.data ?? [];
}

async function fetchKnowledgeBases(): Promise<KnowledgeBaseRow[]> {
  const response = await apiClient.get<KnowledgeBaseRow[]>('/api/knowledge/bases');
  return response.data ?? [];
}

async function fetchStats(): Promise<KnowledgeStats> {
  const response = await apiClient.get<KnowledgeStats>('/api/knowledge/stats');
  return response.data;
}

interface SearchInput {
  query: string;
  knowledgeBaseId: number | null;
  topK?: number;
}

async function searchKnowledgeRequest(input: SearchInput): Promise<SearchResultChunk[]> {
  const response = await apiClient.post<{ results: SearchResultChunk[] }>('/api/knowledge/search', {
    query: input.query,
    top_k: input.topK ?? 5,
    knowledge_base_id: input.knowledgeBaseId,
  });
  return response.data.results ?? [];
}

interface CreateKbInput {
  name: string;
  description: string | null;
}

async function createKnowledgeBaseRequest(input: CreateKbInput): Promise<KnowledgeBaseRow> {
  const response = await apiClient.post<KnowledgeBaseRow>('/api/knowledge/bases', input);
  return response.data;
}

async function deleteKnowledgeBaseRequest(id: number): Promise<void> {
  await apiClient.delete(`/api/knowledge/bases/${id}`);
}

async function deleteDocumentRequest(id: number): Promise<void> {
  await apiClient.delete(`/api/knowledge/documents/${id}`);
}

async function reindexDocumentRequest(id: number): Promise<DocumentRow> {
  // Async since #async-reindex: returns 202 + the doc row in `pending` so the
  // caller can poll it to completion (was a synchronous, timeout-prone call).
  const response = await apiClient.post<DocumentRow>(`/api/knowledge/documents/${id}/reindex`);
  return response.data;
}

interface MoveDocumentsInput {
  documentIds: number[];
  targetKbId: number;
}

async function moveDocumentsRequest({ documentIds, targetKbId }: MoveDocumentsInput): Promise<{ moved_count: number }> {
  const response = await apiClient.post<{ moved_count: number }>('/api/knowledge/documents/move', {
    document_ids: documentIds,
    target_knowledge_base_id: targetKbId,
  });
  return response.data;
}

async function setDocumentTierRequest({ id, tier }: { id: number; tier: number }): Promise<DocumentRow> {
  const response = await apiClient.patch<DocumentRow>(`/api/knowledge/documents/${id}/tier`, { tier });
  return response.data;
}

async function bulkSetDocumentTierRequest(
  { ids, tier }: { ids: number[]; tier: number },
): Promise<{ updated_count: number }> {
  const response = await apiClient.post<{ updated_count: number }>('/api/knowledge/documents/tier', {
    document_ids: ids,
    tier,
  });
  return response.data;
}

async function fetchKbShares(kbId: number): Promise<KbShare[]> {
  const response = await apiClient.get<KbShare[]>(`/api/knowledge/bases/${kbId}/permissions`);
  return response.data ?? [];
}

export interface ShareKbInput {
  kbId: number;
  userId: number;
  permission: KbShareLevel;
  /** Omitted = keep the stored switch. Only the owner / kb.all may send it. */
  canDelete?: boolean;
}

async function shareKbRequest({ kbId, userId, permission, canDelete }: ShareKbInput): Promise<KbShare> {
  const body: { user_id: number; permission: KbShareLevel; can_delete?: boolean } = {
    user_id: userId,
    permission,
  };
  if (canDelete !== undefined) body.can_delete = canDelete;
  const response = await apiClient.post<KbShare>(`/api/knowledge/bases/${kbId}/share`, body);
  return response.data;
}

async function revokeKbShareRequest({ kbId, userId }: { kbId: number; userId: number }): Promise<void> {
  await apiClient.delete(`/api/knowledge/bases/${kbId}/permissions/${userId}`);
}

export function useKbSharesQuery(kbId: number, enabled = true) {
  return useApiQuery(
    {
      queryKey: keys.knowledge.permissions(kbId),
      queryFn: () => fetchKbShares(kbId),
      staleTime: STALE.DEFAULT,
      enabled,
    },
    'common.error',
  );
}

export function useShareKnowledgeBase() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: shareKbRequest,
      onSuccess: (_data, vars) => {
        queryClient.invalidateQueries({ queryKey: keys.knowledge.permissions(vars.kbId) });
      },
    },
    'common.error',
  );
}

export function useRevokeKbShare() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: revokeKbShareRequest,
      onSuccess: (_data, vars) => {
        queryClient.invalidateQueries({ queryKey: keys.knowledge.permissions(vars.kbId) });
      },
    },
    'common.error',
  );
}

export function useKnowledgeDocumentsQuery(filter: DocsFilter, enabled = true) {
  return useApiQuery(
    {
      queryKey: [...keys.knowledge.list(), { filter }] as const,
      queryFn: () => fetchDocuments(filter),
      staleTime: STALE.DEFAULT,
      enabled,
    },
    'common.error',
  );
}

export function useKnowledgeBasesQuery() {
  return useApiQuery(
    {
      queryKey: [...keys.knowledge.all, 'bases'] as const,
      queryFn: fetchKnowledgeBases,
      staleTime: STALE.CONFIG,
    },
    'common.error',
  );
}

export function useKnowledgeStatsQuery(enabled = true) {
  return useApiQuery(
    {
      queryKey: [...keys.knowledge.all, 'stats'] as const,
      queryFn: fetchStats,
      staleTime: STALE.DEFAULT,
      enabled,
    },
    'common.error',
  );
}

export function useSearchKnowledge() {
  return useApiMutation(
    {
      mutationFn: searchKnowledgeRequest,
    },
    'common.error',
  );
}

export function useCreateKnowledgeBase() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: createKnowledgeBaseRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.knowledge.all });
      },
    },
    'common.error',
  );
}

export function useDeleteKnowledgeBase() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: deleteKnowledgeBaseRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.knowledge.all });
      },
    },
    'common.error',
  );
}

export function useDeleteKnowledgeDocument() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: deleteDocumentRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.knowledge.all });
      },
    },
    'knowledge.deleteFailed',
  );
}

export function useReindexKnowledgeDocument() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: reindexDocumentRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.knowledge.all });
      },
    },
    'knowledge.reindexFailed',
  );
}

export function useMoveKnowledgeDocuments() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: moveDocumentsRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.knowledge.all });
      },
    },
    'common.error',
  );
}

export function useSetDocumentTier() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: setDocumentTierRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.knowledge.all });
      },
    },
    'common.error',
  );
}

export function useBulkSetDocumentTier() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: bulkSetDocumentTierRequest,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.knowledge.all });
      },
    },
    'common.error',
  );
}

async function fetchDocument(id: number): Promise<DocumentRow> {
  const response = await apiClient.get<DocumentRow>(`/api/knowledge/documents/${id}`);
  return response.data;
}

/**
 * A single document -- for the button under a scan completion notice.
 *
 * The endpoint enforces access control (401/403 via
 * `check_document_access`); a failure is therefore not a special case to
 * handle but simply means: no link.
 */
export function useDocumentQuery(id: number, enabled = true) {
  return useApiQuery(
    {
      queryKey: keys.knowledge.document(id),
      queryFn: () => fetchDocument(id),
      staleTime: STALE.DEFAULT,
      enabled,
      retry: false,
    },
    'common.error',
  );
}

export interface EInvoiceView {
  document_id: number;
  text: string | null;
  /** The other half of a PDF + XML pair; null when there is none to see. */
  pair: { document_id: number; display_name: string; leads: boolean } | null;
}

async function fetchEInvoice(id: number): Promise<EInvoiceView> {
  const response = await apiClient.get<EInvoiceView>(`/api/knowledge/documents/${id}/e-invoice`);
  return response.data;
}

/** An XML e-invoice as readable text. Fetched only while its view is open. */
export function useEInvoiceQuery(id: number) {
  return useApiQuery(
    {
      queryKey: keys.knowledge.eInvoice(id),
      queryFn: () => fetchEInvoice(id),
      staleTime: STALE.DEFAULT,
      retry: false,
    },
    'knowledge.eInvoice.failed',
  );
}

/** PDF and XML are two invoices after all. */
export function useSeparateEInvoicePair() {
  const queryClient = useQueryClient();
  return useApiMutation(
    {
      mutationFn: async (id: number): Promise<void> => {
        await apiClient.delete(`/api/knowledge/documents/${id}/e-invoice/pair`);
      },
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: keys.knowledge.all });
        // The deadlines of the PDF count again.
        queryClient.invalidateQueries({ queryKey: keys.brain.all });
      },
    },
    'knowledge.eInvoice.separateFailed',
  );
}
