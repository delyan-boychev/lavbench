import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Download, Loader2, Plus, Search, X } from 'lucide-react';
import Button from '../ui/Button';
import { useApiError } from '../../hooks/useApiError';
import EnvironmentService from '../../services/EnvironmentService';

/**
 * @typedef {'model' | 'dataset'} HfKind
 * @typedef {{
 *   kind: HfKind, repo_id: string, revision: string,
 *   size_bytes?: number | null, files?: number | null,
 * }} HfAsset
 * @typedef {{
 *   kind: HfKind, repo_id: string, revision: string, state: string,
 *   files_total?: number | null, files_done: number,
 *   bytes_total?: number | null, bytes_done: number, error?: string | null,
 * }} HfAssetStatus
 * @typedef {{
 *   hf_assets?: HfAsset[], hf_status?: HfAssetStatus[] | null,
 * }} HfBuild
 */

const LOOKUP_DELAY_MS = 500;
const REPO_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]*(?:\/[A-Za-z0-9][A-Za-z0-9._-]*)?$/;
const STATE_STYLES = {
  READY: 'text-emerald-300',
  DOWNLOADING: 'text-amber-300',
  PARTIAL: 'text-sky-300',
  FAILED: 'text-rose-300',
  NOT_DOWNLOADED: 'text-slate-400',
};

/**
 * @param {number | null | undefined} bytes
 * @returns {string}
 */
function formatSize(bytes) {
  if (bytes == null) return '';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
}

/**
 * @param {{ kind: HfKind, repo_id: string }} item
 * @returns {string}
 */
function keyOf(item) {
  return `${item.kind}:${item.repo_id.toLowerCase()}`;
}

/**
 * The pinned Hugging Face models and datasets of one build, served by nanoColab's mirror to
 * its workspaces and downloaded by workers for grading.
 * @param {{
 *   challengeId: string | number,
 *   stageId?: string | number | null,
 *   build: HfBuild,
 *   locked?: boolean,
 *   onChanged: () => void,
 * }} props
 */
