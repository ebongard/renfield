/**
 * The portal target of a plugin page.
 *
 * A plugin's stylesheet is scoped to elements carrying the plugin's root
 * attribute (see the build preset's `scopeCss`). UI that React portals out of
 * the page -- a dialog, a dropdown menu, a toast -- would leave that scope and
 * lose every utility only the plugin's stylesheet defines. The shell therefore
 * gives each mounted plugin page a second scoped element, a direct child of
 * `document.body` (so it escapes the page's overflow and stacking contexts
 * like a body portal does), and hands it to the plugin through the host API's
 * `usePortalTarget()`.
 */
import { createContext, useContext, useInsertionEffect, useState } from 'react';
import type { ReactNode } from 'react';

import { PLUGIN_PORTAL_ATTRIBUTE, PLUGIN_ROOT_ATTRIBUTE } from './types';

const PortalTargetContext = createContext<HTMLElement | null>(null);

/**
 * The element to pass to `createPortal` (or to a library's portal container
 * option) from inside a plugin page. Throws outside of one: there is no
 * scoped element to fall back to, and a silent fallback to `document.body`
 * would be exactly the unstyled portal this hook exists to prevent.
 */
export function usePortalTarget(): HTMLElement {
  const target = useContext(PortalTargetContext);
  if (!target) throw new Error('usePortalTarget() can only be used inside a plugin page');
  return target;
}

interface PluginPortalProviderProps {
  pluginId: string;
  children: ReactNode;
}

/** Owns the portal element of one mounted plugin page: created with it, removed with it. */
export function PluginPortalProvider({ pluginId, children }: PluginPortalProviderProps) {
  const [target] = useState(() => {
    const element = document.createElement('div');
    element.setAttribute(PLUGIN_ROOT_ATTRIBUTE, pluginId);
    element.setAttribute(PLUGIN_PORTAL_ATTRIBUTE, '');
    return element;
  });

  // Insertion effect, not a layout effect: React runs the layout effects (and
  // `autoFocus`) of the children BEFORE those of this provider, so a dialog the
  // plugin opens in its very first render would focus and measure inside an
  // element that is not in the document yet. Insertion effects run earlier,
  // while React applies the DOM changes of the commit -- by the time any
  // layout effect or `autoFocus` of the page runs, the target is attached.
  useInsertionEffect(() => {
    document.body.appendChild(target);
    return () => target.remove();
  }, [target]);

  return <PortalTargetContext.Provider value={target}>{children}</PortalTargetContext.Provider>;
}
