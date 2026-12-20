import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import AttachmentQuickActions from '../../../../../src/frontend/src/pages/ChatPage/AttachmentQuickActions';
import type { MessageAttachment } from '../../../../../src/frontend/src/pages/ChatPage/context/ChatContext';

// Mock axios — the component uses it to fetch the KB list AND (for Simba) the
// category→type map. Return the right shape per URL.
// Mutable refs for per-test control of the feature flag and the content
// suggestion (both read inside the hoisted mocks below).
const { flagsRef, suggestRef } = vi.hoisted(() => ({
  flagsRef: { current: {} as { simba_upload_enabled?: boolean } },
  suggestRef: { current: {} as { category?: string; type?: string } },
}));

vi.mock('../../../../../src/frontend/src/utils/axios', () => ({
  default: {
    get: vi.fn((url: string) => {
      if (url.includes('simba/categories')) {
        return Promise.resolve({
          data: { categories: { Belege: ['Ausgangsrechnung'], Posteingang: ['Schriftverkehr'] } },
        });
      }
      if (url.includes('simba/suggest')) {
        return Promise.resolve({ data: suggestRef.current });
      }
      return Promise.resolve({
        data: [
          { id: 1, name: 'Hauptwissensbasis' },
          { id: 2, name: 'Reise-KB' },
        ],
      });
    }),
  },
}));

// Mock the feature-flags hook (react-query) — the component gates the Simba
// items on simba_upload_enabled.
vi.mock('../../../../../src/frontend/src/api/resources/brain', () => ({
  useFeatureFlags: () => ({ data: flagsRef.current }),
}));

// Minimal i18n mock — the component uses `useTranslation` with simple
// keys and one interpolated translation. Returning the key itself is
// enough for these tests since we assert by role/title, not by the
// translated label text.
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n: { language: 'en' },
  }),
}));

const baseAttachment: MessageAttachment = {
  id: 'upload-42',
  filename: 'document.pdf',
  status: 'completed',
};

type IndexToKb = (attachmentId: string, kbId: string | number) => void;
type SingleArg = (attachmentId: string) => void;

type SimbaFn = (attachmentId: string, category: string, type: string) => void;

interface RenderProps {
  onIndexToKb?: ReturnType<typeof vi.fn<IndexToKb>>;
  onSendToPaperless?: ReturnType<typeof vi.fn<SingleArg>>;
  onSendToBoth?: ReturnType<typeof vi.fn<IndexToKb>>;
  onSendToSimba?: ReturnType<typeof vi.fn<SimbaFn>>;
  onSendToPaperlessAndSimba?: ReturnType<typeof vi.fn<SimbaFn>>;
  onSendViaEmail?: ReturnType<typeof vi.fn<SingleArg>>;
  onSummarize?: ReturnType<typeof vi.fn<SingleArg>>;
  attachment?: MessageAttachment;
}

function renderActions(overrides: RenderProps = {}) {
  const onIndexToKb = overrides.onIndexToKb ?? vi.fn<IndexToKb>();
  const onSendToPaperless = overrides.onSendToPaperless ?? vi.fn<SingleArg>();
  const onSendToBoth = overrides.onSendToBoth ?? vi.fn<IndexToKb>();
  const onSendToSimba = overrides.onSendToSimba ?? vi.fn<SimbaFn>();
  const onSendToPaperlessAndSimba = overrides.onSendToPaperlessAndSimba ?? vi.fn<SimbaFn>();
  const onSendViaEmail = overrides.onSendViaEmail ?? vi.fn<SingleArg>();
  const onSummarize = overrides.onSummarize ?? vi.fn<SingleArg>();
  render(
    <AttachmentQuickActions
      attachment={overrides.attachment ?? baseAttachment}
      onIndexToKb={onIndexToKb}
      onSendToPaperless={onSendToPaperless}
      onSendToBoth={onSendToBoth}
      onSendToSimba={onSendToSimba}
      onSendToPaperlessAndSimba={onSendToPaperlessAndSimba}
      onSendViaEmail={onSendViaEmail}
      onSummarize={onSummarize}
    />,
  );
  return { onIndexToKb, onSendToPaperless, onSendToBoth, onSendToSimba, onSendToPaperlessAndSimba, onSendViaEmail, onSummarize };
}

