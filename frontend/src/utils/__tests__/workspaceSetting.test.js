import { describe, it, expect } from 'vitest';
import {
  catalogDefaults,
  diskSummary,
  environmentSummary,
  stageEnvironmentDraft,
  stageEnvironmentPayload,
  withCatalogDefaults,
  workspaceDraft,
  workspacePayload,
} from '../workspaceSetting';

const CATALOG = {
  python_versions: [
    { version: '3.11', python: '3.11.13', name: 'Python 3.11', default: false },
    { version: '3.12', python: '3.12.16', name: 'Python 3.12', default: true },
  ],
  profiles: [
    { id: 'cpu-compact', name: 'CPU Compact', cpu_cores: 2, memory_gib: 8, default: false },
    { id: 'cpu-standard', name: 'CPU Standard', cpu_cores: 2, memory_gib: 12, default: true },
  ],
  gpu_types: ['nvidia-l4'],
  workspace_gib: { min: 10, max: 98, default: 10 },
};

// Interpolates like i18next, enough to read the summary
const t = (key, options = {}) =>
  `${key}(${Object.entries(options)
    .map(([name, value]) => `${name}=${value}`)
    .join(',')})`;

describe('workspace setting drafts', () => {
  it('starts empty without a setting and fills only the storage from the catalog', () => {
    const draft = workspaceDraft(null);
    expect(draft).toEqual({
      enabled: false,
      python_version: '',
      requirements: '',
      profile_id: '',
      gpu_type: '',
      workspace_gib: '',
      auto_publish: false,
      archive_until: '',
    });
    expect(withCatalogDefaults(draft, CATALOG)).toEqual({ ...draft, workspace_gib: 10 });
    // The server marks the defaults; the first entry is not one
    expect(catalogDefaults(CATALOG)).toEqual({
      python_version: '3.12',
      profile_id: 'cpu-standard',
    });
    expect(catalogDefaults(undefined)).toEqual({ python_version: '', profile_id: '' });
  });

  it('sends empty choices as the defaults, no GPU as null and leaves an empty storage out', () => {
    expect(workspacePayload(workspaceDraft(null))).toEqual({
      enabled: false,
      python_version: '',
      requirements: '',
      profile_id: '',
      gpu_type: null,
      auto_publish: false,
      archive_until: null,
    });
  });

  it('keeps stored choices and sends numbers and an empty archive date as null', () => {
    const draft = workspaceDraft({
      enabled: true,
      python_version: '3.11',
      requirements: 'pandas==2.3.3\npyarrow==21.0.0',
      profile_id: 'cpu-standard',
      gpu_type: 'nvidia-l4',
      workspace_gib: 20,
      auto_publish: true,
      archive_until: '2026-12-01T10:00:00+02:00',
    });
    expect(withCatalogDefaults(draft, CATALOG)).toEqual(draft);
    expect(draft.archive_until).toBe('2026-12-01T10:00');
    expect(workspacePayload({ ...draft, workspace_gib: '25', archive_until: '' })).toEqual({
      enabled: true,
      python_version: '3.11',
      requirements: 'pandas==2.3.3\npyarrow==21.0.0',
      profile_id: 'cpu-standard',
      gpu_type: 'nvidia-l4',
      workspace_gib: 25,
      auto_publish: true,
      archive_until: null,
    });
  });

  it('starts a stage from its row and sends only use_default while it follows', () => {
    const row = {
      follows_default: true,
      python_version: '3.12',
      requirements: 'pandas==2.3.3',
      profile_id: 'cpu-compact',
      gpu_type: null,
    };
    const draft = stageEnvironmentDraft(row);
    expect(draft).toEqual({
      use_default: true,
      python_version: '3.12',
      requirements: 'pandas==2.3.3',
      profile_id: 'cpu-compact',
      gpu_type: '',
    });
    expect(stageEnvironmentPayload(draft)).toEqual({ use_default: true });
    expect(stageEnvironmentPayload({ ...draft, use_default: false })).toEqual({
      use_default: false,
      python_version: '3.12',
      requirements: 'pandas==2.3.3',
      profile_id: 'cpu-compact',
      gpu_type: null,
    });
    expect(stageEnvironmentDraft(undefined).use_default).toBe(true);
  });

  it('names what an environment runs, its machine by size without the catalog', () => {
    const env = {
      python_version: '3.12',
      profile_id: 'cpu-compact',
      compute_kind: 'GPU',
      cpu_cores: 2,
      memory_gib: 8,
      gpu_type: 'nvidia-l4',
    };
    expect(environmentSummary(env, CATALOG.profiles, t)).toBe(
      'environment.summary.python(version=3.12) · ' +
        'environment.setting.profile_option(name=CPU Compact,cpu=2,memory=8) · ' +
        'environment.summary.gpu(gpu=nvidia-l4)',
    );
    expect(environmentSummary({ ...env, gpu_type: null }, undefined, t)).toBe(
      'environment.summary.python(version=3.12) · ' + 'environment.summary.machine(cpu=2,memory=8)',
    );
  });

  it('says the machine is not checked yet until nanoColab confirms it, never a default', () => {
    const unchecked = {
      python_version: '',
      profile_id: null,
      cpu_cores: null,
      memory_gib: null,
      gpu_type: null,
    };
    expect(environmentSummary(unchecked, CATALOG.profiles, t)).toBe(
      'environment.summary.machine_unchecked()',
    );
  });

  it('sums the disk of the stages that follow the setting, and none once all are published', () => {
    const open = { stage_id: 's1', data_gib: 2, published_at: null };
    const other = { stage_id: 's2', data_gib: 5, published_at: null };
    const done = { stage_id: 's3', data_gib: 1, published_at: '2026-01-01T00:00:00Z' };
    expect(diskSummary([], 10)).toEqual({ disk: '10', published: [] });
    expect(diskSummary([open, other, done], 10)).toEqual({ disk: '12-15', published: [done] });
    expect(diskSummary([done], 10)).toEqual({ disk: null, published: [done] });
  });
});
