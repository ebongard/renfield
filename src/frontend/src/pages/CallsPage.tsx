/**
 * Calls Renfield answered itself (#1696): the list and one call's note + transcript.
 *
 * Name, reason and callback number are what the CALLER said: shown as plain text
 * (never as links or markup) and marked as unverified, next to the real caller ID.
 * Calls are deleted automatically at `expires_at`; anyone who may see them may
 * delete one sooner (the call's notifications go with it).
 */
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useNavigate, useParams } from 'react-router';
import { ArrowLeft, Check, Loader, Phone, Trash2, X, XCircle } from 'lucide-react';

import {
  useDeleteTelephonyCall,
  useTelephonyCall,
  useTelephonyCalls,
  type TelephonyCall,
} from '../api/resources/telephonyCalls';
import { formatDate, formatDateTime } from '../utils/datetime';

/** Display form like the notification (telephony_client.format_number). */
export function formatNumber(number: string | null, unknown: string): string {
  if (!number || !/^\+?[0-9]{3,20}$/.test(number)) return unknown;
  if (number.startsWith('+49') && number.length > 5) return `0${number.slice(3)}`;
  return number;
}

const KNOWN_REASONS = new Set([
  'done', 'max_turns', 'max_seconds', 'no_input', 'caller_hangup', 'error', 'shutdown', 'aborted', 'connect_failed',
]);

function useReasonLabel() {
  const { t } = useTranslation();
  return (reason: string | null) =>
    reason && KNOWN_REASONS.has(reason) ? t(`calls.endReason.${reason}`) : t('calls.endReason.running');
}

export default function CallsPage() {
  const params = useParams<{ id?: string }>();
  if (params.id === undefined) return <CallList />;
  const id = Number(params.id);
  return <CallDetail id={Number.isInteger(id) && id > 0 ? id : null} />;
}

