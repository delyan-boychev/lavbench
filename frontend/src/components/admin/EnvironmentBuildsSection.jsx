import React from 'react';
import { useTranslation } from 'react-i18next';
import Notice from '../ui/Notice';
import EnvironmentEditor from './EnvironmentEditor';
import HfAssets from './HfAssets';
import StageEnvironment from './StageEnvironment';
import { useEnvironments } from './environmentState';

/**
 * The libraries a competition's workspaces and grading run with: one build for the
 * competition, and optionally one per stage instead of it.
 * @param {{ challengeId: string | number }} props
 */
export default function EnvironmentBuildsSection({ challengeId }) {
  const { t } = useTranslation();
  const { overview, failed, isLoading, refresh } = useEnvironments(challengeId);

  return (
    <section
      className="flex flex-col gap-5 pt-6 mt-6 border-t border-white/5"
      data-testid="environment-builds"
    >
      <div>
        <h3 className="text-sm font-bold text-white">{t('admin.environment.title')}</h3>
        <p className="text-xs text-slate-400">{t('admin.environment.intro')}</p>
      </div>
      {failed && (
        <Notice tone="error" role="alert">
          {t('api.ERR_NANOCOLAB_UNAVAILABLE')}
        </Notice>
      )}
      {isLoading && <p className="text-xs text-slate-500">{t('common.loading')}</p>}
      {overview && (
        <>
          <h4 className="text-xs font-bold text-slate-300">
            {t('admin.environment.competition_title')}
          </h4>
          <EnvironmentEditor
            key={overview.competition?.image_id || 'new'}
            challengeId={challengeId}
            environment={overview.competition}
            bases={overview.bases}
            suggestions={overview.suggestions}
            locked={overview.competition_locked}
            onSaved={refresh}
          />
          {overview.competition ? (
            <HfAssets
              challengeId={challengeId}
              build={overview.competition}
              locked={overview.competition_locked}
              onChanged={refresh}
            />
          ) : (
            <p className="text-xs text-slate-500">{t('admin.environment.hf_save_first')}</p>
          )}
          {overview.stages.length > 0 && (
            <section className="flex flex-col gap-3 pt-4 border-t border-white/5">
              <div>
                <h4 className="text-xs font-bold text-slate-300">
                  {t('admin.environment.stages_title')}
                </h4>
                <p className="text-xs text-slate-400">{t('admin.environment.stages_hint')}</p>
              </div>
              {overview.stages.map((stage) => (
                <StageEnvironment
                  key={stage.stage_id}
                  challengeId={challengeId}
                  stage={{ id: stage.stage_id }}
                  title={stage.title}
                />
              ))}
            </section>
          )}
        </>
      )}
    </section>
  );
}
