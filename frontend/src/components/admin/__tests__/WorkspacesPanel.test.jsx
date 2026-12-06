import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClientProvider } from '@tanstack/react-query';
import { createTestQueryClient } from '../../../test-utils';
import WorkspacesPanel from '../WorkspacesPanel';
import EnvironmentService from '../../../services/EnvironmentService';
import api from '../../../services/ApiService';
import useSSEInvalidation from '../../../hooks/useSSEInvalidation';
import { EnvironmentLiveProvider } from '../../../context/EnvironmentLiveContext';

vi.mock('../../../services/EnvironmentService', () => ({
  default: {
    list: vi.fn(),
    getCatalog: vi.fn(),
    publish: vi.fn(),
    retryBuild: vi.fn(),
    getWorkspaces: vi.fn(),
    liveUrl: (id) => `/api/challenges/${id}/environment/live`,
  },
}));

vi.mock('../../../services/ApiService', () => ({ default: { post: vi.fn() } }));

vi.mock('../../../hooks/useSSEInvalidation', async (importOriginal) => ({
  ...(await importOriginal()),
  default: vi.fn(() => ({ connected: true, refetchInterval: false })),
}));

const mockShowToast = vi.fn();
const mockConfirm = vi.fn();
vi.mock('../../../context/AppContext', () => ({
  useApp: () => ({ showToast: mockShowToast, confirm: mockConfirm }),
}));
vi.mock('../../../context/NotificationsContext', async (importOriginal) => ({
  ...(await importOriginal()),
  useNotifications: () => ({ showToast: mockShowToast, confirm: mockConfirm }),
}));

const CHALLENGE = {
  id: 'c1',
  title: 'Spring Cup',
  timezone: 'Europe/Sofia',
  end_time: '2099-05-02T17:00:00+03:00',
  stages: [
    { id: 's1', title: 'Round 1', end_time: '2099-05-01T17:00:00+03:00', can_extend: false },
    { id: 's2', title: 'Round 2', end_time: '2099-05-02T17:00:00+03:00', can_extend: true },
  ],
};
const STATUS = {
  state: 'ready',
  published: false,
  progress: null,
  since: null,
  alert: false,
  code: null,
  message: null,
  limit: null,
  fetched_at: null,
};
const READY = {
  id: 'e1',
  challenge_id: 'c1',
  stage_id: 's1',
  stage_title: 'Round 1',
  enabled: true,
  auto_publish: false,
  published_at: null,
  follows_default: true,
  python_version: '3.12',
  requirements: 'pandas==2.3.3\npyarrow==21.0.0',
  profile_id: 'cpu-compact',
  compute_kind: 'CPU',
  cpu_cores: 2,
  memory_gib: 8,
  workspace_gib: 10,
  data_gib: 3,
  disk_gib: 13,
  gpu_type: null,
  image_id: 'lavbench-env-1',
  image_digest: 'sha256:abc',
  build: { state: 'READY', error_code: null, error: null, digest: 'sha256:abc' },
  archive_until: '2099-05-31T17:03:00+03:00',
  max_attendance: 12,
  starts_at: '2099-05-01T09:00:00+03:00',
  closes_at: '2099-05-01T17:03:00+03:00',
  asset_version: null,
  folders: ['image-classification'],
  status: STATUS,
  phase: 'unpublished',
  auto_publish_at: null,
};
const PUBLISHED = {
  ...READY,
  id: 'e2',
  stage_id: 's2',
  stage_title: 'Round 2',
  published_at: '2099-04-30T10:00:00+03:00',
  status: { ...STATUS, published: true },
  phase: 'published',
};

const ok = (data) => Promise.resolve({ ok: true, status: 200, data });

function renderPanel(environments, props = {}) {
  EnvironmentService.list.mockReturnValue(ok({ environments }));
  const onClose = vi.fn();
  const client = createTestQueryClient();
  render(
    <QueryClientProvider client={client}>
      <EnvironmentLiveProvider>
        <WorkspacesPanel challenge={CHALLENGE} readOnly={false} onClose={onClose} {...props} />
      </EnvironmentLiveProvider>
    </QueryClientProvider>,
  );
  return { onClose };
}

const card = async (title, options = undefined) =>
  (await screen.findByRole('heading', { name: title }, options)).closest(
    '[data-testid="environment-card"]',
  );

