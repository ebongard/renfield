/**
 * Reloading the shell after one of its chunks could not be fetched (issue
 * #1742). The service worker in control still serves the OLD precached
 * index.html, so a reload must first let the new worker take over -- but must
 * never hang on it.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

import { reloadShell, SERVICE_WORKER_WAIT_MS } from '../../../../src/frontend/src/plugins/reload';
import { reloadPage } from '../../../../src/frontend/src/plugins/reloadPage';

vi.mock('../../../../src/frontend/src/plugins/reloadPage', () => ({
  reloadPage: vi.fn(),
}));

const mockedReloadPage = vi.mocked(reloadPage);

/** A service worker whose state the test drives. */
function fakeWorker(state: ServiceWorkerState) {
  const listeners: Array<() => void> = [];
  const worker = {
    state,
    addEventListener: (_type: string, listener: () => void) => {
      listeners.push(listener);
    },
    become(next: ServiceWorkerState) {
      worker.state = next;
      listeners.forEach((listener) => listener());
    },
  };
  return worker;
}

type FakeWorker = ReturnType<typeof fakeWorker>;

interface FakeRegistration {
  update: ReturnType<typeof vi.fn>;
  installing: FakeWorker | null;
  waiting: FakeWorker | null;
}

function installServiceWorker(getRegistration: () => Promise<FakeRegistration | undefined>) {
  Object.defineProperty(navigator, 'serviceWorker', { configurable: true, value: { getRegistration } });
}

describe('reloadShell', () => {
  beforeEach(() => {
    mockedReloadPage.mockClear();
    vi.spyOn(console, 'warn').mockImplementation(() => {});
  });

  afterEach(() => {
    Reflect.deleteProperty(navigator, 'serviceWorker');
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('reloads right away in a browser without service workers', async () => {
    expect('serviceWorker' in navigator).toBe(false);
    await reloadShell();
    expect(mockedReloadPage).toHaveBeenCalledTimes(1);
  });

  it('reloads right away when no service worker is registered', async () => {
    installServiceWorker(() => Promise.resolve(undefined));
    await reloadShell();
    expect(mockedReloadPage).toHaveBeenCalledTimes(1);
  });

  it('asks the service worker to update and reloads when there is nothing new', async () => {
    const registration: FakeRegistration = { update: vi.fn(() => Promise.resolve()), installing: null, waiting: null };
    installServiceWorker(() => Promise.resolve(registration));

    await reloadShell();
    expect(registration.update).toHaveBeenCalledTimes(1);
    expect(mockedReloadPage).toHaveBeenCalledTimes(1);
  });

  it.each(['activated', 'redundant'] as const)(
    'waits until the new service worker is %s before reloading',
    async (finalState) => {
      const incoming = fakeWorker('installing');
      const registration: FakeRegistration = { update: vi.fn(() => Promise.resolve()), installing: incoming, waiting: null };
      installServiceWorker(() => Promise.resolve(registration));

      const reloading = reloadShell();
      await vi.waitFor(() => expect(registration.update).toHaveBeenCalled());
      await new Promise((resolve) => setTimeout(resolve, 20));
      // The old worker would answer a reload with the old index.html: not yet.
      expect(mockedReloadPage).not.toHaveBeenCalled();

      incoming.become('installed');
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(mockedReloadPage).not.toHaveBeenCalled();

      incoming.become(finalState);
      await reloading;
      expect(mockedReloadPage).toHaveBeenCalledTimes(1);
    },
  );

  it('takes a worker that is already waiting, and one that is already active', async () => {
    const waiting = fakeWorker('activated');
    installServiceWorker(() =>
      Promise.resolve({ update: vi.fn(() => Promise.resolve()), installing: null, waiting }),
    );
    await reloadShell();
    expect(mockedReloadPage).toHaveBeenCalledTimes(1);
  });

  it('reloads anyway when the update check fails', async () => {
    installServiceWorker(() =>
      Promise.resolve({ update: vi.fn(() => Promise.reject(new TypeError('offline'))), installing: null, waiting: null }),
    );
    await reloadShell();
    expect(mockedReloadPage).toHaveBeenCalledTimes(1);
    expect(console.warn).toHaveBeenCalled();
  });

  it('does not wait for a new service worker longer than the limit', async () => {
    vi.useFakeTimers();
    const stuck = fakeWorker('installing');
    installServiceWorker(() =>
      Promise.resolve({ update: vi.fn(() => Promise.resolve()), installing: stuck, waiting: null }),
    );

    const reloading = reloadShell();
    await vi.advanceTimersByTimeAsync(SERVICE_WORKER_WAIT_MS - 1);
    expect(mockedReloadPage).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    await reloading;
    expect(mockedReloadPage).toHaveBeenCalledTimes(1);
  });
});
