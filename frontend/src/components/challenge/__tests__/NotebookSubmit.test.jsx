import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent, act, waitFor } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import { useAuth } from '../../../AuthContext';
import { useApp } from '../../../context/AppContext';
import { useMyStatusQuery } from '../../../hooks/useMyStatusQuery';
import ChallengeService from '../../../services/ChallengeService';
import TaskService from '../../../services/TaskService';
import NotebookSubmit from '../NotebookSubmit';

const { mockShowToast, mockNavigate } = vi.hoisted(() => ({
  mockShowToast: vi.fn(),
  mockNavigate: vi.fn(),
}));

vi.mock('react-router', async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mockNavigate,
}));

vi.mock('../../../AuthContext', () => ({
  useAuth: vi.fn(),
}));

vi.mock('../../../context/AppContext', () => ({
  useApp: vi.fn(),
}));

vi.mock('../../../hooks/useMyStatusQuery', async (importOriginal) => ({
  ...(await importOriginal()),
  useMyStatusQuery: vi.fn(),
}));

// The providers' own queries (challenges, server clock) stay pending instead of hitting the network
vi.mock('../../../services/ApiService', () => ({
  default: { get: vi.fn(() => new Promise(() => {})) },
}));

vi.mock('../../../services/ChallengeService', () => ({
  default: {
    parseNotebook: vi.fn(),
  },
}));

vi.mock('../../../services/TaskService', () => ({
  default: {
    submit: vi.fn(),
    loadWorkspaceNotebook: vi.fn(),
    submitWorkspace: vi.fn(),
  },
}));

const OPEN = { state: 'open', opens_at: '2026-12-03T08:00:00Z', results: 'pending' };

/** A fetch-style result as ApiService returns it. */
function result(status, data, headers = {}) {
  return {
    ok: status < 400,
    status,
    data,
    res: { headers: { get: (name) => headers[name] ?? null } },
  };
}

/** The my-status the hook returns, with one row for the task and its submit paths. */
function withPaths(paths, row = {}) {
  useMyStatusQuery.mockReturnValue({
    data: {
      tasks: [
        {
          task_id: 1,
          runs_used_today: 1,
          daily_limit: 5,
          runs_left_today: 4,
          resets_at: '2026-12-04T00:00:00Z',
          period_limit: null,
          can_submit: true,
          blocked: null,
          submit_paths: paths,
          ready: true,
          ...row,
        },
      ],
    },
  });
}

const cells = [
  { id: 0, type: 'markdown', source: '# Notes' },
  { id: 1, type: 'code', source: 'import numpy as np' },
  { id: 2, type: 'code', source: 'print(1)' },
];

