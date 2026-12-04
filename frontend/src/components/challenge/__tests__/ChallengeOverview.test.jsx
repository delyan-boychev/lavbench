import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import ChallengeOverview from '../ChallengeOverview';

describe('ChallengeOverview Component', () => {
  it('renders nothing when challenge is not provided', () => {
    const { container } = render(<ChallengeOverview challenge={null} />);
    expect(container.firstChild).toBeNull();
  });

  it('renders challenge title, description, window badge and limits', () => {
    const challenge = {
      title: 'Image Classification Benchmark',
      description: 'Classify images in a restricted RAM environment.',
      is_archived: false,
      max_eval_requests: 5,
      ram_limit_mb: 4096,
      time_limit_sec: 60,
      gpu_required: false,
      tasks: [1, 2],
      window: { state: 'open', results: 'pending' },
    };

    render(<ChallengeOverview challenge={challenge} />);

    expect(screen.getByText('Image Classification Benchmark')).toBeInTheDocument();
    expect(
      screen.getByText('Classify images in a restricted RAM environment.'),
    ).toBeInTheDocument();
    expect(screen.getByText('Open')).toBeInTheDocument();
    expect(screen.queryByText('Active')).toBeNull();

    // Verify stats cards are rendered
    expect(screen.getByText('Daily limit per task')).toBeInTheDocument();
    expect(screen.getByText('5 runs per task per day')).toBeInTheDocument();

    expect(screen.getByText('RAM Limit')).toBeInTheDocument();
    expect(screen.getByText('4 GB')).toBeInTheDocument(); // 4096 / 1024 = 4

    expect(screen.getByText('Time Limit')).toBeInTheDocument();
    expect(screen.getByText('60s')).toBeInTheDocument();

    expect(screen.getByText('Hardware')).toBeInTheDocument();
    expect(screen.getByText('CPU Only')).toBeInTheDocument();

    expect(screen.getByText('Tasks')).toBeInTheDocument();
    expect(screen.getByText('2')).toBeInTheDocument();
  });

  it('shows the results state of a closed competition and the GPU indicator', () => {
    const challenge = {
      title: 'GPU Task',
      description: 'Heavy models.',
      is_archived: true,
      window: { state: 'closed', results: 'published' },
      max_eval_requests: 10,
      ram_limit_mb: 8192,
      time_limit_sec: 300,
      gpu_required: true,
    };

    render(<ChallengeOverview challenge={challenge} />);

    expect(screen.getByText('Results published')).toBeInTheDocument();
    expect(screen.getByText('8 GB')).toBeInTheDocument();
    expect(screen.getByText('GPU Cluster')).toBeInTheDocument();
  });

  it('takes start and end from the window, and lists stages with their own window', () => {
    const challenge = {
      title: 'Timezone Challenge',
      description: 'Check dates and times.',
      is_archived: false,
      max_eval_requests: 5,
      ram_limit_mb: 2048,
      time_limit_sec: 30,
      gpu_required: false,
      start_time: '2026-06-01T08:00:00Z',
      end_time: '2026-06-30T08:00:00Z',
      timezone: 'Europe/Sofia',
      window: {
        state: 'open',
        opens_at: '2026-06-13T18:00:00Z',
        ends_at: '2026-06-14T18:00:00Z',
        results: 'pending',
      },
      stages: [
        {
          id: 1,
          stage_number: 1,
          title: 'Stage One',
          start_time: '2026-06-13T18:00:00Z',
          end_time: '2026-06-13T20:00:00Z',
          is_finalized: false,
          window: { state: 'closed', results: 'pending' },
        },
        {
          id: 2,
          stage_number: 2,
          title: 'Stage Two',
          start_time: '2026-06-14T06:00:00Z',
          end_time: '2026-06-14T17:00:00Z',
          window: { state: 'not_started', results: 'pending' },
        },
      ],
    };

    render(<ChallengeOverview challenge={challenge} />);

    // In Europe/Sofia (UTC+3 in June), 18:00 UTC is 21:00 Sofia time
    expect(
      screen.getAllByText(/Jun 13, 2026, 21:00 \(Europe\/Sofia\)/).length,
    ).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/Jun 14, 2026, 21:00 \(Europe\/Sofia\)/)).toBeInTheDocument();
    expect(screen.getByText(/Jun 13, 2026, 23:00 \(Europe\/Sofia\)/)).toBeInTheDocument();
    // The competition-wide times stay off the page
    expect(screen.queryByText(/Jun 1, 2026/)).toBeNull();
    expect(screen.queryByText(/Jun 30, 2026/)).toBeNull();
    expect(screen.getByText('Results pending')).toBeInTheDocument();
    expect(screen.getByText('Not started')).toBeInTheDocument();
    expect(screen.getByText(/Stage Two/)).toBeInTheDocument();
  });

  it('shows no stage list without stages', () => {
    render(<ChallengeOverview challenge={{ title: 'Solo', stages: [], ram_limit_mb: 1024 }} />);
    expect(screen.queryByText('Competition Stages')).toBeNull();
  });
});
