import React from 'react';
import { useTranslation } from 'react-i18next';
import InputField from '../ui/InputField';
import SelectField from '../ui/SelectField';
import { catalogDefaults } from '../../utils/workspaceSetting';

const REQUIREMENTS_PLACEHOLDER = 'pandas==2.3.3\npyarrow==21.0.0\nscikit-learn==1.7.2';

/**
 * Catalog options plus a stored value it no longer lists, so the value never changes silently.
 * @param {{ value: string, label: string }[]} options
 * @param {string} stored
 * @param {boolean} loaded
 * @param {(key: string, options?: any) => string} t
 * @param {string} [missingKey] the label of a stored value the catalog does not list
 */
function withStored(options, stored, loaded, t, missingKey = 'environment.image_retired') {
  if (!stored || options.some((option) => option.value === stored)) return options;
  return [...options, { value: stored, label: loaded ? t(missingKey, { id: stored }) : stored }];
}

/**
 * A competition's or stage's environment and compute; empty choices show the catalog defaults.
 * @param {{
 *   value: import('../../utils/workspaceSetting').EnvironmentChoice,
 *   onChange: (key: string, value: string) => void,
 *   catalog: { data?: any },
 *   disabled?: boolean,
 *   errors?: Record<string, string>,
 * }} props
 */
export default function EnvironmentFields({
  value,
  onChange,
  catalog,
  disabled = false,
  errors = /** @type {Record<string, string>} */ ({}),
}) {
  const { t } = useTranslation();
  const data = catalog.data;
  const loaded = Boolean(data);
  const defaults = catalogDefaults(data);

  const pythonOptions = withStored(
    (data?.python_versions || []).map((version) => ({
      value: version.version,
      label: t('environment.setting.python_option', { python: version.python }),
    })),
    value.python_version,
    loaded,
    t,
  );
  const profileOptions = withStored(
    (data?.profiles || []).map((profile) => ({
      value: profile.id,
      label: t('environment.setting.profile_option', {
        name: profile.name,
        cpu: profile.cpu_cores,
        memory: profile.memory_gib,
      }),
    })),
    value.profile_id,
    loaded,
    t,
  );
  // The server lists only the GPU types a live evaluation worker has
  const gpuTypes = data?.gpu_types || [];
  const gpuUnavailable = loaded && Boolean(value.gpu_type) && !gpuTypes.includes(value.gpu_type);
  const gpuOptions = withStored(
    [
      { value: '', label: t('environment.setting.no_gpu') },
      ...gpuTypes.map((gpu) => ({ value: gpu, label: gpu })),
    ],
    value.gpu_type,
    loaded,
    t,
    'environment.setting.gpu_unavailable',
  );
  const placeholder = loaded ? '' : t('common.loading');

  return (
    <div className="flex flex-col gap-4" data-testid="environment-fields">
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div className="flex flex-col gap-1">
          <SelectField
            label={t('environment.setting.python_version')}
            value={value.python_version || defaults.python_version}
            onChange={(next) => onChange('python_version', next)}
            options={pythonOptions}
            placeholder={placeholder}
            hint={t('environment.setting.python_hint')}
            error={errors.python_version}
            disabled={disabled || !loaded}
          />
        </div>
        <SelectField
          label={t('environment.setting.profile')}
          value={value.profile_id || defaults.profile_id}
          onChange={(next) => onChange('profile_id', next)}
          options={profileOptions}
          placeholder={placeholder || t('environment.setting.profile_placeholder')}
          hint={t('environment.setting.profile_hint')}
          error={errors.profile_id || false}
          disabled={disabled || !loaded}
        />
      </div>
      {(gpuTypes.length > 0 || value.gpu_type) && (
        <div className="flex flex-col gap-1">
          <SelectField
            label={t('environment.setting.gpu')}
            value={value.gpu_type}
            onChange={(next) => onChange('gpu_type', next)}
            options={gpuOptions}
            hint={t('environment.setting.gpu_hint')}
            error={errors.gpu_type || false}
            disabled={disabled || !loaded}
          />
          {gpuUnavailable && (
            <p className="text-[11px] text-amber-300" data-testid="gpu-unavailable-hint">
              {t('environment.setting.gpu_no_worker')}
            </p>
          )}
        </div>
      )}
      <InputField
        multiline
        monospace
        rows={6}
        label={t('environment.setting.requirements')}
        value={value.requirements}
        onChange={(e) => onChange('requirements', e.target.value)}
        placeholder={REQUIREMENTS_PLACEHOLDER}
        hint={t('environment.setting.requirements_hint')}
        error={errors.requirements}
        disabled={disabled}
      />
    </div>
  );
}
