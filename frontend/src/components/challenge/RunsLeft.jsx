import React from 'react';
import { useTranslation } from 'react-i18next';
import Notice from '../ui/Notice';
import { formatClock } from '../../utils/formatDate';

/**
 * The competitor's runs left on one task today, and on the task's rolling limit when it has
 * one, as the server counts them for the submit gate.
 * @param {{ row: any, timeZone?: string }} props `row` is the task's row of my-status
 */
export default function RunsLeft({ row, timeZone = undefined }) {
  const { t } = useTranslation();
  if (!row) return null;
  const resetsAt = formatClock(row.resets_at, timeZone);
  const periodFull = row.period_limit != null && row.period_used >= row.period_limit;
  return (
    <div className="flex flex-col gap-1.5" data-testid="runs-left">
      {row.runs_left_today > 0 ? (
        <p className="text-xs text-slate-400">
          {t('challenge.runs_left.daily', {
            count: row.runs_left_today,
            limit: row.daily_limit,
            time: resetsAt,
          })}
        </p>
      ) : (
        <Notice tone="warning">
          {t('challenge.runs_left.none', { limit: row.daily_limit, time: resetsAt })}
        </Notice>
      )}
      {row.period_limit != null &&
        (periodFull ? (
          <Notice tone="warning">
            {t('challenge.runs_left.period_full', {
              limit: row.period_limit,
              time: formatClock(row.period_resets_at, timeZone),
            })}
          </Notice>
        ) : (
          <p className="text-xs text-slate-400">
            {t('challenge.runs_left.period', { limit: row.period_limit, used: row.period_used })}
          </p>
        ))}
    </div>
  );
}
