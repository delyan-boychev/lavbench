import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClientProvider } from '@tanstack/react-query';
import { createTestQueryClient } from '../../../test-utils';
import WorkspaceCard from '../WorkspaceCard';
import EnvironmentService from '../../../services/EnvironmentService';
import { openWorkspaceWindow, postLaunchForm } from '../../../utils/workspaceLaunch';
import { environmentKeys } from '../../../hooks/useEnvironmentQuery';
import useSSEInvalidation from '../../../hooks/useSSEInvalidation';
import { EnvironmentLiveProvider } from '../../../context/EnvironmentLiveContext';

vi.mock('../../../services/EnvironmentService', () => ({
  default: {
    getForTask: vi.fn(),
    launch: vi.fn(),
    restore: vi.fn(),
    liveUrl: (id) => `/api/challenges/${id}/environment/live`,
  },
}));

// The server clock, here a fixed offset ahead of this computer's
let mockOffsetMs = 0;
vi.mock('../../../hooks/useServerClock', () => ({
  useServerClock: () => ({ serverNow: () => Date.now() + mockOffsetMs }),
}));

vi.mock('../../../utils/workspaceLaunch', () => ({
  openWorkspaceWindow: vi.fn(),
  postLaunchForm: vi.fn(),
}));

vi.mock('../../../hooks/useSSEInvalidation', async (importOriginal) => ({
  ...(await importOriginal()),
  default: vi.fn(() => ({ connected: true, refetchInterval: false })),
}));

const mockShowToast = vi.fn();
const mockConfirm = vi.fn();
vi.mock('../../../context/NotificationsContext', async (importOriginal) => ({
  ...(await importOriginal()),
  useNotifications: () => ({ showToast: mockShowToast, confirm: mockConfirm }),
}));

const TASK = { id: 't1', challenge_id: 'c1' };
const LAUNCH = {
  launch_url: 'https://hub.example/hub/launch',
  launch_token: 'token-1',
  expires_at: '2027-05-01T10:01:00Z',
  open_path: 'image-classification/solution.ipynb',
};

const environment = (status, overrides = {}) => ({
  status,
  folder_name: 'image-classification',
  open_path: 'image-classification/solution.ipynb',
  starts_at: '2027-05-01T09:00:00+03:00',
  closes_at: '2099-05-01T17:03:00+03:00',
  ...overrides,
});

function renderCard({ enabled = true, task = TASK } = {}) {
  return render(
    <QueryClientProvider client={createTestQueryClient()}>
      <WorkspaceCard task={task} enabled={enabled} timezone="Europe/Sofia" />
    </QueryClientProvider>,
  );
}

const failure = (status, code, retryAfter) =>
  Promise.resolve({
    ok: false,
    status,
    data: { code, error: code },
    res: { headers: new Headers(retryAfter ? { 'Retry-After': String(retryAfter) } : {}) },
  });

