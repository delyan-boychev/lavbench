import React from 'react';
import { useTranslation } from 'react-i18next';
import Badge from '../../ui/Badge';
import SummaryList from '../../ui/SummaryList';
import { formatDateTime } from '../../../utils/formatDate';

/**
 * Readiness of the workspaces of competitions that are running or about to start.
 * @param {{
 *   workspaces: { challenge_id: string, challenge_title: string, stage_id?: string | null,
 *     stage_title?: string | null, phase: string, state: string, fetched_at?: string | null }[],
 *   timeZone: string,
 * }} props
 */
export default function WorkspaceSummary({ workspaces, timeZone }) {
  const { t } = useTranslation();
  if (workspaces.length === 0) return null;

  return (
    <section aria-labelledby="status-workspaces-heading" className="admin-card p-4 sm:p-6">
      <h3 id="status-workspaces-heading" className="text-sm font-bold text-white mb-3">
        {t('status.workspaces.heading')}
      </h3>
      <ul className="flex flex-col gap-3">
        {workspaces.map((row) => (
          <li
            key={`${row.challenge_id}:${row.stage_id || ''}`}
            className="bg-slate-900/40 border border-white/5 rounded-xl p-3 flex flex-col gap-2"
          >
            <h4 className="text-xs font-bold text-white break-words">
              {row.stage_title
                ? `${row.challenge_title} / ${row.stage_title}`
                : row.challenge_title}
            </h4>
            <SummaryList
              className="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-2"
              items={[
                {
                  key: 'phase',
                  label: t('status.workspaces.phase'),
                  value: t(`status.phase.${row.phase}`, row.phase),
                },
                {
                  key: 'state',
                  label: t('status.workspaces.state'),
                  value: <Badge status={`env_${row.state}`} />,
                },
                {
                  key: 'checked',
                  label: t('status.workspaces.checked'),
                  value: formatDateTime(row.fetched_at, timeZone),
                },
              ]}
            />
          </li>
        ))}
      </ul>
    </section>
  );
}
