import React from 'react';
import { useTranslation } from 'react-i18next';
import {
  Check,
  X,
  Loader2,
  Clock,
  Settings,
  Activity,
  Snowflake,
  Archive,
  CalendarClock,
  Lock,
  Eye,
  CircleCheck,
  TriangleAlert,
  CircleAlert,
  CircleX,
  Wrench,
  Wifi,
  WifiOff,
  ServerCrash,
  Power,
  Upload,
  Hourglass,
  CircleHelp,
  Laptop,
  Star,
  Ban,
  Inbox,
  CheckCheck,
} from 'lucide-react';

const ICON = {
  completed: Check,
  failed: X,
  failed_infra: ServerCrash,
  running: Loader2,
  received: Inbox,
  queued: Clock,
  building_env: Settings,
  running_inference: Loader2,
  evaluating: Settings,
  archived: Archive,
  operational: CircleCheck,
  degraded_performance: TriangleAlert,
  partial_outage: CircleAlert,
  major_outage: CircleX,
  under_maintenance: Wrench,
  online: Wifi,
  stale: WifiOff,
  worker_outdated: TriangleAlert,
  env_off: Power,
  env_uploading: Upload,
  env_preparing: Hourglass,
  env_ready: CircleCheck,
  env_problem: CircleAlert,
  env_unknown: CircleHelp,
  env_not_open: CalendarClock,
  env_closed: Lock,
  build_none: Clock,
  build_waiting: Hourglass,
  build_queued: Clock,
  build_building: Loader2,
  build_testing: Loader2,
  build_ready: CircleCheck,
  build_failed: CircleX,
  build_unknown: CircleHelp,
  origin_upload: Upload,
  origin_workspace: Laptop,
  origin_emergency_upload: Upload,
  upload_waiting: Clock,
  upload_uploading: Upload,
  upload_checking: Loader2,
  upload_removing: Loader2,
  upload_done: Check,
  upload_failed: X,
  upload_cancelled: CircleX,
  check_ok: CircleCheck,
  check_warning: TriangleAlert,
  check_error: CircleX,
  check_unknown: CircleHelp,
  window_not_started: CalendarClock,
  window_open: Activity,
  window_grace: Hourglass,
  window_frozen: Snowflake,
  results_pending: Clock,
  results_final: Lock,
  results_published: Eye,
  killed: CircleX,
  refused: Ban,
  already_submitted: CheckCheck,
  final_selection: Star,
};

const SPINNING = new Set([
  'running',
  'running_inference',
  'upload_checking',
  'upload_removing',
  'build_building',
  'build_testing',
]);

