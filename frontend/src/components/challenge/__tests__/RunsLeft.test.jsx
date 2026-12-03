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

  it('warns when the daily runs are used up', () => {
    render(<RunsLeft row={{ ...row, runs_left_today: 0 }} timeZone="UTC" />);
    expect(screen.getByTestId('runs-left')).toHaveTextContent(
      'You have used all 5 runs for this task today. New runs from 00:00.',
    );
  });

  it('shows the task period limit while it has room', () => {
    render(<RunsLeft row={{ ...row, period_limit: 10, period_used: 4 }} timeZone="UTC" />);
    expect(screen.getByTestId('runs-left')).toHaveTextContent(
      'Task limit: 4 of 10 runs used in the current period.',
    );
  });

  it('says when the next run of a full period frees', () => {
    render(
      <RunsLeft
        row={{
          ...row,
          period_limit: 10,
          period_used: 10,
          period_resets_at: '2026-12-03T15:30:00Z',
        }}
        timeZone="UTC"
      />,
    );
    expect(screen.getByTestId('runs-left')).toHaveTextContent(
      "You have used all 10 runs of this task's period. The next run frees at 15:30.",
    );
  });
});
