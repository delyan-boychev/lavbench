import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import Badge from '../ui/Badge';
import Button from '../ui/Button';
import Disclosure from '../ui/Disclosure';
import EmptyState from '../ui/EmptyState';
import LoadingIndicator from '../ui/LoadingIndicator';
import QueryErrorState from '../ui/QueryErrorState';
import RestoreFilesDialog from './RestoreFilesDialog';
import { useNotifications } from '../../context/NotificationsContext';
import { useApiError } from '../../hooks/useApiError';
import { useWorkspacesQuery } from '../../hooks/useEnvironmentQuery';
import { useRestoreWorkspaceFiles } from '../../hooks/useEnvironmentMutations';
import { formatLocalizedDate } from '../../utils/formatDate';

/**
 * Every registered student with their workspace and latest submission; admins can restore a
 * task's files from a row the API offers it on.
 * @param {{ challengeId: string, environmentId: string, timezone: string, refetchInterval?: number | false }} props
 */
export default function WorkspaceList({ challengeId, environmentId, timezone, refetchInterval }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const { data, isPending, isError, refetch } = useWorkspacesQuery(challengeId, environmentId, {
    enabled: open,
    refetchInterval,
  });
  const { showToast } = useNotifications();
  const { showApiError } = useApiError();
  const restore = useRestoreWorkspaceFiles(challengeId, environmentId);
  const [restoreFor, setRestoreFor] = useState(/** @type {any} */ (null));
  const rows = data?.workspaces || [];
  const withActions = rows.some((row) => row.actions?.length > 0);
  const studentName = (row) => row?.alias || row?.username || null;

  const handleRestore = async (taskId) => {
    const row = restoreFor;
    try {
      await restore.mutateAsync({ userId: row.user_id, taskId });
      showToast(t('environment.workspaces.restore_started', { student: studentName(row) }));
      setRestoreFor(null);
    } catch (error) {
      showApiError(error, 'environment.workspaces.restore_failed');
    }
  };
  const opened = rows.filter((row) => row.opened).length;
  const formatTime = (iso) =>
    iso ? formatLocalizedDate(iso, { timeZone: timezone, year: undefined }) : '—';

  return (
    <div data-testid="workspace-list">
      <Disclosure
        variant="secondary"
        label={open ? t('environment.workspaces.hide') : t('environment.workspaces.show')}
        open={open}
        onToggle={() => setOpen(!open)}
        aside={
          open &&
          data && (
            <span className="text-xs text-slate-400">
              {t('environment.workspaces.summary', { opened, total: rows.length })}
            </span>
          )
        }
      >
        {isPending ? (
          <LoadingIndicator className="py-6" />
        ) : isError && !data ? (
          <QueryErrorState onRetry={refetch} minHeight={120} />
        ) : rows.length === 0 ? (
          <EmptyState message={t('environment.workspaces.empty')} minHeight={80} surface={false} />
        ) : (
          <div className="flex flex-col gap-2">
            <div className="overflow-x-auto max-h-96 overflow-y-auto border border-white/5 rounded-xl">
              <table className="data-table">
                <thead>
                  <tr>
                    <th scope="col">{t('environment.workspaces.student')}</th>
                    <th scope="col">{t('environment.workspaces.first_open')}</th>
                    <th scope="col">{t('environment.workspaces.last_open')}</th>
                    <th scope="col">{t('environment.workspaces.latest_submission')}</th>
                    {withActions && (
                      <th scope="col">
                        <span className="sr-only">{t('environment.workspaces.actions')}</span>
                      </th>
                    )}
                  </tr>
                </thead>
                <tbody>
                  {/* The jury's alias view carries no user id, so the alias keys the row */}
                  {rows.map((row) => (
                    <tr key={row.user_id ?? row.alias}>
                      <td>
                        <span className="font-semibold">{row.alias}</span>
                        {row.username && (
                          <span className="block text-[10px] text-slate-500">{row.username}</span>
                        )}
                      </td>
                      <td className="whitespace-nowrap text-slate-400">
                        {row.opened
                          ? formatTime(row.created_at)
                          : t('environment.workspaces.not_opened')}
                      </td>
                      <td className="whitespace-nowrap text-slate-400">
                        {formatTime(row.last_launched_at)}
                      </td>
                      <td className="whitespace-nowrap">
                        {row.last_submission_status ? (
                          <span className="inline-flex items-center gap-2">
                            <Badge status={row.last_submission_status} />
                            <span className="text-slate-400">
                              {formatTime(row.last_submission_at)}
                            </span>
                          </span>
                        ) : (
                          '—'
                        )}
                      </td>
                      {withActions && (
                        <td className="whitespace-nowrap text-right">
                          {row.state === 'restoring' ? (
                            <span className="text-xs text-slate-400">
                              {t('environment.workspaces.restoring')}
                            </span>
                          ) : (
                            row.actions?.includes('restore') && (
                              <Button
                                variant="secondary"
                                size="sm"
                                onClick={() => setRestoreFor(row)}
                                aria-label={t('environment.workspaces.restore_label', {
                                  student: studentName(row),
                                })}
                              >
                                {t('environment.workspaces.restore')}
                              </Button>
                            )
                          )}
                        </td>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="text-[10px] text-slate-500">
              {t('environment.workspaces.times_in', { timezone })}
            </p>
          </div>
        )}
      </Disclosure>
      <RestoreFilesDialog
        key={restoreFor?.user_id ?? 'closed'}
        student={studentName(restoreFor)}
        tasks={data?.tasks || []}
        isPending={restore.isPending}
        onConfirm={handleRestore}
        onClose={() => setRestoreFor(null)}
      />
    </div>
  );
}
