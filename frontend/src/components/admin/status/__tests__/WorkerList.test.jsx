import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import WorkerList from '../WorkerList';
import { WORKERS } from './fixtures';

const UPDATED_AT = '2026-12-03T10:00:12Z';

/** The label and value pairs of one worker card. */
function facts(card) {
  const labels = within(card).getAllByRole('term');
  return Object.fromEntries(labels.map((dt) => [dt.textContent, dt.nextSibling.textContent]));
}

describe('WorkerList', () => {
  it('shows every fact of each worker under its full name, without a scrolling table', () => {
    render(<WorkerList workers={WORKERS} updatedAt={UPDATED_AT} timeZone="UTC" />);
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
    const cards = within(screen.getByTestId('worker-cards')).getAllByRole('listitem');
    expect(cards).toHaveLength(2);

    expect(within(cards[0]).getByRole('heading', { name: 'cpu@w1' })).toBeInTheDocument();
    expect(within(cards[0]).getByText('Online')).toBeInTheDocument();
    expect(facts(cards[0])).toEqual({
      Type: 'CPU',
      Queues: 'cpu_queue, host_maintenance',
      Version: '1.5.0+abc123',
      'Disk free': '48 GB',
      'Last heartbeat': '12 seconds ago',
      Concurrency: '4',
      'CPU cores': '8',
      RAM: '15.6 GB',
      GPU: 'None',
    });

    expect(within(cards[1]).getByRole('heading', { name: 'cpu@w3' })).toBeInTheDocument();
    expect(within(cards[1]).getByText('1.6 GB')).toBeInTheDocument();
    expect(within(cards[1]).getByText('1.4.0')).toHaveClass('text-amber-300');
    expect(
      within(cards[1]).getByText(/Last problem .*: the Hugging Face cache/),
    ).toBeInTheDocument();
  });

  it('flags a worker on other queue priorities', () => {
    const outdated = { ...WORKERS[0], priority_steps_match: false };
    render(<WorkerList workers={[outdated]} updatedAt={UPDATED_AT} timeZone="UTC" />);
    expect(screen.getByText('Update needed')).toBeInTheDocument();
  });

  it('explains what happens when no worker reports in', () => {
    render(<WorkerList workers={[]} updatedAt={UPDATED_AT} timeZone="UTC" />);
    expect(
      screen.getByText(
        'No worker has sent a heartbeat. Submissions wait in the queue until one does.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByTestId('worker-cards')).not.toBeInTheDocument();
  });
});
