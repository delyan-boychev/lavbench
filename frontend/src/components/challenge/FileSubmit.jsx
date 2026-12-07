import React, { useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { FileText, Upload } from 'lucide-react';
import Button from '../ui/Button';
import FileDropZone from '../ui/FileDropZone';
import Notice from '../ui/Notice';
import TaskService from '../../services/TaskService';
import { requireOk } from '../../services/apiResult';
import { useApp } from '../../context/AppContext';
import { useApiErrorText } from '../../hooks/useApiError';
import { useRetryAfter } from '../../hooks/useRetryAfter';
import { useSubmitted } from '../../hooks/useSubmitted';
import { submitPaths, submittedToastKey } from '../../utils/submitPaths';
import RunsLeft from './RunsLeft';

const SUBMISSION_FILE = 'submission.parquet';
const NOTEBOOK_FILE = 'solution.ipynb';

/** One of the two files of the upload. */
function FilePick({ name, accept, file, onPick, disabled }) {
  const { t } = useTranslation();
  return (
    <FileDropZone
      className="file-drop-zone"
      accept={accept}
      onFiles={([picked]) => onPick(picked)}
      disabled={disabled}
    >
      <div
        className="pointer-events-none"
        style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 4 }}
      >
        {file ? (
          <span
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 6,
              fontSize: '0.8125rem',
              fontWeight: 600,
              color: 'var(--accent)',
            }}
          >
            <FileText size={14} aria-hidden="true" />
            {file.name}
          </span>
        ) : (
          <>
            <Upload size={20} aria-hidden="true" style={{ color: 'var(--text-muted)' }} />
            <code style={{ fontSize: '0.8125rem', color: 'var(--text-primary)' }}>{name}</code>
          </>
        )}
        <span style={{ fontSize: '0.72rem', color: 'var(--text-muted)' }}>
          {file ? t('challenge.click_to_replace') : t('challenge.click_or_drag')}
        </span>
      </div>
    </FileDropZone>
  );
}

/**
 * The student's submit card for a file task. In a workspace round Submit hands LavBench the
 * run Run and submit last prepared, whose files LavBench then collects, and the two files can
 * be uploaded only while the admin allows the emergency upload; without workspaces uploading
 * them is the way to submit. The server's `submit_paths` says which of the two are offered.
 * @param {{ task: any, challenge: any, taskRow?: any }} props `taskRow` is the task's my-status
 */
export default function FileSubmit({ task, challenge, taskRow = null }) {
  const { t } = useTranslation();
  const { showToast } = useApp();
  const onSubmitted = useSubmitted(challenge.id, task.id);
  const formatApiError = useApiErrorText({ timeZone: challenge.timezone });
  const { secondsLeft, waiting, wait } = useRetryAfter();
  const [error, setError] = useState('');
  const [parquet, setParquet] = useState(null);
  const [notebook, setNotebook] = useState(null);

  const onSuccess = (res) => {
    setError('');
    showToast(t(submittedToastKey(res)));
    onSubmitted(res.data?.submission_id);
  };
  const onError = (err) => {
    setError(formatApiError(err, 'challenge.submission_failed'));
    wait(err);
  };

  const submitFromWorkspace = useMutation({
    mutationFn: async () => requireOk(await TaskService.submitWorkspace(task.id)),
    onSuccess,
    onError,
  });
  const upload = useMutation({
    mutationFn: async () => requireOk(await TaskService.submitFile(task.id, parquet, notebook)),
    onSuccess,
    onError,
  });
  const busy = submitFromWorkspace.isPending || upload.isPending;
  // The Notice in RunsLeft says why; any send now would be refused
  const blocked = taskRow?.can_submit === false;
  const paths = submitPaths(task, taskRow);
  const fromWorkspace = paths.includes('workspace');
  const canUpload = paths.includes('upload');
  const folder = task.folder_name;

  return (
    <div
      className="surface"
      style={{ padding: '22px 26px', display: 'flex', flexDirection: 'column', gap: 16 }}
      data-testid="file-submit"
    >
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          justifyContent: 'space-between',
          alignItems: 'center',
          gap: 8,
        }}
      >
        <h3 style={{ fontSize: '0.9375rem', fontWeight: 700, color: 'var(--text-primary)' }}>
          {t('challenge.submit_solution')}
        </h3>
      </div>
      <RunsLeft row={taskRow} timeZone={challenge.timezone} />

      <p style={{ fontSize: '0.8125rem', color: 'var(--text-secondary)' }}>
        {t(
          fromWorkspace ? 'challenge.file_submit.explain' : 'challenge.file_submit.upload_explain',
          {
            file: SUBMISSION_FILE,
            notebook: NOTEBOOK_FILE,
            folder,
          },
        )}
      </p>

      {fromWorkspace && (
        <Button
          variant="accent"
          onClick={() => submitFromWorkspace.mutate()}
          isLoading={submitFromWorkspace.isPending}
          disabled={busy || waiting || blocked}
          className="self-start"
        >
          {submitFromWorkspace.isPending
            ? t('challenge.submitting')
            : t('challenge.file_submit.submit')}
        </Button>
      )}

      {canUpload && (
        <div
          style={{ display: 'flex', flexDirection: 'column', gap: 12 }}
          data-testid="upload-form"
        >
          {fromWorkspace && (
            <Notice tone="warning">{t('challenge.file_submit.emergency_notice')}</Notice>
          )}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <FilePick
              name={SUBMISSION_FILE}
              accept=".parquet"
              file={parquet}
              onPick={setParquet}
              disabled={busy || blocked}
            />
            <FilePick
              name={NOTEBOOK_FILE}
              accept=".ipynb"
              file={notebook}
              onPick={setNotebook}
              disabled={busy || blocked}
            />
          </div>
          <Button
            variant={fromWorkspace ? 'secondary' : 'accent'}
            onClick={() => upload.mutate()}
            isLoading={upload.isPending}
            disabled={!parquet || !notebook || busy || waiting || blocked}
          >
            {t('challenge.file_submit.upload')}
          </Button>
        </div>
      )}

      {waiting && (
        <span style={{ fontSize: '0.75rem', color: 'var(--text-muted)' }} aria-live="polite">
          {t('challenge.file_submit.retry_in', { count: secondsLeft })}
        </span>
      )}
      {error && (
        <Notice tone="error" role="alert">
          {error}
        </Notice>
      )}
    </div>
  );
}
