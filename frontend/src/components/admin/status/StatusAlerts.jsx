import React from 'react';
import { useTranslation } from 'react-i18next';
import Button from '../../ui/Button';
import Notice from '../../ui/Notice';
import { formatDateTime } from '../../../utils/formatDate';
import { useTaskProblemText } from '../../../hooks/useApiError';

// Codes whose minutes are null when the event never happened
const NEVER_KEYS = new Set(['BACKUP_OVERDUE', 'SCHEDULER_STALE']);

/** The alert's text key under status.alert, picking the variant that fits its params. */
function alertKey(alert) {
  const { code, params } = alert;
  if (NEVER_KEYS.has(code) && params.minutes == null) return `${code}_never`;
  if (code === 'SCORING_DELAYED' && params.drain_minutes != null) return `${code}_drain`;
  if (code === 'ENVIRONMENT_NO_WORKER' && params.gpu_type) return `${code}_gpu`;
  return code;
}

/** Translate the params that are codes or may be missing before they fill the text. */
function alertParams(alert, t, problemText) {
  const { code, params } = alert;
  const values = { ...params };
  if (params.challenge != null) {
    values.name = params.stage ? `${params.challenge} / ${params.stage}` : params.challenge;
  }
  // The params also hold the problem's own fields (reason, file, values)
  if (code === 'TASK_PROBLEM') values.problem = problemText(params.problem, params);
  if (code === 'WORKER_PROBLEM') {
    values.problem = t(`status.worker_problem.${params.problem}`, params.problem);
  }
  if (code === 'WORKER_VERSION_MISMATCH' && params.version == null) {
    values.version = t('status.workers.unknown_version');
  }
  return values;
}

/**
 * The alert list: errors first, each with its start time and a link to the section to act in.
 * @param {{
 *   alerts: { key: string, severity: string, code: string, params: Record<string, any>,
 *     since?: string | null, link: { section: string, challenge_id?: string | null } }[],
 *   timeZone: string,
 *   onOpenLink?: (link: { section: string, challenge_id?: string | null }) => void,
 * }} props
 */
export default function StatusAlerts({ alerts, timeZone, onOpenLink }) {
  const { t } = useTranslation();
  const problemText = useTaskProblemText();
  const errors = alerts.filter((alert) => alert.severity === 'error').length;

  return (
    // A status region, not an alert, so a poll with the same alerts is not read out again
    <section role="status" aria-labelledby="status-alerts-heading" className="flex flex-col gap-3">
      <h3 id="status-alerts-heading" className="text-sm font-bold text-white px-1">
        {t('status.alerts.heading')}
        {alerts.length > 0 && (
          <span className="ml-2 text-xs font-normal text-slate-400">
            {t('status.alerts.counts', { errors, warnings: alerts.length - errors })}
          </span>
        )}
      </h3>
      {alerts.length === 0 ? (
        <p className="text-xs text-slate-400 px-1">{t('status.alerts.none')}</p>
      ) : (
        <ul className="flex flex-col gap-2">
          {alerts.map((alert) => {
            const params = alertParams(alert, t, problemText);
            const showLink = onOpenLink && alert.link.section !== 'system-status';
            return (
              <li key={alert.key}>
                <Notice
                  tone={alert.severity === 'error' ? 'error' : 'warning'}
                  className="flex flex-col sm:flex-row sm:items-center gap-2 sm:gap-4"
                >
                  <span className="flex-1 min-w-0 break-words">
                    {String(t(`status.alert.${alertKey(alert)}`, params))}
                  </span>
                  {alert.since && (
                    <time dateTime={alert.since} className="shrink-0 opacity-80">
                      {t('status.alerts.since', { time: formatDateTime(alert.since, timeZone) })}
                    </time>
                  )}
                  {showLink && (
                    <Button
                      variant="secondary"
                      className="text-xs w-full sm:w-auto shrink-0"
                      onClick={() => onOpenLink(alert.link)}
                    >
                      {t(`status.link.${alert.link.section}`)}
                    </Button>
                  )}
                </Notice>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
