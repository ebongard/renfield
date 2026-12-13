/**
 * Writes the manifest entry of a built plugin page: the object the plugin's
 * backend hands out through `GET /api/plugins/ui` and the shell validates
 * (`src/frontend/src/plugins/manifest.ts`). Everything the shell would refuse
 * is refused here, at build time; a test feeds this output to the shell's
 * validation.
 */
import { HOST_API_VERSION, PLUGIN_ID_PATTERN } from './contract.mjs';

const ASSET_NAME_PATTERN = /^[A-Za-z0-9_-][A-Za-z0-9._-]*$/;
const SECTIONS = ['main', 'admin'];

function isRecord(value) {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function assetUrl(id, file, extension, what) {
  if (typeof file !== 'string' || !ASSET_NAME_PATTERN.test(file) || !file.endsWith(extension)) {
    throw new Error(`Plugin manifest: ${what} "${file}" is not a plain ${extension} file name`);
  }
  return `/api/plugins/${id}/ui/${file}`;
}

function navLabels(label) {
  if (!isRecord(label)) throw new Error('Plugin manifest: nav.label must map languages to labels');
  const labels = {};
  for (const [language, text] of Object.entries(label)) {
    if (typeof text !== 'string' || text.trim().length === 0) {
      throw new Error(`Plugin manifest: nav.label.${language} is empty`);
    }
    labels[language] = text;
  }
  if (Object.keys(labels).length === 0) throw new Error('Plugin manifest: nav.label has no entry');
  return labels;
}

/**
 * @param {object} options
 * @param {string} options.id          plugin id; URL segment and i18n namespace suffix
 * @param {string} [options.version]   the plugin's own version (informational)
 * @param {{ label: Record<string, string>, icon?: string | null, section?: 'main' | 'admin' }} options.nav
 * @param {string | null} [options.permission]  permission the page needs; null = any signed-in user
 * @param {string} options.entryFile   file name of the built ES module
 * @param {string | null} [options.cssFile]  file name of the built stylesheet, if any
 */
export function createManifest({ id, version = '', nav, permission = null, entryFile, cssFile = null }) {
  if (typeof id !== 'string' || !PLUGIN_ID_PATTERN.test(id)) {
    throw new Error(`Plugin manifest: invalid id "${id}" (lower case letters, digits and "-", at most 40)`);
  }
  if (typeof version !== 'string') throw new Error('Plugin manifest: version must be a string');
  if (!isRecord(nav)) throw new Error('Plugin manifest: nav is missing');
  const section = nav.section ?? 'main';
  if (!SECTIONS.includes(section)) {
    throw new Error(`Plugin manifest: nav.section must be one of ${SECTIONS.join(', ')}`);
  }
  const icon = nav.icon ?? null;
  if (icon !== null && typeof icon !== 'string') throw new Error('Plugin manifest: nav.icon must be a name or null');
  if (permission !== null && (typeof permission !== 'string' || permission.length === 0)) {
    throw new Error('Plugin manifest: permission must be a non-empty string or null');
  }
  return {
    id,
    version,
    // The same constant feeds the module's `meta.apiVersion` (see build.mjs),
    // so manifest and bundle cannot disagree.
    api_version: HOST_API_VERSION,
    entry: assetUrl(id, entryFile, '.js', 'entry'),
    css: cssFile === null ? null : assetUrl(id, cssFile, '.css', 'stylesheet'),
    route: `/plugins/${id}`,
    nav: { label: navLabels(nav.label), icon, section },
    permission,
  };
}