describe('WorkspaceCard', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('requests nothing when the competition has no workspaces', async () => {
    const { container } = renderCard({ enabled: false });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(EnvironmentService.getForTask).not.toHaveBeenCalled();
    expect(useSSEInvalidation).not.toHaveBeenCalled();
    expect(container).toBeEmptyDOMElement();
  });

  it.each([
    [409, 'ERR_ENVIRONMENT_NOT_ENABLED'],
    [403, 'ERR_NOT_AVAILABLE'],
  ])('shows nothing on %s %s', async (status, code) => {
    EnvironmentService.getForTask.mockReturnValue(failure(status, code));
    const { container } = renderCard();
    await waitFor(() => expect(EnvironmentService.getForTask).toHaveBeenCalledWith('t1'));
    expect(container).toBeEmptyDOMElement();
    expect(mockShowToast).not.toHaveBeenCalled();
  });

  it('offers Open workspace and names the folder once ready', async () => {
    EnvironmentService.getForTask.mockResolvedValue({ ok: true, data: environment('ready') });
    renderCard();
    const button = await screen.findByRole('button', {
      name: 'Open workspace (opens in a new tab)',
    });
    expect(button).toBeEnabled();
    expect(screen.getByText('Ready')).toBeInTheDocument();
    expect(screen.getByText('image-classification/')).toBeInTheDocument();
    expect(screen.getByTestId('workspace-card')).toHaveTextContent(
      'Files in image-classification/ · Workspace closes at May 1, 2099, 17:03 (Europe/Sofia)',
    );
  });

  it.each([
    ['not_open', 'Not open yet', 'Opens May 1, 2027, 09:00 (Europe/Sofia)'],
    ['preparing', 'Preparing', 'Starting your workspace'],
  ])('keeps the button disabled while %s', async (status, badge, hint) => {
    EnvironmentService.getForTask.mockResolvedValue({ ok: true, data: environment(status) });
    renderCard();
    expect(await screen.findByText(badge)).toBeInTheDocument();
    expect(screen.getByText(hint)).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: 'Open workspace (opens in a new tab)' }),
    ).toBeDisabled();
    expect(screen.queryByText('image-classification/')).not.toBeInTheDocument();
  });

  it('says only "Not open yet" once the start has passed without a publish', async () => {
    EnvironmentService.getForTask.mockResolvedValue({
      ok: true,
      data: { ...environment('not_open'), overdue: true },
    });
    renderCard();
    expect(await screen.findByText('Not open yet')).toBeInTheDocument();
    expect(screen.getByTestId('workspace-card')).not.toHaveTextContent(/Opens|2027/);
    expect(
      screen.getByRole('button', { name: 'Open workspace (opens in a new tab)' }),
    ).toBeDisabled();
  });

  it('still lets the student try when the status is unknown', async () => {
    EnvironmentService.getForTask.mockResolvedValue({ ok: true, data: environment('unknown') });
    renderCard();
    expect(
      await screen.findByRole('button', { name: 'Open workspace (opens in a new tab)' }),
    ).toBeEnabled();
    expect(screen.getByText('Unknown')).toBeInTheDocument();
  });

  it('stays open during a freeze and says submissions are paused', async () => {
    EnvironmentService.getForTask.mockResolvedValue({ ok: true, data: environment('ready') });
    renderCard({ task: { ...TASK, window: { state: 'frozen' } } });
    expect(
      await screen.findByRole('button', { name: 'Open workspace (opens in a new tab)' }),
    ).toBeEnabled();
    expect(screen.getByTestId('workspace-submissions-paused')).toHaveTextContent(
      'Submissions paused',
    );
  });

  it('re-checks at the close by the server clock, not this computer', async () => {
    vi.useFakeTimers();
    mockOffsetMs = 60 * 60_000;
    try {
      const closes = new Date(Date.now() + 30 * 60_000).toISOString();
      EnvironmentService.getForTask.mockResolvedValue({
        ok: true,
        data: environment('ready', { closes_at: closes }),
      });
      renderCard();
      await vi.advanceTimersByTimeAsync(0);
      expect(EnvironmentService.getForTask).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1000);
      expect(EnvironmentService.getForTask).toHaveBeenCalledTimes(2);
    } finally {
      mockOffsetMs = 0;
      vi.useRealTimers();
    }
  });

  it('drops the button once closed', async () => {
    EnvironmentService.getForTask.mockResolvedValue({ ok: true, data: environment('closed') });
    renderCard();
    expect(await screen.findByText('Closed')).toBeInTheDocument();
    expect(
      screen.getByText('Workspace closed at May 1, 2099, 17:03 (Europe/Sofia)'),
    ).toBeInTheDocument();
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('opens the tab first, then hands the token to the Hub', async () => {
    const win = { closed: false, close: vi.fn() };
    openWorkspaceWindow.mockReturnValue(win);
    EnvironmentService.getForTask.mockResolvedValue({ ok: true, data: environment('ready') });
    EnvironmentService.launch.mockResolvedValue({ ok: true, status: 200, data: LAUNCH });
    renderCard();
    fireEvent.click(
      await screen.findByRole('button', { name: 'Open workspace (opens in a new tab)' }),
    );
    expect(openWorkspaceWindow).toHaveBeenCalledWith('Opening your workspace...');
    await waitFor(() => expect(postLaunchForm).toHaveBeenCalledWith(win, LAUNCH));
    expect(EnvironmentService.launch).toHaveBeenCalledWith('t1');
    expect(win.close).not.toHaveBeenCalled();
  });

  it('closes its blank tab, explains the error and waits out Retry-After', async () => {
    const win = { closed: false, close: vi.fn() };
    openWorkspaceWindow.mockReturnValue(win);
    EnvironmentService.getForTask.mockResolvedValue({ ok: true, data: environment('ready') });
    EnvironmentService.launch.mockReturnValue(failure(503, 'ERR_ENVIRONMENT_PREPARING', 20));
    renderCard();
    const button = await screen.findByRole('button', {
      name: 'Open workspace (opens in a new tab)',
    });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
    try {
      fireEvent.click(button);
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      await vi.waitFor(() => expect(win.close).toHaveBeenCalled());
      expect(postLaunchForm).not.toHaveBeenCalled();
      expect(mockShowToast).toHaveBeenCalledWith(
        'The workspace is being prepared. Please try again shortly.',
        'rose',
      );
      expect(screen.getByText('Try again in a few seconds.')).toBeInTheDocument();
      expect(
        screen.getByRole('button', { name: 'Open workspace (opens in a new tab)' }),
      ).toBeDisabled();
      await act(async () => {
        vi.advanceTimersByTime(20_000);
      });
      expect(screen.queryByText('Try again in a few seconds.')).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('disappears when a refetch says the environment was turned off', async () => {
    EnvironmentService.getForTask.mockResolvedValueOnce({ ok: true, data: environment('ready') });
    const client = createTestQueryClient();
    render(
      <QueryClientProvider client={client}>
        <WorkspaceCard task={TASK} enabled />
      </QueryClientProvider>,
    );
    expect(
      await screen.findByRole('button', { name: 'Open workspace (opens in a new tab)' }),
    ).toBeInTheDocument();
    EnvironmentService.getForTask.mockReturnValue(failure(409, 'ERR_ENVIRONMENT_NOT_ENABLED'));
    await act(() => client.refetchQueries({ queryKey: environmentKeys.task('c1', 't1') }));
    await waitFor(() => expect(screen.queryByTestId('workspace-card')).not.toBeInTheDocument());
  });

  it('stays on LavBench and asks to allow pop-ups when the tab is blocked', async () => {
    openWorkspaceWindow.mockReturnValue(null);
    EnvironmentService.getForTask.mockResolvedValue({ ok: true, data: environment('ready') });
    renderCard();
    const button = await screen.findByRole('button', {
      name: 'Open workspace (opens in a new tab)',
    });
    fireEvent.click(button);
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Your browser blocked the new tab. Allow pop-ups for this site, then click Open workspace again.',
    );
    expect(EnvironmentService.launch).not.toHaveBeenCalled();
    expect(postLaunchForm).not.toHaveBeenCalled();
    expect(button).toBeEnabled();

    const win = { closed: false, close: vi.fn() };
    openWorkspaceWindow.mockReturnValue(win);
    EnvironmentService.launch.mockResolvedValue({ ok: true, status: 200, data: LAUNCH });
    fireEvent.click(button);
    await waitFor(() => expect(postLaunchForm).toHaveBeenCalledWith(win, LAUNCH));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('keeps re-checking after the end until the server reports closed', async () => {
    vi.useFakeTimers();
    try {
      const past = new Date(Date.now() - 1000).toISOString();
      EnvironmentService.getForTask.mockResolvedValue({
        ok: true,
        data: environment('ready', { closes_at: past }),
      });
      renderCard();
      await vi.advanceTimersByTimeAsync(0);
      expect(EnvironmentService.getForTask).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1000);
      expect(EnvironmentService.getForTask).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(5000 * 2);
      expect(EnvironmentService.getForTask).toHaveBeenCalledTimes(4);

      EnvironmentService.getForTask.mockResolvedValue({
        ok: true,
        data: environment('closed', { closes_at: past }),
      });
      await vi.advanceTimersByTimeAsync(5000);
      await vi.advanceTimersByTimeAsync(100);
      expect(EnvironmentService.getForTask).toHaveBeenCalledTimes(5);
      expect(screen.getByText('Closed')).toBeInTheDocument();
      await vi.advanceTimersByTimeAsync(60_000);
      expect(EnvironmentService.getForTask).toHaveBeenCalledTimes(5);
    } finally {
      vi.useRealTimers();
    }
  });

  it('stops re-checking after about a minute', async () => {
    vi.useFakeTimers();
    try {
      EnvironmentService.getForTask.mockResolvedValue({
        ok: true,
        data: environment('ready', { closes_at: new Date(Date.now() - 1000).toISOString() }),
      });
      renderCard();
      await vi.advanceTimersByTimeAsync(5 * 60_000);
      expect(EnvironmentService.getForTask).toHaveBeenCalledTimes(1 + 12);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    [409, 'ERR_ENVIRONMENT_NOT_ENABLED', true],
    [403, 'ERR_NOT_AVAILABLE', false],
  ])('listens to the shared stream while hidden by %s: %s', async (status, code, listens) => {
    EnvironmentService.getForTask.mockReturnValue(failure(status, code));
    const { container } = render(
      <QueryClientProvider client={createTestQueryClient()}>
        <EnvironmentLiveProvider>
          <WorkspaceCard task={TASK} enabled />
        </EnvironmentLiveProvider>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(EnvironmentService.getForTask).toHaveBeenCalled());
    const listening = () =>
      useSSEInvalidation.mock.calls.some(([url]) => url === '/api/challenges/c1/environment/live');
    await waitFor(() => expect(listening()).toBe(listens));
    expect(container).toBeEmptyDOMElement();
  });

  it('offers Restore task files only when the API allows it', async () => {
    EnvironmentService.getForTask.mockResolvedValue({ ok: true, data: environment('ready') });
    renderCard();
    await screen.findByRole('button', { name: 'Open workspace (opens in a new tab)' });
    expect(screen.queryByRole('button', { name: 'Restore task files' })).not.toBeInTheDocument();
  });

  it('restores every original file of the task after the student confirms', async () => {
    const workspace = { state: 'running', actions: ['restart', 'restore'], staff_access: null };
    EnvironmentService.getForTask.mockResolvedValue({
      ok: true,
      data: environment('ready', { workspace }),
    });
    EnvironmentService.restore.mockResolvedValue({
      ok: true,
      status: 202,
      data: { state: 'restoring', actions: [], staff_access: null },
    });
    mockConfirm.mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    renderCard();
    const button = await screen.findByRole('button', { name: 'Restore task files' });
    fireEvent.click(button);
    await waitFor(() => expect(mockConfirm).toHaveBeenCalledTimes(1));
    expect(mockConfirm.mock.calls[0][0]).toMatchObject({
      title: "Restore this task's files?",
      confirmText: 'Restore files',
      focusCancel: true,
    });
    expect(mockConfirm.mock.calls[0][0].message).toContain(
      "All of this task's original files are written back into image-classification/",
    );
    expect(EnvironmentService.restore).not.toHaveBeenCalled();
    fireEvent.click(button);
    await waitFor(() => expect(EnvironmentService.restore).toHaveBeenCalledWith('t1'));
    expect(mockShowToast).toHaveBeenCalledWith(
      'Restoring the task files. This takes about a minute.',
    );
    expect(await screen.findByTestId('workspace-restoring')).toHaveTextContent(
      'Restoring the task files...',
    );
    expect(screen.queryByRole('button', { name: 'Restore task files' })).not.toBeInTheDocument();
  });
});
