import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import { useAuth } from '../../../AuthContext';
import { useApp } from '../../../context/AppContext';
import { useAdminChallengesQuery } from '../../../hooks/useAdminChallengesQuery';
import ChallengeList from '../ChallengeList';

vi.mock('../../../AuthContext', () => ({
  useAuth: vi.fn(),
}));

vi.mock('../../../context/AppContext', () => ({
  useApp: vi.fn(),
}));

vi.mock('../../../hooks/useAdminChallengesQuery', () => ({
  useAdminChallengesQuery: vi.fn(),
}));

const { mockUpdateChallenge, mockImportChallenge, mockArchiveToggle } = vi.hoisted(() => ({
  mockUpdateChallenge: vi.fn(),
  mockImportChallenge: vi.fn(),
  mockArchiveToggle: vi.fn(),
}));

vi.mock('../../../hooks/useChallengeMutations', () => {
  const mutation = () => ({ mutateAsync: vi.fn(), isPending: false });
  return {
    useUpdateChallenge: () => ({ mutateAsync: mockUpdateChallenge, isPending: false }),
    useDeleteChallenge: mutation,
    useFinalizeChallenge: mutation,
    useToggleRevealChallenge: mutation,
    useArchiveToggle: () => ({ mutateAsync: mockArchiveToggle, isPending: false }),
    useExportChallenge: mutation,
    useImportChallenge: () => ({ mutateAsync: mockImportChallenge, isPending: false }),
  };
});

const { mockCreateStage, mockUpdateStage, mockDeleteStage, mockFinalizeStage, mockExtendEnd } =
  vi.hoisted(() => ({
    mockCreateStage: vi.fn(),
    mockUpdateStage: vi.fn(),
    mockDeleteStage: vi.fn(),
    mockFinalizeStage: vi.fn(),
    mockExtendEnd: vi.fn(),
  }));

// Toasts are spied on, while confirm stays the provider's dialog
const { mockShowToast } = vi.hoisted(() => ({ mockShowToast: vi.fn() }));
vi.mock('../../../context/NotificationsContext', async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useNotifications: () => ({ ...actual.useNotifications(), showToast: mockShowToast }),
  };
});

vi.mock('../../../hooks/useStageMutations', () => {
  const mutation = () => ({ mutateAsync: vi.fn(), isPending: false });
  return {
    useCreateStage: () => ({ mutateAsync: mockCreateStage, isPending: false }),
    useUpdateStage: () => ({ mutateAsync: mockUpdateStage, isPending: false }),
    useDeleteStage: () => ({ mutateAsync: mockDeleteStage, isPending: false }),
    useFinalizeStage: () => ({ mutateAsync: mockFinalizeStage, isPending: false }),
    useToggleRevealStage: mutation,
    useExtendEnd: () => ({ mutateAsync: mockExtendEnd, isPending: false }),
  };
});

