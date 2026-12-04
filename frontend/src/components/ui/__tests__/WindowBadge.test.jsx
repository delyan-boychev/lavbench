import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import WindowBadge, { windowBadgeStatus } from '../WindowBadge';

describe('windowBadgeStatus', () => {
  it('maps each open state to its badge', () => {
    expect(windowBadgeStatus({ state: 'not_started' })).toBe('window_not_started');
    expect(windowBadgeStatus({ state: 'open' })).toBe('window_open');
    expect(windowBadgeStatus({ state: 'grace' })).toBe('window_grace');
    expect(windowBadgeStatus({ state: 'frozen' })).toBe('window_frozen');
  });

  it('shows the results once closed', () => {
    expect(windowBadgeStatus({ state: 'closed', results: 'pending' })).toBe('results_pending');
    expect(windowBadgeStatus({ state: 'closed', results: 'final' })).toBe('results_final');
    expect(windowBadgeStatus({ state: 'closed', results: 'published' })).toBe('results_published');
    expect(windowBadgeStatus({ state: 'closed' })).toBe('results_pending');
  });

  it('has nothing to show without a known state', () => {
    expect(windowBadgeStatus(null)).toBeNull();
    expect(windowBadgeStatus({})).toBeNull();
    expect(windowBadgeStatus({ state: 'mystery' })).toBeNull();
  });
});

describe('WindowBadge', () => {
  it('renders the state in words', () => {
    render(<WindowBadge window={{ state: 'grace' }} />);
    expect(screen.getByText('Grace period')).toBeInTheDocument();
  });

  it('never uses staff words for a closed stage', () => {
    render(<WindowBadge window={{ state: 'closed', results: 'pending' }} />);
    expect(screen.getByText('Results pending')).toBeInTheDocument();
    expect(screen.queryByText(/Grading|Internal|Public/)).toBeNull();
  });

  it('renders nothing without a window', () => {
    const { container } = render(<WindowBadge window={undefined} />);
    expect(container.firstChild).toBeNull();
  });
});
