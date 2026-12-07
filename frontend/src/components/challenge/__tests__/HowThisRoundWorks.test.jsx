import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import HowThisRoundWorks, { howtoKey } from '../HowThisRoundWorks';

const guide = vi.hoisted(() => ({
  howtoOpen: false,
  closeHowto: vi.fn(),
  openGuide: vi.fn(),
}));
vi.mock('../../../context/GuideContext', () => ({ useGuide: () => guide }));

const challenge = {
  id: 'c1',
  timezone: 'UTC',
  window: {
    state: 'open',
    opens_at: '2026-06-13T09:00:00Z',
    ends_at: '2026-06-13T13:00:00Z',
    grace_seconds: 0,
  },
};
const task = {
  id: 't1',
  stage_id: 's1',
  folder_name: 'image-classification',
  window: {
    state: 'open',
    opens_at: '2026-06-13T09:00:00Z',
    ends_at: '2026-06-13T12:00:00Z',
    closes_at: '2026-06-13T12:01:00Z',
    grace_seconds: 60,
  },
};
const taskRow = {
  task_id: 't1',
  daily_limit: 5,
  runs_left_today: 5,
  resets_at: '2026-06-14T00:00:00Z',
  period_limit: null,
  submit_paths: ['workspace'],
};
const myStatus = { max_active_runs: 2, final_selection_window_seconds: 900, tasks: [taskRow] };
const KEY = 'howto:u1:s1';

function renderPanel(props = {}) {
  return render(
    <HowThisRoundWorks
      storageKey={KEY}
      challenge={challenge}
      task={task}
      myStatus={myStatus}
      taskRow={taskRow}
      {...props}
    />,
  );
}

describe('howtoKey', () => {
  it('keys the panel by user and stage, or by competition without stages', () => {
    expect(howtoKey('u1', task, challenge)).toBe('howto:u1:s1');
    expect(howtoKey('u1', { stage_id: null }, challenge)).toBe('howto:u1:c1');
    expect(howtoKey('u1', null, challenge)).toBe('howto:u1:c1');
  });
});

