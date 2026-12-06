import React, { useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import Button from '../ui/Button';
import Disclosure from '../ui/Disclosure';
import InputField from '../ui/InputField';
import Notice from '../ui/Notice';
import QueryErrorState from '../ui/QueryErrorState';
import ToggleField from '../ui/ToggleField';
import CatalogError from './CatalogError';
import EnvironmentBuild from './EnvironmentBuild';
import EnvironmentFields from './EnvironmentFields';
import { useGuide } from '../../context/GuideContext';
import { workspacesOffered } from '../../hooks/useEnvironmentQuery';
import { revealElement } from '../../utils/reveal';
import { diskSummary, withCatalogDefaults } from '../../utils/workspaceSetting';

// The admin guide's "## 10. Student Workspaces" section, in every language
const GUIDE_SECTION = '10';

/**
 * The environment, compute and student workspaces of the competition forms, saved with them.
 * `settingLocked` (every stage published) and `environmentLocked` (every stage's environment
 * frozen) come from the environment list, null while it loads or after it failed
 * (`listFailed`) keeps the fields disabled;
 * `reveal` scrolls to the section and focuses its heading when the form opens.
 * @param {{
 *   draft: import('../../utils/workspaceSetting').WorkspaceDraft,
 *   onChange: (draft: import('../../utils/workspaceSetting').WorkspaceDraft) => void,
 *   catalog: { data?: any, isError: boolean, error: unknown, refetch?: () => void },
 *   timezone: string,
 *   environments?: any[],
 *   settingLocked?: boolean | null,
 *   environmentLocked?: boolean | null,
 *   listFailed?: boolean,
 *   onRetryList?: () => void,
 *   hasStages?: boolean,
 *   differences?: { stage_title: string, differs: string[] }[],
 *   reveal?: boolean,
 *   errors?: Record<string, string>,
 *   onFieldEdit?: (field: string) => void,
 * }} props
 */
export default function WorkspaceSettingsSection({
  draft,
  onChange,
  catalog,
  timezone,
  environments = [],
  settingLocked = false,
  environmentLocked = false,
  listFailed = false,
  onRetryList = undefined,
  hasStages = false,
  differences = [],
  reveal = false,
  errors = /** @type {Record<string, string>} */ ({}),
  onFieldEdit = undefined,
}) {
  const { t } = useTranslation();
  const { openGuide } = useGuide();
  const fieldId = useId();
  const sectionRef = useRef(null);
  const [moreOpen, setMoreOpen] = useState(() => Boolean(draft.archive_until));
  const [archiveError, setArchiveError] = useState(/** @type {string | undefined} */ (undefined));
  const data = catalog.data;

  // Opened during render, not in an effect, so the form's focus finds the refused field
  if (errors.archive_until !== archiveError) {
    setArchiveError(errors.archive_until);
    if (errors.archive_until) setMoreOpen(true);
  }

  useEffect(() => {
    if (reveal) revealElement(sectionRef.current, { focus: 'heading' });
  }, [reveal]);

  // An empty storage takes the catalog's default once it arrives
  useEffect(() => {
    if (!data || !draft.enabled) return;
    const filled = withCatalogDefaults(draft, data);
    if (Object.keys(filled).some((key) => filled[key] !== draft[key])) onChange(filled);
  }, [data, draft, onChange]);

  // A failed refetch keeps the catalog it had, which the fields still use
  if (catalog.isError && !catalog.data) return <CatalogError catalog={catalog} />;
  if (!workspacesOffered(catalog)) return null;

  const set = (key, value) => {
    onFieldEdit?.(key);
    onChange({ ...draft, [key]: value });
  };
  const locked = settingLocked === true;
  // Until the locks are known the fields stay disabled instead of flickering
  const disabled = settingLocked !== false;
  const environmentDisabled = environmentLocked !== false;
  // Rows without an id have nothing built yet
  const builds = environments.filter((env) => env.id);
  const limits = data?.workspace_gib;
  const { disk, published } = diskSummary(environments, Number(draft.workspace_gib) || 0);
  const leadHours = data?.auto_publish_lead_hours;

  return (
    <section
      ref={sectionRef}
      className="flex flex-col gap-4 border-t border-white/5 pt-6 mt-2"
      data-testid="workspace-settings"
    >
      <div className="flex flex-col gap-1">
        <h3 className="text-sm font-bold text-white">
          {t('environment.setting.environment_title')}
        </h3>
        <p className="text-xs text-slate-400">
          {hasStages
            ? t('environment.setting.environment_hint_stages')
            : t('environment.setting.environment_hint')}
        </p>
      </div>
      {listFailed && (
        <QueryErrorState
          message={t('environment.list_failed')}
          onRetry={onRetryList}
          minHeight={0}
        />
      )}
      {locked ? (
        <Notice tone="warning">
          {hasStages
            ? t('environment.setting.locked')
            : t('environment.setting.locked_competition')}
        </Notice>
      ) : (
        environmentLocked && (
          <Notice tone="warning">
            {hasStages
              ? t('environment.setting.environment_locked')
              : t('environment.setting.environment_locked_competition')}
          </Notice>
        )
      )}
      {differences.length > 0 && (
        <Notice tone="warning">
          <p className="font-semibold">{t('environment.setting.test_stage_differs')}</p>
          <ul className="mt-1 list-disc pl-4" data-testid="test-stage-differences">
            {differences.map((difference) => (
              <li key={difference.stage_title}>
                {t('environment.setting.test_stage_difference', {
                  stage: difference.stage_title,
                  items: difference.differs
                    .map((item) => t(`environment.setting.differs.${item}`))
                    .join(', '),
                })}
              </li>
            ))}
          </ul>
        </Notice>
      )}
      <EnvironmentFields
        value={draft}
        onChange={set}
        catalog={catalog}
        disabled={environmentDisabled}
        errors={errors}
      />
      {builds.length > 0 && (
        <div className="flex flex-col gap-3" data-testid="environment-builds">
          {builds.map((env) => (
            <EnvironmentBuild
              key={env.id}
              env={env}
              profiles={data?.profiles}
              title={env.stage_title || t('environment.view.competition')}
            />
          ))}
        </div>
      )}
      <div className="flex flex-col gap-1 border-t border-white/5 pt-4">
        <div className="flex flex-wrap items-center justify-between gap-x-3">
          <h3 className="text-sm font-bold text-white">{t('environment.setting.title')}</h3>
          <Button
            variant="link"
            className="!px-0 !py-1"
            onClick={() => openGuide('admin', GUIDE_SECTION)}
            aria-label={t('environment.setting.learn_more_label')}
            aria-haspopup="dialog"
          >
            {t('environment.setting.learn_more')}
          </Button>
        </div>
        <p className="text-xs text-slate-400">
          {hasStages
            ? t('environment.setting.hint_stages')
            : t('environment.setting.hint_competition')}
        </p>
      </div>
      <ToggleField
        id={`${fieldId}-enabled`}
        label={t('environment.setting.enabled')}
        checked={draft.enabled}
        onChange={(e) => set('enabled', e.target.checked)}
        disabled={disabled}
      />
      {errors.enabled && <Notice tone="error">{errors.enabled}</Notice>}
      {draft.enabled && (
        <>
          <div className="flex flex-col gap-1">
            <InputField
              label={t('environment.setting.workspace_gib')}
              type="number"
              value={String(draft.workspace_gib)}
              onChange={(e) => set('workspace_gib', e.target.value)}
              min={limits?.min}
              max={limits?.max}
              hint={
                limits && !locked && disk !== null
                  ? t('environment.setting.workspace_gib_hint', {
                      min: limits.min,
                      max: limits.max,
                      disk,
                    })
                  : ''
              }
              error={errors.workspace_gib}
              disabled={disabled}
              required
            />
            {!locked &&
              published.map((env) => (
                <p key={env.stage_id || 'competition'} className="text-[10px] text-slate-400">
                  {t('environment.setting.disk_line_locked', {
                    stage: env.stage_title || t('environment.view.competition'),
                    disk: env.disk_gib,
                  })}
                </p>
              ))}
          </div>
          <ToggleField
            id={`${fieldId}-auto`}
            label={t('environment.auto_publish')}
            checked={draft.auto_publish}
            onChange={(e) => set('auto_publish', e.target.checked)}
            disabled={disabled}
            hint={
              draft.auto_publish && leadHours != null
                ? t(
                    hasStages
                      ? 'environment.auto_publish_status'
                      : 'environment.auto_publish_status_competition',
                    { hours: leadHours },
                  )
                : ''
            }
          />
          <Disclosure
            label={t('environment.more_options')}
            open={moreOpen}
            onToggle={() => setMoreOpen(!moreOpen)}
          >
            <InputField
              label={t('environment.archive_until')}
              type="datetime-local"
              value={draft.archive_until}
              onChange={(e) => set('archive_until', e.target.value)}
              hint={t(
                hasStages
                  ? 'environment.setting.archive_until_hint'
                  : 'environment.setting.archive_until_hint_competition',
                { timezone },
              )}
              error={errors.archive_until}
              disabled={disabled}
            />
          </Disclosure>
        </>
      )}
    </section>
  );
}
