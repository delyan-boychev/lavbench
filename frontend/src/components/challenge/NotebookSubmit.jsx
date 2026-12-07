import React, { useState, useCallback } from 'react';
import { useMutation } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Book, Laptop, Upload } from 'lucide-react';
import { useAuth } from '../../AuthContext';
import { useApp } from '../../context/AppContext';
import ChallengeService from '../../services/ChallengeService';
import TaskService from '../../services/TaskService';
import Button from '../ui/Button';
import CodePreview from '../ui/CodePreview';
import FileDropZone from '../ui/FileDropZone';
import Notice from '../ui/Notice';
import FileSubmit from './FileSubmit';
import RunsLeft from './RunsLeft';
import { useApiErrorText } from '../../hooks/useApiError';
import { useRetryAfter } from '../../hooks/useRetryAfter';
import { useSubmitted } from '../../hooks/useSubmitted';
import { useMyStatusQuery, taskStatus } from '../../hooks/useMyStatusQuery';
import { requireOk } from '../../services/apiResult';
import { formatDateTime } from '../../utils/formatDate';
import { notebookModeOn } from '../../utils/notebookMode';
import { submitPaths } from '../../utils/submitPaths';

// Large notebooks start collapsed so uploading does not syntax-highlight every cell at once
const COLLAPSE_THRESHOLD = 20;
const OPEN_STATES = new Set(['open', 'grace']);

const codeCellIds = (cells) => cells.filter((c) => c.type === 'code').map((c) => c.id);

/** Why a competitor cannot submit now, from the server's window. */
function ClosedPanel({ window, timeZone }) {
  const { t } = useTranslation();
  const state = window?.state === 'closed' ? `closed_${window.results}` : window?.state;
  return (
    <div className="surface" style={{ padding: '22px 26px' }} data-testid="submit-closed">
      <h3
        style={{ fontSize: '0.875rem', fontWeight: 600, color: 'var(--danger)', marginBottom: 6 }}
      >
        {t('challenge.submit_closed.title')}
      </h3>
      <p style={{ fontSize: '0.8125rem', color: 'var(--text-secondary)' }}>
        {t(`challenge.submit_closed.${state || 'closed_pending'}`, {
          time: formatDateTime(window?.opens_at, timeZone),
        })}
      </p>
    </div>
  );
}

/**
 * The competitor's submit card for a notebook task. In a workspace competition one button
 * reads the solution.ipynb that Run and submit prepared, shown read-only and sent whole;
 * otherwise, or while the organisers allow an emergency upload, the student uploads the
 * notebook and picks its code cells. The server's `submit_paths` decides which ways are offered.
 */