export default function HfAssets({
  challengeId,
  stageId = null,
  build,
  locked = false,
  onChanged,
}) {
  const { t } = useTranslation();
  const { showApiError } = useApiError();
  const [kind, setKind] = useState(/** @type {HfKind} */ ('model'));
  const [query, setQuery] = useState('');
  const [result, setResult] = useState(
    /** @type {{ key: string, asset?: HfAsset, code?: string } | null} */ (null),
  );
  const [busy, setBusy] = useState(false);
  const assets = build.hf_assets || [];
  const status = new Map((build.hf_status || []).map((item) => [keyOf(item), item]));
  const included = new Set(assets.map(keyOf));
  const repoId = query.trim();
  const valid = REPO_PATTERN.test(repoId);
  const lookupKey = `${kind}:${repoId}`;

  useEffect(() => {
    if (!valid) return undefined;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      const res = await EnvironmentService.lookupHf(kind, repoId, { signal: controller.signal });
      if (controller.signal.aborted) return;
      setResult(
        res.ok
          ? { key: lookupKey, asset: res.data }
          : { key: lookupKey, code: res.data?.code || 'ERR_NANOCOLAB_UNAVAILABLE' },
      );
    }, LOOKUP_DELAY_MS);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [kind, repoId, valid, lookupKey]);

  const current = valid && result?.key === lookupKey ? result : null;

  const save = async (/** @type {HfAsset[]} */ next) => {
    setBusy(true);
    const res = await EnvironmentService.putHfAssets(challengeId, stageId, next);
    setBusy(false);
    if (!res.ok) {
      showApiError(res.data);
      return false;
    }
    onChanged();
    return true;
  };

  const add = async (/** @type {HfAsset} */ asset) => {
    if (included.has(keyOf(asset))) return;
    if (await save([...assets, asset])) {
      setQuery('');
      setResult(null);
    }
  };

  const download = async () => {
    setBusy(true);
    const res = await EnvironmentService.downloadHf(challengeId, stageId);
    setBusy(false);
    if (!res.ok) {
      showApiError(res.data);
      return;
    }
    onChanged();
  };

  const pending = assets.some((item) => {
    const state = status.get(keyOf(item))?.state;
    return state === 'NOT_DOWNLOADED' || state === 'PARTIAL' || state === 'FAILED';
  });

  return (
    <section className="flex flex-col gap-3" data-testid="hf-assets">
      <div>
        <h5 className="text-xs font-bold text-white">{t('admin.environment.hf_title')}</h5>
        <p className="text-xs text-slate-400">{t('admin.environment.hf_hint')}</p>
      </div>
      {assets.length > 0 && (
        <ul className="flex flex-col gap-1.5">
          {assets.map((item) => {
            const state = status.get(keyOf(item));
            return (
              <li
                key={keyOf(item)}
                className="flex items-center justify-between gap-2 p-2 rounded-lg bg-slate-900/60 border border-white/5"
              >
                <div className="min-w-0">
                  <p className="text-sm text-white font-mono truncate">{item.repo_id}</p>
                  <p className="text-[11px] text-slate-500">
                    {t(`admin.environment.hf_kind_${item.kind}`)}
                    {item.size_bytes != null ? ` · ${formatSize(item.size_bytes)}` : ''}
                    {` · ${item.revision.slice(0, 7)}`}
                    {state && (
                      <span className={STATE_STYLES[state.state] || 'text-slate-400'}>
                        {' · '}
                        {t(`admin.environment.hf_state_${state.state.toLowerCase()}`)}
                        {(state.state === 'DOWNLOADING' || state.state === 'PARTIAL') &&
                        state.files_done
                          ? ` ${state.files_done}/${state.files_total ?? item.files ?? '?'}`
                          : ''}
                      </span>
                    )}
                  </p>
                  {state?.error && <p className="text-[11px] text-rose-300">{state.error}</p>}
                </div>
                {!locked && (
                  <button
                    type="button"
                    onClick={() => save(assets.filter((other) => keyOf(other) !== keyOf(item)))}
                    disabled={busy}
                    className="p-1 text-slate-500 hover:text-rose-300"
                    aria-label={t('admin.environment.hf_remove', { name: item.repo_id })}
                  >
                    <X size={14} />
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {assets.length > 0 && pending && (
        <div className="flex items-center gap-3">
          <Button variant="secondary" onClick={download} isLoading={busy}>
            <Download size={14} />
            {t('admin.environment.hf_download')}
          </Button>
          <span className="text-xs text-slate-500">{t('admin.environment.hf_download_hint')}</span>
        </div>
      )}
      {!locked && (
        <>
          <div className="flex gap-2">
            <div className="flex rounded-lg border border-white/10 overflow-hidden text-xs">
              {
                /** @type {HfKind[]} */ (['model', 'dataset']).map((value) => (
                  <button
                    key={value}
                    type="button"
                    onClick={() => setKind(value)}
                    className={`px-3 ${kind === value ? 'bg-indigo-500/30 text-white' : 'text-slate-400'}`}
                    aria-pressed={kind === value}
                  >
                    {t(`admin.environment.hf_kind_${value}`)}
                  </button>
                ))
              }
            </div>
            <div className="relative flex-1">
              <Search
                className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-slate-500 pointer-events-none"
                aria-hidden="true"
              />
              <input
                type="text"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder={t('admin.environment.hf_placeholder')}
                aria-label={t('admin.environment.hf_search_label')}
                className="w-full pl-9 pr-3 py-2 rounded-lg bg-slate-900/80 border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-indigo-500"
                data-testid="hf-search"
              />
            </div>
          </div>
          {valid && !current && (
            <p className="text-xs text-slate-500 flex items-center gap-1.5">
              <Loader2 className="w-3 h-3 animate-spin" aria-hidden="true" />
              {t('admin.environment.searching')}
            </p>
          )}
          {current?.code && (
            <p className="text-xs text-rose-300" role="alert">
              {t(`api.${current.code}`)}
            </p>
          )}
          {current?.asset && (
            <div
              className="flex items-center justify-between gap-2 p-3 rounded-lg border border-white/10 bg-slate-900/60"
              data-testid="hf-search-result"
            >
              <div>
                <p className="text-sm font-semibold text-white font-mono">
                  {current.asset.repo_id}
                </p>
                <p className="text-xs text-slate-400">
                  {t('admin.environment.hf_preview', {
                    size: formatSize(current.asset.size_bytes) || '?',
                    files: current.asset.files ?? 0,
                    revision: current.asset.revision.slice(0, 7),
                  })}
                </p>
              </div>
              {included.has(keyOf(current.asset)) ? (
                <span className="text-xs text-emerald-300">{t('admin.environment.hf_added')}</span>
              ) : (
                <Button
                  onClick={() => add(/** @type {HfAsset} */ (current.asset))}
                  isLoading={busy}
                >
                  <Plus size={14} />
                  {t('admin.environment.add')}
                </Button>
              )}
            </div>
          )}
        </>
      )}
    </section>
  );
}
