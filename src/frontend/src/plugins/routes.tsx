/**
 * Routes for plugin pages. Returned as `<Route>` elements (not a component)
 * because `<Routes>` only accepts routes as direct children.
 */
import { Component, Suspense, lazy } from 'react';
import type { ErrorInfo, ReactElement, ReactNode } from 'react';
import { Route } from 'react-router';
import { useTranslation } from 'react-i18next';
import { RefreshCw } from 'lucide-react';

import ProtectedRoute from '../components/ProtectedRoute';
import { Notice, PluginLoading } from './Notice';
import { reloadShell } from './reload';
import type { PluginUiEntry } from './types';

/** The shell's own loader chunk for plugin pages could not be fetched. */
export class PluginChunkError extends Error {
  /** What the failed `import()` rejected with. */
  readonly reason: unknown;

  constructor(reason: unknown) {
    super('The plugin page loader chunk could not be loaded');
    this.name = 'PluginChunkError';
    this.reason = reason;
  }
}

// Lazy: an instance without plugin pages never requests this chunk (and the
// service worker does not precache it, see vite.config.ts). The chunk file is
// named after this module; the precache exclusion matches that name.
const PluginPage = lazy(() =>
  import('./PluginPage').catch((reason: unknown) => {
    throw new PluginChunkError(reason);
  }),
);

function ReloadNotice() {
  const { t } = useTranslation();
  return (
    <Notice
      icon={<RefreshCw className="w-12 h-12 text-primary-700 dark:text-primary-400" aria-hidden="true" />}
      title={t('plugins.reloadTitle')}
      body={t('plugins.reloadBody')}
      action={
        <button type="button" className="btn-primary" onClick={() => void reloadShell()}>
          <RefreshCw className="w-4 h-4" aria-hidden="true" />
          <span>{t('plugins.reload')}</span>
        </button>
      }
    />
  );
}

interface ChunkBoundaryState {
  failed: boolean;
  error: unknown;
}

/**
 * Catches the failed fetch of the loader chunk, inside the layout.
 *
 * Because the chunk is not precached, a tab that was open during a frontend
 * rollout asks for a file name that no longer exists. `React.lazy` remembers
 * the rejection for the lifetime of the document, so no retry inside the page
 * can recover: the notice says that a reload is needed and offers it. Without
 * this boundary the error would reach the app-wide one above the layout and
 * replace the whole shell.
 *
 * Any other error is not this boundary's business and is passed on.
 */
class PluginChunkBoundary extends Component<{ children: ReactNode }, ChunkBoundaryState> {
  state: ChunkBoundaryState = { failed: false, error: null };

  static getDerivedStateFromError(error: unknown): ChunkBoundaryState {
    return { failed: true, error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    if (error instanceof PluginChunkError) {
      console.error('[plugins] loader chunk failed to load; a reload is needed', error.reason, info);
    }
  }

  render() {
    if (!this.state.failed) return this.props.children;
    if (!(this.state.error instanceof PluginChunkError)) throw this.state.error;
    return <ReloadNotice />;
  }
}

/**
 * One route per manifest entry, each covering the plugin's whole subtree
 * (`/plugins/<id>/*`) so the plugin can route below it. Permission-gated like
 * the shell's own routes; an empty manifest yields no route.
 *
 * The page is keyed by plugin id: all plugin routes sit at the same position
 * of the route tree, so without the key React would keep ONE page instance
 * across a navigation from plugin A to plugin B and carry A's state (its
 * loaded component, its retry count) into B's first render.
 *
 * The route has its own Suspense boundary so that the layout stays on screen
 * while the loader chunk arrives.
 */
export function pluginRoutes(entries: PluginUiEntry[]): ReactElement[] {
  return entries.map((entry) => (
    <Route
      key={`plugin:${entry.id}`}
      path={`${entry.route}/*`}
      element={
        <ProtectedRoute permission={entry.permission}>
          <PluginChunkBoundary>
            <Suspense fallback={<PluginLoading />}>
              <PluginPage key={entry.id} entry={entry} />
            </Suspense>
          </PluginChunkBoundary>
        </ProtectedRoute>
      }
    />
  ));
}
