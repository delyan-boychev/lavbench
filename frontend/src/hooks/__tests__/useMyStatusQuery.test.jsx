import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import api from '../../services/ApiService';
import { MY_STATUS_POLL_MS, taskStatus, useMyStatusQuery } from '../useMyStatusQuery';

vi.mock('../../services/ApiService', () => ({
  default: { get: vi.fn() },
}));

function wrapper({ children }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const status = (activeRuns) => ({
  ok: true,
  status: 200,
  data: { active_runs: activeRuns, tasks: [{ task_id: 't1', runs_left_today: 3 }] },
});

describe('useMyStatusQuery', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('reads my-status of the challenge', async () => {
    api.get.mockResolvedValue(status(0));
    renderHook(() => useMyStatusQuery('c1'), { wrapper });
    await vi.advanceTimersByTimeAsync(0);
    expect(api.get).toHaveBeenCalledWith('/challenges/c1/my-status', expect.anything());
  });

  it('polls only while the competitor has runs waiting or running', async () => {
    api.get
      .mockResolvedValueOnce(status(1))
      .mockResolvedValueOnce(status(1))
      .mockResolvedValue(status(0));
    renderHook(() => useMyStatusQuery('c1'), { wrapper });
    await vi.advanceTimersByTimeAsync(0);
    expect(api.get).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(MY_STATUS_POLL_MS - 1);
    expect(api.get).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(api.get).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(MY_STATUS_POLL_MS);
    expect(api.get).toHaveBeenCalledTimes(3);

    await vi.advanceTimersByTimeAsync(MY_STATUS_POLL_MS * 4);
    expect(api.get).toHaveBeenCalledTimes(3);
  });

  it('refetches once when the first blocked task frees, instead of polling', async () => {
    const blocked = {
      ok: true,
      status: 200,
      data: {
        server_time: '2026-12-03T23:59:00Z',
        active_runs: 0,
        tasks: [
          { task_id: 't1', blocked: { resets_at: '2026-12-04T00:00:00Z' } },
          { task_id: 't2', blocked: { resets_at: '2026-12-04T05:00:00Z' } },
        ],
      },
    };
    api.get.mockResolvedValueOnce(blocked).mockResolvedValue(status(0));
    renderHook(() => useMyStatusQuery('c1'), { wrapper });
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(api.get).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(3_000);
    expect(api.get).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(MY_STATUS_POLL_MS * 4);
    expect(api.get).toHaveBeenCalledTimes(2);
  });

  it('asks nothing when disabled or without a challenge', async () => {
    renderHook(() => useMyStatusQuery('c1', { enabled: false }), { wrapper });
    renderHook(() => useMyStatusQuery(undefined), { wrapper });
    await vi.advanceTimersByTimeAsync(MY_STATUS_POLL_MS);
    expect(api.get).not.toHaveBeenCalled();
  });
});

describe('taskStatus', () => {
  const data = { tasks: [{ task_id: 7, runs_left_today: 2 }] };

  it('finds the row of a task, whatever the id type', () => {
    expect(taskStatus(data, '7')).toEqual(data.tasks[0]);
    expect(taskStatus(data, 7)).toEqual(data.tasks[0]);
  });

  it('is null without data or a matching row', () => {
    expect(taskStatus(data, 'x')).toBeNull();
    expect(taskStatus(undefined, '7')).toBeNull();
  });
});
