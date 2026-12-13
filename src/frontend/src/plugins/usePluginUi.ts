/**
 * The shell's one entry point to plugin pages, and the only plugin code in the
 * main bundle.
 *
 * The manifest is requested only when the backend announces the capability
 * through the `plugin_ui_enabled` feature flag. A backend without it sends no
 * flag, so the shell makes no request, loads no plugin code and behaves
 * exactly as it did before plugin pages existed.
 *
 * With the flag, the wiring chunk (`PluginWiring`: manifest validation,
 * navigation entries, routes) is fetched IN PARALLEL with the manifest, so
 * keeping it out of the main bundle adds no round trip before a plugin's
 * navigation entry appears. The chunk is precached with the main chunk that
 * names it, so the two always come from the same build; a failed import is
 * therefore a network failure, and the next attempt asks again.
 */
import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';

import apiClient from '../utils/axios';
import { keys, STALE } from '../api/keys';
import { useFeatureFlags } from '../api/resources/brain';
import { useAuth } from '../context/AuthContext';
import type { PluginUiEntry } from './types';

export type PluginWiring = typeof import('./PluginWiring');

export interface PluginUi {
  /** The plugin pages available to the current user. */
  entries: PluginUiEntry[];
  /** Turns entries into routes and navigation items; null while there are none. */
  wiring: PluginWiring | null;
}

const NO_PLUGIN_UI: PluginUi = Object.freeze({ entries: [], wiring: null });

let loadedWiring: PluginWiring | null = null;
let wiringRequest: Promise<PluginWiring> | null = null;

function loadWiring(): Promise<PluginWiring> {
  wiringRequest ??= import('./PluginWiring').then(
    (wiring) => {
      loadedWiring = wiring;
      return wiring;
    },
    (error: unknown) => {
      // Forget the failure so that the query's next attempt asks again.
      wiringRequest = null;
      throw error;
    },
  );
  return wiringRequest;
}

async function fetchPluginManifest(): Promise<PluginUiEntry[]> {
  const [wiring, response] = await Promise.all([loadWiring(), apiClient.get<unknown>('/api/plugins/ui')]);
  return wiring.parsePluginManifest(response.data);
}

/**
 * Plugin pages for the current user; empty while unknown, when the backend
 * has no plugin UI support, and when the request fails.
 */
export function usePluginUi(): PluginUi {
  const { data: featureFlags } = useFeatureFlags();
  const { user, loading, authEnabled, isAuthenticated } = useAuth();
  const enabled =
    featureFlags?.plugin_ui_enabled === true && !loading && (!authEnabled || isAuthenticated);
  const { data } = useQuery({
    // The backend filters by the caller's permissions, so the cache is per user.
    queryKey: keys.plugins.ui(user?.id ?? null),
    queryFn: fetchPluginManifest,
    enabled,
    staleTime: STALE.CONFIG,
  });
  // Entries exist only after `fetchPluginManifest` resolved, which loaded the wiring.
  const entries = enabled && data && loadedWiring ? data : null;
  return useMemo(
    () => (entries && entries.length > 0 ? { entries, wiring: loadedWiring } : NO_PLUGIN_UI),
    [entries],
  );
}
