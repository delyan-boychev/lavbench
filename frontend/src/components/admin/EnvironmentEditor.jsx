import React, { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Cpu, Loader2, Plus, Search, X, Zap } from 'lucide-react';
import Button from '../ui/Button';
import InputField from '../ui/InputField';
import Notice from '../ui/Notice';
import SelectField from '../ui/SelectField';
import { useNotifications } from '../../context/NotificationsContext';
import { useApiError } from '../../hooks/useApiError';
import EnvironmentService from '../../services/EnvironmentService';
import { ACTIVE_STATES, normalizeName } from './environmentState';

const LOOKUP_DELAY_MS = 400;
const LATEST = '';
const ALIASES = {
  sklearn: 'scikit-learn',
  cv2: 'opencv-python',
  pil: 'pillow',
  yaml: 'pyyaml',
  bs4: 'beautifulsoup4',
  skimage: 'scikit-image',
};
const NAME_PATTERN = /^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$/;

/**
 * @typedef {{ name: string, version: string | null }} Package
 * @typedef {{ name: string, version?: string | null }} InstalledPackage
 * @typedef {{
 *   image_id: string, name: string, description: string, digest: string,
 *   packages: InstalledPackage[], default: boolean, accelerator?: string,
 * }} BaseImage
 * @typedef {{
 *   base_image_id: string, packages: Package[], apt_packages: string[], image_id: string,
 *   accelerator: string, build_state: string, digest: string | null,
 *   resolved_packages: InstalledPackage[], error_code: string | null,
 *   error_message: string | null, locked?: boolean,
 * }} Environment
 * @typedef {{ name: string, version: string | null, tasks: string[] }} Suggestion
 * @typedef {{
 *   name: string, summary: string, latest: string, versions: string[],
 *   requires_python: string | null,
 * }} PackageInfo
 */

/**
 * @param {string} text
 * @returns {string[]}
 */
function splitApt(text) {
  return text
    .split(/[\s,]+/)
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean);
}

/**
 * @param {Package[]} packages
 * @returns {string}
 */
function packagesKey(packages) {
  return packages
    .map((pkg) => `${pkg.name}==${pkg.version || ''}`)
    .sort()
    .join(',');
}

/**
 * @param {{ accelerator?: string }} props
 */
