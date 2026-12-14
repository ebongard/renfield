/**
 * The shell's one entry point to plugin pages, and -- with the placeholder
 * route `PluginPending` -- the only plugin code in the main bundle.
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
 *
 * Until the manifest is known, a path below `/plugins/` cannot be matched to a
 * page. `pending` says why (still loading, or the request failed -- typically
 * a restarting backend), so that a deep link or a reload on a plugin page
 * shows a spinner or a retry notice instead of an empty main area. Without the
 * flag nothing is pending: such an instance has no plugin pages. While the
 * flags themselves are unknown (loading, or their request failed) the same
 * placeholder applies, since nothing says yet that there are none.
 */
import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';

import apiClient from '../utils/axios';
import { keys, STALE } from '../api/keys';
import { useFeatureFlags } from '../api/resources/brain';
import { useAuth } from '../context/AuthContext';
import type { PluginUiEntry } from './types';

export type PluginWiring = typeof import('./PluginWiring');

/** Why the plugin pages are not known yet; null once they are, or when there are none. */
export type PluginUiPending = 'loading' | 'failed' | null;

export interface PluginUi {
  /** The plugin pages available to the current user. */
  entries: PluginUiEntry[];
  /** Turns entries into routes and navigation items; null while there are none. */
  wiring: PluginWiring | null;
  /** Set while the backend announces plugin pages but the manifest is not loaded. */
  pending: PluginUiPending;
  /** Asks for the manifest again (after `pending === 'failed'`). */
  retry: () => void;
}

const noop = () => {};

const NO_PLUGIN_UI: PluginUi = Object.freeze({ entries: [], wiring: null, pending: null, retry: noop });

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
 * has no plugin UI support, and when the request fails -- the last two told
 * apart by `pending`.
 */
export function usePluginUi(): PluginUi {
  const flags = useFeatureFlags();
  const featureFlags = flags.data;
  const { user, loading, authEnabled, isAuthenticated } = useAuth();
  const announced = featureFlags?.plugin_ui_enabled === true;
  const enabled = announced && !loading && (!authEnabled || isAuthenticated);
  const { data, isError, isFetching, refetch } = useQuery({
    // The backend filters by the caller's permissions, so the cache is per user.
    queryKey: keys.plugins.ui(user?.id ?? null),
    queryFn: fetchPluginManifest,
    enabled,
    staleTime: STALE.CONFIG,
  });
  // Entries exist only after `fetchPluginManifest` resolved, which loaded the wiring.
  const entries = enabled && data && loadedWiring ? data : null;
  // Whether this instance has plugin pages at all is not known before the
  // feature flags are: a reload on a plugin page while the backend restarts
  // fails that request first, and must not leave the page blank either.
  const flagsKnown = featureFlags !== undefined;
  // Not yet asked (auth still resolving, or signed out: the route's guard
  // decides then), asking, or asking again after a failure: loading.
  let pending: PluginUiPending = null;
  if (!flagsKnown) pending = flags.isError && !flags.isFetching ? 'failed' : 'loading';
  else if (announced && entries === null) pending = isError && !isFetching ? 'failed' : 'loading';
  const refetchFlags = flags.refetch;
  return useMemo(() => {
    if (entries && entries.length > 0) return { entries, wiring: loadedWiring, pending: null, retry: noop };
    if (pending === null) return NO_PLUGIN_UI;
    return { entries: [], wiring: null, pending, retry: () => void (flagsKnown ? refetch() : refetchFlags()) };
  }, [entries, pending, flagsKnown, refetch, refetchFlags]);
}
