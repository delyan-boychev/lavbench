import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { QueryClientProvider } from '@tanstack/react-query';
import { createTestQueryClient } from '../../../test-utils';
import EnvironmentBuildsSection from '../EnvironmentBuildsSection';

const { showToast } = vi.hoisted(() => ({ showToast: vi.fn() }));

vi.mock('../../../context/NotificationsContext', async (importOriginal) => ({
  ...(await importOriginal()),
  useNotifications: () => ({ showToast, confirm: vi.fn() }),
}));

vi.mock('../../../services/EnvironmentService', () => ({
  default: {
    getBuilds: vi.fn(),
    putCompetitionBuild: vi.fn(),
    putStageBuild: vi.fn(),
    deleteStageBuild: vi.fn(),
    lookupPackage: vi.fn(),
  },
}));

import EnvironmentService from '../../../services/EnvironmentService';

const BASES = [
  {
    image_id: 'python-ml',
    name: 'Python ML (CPU)',
    description: '',
    digest: `r@sha256:${'a'.repeat(64)}`,
    packages: [{ name: 'pandas', version: '2.2.3' }],
    default: true,
    accelerator: 'cpu',
  },
  {
    image_id: 'python-gpu',
    name: 'Python GPU',
    description: '',
    digest: `r@sha256:${'c'.repeat(64)}`,
    packages: [{ name: 'torch', version: '2.5.1' }],
    default: false,
    accelerator: 'gpu',
  },
];

/**
 * @param {string} baseId
 * @param {string} scope
 * @returns {Record<string, unknown>}
 */
function environment(baseId, scope) {
  return {
    id: scope,
    scope,
    stage_id: null,
    base_image_id: baseId,
    packages: [],
    apt_packages: [],
    image_id: baseId,
    accelerator: baseId === 'python-gpu' ? 'gpu' : 'cpu',
    build_state: 'READY',
    digest: `r@sha256:${'a'.repeat(64)}`,
    resolved_packages: [],
    error_code: null,
    error_message: null,
  };
}

/**
 * @param {Record<string, unknown> | null} shared
 * @param {Record<string, unknown> | null} second
 */
function mockOverview(shared, second) {
  EnvironmentService.getBuilds.mockResolvedValue({
    ok: true,
    data: {
      bases: BASES,
      competition: shared,
      competition_locked: false,
      stages: [
        { stage_id: 's1', title: 'Qualifier', build: null, locked: true },
        { stage_id: 's2', title: 'Final', build: second, locked: false },
      ],
      suggestions: [],
    },
  });
}

function renderModal() {
  render(
    <QueryClientProvider client={createTestQueryClient()}>
      <EnvironmentBuildsSection challengeId="c1" />
    </QueryClientProvider>,
  );
}

/**
 * @param {string} title
 * @returns {HTMLElement}
 */
function stageCard(title) {
  const card = screen
    .getAllByTestId('stage-environment')
    .find((item) => within(item).queryByText(title));
  if (!card) throw new Error(`No card for ${title}`);
  return card;
}

beforeEach(() => {
  vi.clearAllMocks();
  EnvironmentService.putStageBuild.mockResolvedValue({ ok: true, data: {} });
});

describe('EnvironmentBuildsSection', () => {
  it('shows each stage with the environment it uses', async () => {
    mockOverview(environment('python-ml', 'default'), environment('python-gpu', 's2'));
    renderModal();
    await waitFor(() => expect(screen.getAllByTestId('stage-environment')).toHaveLength(2));
    const qualifier = stageCard('Qualifier');
    expect(qualifier).toHaveTextContent('Uses the competition environment · published');
    expect(within(qualifier).queryByRole('button', { name: /Customize/ })).toBeNull();
    const final = stageCard('Final');
    expect(final).toHaveTextContent('Has its own environment');
    expect(final).toHaveTextContent('Python GPU');
    fireEvent.click(within(final).getByRole('button', { name: /Installed libraries/ }));
    expect(final).toHaveTextContent('torch2.5.1');
  });

  it('gives a stage its own environment without a competition one', async () => {
    mockOverview(null, null);
    renderModal();
    await waitFor(() => expect(screen.getAllByTestId('stage-environment')).toHaveLength(2));
    fireEvent.click(
      within(stageCard('Final')).getByRole('button', { name: 'Set up for this stage' }),
    );
    const editor = await screen.findByText('Environment for Final only');
    const panel = editor.parentElement;
    fireEvent.click(within(panel).getByTestId('environment-base-python-gpu'));
    fireEvent.click(within(panel).getByRole('button', { name: 'Use this starting point' }));
    await waitFor(() =>
      expect(EnvironmentService.putStageBuild).toHaveBeenCalledWith('c1', 's2', {
        base_image_id: 'python-gpu',
        packages: [],
        apt_packages: [],
      }),
    );
  });
});