export function AcceleratorBadge({ accelerator }) {
  const { t } = useTranslation();
  const gpu = accelerator === 'gpu';
  const Icon = gpu ? Zap : Cpu;
  return (
    <span
      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-[10px] font-bold uppercase ${
        gpu
          ? 'border-purple-500/30 bg-purple-500/10 text-purple-300'
          : 'border-slate-500/30 bg-slate-800/60 text-slate-300'
      }`}
    >
      <Icon className="w-3 h-3" aria-hidden="true" />
      {gpu ? t('admin.environment.gpu') : t('admin.environment.cpu')}
    </span>
  );
}

/**
 * @param {{ environment: Environment | null | undefined }} props
 */
export function EnvironmentStatus({ environment }) {
  const { t } = useTranslation();
  if (!environment) return null;
  const state = environment.build_state;
  if (ACTIVE_STATES.includes(state)) {
    return (
      <div
        className="flex items-start gap-2 p-3 rounded-lg border border-indigo-500/30 bg-indigo-500/10 text-xs text-indigo-200"
        data-testid="environment-status"
        role="status"
      >
        <Loader2 className="w-4 h-4 animate-spin shrink-0" aria-hidden="true" />
        <div>
          <p className="font-semibold">{t(`admin.environment.state.${state}`)}</p>
          <p className="text-indigo-300/80">{t('admin.environment.state.wait')}</p>
        </div>
      </div>
    );
  }
  if (state === 'FAILED' || state === 'TIMED_OUT') {
    const code = environment.error_code || 'BUILD_FAILED';
    return (
      <div
        className="p-3 rounded-lg border border-rose-500/30 bg-rose-500/10 text-xs text-rose-200"
        data-testid="environment-status"
        role="alert"
      >
        <p className="font-semibold">
          {t(`admin.environment.error.${code}`, t('admin.environment.error.BUILD_FAILED'))}
        </p>
        {environment.error_message && (
          <p className="mt-1 whitespace-pre-wrap break-words text-rose-300/90">
            {environment.error_message}
          </p>
        )}
      </div>
    );
  }
  return (
    <div
      className="flex items-start gap-2 p-3 rounded-lg border border-emerald-500/30 bg-emerald-500/10 text-xs text-emerald-200"
      data-testid="environment-status"
      role="status"
    >
      <Check className="w-4 h-4 shrink-0" aria-hidden="true" />
      <p>{t('admin.environment.state.READY')}</p>
    </div>
  );
}

/**
 * @param {{ packages: InstalledPackage[], title: string, defaultOpen?: boolean }} props
 */
export function InstalledLibraries({ packages, title, defaultOpen = false }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(defaultOpen);
  if (packages.length === 0) {
    return <p className="text-xs text-slate-500">{t('environment.image_no_packages')}</p>;
  }
  return (
    <div data-testid="installed-libraries">
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        className="text-xs font-semibold text-slate-300 hover:text-white"
        aria-expanded={open}
      >
        {open ? '▾' : '▸'} {title} ({packages.length})
      </button>
      {open && (
        <ul className="mt-2 grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-xs font-mono">
          {packages.map((pkg) => (
            <li key={pkg.name} className="flex justify-between gap-2 min-w-0">
              <span className="truncate text-slate-200">{pkg.name}</span>
              <span className="shrink-0 text-slate-500">{pkg.version || ''}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/**
 * @param {{ bases: BaseImage[], value: string, onChange: (id: string) => void, disabled: boolean }} props
 */
function BasePicker({ bases, value, onChange, disabled }) {
  const { t } = useTranslation();
  return (
    <div
      className="grid grid-cols-1 sm:grid-cols-2 gap-2"
      role="radiogroup"
      aria-label={t('admin.environment.base')}
    >
      {bases.map((base) => {
        const selected = base.image_id === value;
        return (
          <button
            key={base.image_id}
            type="button"
            role="radio"
            aria-checked={selected}
            disabled={disabled}
            onClick={() => onChange(base.image_id)}
            className={`text-left p-3 rounded-lg border transition-colors disabled:opacity-60 ${
              selected
                ? 'border-indigo-500 bg-indigo-500/10'
                : 'border-white/10 bg-slate-900/60 hover:border-white/20'
            }`}
            data-testid={`environment-base-${base.image_id}`}
          >
            <span className="flex items-center justify-between gap-2">
              <span className="text-sm font-semibold text-white">{base.name}</span>
              <AcceleratorBadge accelerator={base.accelerator} />
            </span>
            {base.description && (
              <span className="block mt-1 text-xs text-slate-400">{base.description}</span>
            )}
            {base.packages.length > 0 && (
              <span className="block mt-1 text-[11px] text-slate-500 font-mono truncate">
                {base.packages.map((pkg) => pkg.name).join(', ')}
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
}

/**
 * @param {{
 *   onAdd: (pkg: Package) => void,
 *   included: Map<string, string | null | undefined>,
 *   disabled: boolean,
 * }} props
 */
function LibraryFinder({ onAdd, included, disabled }) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [result, setResult] = useState(
    /** @type {{ name: string, info?: PackageInfo, code?: string } | null} */ (null),
  );
  const [version, setVersion] = useState(LATEST);
  const name = normalizeName(query);
  const alias = ALIASES[name];
  const valid = NAME_PATTERN.test(query.trim());

  useEffect(() => {
    if (!valid || alias) return undefined;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      const res = await EnvironmentService.lookupPackage(name, { signal: controller.signal });
      if (controller.signal.aborted) return;
      setVersion(LATEST);
      setResult(res.ok ? { name, info: res.data } : { name, code: res.data?.code });
    }, LOOKUP_DELAY_MS);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [name, valid, alias]);

  const current = result && result.name === name && valid && !alias ? result : null;
  const info = current?.info;
  const base = info ? included.get(info.name) : undefined;

  const add = (/** @type {string} */ packageName, /** @type {string | null} */ pinned) => {
    onAdd({ name: packageName, version: pinned || null });
    setQuery('');
    setResult(null);
    setVersion(LATEST);
  };

  return (
    <div className="flex flex-col gap-2">
      <div className="relative">
        <Search
          className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-slate-500 pointer-events-none"
          aria-hidden="true"
        />
        <input
          type="text"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          disabled={disabled}
          placeholder={t('admin.environment.search_placeholder')}
          aria-label={t('admin.environment.search_label')}
          className="w-full pl-9 pr-3 py-2.5 rounded-lg bg-slate-900/80 border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-indigo-500"
          data-testid="environment-search"
        />
      </div>
      {alias && (
        <div className="flex items-center justify-between gap-2 p-2.5 rounded-lg border border-amber-500/30 bg-amber-500/10 text-xs text-amber-200">
          <span>
            {t('admin.environment.alias_hint', { name: query.trim(), suggestion: alias })}
          </span>
          <Button
            variant="secondary"
            className="py-1 px-2 text-[11px]"
            onClick={() => add(alias, null)}
          >
            {t('admin.environment.add_named', { name: alias })}
          </Button>
        </div>
      )}
      {valid && !alias && !current && (
        <p className="text-xs text-slate-500 flex items-center gap-1.5">
          <Loader2 className="w-3 h-3 animate-spin" aria-hidden="true" />
          {t('admin.environment.searching')}
        </p>
      )}
      {current?.code && (
        <p className="text-xs text-rose-300" role="alert">
          {current.code === 'ERR_PACKAGE_NOT_FOUND'
            ? t('admin.environment.not_found', { name: query.trim() })
            : t(`api.${current.code}`, t('api.ERR_PACKAGE_LOOKUP_UNAVAILABLE'))}
        </p>
      )}
      {current?.code === 'ERR_PACKAGE_LOOKUP_UNAVAILABLE' && (
        <Button
          variant="secondary"
          className="self-start py-1 px-2 text-[11px]"
          onClick={() => add(name, null)}
        >
          {t('admin.environment.add_anyway', { name })}
        </Button>
      )}
      {info && (
        <div
          className="p-3 rounded-lg border border-white/10 bg-slate-900/60 flex flex-col gap-2"
          data-testid="environment-search-result"
        >
          <div>
            <p className="text-sm font-semibold text-white font-mono">{info.name}</p>
            {info.summary && <p className="text-xs text-slate-400">{info.summary}</p>}
          </div>
          {base !== undefined && (
            <p className="text-xs text-emerald-300">
              {t('admin.environment.already_in_base', { version: base || '' })}
            </p>
          )}
          <div className="flex items-end gap-2">
            <div className="flex-1">
              <SelectField
                label={t('admin.environment.version')}
                value={version}
                onChange={setVersion}
                options={[
                  { value: LATEST, label: t('admin.environment.latest_compatible') },
                  ...[...info.versions].reverse().map((item) => ({ value: item, label: item })),
                ]}
              />
            </div>
            <Button onClick={() => add(info.name, version)} disabled={disabled}>
              <Plus size={14} />
              {t('admin.environment.add')}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

/**
 * @param {{
 *   challengeId: string | number,
 *   stageId?: string | number | null,
 *   environment: Environment | null | undefined,
 *   bases: BaseImage[],
 *   suggestions: Suggestion[],
 *   locked: boolean,
 *   initialBaseId?: string,
 *   template?: Environment | null,
 *   onSaved: () => void,
 *   onCancel?: () => void,
 * }} props
 */
export default function EnvironmentEditor({
  challengeId,
  stageId = null,
  environment,
  bases,
  suggestions,
  locked,
  initialBaseId = '',
  template = null,
  onSaved,
  onCancel = undefined,
}) {
  const { t } = useTranslation();
  const { showToast } = useNotifications();
  const { showApiError } = useApiError();
  const fallbackBase =
    initialBaseId || bases.find((base) => base.default)?.image_id || bases[0]?.image_id || '';
  const start = environment || template;
  const [pickedBase, setBaseId] = useState(start?.base_image_id || '');
  const baseId = pickedBase || fallbackBase;
  const [packages, setPackages] = useState(/** @type {Package[]} */ (start?.packages || []));
  const [aptText, setAptText] = useState((start?.apt_packages || []).join(' '));
  const [showAdvanced, setShowAdvanced] = useState(Boolean(start?.apt_packages?.length));
  const [saving, setSaving] = useState(false);

  const base = bases.find((item) => item.image_id === baseId);
  const included = useMemo(
    () => new Map((base?.packages || []).map((pkg) => [normalizeName(pkg.name), pkg.version])),
    [base],
  );
  const chosen = new Set(packages.map((pkg) => pkg.name));
  const missing = suggestions.filter((item) => !chosen.has(item.name) && !included.has(item.name));
  const building = ACTIVE_STATES.includes(environment?.build_state || '');
  const apt = splitApt(aptText);
  const dirty =
    !environment ||
    environment.base_image_id !== baseId ||
    packagesKey(environment.packages) !== packagesKey(packages) ||
    (environment.apt_packages || []).join(' ') !== apt.join(' ');
  const failed = environment?.build_state === 'FAILED' || environment?.build_state === 'TIMED_OUT';

  const addPackage = (/** @type {Package} */ pkg) => {
    const name = normalizeName(pkg.name);
    setPackages((items) => [
      ...items.filter((item) => item.name !== name),
      { name, version: pkg.version || null },
    ]);
  };

  const removePackage = (/** @type {string} */ name) => {
    setPackages((items) => items.filter((item) => item.name !== name));
  };

  const save = async () => {
    setSaving(true);
    const body = { base_image_id: baseId, packages, apt_packages: apt };
    const res = stageId
      ? await EnvironmentService.putStageBuild(challengeId, stageId, body)
      : await EnvironmentService.putCompetitionBuild(challengeId, body);
    setSaving(false);
    if (!res.ok) {
      const code = res.data?.code;
      if (code === 'ERR_PACKAGE_ALIAS' && res.data?.package && res.data?.suggestion) {
        showToast(
          t('admin.environment.alias_hint', {
            name: res.data.package,
            suggestion: res.data.suggestion,
          }),
          'rose',
        );
        return;
      }
      showApiError(res.data);
      return;
    }
    showToast(
      ACTIVE_STATES.includes(res.data?.build_state)
        ? t('admin.environment.preparing_toast')
        : t('admin.environment.saved_toast'),
    );
    onSaved();
  };

  return (
    <div className="flex flex-col gap-5" data-testid="environment-editor">
      {locked && <Notice tone="warning">{t('admin.environment.locked')}</Notice>}
      <EnvironmentStatus environment={environment} />
      {environment?.build_state === 'READY' && environment.resolved_packages.length > 0 && (
        <InstalledLibraries
          packages={environment.resolved_packages}
          title={t('admin.environment.installed')}
        />
      )}

      <section className="flex flex-col gap-2">
        <h4 className="text-xs font-bold text-slate-300">{t('admin.environment.step_base')}</h4>
        {bases.length > 0 ? (
          <>
            <BasePicker bases={bases} value={baseId} onChange={setBaseId} disabled={locked} />
            {base && (
              <InstalledLibraries
                key={base.image_id}
                packages={base.packages}
                title={t('admin.environment.included_in', { name: base.name })}
                defaultOpen
              />
            )}
          </>
        ) : (
          <p className="text-xs text-rose-400">{t('environment.images_unavailable')}</p>
        )}
      </section>

      <section className="flex flex-col gap-2">
        <h4 className="text-xs font-bold text-slate-300">
          {t('admin.environment.step_libraries')}
        </h4>
        <p className="text-xs text-slate-400">{t('admin.environment.libraries_hint')}</p>
        {packages.length > 0 ? (
          <ul className="flex flex-wrap gap-2" data-testid="environment-packages">
            {packages.map((pkg) => (
              <li
                key={pkg.name}
                className="inline-flex items-center gap-1.5 pl-2.5 pr-1 py-1 rounded-full border border-indigo-500/30 bg-indigo-500/10 text-xs text-indigo-100 font-mono"
              >
                {pkg.name}
                <span className="text-indigo-300/70">
                  {pkg.version ? `==${pkg.version}` : t('admin.environment.latest_short')}
                </span>
                {!locked && (
                  <button
                    type="button"
                    onClick={() => removePackage(pkg.name)}
                    className="p-0.5 rounded-full hover:bg-white/10"
                    aria-label={t('admin.environment.remove', { name: pkg.name })}
                  >
                    <X className="w-3 h-3" aria-hidden="true" />
                  </button>
                )}
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-xs text-slate-500 italic">{t('admin.environment.no_extra')}</p>
        )}
        {!locked && <LibraryFinder onAdd={addPackage} included={included} disabled={locked} />}
      </section>

      {missing.length > 0 && !locked && (
        <section
          className="flex flex-col gap-2 p-3 rounded-lg border border-white/10 bg-slate-900/40"
          data-testid="environment-suggestions"
        >
          <div className="flex items-center justify-between gap-2">
            <h4 className="text-xs font-bold text-slate-300">
              {t('admin.environment.suggestions')}
            </h4>
            <Button
              variant="secondary"
              className="py-1 px-2 text-[11px]"
              onClick={() => missing.forEach((item) => addPackage(item))}
            >
              {t('admin.environment.add_all')}
            </Button>
          </div>
          <p className="text-xs text-slate-400">{t('admin.environment.suggestions_hint')}</p>
          <ul className="flex flex-wrap gap-2">
            {missing.map((item) => (
              <li key={item.name}>
                <button
                  type="button"
                  onClick={() => addPackage(item)}
                  title={item.tasks.join(', ')}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full border border-white/10 hover:border-indigo-500/50 text-xs text-slate-200 font-mono"
                >
                  <Plus className="w-3 h-3" aria-hidden="true" />
                  {item.name}
                  {item.version && <span className="text-slate-500">=={item.version}</span>}
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}

      <section className="flex flex-col gap-2">
        <button
          type="button"
          onClick={() => setShowAdvanced((value) => !value)}
          className="self-start text-xs font-semibold text-slate-400 hover:text-white"
          aria-expanded={showAdvanced}
        >
          {showAdvanced ? '▾' : '▸'} {t('admin.environment.advanced')}
        </button>
        {showAdvanced && (
          <InputField
            label={t('admin.environment.apt_packages')}
            value={aptText}
            onChange={(e) => setAptText(e.target.value)}
            placeholder="libgomp1"
            hint={t('admin.environment.apt_hint')}
            disabled={locked}
          />
        )}
      </section>

      {!locked && (
        <div className="flex items-center gap-3">
          <Button
            onClick={save}
            isLoading={saving}
            disabled={!baseId || (!dirty && !failed) || (building && !dirty)}
          >
            {packages.length || apt.length
              ? t('admin.environment.prepare')
              : t('admin.environment.save_base')}
          </Button>
          {onCancel && (
            <Button variant="secondary" onClick={onCancel}>
              {t('common.cancel')}
            </Button>
          )}
          {(packages.length > 0 || apt.length > 0) && (
            <span className="text-xs text-slate-500">{t('admin.environment.prepare_hint')}</span>
          )}
        </div>
      )}
    </div>
  );
}
