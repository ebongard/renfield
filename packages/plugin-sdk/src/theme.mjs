/**
 * Vite plugin: the shared theme entry of a plugin stylesheet.
 *
 * A plugin's stylesheet starts with
 *
 *     @import '@renfield/plugin-sdk/theme.css';
 *     @source './';
 *
 * That import is replaced, before any CSS tooling sees the file, by the
 * content of this package's `theme.css` with every import in it turned into an
 * absolute path: the shell's design tokens next to this package, and Tailwind
 * from the plugin project's own toolchain. Without that step Tailwind would be
 * looked up from this package's directory, where nothing is installed.
 */
import { readFile } from 'node:fs/promises';
import path from 'node:path';

import { SDK_DIR } from './contract.mjs';

export const THEME_SPECIFIER = '@renfield/plugin-sdk/theme.css';

const THEME_FILE = path.join(SDK_DIR, 'theme.css');
const THEME_IMPORT = /@import\s+(['"])@renfield\/plugin-sdk\/theme\.css\1\s*;/;
const CSS_IMPORT = /@import\s+(['"])([^'"]+)\1/g;

/**
 * The theme entry as CSS text with absolute imports.
 * @param {(specifier: string) => string} resolvePackageFile resolves a bare
 *   specifier (`tailwindcss/theme.css`) to a file of the plugin's toolchain
 */
export async function themeSource(resolvePackageFile) {
  const css = (await readFile(THEME_FILE, 'utf8')).replace(/\/\*[\s\S]*?\*\//g, '');
  return css.replace(CSS_IMPORT, (_match, quote, specifier) => {
    const file = specifier.startsWith('.')
      ? path.resolve(SDK_DIR, specifier)
      : resolvePackageFile(specifier);
    return `@import ${quote}${file.split(path.sep).join('/')}${quote}`;
  });
}

/** @param {{ resolvePackageFile: (specifier: string) => string }} options */
export function pluginTheme({ resolvePackageFile }) {
  let used = false;
  return {
    name: 'renfield-plugin-theme',
    enforce: 'pre',
    async transform(code, id) {
      if (!id.split('?')[0].endsWith('.css') || !THEME_IMPORT.test(code)) return null;
      used = true;
      return { code: code.replace(THEME_IMPORT, await themeSource(resolvePackageFile)), map: null };
    },
    /** Whether a stylesheet of this build imported the theme entry. */
    wasUsed: () => used,
  };
}
