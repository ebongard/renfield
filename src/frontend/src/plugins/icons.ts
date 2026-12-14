/**
 * Icons a plugin may name for its navigation entry. The manifest carries a
 * name, never markup: the shell renders its own icon component.
 */
import { Building2, Calculator, FileText, Home, Puzzle, Receipt, Wallet } from 'lucide-react';
import type { LucideIcon } from 'lucide-react';

const PLUGIN_ICONS: Record<string, LucideIcon> = {
  building: Building2,
  calculator: Calculator,
  document: FileText,
  home: Home,
  puzzle: Puzzle,
  receipt: Receipt,
  wallet: Wallet,
};

export function resolvePluginIcon(name: string | null): LucideIcon {
  if (name !== null && Object.prototype.hasOwnProperty.call(PLUGIN_ICONS, name)) return PLUGIN_ICONS[name];
  return Puzzle;
}
