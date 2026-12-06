import { toDateTimeLocal } from './formatDate';

/**
 * Empty values mean nanoColab's default; an empty `gpu_type` means no GPU.
 * @typedef {{
 *   python_version: string,
 *   requirements: string,
 *   profile_id: string,
 *   gpu_type: string,
 * }} EnvironmentChoice
 */

/**
 * @typedef {EnvironmentChoice & {
 *   enabled: boolean,
 *   workspace_gib: string | number,
 *   auto_publish: boolean,
 *   archive_until: string,
 * }} WorkspaceDraft
 */

/** @typedef {EnvironmentChoice & { use_default: boolean }} StageEnvironmentDraft */

/**
 * The environment and compute of a competition's setting or of an environment row.
 * @param {any} [source]
 * @returns {EnvironmentChoice}
 */
export function environmentChoice(source) {
  return {
    python_version: source?.python_version || '',
    requirements: source?.requirements || '',
    profile_id: source?.profile_id || '',
    gpu_type: source?.gpu_type || '',
  };
}

/**
 * The choice as the routes take it, where no GPU is null.
 * @param {EnvironmentChoice} choice
 */
function choicePayload(choice) {
  return {
    python_version: choice.python_version,
    requirements: choice.requirements,
    profile_id: choice.profile_id,
    gpu_type: choice.gpu_type || null,
  };
}

/**
 * The form's copy of a competition's setting; empty choices take the catalog defaults.
 * @param {any} [setting]
 * @returns {WorkspaceDraft}
 */
export function workspaceDraft(setting) {
  return {
    enabled: Boolean(setting?.enabled),
    ...environmentChoice(setting),
    workspace_gib: setting?.workspace_gib ?? '',
    auto_publish: Boolean(setting?.auto_publish),
    archive_until: toDateTimeLocal(setting?.archive_until),
  };
}

/**
 * The competition routes' `workspace` object; an empty storage stays out for the server default.
 * @param {WorkspaceDraft} draft
 */
export function workspacePayload(draft) {
  return {
    enabled: draft.enabled,
    ...choicePayload(draft),
    ...(draft.workspace_gib === '' ? {} : { workspace_gib: Number(draft.workspace_gib) }),
    auto_publish: draft.auto_publish,
    archive_until: draft.archive_until || null,
  };
}

/**
 * The stage form's copy of a stage's environment row.
 * @param {any} [row]
 * @returns {StageEnvironmentDraft}
 */
export function stageEnvironmentDraft(row) {
  return { use_default: row ? Boolean(row.follows_default) : true, ...environmentChoice(row) };
}

/**
 * The `environment` object the stage update route takes.
 * @param {StageEnvironmentDraft} draft
 */
export function stageEnvironmentPayload(draft) {
  return draft.use_default
    ? { use_default: true }
    : { use_default: false, ...choicePayload(draft) };
}

/**
 * The Python version and machine an empty choice gets: the ones the catalog marks default.
 * @param {any} catalog
 * @returns {{ python_version: string, profile_id: string }}
 */
export function catalogDefaults(catalog) {
  const python = (catalog?.python_versions || []).find((version) => version.default);
  const profile = (catalog?.profiles || []).find((item) => item.default);
  return { python_version: python?.version || '', profile_id: profile?.id || '' };
}

/**
 * Fill an empty storage with the catalog's default size, for the number field.
 * @param {WorkspaceDraft} draft
 * @param {any} catalog
 * @returns {WorkspaceDraft}
 */
export function withCatalogDefaults(draft, catalog) {
  return {
    ...draft,
    workspace_gib:
      draft.workspace_gib === '' ? (catalog?.workspace_gib?.default ?? '') : draft.workspace_gib,
  };
}

/**
 * The machine of an environment row; unknown (null) until nanoColab has confirmed it.
 * @param {any} env
 * @param {{ id: string, name: string }[] | undefined} profiles
 * @param {(key: string, options?: any) => string} t
 */
function machineSummary(env, profiles, t) {
  if (env.cpu_cores == null || env.memory_gib == null) {
    return t('environment.summary.machine_unchecked');
  }
  const profile = (profiles || []).find((item) => item.id === env.profile_id);
  const size = { cpu: env.cpu_cores, memory: env.memory_gib };
  return profile
    ? t('environment.setting.profile_option', { name: profile.name, ...size })
    : t('environment.summary.machine', size);
}

/**
 * What an environment row runs; without the catalog's profiles the machine has no name.
 * @param {any} env
 * @param {{ id: string, name: string }[] | undefined} profiles
 * @param {(key: string, options?: any) => string} t
 */
export function environmentSummary(env, profiles, t) {
  const parts = [
    env.python_version ? t('environment.summary.python', { version: env.python_version }) : '',
    machineSummary(env, profiles, t),
    env.gpu_type ? t('environment.summary.gpu', { gpu: env.gpu_type }) : '',
  ];
  return parts.filter(Boolean).join(' · ');
}

/**
 * Disk per student of the stages that still follow the setting ("13" or "12-15" GiB, null when
 * none does), and the published stages, which keep their own.
 * @param {any[]} environments
 * @param {number} workspaceGib
 * @returns {{ disk: string | null, published: any[] }}
 */
export function diskSummary(environments, workspaceGib) {
  const published = environments.filter((env) => env.published_at);
  const following = environments.length
    ? environments.filter((env) => !env.published_at)
    : [{ data_gib: 0 }];
  if (following.length === 0) return { disk: null, published };
  const disks = following.map((env) => workspaceGib + (env.data_gib || 0));
  const low = Math.min(...disks);
  const high = Math.max(...disks);
  return { disk: low === high ? String(low) : `${low}-${high}`, published };
}
