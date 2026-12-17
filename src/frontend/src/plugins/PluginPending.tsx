/**
 * What a path below `/plugins/` shows while the plugin UI manifest is not
 * known: a spinner while it loads, a notice with a retry when it failed
 * (plugin pages come from the backend; while it restarts the manifest request
 * fails like the page's own module would).
 *
 * In the main bundle, next to `usePluginUi`, on purpose: the routes of the
 * lazily loaded wiring chunk can only exist after the manifest arrived, and
 * when the chunk itself failed to load there is nothing else to render this.
 *
 * Once the manifest is loaded this route is gone; a path that names no plugin
 * of the manifest then matches nothing, like any other unknown path.
 */
import type { ReactElement } from 'react';
import { Route } from 'react-router';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, RefreshCw } from 'lucide-react';

import ProtectedRoute from '../components/ProtectedRoute';
import { Notice, PluginLoading } from './Notice';
import type { PluginUiPending } from './usePluginUi';

interface PluginPendingProps {
  pending: Exclude<PluginUiPending, null>;
  onRetry: () => void;
}

export function PluginPending({ pending, onRetry }: PluginPendingProps) {
  const { t } = useTranslation();
  if (pending === 'loading') return <PluginLoading />;
  return (
    <Notice
      icon={<AlertTriangle className="w-12 h-12 text-primary-700 dark:text-primary-400" aria-hidden="true" />}
      title={t('plugins.loadFailedTitle')}
      body={t('plugins.loadFailedBody')}
      action={
        <button type="button" className="btn-primary" onClick={onRetry}>
          <RefreshCw className="w-4 h-4" aria-hidden="true" />
          <span>{t('plugins.retry')}</span>
        </button>
      }
    />
  );
}

/**
 * The placeholder route for every plugin path, or nothing when no manifest is
 * pending. Behind the sign-in guard like the plugin routes themselves: a
 * signed-out deep link goes to the login page, not to an endless spinner.
 */
export function pluginPendingRoute(pending: PluginUiPending, onRetry: () => void): ReactElement | null {
  if (pending === null) return null;
  return (
    <Route
      key="plugin:pending"
      path="/plugins/*"
      element={
        <ProtectedRoute>
          <PluginPending pending={pending} onRetry={onRetry} />
        </ProtectedRoute>
      }
    />
  );
}
