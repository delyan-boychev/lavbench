import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import QueuePosition, { queuePositionText } from '../QueuePosition';

const t = (key, options) => (options ? `${key}:${options.count}` : key);

describe('queuePositionText', () => {
  it('counts the runs ahead, not the place itself', () => {
    expect(queuePositionText(t, { status: 'queued', queue_position: 4 })).toBe(
      'submissions.queue_ahead:3',
    );
  });

  it('says next for the first place', () => {
    expect(queuePositionText(t, { status: 'queued', queue_position: 1 })).toBe(
      'submissions.queue_next',
    );
  });

  it('says the files of a received run are being collected', () => {
    expect(queuePositionText(t, { status: 'received', queue_position: null })).toBe(
      'submissions.collecting_files',
    );
  });

  it('is empty once the run has left the queue or has no place', () => {
    expect(queuePositionText(t, { status: 'running', queue_position: 1 })).toBe('');
    expect(queuePositionText(t, { status: 'queued', queue_position: null })).toBe('');
    expect(queuePositionText(t, null)).toBe('');
  });
});

describe('QueuePosition', () => {
  it('shows the runs ahead of a queued run', () => {
    render(<QueuePosition submission={{ status: 'queued', queue_position: 2 }} />);
    expect(screen.getByTestId('queue-position')).toHaveTextContent('About 1 run ahead of you');
  });

  it('shows the next run', () => {
    render(<QueuePosition submission={{ status: 'queued', queue_position: 1 }} />);
    expect(screen.getByTestId('queue-position')).toHaveTextContent('Next in the queue');
  });

  it('renders nothing for a run that is not queued', () => {
    const { container } = render(<QueuePosition submission={{ status: 'completed' }} />);
    expect(container).toBeEmptyDOMElement();
  });
});
