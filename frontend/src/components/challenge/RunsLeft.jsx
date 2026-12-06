import React from 'react';
import { useTranslation } from 'react-i18next';
import Notice from '../ui/Notice';
import { useApiErrorText } from '../../hooks/useApiError';
import { formatClock } from '../../utils/formatDate';

/**
 * The competitor's runs left on one task, or why the server refuses a new run now and when
 * that changes, from the same quota checks as the submit gate.
 * @param {{ row: any, timeZone?: string }} props `row` is the task's row of my-status
 */
export default function RunsLeft({ row, timeZone = undefined }) {
  const { t } = useTranslation();
  const formatApiError = useApiErrorText({ timeZone });
  if (!row) return null;
  if (row.blocked) {
    return (
      <div data-testid="runs-left">
        <Notice tone="warning">{formatApiError(row.blocked)}</Notice>
      </div>
    );
  }
  return (
    <div className="flex flex-col gap-1.5" data-testid="runs-left">
      <p className="text-xs text-slate-400">
        {t('challenge.runs_left.daily', {
          count: row.runs_left_today,
          limit: row.daily_limit,
          time: formatClock(row.resets_at, timeZone),
        })}
      </p>
      {row.period_limit != null && (
        <p className="text-xs text-slate-400">
          {t('challenge.runs_left.period', { limit: row.period_limit, used: row.period_used })}
        </p>
      )}
    </div>
  );
}