export default function NotebookSubmit({ task, challenge }) {
  const { currentUser } = useAuth();
  const { showToast } = useApp();
  const { t } = useTranslation();
  const formatApiError = useApiErrorText({ timeZone: challenge?.timezone });
  const { secondsLeft, waiting, wait } = useRetryAfter();
  const isCompetitor = currentUser?.role === 'competitor';
  const onSubmitted = useSubmitted(challenge?.id, task?.id);
  const { data: myStatus } = useMyStatusQuery(challenge?.id, { enabled: isCompetitor });

  // The loaded notebook: its cells, where it came from and, for the workspace, its hash
  const [notebook, setNotebook] = useState(null);
  const [selectedIds, setSelectedIds] = useState(() => new Set());
  const [error, setError] = useState(null);
  const toggleCell = useCallback((id) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const showError = (err, fallbackKey) => {
    setError({ text: formatApiError(err, fallbackKey), code: err?.code ?? null });
    wait(err);
  };
  const showNotebook = (data, source) => {
    const cells = data.cells || [];
    setNotebook({
      cells,
      source,
      filename: data.filename,
      sha256: data.notebook_sha256,
      preparedAt: data.prepared_at,
    });
    setSelectedIds(new Set(codeCellIds(cells)));
    setError(null);
  };

  const parseMutation = useMutation({
    mutationFn: async (/** @type {File} */ file) =>
      requireOk(await ChallengeService.parseNotebook(challenge.id, file)),
    onSuccess: (res) => showNotebook(res.data, 'upload'),
    onError: (err) => showError(err, 'challenge.failed_parse'),
  });
  const workspaceMutation = useMutation({
    mutationFn: async () => requireOk(await TaskService.loadWorkspaceNotebook(task.id)),
    onSuccess: (res) => showNotebook(res.data, 'workspace'),
    onError: (err) => showError(err, 'challenge.load_workspace_failed'),
  });
  const submitMutation = useMutation({
    mutationFn: async () => {
      if (notebook.source === 'workspace') {
        return requireOk(
          await TaskService.submitWorkspace(task.id, { notebook_sha256: notebook.sha256 }),
        );
      }
      const selected = notebook.cells.filter((c) => selectedIds.has(c.id));
      return requireOk(await TaskService.submit(task.id, selected));
    },
    onSuccess: (res) => {
      showToast(t('challenge.submission_queued'));
      onSubmitted(res.data?.submission_id);
    },
    onError: (err) => showError(err, 'challenge.submission_failed'),
  });

  // Admin/Jury: show info panel only
  if (!isCompetitor) {
    return (
      <div className="surface" style={{ padding: '22px 26px' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 8 }}>
          <span
            style={{
              width: 8,
              height: 8,
              borderRadius: '50%',
              background: 'var(--warning)',
              display: 'inline-block',
            }}
          />
          <h3 style={{ fontSize: '0.875rem', fontWeight: 600, color: 'var(--warning)' }}>
            {t('challenge.judge_session_active')}
          </h3>
        </div>
        <p style={{ fontSize: '0.8125rem', color: 'var(--text-secondary)' }}>
          {t('challenge.judge_session_desc')}
        </p>
      </div>
    );
  }

  const taskWindow = task?.window ?? challenge?.window;
  if (!OPEN_STATES.has(taskWindow?.state)) {
    return <ClosedPanel window={taskWindow} timeZone={challenge?.timezone} />;
  }

  const taskRow = taskStatus(myStatus, task?.id);
  const fileTask = task?.evaluation_mode === 'file';
  if (!fileTask && !notebookModeOn(challenge)) {
    return (
      <div className="surface" style={{ padding: '22px 26px' }} data-testid="notebook-submit">
        <Notice tone="warning">{t('challenge.notebook.runs_unavailable')}</Notice>
      </div>
    );
  }
  // The server refuses every submission until the task is ready, so nothing is picked first
  if (taskRow?.ready === false) {
    return (
      <div className="surface" style={{ padding: '22px 26px' }} data-testid="task-not-ready">
        <Notice tone="warning">{t('challenge.task_not_ready')}</Notice>
      </div>
    );
  }
  if (fileTask) {
    return <FileSubmit task={task} challenge={challenge} taskRow={taskRow} />;
  }

  const paths = submitPaths(task, taskRow);
  const fromWorkspace = paths.includes('workspace');
  const canUpload = paths.includes('upload');
  // The same words as "How this stage works", never an empty card
  if (!fromWorkspace && !canUpload) {
    return (
      <div className="surface" style={{ padding: '22px 26px' }} data-testid="no-submit-path">
        <Notice tone="warning">{t('challenge.howto.where_none')}</Notice>
      </div>
    );
  }
  const busy = parseMutation.isPending || workspaceMutation.isPending || submitMutation.isPending;
  // The Notice in RunsLeft says why; nothing picked now could be sent
  const blocked = taskRow?.can_submit === false;
  const codeCount = notebook ? codeCellIds(notebook.cells).length : 0;
  // A notebook prepared by Run and submit is sent whole, so it has no cell picker
  const prepared = notebook?.source === 'workspace';

  const handleUpload = ([file]) => {
    if (!file) return;
    if (!file.name.endsWith('.ipynb')) {
      setError({ text: t('challenge.only_ipynb_supported'), code: null });
      return;
    }
    setNotebook(null);
    parseMutation.mutate(file);
  };

  return (
    <div
      className="surface"
      style={{ padding: '22px 26px', display: 'flex', flexDirection: 'column', gap: 18 }}
      data-testid="notebook-submit"
    >
      <div className="flex flex-col gap-2">
        <h3 style={{ fontSize: '0.9375rem', fontWeight: 700, color: 'var(--text-primary)' }}>
          {t('challenge.submit_solution')}
        </h3>
        <RunsLeft row={taskRow} timeZone={challenge?.timezone} />
      </div>

      {fromWorkspace && (
        <div className="flex flex-wrap items-center gap-3">
          <Button
            variant={notebook?.source === 'workspace' ? 'secondary' : 'primary'}
            onClick={() => workspaceMutation.mutate()}
            isLoading={workspaceMutation.isPending}
            disabled={busy || waiting || blocked}
            data-testid="load-workspace-notebook"
          >
            <Laptop size={14} aria-hidden="true" />
            {notebook?.source === 'workspace'
              ? t('challenge.notebook.reload_workspace')
              : t('challenge.notebook.load_workspace')}
          </Button>
          <span className="text-xs text-slate-400">
            {t('challenge.load_from_workspace_hint', { folder: task.folder_name })}
          </span>
        </div>
      )}

      {canUpload && (
        <div className="flex flex-col gap-3">
          {fromWorkspace && (
            <Notice tone="warning">{t('challenge.notebook.emergency_notice')}</Notice>
          )}
          <FileDropZone
            className="file-drop-zone"
            accept=".ipynb"
            onFiles={handleUpload}
            disabled={blocked}
          >
            <div
              className="pointer-events-none"
              style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 6 }}
            >
              {parseMutation.isPending ? (
                <span style={{ color: 'var(--text-secondary)' }}>
                  {t('challenge.parsing_notebook')}
                </span>
              ) : notebook?.source === 'upload' ? (
                <>
                  <span
                    style={{
                      fontSize: '0.875rem',
                      fontWeight: 600,
                      color: 'var(--accent)',
                      display: 'flex',
                      alignItems: 'center',
                      gap: '0.375rem',
                    }}
                  >
                    <Book className="w-4 h-4" />
                    {notebook.filename}
                  </span>
                  <span style={{ fontSize: '0.75rem', color: 'var(--text-muted)' }}>
                    {t('challenge.click_to_replace')}
                  </span>
                </>
              ) : (
                <>
                  <Upload size={28} style={{ color: 'var(--text-muted)' }} />
                  <span
                    style={{
                      fontSize: '0.8125rem',
                      color: 'var(--text-secondary)',
                      fontWeight: 600,
                    }}
                  >
                    {t('challenge.upload_jupyter_notebook')}
                  </span>
                  <span style={{ fontSize: '0.72rem', color: 'var(--text-muted)' }}>
                    {t('challenge.click_or_drag')}
                  </span>
                </>
              )}
            </div>
          </FileDropZone>
        </div>
      )}

      {prepared && (
        <div data-testid="prepared-notebook">
          <h4
            style={{
              fontSize: '0.8rem',
              fontWeight: 700,
              color: 'var(--text-secondary)',
              textTransform: 'uppercase',
              letterSpacing: '0.05em',
            }}
          >
            {t('challenge.notebook.prepared_title', { count: codeCount })}
          </h4>
          {notebook.preparedAt && (
            <p className="text-xs text-slate-300 mt-1">
              {t('challenge.notebook.prepared_at', {
                time: formatDateTime(notebook.preparedAt, challenge?.timezone),
              })}
            </p>
          )}
          <p className="text-xs text-slate-400 mt-1 mb-2.5">
            {t('challenge.notebook.prepared_hint')}
          </p>
          <div style={{ maxHeight: 500, overflowY: 'auto' }}>
            <CodePreview cells={notebook.cells} maxHeight="300px" />
          </div>
        </div>
      )}

      {notebook && !prepared && (
        <div>
          <div className="flex flex-wrap justify-between items-center gap-2 mb-2.5">
            <h4
              style={{
                fontSize: '0.8rem',
                fontWeight: 700,
                color: 'var(--text-secondary)',
                textTransform: 'uppercase',
                letterSpacing: '0.05em',
              }}
            >
              {t('challenge.select_cells_count', { selected: selectedIds.size, total: codeCount })}
            </h4>
            <div className="flex gap-2">
              <Button
                variant="secondary"
                onClick={() => setSelectedIds(new Set(codeCellIds(notebook.cells)))}
              >
                {t('challenge.select_all_code')}
              </Button>
              <Button variant="secondary" onClick={() => setSelectedIds(new Set())}>
                {t('challenge.notebook.clear_selection')}
              </Button>
            </div>
          </div>
          <p className="text-xs text-slate-400 mb-2.5">{t('challenge.notebook.cells_hint')}</p>
          <div style={{ maxHeight: 500, overflowY: 'auto' }}>
            <CodePreview
              cells={notebook.cells}
              selectable={true}
              selectedIds={selectedIds}
              onToggleSelect={toggleCell}
              defaultCollapsed={notebook.cells.length > COLLAPSE_THRESHOLD}
              maxHeight="300px"
            />
          </div>
        </div>
      )}

      {/* Every refusal shows here, next to the button it concerns */}
      {error && (
        <Notice tone="error" role="alert">
          <span>{error.text}</span>
          {waiting && (
            <span className="block mt-1" aria-live="polite">
              {t('challenge.file_submit.retry_in', { count: secondsLeft })}
            </span>
          )}
          {error.code === 'ERR_WORKSPACE_NOTEBOOK_CHANGED' && (
            <Button
              variant="secondary"
              className="mt-2"
              onClick={() => workspaceMutation.mutate()}
              disabled={busy}
            >
              {t('challenge.notebook.reload_workspace')}
            </Button>
          )}
        </Notice>
      )}

      {notebook && (
        <Button
          onClick={() => submitMutation.mutate()}
          isLoading={submitMutation.isPending}
          disabled={busy || waiting || blocked || (!prepared && selectedIds.size === 0)}
          size="lg"
          className="w-full"
          data-testid="submit-cells"
        >
          {submitMutation.isPending
            ? t('challenge.submitting')
            : prepared
              ? t('challenge.notebook.submit_prepared')
              : t('challenge.submit_cells_for_evaluation', { count: selectedIds.size })}
        </Button>
      )}
    </div>
  );
}
