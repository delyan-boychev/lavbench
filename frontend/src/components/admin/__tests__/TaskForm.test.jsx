import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import TaskForm from '../TaskForm';

const mockConfirm = vi.fn();
vi.mock('../../../context/NotificationsContext', async (importOriginal) => ({
  ...(await importOriginal()),
  useNotifications: () => ({ showToast: vi.fn(), confirm: mockConfirm }),
}));

const mockFormatMetricName = vi.fn((name) => name.replace(/_/g, ' '));
const mockFormatDateTime = vi.fn(() => '2025-01-01 00:00');

const defaultTaskForm = {
  title: '',
  description: '',
  time_limit_sec: '',
  ban_magic_commands: false,
  banned_imports: '',
  whitelisted_imports: '',
  metrics_config: '',
  public_eval_percentage: 30,
  max_submissions_per_period: '',
  submission_period_hours: '',
  stage_id: '',
  evaluation_mode: 'notebook',
  folder_name: '',
  reason: '',
};

const defaultProps = {
  taskForm: { ...defaultTaskForm },
  setTaskForm: vi.fn(),
  isCreatingTask: true,
  editingTask: null,
  setEditingTask: vi.fn(),
  setIsCreatingTask: vi.fn(),
  handleSaveCreateTask: vi.fn((e) => e.preventDefault()),
  handleSaveUpdateTask: vi.fn((e) => e.preventDefault()),
  taskChallenge: { notebook_runs_available: true },
  availableMetrics: {},
  formatMetricName: mockFormatMetricName,
  taskFiles: [],
  setTaskFiles: vi.fn(),
  baselineFile: null,
  setBaselineFile: vi.fn(),
  formatDateTime: mockFormatDateTime,
  savingTask: false,
  // A stable object, as TaskManager passes from useFieldErrors
  errors: {},
};

function renderTaskForm(props = {}) {
  return render(<TaskForm {...defaultProps} {...props} />);
}

// Mock FileUploader
let mockUploaderFiles = [{ name: 'test.parquet', size: 1024 }];
vi.mock('../../ui/FileUploader', () => ({
  default: ({ label, files: _files, onChange, accept, multiple, ...rest }) => (
    <div data-testid={`fileuploader-${label?.replace(/\s+/g, '-').toLowerCase()}`}>
      <span data-testid="fileuploader-label">{label}</span>
      <span data-testid="fileuploader-accept">{accept}</span>
      <span data-testid="fileuploader-multiple">{String(!!multiple)}</span>
      <span data-testid="fileuploader-files-count">{_files?.length ?? 0}</span>
      <button data-testid="fileuploader-onchange" onClick={() => onChange(mockUploaderFiles)}>
        trigger-change
      </button>
      {rest.existingFiles?.map((f) => (
        <div key={f.filename} data-testid={`existing-file-${f.filename}`}>
          {f.filename} {f._deleted ? '(deleted)' : ''}
        </div>
      ))}
      {rest.onRemoveExisting && (
        <button
          data-testid="fileuploader-onremove"
          onClick={() => rest.onRemoveExisting('labels.parquet')}
        >
          trigger-remove
        </button>
      )}
    </div>
  ),
}));

// Mock TabScrollContainer to just render children
vi.mock('../../ui/TabScrollContainer', () => ({
  default: ({ children }) => <div data-testid="tab-scroll-container">{children}</div>,
}));

// Mock the icons the form's own tests look for; the rest stay real
vi.mock('lucide-react', async (importOriginal) => ({
  ...(await importOriginal()),
  Pencil: () => <span data-testid="icon-pencil" />,
  BarChart3: () => <span data-testid="icon-barchart" />,
  Lock: () => <span data-testid="icon-lock" />,
  Box: () => <span data-testid="icon-box" />,
  Folder: () => <span data-testid="icon-folder" />,
  Plus: () => <span data-testid="icon-plus" />,
  FileText: () => <span data-testid="icon-filetext" />,
  X: () => <span data-testid="icon-x" />,
  Trash2: () => <span data-testid="icon-trash2" />,
  Package: () => <span data-testid="icon-package" />,
  Zap: () => <span data-testid="icon-zap" />,
  ChevronDown: () => <span data-testid="icon-chevron-down" />,
  Check: () => <span data-testid="icon-check" />,
  AlertTriangle: () => <span data-testid="icon-alert-triangle" />,
  ArrowLeft: () => <span data-testid="icon-arrow-left" />,
}));

