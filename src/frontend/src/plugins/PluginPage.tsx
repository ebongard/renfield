/**
 * Renders one plugin page inside the shell's layout and providers.
 *
 * The page is plugin-agnostic: it knows a manifest entry and nothing about the
 * plugin behind it. Four outcomes are visible to the user:
 *
 *  - loading: a spinner while the module and the stylesheet arrive,
 *  - loaded: the plugin's component, wrapped in the element its CSS is scoped to,
 *  - failed: the module could not be fetched, is not a valid plugin module, or
 *    threw while rendering -- a message with a retry button (plugin pages come
 *    from the backend, so they are unavailable while it restarts),
 *  - refused: the plugin was built for another host API version. Announced as
 *    such by the manifest, it is neither fetched nor run. If only the module
 *    itself reveals it (manifest and bundle disagree), the module has already
 *    been imported and its top-level code has run; it is still not rendered.
 *    See `HOST_API_VERSION` in types.ts.
 *
 * A plugin failure never leaves this component: the shell around it stays usable.
 */
import { Component, useEffect, useState } from 'react';
import type { ErrorInfo, ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, RefreshCw, ShieldAlert } from 'lucide-react';

import { loadPlugin } from './loader';
import type { PluginLoadResult } from './loader';
import { Notice, PluginLoading } from './Notice';
import { PluginPortalProvider } from './portal';
import { HOST_API_VERSION, PLUGIN_ROOT_ATTRIBUTE } from './types';
import type { PluginUiEntry } from './types';

type PageState = { status: 'loading' } | { status: 'failed' } | PluginLoadResult;

interface RenderBoundaryProps {
  pluginId: string;
  fallback: ReactNode;
  children: ReactNode;
}

interface RenderBoundaryState {
  failed: boolean;
}

/** Catches an error thrown while the plugin's component renders. */
class PluginRenderBoundary extends Component<RenderBoundaryProps, RenderBoundaryState> {
  state: RenderBoundaryState = { failed: false };

  static getDerivedStateFromError(): RenderBoundaryState {
    return { failed: true };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error(`[plugins] ${this.props.pluginId} failed while rendering`, error, info);
  }

  render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

interface PluginPageProps {
  entry: PluginUiEntry;
}

export default function PluginPage({ entry }: PluginPageProps) {
  const { t } = useTranslation();
  // A plugin the manifest announces for another version is refused without
  // fetching, let alone running, any of its code.
  const manifestCompatible = entry.api_version === HOST_API_VERSION;
  // Counts the user's retries on this mount; it only re-triggers the load.
  // Which module URL a load asks for is the loader's memory, not this state.
  const [retries, setRetries] = useState(0);
  const [state, setState] = useState<PageState>({ status: 'loading' });

  useEffect(() => {
    if (!manifestCompatible) return undefined;
    let cancelled = false;
    setState({ status: 'loading' });
    loadPlugin(entry).then(
      (result) => {
        if (!cancelled) setState(result);
      },
      (error: unknown) => {
        console.error(`[plugins] ${entry.id} failed to load`, error);
        if (!cancelled) setState({ status: 'failed' });
      },
    );
    return () => {
      cancelled = true;
    };
    // The entry is identified by its URLs; a new object with the same content
    // (a manifest refetch) must not reload the page.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [entry.id, entry.entry, entry.css, manifestCompatible, retries]);

  if (!manifestCompatible || state.status === 'incompatible') {
    const pluginApiVersion = state.status === 'incompatible' ? state.pluginApiVersion : entry.api_version;
    return (
      <Notice
        icon={<ShieldAlert className="w-12 h-12 text-primary-700 dark:text-primary-400" aria-hidden="true" />}
        title={t('plugins.incompatibleTitle')}
        body={t('plugins.incompatibleBody', {
          plugin: entry.id,
          pluginApiVersion,
          hostApiVersion: HOST_API_VERSION,
        })}
      />
    );
  }

  const failure = (
    <Notice
      icon={<AlertTriangle className="w-12 h-12 text-primary-700 dark:text-primary-400" aria-hidden="true" />}
      title={t('plugins.loadFailedTitle')}
      body={t('plugins.loadFailedBody')}
      action={
        <button type="button" className="btn-primary" onClick={() => setRetries((n) => n + 1)}>
          <RefreshCw className="w-4 h-4" aria-hidden="true" />
          <span>{t('plugins.retry')}</span>
        </button>
      }
    />
  );

  if (state.status === 'failed') return failure;

  if (state.status === 'loading') return <PluginLoading />;

  const PluginComponent = state.Component;
  return (
    // Keyed by retry: a retry after a render error mounts a fresh boundary.
    <PluginRenderBoundary key={retries} pluginId={entry.id} fallback={failure}>
      <PluginPortalProvider pluginId={entry.id}>
        <div {...{ [PLUGIN_ROOT_ATTRIBUTE]: entry.id }}>
          <PluginComponent />
        </div>
      </PluginPortalProvider>
    </PluginRenderBoundary>
  );
}
