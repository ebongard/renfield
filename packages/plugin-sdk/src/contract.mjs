/**
 * The constants of the host contract, as the SDK needs them at build time, and
 * the places where the shell keeps the parts of the contract that are data.
 *
 * The shell is the source of truth (`src/frontend/src/plugins/types.ts`); the
 * values here are copies a test holds equal. They are copies because this
 * package runs in Node, before any TypeScript of the shell is compiled.
 */
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

/** Host API version this SDK builds plugins for. */
export const HOST_API_VERSION = 1;

/** Global under which the shell publishes the host API before importing a plugin. */
export const HOST_API_GLOBAL = '__RENFIELD_PLUGIN_HOST__';

/** Attribute on the elements a plugin's stylesheet is scoped to. */
export const PLUGIN_ROOT_ATTRIBUTE = 'data-renfield-plugin';

/** Cascade layer the shell declares first; a plugin's token fallbacks live there. */
export const TOKEN_LAYER = 'renfield-plugin-tokens';

/** Same rule as the shell's manifest validation. */
export const PLUGIN_ID_PATTERN = /^[a-z][a-z0-9-]{0,39}$/;

export const SDK_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

/** The shell's source tree this SDK belongs to (the SDK is used from a Renfield checkout). */
const SHELL_SRC = path.resolve(SDK_DIR, '../../src/frontend/src');

/** Import specifier -> members the shell lends; the shims are generated from it. */
export const HOST_EXPORTS_FILE = path.join(SHELL_SRC, 'plugins/sdk/host-exports.json');

/** Component classes the shell's stylesheet guarantees to plugin pages. */
export const CONTRACT_CLASSES_FILE = path.join(SHELL_SRC, 'plugins/sdk/contract-classes.json');

/** @returns {Promise<Record<string, string[]>>} */
export async function readHostExports() {
  return JSON.parse(await readFile(HOST_EXPORTS_FILE, 'utf8'));
}
