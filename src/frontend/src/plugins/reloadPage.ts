/**
 * Reloads the document. Its own module so that tests can replace it with
 * `vi.mock`: jsdom's `window.location.reload` cannot be spied on.
 */
export function reloadPage(): void {
  window.location.reload();
}
