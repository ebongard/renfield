/**
 * Sample plugin page (issue #1742). It exists to exercise every
 * seam between a runtime-loaded plugin and the shell:
 *
 *  - React state and effects (the shell's React, not a second copy),
 *  - router hooks, links and nested routes below the plugin's own route,
 *  - a query through the shell's query client and API client,
 *  - translations through the shell's i18n instance, in the plugin's namespace,
 *  - the shell's auth hook,
 *  - a portal (a dialog rendered outside the page's element) into the target
 *    the shell provides, where this plugin's stylesheet still applies -- also
 *    when the dialog is open in the page's very first render (`?dialog=open`),
 *  - the shell's component classes (.card, .btn-primary, .btn-secondary) next
 *    to utilities that only this plugin's stylesheet defines.
 */
import { useEffect, useLayoutEffect, useRef, useState, version as reactVersion } from 'react';
import { createPortal } from 'react-dom';
import { Link, Route, Routes, useLocation, useNavigate, useParams, useSearchParams } from 'react-router';
import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { apiClient, useAuth, usePortalTarget } from '@renfield/plugin-host';
import { apiRoot as API_ROOT, namespace as NAMESPACE, pluginId } from '@renfield/plugin-meta';

interface PingResponse {
  message: string;
}

/**
 * A dialog portalled out of the page. Its box uses the same plugin-only
 * utilities as the token box on the page: they apply only because the portal
 * target carries the plugin's scope attribute.
 *
 * The dialog does what dialogs do when they mount: it focuses its button
 * (`autoFocus`) and measures itself in a layout effect. Both need the portal
 * target to be in the document by then; what the layout effect saw is written
 * onto the box for the harness to read.
 */
function SampleDialog({ onClose }: { onClose: () => void }) {
  const { t } = useTranslation(NAMESPACE);
  const target = usePortalTarget();
  const box = useRef<HTMLDivElement>(null);
  const [measured, setMeasured] = useState<{ connected: boolean; width: number } | null>(null);

  useLayoutEffect(() => {
    const element = box.current;
    if (element) setMeasured({ connected: element.isConnected, width: element.getBoundingClientRect().width });
  }, []);

  return createPortal(
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-gray-900/50 p-4" data-testid="sample-dialog">
      <div
        role="dialog"
        aria-modal="true"
        aria-label={t('dialogTitle')}
        ref={box}
        className="w-full max-w-md space-y-4 rounded-lg border-l-8 border-accent-600 bg-accent-50 p-5 text-accent-900 dark:border-accent-300 dark:bg-accent-900 dark:text-accent-50"
        data-testid="sample-dialog-box"
        data-connected-on-mount={measured ? String(measured.connected) : undefined}
        data-width-on-mount={measured ? String(Math.round(measured.width)) : undefined}
      >
        <p>{t('dialogBody')}</p>
        <button type="button" className="btn-primary" data-testid="sample-dialog-close" autoFocus onClick={onClose}>
          {t('dialogClose')}
        </button>
      </div>
    </div>,
    target,
  );
}

function Overview() {
  const { t } = useTranslation(NAMESPACE);
  const [searchParams] = useSearchParams();
  // `?dialog=open` opens the dialog in the first render of the page.
  const [dialogOpen, setDialogOpen] = useState(() => searchParams.get('dialog') === 'open');
  const { user } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const [count, setCount] = useState(0);
  const [effectRan, setEffectRan] = useState(false);

  useEffect(() => {
    setEffectRan(true);
  }, []);

  const ping = useQuery({
    queryKey: ['plugin', pluginId, 'ping'],
    queryFn: async () => (await apiClient.get<PingResponse>(`${API_ROOT}/ping`)).data,
  });

  return (
    <div className="space-y-6">
      <header>
        <h1 className="text-2xl font-bold text-gray-900 dark:text-white">{t('title')}</h1>
        <p className="text-gray-600 dark:text-gray-400">{t('intro')}</p>
      </header>

      <section className="card space-y-3" data-testid="sample-card">
        <p data-testid="sample-greeting">{t('greeting', { name: user?.username ?? '—' })}</p>
        <p data-testid="sample-react-version">{t('reactVersion', { version: reactVersion })}</p>
        <p data-testid="sample-effect">{t('effect', { state: effectRan ? t('yes') : t('no') })}</p>
        <p data-testid="sample-location">{t('location', { path: location.pathname })}</p>
        <p data-testid="sample-counter">{t('counter', { count })}</p>
        <div className="flex flex-wrap gap-3">
          <button type="button" className="btn-primary" data-testid="sample-increment" onClick={() => setCount((n) => n + 1)}>
            {t('increment')}
          </button>
          <button type="button" className="btn-secondary" data-testid="sample-open-detail" onClick={() => navigate('unit/3')}>
            {t('openDetail')}
          </button>
          <Link className="btn-secondary" data-testid="sample-to-tasks" to="/tasks">
            {t('toTasks')}
          </Link>
          <button type="button" className="btn-secondary" data-testid="sample-open-dialog" onClick={() => setDialogOpen(true)}>
            {t('openDialog')}
          </button>
        </div>
        {dialogOpen && <SampleDialog onClose={() => setDialogOpen(false)} />}
      </section>

      <section className="card p-4" data-testid="sample-card-compact">
        <p data-testid="sample-query">
          {ping.isPending && t('queryLoading')}
          {ping.isError && t('queryError')}
          {ping.data && t('queryResult', { message: ping.data.message })}
        </p>
      </section>

      {/* Utilities the shell's stylesheet does not contain: they only work if
          the plugin's own stylesheet is applied, in both themes. */}
      <section
        className="rounded-lg border-l-8 border-accent-600 bg-accent-50 p-5 text-accent-900 dark:border-accent-300 dark:bg-accent-900 dark:text-accent-50"
        data-testid="sample-token-box"
      >
        {t('tokens')}
      </section>

      {/* A white surface whose dark-mode partner differs from the one the
          shell pairs it with (the shell uses gray 800): harmless when the
          stylesheet is scoped, and the class that turns the shell white in
          dark mode when it is not (the negative control). Class names are not
          spelled out here -- Tailwind scans comments too. */}
      <section
        className="rounded-lg border border-gray-200 bg-white p-5 text-gray-900 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-100"
        data-testid="sample-surface"
      >
        {t('surface')}
      </section>
    </div>
  );
}

function Detail() {
  const { t } = useTranslation(NAMESPACE);
  const { unit } = useParams();
  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-bold text-gray-900 dark:text-white">{t('detailTitle')}</h1>
      <section className="card" data-testid="sample-detail">
        <p>{t('detailBody', { unit })}</p>
      </section>
      <Link className="btn-secondary" data-testid="sample-back" to="..">
        {t('backToOverview')}
      </Link>
    </div>
  );
}

export default function SamplePage() {
  return (
    <Routes>
      <Route index element={<Overview />} />
      <Route path="unit/:unit" element={<Detail />} />
    </Routes>
  );
}
