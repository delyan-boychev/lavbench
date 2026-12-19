import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import WorkspaceList from '../WorkspaceList';
import EnvironmentService from '../../../services/EnvironmentService';

vi.mock('../../../services/EnvironmentService', () => ({
  default: { getWorkspaces: vi.fn(), restoreWorkspace: vi.fn() },
}));

const ROWS = [
  {
    user_id: 'u1',
    alias: 'Quiet-Falcon-a1b2',
    username: 'comp_maria',
    opened: true,
    created_at: '2027-05-01T09:05:00+03:00',
    last_launched_at: '2027-05-01T11:40:00+03:00',
    last_submission_at: '2027-05-01T11:50:00+03:00',
    last_submission_status: 'completed',
  },
  {
    user_id: 'u2',
    alias: 'Brave-Otter-c3d4',
    username: null,
    opened: false,
    created_at: null,
    last_launched_at: null,
    last_submission_at: null,
    last_submission_status: null,
  },
];

const TASKS = [
  { id: 't1', title: 'Image classification' },
  { id: 't2', title: 'Sentiment' },
];

function renderList() {
  return renderWithProviders(
    <WorkspaceList challengeId="c1" environmentId="e1" timezone="Europe/Sofia" />,
  );
}

function listWith(rows, tasks = TASKS) {
  EnvironmentService.getWorkspaces.mockResolvedValue({
    ok: true,
    status: 200,
    data: { tasks, workspaces: rows },
  });
}

describe('WorkspaceList', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    EnvironmentService.getWorkspaces.mockResolvedValue({
      ok: true,
      status: 200,
      data: { workspaces: ROWS },
    });
  });

  it('loads the list only when it is opened', async () => {
    renderList();
    expect(EnvironmentService.getWorkspaces).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Show student workspaces' }));
    expect(await screen.findByText('Quiet-Falcon-a1b2')).toBeInTheDocument();
    expect(EnvironmentService.getWorkspaces).toHaveBeenCalledWith('c1', 'e1');
    expect(screen.getByText('1 of 2 students have opened their workspace')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Hide student workspaces' })).toBeInTheDocument();
  });

  it('shows the username only when the API sends it, and each row state', async () => {
    renderList();
    fireEvent.click(screen.getByRole('button', { name: 'Show student workspaces' }));
    expect(await screen.findByText('comp_maria')).toBeInTheDocument();
    expect(screen.getByText('Brave-Otter-c3d4')).toBeInTheDocument();
    expect(screen.getByText('Not opened')).toBeInTheDocument();
    expect(screen.getByText('Completed')).toBeInTheDocument();
    expect(screen.getByText('Times in Europe/Sofia')).toBeInTheDocument();
  });

  it('says when no student is registered', async () => {
    EnvironmentService.getWorkspaces.mockResolvedValue({
      ok: true,
      status: 200,
      data: { workspaces: [] },
    });
    renderList();
    fireEvent.click(screen.getByRole('button', { name: 'Show student workspaces' }));
    expect(await screen.findByText('No students are registered yet.')).toBeInTheDocument();
  });

  it('offers no restore to a viewer the API gives no action', async () => {
    renderList();
    fireEvent.click(screen.getByRole('button', { name: 'Show student workspaces' }));
    expect(await screen.findByText('comp_maria')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Restore task files/ })).not.toBeInTheDocument();
  });

  it('restores the chosen task for a student after the admin confirms', async () => {
    listWith([{ ...ROWS[0], state: 'running', actions: ['open', 'restore', 'stop'] }, ROWS[1]]);
    EnvironmentService.restoreWorkspace.mockResolvedValue({
      ok: true,
      status: 202,
      data: { ...ROWS[0], state: 'restoring', actions: ['stop'] },
    });
    renderList();
    fireEvent.click(screen.getByRole('button', { name: 'Show student workspaces' }));
    fireEvent.click(
      await screen.findByRole('button', { name: 'Restore task files for Quiet-Falcon-a1b2' }),
    );
    expect(screen.getByText('Restore task files for Quiet-Falcon-a1b2?')).toBeInTheDocument();
    expect(screen.getByText(/All of this task's original files/)).toBeInTheDocument();
    const restore = screen.getByRole('button', { name: 'Restore files' });
    expect(restore).toBeDisabled();
    fireEvent.click(screen.getByRole('combobox', { name: /Task/ }));
    fireEvent.click(await screen.findByRole('option', { name: 'Sentiment' }));
    fireEvent.click(restore);
    await waitFor(() =>
      expect(EnvironmentService.restoreWorkspace).toHaveBeenCalledWith('c1', 'e1', 'u1', 't2'),
    );
    expect(await screen.findByText('Restoring files')).toBeInTheDocument();
  });

  it('needs no choice when the stage has one task', async () => {
    listWith([{ ...ROWS[0], state: 'stopped', actions: ['restore', 'stop'] }], [TASKS[0]]);
    EnvironmentService.restoreWorkspace.mockResolvedValue({
      ok: false,
      status: 409,
      data: { code: 'ERR_WORKSPACE_BUSY', error: 'Busy' },
    });
    renderList();
    fireEvent.click(screen.getByRole('button', { name: 'Show student workspaces' }));
    fireEvent.click(
      await screen.findByRole('button', { name: 'Restore task files for Quiet-Falcon-a1b2' }),
    );
    expect(screen.getByText('Image classification')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Restore files' }));
    await waitFor(() =>
      expect(EnvironmentService.restoreWorkspace).toHaveBeenCalledWith('c1', 'e1', 'u1', 't1'),
    );
  });
});
