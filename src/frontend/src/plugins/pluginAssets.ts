/**
 * The two browser primitives a plugin page is loaded with. They live in their
 * own module so that tests can replace them: neither a runtime `import()` of a
 * URL nor a stylesheet's load event exists in the test environment.
 */
import { PLUGIN_ROOT_ATTRIBUTE } from './types';

const STYLESHEET_ATTRIBUTE = `${PLUGIN_ROOT_ATTRIBUTE}-css`;

/** Imports a same-origin ES module by URL at runtime. */
export function importPluginModule(url: string): Promise<unknown> {
  return import(/* @vite-ignore */ url);
}

/**
 * Adds the plugin's stylesheet to the document once and resolves when it is
 * applied. The link stays in the document afterwards: the stylesheet is scoped
 * to the plugin's root element by its build, so it cannot restyle the shell.
 * A stylesheet that fails to load is removed again, so a retry starts clean.
 */
export function ensurePluginStylesheet(id: string, href: string): Promise<void> {
  const existing = Array.from(
    document.head.querySelectorAll<HTMLLinkElement>(`link[${STYLESHEET_ATTRIBUTE}]`),
  ).find((link) => link.getAttribute(STYLESHEET_ATTRIBUTE) === id);
  if (existing) {
    if (existing.getAttribute('href') === href) {
      return existing.dataset.loaded === 'true' ? Promise.resolve() : waitForStylesheet(existing);
    }
    existing.remove();
  }
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = href;
  link.setAttribute(STYLESHEET_ATTRIBUTE, id);
  const loaded = waitForStylesheet(link);
  document.head.appendChild(link);
  return loaded;
}

function waitForStylesheet(link: HTMLLinkElement): Promise<void> {
  return new Promise((resolve, reject) => {
    link.addEventListener(
      'load',
      () => {
        link.dataset.loaded = 'true';
        resolve();
      },
      { once: true },
    );
    link.addEventListener(
      'error',
      () => {
        link.remove();
        reject(new Error(`Plugin stylesheet failed to load: ${link.href}`));
      },
      { once: true },
    );
  });
}