describe('AttachmentQuickActions', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    flagsRef.current = {}; // simba disabled by default
    suggestRef.current = {}; // no content suggestion by default
  });

  it('opens the menu and shows the Paperless + KB combo at the top', async () => {
    const user = userEvent.setup();
    renderActions();

    await user.click(screen.getByRole('button', { name: 'chat.quickActions' }));

    // Top of the menu: combined dispatch.
    const items = screen.getAllByRole('button');
    const labels = items.map((b) => b.textContent ?? '');
    const comboIdx = labels.findIndex((l) => l.includes('chat.sendToPaperlessAndKb'));
    const addToKbIdx = labels.findIndex((l) => l === 'chat.addToKb' || l.includes('chat.addToKb'));
    expect(comboIdx).toBeGreaterThan(-1);
    expect(addToKbIdx).toBeGreaterThan(-1);
    // The combo should appear before plain Add-to-KB in the menu.
    expect(comboIdx).toBeLessThan(addToKbIdx);
  });

  it('combo: clicking Paperless + KB opens the KB picker, picking a KB calls onSendToBoth (not onIndexToKb)', async () => {
    const user = userEvent.setup();
    const { onSendToBoth, onIndexToKb } = renderActions();

    await user.click(screen.getByRole('button', { name: 'chat.quickActions' }));
    await user.click(screen.getByText('chat.sendToPaperlessAndKb'));

    // KB list loaded via mocked axios.
    await waitFor(() => {
      expect(screen.getByText('Hauptwissensbasis')).toBeInTheDocument();
    });

    await user.click(screen.getByText('Reise-KB'));

    expect(onSendToBoth).toHaveBeenCalledTimes(1);
    expect(onSendToBoth).toHaveBeenCalledWith('upload-42', 2);
    // Routing must NOT cross-fire the standalone indexer — that would
    // double-index and trigger 409s on retry.
    expect(onIndexToKb).not.toHaveBeenCalled();
  });

  it('add-to-KB still routes to onIndexToKb after the combo refactor', async () => {
    const user = userEvent.setup();
    const { onIndexToKb, onSendToBoth } = renderActions();

    await user.click(screen.getByRole('button', { name: 'chat.quickActions' }));
    await user.click(screen.getByText('chat.addToKb'));

    await waitFor(() => {
      expect(screen.getByText('Hauptwissensbasis')).toBeInTheDocument();
    });

    await user.click(screen.getByText('Hauptwissensbasis'));

    expect(onIndexToKb).toHaveBeenCalledWith('upload-42', 1);
    expect(onSendToBoth).not.toHaveBeenCalled();
  });

  it('hides Paperless + KB when the attachment is already indexed (no double-index)', async () => {
    const user = userEvent.setup();
    renderActions({
      attachment: { ...baseAttachment, indexed: true },
    });

    await user.click(screen.getByRole('button', { name: 'chat.quickActions' }));

    expect(screen.queryByText('chat.sendToPaperlessAndKb')).not.toBeInTheDocument();
    expect(screen.queryByText('chat.addToKb')).not.toBeInTheDocument();
    // Standalone Paperless still available — user might want to forward
    // a doc that's already in their KB to Paperless separately.
    expect(screen.getByText('chat.sendToPaperless')).toBeInTheDocument();
  });

  it('hides the Simba items when the simba MCP is not configured (flag off)', async () => {
    const user = userEvent.setup();
    renderActions(); // flagsRef default = simba disabled

    await user.click(screen.getByRole('button', { name: 'chat.quickActions' }));

    expect(screen.queryByText('chat.sendToSimba')).not.toBeInTheDocument();
    expect(screen.queryByText('chat.sendToPaperlessAndSimba')).not.toBeInTheDocument();
  });

  it('shows Simba items when enabled; drilling category→type + confirm calls onSendToSimba', async () => {
    flagsRef.current = { simba_upload_enabled: true };
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);
    const user = userEvent.setup();
    const { onSendToSimba } = renderActions();

    await user.click(screen.getByRole('button', { name: 'chat.quickActions' }));
    expect(screen.getByText('chat.sendToSimba')).toBeInTheDocument();

    await user.click(screen.getByText('chat.sendToSimba'));
    // Category list from the mocked categories endpoint.
    await waitFor(() => expect(screen.getByText('Belege')).toBeInTheDocument());

    await user.click(screen.getByText('Belege'));
    await user.click(screen.getByText('Ausgangsrechnung'));

    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(onSendToSimba).toHaveBeenCalledWith('upload-42', 'Belege', 'Ausgangsrechnung');
    confirmSpy.mockRestore();
  });

  it('prefills the Simba picker from content: auto-drills to the suggested category and marks the type', async () => {
    flagsRef.current = { simba_upload_enabled: true };
    suggestRef.current = { category: 'Posteingang', type: 'Schriftverkehr' };
    const user = userEvent.setup();
    renderActions();

    await user.click(screen.getByRole('button', { name: 'chat.quickActions' }));
    await user.click(screen.getByText('chat.sendToSimba'));

    // Auto-drilled into the suggested category → its types are shown, and the
    // suggested type carries the 'suggested' badge (chat.simbaSuggestion).
    await waitFor(() => expect(screen.getByText('Schriftverkehr')).toBeInTheDocument());
    const suggestedType = screen.getByText('Schriftverkehr').closest('button');
    expect(suggestedType?.textContent).toContain('chat.simbaSuggestion');
    // The non-suggested category's type is NOT shown (we drilled into Posteingang).
    expect(screen.queryByText('Ausgangsrechnung')).not.toBeInTheDocument();
  });

  it('cancelling the Simba confirm does not upload', async () => {
    flagsRef.current = { simba_upload_enabled: true };
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false);
    const user = userEvent.setup();
    const { onSendToSimba } = renderActions();

    await user.click(screen.getByRole('button', { name: 'chat.quickActions' }));
    await user.click(screen.getByText('chat.sendToSimba'));
    await waitFor(() => expect(screen.getByText('Belege')).toBeInTheDocument());
    await user.click(screen.getByText('Belege'));
    await user.click(screen.getByText('Ausgangsrechnung'));

    expect(onSendToSimba).not.toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  // An upload without extractable text is 'failed' (#1830) — an image or a
  // scan without any text included. Its file is stored, so it can still be
  // forwarded; only the summary needs text.
  it('failed (no text): forwarding stays available, the summary is hidden', async () => {
    const user = userEvent.setup();
    const { onSendToPaperless } = renderActions({
      attachment: { ...baseAttachment, status: 'failed', extractError: 'No text could be extracted' },
    });

    await user.click(screen.getByRole('button', { name: 'chat.quickActions' }));
    expect(screen.queryByText('chat.summarizeDocument')).not.toBeInTheDocument();
    expect(screen.getByText('chat.sendViaEmail')).toBeInTheDocument();
    await user.click(screen.getByText('chat.sendToPaperless'));
    expect(onSendToPaperless).toHaveBeenCalledWith('upload-42');
  });

  it('control: a completed upload offers the summary', async () => {
    const user = userEvent.setup();
    renderActions();
    await user.click(screen.getByRole('button', { name: 'chat.quickActions' }));
    expect(screen.getByText('chat.summarizeDocument')).toBeInTheDocument();
  });

  it('still processing: no quick actions yet', () => {
    renderActions({ attachment: { ...baseAttachment, status: 'processing' } });
    expect(screen.queryByRole('button', { name: 'chat.quickActions' })).not.toBeInTheDocument();
  });
});
