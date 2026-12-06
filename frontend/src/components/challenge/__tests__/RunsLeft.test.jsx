import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import RunsLeft from '../RunsLeft';

const row = {
  daily_limit: 5,
  runs_left_today: 3,
  resets_at: '2026-12-04T00:00:00Z',
  period_limit: null,
  period_used: 0,
  period_resets_at: null,
};

describe('RunsLeft', () => {
  it('renders nothing before my-status loads', () => {
    const { container } = render(<RunsLeft row={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('shows the runs left today and when new ones come, on the competition clock', () => {
    render(<RunsLeft row={row} timeZone="Europe/Sofia" />);
    expect(screen.getByTestId('runs-left')).toHaveTextContent(
      '3 of 5 runs left today on this task; new runs from 02:00.',
    );
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it("shows the server's reason when a new run would be refused", () => {
    const blocked = {
      code: 'ERR_DAILY_LIMIT_REACHED',
      limit: 5,
      resets_at: '2026-12-04T00:00:00Z',
    };
    render(<RunsLeft row={{ ...row, runs_left_today: 0, blocked }} timeZone="UTC" />);
    const box = screen.getByTestId('runs-left');
    expect(box).toHaveTextContent('You have used all 5 runs for this task today.');
    expect(box).not.toHaveTextContent('runs left today');
  });

  it('shows the task period limit while it has room', () => {
    render(<RunsLeft row={{ ...row, period_limit: 10, period_used: 4 }} timeZone="UTC" />);
    expect(screen.getByTestId('runs-left')).toHaveTextContent(
      'Task limit: 4 of 10 runs used in the current period.',
    );
  });

  it('warns of a full task period although runs are left today', () => {
    const blocked = {
      code: 'ERR_TASK_LIMIT_REACHED',
      limit: 10,
      resets_at: '2026-12-03T15:30:00Z',
    };
    render(
      <RunsLeft row={{ ...row, period_limit: 10, period_used: 10, blocked }} timeZone="UTC" />,
    );
    expect(screen.getByTestId('runs-left')).toHaveTextContent(
      "You have used all 10 runs of this task's period.",
    );
  });

  it('warns of the active-run limit, which frees with no set time', () => {
    const blocked = { code: 'ERR_TOO_MANY_ACTIVE_RUNS', limit: 3, resets_at: null };
    render(<RunsLeft row={{ ...row, blocked }} timeZone="UTC" />);
    expect(screen.getByTestId('runs-left')).toHaveTextContent(
      'You already have 3 runs waiting or running.',
    );
  });
});
