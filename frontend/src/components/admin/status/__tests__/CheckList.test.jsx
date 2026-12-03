import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import CheckList from '../CheckList';
import { CHECKS } from './fixtures';

function row(name) {
  return screen.getByTestId(`check-${name}`);
}

describe('CheckList', () => {
  it('shows every check with its status badge and readings', () => {
    render(<CheckList checks={CHECKS} timeZone="UTC" />);
    expect(within(row('database')).getByText('OK')).toBeInTheDocument();
    expect(row('database')).toHaveTextContent('3 ms');
    expect(row('broker_redis')).toHaveTextContent('41% memory, AOF ok');
    expect(within(row('scheduler')).getByText('Error')).toBeInTheDocument();
    expect(row('scheduler')).toHaveTextContent(
      'Last tick 11 minutes ago; internal workers: 1, long-task workers: 1',
    );
    expect(row('backups')).toHaveTextContent(
      'Database 6 minutes ago, full 3 hours ago, 120 GB free',
    );
    expect(row('server_disk')).toHaveTextContent('uploads: 410 GB free');
    expect(row('workers')).toHaveTextContent('2 of 2 online; 8 of 8 slots busy');
  });

  it('shows an unknown check without a stale reading', () => {
    render(<CheckList checks={CHECKS} timeZone="UTC" />);
    expect(within(row('nanocolab')).getByText('Unknown')).toBeInTheDocument();
    expect(row('nanocolab')).toHaveTextContent('No reading');
    expect(within(row('nanocolab')).queryByText(/Reading from/)).not.toBeInTheDocument();
  });

  it('shows the time of each reading', () => {
    render(<CheckList checks={CHECKS} timeZone="UTC" />);
    const time = within(row('scheduler')).getByText(/Reading from/);
    expect(time.tagName).toBe('TIME');
    expect(time).toHaveAttribute('dateTime', '2026-12-03T09:49:00Z');
  });

  it('leaves out nanoColab when it is off', () => {
    render(<CheckList checks={{ ...CHECKS, nanocolab: null }} timeZone="UTC" />);
    expect(screen.queryByTestId('check-nanocolab')).not.toBeInTheDocument();
  });

  it('says when nanoColab last failed', () => {
    const nanocolab = {
      status: 'error',
      observed: { ok_age_seconds: 240, unavailable_error: 'timeout' },
      at: '2026-12-03T09:56:00Z',
    };
    render(<CheckList checks={{ ...CHECKS, nanocolab }} timeZone="UTC" />);
    expect(row('nanocolab')).toHaveTextContent('Last contact 4 minutes ago. Last error: timeout');
  });
});
