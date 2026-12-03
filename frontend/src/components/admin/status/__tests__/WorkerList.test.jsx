import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import WorkerList from '../WorkerList';
import { WORKERS } from './fixtures';

const UPDATED_AT = '2026-12-03T10:00:12Z';

describe('WorkerList', () => {
  it('lists the workers in a table with version, disk and heartbeat age', () => {
    render(<WorkerList workers={WORKERS} updatedAt={UPDATED_AT} timeZone="UTC" />);
    const table = screen.getByRole('table', { name: 'Workers' });
    const [header, first, second] = within(table).getAllByRole('row');
    expect(
      within(header)
        .getAllByRole('columnheader')
        .map((cell) => cell.textContent),
    ).toEqual([
      'Worker',
      'Type',
      'Queues',
      'Status',
      'Version',
      'Disk free',
      'Last heartbeat',
      'Concurrency',
      'CPU cores',
      'RAM',
      'GPU',
    ]);
    expect(
      within(first)
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual([
      'cpu@w1',
      'cpu',
      'cpu_queue, host_maintenance',
      'Online',
      '1.5.0+abc123',
      '48 GB',
      '12 seconds ago',
      '4',
      '8',
      '15.6 GB',
      'None',
    ]);
    expect(within(second).getByText('1.4.0')).toHaveClass('text-amber-300');
    expect(within(second).getByText(/Last problem .*: the Hugging Face cache/)).toBeInTheDocument();
  });

  it('renders one card per worker for phones', () => {
    render(<WorkerList workers={WORKERS} updatedAt={UPDATED_AT} timeZone="UTC" />);
    const cards = within(screen.getByTestId('worker-cards')).getAllByRole('listitem');
    expect(cards).toHaveLength(2);
    expect(within(cards[1]).getByRole('heading', { name: 'cpu@w3' })).toBeInTheDocument();
    expect(within(cards[1]).getByText('1.6 GB')).toBeInTheDocument();
  });

  it('flags a worker on other queue priorities', () => {
    const outdated = { ...WORKERS[0], priority_steps_match: false };
    render(<WorkerList workers={[outdated]} updatedAt={UPDATED_AT} timeZone="UTC" />);
    const table = screen.getByRole('table', { name: 'Workers' });
    expect(within(table).getByText('Update needed')).toBeInTheDocument();
  });

  it('explains what happens when no worker reports in', () => {
    render(<WorkerList workers={[]} updatedAt={UPDATED_AT} timeZone="UTC" />);
    expect(
      screen.getByText(
        'No worker has sent a heartbeat. Submissions wait in the queue until one does.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
  });
});