describe('HowThisRoundWorks', () => {
  beforeEach(() => {
    // The shared setup stubs storage as a no-op; this panel needs one that remembers
    const store = new Map();
    vi.stubGlobal('localStorage', {
      getItem: (k) => store.get(k) ?? null,
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
      clear: () => store.clear(),
    });
    guide.howtoOpen = false;
    guide.closeHowto.mockClear();
    guide.openGuide.mockClear();
  });

  it('lists the rules of the stage from the server data', () => {
    renderPanel();
    expect(screen.getByRole('heading', { name: 'How this stage works' })).toBeInTheDocument();
    expect(screen.getByText(/Opens Jun 13, 2026, 09:00.*ends Jun 13, 2026, 12:00/)).toBeVisible();
    expect(screen.getByText(/up to 60 seconds after the end/)).toBeInTheDocument();
    expect(screen.getByText('5 runs per task per day; new runs from 00:00.')).toBeInTheDocument();
    expect(screen.getByText(/At most 2 of your runs wait or run/)).toBeInTheDocument();
    expect(screen.getByText(/Submit from your workspace: review solution.ipynb/)).toBeVisible();
    // The choice closes after the end plus the grace, as the server counts it
    expect(
      screen.getByText(
        /until 15 minutes after Jun 13, 2026, 12:01 \(UTC\), when the grace period ends, or after your last run/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/Equal scores share a rank/)).toBeInTheDocument();
    expect(screen.queryByText(/at most .* run per period/)).toBeNull();
  });

  it('adds the task period limit and the emergency upload when they apply', () => {
    renderPanel({
      taskRow: { ...taskRow, period_limit: 3, submit_paths: ['workspace', 'upload'] },
    });
    expect(screen.getByText('This task also allows at most 3 runs per period.')).toBeVisible();
    expect(screen.getByText(/the organisers also allow an emergency upload/)).toBeVisible();
  });

  it('numbers the submit steps of a workspace task, with its folder', () => {
    renderPanel({ task: { ...task, evaluation_mode: 'file' } });
    const steps = screen.getByTestId('howto-steps');
    expect(within(steps).getByRole('heading', { name: 'How to submit' })).toBeVisible();
    expect(
      within(steps)
        .getAllByRole('listitem')
        .map((item) => item.textContent),
    ).toEqual([
      'Open your workspace from the task.',
      'Work in image-classification/solution.ipynb; it must save submission.parquet.',
      'Press the green Run and submit button in the notebook. It runs every cell from the top and submits your files; if a cell fails, nothing changes.',
      'If JupyterLab says Prepared. Submit in LavBench, click Submit from workspace on the task here.',
    ]);
  });

  it('ends the steps of a notebook task with its review', () => {
    renderPanel();
    expect(
      within(screen.getByTestId('howto-steps')).getByText(
        'If JupyterLab says Prepared. Submit in LavBench, click Review solution.ipynb from your workspace on the task here, then Submit this notebook for Evaluation.',
      ),
    ).toBeVisible();
  });

  it('numbers no workspace steps when the task takes only uploads', () => {
    renderPanel({ taskRow: { ...taskRow, submit_paths: ['upload'] } });
    expect(screen.queryByTestId('howto-steps')).toBeNull();
  });

  it('explains the upload when the task has no workspace', () => {
    renderPanel({ taskRow: { ...taskRow, submit_paths: ['upload'] } });
    expect(screen.getByText(/Upload your notebook, choose its code cells/)).toBeVisible();
  });

  it('says when a task offers no way to submit instead of describing the upload', () => {
    renderPanel({ taskRow: { ...taskRow, submit_paths: [] } });
    expect(screen.getByText(/offers no way to submit right now/)).toBeInTheDocument();
    expect(screen.queryByText(/Upload your notebook/)).not.toBeInTheDocument();
  });

  it('tells a file task to submit its Parquet, not to pick cells', () => {
    renderPanel({ task: { ...task, evaluation_mode: 'file' } });
    expect(screen.getByText(/submit the submission.parquet it wrote/)).toBeVisible();
    expect(screen.queryByText(/code cells/)).toBeNull();
  });

  it('says only the sent cells run, against fresh task files', () => {
    renderPanel();
    expect(
      screen.getByText(/other files in your folder and data you changed are not used/),
    ).toBeVisible();
  });

  it('names no closing time for a stage without an end', () => {
    renderPanel({ task: { ...task, window: { ...task.window, ends_at: null, closes_at: null } } });
    expect(
      screen.getByText('Your final submission counts; without one, your best public score counts.'),
    ).toBeInTheDocument();
  });

  it('leaves out the grace line when there is no grace period', () => {
    renderPanel({ task: { ...task, window: { ...task.window, grace_seconds: 0 } } });
    expect(screen.queryByText(/after the end are still accepted/)).toBeNull();
  });

  it('stays closed once dismissed, per stage', () => {
    const { unmount } = renderPanel();
    fireEvent.click(screen.getByRole('button', { name: 'Got it' }));
    expect(screen.queryByTestId('howto-panel')).toBeNull();
    expect(window.localStorage.getItem(KEY)).toBe('1');
    expect(guide.closeHowto).toHaveBeenCalled();
    unmount();
    renderPanel();
    expect(screen.queryByTestId('howto-panel')).toBeNull();
    renderPanel({ storageKey: 'howto:u1:s2' });
    expect(screen.getByTestId('howto-panel')).toBeInTheDocument();
  });

  it('closes from its close button too', () => {
    renderPanel();
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(screen.queryByTestId('howto-panel')).toBeNull();
  });

  it('opens again from the competition bar after a dismissal', () => {
    window.localStorage.setItem(KEY, '1');
    guide.howtoOpen = true;
    renderPanel();
    expect(screen.getByTestId('howto-panel')).toBeInTheDocument();
  });

  it('links to the guide section on stages, times and limits', () => {
    renderPanel();
    fireEvent.click(screen.getByRole('button', { name: 'Read the competitor guide' }));
    expect(guide.openGuide).toHaveBeenCalledWith('competitor', '2');
  });
});
