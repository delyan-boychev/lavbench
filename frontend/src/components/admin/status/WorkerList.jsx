import React from 'react';
import { useTranslation } from 'react-i18next';
import Badge from '../../ui/Badge';
import SummaryList from '../../ui/SummaryList';
import { formatDateTime } from '../../../utils/formatDate';
import { formatBytes, formatGigabytes, formatTimeAgo } from '../../../utils/formatUnits';

/**
 * Seconds between a heartbeat and the moment the server computed the status. Both
 * times come from the server, so the browser clock does not skew the age.
 */
function heartbeatAge(lastSeen, updatedAt) {
  const age = (new Date(updatedAt).getTime() - new Date(lastSeen).getTime()) / 1000;
  return Number.isFinite(age) ? Math.max(0, age) : null;
}

/** The facts of one worker, each formatted once. */
function useWorkerFacts(updatedAt, timeZone) {
  const { t, i18n } = useTranslation();
  const locale = i18n.language || 'en';
  const na = t('common.not_available');

  return (worker) => {
    const age = worker.last_seen ? heartbeatAge(worker.last_seen, updatedAt) : null;
    const problem = worker.last_problem;
    const gpu = worker.gpu_type
      ? worker.vram_gb != null
        ? `${worker.gpu_type} (${formatGigabytes(worker.vram_gb, locale)})`
        : worker.gpu_type
      : t(worker.type === 'gpu' ? 'status.workers.gpu_type_unset' : 'status.workers.no_gpu');
    // A notebook worker reports what one run gets; the server matches stages against it
    const sandbox = worker.queues.includes('gpu_queue')
      ? worker.gpu_sandbox
      : worker.queues.includes('cpu_queue')
        ? worker.cpu_sandbox
        : undefined;
    return {
      problem: problem
        ? t('status.workers.last_problem', {
            time: formatDateTime(problem.at, timeZone),
            problem: t(`status.worker_problem.${problem.code}`, problem.code),
          })
        : '',
      items: [
        {
          key: 'type',
          label: t('status.workers.type'),
          value: worker.type ? worker.type.toUpperCase() : na,
        },
        {
          key: 'queues',
          label: t('status.workers.queues'),
          value: <span className="font-mono">{worker.queues.join(', ') || na}</span>,
        },
        {
          key: 'version',
          label: t('status.workers.version'),
          value: (
            <span className={`font-mono ${worker.version_match ? '' : 'text-amber-300 font-bold'}`}>
              {worker.version || t('status.workers.unknown_version')}
            </span>
          ),
        },
        {
          key: 'disk',
          label: t('status.workers.disk_free'),
          value: worker.disk_free_bytes != null ? formatBytes(worker.disk_free_bytes, locale) : na,
        },
        {
          key: 'seen',
          label: t('status.workers.last_seen'),
          value:
            worker.last_seen && age !== null ? (
              <time dateTime={worker.last_seen} title={formatDateTime(worker.last_seen, timeZone)}>
                {formatTimeAgo(age, locale)}
              </time>
            ) : (
              na
            ),
        },
        {
          key: 'concurrency',
          label: t('status.workers.concurrency'),
          value: worker.concurrency ?? na,
        },
        { key: 'cores', label: t('status.workers.cpu_cores'), value: worker.cpu_cores ?? na },
        {
          key: 'ram',
          label: t('status.workers.ram'),
          value: worker.ram_gb != null ? formatGigabytes(worker.ram_gb, locale) : na,
        },
        { key: 'gpu', label: t('status.workers.gpu'), value: gpu },
        ...(sandbox === undefined
          ? []
          : [
              {
                key: 'run',
                label: t('status.workers.per_run'),
                value: sandbox
                  ? t('status.workers.per_run_value', {
                      memory: sandbox.memory_gib,
                      cpus: sandbox.cpu_cores,
                    })
                  : na,
              },
            ]),
      ],
    };
  };
}

/**
 * Worker heartbeats, one card per worker at every width: the full name heads the card and
 * every fact stays visible, so nothing is squeezed or hidden behind a scroll.
 * @param {{ workers: any[], updatedAt: string, timeZone: string }} props
 */
export default function WorkerList({ workers, updatedAt, timeZone }) {
  const { t } = useTranslation();
  const factsFor = useWorkerFacts(updatedAt, timeZone);

  return (
    <section aria-labelledby="status-workers-heading" className="admin-card p-4 sm:p-6">
      <h3 id="status-workers-heading" className="text-sm font-bold text-white mb-3">
        {t('status.workers.heading')}
      </h3>
      {workers.length === 0 ? (
        <p className="text-xs text-slate-500 italic">{t('status.workers.none')}</p>
      ) : (
        <ul className="flex flex-col gap-3" data-testid="worker-cards">
          {workers.map((worker) => {
            const facts = factsFor(worker);
            return (
              <li
                key={worker.name}
                className="bg-slate-900/40 border border-white/5 rounded-xl p-3 sm:p-4 flex flex-col gap-3"
              >
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
                  <h4 className="font-mono font-semibold text-xs text-white break-all">
                    {worker.name}
                  </h4>
                  <span className="inline-flex flex-wrap gap-1">
                    <Badge status={worker.online ? 'online' : 'stale'} />
                    {worker.priority_steps_match === false && <Badge status="worker_outdated" />}
                  </span>
                </div>
                {facts.problem && <p className="text-[11px] text-amber-300">{facts.problem}</p>}
                <SummaryList
                  className="grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-5 gap-x-4 gap-y-2"
                  items={facts.items}
                />
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
