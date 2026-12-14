/** Types of the SDK's Node API (index.mjs). The host API types are in ./types. */

export interface PluginNav {
  /** Label per language, e.g. `{ de: '...', en: '...' }`; at least one. */
  label: Record<string, string>;
  /** Name from the shell's icon allowlist; unknown or null => default icon. */
  icon?: string | null;
  section?: 'main' | 'admin';
}

export interface PluginDescription {
  id: string;
  version?: string;
  nav: PluginNav;
  /** Permission the page needs; null = any signed-in user. */
  permission?: string | null;
}

/** One entry of `GET /api/plugins/ui`, as the shell validates it. */
export interface PluginManifest {
  id: string;
  version: string;
  api_version: number;
  entry: string;
  css: string | null;
  route: string;
  nav: { label: Record<string, string>; icon: string | null; section: 'main' | 'admin' };
  permission: string | null;
}

export interface BuildPluginUiOptions {
  /** The plugin's UI project directory. */
  root: string;
  /** Output directory, relative to `root` or absolute. */
  outDir: string;
  /** Entry module relative to `root`; default `src/index.tsx`. */
  entry?: string;
  plugin: PluginDescription;
  /** Directory whose node_modules holds vite and tailwind; default `root`. */
  toolchainRoot?: string;
  /** `false` leaves the stylesheet unscoped (negative control of the scoping test only). */
  scope?: boolean;
}

export function buildPluginUi(options: BuildPluginUiOptions): Promise<PluginManifest>;

export function createManifest(
  options: PluginDescription & { entryFile: string; cssFile?: string | null },
): PluginManifest;

interface VitePluginLike {
  name: string;
  enforce?: 'pre' | 'post';
  resolveId?: (this: { error(message: string): never }, source: string) => string | null;
  load?: (id: string) => string | null;
}

export function hostShims(options: { hostExports: Record<string, string[]>; pluginId: string }): VitePluginLike;
export const HOST_MODULES: Record<string, string>;
export const HOST_API_MODULE: string;
export const PLUGIN_META_MODULE: string;

interface PostcssPluginLike {
  postcssPlugin: string;
  OnceExit(root: unknown): void;
}

export function scopeCss(options: { pluginId: string }): PostcssPluginLike;

export function themeSource(resolvePackageFile: (specifier: string) => string): Promise<string>;
export function pluginTheme(options: { resolvePackageFile: (specifier: string) => string }): VitePluginLike & {
  wasUsed(): boolean;
};
export const THEME_SPECIFIER: string;

export const HOST_API_VERSION: number;
export const HOST_API_GLOBAL: string;
export const PLUGIN_ROOT_ATTRIBUTE: string;
export const TOKEN_LAYER: string;
export const PLUGIN_ID_PATTERN: RegExp;
export const HOST_EXPORTS_FILE: string;
export const CONTRACT_CLASSES_FILE: string;
export function readHostExports(): Promise<Record<string, string[]>>;
