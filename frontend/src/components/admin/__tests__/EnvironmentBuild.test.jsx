import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import EnvironmentBuild from '../EnvironmentBuild';
import EnvironmentService from '../../../services/EnvironmentService';

vi.mock('../../../services/EnvironmentService', () => ({
  default: { retryBuild: vi.fn() },
}));

const mockShowToast = vi.fn();
vi.mock('../../../context/NotificationsContext', async (importOriginal) => ({
  ...(await importOriginal()),
  useNotifications: () => ({ showToast: mockShowToast, confirm: vi.fn() }),
}));

const ENV = {
  id: 'e1',
  challenge_id: 'c1',
  stage_id: 's1',
  published_at: null,
  follows_default: true,
  python_version: '3.12',
  profile_id: 'cpu-compact',
  cpu_cores: 2,
  memory_gib: 8,
  gpu_type: null,
  build: { state: 'READY', error_code: null, error: null, digest: 'sha256:abc' },
};
const FAILED = {
  ...ENV,
  build: {
    state: 'FAILED',
    error_code: 'BUILD_FAILED',
    error: 'pip could not install pandaz',
    digest: null,
  },
};
const PROFILES = [{ id: 'cpu-compact', name: 'CPU Compact' }];

describe('EnvironmentBuild', () => {
  beforeEach(() => {
    vi.mocked(EnvironmentService.retryBuild).mockReset();
    mockShowToast.mockReset();
  });

  it('names what the environment runs, its build and that the stage follows', () => {
    renderWithProviders(<EnvironmentBuild env={ENV} profiles={PROFILES} title="Round 1" />);
    expect(screen.getByText('Round 1')).toBeInTheDocument();
    expect(
      screen.getByText('Python 3.12 · CPU Compact (2 vCPU, 8 GiB memory)'),
    ).toBeInTheDocument();
    expect(screen.getByText('Built')).toBeInTheDocument();
    expect(screen.getByText("Uses the competition's environment and compute")).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Build again' })).not.toBeInTheDocument();
  });

  it('shows a machine nanoColab has not confirmed as not checked yet', () => {
    const unchecked = {
      ...ENV,
      python_version: '',
      profile_id: null,
      cpu_cores: null,
      memory_gib: null,
      build: { state: 'NONE', error_code: null, error: null, digest: null },
    };
    renderWithProviders(<EnvironmentBuild env={unchecked} profiles={PROFILES} />);
    expect(screen.getByText('Machine not checked yet')).toBeInTheDocument();
    expect(screen.queryByText(/vCPU/)).not.toBeInTheDocument();
  });

  it('says a stage has its own setup, and nothing for the competition itself', () => {
    const { unmount } = renderWithProviders(
      <EnvironmentBuild env={{ ...ENV, follows_default: false, gpu_type: 'nvidia-l4' }} />,
    );
    expect(screen.getByText('Has its own environment and compute')).toBeInTheDocument();
    expect(
      screen.getByText('Python 3.12 · 2 vCPU, 8 GiB memory · GPU nvidia-l4'),
    ).toBeInTheDocument();
    unmount();
    renderWithProviders(<EnvironmentBuild env={{ ...ENV, stage_id: null }} />);
    expect(screen.queryByText(/environment and compute$/)).not.toBeInTheDocument();
  });

  it.each([
    ['QUEUED', 'Build queued'],
    ['BUILDING', 'Building'],
    ['NONE', 'Not built yet'],
    // A state this version does not know is never shown as not built
    [undefined, 'Unknown build state'],
    ['PAUSED', 'Unknown build state'],
  ])('shows the build state %s', (state, label) => {
    renderWithProviders(
      <EnvironmentBuild env={{ ...ENV, build: state ? { state } : null }} showSetup={false} />,
    );
    expect(screen.getByTestId('environment-build')).toHaveTextContent(label);
  });

  it('explains a failed build and builds it again', async () => {
    vi.mocked(EnvironmentService.retryBuild).mockResolvedValue({
      ok: true,
      status: 200,
      data: { ...ENV, build: { state: 'QUEUED' } },
    });
    renderWithProviders(<EnvironmentBuild env={FAILED} />);
    expect(screen.getByText('Build failed')).toBeInTheDocument();
    expect(
      screen.getByText(
        'The Python environment could not be built. Change the requirements or build it again.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByText('Details: pip could not install pandaz')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Build again' }));
    await waitFor(() => expect(EnvironmentService.retryBuild).toHaveBeenCalledWith('c1', 'e1'));
    await waitFor(() =>
      expect(mockShowToast).toHaveBeenCalledWith('The environment is being built again.'),
    );
  });

  it('reports a retry the server refuses', async () => {
    vi.mocked(EnvironmentService.retryBuild).mockRejectedValue({
      code: 'ERR_ENVIRONMENT_LOCKED',
    });
    renderWithProviders(<EnvironmentBuild env={FAILED} />);
    fireEvent.click(screen.getByRole('button', { name: 'Build again' }));
    await waitFor(() => expect(mockShowToast).toHaveBeenCalledTimes(1));
    expect(mockShowToast.mock.calls[0][1]).toBe('rose');
  });

  it.each([
    ['read only', { readOnly: true }, FAILED],
    ['not saved', {}, { ...FAILED, id: null }],
  ])('offers no retry when %s', (_name, props, env) => {
    renderWithProviders(<EnvironmentBuild env={env} {...props} />);
    expect(screen.getByText('Build failed')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Build again' })).not.toBeInTheDocument();
  });
});
