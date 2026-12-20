/**
 * PaperlessAuditPage — the "Low OCR Quality" tab (Admin UX for low-quality OCR
 * documents). Verifies the badge renders for a flagged row and that the
 * "Ignore" action fires the mutation with the right body. German default.
 *
 * apiClient is mocked directly (mirrors ObligationsPage.test.tsx) — GETs branch
 * by URL: /status → not-running, /low-quality-documents → the low-quality page.
 *
 * The list is keyed by the Renfield documents.id (#1834): a row Paperless never
 * got (no paperless_doc_id) links to the Renfield document view, offers no
 * Re-OCR (that goes through Paperless) and is ignored by document id.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import PaperlessAuditPage from '../../../../src/frontend/src/pages/PaperlessAuditPage';
import { renderWithRouter, createMockResponse } from '../test-utils';
import apiClient from '../../../../src/frontend/src/utils/axios';
import type { LowQualityDocument } from '../../../../src/frontend/src/api/resources/paperlessAudit';

vi.mock('../../../../src/frontend/src/utils/axios', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn().mockResolvedValue({ data: { updated: 1 } }),
  },
  extractApiError: (_e: unknown, fallback: string) => fallback,
  extractFieldErrors: () => ({}),
}));

const mockedGet = vi.mocked(apiClient.get);
const mockedPost = vi.mocked(apiClient.post);

/** An audit-backed row of a document filed in Paperless. */
function lowQualityRow(overrides: Partial<LowQualityDocument> = {}): LowQualityDocument {
  return {
    document_id: 5,
    paperless_doc_id: 100,
    audit_result_id: 7,
    title: 'Garbled Scan',
    low_quality_ocr: true,
    chunks_dropped: 4,
    chunks_total: 10,
    quality_ignored: false,
    paperless_url: 'https://paperless.example.org/documents/100/details',
    ...overrides,
  };
}

/** A row of a document Paperless never got (rejected on OCR quality). */
function renfieldOnlyRow(overrides: Partial<LowQualityDocument> = {}): LowQualityDocument {
  return lowQualityRow({
    document_id: 12,
    paperless_doc_id: null,
    audit_result_id: null,
    title: 'Upload Scan',
    chunks_dropped: null,
    chunks_total: null,
    paperless_url: null,
    ...overrides,
  });
}

function wire(rows: LowQualityDocument[]) {
  mockedGet.mockImplementation((url: string) => {
    if (url.includes('/status')) {
      return Promise.resolve(createMockResponse({ running: false }));
    }
    if (url.includes('/low-quality-documents')) {
      return Promise.resolve(createMockResponse({ results: rows, total: rows.length }));
    }
    return Promise.resolve(createMockResponse({}));
  });
}

async function openLowQualityTab() {
  renderWithRouter(<PaperlessAuditPage />, { route: '/paperless-audit' });
  // The tab label comes from i18n: paperlessAudit.tabs.lowquality.
  const tab = await screen.findByRole('tab', { name: /Niedrige OCR-Qualität/ });
  fireEvent.click(tab);
}

describe('PaperlessAuditPage — Low OCR Quality tab', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockedGet.mockReset();
    mockedPost.mockClear();
  });

  it('renders the drop-percentage badge for a flagged row', async () => {
    wire([lowQualityRow()]);
    await openLowQualityTab();

    expect(await screen.findByText('Garbled Scan')).toBeInTheDocument();
    // 4 / 10 = 40% → "40 % verworfen"
    expect(screen.getByText(/40 % verworfen/)).toBeInTheDocument();
  });

  it('renders the failed-OCR badge when no chunk counts are present', async () => {
    wire([lowQualityRow({ chunks_dropped: null, chunks_total: null })]);
    await openLowQualityTab();

    expect(await screen.findByText('Garbled Scan')).toBeInTheDocument();
    expect(screen.getByText(/OCR fehlgeschlagen/)).toBeInTheDocument();
  });

  it('fires the quality-ignore mutation with the right body when "Ignorieren" is clicked', async () => {
    wire([lowQualityRow()]);
    await openLowQualityTab();

    const ignoreBtn = await screen.findByRole('button', { name: /Ignorieren/ });
    fireEvent.click(ignoreBtn);

    await waitFor(() => {
      expect(mockedPost).toHaveBeenCalledWith(
        '/api/admin/paperless-audit/quality-ignore',
        { result_ids: [7], ignored: true },
      );
    });
  });

  it('shows the "ignoriert" marker and offers un-ignore on an already-ignored row', async () => {
    wire([lowQualityRow({ quality_ignored: true })]);
    await openLowQualityTab();

    expect(await screen.findByText('ignoriert')).toBeInTheDocument();
    const unignoreBtn = screen.getByRole('button', { name: /Wieder berücksichtigen/ });
    fireEvent.click(unignoreBtn);

    await waitFor(() => {
      expect(mockedPost).toHaveBeenCalledWith(
        '/api/admin/paperless-audit/quality-ignore',
        { result_ids: [7], ignored: false },
      );
    });
  });

  it('links a filed row to Paperless with the server-built URL', async () => {
    wire([lowQualityRow()]);
    await openLowQualityTab();

    const link = await screen.findByRole('link', { name: 'Garbled Scan' });
    expect(link).toHaveAttribute('href', 'https://paperless.example.org/documents/100/details');
    expect(link).toHaveAttribute('target', '_blank');
  });

  it('drops a Paperless link that is not plain http(s)', async () => {
    wire([lowQualityRow({ paperless_url: 'javascript:alert(1)' })]);
    await openLowQualityTab();

    expect(await screen.findByText('Garbled Scan')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Garbled Scan' })).not.toBeInTheDocument();
  });

  it('re-OCRs an audit-backed row through its audit result id', async () => {
    wire([lowQualityRow()]);
    await openLowQualityTab();

    fireEvent.click(await screen.findByRole('button', { name: /Erneut OCR/ }));

    await waitFor(() => {
      expect(mockedPost).toHaveBeenCalledWith(
        '/api/admin/paperless-audit/re-ocr',
        { result_ids: [7] },
        { timeout: 0 },
      );
    });
  });

  describe('a row Paperless never got', () => {
    it('is listed and links to the Renfield document view', async () => {
      wire([renfieldOnlyRow()]);
      await openLowQualityTab();

      const link = await screen.findByRole('link', { name: 'Upload Scan' });
      expect(link).toHaveAttribute('href', '/knowledge?doc=12');
      expect(screen.getByText('Nicht in Paperless')).toBeInTheDocument();
      expect(screen.getByText(/OCR fehlgeschlagen/)).toBeInTheDocument();
    });

    it('names an untitled document by its id', async () => {
      wire([renfieldOnlyRow({ title: null })]);
      await openLowQualityTab();

      const link = await screen.findByRole('link', { name: 'Dokument 12' });
      expect(link).toHaveAttribute('href', '/knowledge?doc=12');
    });

    it('offers no Re-OCR, which only Paperless can do', async () => {
      wire([renfieldOnlyRow()]);
      await openLowQualityTab();

      expect(await screen.findByRole('button', { name: /Ignorieren/ })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /Erneut OCR/ })).not.toBeInTheDocument();
    });

    it('is ignored by its document id', async () => {
      wire([renfieldOnlyRow()]);
      await openLowQualityTab();

      fireEvent.click(await screen.findByRole('button', { name: /Ignorieren/ }));

      await waitFor(() => {
        expect(mockedPost).toHaveBeenCalledWith(
          '/api/admin/paperless-audit/quality-ignore',
          { document_ids: [12], ignored: true },
        );
      });
    });
  });
});
