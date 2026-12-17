/**
 * Reloads the shell after one of its own chunks could not be fetched.
 *
 * The usual cause is a frontend rollout while the tab was open: the tab asks
 * for a chunk name the server no longer has. A plain reload is not enough on
 * its own -- the service worker still in control answers the navigation with
 * the OLD precached index.html, which asks for the same missing chunk again.
 * So the worker is asked to update first and the reload waits (briefly) until
 * the new one has taken over.
 */
import { reloadPage } from './reloadPage';

/** Longest wait for a new service worker before reloading anyway. */
export const SERVICE_WORKER_WAIT_MS = 4000;

function activated(worker: ServiceWorker): Promise<void> {
  return new Promise((resolve) => {
    const done = () => worker.state === 'activated' || worker.state === 'redundant';
    if (done()) {
      resolve();
      return;
    }
    worker.addEventListener('statechange', () => {
      if (done()) resolve();
    });
  });
}

async function updateServiceWorker(): Promise<void> {
  if (!('serviceWorker' in navigator)) return;
  const registration = await navigator.serviceWorker.getRegistration();
  if (!registration) return;
  await registration.update();
  const incoming = registration.installing ?? registration.waiting;
  if (incoming) await activated(incoming);
}

export async function reloadShell(): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, SERVICE_WORKER_WAIT_MS);
  });
  try {
    await Promise.race([updateServiceWorker(), timeout]);
  } catch (error) {
    // Offline, or the worker script is unreachable: reload regardless.
    console.warn('[plugins] service worker update before reload failed', error);
  } finally {
    clearTimeout(timer);
  }
  reloadPage();
}
