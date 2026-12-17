/**
 * Vite plugin: redirect the libraries the Renfield shell lends to a plugin
 * page to the shell's own instances (issue #1742).
 *
 * A plugin's source imports `react`, `react-router` and so on as usual. At
 * build time each of those imports resolves to a generated shim module that
 * re-exports the members of the host API object the shell publishes under
 * `globalThis.__RENFIELD_PLUGIN_HOST__` before it imports the plugin. The
 * built plugin therefore contains none of these libraries.
 *
 * The shell lends each library as an explicit list of members, not as a whole
 * namespace (that list is the host API contract, and it keeps the shell's
 * bundle small). The shims export exactly those names, read from the shell's
 * `plugins/sdk/host-exports.json`. Importing a member that is not on the list
 * fails this build ("... is not exported by ...") instead of yielding
 * `undefined` in the browser.
 *
 * Two more specifiers exist only in a plugin build:
 *  - `@renfield/plugin-host`: the host API itself (apiClient, useAuth, ...),
 *  - `@renfield/plugin-meta`: the plugin's id, its i18n namespace and the
 *    `meta` export the shell checks -- generated from the build's own values.
 */
import { HOST_API_GLOBAL, HOST_API_VERSION } from './contract.mjs';

/** Import specifier -> member of the host API object. */
export const HOST_MODULES = {
  react: 'React',
  'react-dom': 'ReactDOM',
  'react/jsx-runtime': 'jsxRuntime',
  'react-router': 'router',
  '@tanstack/react-query': 'reactQuery',
  'react-i18next': 'reactI18next',
};

/** Specifier under which a plugin reads the host API itself (apiClient, useAuth, ...). */
export const HOST_API_MODULE = '@renfield/plugin-host';

/** Specifier under which a plugin reads its own identity. */
export const PLUGIN_META_MODULE = '@renfield/plugin-meta';

const VIRTUAL_PREFIX = '\0renfield-host:';
const IDENTIFIER = /^[A-Za-z_$][A-Za-z0-9_$]*$/;

const PREAMBLE = `
const host = globalThis.${HOST_API_GLOBAL};
if (!host) {
  throw new Error('Renfield host API not found: a plugin page can only be loaded by the Renfield shell.');
}
`;

function shimSource(hostMember, exportNames) {
  const invalid = exportNames.filter((name) => !IDENTIFIER.test(name));
  if (invalid.length > 0) throw new Error(`Invalid host export names: ${invalid.join(', ')}`);
  const named = exportNames.map((name) => `export const ${name} = lib.${name};`).join('\n');
  return `${PREAMBLE}
const lib = host.${hostMember};
export default lib;
${named}
`;
}

/**
 * @param {{ hostExports: Record<string, string[]>, pluginId: string }} options
 *   `hostExports` is the content of the shell's `host-exports.json`: import
 *   specifier -> names the host lends.
 */
export function hostShims({ hostExports, pluginId }) {
  for (const source of Object.keys(HOST_MODULES)) {
    if (!Array.isArray(hostExports[source])) throw new Error(`host-exports.json lists no members for "${source}"`);
  }
  return {
    name: 'renfield-host-shims',
    enforce: 'pre',
    resolveId(source) {
      if (source === HOST_API_MODULE || source === PLUGIN_META_MODULE || Object.hasOwn(HOST_MODULES, source)) {
        return VIRTUAL_PREFIX + source;
      }
      // Any other entry point of a shared library (react-dom/client,
      // react/jsx-dev-runtime, ...) would bundle a second copy. Refuse it.
      const shared = Object.keys(HOST_MODULES).find((name) => source.startsWith(`${name}/`));
      if (shared) {
        this.error(`"${source}" is not provided by the Renfield host API; importing it would bundle a second copy of ${shared}.`);
      }
      return null;
    },
    load(id) {
      if (!id.startsWith(VIRTUAL_PREFIX)) return null;
      const source = id.slice(VIRTUAL_PREFIX.length);
      if (source === PLUGIN_META_MODULE) {
        return `
export const pluginId = ${JSON.stringify(pluginId)};
export const namespace = ${JSON.stringify(`plugin-${pluginId}`)};
export const apiRoot = ${JSON.stringify(`/api/plugins/${pluginId}`)};
export const meta = Object.freeze({ id: pluginId, apiVersion: ${JSON.stringify(HOST_API_VERSION)} });
`;
      }
      if (source === HOST_API_MODULE) {
        return `${PREAMBLE}
export default host;
export const apiVersion = host.apiVersion;
export const apiClient = host.apiClient;
export const queryClient = host.queryClient;
export const useAuth = host.useAuth;
export const i18n = host.i18n;
export const usePortalTarget = host.usePortalTarget;
`;
      }
      return shimSource(HOST_MODULES[source], hostExports[source]);
    },
  };
}