function CallList() {
  const { t } = useTranslation();
  const calls = useTelephonyCalls();
  const reasonLabel = useReasonLabel();
  const unknown = t('calls.unknownCaller');

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-semibold text-gray-900 dark:text-white">{t('calls.title')}</h1>
        <p className="text-sm text-gray-500 dark:text-gray-400 mt-1">{t('calls.subtitle')}</p>
      </div>
      {calls.isLoading ? (
        <div className="card text-center py-12">
          <Loader className="w-8 h-8 animate-spin mx-auto text-gray-500 dark:text-gray-400" aria-label={t('common.loading')} />
        </div>
      ) : calls.isError ? (
        <div className="card text-center py-12 text-red-600 dark:text-red-400">{calls.errorMessage}</div>
      ) : (calls.data ?? []).length === 0 ? (
        <div className="card text-center py-12 text-gray-500 dark:text-gray-400" data-testid="calls-empty">
          {t('calls.empty')}
        </div>
      ) : (
        <ul className="card divide-y divide-gray-200 dark:divide-gray-700 p-0" data-testid="calls-list">
          {(calls.data ?? []).map((call: TelephonyCall) => (
            <li key={call.id}>
              <Link
                to={`/calls/${call.id}`}
                className="flex items-start gap-3 px-4 py-3 hover:bg-gray-50 dark:hover:bg-gray-800"
              >
                <Phone className="w-4 h-4 mt-1 shrink-0 text-gray-400 dark:text-gray-500" aria-hidden="true" />
                <div className="min-w-0 flex-1">
                  <p className="text-sm font-medium text-gray-900 dark:text-white truncate">
                    {call.name || formatNumber(call.caller, unknown)}
                  </p>
                  {call.reason && (
                    <p className="text-xs text-gray-600 dark:text-gray-300 line-clamp-2 break-words">{call.reason}</p>
                  )}
                  <p className="text-xs text-gray-500 dark:text-gray-400 mt-0.5">
                    {formatDateTime(call.started_at)} · {reasonLabel(call.end_reason)}
                  </p>
                </div>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function CallDetail({ id }: { id: number | null }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const call = useTelephonyCall(id);
  const remove = useDeleteTelephonyCall();
  const reasonLabel = useReasonLabel();
  const [confirming, setConfirming] = useState(false);
  const unknown = t('calls.unknownCaller');

  const backLink = (
    <Link to="/calls" className="inline-flex items-center gap-1 text-sm text-primary-600 dark:text-primary-400 hover:underline">
      <ArrowLeft className="w-4 h-4" aria-hidden="true" />
      {t('calls.backToList')}
    </Link>
  );

  if (id === null || call.isError) {
    return (
      <div className="space-y-6">
        {backLink}
        <div className="card text-center py-12">
          <XCircle className="w-12 h-12 mx-auto text-red-500 mb-3" aria-hidden="true" />
          <p className="font-medium text-gray-700 dark:text-gray-300">
            {id === null ? t('calls.notFound') : call.errorMessage}
          </p>
        </div>
      </div>
    );
  }
  if (call.isLoading || !call.data) {
    return (
      <div className="space-y-6">
        {backLink}
        <div className="card text-center py-12">
          <Loader className="w-8 h-8 animate-spin mx-auto text-gray-500 dark:text-gray-400" aria-label={t('common.loading')} />
        </div>
      </div>
    );
  }

  const c = call.data;
  const handleDelete = async () => {
    if (remove.isPending) return;
    try {
      await remove.mutateAsync(c.id);
      navigate('/calls');
    } catch {
      setConfirming(false); // shown via remove.errorMessage
    }
  };
  const said = c.name || c.reason || c.callback;

  return (
    <div className="space-y-6">
      {backLink}
      <div className="card space-y-4">
        <div className="flex items-start justify-between gap-4">
          <div className="min-w-0">
            <h1 className="text-xl font-semibold text-gray-900 dark:text-white break-words">
              {t('calls.detailTitle', { caller: formatNumber(c.caller, unknown) })}
            </h1>
            <p className="text-xs text-gray-500 dark:text-gray-400 mt-1">
              {formatDateTime(c.started_at)}
              {c.line ? ` · ${t('calls.toLine', { line: formatNumber(c.line, unknown) })}` : ''}
              {' · '}{reasonLabel(c.end_reason)}
            </p>
          </div>
          {confirming ? (
            <span className="inline-flex items-center gap-1 shrink-0">
              <button
                type="button"
                className="p-1 rounded text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-900/30"
                onClick={handleDelete}
                disabled={remove.isPending}
                aria-label={t('calls.confirmDelete')}
                title={t('calls.confirmDelete')}
              >
                {remove.isPending ? <Loader className="w-4 h-4 animate-spin" /> : <Check className="w-4 h-4" />}
              </button>
              <button
                type="button"
                className="p-1 rounded text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-700"
                onClick={() => setConfirming(false)}
                aria-label={t('calls.cancelDelete')}
                title={t('calls.cancelDelete')}
              >
                <X className="w-4 h-4" />
              </button>
            </span>
          ) : (
            <button
              type="button"
              className="p-1 rounded shrink-0 text-gray-400 hover:text-red-600 dark:hover:text-red-400 hover:bg-gray-100 dark:hover:bg-gray-700"
              onClick={() => setConfirming(true)}
              aria-label={t('calls.delete')}
              title={t('calls.delete')}
            >
              <Trash2 className="w-4 h-4" />
            </button>
          )}
        </div>
        {confirming && <p className="text-sm text-gray-600 dark:text-gray-400">{t('calls.deleteHint')}</p>}
        {remove.isError && <p className="text-sm text-red-600 dark:text-red-400">{remove.errorMessage}</p>}

        <section aria-labelledby="call-note-heading" className="space-y-1">
          <h2 id="call-note-heading" className="text-sm font-semibold text-gray-900 dark:text-white">
            {t('calls.note')}
          </h2>
          {said ? (
            <dl className="text-sm grid grid-cols-[auto_1fr] gap-x-3 gap-y-1" data-testid="call-note">
              {c.name && (<><dt className="text-gray-500 dark:text-gray-400">{t('calls.name')}</dt><dd className="text-gray-900 dark:text-white break-words">{c.name}</dd></>)}
              {c.reason && (<><dt className="text-gray-500 dark:text-gray-400">{t('calls.reason')}</dt><dd className="text-gray-900 dark:text-white break-words">{c.reason}</dd></>)}
              {c.callback && (<><dt className="text-gray-500 dark:text-gray-400">{t('calls.callback')}</dt><dd className="text-gray-900 dark:text-white">{formatNumber(c.callback, c.callback)}</dd></>)}
            </dl>
          ) : (
            <p className="text-sm text-gray-500 dark:text-gray-400">{t('calls.noNote')}</p>
          )}
          <p className="text-xs text-gray-500 dark:text-gray-400">{t('calls.unverified')}</p>
        </section>

        <section aria-labelledby="call-transcript-heading" className="space-y-2">
          <h2 id="call-transcript-heading" className="text-sm font-semibold text-gray-900 dark:text-white">
            {t('calls.transcript')}
          </h2>
          {c.transcript.length === 0 ? (
            <p className="text-sm text-gray-500 dark:text-gray-400">{t('calls.noTranscript')}</p>
          ) : (
            <ol className="space-y-2" data-testid="call-transcript">
              {c.transcript.map((turn, i) => (
                <li key={i} className="text-sm">
                  <span className={`font-medium ${turn.speaker === 'caller' ? 'text-gray-900 dark:text-white' : 'text-primary-600 dark:text-primary-400'}`}>
                    {turn.speaker === 'caller' ? t('calls.speakerCaller') : t('calls.speakerRenfield')}:
                  </span>{' '}
                  <span className="text-gray-700 dark:text-gray-300 break-words">{turn.text}</span>
                </li>
              ))}
            </ol>
          )}
        </section>
        <p className="text-xs text-gray-500 dark:text-gray-400">
          {t('calls.expires', { date: formatDate(c.expires_at) })}
        </p>
      </div>
    </div>
  );
}
