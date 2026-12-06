import React from 'react';
import { screen } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import { describe, expect, it, vi } from 'vitest';
import TaskManager from '../TaskManager';

const { mockShowToast } = vi.hoisted(() => ({ mockShowToast: vi.fn() }));
vi.mock('../../../context/NotificationsContext', async (importOriginal) => ({
  ...(await importOriginal()),
  useNotifications: () => ({ showToast: mockShowToast, confirm: vi.fn() }),
}));

vi.mock('../../../context/AppContext', () => ({
  useApp: () => ({ showToast: vi.fn() }),
}));

vi.mock('../../../hooks/useTaskMutations', () => ({
  useCreateTask: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useUpdateTask: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useSetEmergencyUpload: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useInvalidateTaskData: () => vi.fn(),
}));

vi.mock('../TaskForm', () => ({
  default: ({ taskForm }) => (
    <>
      <span data-testid="public-eval-percentage">{taskForm.public_eval_percentage}</span>
      <span data-testid="stage-id">{taskForm.stage_id}</span>
    </>
  ),
}));

function renderNewTask(stages, extra = {}) {
  const challenge = { id: 1, stages, ...extra };
  renderWithProviders(
    <TaskManager
      mode="create"
      challenges={[challenge]}
      selectedChallenge={challenge}
      availableMetrics={{}}
      onClose={vi.fn()}
    />,
  );
  return screen.getByTestId('stage-id').textContent;
}

describe('TaskManager', () => {
  it('preserves a zero public evaluation percentage when editing', () => {
    renderWithProviders(
      <TaskManager
        mode="edit"
        initialTask={{ id: 1, title: 'Task', public_eval_percentage: 0 }}
        challenges={[]}
        selectedChallenge={null}
        availableMetrics={{}}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByTestId('public-eval-percentage')).toHaveTextContent('0');
  });

  it("starts a new task's public split at the server's default", () => {
    renderNewTask([], { default_public_eval_percentage: 25 });
    expect(screen.getByTestId('public-eval-percentage')).toHaveTextContent('25');
  });

  it("starts a new task in the competition's only regular stage", () => {
    const test = { id: 7, is_test: true };
    expect(renderNewTask([test, { id: 8, is_test: false }])).toBe('8');
  });

  it('leaves the stage to the admin when there are several regular stages', () => {
    const rounds = [
      { id: 8, is_test: false },
      { id: 9, is_test: false },
    ];
    expect(renderNewTask(rounds)).toBe('');
  });

  it('never starts a new task in the test stage', () => {
    expect(renderNewTask([{ id: 7, is_test: true }])).toBe('');
  });
});
