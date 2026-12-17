/**
 * The plugin UI manifest: which plugin pages exist for the caller.
 *
 * The manifest is data from the network, so every entry is validated before the
 * shell acts on it. An entry that does not pass is dropped (and named in the
 * console); it never becomes a route, a navigation entry or an import.
 *
 * Pure validation, no request: the request is made by `usePluginUi`, which
 * loads this module only when the backend announces plugin pages.
 */
import type { PluginNavSection, PluginUiEntry } from './types';

const ID_PATTERN = /^[a-z][a-z0-9-]{0,39}$/;
/** Path segments of an asset URL below the plugin's UI root. */
const ASSET_PATH_PATTERN = /^[A-Za-z0-9._-]+(\/[A-Za-z0-9._-]+)*$/;

const NO_PLUGINS: PluginUiEntry[] = [];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * A plugin asset must live below `/api/plugins/<id>/ui/` on the shell's own
 * origin. Anything else -- another origin, another plugin's directory, a path
 * with `..` -- is refused: the URL is about to be imported as code.
 */
function isPluginAssetUrl(url: unknown, id: string, extensions: string[]): url is string {
  if (typeof url !== 'string') return false;
  const root = `/api/plugins/${id}/ui/`;
  if (!url.startsWith(root)) return false;
  const rest = url.slice(root.length);
  if (!ASSET_PATH_PATTERN.test(rest)) return false;
  if (rest.split('/').some((segment) => segment.startsWith('.'))) return false;
  return extensions.some((extension) => rest.endsWith(extension));
}

function parseLabels(value: unknown): Record<string, string> | null {
  if (!isRecord(value)) return null;
  const labels: Record<string, string> = {};
  for (const [language, label] of Object.entries(value)) {
    if (typeof label === 'string' && label.trim().length > 0) labels[language] = label;
  }
  return Object.keys(labels).length > 0 ? labels : null;
}

/** Validates one manifest entry; returns the reason it was refused otherwise. */
function parseEntry(raw: unknown): PluginUiEntry | string {
  if (!isRecord(raw)) return 'entry is not an object';
  const { id } = raw;
  if (typeof id !== 'string' || !ID_PATTERN.test(id)) return 'invalid id';
  if (typeof raw.api_version !== 'number' || !Number.isInteger(raw.api_version)) {
    return 'api_version is not an integer';
  }
  if (!isPluginAssetUrl(raw.entry, id, ['.js', '.mjs'])) return 'entry is not a script below the plugin UI root';
  const css = raw.css ?? null;
  if (css !== null && !isPluginAssetUrl(css, id, ['.css'])) return 'css is not a stylesheet below the plugin UI root';
  if (raw.route !== `/plugins/${id}`) return 'route is not /plugins/<id>';
  if (!isRecord(raw.nav)) return 'nav is missing';
  const label = parseLabels(raw.nav.label);
  if (label === null) return 'nav.label has no usable entry';
  const section: PluginNavSection = raw.nav.section === 'admin' ? 'admin' : 'main';
  const permission = raw.permission ?? null;
  if (permission !== null && (typeof permission !== 'string' || permission.length === 0)) {
    return 'permission is not a string';
  }
  return {
    id,
    version: typeof raw.version === 'string' ? raw.version : '',
    api_version: raw.api_version,
    entry: raw.entry,
    css,
    route: raw.route,
    nav: {
      label,
      icon: typeof raw.nav.icon === 'string' ? raw.nav.icon : null,
      section,
    },
    permission,
  };
}

/**
 * Turns a manifest response into the list of usable entries. Never throws:
 * a malformed response yields an empty list.
 */
export function parsePluginManifest(raw: unknown): PluginUiEntry[] {
  if (!isRecord(raw) || !Array.isArray(raw.plugins)) return NO_PLUGINS;
  const entries: PluginUiEntry[] = [];
  const seen = new Set<string>();
  for (const item of raw.plugins) {
    const parsed = parseEntry(item);
    if (typeof parsed === 'string') {
      console.warn(`[plugins] manifest entry ignored: ${parsed}`);
      continue;
    }
    if (seen.has(parsed.id)) {
      console.warn(`[plugins] manifest entry ignored: duplicate id ${parsed.id}`);
      continue;
    }
    seen.add(parsed.id);
    entries.push(parsed);
  }
  return entries;
}