const CONFIG = {
  completed: {
    style: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400',
    key: 'badge.completed',
  },
  failed: { style: 'border-rose-500/30 bg-rose-500/10 text-rose-400', key: 'badge.failed' },
  failed_infra: {
    style: 'border-orange-500/30 bg-orange-500/10 text-orange-400',
    key: 'badge.failed_infra',
  },
  running: { style: 'border-blue-500/30 bg-blue-500/10 text-blue-400', key: 'badge.running' },
  received: { style: 'border-sky-500/30 bg-sky-500/10 text-sky-400', key: 'badge.received' },
  queued: { style: 'border-amber-500/30 bg-amber-500/10 text-amber-400', key: 'badge.queued' },
  building_env: {
    style: 'border-purple-500/30 bg-purple-500/10 text-purple-400',
    key: 'badge.building_env',
  },
  running_inference: {
    style: 'border-cyan-500/30 bg-cyan-500/10 text-cyan-400',
    key: 'badge.running_inference',
  },
  evaluating: {
    style: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-400',
    key: 'badge.evaluating',
  },
  archived: { style: 'border-slate-500/40 bg-slate-800/60 text-slate-400', key: 'badge.archived' },
  // Statuspage component statuses, from best to worst, plus maintenance
  operational: {
    style: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400',
    key: 'badge.operational',
  },
  degraded_performance: {
    style: 'border-amber-500/30 bg-amber-500/10 text-amber-400',
    key: 'badge.degraded_performance',
  },
  partial_outage: {
    style: 'border-orange-500/30 bg-orange-500/10 text-orange-400',
    key: 'badge.partial_outage',
  },
  major_outage: {
    style: 'border-rose-500/30 bg-rose-500/10 text-rose-400',
    key: 'badge.major_outage',
  },
  under_maintenance: {
    style: 'border-sky-500/30 bg-sky-500/10 text-sky-400',
    key: 'badge.under_maintenance',
  },
  online: {
    style: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400',
    key: 'badge.online',
  },
  stale: { style: 'border-amber-500/30 bg-amber-500/10 text-amber-400', key: 'badge.stale' },
  worker_outdated: {
    style: 'border-rose-500/30 bg-rose-500/10 text-rose-400',
    key: 'badge.worker_outdated',
  },
  env_off: { style: 'border-slate-500/40 bg-slate-800/60 text-slate-400', key: 'badge.env_off' },
  env_uploading: {
    style: 'border-blue-500/30 bg-blue-500/10 text-blue-400',
    key: 'badge.env_uploading',
  },
  env_preparing: {
    style: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-400',
    key: 'badge.env_preparing',
  },
  env_ready: {
    style: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400',
    key: 'badge.env_ready',
  },
  env_problem: {
    style: 'border-rose-500/30 bg-rose-500/10 text-rose-400',
    key: 'badge.env_problem',
  },
  env_unknown: {
    style: 'border-amber-500/30 bg-amber-500/10 text-amber-400',
    key: 'badge.env_unknown',
  },
  env_not_open: {
    style: 'border-purple-500/30 bg-purple-500/10 text-purple-400',
    key: 'badge.env_not_open',
  },
  env_closed: {
    style: 'border-slate-500/40 bg-slate-800/60 text-slate-400',
    key: 'badge.env_closed',
  },
  // The build of an environment image, from LavBench's request to nanoColab's result
  build_none: {
    style: 'border-slate-500/40 bg-slate-800/60 text-slate-400',
    key: 'badge.build_none',
  },
  build_waiting: {
    style: 'border-slate-500/40 bg-slate-800/60 text-slate-400',
    key: 'badge.build_waiting',
  },
  build_queued: {
    style: 'border-amber-500/30 bg-amber-500/10 text-amber-400',
    key: 'badge.build_queued',
  },
  build_building: {
    style: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-400',
    key: 'badge.build_building',
  },
  build_testing: {
    style: 'border-cyan-500/30 bg-cyan-500/10 text-cyan-400',
    key: 'badge.build_testing',
  },
  build_ready: {
    style: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400',
    key: 'badge.build_ready',
  },
  build_failed: {
    style: 'border-rose-500/30 bg-rose-500/10 text-rose-400',
    key: 'badge.build_failed',
  },
  // A state this version does not know, never shown as "not built"
  build_unknown: {
    style: 'border-amber-500/30 bg-amber-500/10 text-amber-400',
    key: 'badge.build_unknown',
  },
  // How a submission arrived; the emergency path stands out for the jury
  origin_upload: {
    style: 'border-slate-500/40 bg-slate-800/60 text-slate-400',
    key: 'badge.origin_upload',
  },
  origin_workspace: {
    style: 'border-sky-500/30 bg-sky-500/10 text-sky-400',
    key: 'badge.origin_workspace',
  },
  origin_emergency_upload: {
    style: 'border-orange-500/30 bg-orange-500/10 text-orange-400',
    key: 'badge.origin_emergency_upload',
  },
  // The states of a row in the upload list
  upload_waiting: {
    style: 'border-slate-500/40 bg-slate-800/60 text-slate-400',
    key: 'badge.upload_waiting',
  },
  upload_uploading: {
    style: 'border-blue-500/30 bg-blue-500/10 text-blue-400',
    key: 'badge.upload_uploading',
  },
  upload_checking: {
    style: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-400',
    key: 'badge.upload_checking',
  },
  upload_removing: {
    style: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-400',
    key: 'badge.upload_removing',
  },
  upload_done: {
    style: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400',
    key: 'badge.upload_done',
  },
  upload_failed: {
    style: 'border-rose-500/30 bg-rose-500/10 text-rose-400',
    key: 'badge.upload_failed',
  },
  upload_cancelled: {
    style: 'border-amber-500/30 bg-amber-500/10 text-amber-400',
    key: 'badge.upload_cancelled',
  },
  // The result of a check: a system status check or a file a task requires
  check_ok: {
    style: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400',
    key: 'badge.check_ok',
  },
  check_warning: {
    style: 'border-amber-500/30 bg-amber-500/10 text-amber-400',
    key: 'badge.check_warning',
  },
  check_error: {
    style: 'border-rose-500/30 bg-rose-500/10 text-rose-400',
    key: 'badge.check_error',
  },
  check_unknown: {
    style: 'border-slate-500/40 bg-slate-800/60 text-slate-400',
    key: 'badge.check_unknown',
  },
  // A submission window and its results, from the server's window state
  window_not_started: {
    style: 'border-purple-500/30 bg-purple-500/10 text-purple-400',
    key: 'badge.window_not_started',
  },
  window_open: {
    style: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400',
    key: 'badge.window_open',
  },
  window_grace: {
    style: 'border-orange-500/30 bg-orange-500/10 text-orange-400',
    key: 'badge.window_grace',
  },
  window_frozen: {
    style: 'border-cyan-500/30 bg-cyan-500/10 text-cyan-400',
    key: 'badge.window_frozen',
  },
  results_pending: {
    style: 'border-amber-500/30 bg-amber-500/10 text-amber-400',
    key: 'badge.results_pending',
  },
  results_final: {
    style: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-400',
    key: 'badge.results_final',
  },
  results_published: {
    style: 'border-sky-500/30 bg-sky-500/10 text-sky-400',
    key: 'badge.results_published',
  },
  killed: { style: 'border-rose-500/30 bg-rose-500/10 text-rose-400', key: 'badge.killed' },
  refused: {
    style: 'border-orange-500/30 bg-orange-500/10 text-orange-400',
    key: 'badge.refused',
  },
  already_submitted: {
    style: 'border-blue-500/30 bg-blue-500/10 text-blue-400',
    key: 'badge.already_submitted',
  },
  admin: { style: 'border-rose-500/30 bg-rose-500/10 text-rose-400', key: 'badge.admin' },
  jury: { style: 'border-amber-500/30 bg-amber-500/10 text-amber-400', key: 'badge.jury' },
  competitor: { style: 'border-blue-500/30 bg-blue-500/10 text-blue-400', key: 'badge.competitor' },
  anonymous: {
    style: 'border-slate-500/40 bg-slate-800/60 text-slate-400',
    key: 'badge.anonymous',
  },
  you: { style: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-400', key: 'badge.you' },
  baseline: {
    style: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-400',
    key: 'badge.baseline',
  },
  final_selection: {
    style: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-400',
    key: 'badge.final_selection',
  },
  // Audit log actions; the others show in the neutral fallback
  action_create: {
    style: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400',
    key: 'admin.actions.create',
  },
  action_update: {
    style: 'border-amber-500/30 bg-amber-500/10 text-amber-400',
    key: 'admin.actions.update',
  },
  action_delete: {
    style: 'border-rose-500/30 bg-rose-500/10 text-rose-400',
    key: 'admin.actions.delete',
  },
  action_finalize: {
    style: 'border-indigo-500/30 bg-indigo-500/10 text-indigo-400',
    key: 'admin.actions.finalize',
  },
};

/**
 * How a submission arrived, for staff; a baseline has its own badge and a row without an
 * origin none.
 * @param {{ origin?: string | null }} props
 */
export function OriginBadge({ origin }) {
  const status = `origin_${origin}`;
  return CONFIG[status] ? <Badge status={status} /> : null;
}

/**
 * @param {{ status: string, label?: string, title?: string }} props `label` replaces the default text, e.g. with a percentage
 */
export default function Badge({ status, label = '', title }) {
  const { t } = useTranslation();
  const cfg = CONFIG[status] || {
    style: 'border-slate-500/30 bg-slate-800 text-slate-400',
    key: null,
  };
  const StatusIcon = ICON[status];
  return (
    <span
      title={title}
      className={`text-[10px] font-bold px-2 py-0.5 rounded-full border inline-flex items-center gap-1 leading-none whitespace-nowrap ${cfg.style}`}
    >
      {StatusIcon && (
        <StatusIcon className={`w-3 h-3 ${SPINNING.has(status) ? 'animate-spin' : ''}`} />
      )}
      {label || (cfg.key ? t(cfg.key) : status?.toUpperCase())}
    </span>
  );
}