describe('NotebookSubmit', () => {
  const task = { id: 1, title: 'Task A', folder_name: 'task-a', window: OPEN };
  const challenge = { id: 10, timezone: 'UTC', window: OPEN, notebook_runs_available: true };

  beforeEach(() => {
    vi.clearAllMocks();
    useApp.mockReturnValue({ showToast: mockShowToast });
    useAuth.mockReturnValue({ currentUser: { role: 'competitor' } });
    withPaths(['upload']);
  });

  it('shows staff the judge banner instead of a submit card', () => {
    useAuth.mockReturnValue({ currentUser: { role: 'admin' } });
    renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
    expect(screen.getByText('Judge / Admin Session Active')).toBeInTheDocument();
    expect(screen.queryByTestId('notebook-submit')).toBeNull();
    expect(useMyStatusQuery).toHaveBeenCalledWith(10, { enabled: false });
  });

  it.each([
    [{ state: 'not_started', opens_at: '2026-12-03T08:00:00Z' }, 'Submissions open at'],
    [{ state: 'frozen' }, 'The organisers have paused submissions.'],
    [{ state: 'closed', results: 'pending' }, 'Submissions are closed. Results pending.'],
    [{ state: 'closed', results: 'published' }, 'Results published: see the leaderboard.'],
  ])('explains why it cannot submit in the %o window', (window, text) => {
    renderWithProviders(<NotebookSubmit task={{ ...task, window }} challenge={challenge} />);
    expect(screen.getByTestId('submit-closed')).toHaveTextContent(text);
    expect(screen.queryByTestId('notebook-submit')).toBeNull();
  });

  it.each([[{ ...task, evaluation_mode: 'notebook' }], [{ ...task, evaluation_mode: 'file' }]])(
    'says a task that is not ready refuses submissions before any upload (%o)',
    (shown) => {
      withPaths(['workspace', 'upload'], { ready: false });
      renderWithProviders(<NotebookSubmit task={shown} challenge={challenge} />);
      expect(screen.getByTestId('task-not-ready')).toHaveTextContent(
        'This task is not ready for submissions yet.',
      );
      expect(screen.queryByTestId('notebook-submit')).toBeNull();
      expect(screen.queryByTestId('file-submit')).toBeNull();
      expect(screen.queryByTestId('load-workspace-notebook')).toBeNull();
    },
  );

  it('accepts runs in the grace period', () => {
    renderWithProviders(
      <NotebookSubmit task={{ ...task, window: { state: 'grace' } }} challenge={challenge} />,
    );
    expect(screen.getByTestId('notebook-submit')).toBeInTheDocument();
  });

  it('follows the challenge window when the task has none', () => {
    renderWithProviders(
      <NotebookSubmit
        task={{ ...task, window: undefined }}
        challenge={{ ...challenge, window: { state: 'frozen' } }}
      />,
    );
    expect(screen.getByTestId('submit-closed')).toBeInTheDocument();
  });

  it('shows the runs left on the task', () => {
    renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
    expect(screen.getByTestId('runs-left')).toHaveTextContent('4 of 5 runs left today');
  });

  it('takes no notebook once the server says a new run would be refused', () => {
    withPaths(['workspace', 'upload'], {
      runs_used_today: 5,
      runs_left_today: 0,
      can_submit: false,
      blocked: { code: 'ERR_DAILY_LIMIT_REACHED', limit: 5, resets_at: '2026-12-04T00:00:00Z' },
    });
    renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
    expect(screen.getByTestId('runs-left')).toHaveTextContent(
      'You have used all 5 runs for this task today.',
    );
    expect(screen.getByTestId('load-workspace-notebook')).toBeDisabled();
    const zone = screen.getByText('Upload Jupyter Notebook (.ipynb)').closest('label');
    expect(zone).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByLabelText(/Upload Jupyter Notebook/i)).toBeDisabled();
    const file = new File(['{}'], 'my_solution.ipynb', { type: 'application/json' });
    fireEvent.drop(zone, { dataTransfer: { types: ['Files'], files: [file] } });
    expect(ChallengeService.parseNotebook).not.toHaveBeenCalled();
  });

  it('takes no notebook while a full task period blocks, with daily runs left', () => {
    withPaths(['workspace', 'upload'], {
      period_limit: 2,
      period_used: 2,
      can_submit: false,
      blocked: { code: 'ERR_TASK_LIMIT_REACHED', limit: 2, resets_at: '2026-12-03T15:30:00Z' },
    });
    renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
    expect(screen.getByTestId('load-workspace-notebook')).toBeDisabled();
    expect(screen.getByLabelText(/Upload Jupyter Notebook/i)).toBeDisabled();
  });

  it('shows the file submit card for a file task', () => {
    withPaths(['workspace']);
    renderWithProviders(
      <NotebookSubmit task={{ ...task, evaluation_mode: 'file' }} challenge={challenge} />,
    );
    expect(screen.getByTestId('file-submit')).toBeInTheDocument();
    expect(screen.queryByText('Upload Jupyter Notebook (.ipynb)')).toBeNull();
  });

  it('says notebook runs are unavailable on a platform without evaluation workers', () => {
    renderWithProviders(
      <NotebookSubmit task={task} challenge={{ ...challenge, notebook_runs_available: false }} />,
    );
    expect(
      screen.getByText(
        'Notebook submissions are not available: this platform cannot run notebooks. Ask the organisers.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText('Upload Jupyter Notebook (.ipynb)')).toBeNull();
  });

  it('still offers file submission without evaluation workers', () => {
    withPaths(['workspace']);
    renderWithProviders(
      <NotebookSubmit
        task={{ ...task, evaluation_mode: 'file' }}
        challenge={{ ...challenge, notebook_runs_available: false }}
      />,
    );
    expect(screen.getByTestId('file-submit')).toBeInTheDocument();
  });

  it.each(['notebook', 'file'])(
    'says a %s task that offers no way to submit, as How this stage works does',
    (mode) => {
      withPaths([]);
      renderWithProviders(
        <NotebookSubmit task={{ ...task, evaluation_mode: mode }} challenge={challenge} />,
      );
      expect(screen.getByTestId('no-submit-path')).toHaveTextContent(
        'This task offers no way to submit right now. Ask the organisers.',
      );
      expect(screen.queryByTestId('notebook-submit')).toBeNull();
      expect(screen.queryByTestId('file-submit')).toBeNull();
      expect(screen.queryByText('Upload Jupyter Notebook (.ipynb)')).toBeNull();
    },
  );

  describe('upload', () => {
    it('offers the upload without a workspace button', () => {
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      expect(screen.getByText('Upload Jupyter Notebook (.ipynb)')).toBeInTheDocument();
      expect(screen.queryByTestId('load-workspace-notebook')).toBeNull();
      expect(screen.queryByText(/Emergency upload allowed/)).toBeNull();
    });

    it('falls back to the paths on the task before my-status loads', () => {
      useMyStatusQuery.mockReturnValue({ data: undefined });
      renderWithProviders(
        <NotebookSubmit task={{ ...task, submit_paths: ['workspace'] }} challenge={challenge} />,
      );
      expect(screen.getByTestId('load-workspace-notebook')).toBeInTheDocument();
      expect(screen.queryByText('Upload Jupyter Notebook (.ipynb)')).toBeNull();
    });

    it('rejects a file that is not a notebook next to the drop zone', async () => {
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      const zone = screen.getByText('Upload Jupyter Notebook (.ipynb)').closest('label');
      const script = new File(['print(1)'], 'solution.py', { type: 'text/x-python' });
      fireEvent.drop(zone, { dataTransfer: { types: ['Files'], files: [script] } });

      expect(await screen.findByRole('alert')).toHaveTextContent(
        'Only .ipynb files are supported.',
      );
      expect(ChallengeService.parseNotebook).not.toHaveBeenCalled();
    });

    it('selects every code cell of an uploaded notebook and never a markdown cell', async () => {
      ChallengeService.parseNotebook.mockResolvedValue(
        result(200, { filename: 'my_solution.ipynb', cells }),
      );
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      const file = new File(['{}'], 'my_solution.ipynb', { type: 'application/json' });
      fireEvent.change(screen.getByLabelText(/Upload Jupyter Notebook/i), {
        target: { files: [file] },
      });

      expect(await screen.findByText('Select Cells (2/2 code cells)')).toBeInTheDocument();
      expect(ChallengeService.parseNotebook).toHaveBeenCalledWith(10, file);
      const boxes = screen.getAllByRole('checkbox');
      expect(boxes).toHaveLength(2);
      boxes.forEach((box) => expect(box).toBeChecked());
    });

    it('sends the selected cells and opens My submissions', async () => {
      ChallengeService.parseNotebook.mockResolvedValue(
        result(200, { filename: 'sol.ipynb', cells }),
      );
      TaskService.submit.mockResolvedValue(result(202, { submission_id: 's1' }));
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      fireEvent.change(screen.getByLabelText(/Upload Jupyter Notebook/i), {
        target: { files: [new File(['{}'], 'sol.ipynb')] },
      });
      await screen.findByText('Select Cells (2/2 code cells)');

      fireEvent.click(screen.getAllByRole('checkbox')[0]);
      expect(screen.getByText('Select Cells (1/2 code cells)')).toBeInTheDocument();
      fireEvent.click(screen.getByTestId('submit-cells'));

      await waitFor(() =>
        expect(mockNavigate).toHaveBeenCalledWith('/challenges/10/submissions', {
          state: { submissionId: 's1', submitted: true },
        }),
      );
      expect(TaskService.submit).toHaveBeenCalledWith(1, [cells[2]]);
      expect(mockShowToast).toHaveBeenCalledWith('Submission queued for evaluation!');
    });

    it('keeps Submit off with no cell selected', async () => {
      ChallengeService.parseNotebook.mockResolvedValue(
        result(200, { filename: 'sol.ipynb', cells }),
      );
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      fireEvent.change(screen.getByLabelText(/Upload Jupyter Notebook/i), {
        target: { files: [new File(['{}'], 'sol.ipynb')] },
      });
      await screen.findByText('Select Cells (2/2 code cells)');

      fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
      expect(screen.getByTestId('submit-cells')).toBeDisabled();
      fireEvent.click(screen.getByRole('button', { name: 'Select all code' }));
      expect(screen.getByTestId('submit-cells')).toBeEnabled();
    });

    it('shows a parse refusal inline', async () => {
      ChallengeService.parseNotebook.mockResolvedValue(
        result(400, { code: 'ERR_VALIDATION', error: 'Invalid notebook JSON format.' }),
      );
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      fireEvent.change(screen.getByLabelText(/Upload Jupyter Notebook/i), {
        target: { files: [new File(['x'], 'sol.ipynb')] },
      });
      expect(await screen.findByRole('alert')).toBeInTheDocument();
      expect(mockShowToast).not.toHaveBeenCalled();
    });

    it('shows a submit refusal inline and stays on the page', async () => {
      ChallengeService.parseNotebook.mockResolvedValue(
        result(200, { filename: 'sol.ipynb', cells }),
      );
      TaskService.submit.mockResolvedValue(
        result(429, {
          code: 'ERR_DAILY_LIMIT_REACHED',
          error: 'Daily limit reached.',
          limit: 5,
          resets_at: '2026-12-04T00:00:00Z',
        }),
      );
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      fireEvent.change(screen.getByLabelText(/Upload Jupyter Notebook/i), {
        target: { files: [new File(['{}'], 'sol.ipynb')] },
      });
      await screen.findByText('Select Cells (2/2 code cells)');
      fireEvent.click(screen.getByTestId('submit-cells'));

      expect(await screen.findByRole('alert')).toHaveTextContent(
        'You have used all 5 runs for this task today.',
      );
      expect(mockNavigate).not.toHaveBeenCalled();
    });
  });

  describe('workspace', () => {
    // The server previews only code cells, with their saved outputs
    const workspaceNotebook = result(200, {
      filename: 'solution.ipynb',
      cells: [cells[1], { ...cells[2], output: '1' }],
      run_id: 'abc123',
      prepared_at: '2026-12-07T14:05:00Z',
    });

    beforeEach(() => {
      withPaths(['workspace']);
    });

    it('offers one button and no upload', () => {
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      expect(screen.getByTestId('load-workspace-notebook')).toHaveTextContent(
        'Review solution.ipynb from your workspace',
      );
      expect(
        screen.getByText(
          'Normally Run and submit: task-a in JupyterLab submits for you. If JupyterLab says Prepared. Submit in LavBench, review the solution.ipynb it prepared here.',
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText('Upload Jupyter Notebook (.ipynb)')).toBeNull();
    });

    it('previews the prepared notebook read-only, with its time and outputs', async () => {
      TaskService.loadWorkspaceNotebook.mockResolvedValue(workspaceNotebook);
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      fireEvent.click(screen.getByTestId('load-workspace-notebook'));

      expect(await screen.findByText('Prepared notebook (2 code cells)')).toBeInTheDocument();
      expect(screen.getByText(/^Prepared .*14:05.* by Run and submit$/)).toBeInTheDocument();
      expect(TaskService.loadWorkspaceNotebook).toHaveBeenCalledWith(1);
      expect(screen.queryAllByRole('checkbox')).toHaveLength(0);
      expect(screen.queryByText(/Select Cells/)).toBeNull();
      expect(screen.queryByTestId('cell-output')).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: /Cell \[1\]/ }));
      expect(screen.getByTestId('cell-output')).toHaveTextContent('1');
      expect(screen.getByTestId('submit-cells')).toHaveTextContent(
        'Submit this notebook for Evaluation',
      );
      expect(screen.getByTestId('load-workspace-notebook')).toHaveTextContent(
        'Load solution.ipynb again',
      );
    });

    it('sends the reviewed run of the whole notebook, with no cell selection', async () => {
      TaskService.loadWorkspaceNotebook.mockResolvedValue(workspaceNotebook);
      TaskService.submitWorkspace.mockResolvedValue(result(202, { submission_id: 's2' }));
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      fireEvent.click(screen.getByTestId('load-workspace-notebook'));
      await screen.findByText('Prepared notebook (2 code cells)');

      fireEvent.click(screen.getByTestId('submit-cells'));

      await waitFor(() =>
        expect(TaskService.submitWorkspace).toHaveBeenCalledWith(1, { run_id: 'abc123' }),
      );
      expect(TaskService.submit).not.toHaveBeenCalled();
      await waitFor(() =>
        expect(mockNavigate).toHaveBeenCalledWith('/challenges/10/submissions', {
          state: { submissionId: 's2', submitted: true },
        }),
      );
    });

    it('offers a reload when a newer run was prepared since the review', async () => {
      TaskService.loadWorkspaceNotebook.mockResolvedValue(workspaceNotebook);
      TaskService.submitWorkspace.mockResolvedValue(
        result(409, {
          code: 'ERR_WORKSPACE_NOTEBOOK_CHANGED',
          error: 'The notebook changed.',
        }),
      );
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      fireEvent.click(screen.getByTestId('load-workspace-notebook'));
      await screen.findByText('Prepared notebook (2 code cells)');
      fireEvent.click(screen.getByTestId('submit-cells'));

      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent('Your prepared files changed since this run');
      const reload = screen.getAllByRole('button', { name: /Load solution.ipynb again/ });
      expect(reload).toHaveLength(2);
      await act(async () => {
        fireEvent.click(reload[1]);
      });
      expect(TaskService.loadWorkspaceNotebook).toHaveBeenCalledTimes(2);
      await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    });

    it('explains a missing notebook next to the button', async () => {
      TaskService.loadWorkspaceNotebook.mockResolvedValue(
        result(404, {
          code: 'ERR_WORKSPACE_NOTEBOOK_MISSING',
          error: 'No solution.ipynb in task-a/ of your workspace.',
          folder: 'task-a',
        }),
      );
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      fireEvent.click(screen.getByTestId('load-workspace-notebook'));
      expect(await screen.findByRole('alert')).toHaveTextContent(
        'solution.ipynb of task-a/ is not ready to submit yet. In JupyterLab, press Run and submit: task-a, wait for Ready, then Submit again.',
      );
    });

    it('waits out a platform failure of the notebook check', async () => {
      TaskService.loadWorkspaceNotebook.mockResolvedValue(
        result(
          503,
          { code: 'ERR_SUBMISSION_CHECK_FAILED', error: 'check failed' },
          { 'Retry-After': '4' },
        ),
      );
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      const button = screen.getByTestId('load-workspace-notebook');
      fireEvent.click(button);
      expect(await screen.findByRole('alert')).toHaveTextContent(
        'The file could not be checked because of a platform problem. Please try again shortly.',
      );
      expect(screen.getByText('Try again in 4 seconds.')).toBeInTheDocument();
      expect(button).toBeDisabled();
    });

    it('adds the emergency upload only when the organisers allow it', () => {
      withPaths(['workspace', 'upload']);
      renderWithProviders(<NotebookSubmit task={task} challenge={challenge} />);
      expect(screen.getByTestId('load-workspace-notebook')).toBeInTheDocument();
      expect(screen.getByText(/Emergency upload allowed by the organisers/)).toBeInTheDocument();
      expect(screen.getByText('Upload Jupyter Notebook (.ipynb)')).toBeInTheDocument();
    });
  });
});
