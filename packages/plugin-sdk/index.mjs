/**
 * Renfield plugin SDK: the build preset for a plugin page.
 *
 * `buildPluginUi` is what a plugin repository calls (or `cli.mjs` for it). The
 * parts are exported for tests and for builds that need to compose them
 * differently.
 */
export { buildPluginUi } from './src/build.mjs';
export { createManifest } from './src/manifest.mjs';
export { hostShims, HOST_API_MODULE, HOST_MODULES, PLUGIN_META_MODULE } from './src/hostShims.mjs';
export { scopeCss } from './src/scopeCss.mjs';
export { pluginTheme, themeSource, THEME_SPECIFIER } from './src/theme.mjs';
export {
  CONTRACT_CLASSES_FILE,
  HOST_API_GLOBAL,
  HOST_API_VERSION,
  HOST_EXPORTS_FILE,
  PLUGIN_ID_PATTERN,
  PLUGIN_ROOT_ATTRIBUTE,
  TOKEN_LAYER,
  readHostExports,
} from './src/contract.mjs';