describe('TaskForm', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockConfirm.mockResolvedValue(true);
    mockUploaderFiles = [{ name: 'test.parquet', size: 1024 }];
  });

  describe('Evaluation mode', () => {
    const fileForm = { ...defaultTaskForm, evaluation_mode: 'file' };

    it('shows only the sections of the notebook mode', () => {
      renderTaskForm();
      expect(screen.getByText('Sandbox')).toBeInTheDocument();
      expect(screen.getByText('Environment')).toBeInTheDocument();
    });

    it('hides the sandbox tab for a file task and keeps the environment for its HF data', () => {
      renderTaskForm({ taskForm: fileForm });
      expect(screen.queryByText('Sandbox')).not.toBeInTheDocument();
      expect(screen.getByText('Environment')).toBeInTheDocument();
      fireEvent.click(screen.getByText('Files'));
      expect(screen.getByText('Starter notebook')).toBeInTheDocument();
      // A required file shows as a warning badge until it is there
      expect(screen.getByText('Missing baseline_submission.parquet')).toHaveClass('text-amber-400');
      expect(screen.getByText('Missing labels.parquet')).toHaveClass('text-amber-400');
    });

    it('marks the required baseline notebook ready once it is picked', () => {
      renderTaskForm({ baselineFile: new File(['{}'], 'baseline.ipynb') });
      fireEvent.click(screen.getByText('Files'));
      expect(screen.getByText('Ready')).toHaveClass('text-emerald-400');
    });

    it('changes the mode through the select', () => {
      const setTaskForm = vi.fn();
      renderTaskForm({ setTaskForm });
      fireEvent.click(screen.getByRole('combobox', { name: /Evaluation mode/ }));
      fireEvent.click(screen.getByRole('option', { name: 'File' }));
      expect(setTaskForm).toHaveBeenCalledWith(
        expect.objectContaining({ evaluation_mode: 'file' }),
      );
    });

    it('offers only file tasks without workers or nanoColab and says why', () => {
      renderTaskForm({ taskForm: fileForm, taskChallenge: { notebook_runs_available: false } });
      const mode = screen.getByRole('combobox', { name: /Evaluation mode/ });
      expect(mode).toHaveTextContent('File');
      expect(mode).toBeDisabled();
      expect(
        screen.getByText(
          'Notebook tasks need evaluation workers and nanoColab, and this platform lacks one of them, so tasks are file tasks: students submit the Parquet their notebook writes.',
        ),
      ).toBeInTheDocument();
    });

    it('keeps a stored notebook task visible so it can become a file task', () => {
      const setTaskForm = vi.fn();
      renderTaskForm({
        setTaskForm,
        taskChallenge: { notebook_runs_available: false },
        isCreatingTask: false,
        editingTask: { id: 1, title: 'Old', challenge_id: 1, evaluation_mode: 'notebook' },
      });
      const mode = screen.getByRole('combobox', { name: /Evaluation mode/ });
      expect(mode).toHaveTextContent('Notebook');
      fireEvent.click(mode);
      fireEvent.click(screen.getByRole('option', { name: 'File' }));
      expect(setTaskForm).toHaveBeenCalledWith(
        expect.objectContaining({ evaluation_mode: 'file' }),
      );
    });

    it('shows a locked mode as read-only with the reason', () => {
      renderTaskForm({
        modeLocked: true,
        errors: { evaluation_mode: 'The evaluation mode cannot change.' },
      });
      expect(screen.getByRole('combobox', { name: /Evaluation mode/ })).toBeDisabled();
      expect(screen.getByText('The evaluation mode cannot change.')).toBeInTheDocument();
    });
  });

  describe('After publish', () => {
    const editingTask = {
      id: 1,
      title: 'Edit Task',
      challenge_id: 1,
      folder_name: 'edit-task',
      files: [{ filename: 'labels.parquet', size_bytes: 2048, visibility: 'hidden' }],
      filesToDelete: [],
    };

    it('fixes the folder and public files and asks the admin for a reason', () => {
      renderTaskForm({ editingTask, isCreatingTask: false, published: true, isAdmin: true });
      expect(screen.getByRole('textbox', { name: /Workspace folder/ })).toBeDisabled();
      fireEvent.click(screen.getByText('Files'));
      expect(
        screen.getByText('The workspaces are published, so these files are fixed.'),
      ).toBeInTheDocument();
      expect(
        screen.getByTestId('fileuploader-hidden:-labels,-baseline-submission'),
      ).toBeInTheDocument();
      expect(
        screen.getByRole('textbox', { name: /Reason for changing hidden files/ }),
      ).toBeEnabled();
    });

    it('shows the jury the reason field disabled with a hint', () => {
      renderTaskForm({ editingTask, isCreatingTask: false, published: true, isAdmin: false });
      fireEvent.click(screen.getByText('Files'));
      expect(
        screen.queryByTestId('fileuploader-hidden:-labels,-baseline-submission'),
      ).not.toBeInTheDocument();
      expect(
        screen.getByRole('textbox', { name: /Reason for changing hidden files/ }),
      ).toBeDisabled();
      expect(
        screen.getAllByText(/Only an administrator can replace hidden files/).length,
      ).toBeGreaterThan(0);
    });
  });

  describe('Scoring lock', () => {
    const lockedTask = { id: 1, title: 'Task', challenge_id: 1, files: [], scoring_locked: true };

    it('explains the lock and disables the scoring fields', () => {
      renderTaskForm({ editingTask: lockedTask, isCreatingTask: false, isAdmin: true });
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByTestId('scoring-locked')).toBeInTheDocument();
      expect(screen.getByDisplayValue('30')).toBeDisabled();
    });

    it('leaves the scoring editable before the first competitor run', () => {
      renderTaskForm({
        editingTask: { ...lockedTask, scoring_locked: false },
        isCreatingTask: false,
        isAdmin: true,
      });
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.queryByTestId('scoring-locked')).not.toBeInTheDocument();
      expect(screen.getByDisplayValue('30')).toBeEnabled();
    });
  });

  describe('Emergency upload switch', () => {
    const fileTask = {
      id: 1,
      title: 'File task',
      challenge_id: 1,
      evaluation_mode: 'file',
      emergency_upload_enabled: false,
      submit_paths: ['workspace', 'upload'],
      files: [],
    };
    const fileForm = { ...defaultTaskForm, evaluation_mode: 'file' };

    it('is offered to the admin on a file task of a workspace round and reports the new value', () => {
      const onToggleEmergency = vi.fn();
      renderTaskForm({
        taskForm: fileForm,
        editingTask: fileTask,
        isCreatingTask: false,
        isAdmin: true,
        onToggleEmergency,
      });
      fireEvent.click(screen.getByLabelText('Allow the emergency upload (nanoColab outage)'));
      expect(onToggleEmergency).toHaveBeenCalledWith(true);
    });

    it('is offered on a notebook task while its stage uses workspaces', () => {
      renderTaskForm({
        editingTask: {
          ...fileTask,
          evaluation_mode: 'notebook',
          submit_paths: ['workspace', 'upload'],
        },
        isCreatingTask: false,
        isAdmin: true,
      });
      expect(screen.getByTestId('emergency-upload')).toBeInTheDocument();
    });

    it.each(['notebook', 'file'])(
      'is not offered on a %s task without workspaces, where uploads are the way in',
      (mode) => {
        renderTaskForm({
          editingTask: { ...fileTask, evaluation_mode: mode, submit_paths: ['upload'] },
          isCreatingTask: false,
          isAdmin: true,
        });
        expect(screen.queryByTestId('emergency-upload')).not.toBeInTheDocument();
      },
    );

    it('stays visible while still on without workspaces, so it can be turned off', () => {
      const onToggleEmergency = vi.fn();
      renderTaskForm({
        editingTask: { ...fileTask, emergency_upload_enabled: true, submit_paths: ['upload'] },
        isCreatingTask: false,
        isAdmin: true,
        onToggleEmergency,
      });
      expect(screen.getByText(/the switch has no effect/)).toBeInTheDocument();
      fireEvent.click(screen.getByLabelText('Allow the emergency upload (nanoColab outage)'));
      expect(onToggleEmergency).toHaveBeenCalledWith(false);
    });

    it('is not shown to the jury', () => {
      renderTaskForm({ taskForm: fileForm, editingTask: fileTask, isCreatingTask: false });
      expect(screen.queryByTestId('emergency-upload')).not.toBeInTheDocument();
    });
  });

  describe('General Tab (default)', () => {
    it('renders title input', () => {
      renderTaskForm();
      const titleInput = screen.getByRole('textbox', { name: /Task Title/ });
      expect(titleInput).toBeInTheDocument();
    });

    it('has no stage field while the competition has no stages', () => {
      renderTaskForm({ taskChallenge: { id: 1, stages: [] } });
      expect(screen.queryByRole('combobox', { name: /Competition Stage/ })).toBeNull();
    });

    it('requires one of the stages once the competition has any', () => {
      const stages = [
        { id: 7, stage_number: 1, title: 'Round 1' },
        { id: 8, stage_number: 2, title: 'Round 2' },
      ];
      renderTaskForm({ taskChallenge: { id: 1, timezone: 'UTC', stages } });
      const select = screen.getByRole('combobox', { name: /Competition Stage/ });
      expect(select).toHaveAttribute('aria-required', 'true');
      fireEvent.click(select);
      const options = screen.getAllByRole('option').map((option) => option.textContent);
      expect(options).toEqual([
        expect.stringContaining('Stage 1: Round 1'),
        expect.stringContaining('Stage 2: Round 2'),
      ]);
      expect(screen.queryByText(/Whole Competition/)).toBeNull();
    });

    it('renders description textarea', () => {
      renderTaskForm();
      const textarea = document.querySelector('textarea');
      expect(textarea).toBeInTheDocument();
      expect(screen.getByText('Task Description (Supports Markdown)')).toBeInTheDocument();
    });

    it('renders max submissions per period input', () => {
      renderTaskForm();
      expect(screen.getByText('Max Submissions limit')).toBeInTheDocument();
    });

    it('renders submission period hours input', () => {
      renderTaskForm();
      expect(screen.getByText('Submission limit period (Hours)')).toBeInTheDocument();
    });

    it('pre-fills values from initialData', () => {
      const taskForm = {
        ...defaultTaskForm,
        title: 'My Test Task',
        description: 'Test description content',
        max_submissions_per_period: '5',
        submission_period_hours: '24',
        stage_id: '1',
      };
      renderTaskForm({ taskForm, editingTask: { id: 1, title: 'My Test Task', challenge_id: 1 } });
      expect(screen.getByDisplayValue('My Test Task')).toBeInTheDocument();
      expect(screen.getByDisplayValue('Test description content')).toBeInTheDocument();
      expect(screen.getByDisplayValue('5')).toBeInTheDocument();
      expect(screen.getByDisplayValue('24')).toBeInTheDocument();
    });
  });

  describe('Tab Navigation', () => {
    it('renders all five tab buttons with correct labels', () => {
      renderTaskForm();
      expect(screen.getByText('General')).toBeInTheDocument();
      expect(screen.getByText('Evaluation')).toBeInTheDocument();
      expect(screen.getByText('Sandbox')).toBeInTheDocument();
      expect(screen.getByText('Environment')).toBeInTheDocument();
      expect(screen.getByText('Files')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /General/ })).toHaveAttribute(
        'aria-pressed',
        'true',
      );
      expect(screen.getByRole('button', { name: /Files/ })).toHaveAttribute(
        'aria-pressed',
        'false',
      );
    });

    it('switches to Evaluation tab when clicked', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByText('Column Definitions')).toBeInTheDocument();
      expect(screen.queryByLabelText('Task Title *')).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: /Evaluation/ })).toHaveAttribute(
        'aria-pressed',
        'true',
      );
    });

    it('switches to Sandbox tab when clicked', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Sandbox'));
      expect(screen.getByText('Resource Limits')).toBeInTheDocument();
    });

    it('switches to Environment tab when clicked', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Environment'));
      expect(
        screen.getByText(
          "Notebooks run in the Python environment of the task's stage, set in the competition setup.",
        ),
      ).toBeInTheDocument();
    });

    it('switches to Files tab when clicked', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Files'));
      expect(screen.getByText('Hidden: labels, baseline submission')).toBeInTheDocument();
    });
  });

  describe('Evaluation Tab', () => {
    it('renders column definitions section', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByText('Column Definitions')).toBeInTheDocument();
    });

    it('renders public eval split slider', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Evaluation'));
      const slider = screen.getByDisplayValue('30');
      expect(slider).toBeInTheDocument();
      expect(slider).toHaveAttribute('type', 'range');
    });

    it('adds a column when Add Column is clicked', () => {
      const setTaskForm = vi.fn();
      renderTaskForm({ setTaskForm });
      fireEvent.click(screen.getByText('Evaluation'));
      fireEvent.click(screen.getByText('Add Column'));

      expect(setTaskForm).toHaveBeenCalled();
      const call = setTaskForm.mock.calls[0][0];
      expect(call.metrics_config).toBeTruthy();
      const parsed = JSON.parse(call.metrics_config);
      expect(parsed._columns).toHaveLength(1);
      expect(parsed._columns[0]).toEqual({ name: '', type: 'string', desc: '' });
    });

    it('renders evaluation metrics section', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByText('Evaluation Metrics')).toBeInTheDocument();
      expect(screen.queryByText('Maximum metric limit reached.')).not.toBeInTheDocument();
    });

    it('warns in a notice once ten metrics are chosen', () => {
      const metrics = Object.fromEntries(
        Array.from({ length: 10 }, (_, i) => [`metric_${i}`, { weight: 0.1 }]),
      );
      renderTaskForm({ taskForm: { ...defaultTaskForm, metrics_config: JSON.stringify(metrics) } });
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByText('Maximum metric limit reached.')).toHaveClass('text-amber-300');
    });

    it('renders parquet preview when columns exist', () => {
      const taskForm = {
        ...defaultTaskForm,
        metrics_config: JSON.stringify({
          _columns: [{ name: 'id', type: 'string', desc: 'identifier' }],
        }),
      };
      renderTaskForm({ taskForm });
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByText('Parquet Format Preview')).toBeInTheDocument();
    });

    it('renders no columns placeholder when no columns defined', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Evaluation'));
      expect(
        screen.getByText(
          'No columns defined. Add columns to describe the expected parquet structure.',
        ),
      ).toBeInTheDocument();
    });

    it('renders metrics with weight, column selector, and parameters', () => {
      const taskForm = {
        ...defaultTaskForm,
        metrics_config: JSON.stringify({
          _columns: [{ name: 'label', type: 'string', desc: 'label' }],
          accuracy: {
            weight: 1.0,
            options: { column: 'label' },
          },
        }),
      };
      const availableMetrics = {
        accuracy: {},
      };
      renderTaskForm({ taskForm, availableMetrics });
      fireEvent.click(screen.getByText('Evaluation'));

      const metricCells = screen.getAllByText('accuracy');
      expect(metricCells.length).toBeGreaterThanOrEqual(1);
      const weightInput = screen.getByDisplayValue('1');
      expect(weightInput).toBeInTheDocument();
    });

    it('renders metric param options based on availableMetrics schema', () => {
      const taskForm = {
        ...defaultTaskForm,
        metrics_config: JSON.stringify({
          _columns: [{ name: 'label', type: 'string', desc: 'label' }],
          f1_score: {
            weight: 1.0,
            options: { column: 'label', average: 'macro' },
          },
        }),
      };
      const availableMetrics = {
        f1_score: {
          average: ['micro', 'macro', 'weighted'],
        },
      };
      renderTaskForm({ taskForm, availableMetrics });
      fireEvent.click(screen.getByText('Evaluation'));

      const metricCells = screen.getAllByText('f1 score');
      expect(metricCells.length).toBeGreaterThanOrEqual(1);
    });

    it('adds chrF with the default beta of 2, not the first choice', () => {
      const setTaskForm = vi.fn();
      const taskForm = {
        ...defaultTaskForm,
        metrics_config: JSON.stringify({ _columns: [{ name: 'text', type: 'string' }] }),
      };
      renderTaskForm({
        taskForm,
        setTaskForm,
        availableMetrics: { chrf: { beta: ['1', '2', '3'] } },
      });
      fireEvent.click(screen.getByText('Evaluation'));
      fireEvent.click(screen.getByRole('combobox', { name: 'Add Evaluation Metric...' }));
      fireEvent.click(screen.getByRole('option', { name: 'chrf' }));
      const parsed = JSON.parse(setTaskForm.mock.calls[0][0].metrics_config);
      expect(parsed.chrf.options.beta).toBe(2);
    });

    it('shows the default beta of 2 for a chrF metric stored without one', () => {
      const taskForm = {
        ...defaultTaskForm,
        metrics_config: JSON.stringify({
          _columns: [{ name: 'text', type: 'string' }],
          chrf: { weight: 1.0, options: { column: 'text' } },
        }),
      };
      renderTaskForm({ taskForm, availableMetrics: { chrf: { beta: ['1', '2', '3'] } } });
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByRole('combobox', { name: '2' })).toBeInTheDocument();
      expect(screen.queryByRole('combobox', { name: '1' })).toBeNull();
    });
  });

  describe('Sandbox Tab', () => {
    it('keeps only the time limit, with memory and GPU left to the stage', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Sandbox'));
      expect(screen.getByText('Override Timeout Limit (sec)')).toBeInTheDocument();
      expect(
        screen.getByText("Memory, CPU and GPU come from the stage's environment and compute"),
      ).toBeInTheDocument();
      expect(screen.queryByText(/RAM Limit|Requires GPU/)).not.toBeInTheDocument();
    });

    it('renders ban magic commands toggle', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Sandbox'));
      expect(
        screen.getByText('Ban Jupyter magic command symbols (!) or (%) (Score 0 if found)'),
      ).toBeInTheDocument();
    });

    it('renders banned imports input', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Sandbox'));
      expect(
        screen.getByText('Banned Libraries list (comma-separated, checked via AST imports)'),
      ).toBeInTheDocument();
    });

    it('renders whitelisted imports input', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Sandbox'));
      expect(
        screen.getByText('Whitelisted Libraries (comma-separated, always allowed)'),
      ).toBeInTheDocument();
    });
  });

  describe('Environment Tab', () => {
    it('has no image, system or Python package fields', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Environment'));
      expect(screen.queryByText(/Base Image|APT System Packages|PIP Packages/)).toBeNull();
    });

    it('renders the Hugging Face data section with its build hint', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Environment'));
      expect(screen.getByTestId('hf-data')).toHaveTextContent('Hugging Face data');
      expect(screen.getByText('How to build the ZIP')).toBeInTheDocument();
    });

    it('shows only the Hugging Face data on the environment tab of a file task', () => {
      renderTaskForm({ taskForm: { ...defaultTaskForm, evaluation_mode: 'file' } });
      fireEvent.click(screen.getByText('Environment'));
      expect(screen.getByTestId('hf-data')).toBeInTheDocument();
      expect(screen.queryByText(/Notebooks run in the Python environment/)).toBeNull();
      expect(screen.queryByText('Sandbox')).toBeNull();
    });

    it('shows problem codes banner when problem_codes is set', () => {
      const propsWithProblems = {
        taskForm: { ...defaultTaskForm, problem_codes: ['ERR_TASK_FILES_LOCKED'] },
      };
      renderTaskForm(propsWithProblems);
      fireEvent.click(screen.getByText('Environment'));
      expect(screen.getByText('Task Problems').closest('.text-amber-300')).not.toBeNull();
      expect(
        screen.getByText("The workspaces are published, so the task's public files are locked."),
      ).toBeInTheDocument();
    });

    it('fills the baseline mismatch with the stored id counts', () => {
      const fields = { detail: 'English', reason: 'row_count', rows: 3, ids: 2 };
      renderTaskForm({
        isCreatingTask: false,
        editingTask: {
          id: 't1',
          title: 'T',
          problem_codes: ['ERR_BASELINE_SUBMISSION_MISMATCH'],
          problem_fields: { ERR_BASELINE_SUBMISSION_MISMATCH: fields },
        },
      });
      expect(
        screen.getByText(/labels\.parquet: The file has 3 rows; the task has 2 ids\. Upload/),
      ).toBeInTheDocument();
    });

    it('prefers the readiness problems of the saved task', () => {
      renderTaskForm({
        isCreatingTask: false,
        editingTask: { id: 't1', title: 'T', problem_codes: ['ERR_TASK_FILES_LOCKED'] },
        taskForm: { ...defaultTaskForm, problem_codes: [] },
      });
      expect(screen.getByText('Task Problems')).toBeInTheDocument();
    });

    it('lists the uploads that run after a save', () => {
      renderTaskForm({
        uploadItems: [
          {
            id: 1,
            name: 'train.csv',
            size: 10,
            status: 'waiting',
            loaded: 0,
            startedAt: 0,
            error: null,
            retryAt: 0,
          },
        ],
      });
      expect(screen.getByTestId('upload-row-train.csv')).toHaveTextContent('Waiting');
    });
  });

  describe('Files Tab', () => {
    it('offers a public and a hidden drop zone', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Files'));
      expect(screen.getByTestId('fileuploader-students-get-these')).toBeInTheDocument();
      expect(
        screen.getByTestId('fileuploader-hidden:-labels,-baseline-submission'),
      ).toBeInTheDocument();
      const acceptElements = screen.getAllByTestId('fileuploader-accept');
      expect(acceptElements[0]).toHaveTextContent(
        '.parquet,.csv,.py,.txt,.json,.jsonl,.tsv,.pkl,.ipynb',
      );
      expect(acceptElements[1]).not.toHaveTextContent('.ipynb');
    });

    it('moves labels.parquet dropped among public files to the hidden list', () => {
      const setHiddenFiles = vi.fn();
      const setTaskFiles = vi.fn();
      const labels = { name: 'labels.parquet', size: 10 };
      const data = { name: 'data.csv', size: 10 };
      mockUploaderFiles = [labels, data];
      renderTaskForm({ setHiddenFiles, setTaskFiles });
      fireEvent.click(screen.getByText('Files'));
      const publicZone = screen.getByTestId('fileuploader-students-get-these');
      fireEvent.click(within(publicZone).getByTestId('fileuploader-onchange'));
      expect(setTaskFiles).toHaveBeenCalledWith([data]);
      const update = setHiddenFiles.mock.calls[0][0];
      expect(update([])).toEqual([labels]);
    });

    it('splits stored files by their visibility', () => {
      const editingTask = {
        id: 1,
        title: 'Edit Task',
        challenge_id: 1,
        files: [
          { filename: 'labels.parquet', size_bytes: 2048, visibility: 'hidden' },
          { filename: 'train.csv', size_bytes: 2048, visibility: 'public' },
        ],
        filesToDelete: [],
      };
      renderTaskForm({ editingTask, isCreatingTask: false });
      fireEvent.click(screen.getByText('Files'));
      expect(
        within(screen.getByTestId('hidden-files')).getByText('labels.parquet'),
      ).toBeInTheDocument();
      expect(within(screen.getByTestId('public-files')).getByText('train.csv')).toBeInTheDocument();
    });

    it('shows existing files from editingTask', () => {
      const editingTask = {
        id: 1,
        title: 'Edit Task',
        challenge_id: 1,
        files: [{ filename: 'labels.parquet', size_bytes: 2048 }],
        filesToDelete: [],
      };
      renderTaskForm({ editingTask, isCreatingTask: false });
      fireEvent.click(screen.getByText('Files'));
      expect(screen.getByTestId('existing-file-labels.parquet')).toBeInTheDocument();
      expect(screen.getByText('labels.parquet')).toBeInTheDocument();
    });
  });

  describe('Evaluator Section', () => {
    it('renders custom evaluator section in Evaluation tab', () => {
      renderTaskForm();
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByText('Custom Evaluator Script')).toBeInTheDocument();
    });

    it('shows existing evaluator file when editingTask has evaluator_script_path', () => {
      const editingTask = {
        id: 1,
        title: 'Edit Eval Task',
        challenge_id: 1,
        evaluator_script_path: '/path/to/evaluator.py',
        evaluator_metric_name: 'my_metric',
      };
      renderTaskForm({ editingTask, isCreatingTask: false });
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByText('evaluator.py')).toBeInTheDocument();
      expect(screen.getByText('my_metric')).toBeInTheDocument();
    });

    it('shows existing evaluator without metric name when none is set', () => {
      const editingTask = {
        id: 2,
        title: 'Edit Eval No Metric',
        challenge_id: 1,
        evaluator_script_path: '/path/to/eval.py',
        evaluator_metric_name: null,
      };
      renderTaskForm({ editingTask, isCreatingTask: false });
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByText('evaluator.py')).toBeInTheDocument();
    });

    it('shows script problems as an error and a missing metric key as a warning', async () => {
      const script = new File(
        ['METRIC_NAME = "balanced"\n\ndef evaluate(s, l):\n    return {"accuracy": 1.0}\n'],
        'evaluator.py',
      );
      renderTaskForm({ evaluatorScript: script });
      fireEvent.click(screen.getByText('Evaluation'));
      const missing = await screen.findByText('SUBMISSION_COLUMNS: missing or malformed');
      expect(missing.parentElement).toHaveClass('text-rose-400');
      expect(screen.getByText(/METRIC_NAME "balanced" not found/)).toHaveClass('text-amber-300');
    });

    it('shows upload area when no evaluator exists', () => {
      renderTaskForm({ isAdmin: true });
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByText('.py')).toBeInTheDocument();
    });

    it('hands a picked or dropped evaluator script to the form', () => {
      const setEvaluatorScript = vi.fn();
      const setEvaluatorDeleted = vi.fn();
      renderTaskForm({ setEvaluatorScript, setEvaluatorDeleted, isAdmin: true });
      fireEvent.click(screen.getByText('Evaluation'));

      const input = screen.getByLabelText(/Click to upload evaluator script/);
      expect(input).toHaveAttribute('accept', '.py');
      const picked = new File(['def evaluate(): pass'], 'picked.py', { type: 'text/x-python' });
      fireEvent.change(input, { target: { files: [picked] } });
      expect(setEvaluatorScript).toHaveBeenLastCalledWith(picked);
      expect(setEvaluatorDeleted).toHaveBeenLastCalledWith(false);

      const dropped = new File(['def evaluate(): pass'], 'dropped.py', { type: 'text/x-python' });
      fireEvent.drop(input.closest('label'), {
        dataTransfer: { files: [dropped], types: ['Files'] },
      });
      expect(setEvaluatorScript).toHaveBeenLastCalledWith(dropped);
    });

    it('existing evaluator has a remove button', () => {
      const editingTask = {
        id: 1,
        title: 'Edit Eval Task',
        challenge_id: 1,
        evaluator_script_path: '/path/to/evaluator.py',
        evaluator_metric_name: 'my_metric',
      };
      renderTaskForm({ editingTask, isCreatingTask: false, isAdmin: true });
      fireEvent.click(screen.getByText('Evaluation'));
      expect(screen.getByText('evaluator.py')).toBeInTheDocument();
      expect(screen.getByTestId('icon-x')).toBeInTheDocument();
    });

    it('leaves the evaluator to admins, since it runs on the server', () => {
      const editingTask = {
        id: 1,
        title: 'Edit Eval Task',
        challenge_id: 1,
        evaluator_script_path: '/path/to/evaluator.py',
      };
      renderTaskForm({ editingTask, isCreatingTask: false, isAdmin: false });
      fireEvent.click(screen.getByText('Evaluation'));
      expect(
        screen.getByText(
          'Only an administrator can upload, replace or remove the evaluator: it runs on the server.',
        ),
      ).toBeInTheDocument();
      expect(screen.queryByTestId('icon-x')).not.toBeInTheDocument();
      expect(screen.queryByLabelText(/Click to upload evaluator script/)).toBeNull();
    });

    it('opens the evaluation tab on a failed self-test and shows why', () => {
      const { rerender } = renderTaskForm({ isAdmin: true });
      rerender(
        <TaskForm
          {...defaultProps}
          isAdmin
          errors={{ evaluator_script: 'The evaluator failed its self-test: it timed out.' }}
        />,
      );
      expect(screen.getByRole('alert')).toHaveTextContent(
        'The evaluator failed its self-test: it timed out.',
      );
    });
  });

  it('switches tabs when rendered without an errors prop', () => {
    const withoutErrors = { ...defaultProps };
    delete withoutErrors.errors;
    render(<TaskForm {...withoutErrors} />);
    fireEvent.click(screen.getByRole('button', { name: /Sandbox/ }));
    expect(screen.getByRole('button', { name: /Sandbox/ })).toHaveAttribute('aria-pressed', 'true');
  });

  describe('Form Submission', () => {
    it('calls handleSaveCreateTask with correct form data on save when creating', () => {
      const handleSaveCreateTask = vi.fn((e) => e.preventDefault());
      renderTaskForm({ handleSaveCreateTask });

      const form = document.querySelector('form');
      fireEvent.submit(form);

      expect(handleSaveCreateTask).toHaveBeenCalledOnce();
    });

    it('calls handleSaveUpdateTask with correct form data on save when updating', () => {
      const handleSaveUpdateTask = vi.fn((e) => e.preventDefault());
      renderTaskForm({
        handleSaveUpdateTask,
        isCreatingTask: false,
        editingTask: { id: 1, title: 'Test', challenge_id: 1 },
      });

      const form = document.querySelector('form');
      fireEvent.submit(form);

      expect(handleSaveUpdateTask).toHaveBeenCalledOnce();
    });

    it('submit button keeps its label, busy and disabled, while saving', () => {
      renderTaskForm({ savingTask: true });
      const submit = screen.getByRole('button', { name: 'Create Task' });
      expect(submit).toHaveAttribute('aria-busy', 'true');
      expect(submit).toBeDisabled();
      expect(screen.queryByText('Loading...')).not.toBeInTheDocument();
    });

    it('submit button shows create text when creating', () => {
      renderTaskForm();
      expect(screen.getByText('Create Task')).toBeInTheDocument();
    });

    it('submit button shows save text when editing', () => {
      renderTaskForm({
        isCreatingTask: false,
        editingTask: { id: 1, title: 'Test', challenge_id: 1 },
      });
      expect(screen.getByText('Save Changes')).toBeInTheDocument();
    });

    it('cancel button calls onClose', async () => {
      const onClose = vi.fn();
      renderTaskForm({ onClose, isCreatingTask: true });
      fireEvent.click(screen.getByText('Cancel'));
      await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
      expect(mockConfirm).not.toHaveBeenCalled();
    });

    it('back button calls onClose', async () => {
      const onClose = vi.fn();
      renderTaskForm({ onClose });
      fireEvent.click(screen.getByRole('button', { name: /Back/ }));
      await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
    });

    it('asks before closing with unsaved changes and stays open when kept', async () => {
      mockConfirm.mockResolvedValue(false);
      const onClose = vi.fn();
      renderTaskForm({ onClose, dirty: true });
      fireEvent.click(screen.getByText('Cancel'));
      await waitFor(() => expect(mockConfirm).toHaveBeenCalledOnce());
      expect(onClose).not.toHaveBeenCalled();
    });
  });

  describe('Field errors', () => {
    it('shows an error message under its field', () => {
      renderTaskForm({ errors: { title: 'Title is required.' } });
      expect(screen.getByText('Title is required.')).toBeInTheDocument();
      expect(screen.getByRole('textbox', { name: /Task Title/ })).toHaveAttribute(
        'aria-invalid',
        'true',
      );
    });

    it('opens the tab of the first error when new errors arrive', () => {
      const { rerender } = renderTaskForm();
      expect(screen.getByRole('textbox', { name: /Task Title/ })).toBeInTheDocument();
      rerender(<TaskForm {...defaultProps} errors={{ files: 'Invalid file name.' }} />);
      expect(screen.getByRole('button', { name: /Files/ })).toHaveAttribute('aria-pressed', 'true');
      expect(screen.getByTestId('public-files')).toBeInTheDocument();
    });

    it('opens the earliest tab when errors span several tabs', () => {
      const { rerender } = renderTaskForm();
      fireEvent.click(screen.getByText('Files'));
      rerender(
        <TaskForm
          {...defaultProps}
          errors={{ files: 'Invalid file name.', title: 'Title is required.' }}
        />,
      );
      expect(screen.getByRole('button', { name: /General/ })).toHaveAttribute(
        'aria-pressed',
        'true',
      );
      expect(screen.getByText('Title is required.')).toBeInTheDocument();
    });
  });
});
