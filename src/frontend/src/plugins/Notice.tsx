/**
 * The two non-page states every plugin route can show: a notice (failed,
 * refused, reload needed) and the loading spinner. Shared by the route
 * (`routes.tsx`) and the page (`PluginPage.tsx`) so both look the same.
 */
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader } from 'lucide-react';

interface NoticeProps {
  icon: ReactNode;
  title: string;
  body: string;
  action?: ReactNode;
}

export function Notice({ icon, title, body, action }: NoticeProps) {
  return (
    <div className="flex justify-center px-4 py-12">
      <div className="card max-w-md w-full text-center" role="alert">
        <div className="flex justify-center mb-4">{icon}</div>
        <h2 className="text-xl font-bold text-gray-900 dark:text-white mb-2">{title}</h2>
        <p className="text-gray-600 dark:text-gray-400">{body}</p>
        {action && <div className="mt-6 flex justify-center">{action}</div>}
      </div>
    </div>
  );
}

export function PluginLoading() {
  const { t } = useTranslation();
  return (
    <div className="flex items-center justify-center min-h-[50vh]" role="status" aria-label={t('plugins.loading')}>
      <Loader className="w-8 h-8 animate-spin text-primary-500" aria-hidden="true" />
    </div>
  );
}
