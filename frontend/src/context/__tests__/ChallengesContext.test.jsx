import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ChallengesProvider, nextWindowChangeMs } from '../ChallengesContext';

let mockChallenges = [];
vi.mock('../../hooks/useChallengesQuery', () => ({
  useChallengesQuery: () => ({ data: mockChallenges, isLoading: false }),
}));

let mockOffsetMs = 0;
vi.mock('../../hooks/useServerClock', () => ({
  useServerClock: () => ({ serverNow: () => Date.now() + mockOffsetMs }),
}));

const NOW = Date.parse('2026-06-13T12:00:00Z');
const at = (seconds) => new Date(NOW + seconds * 1000).toISOString();

describe('nextWindowChangeMs', () => {
  it('takes the earliest change over challenge, stage and task windows', () => {
    const challenges = [
      {
        window: { changes_at: at(600) },
        stages: [{ window: { changes_at: at(300) } }],
        tasks: [{ window: { changes_at: at(120) } }, { window: null }],
      },
      { window: { changes_at: at(60) } },
    ];
    expect(nextWindowChangeMs(challenges)).toBe(NOW + 60_000);
  });

  it('is infinite when no window changes again', () => {
    expect(nextWindowChangeMs([{ window: { changes_at: null } }])).toBe(Infinity);
    expect(nextWindowChangeMs(undefined)).toBe(Infinity);
  });
});

describe('ChallengesProvider window refetch', () => {
  let queryClient;

  function renderProvider() {
    return render(
      <QueryClientProvider client={queryClient}>
        <ChallengesProvider userId="u1">
          <span />
        </ChallengesProvider>
      </QueryClientProvider>,
    );
  }

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
    vi.spyOn(Math, 'random').mockReturnValue(0);
    queryClient = new QueryClient();
    vi.spyOn(queryClient, 'invalidateQueries');
    mockOffsetMs = 0;
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('refetches the list just after the next window change', () => {
    mockChallenges = [{ id: 'c1', window: { changes_at: at(60) }, tasks: [] }];
    renderProvider();

    act(() => vi.advanceTimersByTime(60_000));
    expect(queryClient.invalidateQueries).not.toHaveBeenCalled();
    // The jitter adds at least half a second
    act(() => vi.advanceTimersByTime(500));
    expect(queryClient.invalidateQueries).toHaveBeenCalledWith({ queryKey: ['challenges'] });
  });

  it('follows the server clock, not the computer clock', () => {
    mockChallenges = [{ id: 'c1', window: { changes_at: at(60) }, tasks: [] }];
    // The server is 30 s ahead of this computer
    mockOffsetMs = 30_000;
    renderProvider();

    act(() => vi.advanceTimersByTime(30_500));
    expect(queryClient.invalidateQueries).toHaveBeenCalledWith({ queryKey: ['challenges'] });
  });

  it('schedules nothing for a change already past, so a wrong clock cannot loop', () => {
    mockChallenges = [{ id: 'c1', window: { changes_at: at(-10) }, tasks: [] }];
    renderProvider();

    act(() => vi.advanceTimersByTime(10 * 60_000));
    expect(queryClient.invalidateQueries).not.toHaveBeenCalled();
  });
});
