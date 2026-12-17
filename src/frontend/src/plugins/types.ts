/**
 * Contract between the shell and a runtime-loaded plugin page (issue #1742,
 * phase 0). Three parties meet here:
 *
 *  - the backend manifest (`GET /api/plugins/ui`) describes which plugin pages
 *    exist for the caller,
 *  - the plugin's entry module (an ES module served same-origin by the plugin's
 *    backend) exports the page component,
 *  - the shell hands the plugin its own React, router, query client, API client,
 *    auth and i18n (`hostApi.ts`) so that exactly one instance of each exists.
 *
 * This file is dependency-free on purpose: it is imported by the shell's main
 * bundle (manifest, routes, navigation), which must not pull in the host API.
 */
import type { ComponentType } from 'react';

/**
 * Version of the host API. A plugin is built against exactly one version; the
 * shell refuses any other with a visible message.
 * Bump on every breaking change of `HostApi` or of the module contract below.
 *
 * Limit of the refusal: only the manifest's `api_version` is known BEFORE the
 * module is fetched. A plugin announced with a foreign version is never
 * fetched, let alone run. A manifest that states this version for a module
 * built against another one is caught only after the import -- the module's
 * top-level code has then already run against this host API and its
 * stylesheet is in the document; the page is still not rendered. The backend
 * must therefore derive `api_version` from the built bundle, never from a
 * separately maintained value: the SDK build (packages/plugin-sdk) writes the
 * module's `meta.apiVersion` and the `api_version` of `manifest.json` from one
 * constant, and the backend reads the manifest file.
 */
export const HOST_API_VERSION = 1;

/** Name of the read-only global through which the plugin's shims reach the host API. */
export const HOST_API_GLOBAL = '__RENFIELD_PLUGIN_HOST__';

/** Attribute on the element that wraps a plugin page; the plugin's CSS is scoped to it. */
export const PLUGIN_ROOT_ATTRIBUTE = 'data-renfield-plugin';

/**
 * Marks the second scoped element of a mounted plugin page: the portal target
 * below `document.body` (see `portal.tsx`). It carries the root attribute too.
 */
export const PLUGIN_PORTAL_ATTRIBUTE = 'data-renfield-plugin-portal';

/** Where a plugin's navigation entry appears. */
export type PluginNavSection = 'main' | 'admin';

/** One plugin page as listed by `GET /api/plugins/ui`. */
export interface PluginUiEntry {
  /** Stable plugin id; also the URL segment and the i18n namespace suffix. */
  id: string;
  /** The plugin's own version (informational, shown in the refusal message). */
  version: string;
  /** Host API version the plugin UI was built against; must equal the module's `meta.apiVersion`. */
  api_version: number;
  /** Same-origin URL of the ES module, below `/api/plugins/<id>/ui/`. */
  entry: string;
  /** Same-origin URL of the plugin's stylesheet, or null. */
  css: string | null;
  /** Shell route the page is mounted at: always `/plugins/<id>`. */
  route: string;
  nav: {
    /** Label per language; the plugin's own translations are not loaded yet. */
    label: Record<string, string>;
    /** Name from the shell's icon allowlist (`icons.ts`); unknown => default icon. */
    icon: string | null;
    section: PluginNavSection;
  };
  /** Permission the caller needs, or null for any signed-in user. */
  permission: string | null;
}

/** What a plugin's entry module must export. */
export interface PluginModule {
  default: ComponentType;
  meta: {
    id: string;
    apiVersion: number;
  };
  /** Translations per language, registered as i18n namespace `plugin-<id>`. */
  resources?: Record<string, Record<string, unknown>>;
}

/** i18n namespace a plugin's `resources` are registered under. */
export function pluginNamespace(id: string): string {
  return `plugin-${id}`;
}
