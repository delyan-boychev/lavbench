import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent, act, waitFor } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import TaskService from '../../../services/TaskService';
import FileSubmit from '../FileSubmit';

const { mockShowToast, mockNavigate } = vi.hoisted(() => ({
  mockShowToast: vi.fn(),
  mockNavigate: vi.fn(),
}));

vi.mock('react-router', async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mockNavigate,
}));

vi.mock('../../../context/AppContext', () => ({
  useApp: () => ({ showToast: mockShowToast }),
}));

// The providers' own queries (challenges, server clock) stay pending instead of hitting the network
vi.mock('../../../services/ApiService', () => ({
  default: { get: vi.fn(() => new Promise(() => {})) },
}));

vi.mock('../../../services/TaskService', () => ({
  default: { submitWorkspace: vi.fn(), submitFile: vi.fn() },
}));

const task = {
  id: 't1',
  title: 'Image classification',
  evaluation_mode: 'file',
  folder_name: 'image-classification',
  submit_paths: ['workspace'],
};
const challenge = { id: 'c1', timezone: 'UTC' };
const withUpload = { ...task, submit_paths: ['workspace', 'upload'] };
const row = {
  task_id: 't1',
  daily_limit: 5,
  runs_left_today: 0,
  resets_at: '2026-12-04T00:00:00Z',
  period_limit: null,
  can_submit: false,
  blocked: { code: 'ERR_DAILY_LIMIT_REACHED', limit: 5, resets_at: '2026-12-04T00:00:00Z' },
  submit_paths: ['workspace'],
};

/** A fetch-style result as ApiService returns it. */
function result(status, data, headers = {}) {
  return {
    ok: status < 400,
    status,
    data,
    res: { headers: { get: (name) => headers[name] ?? null } },
  };
}

