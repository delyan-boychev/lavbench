import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';
import SubmissionViewer from '../SubmissionViewer';
import { renderWithProviders } from '../../../test-utils';
import TaskService from '../../../services/TaskService';
import { saveBlob } from '../../../utils/download';

vi.mock('../../../services/TaskService', () => ({
  default: { downloadSubmissionFile: vi.fn() },
}));

vi.mock('../../../utils/download', async (importOriginal) => ({
  ...(await importOriginal()),
  saveBlob: vi.fn(),
}));

vi.stubGlobal(
  'EventSource',
  class {
    constructor() {}
    close = vi.fn();
  },
);

vi.mock('../../../AuthContext', () => ({
  useAuth: () => ({
    currentUser: { role: 'competitor', username: 'test_comp' },
  }),
}));

describe('SubmissionViewer Component', () => {
  it('renders empty state message when no submission is selected', () => {
    render(<SubmissionViewer submission={null} currentUser={{ role: 'competitor' }} />);
    expect(screen.getByText('Select a submission to view details.')).toBeInTheDocument();
  });

  it('renders submission details and score correctly', () => {
    const mockSubmission = {
      id: 42,
      status: 'completed',
      public_score: 0.9234,
      private_score: 0.9567,
      user: { alias_id: 'Quantum-Falcon-402' },
      code_cells: JSON.stringify([{ id: 1, type: 'code', source: "print('hello')" }]),
    };

    render(<SubmissionViewer submission={mockSubmission} currentUser={{ role: 'competitor' }} />);

    expect(screen.getByText('Submission #42')).toBeInTheDocument();
    expect(screen.getByText('0.9234')).toBeInTheDocument();
    expect(screen.getByText('0.9567')).toBeInTheDocument();
    // A competitor never sees their own alias here
    expect(screen.queryByText('Alias: Quantum-Falcon-402')).toBeNull();
  });

  it('shows the alias to the jury', () => {
    const mockSubmission = {
      id: 42,
      status: 'completed',
      user: { id: null, alias_id: 'Quantum-Falcon-402' },
      code_cells: '[]',
    };
    render(<SubmissionViewer submission={mockSubmission} currentUser={{ role: 'jury' }} />);
    expect(screen.getByText('Alias: Quantum-Falcon-402')).toBeInTheDocument();
  });

  it('shows a competitor the queue place of a waiting run', () => {
    const queued = { id: 44, status: 'queued', queue_position: 4, code_cells: '[]' };
    render(<SubmissionViewer submission={queued} currentUser={{ role: 'competitor' }} />);
    expect(screen.getByTestId('queue-position')).toHaveTextContent('About 3 runs ahead of you');
  });

  it('tells a competitor the files of a received run are being collected', () => {
    const received = { id: 45, status: 'received', code_cells: '[]', user: { id: 7 } };
    render(<SubmissionViewer submission={received} currentUser={{ role: 'competitor', id: 7 }} />);
    expect(screen.getByText('Received')).toBeInTheDocument();
    expect(screen.getByTestId('queue-position')).toHaveTextContent(
      'LavBench is collecting your files',
    );
    // A received run can still be stopped, like a queued one
    expect(screen.getByRole('button', { name: 'Stop run' })).toBeInTheDocument();
  });

  it('never shows the queue place to staff', () => {
    const queued = { id: 44, status: 'queued', queue_position: 1, code_cells: '[]' };
    render(<SubmissionViewer submission={queued} currentUser={{ role: 'admin' }} />);
    expect(screen.queryByTestId('queue-position')).toBeNull();
  });

  it('explains that an infrastructure failure does not count toward the limits', () => {
    const mockSubmission = {
      id: 43,
      status: 'failed',
      detailed_status: 'failed_infra',
      user: { alias_id: 'Quantum-Falcon-402' },
      code_cells: JSON.stringify([{ id: 1, type: 'code', source: 'print(1)' }]),
    };

    render(<SubmissionViewer submission={mockSubmission} currentUser={{ role: 'competitor' }} />);

    expect(screen.getByText('Platform error')).toBeInTheDocument();
    expect(screen.getByText(/does not count toward your submission limits/)).toBeInTheDocument();
  });

  const finalLabel = 'Select as final submission (enforces anti-overfitting rules).';
  const selectableRun = {
    id: 42,
    status: 'completed',
    is_final_selection: false,
    selectable: true,
    user: { alias_id: 'Quantum-Falcon-402' },
    code_cells: '[]',
  };

  it('renders final selection toggle and triggers callback when clicked', () => {
    const onSelectFinalMock = vi.fn();

    render(
      <SubmissionViewer
        submission={selectableRun}
        currentUser={{ role: 'competitor' }}
        canChooseFinal
        onSelectFinal={onSelectFinalMock}
      />,
    );

    const checkbox = screen.getByLabelText(finalLabel);
    expect(checkbox).not.toBeChecked();

    fireEvent.click(checkbox);
    expect(onSelectFinalMock).toHaveBeenCalledWith(42);
  });

  it.each(['admin', 'jury'])('never offers the final selection to %s', (role) => {
    render(
      <SubmissionViewer
        submission={selectableRun}
        currentUser={{ role }}
        canChooseFinal
        onSelectFinal={vi.fn()}
      />,
    );

    expect(screen.queryByLabelText(finalLabel)).not.toBeInTheDocument();
  });

  it('hides the toggle while the final choice is not open', () => {
    render(
      <SubmissionViewer
        submission={selectableRun}
        currentUser={{ role: 'competitor' }}
        canChooseFinal={false}
      />,
    );
    expect(screen.queryByLabelText(finalLabel)).toBeNull();
  });

  it('hides the toggle on a run the server marks as not selectable', () => {
    render(
      <SubmissionViewer
        submission={{ ...selectableRun, selectable: false }}
        currentUser={{ role: 'competitor' }}
        canChooseFinal
      />,
    );
    expect(screen.queryByLabelText(finalLabel)).toBeNull();
  });

  describe('verdict', () => {
    const failed = { id: 60, status: 'failed', code_cells: '[]' };

    it('explains a failure in one line from its failure code', () => {
      render(
        <SubmissionViewer
          submission={{ ...failed, failure_code: 'memory' }}
          currentUser={{ role: 'competitor' }}
        />,
      );
      expect(screen.getByTestId('failure-verdict')).toHaveTextContent('Memory limit exceeded');
    });

    it('says a stopped run counts, without the raw status', () => {
      render(
        <SubmissionViewer
          submission={{ ...failed, status: 'killed', failure_code: 'killed' }}
          currentUser={{ role: 'competitor' }}
        />,
      );
      expect(screen.getByTestId('failure-verdict')).toHaveTextContent(
        'Stopped. A stopped run counts toward your limits.',
      );
      expect(screen.queryByText('KILLED')).toBeNull();
    });

    it('falls back to a generic verdict for an unknown code', () => {
      render(
        <SubmissionViewer
          submission={{ ...failed, failure_code: 'something_new' }}
          currentUser={{ role: 'competitor' }}
        />,
      );
      expect(screen.getByTestId('failure-verdict')).toHaveTextContent(
        'The run failed; the log below shows why.',
      );
    });

    it('leaves a platform failure to its own notice', () => {
      render(
        <SubmissionViewer
          submission={{ ...failed, failure_code: 'platform', detailed_status: 'failed_infra' }}
          currentUser={{ role: 'competitor' }}
        />,
      );
      expect(screen.queryByTestId('failure-verdict')).toBeNull();
      expect(screen.getByText('Platform error')).toBeInTheDocument();
    });

    it('explains a failing evaluator as a fault of the task, not the student', () => {
      render(
        <SubmissionViewer
          submission={{
            ...failed,
            failure_code: 'evaluator_error',
            detailed_status: 'failed_infra',
          }}
          currentUser={{ role: 'competitor' }}
        />,
      );
      expect(screen.queryByTestId('failure-verdict')).toBeNull();
      expect(screen.getByText(/scoring script failed on this submission/)).toBeInTheDocument();
    });

    it('explains an unexpected scoring error as a fault of the platform', () => {
      render(
        <SubmissionViewer
          submission={{ ...failed, failure_code: 'scoring_error', detailed_status: 'failed_infra' }}
          currentUser={{ role: 'competitor' }}
        />,
      );
      expect(screen.queryByTestId('failure-verdict')).toBeNull();
      expect(screen.getByText(/platform could not score this submission/)).toBeInTheDocument();
    });

    it('explains a refused file with its reason, and that it does not count', () => {
      render(
        <SubmissionViewer
          submission={{
            ...failed,
            detailed_status: 'refused',
            failure_code: 'invalid_file',
            refusal: { reason: 'row_count', rows: 3, ids: 5 },
          }}
          currentUser={{ role: 'competitor' }}
        />,
      );
      expect(screen.getByTestId('failure-verdict')).toHaveTextContent(
        'Refused: the file cannot be scored. The file has 3 rows; the task has 5 ids. ' +
          'A refused file does not count toward your limits.',
      );
      expect(screen.getByText('Refused')).toBeInTheDocument();
      // A refused file was never scored, so it is not called failed
      expect(screen.queryByText('Failed')).toBeNull();
    });

    const sentAgain = (status) => ({
      ...failed,
      detailed_status: 'refused',
      failure_code: 'already_submitted',
      refusal: { submission_id: 'abc-123', status },
    });

    it('names the earlier submission of a run sent again and its status, as information', () => {
      render(
        <SubmissionViewer
          submission={sentAgain('completed')}
          currentUser={{ role: 'competitor' }}
        />,
      );
      const verdict = screen.getByTestId('failure-verdict');
      expect(verdict).toHaveTextContent('submission #abc-123 (Completed)');
      expect(verdict).toHaveTextContent('Nothing more is needed');
      expect(verdict.parentElement.className).not.toMatch(/rose|red/);
      // A blue Already submitted badge, neither Refused nor Failed
      expect(screen.getByText('Already submitted').closest('span').className).toMatch(/blue/);
      expect(screen.queryByText('Refused')).toBeNull();
      expect(screen.queryByText('Failed')).toBeNull();
    });

    it('claims nothing about the earlier submission until its status is known', () => {
      render(
        <SubmissionViewer submission={sentAgain(undefined)} currentUser={{ role: 'competitor' }} />,
      );
      const verdict = screen.getByTestId('failure-verdict');
      expect(verdict).toHaveTextContent('submission #abc-123.');
      expect(verdict).not.toHaveTextContent('Nothing more is needed');
      expect(verdict).not.toHaveTextContent('failed');
    });

    it('asks for a new run when the earlier submission of the run failed', () => {
      render(
        <SubmissionViewer submission={sentAgain('failed')} currentUser={{ role: 'competitor' }} />,
      );
      const verdict = screen.getByTestId('failure-verdict');
      expect(verdict).toHaveTextContent('submission #abc-123, which failed');
      expect(verdict).toHaveTextContent('Press Run and submit again');
      expect(verdict).not.toHaveTextContent('Nothing more is needed');
    });

    it('shows nothing for a run without a failure code', () => {
      render(<SubmissionViewer submission={failed} currentUser={{ role: 'competitor' }} />);
      expect(screen.queryByTestId('failure-verdict')).toBeNull();
    });
  });

  it('instantiates EventSource and displays live logs when submission is running', () => {
    const mockSubmission = {
      id: 42,
      status: 'running',
      user: { alias_id: 'Quantum-Falcon-402' },
      code_cells: '[]',
    };

    const mockEventSourceInstances = [];
    class MockEventSource {
      constructor(url) {
        this.url = url;
        mockEventSourceInstances.push(this);
      }
      close = vi.fn();
    }
    vi.stubGlobal('EventSource', MockEventSource);

    render(<SubmissionViewer submission={mockSubmission} currentUser={{ role: 'competitor' }} />);

    expect(mockEventSourceInstances.length).toBe(1);
    expect(mockEventSourceInstances[0].url).toContain('/api/submissions/42/logs/live');

    const event = { data: JSON.stringify({ log: 'Building docker sandbox...' }) };
    act(() => {
      mockEventSourceInstances[0].onmessage(event);
    });

    expect(screen.getByText(/Building docker sandbox/i)).toBeInTheDocument();
    vi.unstubAllGlobals();
  });

  it('batches bursts of live log lines into a single delayed flush', () => {
    vi.useFakeTimers();
    const instances = [];
    vi.stubGlobal(
      'EventSource',
      class {
        constructor() {
          instances.push(this);
        }
        close = vi.fn();
      },
    );
    const submission = { id: 7, status: 'running', code_cells: '[]' };
    render(<SubmissionViewer submission={submission} currentUser={{ role: 'competitor' }} />);
    const es = instances[instances.length - 1];
    const send = (log) => act(() => es.onmessage({ data: JSON.stringify({ log }) }));

    send('first line');
    expect(screen.getByText(/first line/)).toBeInTheDocument();

    send('second line');
    send('third line');
    expect(screen.queryByText(/second line/)).toBeNull();

    act(() => vi.advanceTimersByTime(250));
    expect(screen.getByText(/third line/)).toBeInTheDocument();
    expect(screen.getByText(/second line/)).toBeInTheDocument();

    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  describe('log stream', () => {
    let instances;

    function stubStreams() {
      instances = [];
      vi.stubGlobal(
        'EventSource',
        class {
          constructor(url) {
            this.url = url;
            this.close = vi.fn();
            instances.push(this);
          }
        },
      );
    }

    const send = (es, payload) => act(() => es.onmessage({ data: JSON.stringify(payload) }));

    afterEach(() => {
      vi.unstubAllGlobals();
    });

    it('shows the stored log of a finished submission without opening a stream', () => {
      stubStreams();
      const submission = { id: 5, status: 'failed', logs: 'Traceback: boom', code_cells: '[]' };
      render(<SubmissionViewer submission={submission} currentUser={{ role: 'competitor' }} />);
      expect(instances).toHaveLength(0);
      expect(screen.getByText('Traceback: boom')).toBeInTheDocument();
    });

    it('opens the stream only once a queued submission starts running', () => {
      stubStreams();
      const queued = { id: 9, status: 'queued', code_cells: '[]' };
      const { rerender } = render(
        <SubmissionViewer submission={queued} currentUser={{ role: 'competitor' }} />,
      );
      expect(instances).toHaveLength(0);

      rerender(
        <SubmissionViewer
          submission={{ ...queued, status: 'running' }}
          currentUser={{ role: 'competitor' }}
        />,
      );
      expect(instances).toHaveLength(1);
      expect(instances[0].url).toBe('/api/submissions/9/logs/live');
    });

    it('starts the live log over on every (re)connect because the server replays it', () => {
      stubStreams();
      const submission = { id: 3, status: 'running', code_cells: '[]' };
      render(<SubmissionViewer submission={submission} currentUser={{ role: 'competitor' }} />);
      const es = instances[0];
      send(es, { info: 'connected' });
      send(es, { log: 'replayed line' });
      expect(screen.getByText(/replayed line/)).toBeInTheDocument();

      send(es, { info: 'connected' });
      expect(screen.queryByText(/replayed line/)).toBeNull();
    });

    it('reports a final status to the parent and closes the stream', () => {
      stubStreams();
      const onSubmissionUpdate = vi.fn();
      const submission = { id: 11, status: 'running', code_cells: '[]' };
      render(
        <SubmissionViewer
          submission={submission}
          currentUser={{ role: 'competitor' }}
          onSubmissionUpdate={onSubmissionUpdate}
        />,
      );
      const es = instances[0];
      send(es, { status: 'running' });
      expect(onSubmissionUpdate).not.toHaveBeenCalled();

      send(es, { status: 'completed' });
      expect(onSubmissionUpdate).toHaveBeenCalledWith(11);
      expect(es.close).toHaveBeenCalled();
    });

    it('closes the stream when the parent data shows the submission finished', () => {
      stubStreams();
      const running = { id: 12, status: 'running', code_cells: '[]' };
      const { rerender } = render(
        <SubmissionViewer submission={running} currentUser={{ role: 'competitor' }} />,
      );
      const es = instances[0];
      rerender(
        <SubmissionViewer
          submission={{ ...running, status: 'completed', logs: 'stored log' }}
          currentUser={{ role: 'competitor' }}
        />,
      );
      expect(es.close).toHaveBeenCalled();
      expect(instances).toHaveLength(1);
      expect(screen.getByText('stored log')).toBeInTheDocument();
    });
  });

  describe('timing and files', () => {
    const notebookRun = {
      id: 50,
      status: 'completed',
      origin: 'upload',
      execution_time_ms: 125_000,
      evaluation_time_ms: 450,
      code_cells: '[]',
    };
    const fileRun = {
      id: 51,
      status: 'completed',
      origin: 'workspace',
      created_at: '2026-06-13T11:50:00Z',
      execution_time_ms: 0,
      evaluation_time_ms: 2_000,
      artifact_size: 1536,
      has_notebook: true,
      artifact_sha256: 'a'.repeat(64),
      notebook_sha256: 'b'.repeat(64),
      code_cells: '[]',
    };

    it('shows a competitor the run time of a notebook, but never the scoring time', () => {
      render(<SubmissionViewer submission={notebookRun} currentUser={{ role: 'competitor' }} />);
      const timing = screen.getByTestId('submission-timing');
      expect(timing).toHaveTextContent('Execution: 2 min');
      expect(timing).not.toHaveTextContent('Evaluation');
      expect(screen.queryByText('Upload')).toBeNull();
    });

    it('shows the jury both times, formatted', () => {
      render(<SubmissionViewer submission={notebookRun} currentUser={{ role: 'jury' }} />);
      const timing = screen.getByTestId('submission-timing');
      expect(timing).toHaveTextContent('Execution: 2 min');
      expect(timing).toHaveTextContent('Evaluation: 450 ms');
      expect(screen.getByText('Upload')).toBeInTheDocument();
    });

    it('shows staff the evaluator a score came from, and nobody else', () => {
      const scored = {
        ...notebookRun,
        evaluator_sha256: 'c'.repeat(64),
        evaluator_env_sha256: 'd'.repeat(64),
      };
      const { unmount } = render(
        <SubmissionViewer submission={scored} currentUser={{ role: 'jury' }} />,
      );
      expect(screen.getByText('Evaluator SHA-256:')).toBeInTheDocument();
      expect(screen.getByText('c'.repeat(64))).toBeInTheDocument();
      expect(screen.getByText('d'.repeat(64))).toBeInTheDocument();
      unmount();
      render(<SubmissionViewer submission={scored} currentUser={{ role: 'competitor' }} />);
      expect(screen.queryByText('c'.repeat(64))).toBeNull();
    });

    it('labels a baseline once, without an origin badge', () => {
      render(
        <SubmissionViewer
          submission={{ ...notebookRun, origin: 'baseline', is_baseline: true }}
          currentUser={{ role: 'admin' }}
        />,
      );
      expect(screen.getByText('Baseline')).toHaveClass('rounded-full');
      expect(screen.queryByText('BASELINE')).toBeNull();
    });

    it('marks the final selection with a badge', () => {
      render(
        <SubmissionViewer
          submission={{ ...notebookRun, is_final_selection: true }}
          currentUser={{ role: 'admin' }}
        />,
      );
      expect(screen.getByText('Final selection')).toHaveClass('rounded-full');
    });

    it('hides the sandbox time of a file submission', () => {
      renderWithProviders(
        <SubmissionViewer submission={fileRun} currentUser={{ role: 'admin' }} />,
      );
      const timing = screen.getByTestId('submission-timing');
      expect(timing).not.toHaveTextContent('Execution');
      expect(timing).toHaveTextContent('Evaluation: 2 sec');
      expect(screen.getByText('Workspace')).toBeInTheDocument();
    });

    it('gives a competitor the receipt of a file submission, without hashes', () => {
      render(
        <SubmissionViewer
          submission={fileRun}
          currentUser={{ role: 'competitor' }}
          timeZone="UTC"
        />,
      );
      expect(screen.queryByTestId('submission-timing')).toBeNull();
      const files = screen.getByTestId('submission-files');
      expect(files).toHaveTextContent('1.5 kB');
      expect(files).toHaveTextContent('Submitted:');
      expect(files).not.toHaveTextContent('SHA-256');
      expect(screen.queryByRole('button', { name: /Download/ })).toBeNull();
    });

    it('shows a competitor when Run and submit prepared the files, and their notebook', () => {
      const prepared = {
        ...fileRun,
        prepared_at: '2026-06-13T11:45:00Z',
        code_cells: JSON.stringify([{ id: 1, type: 'code', source: 'print(42)', output: '42' }]),
      };
      render(
        <SubmissionViewer
          submission={prepared}
          currentUser={{ role: 'competitor' }}
          timeZone="UTC"
        />,
      );
      expect(screen.getByTestId('prepared-at')).toHaveTextContent(
        /^Prepared .+ by Run and submit$/,
      );
      expect(screen.queryByTestId('cell-output')).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: /Cell \[0\]/ }));
      expect(screen.getByTestId('cell-output')).toHaveTextContent('42');
    });

    it('lets the jury download the Parquet under the name the server gives', async () => {
      TaskService.downloadSubmissionFile.mockResolvedValue({
        ok: true,
        headers: new Headers({
          'Content-Disposition': 'attachment; filename="Quiet-Owl_task_sub_51.parquet"',
        }),
        blob: () => Promise.resolve(new Blob(['x'])),
      });
      renderWithProviders(<SubmissionViewer submission={fileRun} currentUser={{ role: 'jury' }} />);
      expect(screen.getByTestId('submission-files')).toHaveTextContent('a'.repeat(64));
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Download Parquet' }));
      });
      expect(TaskService.downloadSubmissionFile).toHaveBeenCalledWith(51, 'parquet');
      expect(saveBlob).toHaveBeenCalledWith(expect.any(Blob), 'Quiet-Owl_task_sub_51.parquet');
      expect(screen.getByRole('button', { name: 'Download notebook' })).toBeInTheDocument();
    });

    it('offers staff the executed notebook of a notebook run as a download', async () => {
      TaskService.downloadSubmissionFile.mockResolvedValue({
        ok: true,
        headers: new Headers({
          'Content-Disposition': 'attachment; filename="Quiet-Owl_task_sub_50.executed.ipynb"',
        }),
        blob: () => Promise.resolve(new Blob(['{}'])),
      });
      const executedRun = {
        ...notebookRun,
        has_executed_notebook: true,
        code_cells: JSON.stringify([{ id: 1, type: 'code', source: 'print(1)' }]),
      };
      renderWithProviders(
        <SubmissionViewer submission={executedRun} currentUser={{ role: 'admin' }} />,
      );
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Download executed notebook' }));
      });
      expect(TaskService.downloadSubmissionFile).toHaveBeenCalledWith(50, 'executed');
      expect(saveBlob).toHaveBeenCalledWith(
        expect.any(Blob),
        'Quiet-Owl_task_sub_50.executed.ipynb',
      );
    });

    it('offers no executed notebook when the server sends none', () => {
      render(
        <SubmissionViewer
          submission={{
            ...notebookRun,
            code_cells: JSON.stringify([{ id: 1, type: 'code', source: 'print(1)' }]),
          }}
          currentUser={{ role: 'competitor' }}
        />,
      );
      expect(screen.queryByRole('button', { name: 'Download executed notebook' })).toBeNull();
    });
  });
});