vi.mock('../../../hooks/useTaskMutations', () => ({
  useDeleteTask: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock('../../../services/ApiService', () => ({
  default: { fetch: vi.fn(), get: vi.fn() },
}));

const catalogState = vi.hoisted(() => ({ isError: false, error: null, data: { available: true } }));
const listState = vi.hoisted(() => ({
  environments: [],
  setting_locked: false,
  environment_locked: false,
}));
const listQuery = vi.hoisted(() => ({ failed: false, refetch: () => {} }));
const resetCatalog = () => {
  Object.assign(catalogState, { isError: false, error: null, data: { available: true } });
  Object.assign(listState, { environments: [], setting_locked: false, environment_locked: false });
  listQuery.failed = false;
};
vi.mock('../../../hooks/useEnvironmentQuery', async (importOriginal) => ({
  ...(await importOriginal()),
  useWorkspaceCatalogQuery: () => catalogState,
  useEnvironmentListQuery: () =>
    listQuery.failed
      ? { data: undefined, isError: true, refetch: listQuery.refetch }
      : { data: listState, isError: false },
}));

vi.mock('../WorkspaceSettingsSection', () => ({
  default: ({
    draft,
    onChange,
    errors,
    reveal,
    hasStages,
    settingLocked,
    environmentLocked,
    listFailed,
    differences,
  }) => (
    <div
      data-testid="workspace-settings"
      data-draft={JSON.stringify(draft)}
      data-errors={JSON.stringify(errors)}
      data-differences={JSON.stringify(differences)}
      data-reveal={String(reveal)}
      data-has-stages={String(hasStages)}
      data-locked={String(settingLocked)}
      data-environment-locked={String(environmentLocked)}
      data-list-failed={String(listFailed)}
    >
      <button type="button" onClick={() => onChange({ ...draft, workspace_gib: 30 })}>
        resize work space
      </button>
    </div>
  ),
}));

vi.mock('../WorkspacesPanel', () => ({
  default: ({ challenge, readOnly, onClose, onEditSettings }) => (
    <div
      data-testid="workspaces-panel"
      data-challenge={challenge.id}
      data-readonly={String(readOnly)}
    >
      <button type="button" onClick={onClose}>
        close workspaces
      </button>
      <button type="button" onClick={onEditSettings}>
        edit workspace settings
      </button>
    </div>
  ),
}));

vi.mock('../../../services/ChallengeService', () => ({
  default: { downloadAuditLogs: vi.fn() },
}));

// A finalised, ended challenge with one task and one finalised stage shows every action
const challenge = {
  id: 'c1',
  title: 'Challenge A',
  description: 'Desc',
  start_time: '2026-01-01T00:00:00Z',
  end_time: '2026-02-01T00:00:00Z',
  timezone: 'UTC',
  scores_finalized: true,
  reveal_results: false,
  is_archived: false,
  window: { state: 'closed', results: 'final' },
  tasks: [{ id: 't1', title: 'Task 1', public_eval_percentage: 30 }],
  stages: [
    {
      id: 's1',
      title: 'Stage 1',
      stage_number: 1,
      start_time: '2026-01-01T00:00:00Z',
      end_time: '2026-01-15T00:00:00Z',
      is_finalized: true,
      reveal_results: false,
      window: { state: 'closed', results: 'final' },
    },
  ],
};

function renderAs(role) {
  useAuth.mockReturnValue({ currentUser: { id: 1, role } });
  renderWithProviders(<ChallengeList onAddTask={vi.fn()} onEditTask={vi.fn()} />);
  // The competition header holds the title and the challenge-level actions
  const header = screen.getByRole('heading', { name: /Challenge A/ }).parentElement.parentElement;
  const taskRow = screen.getByText('Task 1').closest('.rounded-xl');
  const stageRow = screen.getByText(/Stage 1/).closest('.rounded-xl');
  return { header, taskRow, stageRow };
}

describe('ChallengeList role-based actions', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetCatalog();
    useApp.mockReturnValue({
      showToast: vi.fn(),
      confirm: vi.fn(),
      selectedChallenge: challenge,
    });
    useAdminChallengesQuery.mockReturnValue({
      data: { items: [challenge], total: 1, pages: 1 },
    });
  });

  it('hides import, edit, delete and the audit download from the jury', () => {
    const { header, taskRow, stageRow } = renderAs('jury');

    // Admin-only routes: POST /challenges/import, PUT and DELETE /challenges/<id>,
    // GET /challenges/<id>/audit-logs/download
    expect(screen.queryByLabelText('Import Challenge')).not.toBeInTheDocument();
    expect(within(header).queryByRole('button', { name: 'Edit' })).not.toBeInTheDocument();
    expect(within(header).queryByRole('button', { name: 'Delete' })).not.toBeInTheDocument();
    expect(within(header).queryByRole('button', { name: 'Audits (JSON)' })).not.toBeInTheDocument();

    // Routes the jury may call stay visible
    for (const name of ['Archive', 'Scores (CSV)', 'Submissions (ZIP)', 'Reveal', 'Export']) {
      expect(within(header).getByRole('button', { name })).toBeInTheDocument();
    }
    expect(screen.getAllByRole('button', { name: 'Add Task' })).toHaveLength(2);
    expect(within(taskRow).getByRole('button', { name: 'Edit Config' })).toBeInTheDocument();
    expect(within(taskRow).getByRole('button', { name: 'Delete' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add Stage' })).toBeInTheDocument();
    for (const name of ['Edit', 'Reveal', 'Download', 'Delete']) {
      expect(within(stageRow).getByRole('button', { name })).toBeInTheDocument();
    }
  });

  it("lists a task's problems in a warning notice once its warning is opened", () => {
    const task = { ...challenge.tasks[0], problem_codes: ['ERR_TASK_LABELS_MISSING'] };
    useAdminChallengesQuery.mockReturnValue({
      data: { items: [{ ...challenge, tasks: [task] }], total: 1, pages: 1 },
    });
    renderAs('admin');

    fireEvent.click(screen.getByRole('button', { name: 'Task Problems' }));
    const problem = screen.getByText('The task has no labels.parquet.');
    expect(problem.parentElement).toHaveClass('text-amber-300');
  });

  it.each([
    [true, 'Competition archived.'],
    [false, 'Competition restored.'],
  ])('confirms the archive toggle in its own words (archived: %s)', async (archived, text) => {
    const showToast = vi.fn();
    useApp.mockReturnValue({ showToast, confirm: vi.fn(), selectedChallenge: challenge });
    mockArchiveToggle.mockResolvedValue({
      ok: true,
      data: { message: 'Server English', challenge: { ...challenge, is_archived: archived } },
    });
    const { header } = renderAs('admin');

    fireEvent.click(within(header).getByRole('button', { name: 'Archive' }));
    await waitFor(() => expect(showToast).toHaveBeenCalledWith(text));
  });

  it('imports the picked challenge file', async () => {
    mockImportChallenge.mockResolvedValue({ ok: true, data: {} });
    renderAs('admin');

    const input = screen.getByLabelText('Import Challenge');
    expect(input).toHaveAttribute('accept', '.json,.zip');
    const file = new File(['{}'], 'challenge.json', { type: 'application/json' });
    fireEvent.change(input, { target: { files: [file] } });

    await waitFor(() => expect(mockImportChallenge).toHaveBeenCalledTimes(1));
    expect(mockImportChallenge.mock.calls[0][0].get('file')).toBe(file);
  });

  it('shows the admin every challenge action', () => {
    const { header, taskRow, stageRow } = renderAs('admin');

    expect(screen.getByLabelText('Import Challenge')).toHaveAttribute('type', 'file');
    for (const name of [
      'Edit',
      'Archive',
      'Scores (CSV)',
      'Submissions (ZIP)',
      'Audits (JSON)',
      'Reveal',
      'Export',
      'Delete',
    ]) {
      expect(within(header).getByRole('button', { name })).toBeInTheDocument();
    }
    expect(within(taskRow).getByRole('button', { name: 'Edit Config' })).toBeInTheDocument();
    expect(within(taskRow).getByRole('button', { name: 'Delete' })).toBeInTheDocument();
    expect(within(stageRow).getByRole('button', { name: 'Edit' })).toBeInTheDocument();
    expect(within(stageRow).getByRole('button', { name: 'Delete' })).toBeInTheDocument();
  });

  describe('finalize buttons (jury-only routes)', () => {
    // Ended, with an ended stage, nothing finalised yet: Finalize is due for both
    const closed = { state: 'closed', results: 'pending' };
    const pending = {
      ...challenge,
      scores_finalized: false,
      window: closed,
      stages: [{ ...challenge.stages[0], is_finalized: false, window: closed }],
    };

    beforeEach(() => {
      useAdminChallengesQuery.mockReturnValue({
        data: { items: [pending], total: 1, pages: 1 },
      });
    });

    it('shows the jury the stage and challenge Finalize buttons', () => {
      const { header, stageRow } = renderAs('jury');
      expect(within(header).getByRole('button', { name: 'Finalize' })).toBeInTheDocument();
      expect(within(stageRow).getByRole('button', { name: 'Finalize' })).toBeInTheDocument();
    });

    it('hides both Finalize buttons from the admin', () => {
      renderAs('admin');
      expect(screen.queryByRole('button', { name: 'Finalize' })).not.toBeInTheDocument();
    });

    it('finalizes a stage from a dialog shown over the list', async () => {
      mockFinalizeStage.mockResolvedValue({ ok: true });
      const { stageRow } = renderAs('jury');
      fireEvent.click(within(stageRow).getByRole('button', { name: 'Finalize' }));
      const dialog = await screen.findByRole('dialog');
      expect(within(dialog).getByText(/Stage 1/)).toBeInTheDocument();
      expect(screen.getByText('Task 1')).toBeInTheDocument();

      fireEvent.click(within(dialog).getByRole('checkbox'));
      fireEvent.submit(dialog.querySelector('form'));
      await waitFor(() => expect(mockFinalizeStage).toHaveBeenCalledTimes(1));
      expect(mockFinalizeStage).toHaveBeenCalledWith({
        challengeId: 'c1',
        stageId: 's1',
        reveal_results: false,
      });
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      // Extending inside the stage form never saves the form
      expect(mockUpdateStage).not.toHaveBeenCalled();
    });

    it('closes the competition finalize dialog on Cancel', async () => {
      // The competition is finalized only after all its stages
      useAdminChallengesQuery.mockReturnValue({
        data: { items: [{ ...challenge, scores_finalized: false }], total: 1, pages: 1 },
      });
      const { header } = renderAs('jury');
      fireEvent.click(within(header).getByRole('button', { name: 'Finalize' }));
      const dialog = await screen.findByRole('dialog');
      expect(within(dialog).getByText(/Challenge A/)).toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(screen.getByText('Task 1')).toBeInTheDocument();
    });
  });

  describe('student workspaces', () => {
    const setting = {
      enabled: true,
      auto_publish: false,
      python_version: '3.12',
      requirements: 'pandas==2.3.3',
      profile_id: 'cpu-compact',
      cpu_cores: 2,
      memory_gib: 8,
      gpu_type: null,
      workspace_gib: 10,
      archive_until: null,
      test_stage_differences: [{ stage_title: 'Stage 1', differs: ['packages'] }],
    };
    const withWorkspaces = { ...challenge, workspace: setting };

    // The jsdom time zone list may lack UTC, so submit past the browser's required check
    const saveCompetition = () =>
      fireEvent.submit(screen.getByRole('button', { name: 'Save Changes' }).closest('form'));

    function renderWith(role, item = withWorkspaces) {
      useApp.mockReturnValue({ showToast: vi.fn(), confirm: vi.fn(), selectedChallenge: item });
      useAdminChallengesQuery.mockReturnValue({ data: { items: [item], total: 1, pages: 1 } });
      return renderAs(role);
    }

    it.each([
      ['admin', 'false'],
      ['jury', 'true'],
    ])('opens the Workspaces view from the card for the %s', (role, readOnly) => {
      const { header } = renderWith(role);
      fireEvent.click(within(header).getByRole('button', { name: 'Workspaces' }));
      const panel = screen.getByTestId('workspaces-panel');
      expect(panel).toHaveAttribute('data-challenge', 'c1');
      expect(panel).toHaveAttribute('data-readonly', readOnly);
      fireEvent.click(screen.getByRole('button', { name: 'close workspaces' }));
      expect(screen.queryByTestId('workspaces-panel')).not.toBeInTheDocument();
    });

    it('goes from the Workspaces view to the competition form', () => {
      const { header } = renderWith('admin');
      fireEvent.click(within(header).getByRole('button', { name: 'Workspaces' }));
      fireEvent.click(screen.getByRole('button', { name: 'edit workspace settings' }));
      expect(screen.queryByTestId('workspaces-panel')).not.toBeInTheDocument();
      // Edit settings lands on the workspace section, not the form's first field
      const section = screen.getByTestId('workspace-settings');
      expect(section).toHaveAttribute('data-reveal', 'true');
      expect(section).toHaveAttribute('data-has-stages', 'true');
      expect(section).toHaveAttribute('data-locked', 'false');
      expect(screen.getByRole('textbox', { name: /Title/i })).not.toHaveFocus();
    });

    it('locks the environment fields when every environment is frozen', () => {
      listState.environment_locked = true;
      const { header } = renderWith('admin');
      fireEvent.click(within(header).getByRole('button', { name: 'Edit' }));
      const section = screen.getByTestId('workspace-settings');
      expect(section).toHaveAttribute('data-environment-locked', 'true');
      expect(section).toHaveAttribute('data-locked', 'false');
    });

    it('keeps the setting locked and says so when the environment list fails', () => {
      listQuery.failed = true;
      const { header } = renderWith('admin');
      fireEvent.click(within(header).getByRole('button', { name: 'Edit' }));
      const section = screen.getByTestId('workspace-settings');
      expect(section).toHaveAttribute('data-locked', 'null');
      expect(section).toHaveAttribute('data-environment-locked', 'null');
      expect(section).toHaveAttribute('data-list-failed', 'true');
    });

    it('opens the plain Edit form at its first field', () => {
      const { header } = renderWith('admin');
      fireEvent.click(within(header).getByRole('button', { name: 'Edit' }));
      expect(screen.getByTestId('workspace-settings')).toHaveAttribute('data-reveal', 'false');
      expect(screen.getByRole('textbox', { name: /Title/i })).toHaveFocus();
    });

    it('offers no Workspaces view before a setting exists', () => {
      const { header } = renderWith('admin', challenge);
      expect(within(header).queryByRole('button', { name: 'Workspaces' })).not.toBeInTheDocument();
    });

    it('edits the setting in the competition form and saves it with the form', async () => {
      mockUpdateChallenge.mockResolvedValue({ ok: true });
      const { header } = renderWith('admin');
      fireEvent.click(within(header).getByRole('button', { name: 'Edit' }));
      const section = screen.getByTestId('workspace-settings');
      expect(JSON.parse(section.getAttribute('data-draft'))).toMatchObject({
        enabled: true,
        python_version: '3.12',
        requirements: 'pandas==2.3.3',
        profile_id: 'cpu-compact',
        gpu_type: '',
        workspace_gib: 10,
      });
      // The section warns about the test stage with what the API computed
      expect(JSON.parse(section.getAttribute('data-differences'))).toEqual([
        { stage_title: 'Stage 1', differs: ['packages'] },
      ]);
      fireEvent.click(screen.getByRole('button', { name: 'resize work space' }));
      saveCompetition();
      await waitFor(() => expect(mockUpdateChallenge).toHaveBeenCalledTimes(1));
      const body = mockUpdateChallenge.mock.calls[0][0];
      expect(body.workspace).toEqual({
        enabled: true,
        python_version: '3.12',
        requirements: 'pandas==2.3.3',
        profile_id: 'cpu-compact',
        gpu_type: null,
        workspace_gib: 30,
        auto_publish: false,
        archive_until: null,
      });
      expect(body).not.toHaveProperty('ram_limit_mb');
      expect(body).not.toHaveProperty('gpu_required');
    });

    it('shows a refused value under its field and keeps the form open', async () => {
      mockUpdateChallenge.mockRejectedValue({
        code: 'ERR_INVALID_WORKSPACE_PROFILE',
        error: 'Machine must be one of: CPU Compact, CPU Standard.',
        field: 'workspace.profile_id',
        allowed: 'CPU Compact, CPU Standard',
      });
      const { header } = renderWith('admin');
      fireEvent.click(within(header).getByRole('button', { name: 'Edit' }));
      saveCompetition();
      await waitFor(() =>
        expect(screen.getByTestId('workspace-settings')).toHaveAttribute(
          'data-errors',
          JSON.stringify({ profile_id: 'Machine must be one of: CPU Compact, CPU Standard.' }),
        ),
      );
    });

    it('sends no workspace section when the platform has no workspaces', async () => {
      catalogState.data = { available: false, python_versions: [], profiles: [], gpu_types: [] };
      mockUpdateChallenge.mockResolvedValue({ ok: true });
      const { header } = renderWith('admin');
      fireEvent.click(within(header).getByRole('button', { name: 'Edit' }));
      saveCompetition();
      await waitFor(() => expect(mockUpdateChallenge).toHaveBeenCalledTimes(1));
      expect(mockUpdateChallenge.mock.calls[0][0]).not.toHaveProperty('workspace');
    });

    it('keeps the stage form to stage fields and points to the competition setting', async () => {
      const { stageRow } = renderWith('admin');
      fireEvent.click(within(stageRow).getByRole('button', { name: 'Edit' }));
      expect(await screen.findByText(/Workspaces use the competition's settings/)).toBeVisible();
      // The stage form replaces the list
      expect(screen.getByTestId('stage-form')).toBeInTheDocument();
      expect(screen.queryByText('Task 1')).not.toBeInTheDocument();
      expect(screen.queryByTestId('workspace-settings')).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Edit workspace settings' }));
      expect(await screen.findByTestId('workspace-settings')).toHaveAttribute(
        'data-reveal',
        'true',
      );
      expect(screen.queryByLabelText(/Stage Title/i)).not.toBeInTheDocument();
    });

    it('asks before leaving an edited stage form for the competition settings', async () => {
      const { stageRow } = renderWith('admin');
      fireEvent.click(within(stageRow).getByRole('button', { name: 'Edit' }));
      fireEvent.change(await screen.findByLabelText(/Stage Title/i), {
        target: { value: 'Renamed stage' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Edit workspace settings' }));
      fireEvent.click(await screen.findByRole('button', { name: 'Keep editing' }));
      await waitFor(() =>
        expect(screen.queryByText('Discard unsaved changes?')).not.toBeInTheDocument(),
      );
      expect(screen.getByTestId('stage-form')).toBeInTheDocument();
      expect(screen.queryByTestId('workspace-settings')).not.toBeInTheDocument();
    });

    it('closes the stage form without asking anything', async () => {
      const confirm = vi.fn();
      useApp.mockReturnValue({ showToast: vi.fn(), confirm, selectedChallenge: withWorkspaces });
      useAdminChallengesQuery.mockReturnValue({
        data: { items: [withWorkspaces], total: 1, pages: 1 },
      });
      const { stageRow } = renderAs('admin');
      fireEvent.click(within(stageRow).getByRole('button', { name: 'Edit' }));
      fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }));
      await waitFor(() => expect(screen.queryByTestId('stage-form')).not.toBeInTheDocument());
      expect(screen.queryByText(/use the competition's settings/)).not.toBeInTheDocument();
      expect(screen.queryByText('Discard unsaved changes?')).not.toBeInTheDocument();
      expect(screen.getByText('Task 1')).toBeInTheDocument();
      expect(confirm).not.toHaveBeenCalled();
    });

    it('asks before discarding a typed stage title on Cancel', async () => {
      const { stageRow } = renderWith('admin');
      fireEvent.click(within(stageRow).getByRole('button', { name: 'Edit' }));
      fireEvent.change(await screen.findByLabelText(/Stage Title/i), {
        target: { value: 'Renamed stage' },
      });

      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
      expect(await screen.findByText('Discard unsaved changes?')).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Keep editing' }));
      await waitFor(() =>
        expect(screen.queryByText('Discard unsaved changes?')).not.toBeInTheDocument(),
      );
      expect(screen.getByTestId('stage-form')).toBeInTheDocument();
      expect(screen.getByLabelText(/Stage Title/i)).toHaveValue('Renamed stage');

      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
      fireEvent.click(await screen.findByRole('button', { name: 'Discard changes' }));
      await waitFor(() => expect(screen.queryByTestId('stage-form')).not.toBeInTheDocument());
      expect(screen.getByText('Task 1')).toBeInTheDocument();
      expect(mockUpdateStage).not.toHaveBeenCalled();
    });
  });

  describe('stage environment and compute', () => {
    const withSetting = {
      ...challenge,
      workspace: { enabled: false, python_version: '3.12', profile_id: 'cpu-compact' },
    };
    const row = {
      id: 'e1',
      challenge_id: 'c1',
      stage_id: 's1',
      stage_title: 'Stage 1',
      follows_default: true,
      published_at: null,
      python_version: '3.12',
      requirements: 'pandas==2.3.3',
      profile_id: 'cpu-compact',
      compute_kind: 'CPU',
      cpu_cores: 2,
      memory_gib: 8,
      gpu_type: null,
      build: { state: 'READY', error_code: null, error: null, digest: 'sha256:abc' },
    };

    async function openStage(role = 'admin', environments = [row]) {
      catalogState.data = {
        available: true,
        python_versions: [{ version: '3.12', python: '3.12.16', name: 'Python', default: true }],
        profiles: [{ id: 'cpu-compact', name: 'CPU Compact', cpu_cores: 2, memory_gib: 8 }],
        gpu_types: [],
      };
      listState.environments = environments;
      useApp.mockReturnValue({
        showToast: vi.fn(),
        confirm: vi.fn(),
        selectedChallenge: withSetting,
      });
      useAdminChallengesQuery.mockReturnValue({
        data: { items: [withSetting], total: 1, pages: 1 },
      });
      const { stageRow } = renderAs(role);
      fireEvent.click(within(stageRow).getByRole('button', { name: 'Edit' }));
      await screen.findByTestId('stage-form');
    }

    it('starts from the stage row and sends nothing while it is unchanged', async () => {
      mockUpdateStage.mockResolvedValue({ ok: true });
      await openStage();
      const section = screen.getByTestId('stage-environment');
      const toggle = within(section).getByLabelText(
        "Use the competition's environment and compute",
      );
      expect(toggle).toBeChecked();
      expect(within(section).queryByLabelText(/Requirements/)).not.toBeInTheDocument();
      expect(within(section).getByText('Built')).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
      await waitFor(() => expect(mockUpdateStage).toHaveBeenCalledTimes(1));
      expect(mockUpdateStage.mock.calls[0][0]).not.toHaveProperty('environment');
    });

    it("gives the stage its own environment, prefilled from the competition's", async () => {
      mockUpdateStage.mockResolvedValue({ ok: true });
      await openStage();
      const section = screen.getByTestId('stage-environment');
      fireEvent.click(
        within(section).getByLabelText("Use the competition's environment and compute"),
      );
      const requirements = within(section).getByLabelText(/Requirements/);
      expect(requirements).toHaveValue('pandas==2.3.3');
      fireEvent.change(requirements, { target: { value: 'pandas==2.3.3\npyarrow==21.0.0' } });
      fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
      await waitFor(() => expect(mockUpdateStage).toHaveBeenCalledTimes(1));
      expect(mockUpdateStage.mock.calls[0][0].environment).toEqual({
        use_default: false,
        python_version: '3.12',
        requirements: 'pandas==2.3.3\npyarrow==21.0.0',
        profile_id: 'cpu-compact',
        gpu_type: null,
      });
    });

    it('asks before discarding a changed environment', async () => {
      await openStage();
      fireEvent.click(screen.getByLabelText("Use the competition's environment and compute"));
      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
      expect(await screen.findByText('Discard unsaved changes?')).toBeInTheDocument();
    });

    it('shows refused requirements under their field', async () => {
      mockUpdateStage.mockRejectedValue({
        code: 'ERR_ENVIRONMENT_REQUIREMENTS_INVALID',
        error: 'The Python requirements cannot be installed.',
        field: 'environment.requirements',
        reason: 'not_found',
        detail: 'Because pandaz was not found in the package registry ...',
        package: 'pandaz',
      });
      await openStage();
      const section = screen.getByTestId('stage-environment');
      fireEvent.click(
        within(section).getByLabelText("Use the competition's environment and compute"),
      );
      fireEvent.change(within(section).getByLabelText(/Requirements/), {
        target: { value: 'pandaz==1.0' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
      expect(
        await within(section).findByText(
          'The Python requirements cannot be installed: pandaz is not on PyPI.',
        ),
      ).toBeInTheDocument();
      expect(within(section).getByLabelText(/Requirements/)).toHaveAttribute(
        'aria-invalid',
        'true',
      );
      expect(screen.getByTestId('stage-form')).toBeInTheDocument();
    });

    it('locks the section when the API marks the stage locked', async () => {
      await openStage('admin', [{ ...row, locked: true }]);
      const section = screen.getByTestId('stage-environment');
      expect(
        within(section).getByText(
          'This stage has started or its workspaces are published, so its environment and compute are locked.',
        ),
      ).toBeInTheDocument();
      expect(
        within(section).getByLabelText("Use the competition's environment and compute"),
      ).toBeDisabled();
    });

    it('is hidden from the jury, who may not change it', async () => {
      mockUpdateStage.mockResolvedValue({ ok: true });
      await openStage('jury');
      expect(screen.queryByTestId('stage-environment')).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
      await waitFor(() => expect(mockUpdateStage).toHaveBeenCalledTimes(1));
      expect(mockUpdateStage.mock.calls[0][0]).not.toHaveProperty('environment');
    });
  });

  describe('stage and competition times', () => {
    // Stored times carry seconds that the minute-precision inputs drop
    const withSeconds = {
      ...challenge,
      timezone: 'Europe/Sofia',
      stages: [
        {
          ...challenge.stages[0],
          start_time: '2026-01-01T02:00:15+02:00',
          end_time: '2026-01-15T02:00:45+02:00',
        },
        {
          ...challenge.stages[0],
          id: 's2',
          title: 'Stage 2',
          stage_number: 2,
          start_time: '2026-01-16T02:00:00+02:00',
          end_time: '2026-01-20T02:00:00+02:00',
        },
      ],
    };
    const noStages = { ...challenge, id: 'c2', title: 'Challenge B', stages: [] };

    async function openStage(name = 'Stage 1', confirm = vi.fn().mockResolvedValue(true)) {
      useApp.mockReturnValue({ showToast: vi.fn(), confirm, selectedChallenge: withSeconds });
      useAdminChallengesQuery.mockReturnValue({
        data: { items: [withSeconds, noStages], total: 2, pages: 1 },
      });
      useAuth.mockReturnValue({ currentUser: { id: 1, role: 'admin' } });
      const utils = renderWithProviders(<ChallengeList onAddTask={vi.fn()} onEditTask={vi.fn()} />);
      const row = screen.getByText(new RegExp(name)).closest('.rounded-xl');
      fireEvent.click(within(row).getByRole('button', { name: 'Edit' }));
      await screen.findByLabelText(/End Time/i);
      return { ...utils, confirm };
    }

    it('saves a stage without its unchanged times, even when they carry seconds', async () => {
      mockUpdateStage.mockResolvedValue({ ok: true });
      await openStage();
      fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
      await waitFor(() => expect(mockUpdateStage).toHaveBeenCalledTimes(1));
      const body = mockUpdateStage.mock.calls[0][0];
      expect(body).not.toHaveProperty('start_time');
      expect(body).not.toHaveProperty('end_time');
      // Finalising and revealing have their own routes; the stage update refuses them
      expect(body).not.toHaveProperty('reveal_results');
      expect(body).not.toHaveProperty('is_finalized');
    });

    it('sends a time the admin changed', async () => {
      mockUpdateStage.mockResolvedValue({ ok: true });
      await openStage();
      fireEvent.change(screen.getByLabelText(/End Time/i), {
        target: { value: '2026-01-15T03:00' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
      await waitFor(() => expect(mockUpdateStage).toHaveBeenCalledTimes(1));
      expect(mockUpdateStage.mock.calls[0][0].end_time).toBe('2026-01-15T03:00');
      expect(mockUpdateStage.mock.calls[0][0]).not.toHaveProperty('start_time');
    });
  });

  describe('fixed times after the start or publish', () => {
    const started = {
      ...challenge,
      times_locked: true,
      can_extend: true,
      stages: [
        { ...challenge.stages[0], times_locked: true, can_extend: true },
        {
          ...challenge.stages[0],
          id: 's2',
          title: 'Stage 2',
          stage_number: 2,
          start_time: '2026-01-16T00:00:00Z',
          end_time: '2026-01-20T00:00:00Z',
          times_locked: false,
          can_extend: false,
        },
      ],
    };

    function renderStarted() {
      useApp.mockReturnValue({ showToast: vi.fn(), confirm: vi.fn(), selectedChallenge: started });
      useAdminChallengesQuery.mockReturnValue({ data: { items: [started], total: 1, pages: 1 } });
      return renderAs('admin');
    }

    it("greys out a started stage's times and Delete, and extends it with a reason", async () => {
      mockExtendEnd.mockResolvedValue({ ok: true });
      mockUpdateStage.mockResolvedValue({ ok: true });
      const { stageRow } = renderStarted();
      expect(within(stageRow).getByRole('button', { name: 'Delete' })).toBeDisabled();
      const later = screen.getByText(/Stage 2/).closest('.rounded-xl');
      expect(within(later).getByRole('button', { name: 'Delete' })).toBeEnabled();
      fireEvent.click(within(stageRow).getByRole('button', { name: 'Edit' }));
      expect(await screen.findByLabelText(/End Time/i)).toBeDisabled();
      expect(screen.getByLabelText(/Start Time/i)).toBeDisabled();
      const notice = screen.getByText(/Use Extend to move the end later/).parentElement;
      fireEvent.click(within(notice).getByRole('button', { name: 'Extend' }));
      const dialog = await screen.findByRole('dialog');
      fireEvent.change(within(dialog).getByLabelText(/Reason/), {
        target: { value: 'power cut in room 2' },
      });
      fireEvent.click(within(dialog).getByRole('button', { name: 'Extend' }));
      await waitFor(() =>
        expect(mockExtendEnd).toHaveBeenCalledWith(
          expect.objectContaining({
            challengeId: 'c1',
            stageId: 's1',
            reason: 'power cut in room 2',
          }),
        ),
      );
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
      await waitFor(() => expect(mockUpdateStage).toHaveBeenCalledTimes(1));
      expect(mockUpdateStage.mock.calls[0][0]).not.toHaveProperty('end_time');
    });

    it("greys out a started competition's times and keeps them out of the save", async () => {
      mockUpdateChallenge.mockResolvedValue({ ok: true });
      const { header } = renderStarted();
      fireEvent.click(within(header).getByRole('button', { name: 'Edit' }));
      expect(screen.getByLabelText(/End Time/i)).toBeDisabled();
      const notice = screen.getByText(/Use Extend to move the end later/).parentElement;
      expect(within(notice).getByRole('button', { name: 'Extend' })).toBeInTheDocument();
      fireEvent.submit(screen.getByRole('button', { name: 'Save Changes' }).closest('form'));
      await waitFor(() => expect(mockUpdateChallenge).toHaveBeenCalledTimes(1));
      const body = mockUpdateChallenge.mock.calls[0][0];
      expect(body).not.toHaveProperty('start_time');
      expect(body).not.toHaveProperty('end_time');
    });
  });

  describe('stages own the tasks', () => {
    function renderWith(item, confirmed) {
      const confirm = vi.fn().mockResolvedValue(confirmed);
      useApp.mockReturnValue({ showToast: vi.fn(), confirm, selectedChallenge: item });
      useAdminChallengesQuery.mockReturnValue({ data: { items: [item], total: 1, pages: 1 } });
      useAuth.mockReturnValue({ currentUser: { id: 1, role: 'admin' } });
      renderWithProviders(<ChallengeList onAddTask={vi.fn()} onEditTask={vi.fn()} />);
      return confirm;
    }

    function createStage() {
      fireEvent.click(screen.getByRole('button', { name: 'Add Stage' }));
      fireEvent.change(screen.getByLabelText(/Stage Title/i), { target: { value: 'Round 1' } });
      fireEvent.change(screen.getByLabelText(/Start Time/i), {
        target: { value: '2026-01-02T00:00' },
      });
      fireEvent.change(screen.getByLabelText(/End Time/i), {
        target: { value: '2026-01-10T00:00' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Create Stage' }));
    }

    const stageless = {
      ...challenge,
      stages: [],
      tasks: [
        { id: 't1', title: 'Task 1' },
        { id: 't2', title: 'Task 2' },
      ],
    };

    it('says that the first stage takes the tasks before creating it', async () => {
      mockCreateStage.mockResolvedValue({ ok: true });
      const confirm = renderWith(stageless, true);
      createStage();
      await waitFor(() => expect(mockCreateStage).toHaveBeenCalledTimes(1));
      expect(confirm).toHaveBeenCalledWith(
        expect.objectContaining({
          message: expect.stringContaining('its 2 tasks will move into this stage'),
        }),
      );
    });

    it('creates nothing when the admin keeps the tasks where they are', async () => {
      const confirm = renderWith(stageless, false);
      createStage();
      await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
      expect(mockCreateStage).not.toHaveBeenCalled();
    });

    it('asks nothing when the competition already has stages', async () => {
      mockCreateStage.mockResolvedValue({ ok: true });
      const confirm = renderWith(challenge, true);
      createStage();
      await waitFor(() => expect(mockCreateStage).toHaveBeenCalledTimes(1));
      expect(confirm).not.toHaveBeenCalled();
    });

    it('shows why a stage with tasks is not deleted', async () => {
      mockDeleteStage.mockResolvedValue({
        ok: false,
        data: { code: 'ERR_STAGE_HAS_TASKS', error: 'This stage still has tasks.', count: 1 },
      });
      renderWith(challenge, true);
      const stageRow = screen.getByText(/Stage 1/).closest('.rounded-xl');
      fireEvent.click(within(stageRow).getByRole('button', { name: 'Delete' }));
      await waitFor(() =>
        expect(mockShowToast).toHaveBeenCalledWith(
          expect.stringContaining('This stage still has tasks (1)'),
          'rose',
        ),
      );
    });
  });
});
