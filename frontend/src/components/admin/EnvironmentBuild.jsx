import React from 'react';
import { useTranslation } from 'react-i18next';
import Badge from '../ui/Badge';
import Button from '../ui/Button';
import Notice from '../ui/Notice';
import { useNotifications } from '../../context/NotificationsContext';
import { useApiError, useApiErrorText } from '../../hooks/useApiError';
import { useRetryEnvironmentBuild } from '../../hooks/useEnvironmentMutations';
import { environmentSummary } from '../../utils/workspaceSetting';

const STATES = new Set(['NONE', 'WAITING', 'QUEUED', 'BUILDING', 'TESTING', 'READY', 'FAILED']);

/**
 * What an environment runs and the build of its image, with a retry for a failed one.
 * @param {{
 *   env: any,
 *   profiles?: { id: string, name: string }[],
 *   readOnly?: boolean,
 *   title?: string,
 *   showSetup?: boolean,
 * }} props
 */
export default function EnvironmentBuild({
  env,
  profiles = undefined,
  readOnly = false,
  title = '',
  showSetup = true,
}) {
  const { t } = useTranslation();
  const { showToast } = useNotifications();
  const { showApiError } = useApiError();
  const formatApiError = useApiErrorText();
  const retry = useRetryEnvironmentBuild(env.challenge_id);
  const build = env.build || {};
  const state = STATES.has(build.state) ? build.state : 'NONE';
  const failed = state === 'FAILED';
  // Publishing freezes the image, so only an unpublished stage builds again
  const canRetry = failed && !readOnly && Boolean(env.id) && !env.published_at;

  const handleRetry = async () => {
    try {
      await retry.mutateAsync(env.id);
      showToast(t('environment.build.retried'));
    } catch (error) {
      showApiError(error, 'environment.build.retry_failed');
    }
  };

  return (
    <div className="flex flex-col gap-1.5 min-w-0" data-testid="environment-build">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        {title && <span className="text-xs font-semibold text-slate-200">{title}</span>}
        <span className="text-xs text-slate-300">{environmentSummary(env, profiles, t)}</span>
        <Badge status={`build_${state.toLowerCase()}`} />
      </div>
      {showSetup && env.stage_id && (
        <p className="text-[11px] text-slate-400">
          {env.follows_default ? t('environment.build.follows') : t('environment.build.own')}
        </p>
      )}
      {failed && (
        <Notice tone="error" className="flex flex-col gap-2">
          <p>{formatApiError({ code: 'ERR_ENVIRONMENT_BUILD_FAILED', error: build.error })}</p>
          {build.error && (
            <p className="break-words">
              {t('environment.status.details', { message: build.error })}
            </p>
          )}
          {canRetry && (
            <Button
              variant="secondary"
              className="self-start"
              onClick={handleRetry}
              isLoading={retry.isPending}
            >
              {t('environment.build.retry')}
            </Button>
          )}
        </Notice>
      )}
    </div>
  );
}
