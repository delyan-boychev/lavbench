import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import Button from '../ui/Button';
import EnvironmentEditor, {
  AcceleratorBadge,
  EnvironmentStatus,
  InstalledLibraries,
} from './EnvironmentEditor';
import HfAssets from './HfAssets';
import { useEnvironments } from './environmentState';
import { useApiError } from '../../hooks/useApiError';
import EnvironmentService from '../../services/EnvironmentService';

/**
 * @param {import('./EnvironmentEditor').Environment} environment
 * @param {import('./EnvironmentEditor').BaseImage | undefined} base
 * @returns {import('./EnvironmentEditor').InstalledPackage[]}
 */
function installedPackages(environment, base) {
  if (environment.build_state === 'READY' && environment.resolved_packages.length > 0) {
    return environment.resolved_packages;
  }
  const extras = new Set(environment.packages.map((pkg) => pkg.name));
  return [
    ...(base?.packages || []).filter((pkg) => !extras.has(pkg.name)),
    ...environment.packages,
  ];
}

/**
 * @param {{
 *   challengeId: string | number,
 *   stage: { id: string | number },
 *   title?: string,
 *   picker?: React.ReactNode,
 *   fallbackBaseId?: string,
 * }} props
 */
export default function StageEnvironment({
  challengeId,
  stage,
  title = '',
  picker = null,
  fallbackBaseId = '',
}) {
  const { t } = useTranslation();
  const { showApiError } = useApiError();
  const { overview, refresh } = useEnvironments(challengeId);
  const [editing, setEditing] = useState(false);
  const [removing, setRemoving] = useState(false);
  const entry = overview?.stages.find((item) => String(item.stage_id) === String(stage.id));
  const own = entry?.build || null;
  const shared = overview?.competition || null;
  const effective = own || shared;
  const locked = Boolean(entry?.locked);
  const heading = title || t('environment.image');

  if (editing && overview) {
    return (
      <div className="p-4 rounded-lg border border-indigo-500/30 bg-slate-900/40">
        <h4 className="mb-3 text-xs font-bold text-white">
          {title
            ? t('admin.environment.stage_editor_named', { title })
            : t('admin.environment.stage_editor_title')}
        </h4>
        <EnvironmentEditor
          key={own?.image_id || 'new'}
          challengeId={challengeId}
          stageId={stage.id}
          environment={own}
          template={shared}
          initialBaseId={fallbackBaseId}
          bases={overview.bases}
          suggestions={overview.suggestions}
          locked={locked}
          onSaved={() => {
            refresh();
            setEditing(false);
          }}
          onCancel={() => setEditing(false)}
        />
      </div>
    );
  }

  if (!overview || !effective) {
    if (!picker) {
      return (
        <div
          className="flex items-center justify-between gap-3 p-3 rounded-lg border border-white/10 bg-slate-900/40"
          data-testid="stage-environment"
        >
          <div>
            <p className="text-xs font-bold text-white">{heading}</p>
            <p className="text-xs text-slate-500">{t('admin.environment.stage_none')}</p>
          </div>
          {overview && !locked && (
            <Button variant="secondary" onClick={() => setEditing(true)}>
              {t('admin.environment.setup_stage')}
            </Button>
          )}
        </div>
      );
    }
    return (
      <div className="flex flex-col gap-2">
        {picker}
        {overview && (
          <div className="flex items-center gap-3">
            <Button variant="secondary" onClick={() => setEditing(true)}>
              {t('admin.environment.add_libraries')}
            </Button>
            <span className="text-xs text-slate-500">
              {t('admin.environment.add_libraries_hint')}
            </span>
          </div>
        )}
      </div>
    );
  }

  const base = overview.bases.find((item) => item.image_id === effective.base_image_id);
  const revert = async () => {
    setRemoving(true);
    const res = await EnvironmentService.deleteStageBuild(challengeId, stage.id);
    setRemoving(false);
    if (!res.ok) {
      showApiError(res.data);
      return;
    }
    refresh();
  };

  return (
    <div
      className="flex flex-col gap-3 p-4 rounded-lg border border-white/10 bg-slate-900/40"
      data-testid="stage-environment"
    >
      <div className="flex items-center justify-between gap-2">
        <div>
          <p className="text-xs font-bold text-white">{heading}</p>
          <p className="text-xs text-slate-400">
            {own ? t('admin.environment.stage_own') : t('admin.environment.stage_default')}
            {locked ? ` · ${t('admin.environment.stage_locked')}` : ''}
          </p>
        </div>
        <AcceleratorBadge accelerator={effective.accelerator} />
      </div>
      <p className="text-sm text-slate-200">
        {base?.name || effective.base_image_id}
        {effective.packages.length > 0 && (
          <span className="text-slate-400 font-mono text-xs">
            {' + '}
            {effective.packages
              .map((pkg) => (pkg.version ? `${pkg.name}==${pkg.version}` : pkg.name))
              .join(', ')}
          </span>
        )}
      </p>
      <EnvironmentStatus environment={effective} />
      <InstalledLibraries
        packages={installedPackages(effective, base)}
        title={t('admin.environment.installed')}
      />
      {own && (
        <HfAssets
          challengeId={challengeId}
          stageId={stage.id}
          build={own}
          locked={locked}
          onChanged={refresh}
        />
      )}
      {!locked && (
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" onClick={() => setEditing(true)}>
            {own ? t('admin.environment.edit_stage') : t('admin.environment.customize_stage')}
          </Button>
          {own && shared && (
            <Button variant="link" onClick={revert} isLoading={removing}>
              {t('admin.environment.use_competition')}
            </Button>
          )}
        </div>
      )}
      {!title && (
        <p className="text-[11px] text-slate-500">{t('admin.environment.same_for_grading')}</p>
      )}
    </div>
  );
}
