import React, { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import Badge, { OriginBadge } from '../ui/Badge';
import CodePreview from '../ui/CodePreview';
import EmptyState from '../ui/EmptyState';
import { Download } from 'lucide-react';
import ToggleField from '../ui/ToggleField';
import useSSE from '../../hooks/useSSE';
import { useTranslation } from 'react-i18next';
import { FileText } from 'lucide-react';
import { appendCappedLog } from '../../utils/logBuffer';
import { formatScore } from '../../utils/formatScore';
import Notice from '../ui/Notice';
import {
  isPlatformFailure,
  isRefused,
  platformFailureNoteKey,
  statusBadge,
  verdictCode,
  verdictTone,
} from '../../utils/submissionStatus';
import { formatBytes, formatDuration } from '../../utils/formatUnits';
import { formatLocalizedDate } from '../../utils/formatDate';
import { downloadName, saveBlob } from '../../utils/download';
import { reasonText } from '../../utils/apiReason';
import TaskService from '../../services/TaskService';
import { useApiError } from '../../hooks/useApiError';
import Button from '../ui/Button';
import QueuePosition from './QueuePosition';
import { isActiveSubmission } from '../../hooks/useSubmissionsQuery';

// Live log lines are batched so a chatty submission does not re-render once per line
const LOG_FLUSH_MS = 250;

function parseCells(codeCells) {
  let cells;
  try {
    cells = typeof codeCells === 'string' ? JSON.parse(codeCells) : codeCells || [];
  } catch {
    cells = [];
  }
  return (Array.isArray(cells) ? cells : []).map((cell) =>
    typeof cell === 'string' ? { type: 'code', source: cell } : cell,
  );
}

/** Download one stored file of a submission under the name the server gives it. */
function SubmissionFileButton({ submissionId, kind, label }) {
  const { showApiError } = useApiError();
  const [busy, setBusy] = useState(false);
  const handleClick = async () => {
    setBusy(true);
    try {
      const res = await TaskService.downloadSubmissionFile(submissionId, kind);
      if (!res.ok) {
        showApiError(await res.json().catch(() => null), 'submissions.download_failed');
        return;
      }
      saveBlob(await res.blob(), downloadName(res, `submission_${submissionId}.${kind}`));
    } catch {
      showApiError(null, 'submissions.download_failed');
    } finally {
      setBusy(false);
    }
  };
  return (
    <Button variant="secondary" onClick={handleClick} isLoading={busy}>
      <Download size={12} aria-hidden="true" />
      {label}
    </Button>
  );
}

/** One full-width row of a hash, wrapped so a long value never widens the card. */
function HashRow({ label, value }) {
  return (
    <div className="sm:col-span-2 min-w-0">
      <strong>{label}</strong>{' '}
      <span className="font-mono text-[11px] text-slate-400 break-all">{value}</span>
    </div>
  );
}

function SubmissionViewer({
  submission,
  currentUser,
  timeZone = undefined,
  onSelectFinal = undefined,
  selectingFinal = false,
  canChooseFinal = false,
  onSubmissionUpdate,
  onKill,
  killing = false,
}) {
  const { t, i18n } = useTranslation();
  // Parents key the viewer by submission id, so this state never leaks between submissions
  const [liveLogs, setLiveLogs] = useState('');
  const logRef = useRef(null);
  const pendingLogRef = useRef('');
  const flushTimerRef = useRef(null);
  const lastFlushRef = useRef(0);

  const cancelLogFlush = useCallback(() => {
    if (flushTimerRef.current !== null) {
      clearTimeout(flushTimerRef.current);
      flushTimerRef.current = null;
    }
  }, []);

  const flushLogs = useCallback(() => {
    cancelLogFlush();
    lastFlushRef.current = Date.now();
    const chunk = pendingLogRef.current;
    if (!chunk) return;
    pendingLogRef.current = '';
    setLiveLogs((prev) => appendCappedLog(prev, chunk));
  }, [cancelLogFlush]);

  // Leading flush shows the first line immediately; later lines wait for the trailing flush
  const queueLogLine = useCallback(
    (line) => {
      pendingLogRef.current += line + '\n';
      if (flushTimerRef.current !== null) return;
      const wait = LOG_FLUSH_MS - (Date.now() - lastFlushRef.current);
      if (wait <= 0) {
        flushLogs();
      } else {
        flushTimerRef.current = setTimeout(flushLogs, wait);
      }
    },
    [flushLogs],
  );

  useEffect(() => cancelLogFlush, [cancelLogFlush]);

  const submissionId = submission?.id;
  const isTerminal = submission?.status === 'completed' || submission?.status === 'failed';
  // Finished submissions show the stored log from the REST detail
  const displayLogs = isTerminal ? submission?.logs || liveLogs : liveLogs || submission?.logs;

  useEffect(() => {
    if (logRef.current) {
      logRef.current.scrollTo({
        top: logRef.current.scrollHeight,
        behavior: 'smooth',
      });
    }
  }, [liveLogs, submission?.logs]);

  // Only a running submission has a live log; a queued one opens the stream once the
  // parent's poll sees it start, and a finished one is never replayed over SSE
  const streamUrl =
    submission?.status === 'running' ? `/api/submissions/${submissionId}/logs/live` : '';
  useSSE(streamUrl, {
    // The server replays logs then sends the final status and closes the stream
    isTerminal: (data) => data.status === 'completed' || data.status === 'failed',
    onMessage: (data) => {
      if (data.info === 'connected') {
        // Every connection, including the browser's own reconnect, replays the whole log
        cancelLogFlush();
        pendingLogRef.current = '';
        setLiveLogs('');
      } else if (data.log) {
        queueLogLine(data.log);
      } else if (data.status) {
        flushLogs();
        if (data.status === 'completed' || data.status === 'failed') {
          onSubmissionUpdate?.(submissionId);
        }
      }
    },
  });

  const cells = useMemo(() => parseCells(submission?.code_cells), [submission?.code_cells]);

  if (!submission) {
    return (
      <EmptyState
        minHeight={300}
        message={t('submissions.select_to_view')}
        icon={<FileText size={32} className="text-slate-500" />}
      />
    );
  }

  const isCompetitor = currentUser?.role === 'competitor';
  const isAdminOrJury = currentUser?.role === 'admin' || currentUser?.role === 'jury';
  const locale = i18n.language || 'en';
  // A file submission scores a stored Parquet; nothing ran in the sandbox
  const isFileSubmission = submission.artifact_size != null;
  const executionMs = isFileSubmission ? null : submission.execution_time_ms;
  // Scoring time helps staff spot slow evaluators; it never reaches competitors
  const evaluationMs = isAdminOrJury ? submission.evaluation_time_ms : null;
  const showUserDemographics =
    isAdminOrJury && submission.user && (submission.user.name || submission.user.username);

  return (
    <div className="flex flex-col gap-4">
      <div className="surface p-5">
        <div className="flex flex-wrap justify-between gap-3 mb-3.5">
          <div>
            <div className="flex flex-wrap items-center gap-2.5 mb-1">
              <span data-reveal-heading className="font-mono text-xs text-slate-500">
                {t('submissions.submission_id', { id: submission.id })}
              </span>
              <Badge status={statusBadge(submission)} />
              {submission.detailed_status &&
                submission.detailed_status !== submission.status &&
                !isRefused(submission) && <Badge status={submission.detailed_status} />}
              {isAdminOrJury && <OriginBadge origin={submission.origin} />}
              {submission.is_baseline && <Badge status="baseline" />}
              {submission.is_final_selection && <Badge status="final_selection" />}
              {isActiveSubmission(submission) &&
                (currentUser?.role === 'admin' ||
                  currentUser?.role === 'jury' ||
                  (currentUser?.role === 'competitor' &&
                    submission.user?.id === currentUser?.id)) && (
                  <button
                    onClick={(e) => {
                      e.stopPropagation();
                      onKill && onKill(submission.id);
                    }}
                    disabled={killing}
                    className="text-xs font-semibold px-3 py-1 rounded-lg border border-rose-600 bg-rose-600/20 text-rose-300 hover:bg-rose-600/30 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                  >
                    {killing ? '...' : t('submissions.kill')}
                  </button>
                )}
            </div>

            {isPlatformFailure(submission) && (
              <Notice tone="warning" className="mb-2">
                {t(platformFailureNoteKey(submission))}
              </Notice>
            )}

            {isAdminOrJury && submission.user?.alias_id && (
              <span className="text-[11px] text-slate-400 font-mono">
                {t('submissions.alias', { alias: submission.user?.alias_id })}
              </span>
            )}
            {isCompetitor && <QueuePosition submission={submission} />}
          </div>
          <div className="flex gap-4 items-start">
            {submission.public_score != null && (
              <div className="text-right">
                <div className="text-[10px] text-slate-500 uppercase tracking-wider mb-0.5">
                  {t('submissions.public_score')}
                </div>
                <div className="font-mono text-base font-bold text-indigo-400">
                  {formatScore(submission.public_score)}
                </div>
              </div>
            )}
            {submission.private_score != null && (
              <div className="text-right">
                <div className="text-[10px] text-slate-500 uppercase tracking-wider mb-0.5">
                  {t('submissions.private_score')}
                </div>
                <div className="font-mono text-base font-bold text-emerald-400">
                  {formatScore(submission.private_score)}
                </div>
              </div>
            )}
          </div>
        </div>

        {/* The server marks which runs the switch may choose; with one scored run it is hidden */}
        {isCompetitor && canChooseFinal && submission.selectable && (
          <div className="mb-4 p-3 bg-slate-900/50 border border-slate-800 rounded-lg">
            <ToggleField
              id={`final-check-${submission.id}`}
              checked={submission.is_final_selection}
              disabled={selectingFinal || submission.is_final_selection}
              onChange={() => onSelectFinal && onSelectFinal(submission.id)}
              label={
                submission.is_final_selection
                  ? t('submissions.selected_final_help')
                  : t('submissions.select_final_label')
              }
            />
          </div>
        )}

        {submission.failure_code && !isPlatformFailure(submission) && (
          <Notice tone={verdictTone(submission)} className="mb-4">
            <span data-testid="failure-verdict">
              {t(`submissions.verdict.${verdictCode(submission)}`, {
                defaultValue: t('submissions.verdict.unknown'),
                submission_id: submission.refusal?.submission_id,
                status: t(`badge.${submission.refusal?.status}`),
                reason: reasonText(t, submission.refusal ?? {}),
              })}
            </span>
          </Notice>
        )}

        {showUserDemographics && (
          <div className="mb-4 p-3 bg-slate-900/50 border border-slate-800 rounded-lg">
            <div className="text-[10px] font-bold text-slate-500 uppercase tracking-wider mb-1.5">
              {t('submissions.demographics_title')}
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-2 text-xs text-slate-300">
              <div>
                <strong>{t('submissions.name')}</strong> {submission.user.name}{' '}
                {submission.user.surname}
              </div>
              <div>
                <strong>{t('submissions.username')}</strong> {submission.user.username}
              </div>
              {submission.user.grade && (
                <div>
                  <strong>{t('submissions.grade')}</strong> {submission.user.grade}
                </div>
              )}
              {submission.user.school && (
                <div>
                  <strong>{t('submissions.school')}</strong> {submission.user.school}
                </div>
              )}
              {submission.user.city && (
                <div>
                  <strong>{t('submissions.city')}</strong> {submission.user.city}
                </div>
              )}
            </div>
          </div>
        )}

        {isFileSubmission && (
          <div
            className="mb-4 p-3 bg-slate-900/50 border border-slate-800 rounded-lg"
            data-testid="submission-files"
          >
            <div className="text-[10px] font-bold text-slate-500 uppercase tracking-wider mb-1.5">
              {t('submissions.files_heading')}
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-2 text-xs text-slate-300">
              <div>
                <strong>{t('submissions.submitted_at')}</strong>{' '}
                {formatLocalizedDate(submission.created_at, timeZone ? { timeZone } : {})}
              </div>
              <div>
                <strong>{t('submissions.file_size')}</strong>{' '}
                {formatBytes(submission.artifact_size, locale)}
              </div>
              {submission.prepared_at && (
                <div className="sm:col-span-2" data-testid="prepared-at">
                  {t('challenge.notebook.prepared_at', {
                    time: formatLocalizedDate(submission.prepared_at, timeZone ? { timeZone } : {}),
                  })}
                </div>
              )}
              {isAdminOrJury && submission.artifact_sha256 && (
                <HashRow
                  label={t('submissions.parquet_sha256')}
                  value={submission.artifact_sha256}
                />
              )}
              {isAdminOrJury && submission.notebook_sha256 && (
                <HashRow
                  label={t('submissions.notebook_sha256')}
                  value={submission.notebook_sha256}
                />
              )}
            </div>
            {isAdminOrJury && (
              <div className="flex flex-wrap gap-2 mt-3">
                <SubmissionFileButton
                  submissionId={submission.id}
                  kind="parquet"
                  label={t('submissions.download_parquet')}
                />
                {submission.has_notebook && (
                  <SubmissionFileButton
                    submissionId={submission.id}
                    kind="notebook"
                    label={t('submissions.download_notebook')}
                  />
                )}
              </div>
            )}
          </div>
        )}

        {(executionMs != null || evaluationMs != null) && (
          <div
            className="mb-4 p-3 bg-slate-900/50 border border-slate-800 rounded-lg"
            data-testid="submission-timing"
          >
            <div className="text-[10px] font-bold text-slate-500 uppercase tracking-wider mb-1.5">
              {t('submissions.timing_heading')}
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-2 text-xs text-slate-300">
              {executionMs != null && (
                <div>
                  <strong>{t('submissions.execution_time')}</strong>{' '}
                  {formatDuration(executionMs / 1000, locale)}
                </div>
              )}
              {evaluationMs != null && (
                <div>
                  <strong>{t('submissions.evaluation_time')}</strong>{' '}
                  {formatDuration(evaluationMs / 1000, locale)}
                </div>
              )}
            </div>
          </div>
        )}

        {isAdminOrJury && (
          <div
            className="mb-4 p-3 bg-slate-900/50 border border-slate-800 rounded-lg"
            data-testid="submission-integrity"
          >
            <div className="text-[10px] font-bold text-slate-500 uppercase tracking-wider mb-1.5">
              {t('submissions.integrity_title')}
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-2 text-xs text-slate-300">
              <div>
                <strong>{t('submissions.celery_task_id')}</strong>{' '}
                <span className="font-mono text-[11px] text-slate-400">
                  {submission.celery_task_id || t('common.none')}
                </span>
              </div>
              {/* The evaluator a score came from, so scores of different versions can be told apart */}
              {submission.evaluator_sha256 && (
                <HashRow
                  label={t('submissions.evaluator_sha256')}
                  value={submission.evaluator_sha256}
                />
              )}
              {submission.evaluator_env_sha256 && (
                <HashRow
                  label={t('submissions.evaluator_env_sha256')}
                  value={submission.evaluator_env_sha256}
                />
              )}
            </div>
          </div>
        )}

        {displayLogs ? (
          <div>
            <div className="text-[10px] font-bold text-slate-500 uppercase tracking-wider mb-1.5">
              {submission.status === 'completed' || submission.status === 'failed'
                ? t('submissions.execution_log', 'Execution Log')
                : t('submissions.execution_log_live', 'Execution Log (Live)')}
            </div>
            <pre
              ref={logRef}
              className={`code-panel text-xs font-mono ${
                submission.status === 'completed'
                  ? 'text-slate-200'
                  : submission.status === 'failed' && !isRefused(submission)
                    ? 'text-rose-400'
                    : 'text-indigo-300'
              }`}
              style={{
                maxHeight: '400px',
                overflowY: 'auto',
                whiteSpace: 'pre-wrap',
                wordBreak: 'break-all',
              }}
            >
              {displayLogs}
            </pre>
          </div>
        ) : null}
      </div>

      {cells.length > 0 && (
        <div className="surface p-5">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <div className="text-[11px] font-bold text-slate-500 uppercase tracking-wider">
              {t('submissions.submitted_code', { count: cells.length })}
            </div>
            {submission.has_executed_notebook && (
              <SubmissionFileButton
                submissionId={submission.id}
                kind="executed"
                label={t('submissions.download_executed_notebook')}
              />
            )}
          </div>
          <CodePreview cells={cells} defaultCollapsed={true} maxHeight="200px" />
        </div>
      )}
    </div>
  );
}

export default React.memo(SubmissionViewer);
