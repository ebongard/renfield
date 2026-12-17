/**
 * Loads one plugin page: publish the host API, import the entry module, add
 * the stylesheet, check the module against the contract, register its
 * translations.
 */
import { hostApi, installHostApi } from './hostApi';
import { ensurePluginStylesheet, importPluginModule } from './pluginAssets';
import { HOST_API_VERSION, pluginNamespace } from './types';
import type { PluginModule, PluginUiEntry } from './types';

export type PluginLoadResult =
  | { status: 'ready'; Component: PluginModule['default'] }
  /**
   * The module was built against another host API version although the
   * manifest announced this one. It is not rendered and its translations are
   * not registered, but it HAS been imported: its top-level code ran.
   */
  | { status: 'incompatible'; pluginApiVersion: number };

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

/**
 * A browser may remember a failed module fetch for the lifetime of the
 * document and answer every later `import()` of the same URL with the same
 * failure. After a failed fetch the next load therefore asks for a URL the
 * document has not asked for before.
 *
 * Which URL that is has to outlive the page component: the user can leave a
 * failed or retried plugin page and come back, and the remounted page must
 * neither import the URL the browser still answers with the old failure nor
 * evaluate the plugin a second time under yet another URL. Hence one counter
 * per entry URL for the lifetime of the document: the attempt that last
 * worked, or the first one not tried yet.
 */
const entryAttempts = new Map<string, number>();

function entryUrl(entry: string): string {
  const attempt = entryAttempts.get(entry) ?? 0;
  return attempt === 0 ? entry : `${entry}?retry=${attempt}`;
}

async function importEntry(entry: string): Promise<unknown> {
  try {
    return await importPluginModule(entryUrl(entry));
  } catch (error) {
    // Only a failed import spends a URL. A module that loaded but is invalid,
    // a stylesheet that failed or a render error leave the module URL usable.
    entryAttempts.set(entry, (entryAttempts.get(entry) ?? 0) + 1);
    throw error;
  }
}

/** Forgets every remembered attempt. For tests: the memory is per document. */
export function resetPluginLoadAttempts(): void {
  entryAttempts.clear();
}

function readModule(module: unknown, entry: PluginUiEntry): PluginModule {
  if (!isRecord(module)) throw new Error(`Plugin ${entry.id}: the entry is not a module`);
  const meta = module.meta;
  if (!isRecord(meta) || typeof meta.id !== 'string' || typeof meta.apiVersion !== 'number') {
    throw new Error(`Plugin ${entry.id}: the module exports no valid "meta"`);
  }
  if (meta.id !== entry.id) {
    throw new Error(`Plugin ${entry.id}: the module identifies itself as "${meta.id}"`);
  }
  if (typeof module.default !== 'function') {
    throw new Error(`Plugin ${entry.id}: the default export is not a component`);
  }
  return module as unknown as PluginModule;
}

function registerResources(id: string, resources: PluginModule['resources']): void {
  if (!isRecord(resources)) return;
  for (const [language, bundle] of Object.entries(resources)) {
    if (isRecord(bundle)) {
      hostApi.i18n.addResourceBundle(language, pluginNamespace(id), bundle, true, true);
    }
  }
}

export async function loadPlugin(entry: PluginUiEntry): Promise<PluginLoadResult> {
  installHostApi();
  const [module] = await Promise.all([
    importEntry(entry.entry),
    entry.css ? ensurePluginStylesheet(entry.id, entry.css) : Promise.resolve(),
  ]);
  const plugin = readModule(module, entry);
  if (plugin.meta.apiVersion !== HOST_API_VERSION) {
    return { status: 'incompatible', pluginApiVersion: plugin.meta.apiVersion };
  }
  registerResources(entry.id, plugin.resources);
  return { status: 'ready', Component: plugin.default };
}
