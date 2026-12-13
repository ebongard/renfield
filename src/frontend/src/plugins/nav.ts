/** Navigation entries for plugin pages, in the shape `Layout` renders. */
import type { LucideIcon } from 'lucide-react';

import { resolvePluginIcon } from './icons';
import type { PluginNavSection, PluginUiEntry } from './types';

export interface PluginNavItem {
  name: string;
  href: string;
  icon: LucideIcon;
  permission?: string[];
  /** A plugin owns every path below its route, so the entry is active for all of them. */
  matchPrefix: true;
}

const FALLBACK_LANGUAGES = ['de', 'en'];

/** The label in the UI language, else German, else English, else any. */
export function pluginNavLabel(labels: Record<string, string>, language: string): string {
  const base = language.split('-')[0];
  for (const candidate of [language, base, ...FALLBACK_LANGUAGES]) {
    if (labels[candidate]) return labels[candidate];
  }
  return Object.values(labels)[0] ?? '';
}

export function pluginNavItems(
  entries: PluginUiEntry[],
  section: PluginNavSection,
  language: string,
): PluginNavItem[] {
  return entries
    .filter((entry) => entry.nav.section === section)
    .map((entry) => ({
      name: pluginNavLabel(entry.nav.label, language),
      href: entry.route,
      icon: resolvePluginIcon(entry.nav.icon),
      ...(entry.permission ? { permission: [entry.permission] } : {}),
      matchPrefix: true as const,
    }));
}
