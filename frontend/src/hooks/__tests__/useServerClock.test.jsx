import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, waitFor, act } from '@testing-library/react';
import { QueryClientProvider } from '@tanstack/react-query';
import { createTestQueryClient } from '../../test-utils';
import { clockSample, bestOffset, useServerClock, useServerNow } from '../useServerClock';
import api from '../../services/ApiService';

vi.mock('../../services/ApiService', () => ({ default: { get: vi.fn() } }));

const wrapper = ({ children }) => (
  <QueryClientProvider client={createTestQueryClient()}>{children}</QueryClientProvider>
);

describe('clockSample', () => {
  it('measures the offset against the middle of the round trip', () => {
    const sample = clockSample(1_000, 1_200, new Date(6_100).toISOString());
    expect(sample).toEqual({ offsetMs: 5_000, roundTripMs: 200 });
  });
});

describe('bestOffset', () => {
  it('trusts the reading with the shortest round trip', () => {
    expect(
      bestOffset([
        { offsetMs: 900, roundTripMs: 400 },
        { offsetMs: 1_000, roundTripMs: 40 },
        { offsetMs: 1_100, roundTripMs: 300 },
      ]),
    ).toBe(1_000);
  });

  it('is zero without readings', () => {
    expect(bestOffset([])).toBe(0);
  });
});

describe('useServerClock', () => {
  beforeEach(() => {
    api.get.mockReset();
  });

  it('follows the server when the computer clock is behind', async () => {
    const now = Date.now();
    api.get.mockResolvedValue({
      ok: true,
      status: 200,
      data: { server_time: new Date(now + 60_000).toISOString() },
    });
    const { result } = renderHook(() => useServerClock(), { wrapper });
    expect(result.current.synced).toBe(false);
    expect(result.current.offsetMs).toBe(0);
    await waitFor(() => expect(result.current.synced).toBe(true));
    expect(api.get).toHaveBeenCalledWith('/status', expect.anything());
    expect(result.current.offsetMs).toBeGreaterThan(59_000);
    expect(result.current.offsetMs).toBeLessThan(61_000);
    expect(result.current.serverNow() - Date.now()).toBe(result.current.offsetMs);
  });

  it('does not ask the server while disabled', () => {
    const { result } = renderHook(() => useServerClock({ enabled: false }), { wrapper });
    expect(api.get).not.toHaveBeenCalled();
    expect(result.current.synced).toBe(false);
  });
});

describe('useServerNow', () => {
  beforeEach(() => {
    api.get.mockReset();
    api.get.mockReturnValue(new Promise(() => {}));
    vi.useFakeTimers();
    vi.setSystemTime(Date.parse('2026-06-13T12:00:00Z'));
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('ticks once a second', () => {
    const { result } = renderHook(() => useServerNow(), { wrapper });
    const start = result.current;
    act(() => vi.advanceTimersByTime(1_000));
    expect(result.current - start).toBe(1_000);
  });

  it('stands still while disabled', () => {
    const { result } = renderHook(() => useServerNow({ enabled: false }), { wrapper });
    const start = result.current;
    act(() => vi.advanceTimersByTime(3_000));
    expect(result.current).toBe(start);
  });
});
