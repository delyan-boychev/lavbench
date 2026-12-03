import React from 'react';
import { useTranslation } from 'react-i18next';
import Badge from '../../ui/Badge';
import SummaryList from '../../ui/SummaryList';
import { formatDateTime } from '../../../utils/formatDate';
import { formatBytes, formatGigabytes, formatTimeAgo } from '../../../utils/formatUnits';

const NUMERIC = 'text-right tabular-nums';

/**
 * Seconds between a heartbeat and the moment the server computed the status. Both
 * times come from the server, so the browser clock does not skew the age.
 */
function heartbeatAge(lastSeen, updatedAt) {
  const age = (new Date(updatedAt).getTime() - new Date(lastSeen).getTime()) / 1000;
  return Number.isFinite(age) ? Math.max(0, age) : null;
}

/** The cells of one worker, shared by the desktop table and the phone cards. */
function useWorkerCells(updatedAt, timeZone) {
  const { t, i18n } = useTranslation();
  const locale = i18n.language || 'en';
  const na = t('common.not_available');

  return (worker) => {
    const age = worker.last_seen ? heartbeatAge(worker.last_seen, updatedAt) : null;
    const problem = worker.last_problem;
    return {
      status: (
        <span className="inline-flex flex-wrap gap-1">
          <Badge status={worker.online ? 'online' : 'stale'} />
          {worker.priority_steps_match === false && <Badge status="worker_outdated" />}
        </span>
      ),
      problem: problem
        ? t('status.workers.last_problem', {
            time: formatDateTime(problem.at, timeZone),
            problem: t(`status.worker_problem.${problem.code}`, problem.code),
          })
        : '',
      version: (
        <span className={worker.version_match ? '' : 'text-amber-300 font-bold'}>
          {worker.version || t('status.workers.unknown_version')}
        </span>
      ),
      disk: worker.disk_free_bytes != null ? formatBytes(worker.disk_free_bytes, locale) : na,
      lastSeen:
        worker.last_seen && age !== null ? (
          <time dateTime={worker.last_seen} title={formatDateTime(worker.last_seen, timeZone)}>
            {formatTimeAgo(age, locale)}
          </time>
        ) : (
          na
        ),
      ram: worker.ram_gb != null ? formatGigabytes(worker.ram_gb, locale) : na,
      gpu: worker.gpu_type
        ? worker.vram_gb != null
          ? `${worker.gpu_type} (${formatGigabytes(worker.vram_gb, locale)})`
          : worker.gpu_type
        : t('status.workers.no_gpu'),
    };
  };
}

/**
 * Worker heartbeats: a table on wide screens, one card per worker on phones.
 * @param {{ workers: any[], updatedAt: string, timeZone: string }} props
 */
export default function WorkerList({ workers, updatedAt, timeZone }) {
  const { t } = useTranslation();
  const cellsFor = useWorkerCells(updatedAt, timeZone);
  const na = t('common.not_available');

  return (
    <section aria-labelledby="status-workers-heading" className="admin-card p-4 sm:p-6">
      <h3 id="status-workers-heading" className="text-sm font-bold text-white mb-3">
        {t('status.workers.heading')}
      </h3>
      {workers.length === 0 ? (
        <p className="text-xs text-slate-500 italic">{t('status.workers.none')}</p>
      ) : (
        <>
          <div className="hidden md:block overflow-x-auto">
            <table className="data-table" aria-labelledby="status-workers-heading">
              <thead>
                <tr>
                  <th scope="col">{t('status.workers.name')}</th>
                  <th scope="col">{t('status.workers.type')}</th>
                  <th scope="col">{t('status.workers.queues')}</th>
                  <th scope="col">{t('status.workers.status')}</th>
                  <th scope="col">{t('status.workers.version')}</th>
                  <th scope="col" className="text-right">
                    {t('status.workers.disk_free')}
                  </th>
                  <th scope="col">{t('status.workers.last_seen')}</th>
                  <th scope="col" className="text-right">
                    {t('status.workers.concurrency')}
                  </th>
                  <th scope="col" className="text-right">
                    {t('status.workers.cpu_cores')}
                  </th>
                  <th scope="col" className="text-right">
                    {t('status.workers.ram')}
                  </th>
                  <th scope="col">{t('status.workers.gpu')}</th>
                </tr>
              </thead>
              <tbody>
                {workers.map((worker) => {
                  const cells = cellsFor(worker);
                  return (
                    <tr key={worker.name}>
                      <td className="font-mono font-semibold break-all">{worker.name}</td>
                      <td className="uppercase">{worker.type}</td>
                      <td className="font-mono">{worker.queues.join(', ') || na}</td>
                      <td>
                        {cells.status}
                        {cells.problem && (
                          <span className="block text-[11px] text-amber-300 mt-1">
                            {cells.problem}
                          </span>
                        )}
                      </td>
                      <td className="font-mono">{cells.version}</td>
                      <td className={`${NUMERIC} whitespace-nowrap`}>{cells.disk}</td>
                      <td className="whitespace-nowrap">{cells.lastSeen}</td>
                      <td className={NUMERIC}>{worker.concurrency ?? na}</td>
                      <td className={NUMERIC}>{worker.cpu_cores ?? na}</td>
                      <td className={`${NUMERIC} whitespace-nowrap`}>{cells.ram}</td>
                      <td>{cells.gpu}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <ul className="md:hidden flex flex-col gap-3" data-testid="worker-cards">
            {workers.map((worker) => {
              const cells = cellsFor(worker);
              return (
                <li
                  key={worker.name}
                  className="bg-slate-900/40 border border-white/5 rounded-xl p-3 flex flex-col gap-2"
                >
                  <h4 className="font-mono font-semibold text-xs text-white break-all">
                    {worker.name}
                  </h4>
                  {cells.status}
                  {cells.problem && <p className="text-[11px] text-amber-300">{cells.problem}</p>}
                  <SummaryList
                    className="grid grid-cols-2 gap-x-4 gap-y-2"
                    items={[
                      { key: 'type', label: t('status.workers.type'), value: worker.type },
                      {
                        key: 'queues',
                        label: t('status.workers.queues'),
                        value: worker.queues.join(', ') || na,
                      },
                      { key: 'version', label: t('status.workers.version'), value: cells.version },
                      { key: 'disk', label: t('status.workers.disk_free'), value: cells.disk },
                      { key: 'seen', label: t('status.workers.last_seen'), value: cells.lastSeen },
                      {
                        key: 'concurrency',
                        label: t('status.workers.concurrency'),
                        value: worker.concurrency ?? na,
                      },
                    ]}
                  />
                </li>
              );
            })}
          </ul>
        </>
      )}
    </section>
  );
}
