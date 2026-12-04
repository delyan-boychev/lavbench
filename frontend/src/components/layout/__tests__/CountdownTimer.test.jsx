import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import CountdownTimer from '../CountdownTimer';

const clock = vi.hoisted(() => ({ now: 0 }));
vi.mock('../../../hooks/useServerClock', () => ({
  useServerNow: () => clock.now,
}));

const NOW = Date.parse('2026-06-13T12:00:00Z');
const at = (minutes) => new Date(NOW + minutes * 60_000).toISOString();

function makeWindow(overrides = {}) {
  return {
    state: 'open',
    opens_at: at(-60),
    ends_at: at(120),
    closes_at: at(121),
    grace_seconds: 60,
    results: 'pending',
    changes_at: at(120),
    ...overrides,
  };
}

const status = () => screen.getByRole('status');

describe('CountdownTimer', () => {
  beforeEach(() => {
    clock.now = NOW;
  });

  it('renders nothing without a window', () => {
    const { container } = render(<CountdownTimer window={null} />);
    expect(container.firstChild).toBeNull();
  });

  it('counts down to the end while open', () => {
    render(<CountdownTimer window={makeWindow()} />);
    expect(screen.getByText('Open')).toBeInTheDocument();
    expect(screen.getByText('Ends in')).toBeInTheDocument();
    expect(screen.getByTestId('countdown')).toHaveTextContent('Ends in2 h 00 min');
  });

  it('counts down to the opening before the start', () => {
    render(<CountdownTimer window={makeWindow({ state: 'not_started', opens_at: at(5) })} />);
    expect(screen.getByText('Not started')).toBeInTheDocument();
    expect(screen.getByText('Opens in')).toBeInTheDocument();
    expect(screen.getByTestId('countdown')).toHaveTextContent('Opens in5 min 00 s');
  });

  it('counts down to the close during the grace period', () => {
    render(<CountdownTimer window={makeWindow({ state: 'grace', closes_at: at(0.5) })} />);
    expect(screen.getByText('Grace period')).toBeInTheDocument();
    expect(screen.getByText('Closes in')).toBeInTheDocument();
    expect(screen.getByTestId('countdown')).toHaveTextContent('Closes in30 s');
  });

  it('shows only the state when frozen or closed', () => {
    const { rerender } = render(<CountdownTimer window={makeWindow({ state: 'frozen' })} />);
    expect(screen.getByText('Frozen')).toBeInTheDocument();
    expect(screen.queryByText(/\d+ (h|min|s)\b/)).toBeNull();
    rerender(<CountdownTimer window={makeWindow({ state: 'closed', results: 'published' })} />);
    expect(screen.getByText('Results published')).toBeInTheDocument();
    expect(screen.queryByText(/\d+ (h|min|s)\b/)).toBeNull();
  });

  it('never counts below zero', () => {
    clock.now = Date.parse(at(200));
    render(<CountdownTimer window={makeWindow()} />);
    expect(screen.getByTestId('countdown')).toHaveTextContent('Ends in0 s');
  });

  it('uses no colour-coded or flashing classes', () => {
    const { container } = render(<CountdownTimer window={makeWindow({ ends_at: at(2) })} />);
    expect(container.innerHTML).not.toMatch(/animate-|flash|text-red|text-rose/);
  });

  describe('screen reader announcements', () => {
    it('stays silent while the time ticks', () => {
      const win = makeWindow();
      const { rerender } = render(<CountdownTimer window={win} />);
      expect(status()).toHaveTextContent('');
      clock.now = NOW + 5_000;
      rerender(<CountdownTimer window={win} />);
      expect(status()).toHaveTextContent('');
    });

    it('announces the 10 and 1 minute marks once each', () => {
      const win = makeWindow({ ends_at: at(11) });
      const { rerender } = render(<CountdownTimer window={win} />);
      expect(status()).toHaveTextContent('');
      clock.now = Date.parse(at(1.5));
      rerender(<CountdownTimer window={win} />);
      expect(status()).toHaveTextContent('10 minutes left');
      clock.now = Date.parse(at(2));
      rerender(<CountdownTimer window={win} />);
      expect(status()).toHaveTextContent('10 minutes left');
      clock.now = Date.parse(at(10.5));
      rerender(<CountdownTimer window={win} />);
      expect(status()).toHaveTextContent('1 minute left');
    });

    it('announces a change of state', () => {
      const { rerender } = render(<CountdownTimer window={makeWindow()} />);
      rerender(<CountdownTimer window={makeWindow({ state: 'grace' })} />);
      expect(status()).toHaveTextContent('Grace period: submissions are still accepted');
      rerender(<CountdownTimer window={makeWindow({ state: 'closed' })} />);
      expect(status()).toHaveTextContent('Submissions are closed');
    });

    it('announces no minute marks before the start', () => {
      const win = makeWindow({ state: 'not_started', opens_at: at(11) });
      const { rerender } = render(<CountdownTimer window={win} />);
      clock.now = Date.parse(at(10.5));
      rerender(<CountdownTimer window={win} />);
      expect(status()).toHaveTextContent('');
    });
  });
});