describe('FileSubmit', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('names the two files and the folder', () => {
    renderWithProviders(<FileSubmit task={task} challenge={challenge} />);
    expect(
      screen.getByText(/Run and submit: image-classification in JupyterLab submits for you/),
    ).toBeInTheDocument();
    expect(screen.queryByTestId('upload-form')).not.toBeInTheDocument();
  });

  it('submits from the workspace and opens the new submission', async () => {
    TaskService.submitWorkspace.mockResolvedValue(
      result(202, { submission_id: 's9', status: 'queued' }),
    );
    renderWithProviders(<FileSubmit task={task} challenge={challenge} />);
    fireEvent.click(screen.getByRole('button', { name: 'Submit from workspace' }));

    await waitFor(() =>
      expect(mockNavigate).toHaveBeenCalledWith('/challenges/c1/submissions', {
        state: { submissionId: 's9', submitted: true },
      }),
    );
    expect(TaskService.submitWorkspace).toHaveBeenCalledWith('t1');
    expect(mockShowToast).toHaveBeenCalledWith('Submission queued for evaluation!');
  });

  it('says so when JupyterLab already submitted this run', async () => {
    TaskService.submitWorkspace.mockResolvedValue(
      result(202, { submission_id: 's9', status: 'queued' }, { 'Idempotent-Replayed': 'true' }),
    );
    renderWithProviders(<FileSubmit task={task} challenge={challenge} />);
    fireEvent.click(screen.getByRole('button', { name: 'Submit from workspace' }));

    await waitFor(() =>
      expect(mockShowToast).toHaveBeenCalledWith(
        'This run was already submitted, so no run was used.',
      ),
    );
  });

  it('shows a missing file next to the button with its file and folder', async () => {
    TaskService.submitWorkspace.mockResolvedValue(
      result(404, {
        code: 'ERR_WORKSPACE_FILE_MISSING',
        error: 'No submission.parquet in image-classification/ of your workspace.',
        file: 'submission.parquet',
        folder: 'image-classification',
      }),
    );
    renderWithProviders(<FileSubmit task={task} challenge={challenge} />);
    fireEvent.click(screen.getByRole('button', { name: 'Submit from workspace' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'submission.parquet of image-classification/ is not ready to submit yet. In JupyterLab, press Run and submit: image-classification, wait for Ready, then Submit again.',
    );
    expect(mockNavigate).not.toHaveBeenCalled();
    expect(mockShowToast).not.toHaveBeenCalled();
  });

  it('waits out Retry-After without retrying on its own', async () => {
    TaskService.submitWorkspace.mockResolvedValue(
      result(
        503,
        { code: 'ERR_WORKSPACE_EXPORT_UNAVAILABLE', error: 'busy' },
        { 'Retry-After': '3' },
      ),
    );
    renderWithProviders(<FileSubmit task={task} challenge={challenge} />);
    const button = screen.getByRole('button', { name: 'Submit from workspace' });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
    try {
      fireEvent.click(button);
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      await vi.waitFor(() =>
        expect(screen.getByText('Try again in 3 seconds.')).toBeInTheDocument(),
      );
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Your workspace files cannot be read right now. Please try again shortly.',
      );
      expect(button).toBeDisabled();
      await act(async () => {
        vi.advanceTimersByTime(1000);
      });
      expect(screen.getByText('Try again in 2 seconds.')).toBeInTheDocument();
      await act(async () => {
        vi.advanceTimersByTime(2500);
      });
      expect(screen.queryByText(/Try again in/)).not.toBeInTheDocument();
      expect(button).toBeEnabled();
      expect(TaskService.submitWorkspace).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('uploads both files while the emergency switch is on', async () => {
    TaskService.submitFile.mockResolvedValue(result(202, { submission_id: 's10' }));
    renderWithProviders(<FileSubmit task={withUpload} challenge={challenge} />);
    expect(screen.getByText(/Workspaces are unavailable/)).toBeInTheDocument();
    const upload = screen.getByRole('button', { name: 'Upload and submit' });
    expect(upload).toBeDisabled();

    const parquet = new File(['p'], 'submission.parquet');
    const notebook = new File(['{}'], 'solution.ipynb');
    const inputs = screen.getByTestId('upload-form').querySelectorAll('input[type=file]');
    fireEvent.change(inputs[0], { target: { files: [parquet] } });
    fireEvent.change(inputs[1], { target: { files: [notebook] } });
    fireEvent.click(upload);

    await waitFor(() =>
      expect(TaskService.submitFile).toHaveBeenCalledWith('t1', parquet, notebook),
    );
    await waitFor(() =>
      expect(mockNavigate).toHaveBeenCalledWith('/challenges/c1/submissions', {
        state: { submissionId: 's10', submitted: true },
      }),
    );
  });

  it('waits out a platform failure of the file check', async () => {
    TaskService.submitWorkspace.mockResolvedValue(
      result(
        503,
        { code: 'ERR_SUBMISSION_CHECK_FAILED', error: 'check failed' },
        { 'Retry-After': '5' },
      ),
    );
    renderWithProviders(<FileSubmit task={task} challenge={challenge} />);
    const button = screen.getByRole('button', { name: 'Submit from workspace' });
    fireEvent.click(button);

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The file could not be checked because of a platform problem. Please try again shortly.',
    );
    expect(screen.getByText('Try again in 5 seconds.')).toBeInTheDocument();
    expect(button).toBeDisabled();
  });

  it('makes the upload the way to submit without workspaces, with no emergency warning', async () => {
    TaskService.submitFile.mockResolvedValue(result(202, { submission_id: 's11' }));
    renderWithProviders(
      <FileSubmit task={{ ...task, submit_paths: ['upload'] }} challenge={challenge} />,
    );
    expect(screen.queryByRole('button', { name: 'Submit from workspace' })).toBeNull();
    expect(screen.queryByText(/Workspaces are unavailable/)).toBeNull();
    expect(
      screen.getByText(
        /Upload submission.parquet and solution.ipynb from your image-classification\/ folder/,
      ),
    ).toBeInTheDocument();

    const parquet = new File(['p'], 'submission.parquet');
    const notebook = new File(['{}'], 'solution.ipynb');
    const inputs = screen.getByTestId('upload-form').querySelectorAll('input[type=file]');
    fireEvent.change(inputs[0], { target: { files: [parquet] } });
    fireEvent.change(inputs[1], { target: { files: [notebook] } });
    fireEvent.click(screen.getByRole('button', { name: 'Upload and submit' }));

    await waitFor(() =>
      expect(TaskService.submitFile).toHaveBeenCalledWith('t1', parquet, notebook),
    );
  });

  it('shows an upload refusal under the upload button', async () => {
    TaskService.submitFile.mockResolvedValue(
      result(400, { code: 'ERR_NO_CODE_CELLS', error: 'The notebook has no code cells to submit.' }),
    );
    renderWithProviders(
      <FileSubmit task={{ ...task, submit_paths: ['upload'] }} challenge={challenge} />,
    );
    const inputs = screen.getByTestId('upload-form').querySelectorAll('input[type=file]');
    fireEvent.change(inputs[0], { target: { files: [new File(['p'], 'submission.parquet')] } });
    fireEvent.change(inputs[1], { target: { files: [new File(['{}'], 'solution.ipynb')] } });
    fireEvent.click(screen.getByRole('button', { name: 'Upload and submit' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'No code cells to submit: solution.ipynb must hold the code that made your result',
    );
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it('takes the paths and the runs left from my-status', () => {
    renderWithProviders(<FileSubmit task={withUpload} challenge={challenge} taskRow={row} />);
    expect(screen.queryByTestId('upload-form')).not.toBeInTheDocument();
    expect(screen.getByTestId('runs-left')).toHaveTextContent(
      'You have used all 5 runs for this task today.',
    );
  });

  it('offers no submit or file pick while the server refuses a new run', () => {
    const uploadRow = { ...row, submit_paths: ['workspace', 'upload'] };
    renderWithProviders(<FileSubmit task={withUpload} challenge={challenge} taskRow={uploadRow} />);
    expect(screen.getByRole('button', { name: 'Submit from workspace' })).toBeDisabled();
    for (const input of screen.getByTestId('upload-form').querySelectorAll('input[type="file"]')) {
      expect(input).toBeDisabled();
    }
  });

  it('shows a size limit with its value', async () => {
    TaskService.submitWorkspace.mockResolvedValue(
      result(413, {
        code: 'ERR_WORKSPACE_FILE_TOO_LARGE',
        error: 'The file exceeds the 20 MB limit.',
        limit: '20 MB',
      }),
    );
    renderWithProviders(<FileSubmit task={task} challenge={challenge} />);
    fireEvent.click(screen.getByRole('button', { name: 'Submit from workspace' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The file exceeds the 20 MB limit.');
  });
});
