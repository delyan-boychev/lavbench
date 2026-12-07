import React from 'react';
import { useTranslation } from 'react-i18next';
import Badge from '../ui/Badge';
import Button from '../ui/Button';
import LoadingIndicator from '../ui/LoadingIndicator';
import Notice from '../ui/Notice';
import QueryErrorState from '../ui/QueryErrorState';
import SummaryList from '../ui/SummaryList';
import CheckList from './status/CheckList';
import ComponentCards from './status/ComponentCards';
import StatusAlerts from './status/StatusAlerts';
import WorkerList from './status/WorkerList';
import WorkspaceSummary from './status/WorkspaceSummary';
import { useApp } from '../../context/AppContext';
import { useApiErrorText } from '../../hooks/useApiError';
import { SYSTEM_STATUS_POLL_MS, useSystemStatusQuery } from '../../hooks/useSystemStatusQuery';
import { formatDateTime } from '../../utils/formatDate';
import { formatDuration, formatTimeAgo } from '../../utils/formatUnits';
import { browserTimeZone } from '../../utils/timezones';

// Twice the server's 30 s snapshot: an older one means the server could not compute a new one
const OUT_OF_DATE_MS = 60_000;

/**
 * The system status page: alerts first, then components, counts and, for admins, the causes.
 * @param {{
 *   role: 'admin' | 'jury',
 *   onOpenLink?: (link: { section: string, challenge_id?: string | null }) => void,
 * }} props
 */
export default function SystemStatus({ role, onOpenLink }) {
  const { t, i18n } = useTranslation();
  const locale = i18n.language || 'en';
  const { selectedChallenge } = useApp();
  const timeZone = selectedChallenge?.timezone || browserTimeZone();
  const { data, dataUpdatedAt, error, isLoading, isError, isFetching, refetch } =
    useSystemStatusQuery({ role });
  const formatApiError = useApiErrorText();
  const isAdmin = role === 'admin';

  const apiError = /** @type {{ code?: string, error?: string } | null} */ (error);
  const errorMessage = apiError?.code ? formatApiError(apiError) : '';
  // The snapshot's age when it arrived; polling keeps that within 15 s of now
  const ageSeconds = data ? Math.max(0, (dataUpdatedAt - Date.parse(data.updated_at)) / 1000) : 0;
  const updatedTime = data ? formatDateTime(data.updated_at, timeZone) : '';

  const header = (
    <div className="admin-card p-4 sm:p-6 flex flex-wrap justify-between items-center gap-4">
      <div className="min-w-0">
        <h2 className="text-xl font-bold text-white mb-1 flex flex-wrap items-center gap-3">
          {t('status.title')}
          {data && <Badge status={data.status} />}
        </h2>
        <p className="text-slate-400 text-xs">
          {t(isAdmin ? 'status.description' : 'status.description_jury', {
            seconds: SYSTEM_STATUS_POLL_MS / 1000,
          })}
        </p>
      </div>
      <div className="flex flex-wrap items-center gap-3">
        {data && (
          <time dateTime={data.updated_at} title={updatedTime} className="text-xs text-slate-500">
            {t('status.updated', { age: formatTimeAgo(ageSeconds, locale) })}
          </time>
        )}
        <Button
          variant="secondary"
          onClick={() => refetch()}
          disabled={isFetching}
          className="text-xs"
        >
          {isFetching ? t('status.refreshing') : t('status.refresh_now')}
        </Button>
      </div>
    </div>
  );

  if (isLoading || (isError && !data)) {
    return (
      <div className="flex flex-col gap-6 animate-fadein">
        {header}
        {isLoading ? (
          <LoadingIndicator className="py-12" />
        ) : (
          <QueryErrorState message={errorMessage} onRetry={() => refetch()} />
        )}
      </div>
    );
  }
  if (!data) return null;

  const { submissions } = data;
  const counts = [
    { key: 'queued', label: t('status.submissions.queued'), value: submissions.queued },
    {
      key: 'running',
      label: t('status.submissions.running'),
      value: t('status.submissions.running_value', {
        running: submissions.running,
        slots: submissions.slots,
      }),
    },
    {
      key: 'oldest',
      label: t('status.submissions.oldest_queued'),
      value:
        submissions.oldest_queued_seconds == null
          ? t('status.submissions.nothing_queued')
          : formatDuration(submissions.oldest_queued_seconds, locale),
    },
    { key: 'received', label: t('status.submissions.received'), value: submissions.received },
    {
      key: 'oldest-received',
      label: t('status.submissions.oldest_received'),
      value:
        submissions.oldest_received_seconds == null
          ? t('status.submissions.nothing_received')
          : formatDuration(submissions.oldest_received_seconds, locale),
    },
    {
      key: 'completed',
      label: t('status.submissions.completed_last_15m'),
      value: submissions.completed_last_15m,
    },
    {
      key: 'failed',
      label: t('status.submissions.failed_last_15m'),
      value: submissions.failed_last_15m,
    },
    {
      key: 'infra',
      label: t('status.submissions.failed_infra_last_15m'),
      value: submissions.failed_infra_last_15m,
    },
  ];

  return (
    <div className="flex flex-col gap-6 animate-fadein">
      {header}

      {isError ? (
        <Notice tone="warning" role="alert">
          {t('status.refresh_failed', { time: updatedTime })}
          {errorMessage && ` ${errorMessage}`}
        </Notice>
      ) : (
        ageSeconds * 1000 > OUT_OF_DATE_MS && (
          <Notice tone="warning">{t('status.out_of_date', { time: updatedTime })}</Notice>
        )
      )}

      <StatusAlerts alerts={data.alerts} timeZone={timeZone} onOpenLink={onOpenLink} />
      <ComponentCards components={data.components} reasons={data.reasons} />

      <section aria-labelledby="status-submissions-heading" className="admin-card p-4 sm:p-6">
        <h3 id="status-submissions-heading" className="text-sm font-bold text-white mb-3">
          {t('status.submissions.heading')}
        </h3>
        <SummaryList items={counts} />
      </section>

      {isAdmin && 'queues' in data && (
        <>
          <section aria-labelledby="status-queues-heading" className="admin-card p-4 sm:p-6">
            <h3 id="status-queues-heading" className="text-sm font-bold text-white mb-3">
              {t('status.queues.heading')}
            </h3>
            <SummaryList
              items={data.queues.map((queue) => ({
                key: queue.name,
                label: <span className="font-mono normal-case">{queue.name}</span>,
                value: t('status.queues.value', {
                  count: queue.consumers,
                  queued: queue.queued ?? t('common.not_available'),
                }),
              }))}
            />
          </section>
          <CheckList checks={data.checks} timeZone={timeZone} />
          <WorkerList workers={data.workers} updatedAt={data.updated_at} timeZone={timeZone} />
        </>
      )}

      <WorkspaceSummary workspaces={data.workspaces} timeZone={timeZone} />
    </div>
  );
}
