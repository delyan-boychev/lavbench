import React, { useId } from 'react';
import { useTranslation } from 'react-i18next';
import Notice from '../ui/Notice';
import ToggleField from '../ui/ToggleField';
import EnvironmentBuild from './EnvironmentBuild';
import EnvironmentFields from './EnvironmentFields';
import { workspacesOffered } from '../../hooks/useEnvironmentQuery';

/**
 * The stage form's environment and compute; `draft` is null until the stage's row loads.
 * @param {{
 *   draft: import('../../utils/workspaceSetting').StageEnvironmentDraft | null,
 *   onChange: (draft: import('../../utils/workspaceSetting').StageEnvironmentDraft) => void,
 *   row?: any,
 *   catalog: { data?: any, isError: boolean, refetch?: () => void },
 *   hasSetting: boolean,
 *   onOpenSettings?: () => void,
 *   settingsReturnId?: string,
 *   errors?: Record<string, string>,
 *   onFieldEdit?: (field: string) => void,
 * }} props
 */
export default function StageEnvironmentSection({
  draft,
  onChange,
  row = undefined,
  catalog,
  hasSetting,
  onOpenSettings = undefined,
  settingsReturnId = undefined,
  errors = /** @type {Record<string, string>} */ ({}),
  onFieldEdit = undefined,
}) {
  const { t } = useTranslation();
  const fieldId = useId();
  if (!workspacesOffered(catalog)) return null;

  const locked = Boolean(row?.published_at);
  const disabled = locked || !draft;
  const set = (key, value) => {
    if (!draft) return;
    onFieldEdit?.(key);
    onChange({ ...draft, [key]: value });
  };

  return (
    <section
      className="flex flex-col gap-4 border-t border-white/5 pt-6 mt-2"
      data-testid="stage-environment"
    >
      <div className="flex flex-col gap-1">
        <h3 className="text-sm font-bold text-white">{t('admin.stages.environment.title')}</h3>
        <p className="text-xs text-slate-400">{t('admin.stages.environment.hint')}</p>
      </div>
      {!hasSetting ? (
        <Notice>
          {t('admin.stages.environment.not_set')}{' '}
          {onOpenSettings && (
            <button
              type="button"
              className="underline font-semibold"
              data-return-id={settingsReturnId}
              onClick={onOpenSettings}
            >
              {t('admin.stages.workspace_settings_link')}
            </button>
          )}
        </Notice>
      ) : (
        <>
          {locked && <Notice tone="warning">{t('admin.stages.environment.locked')}</Notice>}
          <ToggleField
            id={`${fieldId}-default`}
            label={t('admin.stages.environment.use_default')}
            checked={draft ? draft.use_default : true}
            onChange={(e) => set('use_default', e.target.checked)}
            disabled={disabled}
          />
          {errors.use_default && <Notice tone="error">{errors.use_default}</Notice>}
          {draft && !draft.use_default && (
            <EnvironmentFields
              value={draft}
              onChange={set}
              catalog={catalog}
              disabled={disabled}
              errors={errors}
            />
          )}
          {row && (
            <EnvironmentBuild env={row} profiles={catalog.data?.profiles} showSetup={false} />
          )}
        </>
      )}
    </section>
  );
}
