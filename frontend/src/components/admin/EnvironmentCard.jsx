import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import Button from '../ui/Button';
import Disclosure from '../ui/Disclosure';
import SummaryList from '../ui/SummaryList';
import EnvironmentBuild from './EnvironmentBuild';
import EnvironmentStatus from './EnvironmentStatus';
import ExtendEndButton from './ExtendEndButton';
import WorkspaceList from './WorkspaceList';
import { useApp } from '../../context/AppContext';
import { useApiError } from '../../hooks/useApiError';
import { usePublishEnvironment } from '../../hooks/useEnvironmentMutations';
import { formatDateTime } from '../../utils/formatDate';
import { environmentSummary } from '../../utils/workspaceSetting';

const TICK_MS = 30_000;

/** The phase line the backend's `phase` stands for, with its time while that is ahead. */
function phaseLine(env, t, timezone) {
  const at = (iso) => formatDateTime(iso, timezone);
  // The backend clears auto_publish_at once the automatic publish is due
  const autoDue = env.auto_publish && !env.auto_publish_at;
  switch (env.phase) {
    case 'unpublished':
      if (env.auto_publish_at) {
        return t('environment.view.phase.auto', { date: at(env.auto_publish_at) });
      }
      return autoDue
        ? t('environment.view.phase.auto_due')
        : t('environment.view.phase.unpublished', { start: at(env.starts_at) });
    case 'overdue':
      return autoDue ? t('environment.view.phase.auto_due') : t('environment.view.phase.overdue');
    case 'published':
      return t('environment.view.phase.published', { start: at(env.starts_at) });
    case 'open':
      return t('environment.view.phase.open', { end: at(env.closes_at) });
    case 'ended':
      return t(
        env.published_at
          ? 'environment.view.phase.ended'
          : 'environment.view.phase.ended_unpublished',
        { end: at(env.closes_at) },
      );
    default:
      return t('environment.view.phase.off');
  }
}

/**
 * Status and actions of one stage's environment, or the competition's; read-only for the jury.
 * @param {{
 *   env: any,
 *   challenge: any,
 *   readOnly: boolean,
 *   refetchInterval?: number | false,
 * }} props
 */
export default function EnvironmentCard({ env, challenge, readOnly, refetchInterval }) {
  const { t } = useTranslation();
  const { confirm, showToast } = useApp();
  const { showApiError } = useApiError();
  const [moreOpen, setMoreOpen] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const publish = usePublishEnvironment(challenge.id);
  const timezone = challenge.timezone || 'UTC';
  const published = Boolean(env.published_at);
  const owner = challenge.stages?.find((stage) => stage.id === env.stage_id) || challenge;
  const title = env.stage_title || t('environment.view.competition');

  // Re-render every 30 s, so "Checked ... ago" stays true between status updates
  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), TICK_MS);
    return () => clearInterval(timer);
  }, []);

  const canPublish = !readOnly && env.enabled && !published && env.status?.state === 'ready';
  // The server says whether the end can still move: its clock, not this computer's
  const canExtend = !readOnly && Boolean(owner.can_extend);

  const openWindow = t('environment.window_value', {
    start: formatDateTime(env.starts_at, timezone),
    end: formatDateTime(env.closes_at, timezone),
  });
  // The view loads no catalog, so the machine is named by its size
  const runs = environmentSummary(env, undefined, t);
  const disk = t('environment.disk_value', { disk: env.disk_gib });
  const folders = (env.folders || []).filter(Boolean);

  const handlePublish = async () => {
    const ok = await confirm({
      title: env.stage_id
        ? t('environment.publish_confirm_title', { stage: title })
        : t('environment.publish_confirm_title_competition'),
      message: (
        <div className="flex flex-col gap-3">
          <SummaryList
            className="grid grid-cols-1 gap-2"
            items={[
              { key: 'environment', label: t('environment.environment'), value: runs },
              { key: 'disk', label: t('environment.disk'), value: disk },
            ]}
          />
          <p>
            {env.phase === 'overdue'
              ? t('environment.publish_confirm_now')
              : t('environment.publish_confirm', {
                  start: formatDateTime(env.starts_at, timezone),
                })}
          </p>
        </div>
      ),
      confirmText: t('environment.publish_confirm_button'),
      focusCancel: true,
    });
    if (!ok) return;
    try {
      await publish.mutateAsync(env.id);
      showToast(t('environment.published'));
    } catch (error) {
      showApiError(error, 'environment.publish_failed');
    }
  };

  return (
    <div
      className="flex flex-col gap-4 border-t border-white/5 pt-5"
      data-testid="environment-card"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex flex-col gap-1 min-w-0">
          <h3 className="text-sm font-bold text-white">{title}</h3>
          <p className="text-xs text-slate-300" data-testid="environment-phase">
            {phaseLine(env, t, timezone)}
          </p>
        </div>
        {/* Readiness means nothing once a stage is over, and ended stages are no longer synced */}
        {env.phase !== 'ended' && <EnvironmentStatus status={env.status} nowMs={nowMs} />}
      </div>
      <EnvironmentBuild env={env} readOnly={readOnly} />
      {env.enabled && (
        <>
          <SummaryList
            items={[
              { key: 'window', label: t('environment.window'), value: openWindow },
              { key: 'disk', label: t('environment.disk'), value: disk },
              { key: 'places', label: t('environment.places'), value: env.max_attendance },
              {
                key: 'folders',
                label: t('environment.folders'),
                value:
                  folders.length > 0
                    ? folders.map((folder) => `${folder}/`).join(', ')
                    : t('environment.no_folders'),
              },
            ]}
          />
          <Disclosure
            label={t('environment.more_details')}
            open={moreOpen}
            onToggle={() => setMoreOpen(!moreOpen)}
          >
            <SummaryList
              items={[
                {
                  key: 'archive',
                  label: t('environment.archive_until'),
                  value: formatDateTime(env.archive_until, timezone),
                },
              ]}
            />
          </Disclosure>
        </>
      )}
      {(canPublish || canExtend) && (
        <div className="flex flex-wrap items-center gap-3">
          {canPublish && (
            <Button variant="accent" onClick={handlePublish} isLoading={publish.isPending}>
              {t('environment.publish')}
            </Button>
          )}
          {canExtend && (
            <ExtendEndButton
              challengeId={challenge.id}
              stageId={env.stage_id}
              currentEnd={owner.end_time}
              timezone={timezone}
            />
          )}
        </div>
      )}
      {env.id && env.enabled && (
        <WorkspaceList
          challengeId={challenge.id}
          environmentId={env.id}
          timezone={timezone}
          refetchInterval={refetchInterval}
        />
      )}
    </div>
  );
}
