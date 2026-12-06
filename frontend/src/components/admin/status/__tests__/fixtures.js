// Status payloads shaped like the admin and jury routes return them

export const ALERTS = [
  {
    key: 'TASK_PROBLEM:t-1:ERR_TASK_LABELS_MISSING',
    severity: 'error',
    code: 'TASK_PROBLEM',
    params: { task: 'Sentiment', challenge: 'Spring round', problem: 'ERR_TASK_LABELS_MISSING' },
    since: null,
    link: { section: 'competition-mgmt', challenge_id: 'c-1', task_id: 't-1' },
  },
  {
    key: 'SCHEDULER_STALE',
    severity: 'error',
    code: 'SCHEDULER_STALE',
    params: { minutes: 11 },
    since: '2026-12-03T09:49:00Z',
    link: { section: 'system-status', challenge_id: null, task_id: null },
  },
  {
    key: 'WORKER_VERSION_MISMATCH:cpu@w3',
    severity: 'warning',
    code: 'WORKER_VERSION_MISMATCH',
    params: { worker: 'cpu@w3', version: '1.4.0', server_version: '1.5.0+abc123' },
    since: '2026-12-03T08:10:00Z',
    link: { section: 'system-status', challenge_id: null, task_id: null },
  },
];

const SUBMISSIONS = {
  queued: 37,
  running: 8,
  oldest_queued_seconds: 840,
  completed_last_15m: 52,
  failed_last_15m: 3,
  failed_infra_last_15m: 1,
  slots: 8,
};

const WORKSPACES = [
  {
    challenge_id: 'c-1',
    challenge_title: 'Spring round',
    stage_id: 's-2',
    stage_title: 'Stage 2',
    phase: 'open',
    state: 'problem',
    fetched_at: '2026-12-03T09:59:40Z',
    alert: false,
  },
];

export const WORKERS = [
  {
    name: 'cpu@w1',
    type: 'cpu',
    queues: ['cpu_queue', 'host_maintenance'],
    online: true,
    last_seen: '2026-12-03T10:00:00Z',
    concurrency: 4,
    cpu_cores: 8,
    ram_gb: 15.6,
    gpu_type: null,
    vram_gb: null,
    cpu_sandbox: { memory_gib: 8, cpu_cores: 3 },
    gpu_sandbox: { memory_gib: 8, cpu_cores: 3 },
    priority_steps_match: true,
    version: '1.5.0+abc123',
    version_match: true,
    disk_free_bytes: 48 * 1024 ** 3,
    last_problem: null,
  },
  {
    name: 'cpu@w3',
    type: 'cpu',
    queues: ['cpu_queue'],
    online: true,
    last_seen: '2026-12-03T09:59:51Z',
    concurrency: 4,
    cpu_cores: 8,
    ram_gb: 15.6,
    gpu_type: null,
    vram_gb: null,
    cpu_sandbox: null,
    gpu_sandbox: null,
    priority_steps_match: true,
    version: '1.4.0',
    version_match: false,
    disk_free_bytes: 1.6 * 1024 ** 3,
    last_problem: { code: 'hf_cache', at: '2026-12-03T09:40:00Z' },
  },
];

const check = (status, observed = {}, at = '2026-12-03T10:00:00Z') => ({ status, observed, at });

export const CHECKS = {
  database: check('ok', { response_ms: 3 }),
  broker_redis: check('ok', { memory_percent: 41, aof: 'ok' }),
  cache_redis: check('ok', { memory_percent: 63, evicted_keys: 0 }),
  scheduler: check(
    'error',
    { tick_age_seconds: 660, internal_workers: 1, long_workers: 1 },
    '2026-12-03T09:49:00Z',
  ),
  backups: check('ok', {
    database_age_seconds: 360,
    full_age_seconds: 10800,
    free_bytes: 120 * 1024 ** 3,
    required_bytes: 1024 ** 3,
    last_failure_at: null,
  }),
  server_disk: check('ok', { uploads_free_bytes: 410 * 1024 ** 3 }),
  workers: check('warning', { online: 2, known: 2, slots: 8, running: 8 }),
  nanocolab: { status: 'unknown', observed: {}, at: null },
};

export const ADMIN_STATUS = {
  status: 'partial_outage',
  components: { api: 'operational', scoring: 'degraded_performance', workspaces: 'partial_outage' },
  reasons: { scoring: ['scheduler_stale'], workspaces: ['environment_problem'] },
  checks: CHECKS,
  alerts: ALERTS,
  queues: [
    { name: 'cpu_queue', consumers: 2, queued: 37 },
    { name: 'gpu_queue', consumers: 0, queued: null },
  ],
  workers: WORKERS,
  submissions: SUBMISSIONS,
  workspaces: WORKSPACES,
  gpu_worker_online: false,
  server_version: '1.5.0+abc123',
  updated_at: '2026-12-03T10:00:12Z',
};

export const JURY_STATUS = {
  status: ADMIN_STATUS.status,
  components: ADMIN_STATUS.components,
  reasons: ADMIN_STATUS.reasons,
  alerts: [ALERTS[0]],
  submissions: SUBMISSIONS,
  workspaces: WORKSPACES,
  gpu_worker_online: false,
  updated_at: ADMIN_STATUS.updated_at,
};