describe('WorkspacesPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    EnvironmentService.getWorkspaces.mockReturnValue(ok({ workspaces: [] }));
  });

  it('shows each stage as a chip, one phase line and the key facts', async () => {
    const { onClose } = renderPanel([READY, PUBLISHED]);
    const first = await card('Round 1');
    expect(within(first).getByText('Ready')).toBeInTheDocument();
    expect(within(first).getByTestId('environment-phase')).toHaveTextContent(
      /^Not published - opens May 1, 2099, 09:00/,
    );
    expect(within(first).getByText('13 GiB')).toBeInTheDocument();
    expect(within(first).getByText('Python 3.12 · 2 vCPU, 8 GiB memory')).toBeInTheDocument();
    expect(
      within(first).getByText("Uses the competition's environment and compute"),
    ).toBeInTheDocument();
    expect(within(first).getByText('Built')).toBeInTheDocument();
    expect(within(first).getByText('12')).toBeInTheDocument();
    expect(within(first).getAllByRole('term')).toHaveLength(4);
    expect(within(first).queryByText('Keep archives until')).not.toBeInTheDocument();
    fireEvent.click(within(first).getByRole('button', { name: 'More details' }));
    expect(within(first).getByText('Keep archives until')).toBeInTheDocument();
    const second = await card('Round 2');
    expect(within(second).getByTestId('environment-phase')).toHaveTextContent(/^Published - opens/);
    expect(useSSEInvalidation).toHaveBeenCalledWith('/api/challenges/c1/environment/live', [
      'environment',
      'c1',
    ]);
    expect(screen.queryByText(/Edit competition/)).not.toBeInTheDocument();
    expect(EnvironmentService.getCatalog).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    expect(onClose).toHaveBeenCalled();
  });

  it('offers Edit settings to the admin only', async () => {
    const onEditSettings = vi.fn();
    renderPanel([READY], { onEditSettings });
    await card('Round 1');
    fireEvent.click(screen.getByRole('button', { name: 'Edit settings' }));
    expect(onEditSettings).toHaveBeenCalled();
  });

  it('publishes a ready stage after a specific confirmation and extends a published one', async () => {
    mockConfirm.mockResolvedValue(true);
    EnvironmentService.publish.mockReturnValue(ok({ ...READY, published_at: 'now' }));
    api.post.mockReturnValue(ok({ id: 's2' }));
    renderPanel([READY, { ...PUBLISHED, phase: 'open' }]);
    const first = await card('Round 1');
    expect(within(first).queryByRole('button', { name: 'Extend' })).not.toBeInTheDocument();
    fireEvent.click(within(first).getByRole('button', { name: 'Publish' }));
    await waitFor(() => expect(EnvironmentService.publish).toHaveBeenCalledWith('c1', 'e1'));
    const request = mockConfirm.mock.calls[0][0];
    expect(request.title).toBe('Publish Round 1?');
    expect(request.focusCancel).toBe(true);
    render(request.message);
    expect(screen.getByText(/Settings and task files then lock/)).toBeInTheDocument();
    expect(mockShowToast).toHaveBeenCalledWith('Workspaces published.');

    const second = await card('Round 2');
    expect(within(second).getByTestId('environment-phase')).toHaveTextContent(/^Open - closes/);
    expect(within(second).queryByRole('button', { name: /Publish/ })).not.toBeInTheDocument();
    fireEvent.click(within(second).getByRole('button', { name: 'Extend' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText(/Reason/), {
      target: { value: 'power cut in room 2' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Extend' }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith('/challenges/c1/stages/s2/extension', {
        end_time: '2099-05-02T17:00',
        reason: 'power cut in room 2',
      }),
    );
  });

  it("offers Extend only while the server's can_extend says so, never from this clock", async () => {
    // Published and its close is far ahead on this computer, but the server says no
    renderPanel([{ ...PUBLISHED, stage_id: 's1', stage_title: 'Round 1', phase: 'open' }]);
    const first = await card('Round 1');
    expect(within(first).queryByRole('button', { name: 'Extend' })).not.toBeInTheDocument();
  });

  it('extends a competition without stages through its own route', async () => {
    api.post.mockReturnValue(ok({ id: 'c1' }));
    const challenge = { ...CHALLENGE, stages: [], can_extend: true };
    renderPanel([{ ...PUBLISHED, stage_id: null, stage_title: null, phase: 'open' }], {
      challenge,
    });
    const only = await card('Whole competition');
    fireEvent.click(within(only).getByRole('button', { name: 'Extend' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText(/Reason/), {
      target: { value: 'power cut in room 2' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Extend' }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith('/challenges/c1/extension', {
        end_time: '2099-05-02T17:00',
        reason: 'power cut in room 2',
      }),
    );
  });

  it('shows a refused extension reason under its field', async () => {
    api.post.mockReturnValue(
      Promise.resolve({
        ok: false,
        status: 422,
        data: { code: 'ERR_REASON_REQUIRED', error: 'Give a reason.', field: 'reason' },
      }),
    );
    renderPanel([{ ...PUBLISHED, phase: 'open' }]);
    const second = await card('Round 2');
    fireEvent.click(within(second).getByRole('button', { name: 'Extend' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: 'too short' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Extend' }));
    await waitFor(() =>
      expect(within(dialog).getByLabelText(/Reason/)).toHaveAttribute('aria-invalid', 'true'),
    );
  });

  it.each([
    [{ enabled: false, phase: 'off', status: { ...STATUS, state: 'off' } }, 'Workspaces are off'],
    [
      { auto_publish: true, auto_publish_at: '2099-04-30T09:00:00+03:00' },
      /^Publishes automatically on Apr 30, 2099, 09:00/,
    ],
    [{ phase: 'ended', published_at: '2099-04-30T10:00:00+03:00' }, /^Ended May 1, 2099, 17:03/],
    [{ ...PUBLISHED, stage_id: 's1', stage_title: 'Round 1', phase: 'open' }, /^Open - closes/],
    [{ auto_publish: true, auto_publish_at: null }, /^Publishes as soon as it is ready$/],
    [{ phase: 'overdue' }, /^Not published yet$/],
    [{ phase: 'overdue', auto_publish: true }, /^Publishes as soon as it is ready$/],
  ])('says the phase in one line, never with a past time (%#)', async (changes, line) => {
    renderPanel([{ ...READY, ...changes }]);
    const first = await card('Round 1');
    expect(within(first).getByTestId('environment-phase')).toHaveTextContent(line);
  });

  it.each([
    [
      { phase: 'ended', status: { ...STATUS, state: 'preparing' } },
      'Not published - ended May 1, 2099, 17:03',
    ],
    [
      { ...PUBLISHED, stage_id: 's1', stage_title: 'Round 1', phase: 'ended' },
      'Ended May 1, 2099, 17:03',
    ],
  ])('drops the readiness chip of an ended stage (%#)', async (changes, line) => {
    renderPanel([{ ...READY, ...changes }]);
    const first = await card('Round 1');
    const phase = within(first).getByTestId('environment-phase').textContent;
    expect(phase.slice(0, line.length)).toBe(line);
    expect(within(first).queryByTestId('environment-status')).not.toBeInTheDocument();
  });

  it('publishes an overdue stage at once, and names a competition without stages', async () => {
    mockConfirm.mockResolvedValue(false);
    renderPanel([{ ...READY, stage_id: null, stage_title: null, phase: 'overdue' }]);
    const only = await card('Whole competition');
    fireEvent.click(within(only).getByRole('button', { name: 'Publish' }));
    await waitFor(() => expect(mockConfirm).toHaveBeenCalled());
    const request = mockConfirm.mock.calls[0][0];
    expect(request.title).toBe('Publish the workspaces?');
    render(request.message);
    expect(screen.getByText(/Students can open workspaces right away/)).toBeInTheDocument();
    expect(screen.queryByText(/from May/)).not.toBeInTheDocument();
  });

  it('moves "Checked ... ago" on while the status stays the same', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
    try {
      vi.setSystemTime(new Date('2099-05-01T10:00:20Z'));
      const fetched = { ...STATUS, published: true, fetched_at: '2099-05-01T10:00:00Z' };
      renderPanel([{ ...PUBLISHED, status: fetched }]);
      // A loaded CI runner once took over the default second to show the list
      const second = await card('Round 2', { timeout: 5000 });
      expect(within(second).getByText('Checked 20 seconds ago')).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(30_000));
      expect(within(second).getByText('Checked 50 seconds ago')).toBeInTheDocument();
      expect(EnvironmentService.list).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows the jury the status and what the stage runs without actions', async () => {
    renderPanel([READY, PUBLISHED], { readOnly: true, onEditSettings: vi.fn() });
    const first = await card('Round 1');
    expect(within(first).getByText('Ready')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Publish/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Extend' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Edit settings' })).not.toBeInTheDocument();
    expect(within(first).getByText('Python 3.12 · 2 vCPU, 8 GiB memory')).toBeInTheDocument();
  });

  it('names a GPU and a stage with its own environment', async () => {
    renderPanel([{ ...READY, follows_default: false, compute_kind: 'GPU', gpu_type: 'L4' }]);
    const first = await card('Round 1');
    expect(
      within(first).getByText('Python 3.12 · 2 vCPU, 8 GiB memory · GPU L4'),
    ).toBeInTheDocument();
    expect(within(first).getByText('Has its own environment and compute')).toBeInTheDocument();
  });

  it('shows a failed build with its error and builds it again for the admin', async () => {
    const failed = {
      ...READY,
      build: { state: 'FAILED', error_code: 'BUILD_FAILED', error: 'pip exited 1', digest: null },
    };
    EnvironmentService.retryBuild.mockReturnValue(
      ok({ ...failed, build: { state: 'WAITING', error_code: null, error: null, digest: null } }),
    );
    renderPanel([failed]);
    const first = await card('Round 1');
    expect(within(first).getByText('Build failed')).toBeInTheDocument();
    expect(
      within(first).getByText(
        'The Python environment could not be built. Change the requirements or build it again.',
      ),
    ).toBeInTheDocument();
    expect(within(first).getByText('Details: pip exited 1')).toBeInTheDocument();
    fireEvent.click(within(first).getByRole('button', { name: 'Build again' }));
    await waitFor(() => expect(EnvironmentService.retryBuild).toHaveBeenCalledWith('c1', 'e1'));
    expect(await within(first).findByText('Waiting to build')).toBeInTheDocument();
    expect(mockShowToast).toHaveBeenCalledWith('The environment is being built again.');
    expect(within(first).queryByRole('button', { name: 'Build again' })).not.toBeInTheDocument();
  });

  it('offers no retry to the jury', async () => {
    const build = { state: 'FAILED', error_code: 'BUILD_FAILED', error: null, digest: null };
    renderPanel([{ ...READY, build }], { readOnly: true });
    const only = await card(READY.stage_title);
    expect(within(only).getByText('Build failed')).toBeInTheDocument();
    expect(within(only).queryByRole('button', { name: 'Build again' })).not.toBeInTheDocument();
  });

  it('shows the environment of a competition whose workspaces are off', async () => {
    renderPanel([
      {
        ...READY,
        enabled: false,
        phase: 'off',
        status: { ...STATUS, state: 'off' },
        build: { state: 'BUILDING', error_code: null, error: null, digest: null },
      },
    ]);
    const first = await card('Round 1');
    expect(within(first).getByText('Workspaces are off')).toBeInTheDocument();
    expect(within(first).getByText('Python 3.12 · 2 vCPU, 8 GiB memory')).toBeInTheDocument();
    expect(within(first).getByText('Building')).toBeInTheDocument();
    expect(within(first).queryAllByRole('term')).toHaveLength(0);
  });

  it('names a competition without stages', async () => {
    renderPanel([{ ...READY, stage_id: null, stage_title: null }]);
    expect(await card('Whole competition')).toBeInTheDocument();
  });

  it('offers a retry when the list cannot be loaded', async () => {
    EnvironmentService.list.mockReturnValue(
      Promise.resolve({ ok: false, status: 500, data: { code: 'ERR_INTERNAL' } }),
    );
    const client = createTestQueryClient();
    render(
      <QueryClientProvider client={client}>
        <WorkspacesPanel challenge={CHALLENGE} readOnly={false} onClose={vi.fn()} />
      </QueryClientProvider>,
    );
    // The one retry for server errors waits a second first
    expect(
      await screen.findByRole('button', { name: /Retry|Try again/i }, { timeout: 4000 }),
    ).toBeInTheDocument();
  });
});
