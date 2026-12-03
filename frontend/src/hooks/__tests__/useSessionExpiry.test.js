import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import {
  useSessionExpiry,
  SESSION_WARNING_MS,
  SESSION_FINAL_WARNING_MS,
} from '../useSessionExpiry';

const NOW = Date.parse('2026-06-13T12:00:00Z');
const inMs = (ms) => new Date(NOW + ms).toISOString();

describe('useSessionExpiry', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  const setup = (expiresAt) => {
    const onExpire = vi.fn();
    const serverNow = () => Date.now();
    const hook = renderHook(() => useSessionExpiry(expiresAt, { serverNow, onExpire }));
    return { ...hook, onExpire };
  };

  it('gives no warning without an end', () => {
    const { result, onExpire } = setup(null);
    expect(result.current).toEqual({ warning: null, endsAtMs: null });
    expect(onExpire).not.toHaveBeenCalled();
  });

  it('warns at ten minutes, again at two, and expires at the end', () => {
    const { result, onExpire } = setup(inMs(SESSION_WARNING_MS + 60_000));
    expect(result.current.warning).toBeNull();
    act(() => vi.advanceTimersByTime(60_000 + 100));
    expect(result.current.warning).toBe('soon');
    act(() => vi.advanceTimersByTime(SESSION_WARNING_MS - SESSION_FINAL_WARNING_MS));
    expect(result.current.warning).toBe('final');
    expect(onExpire).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(SESSION_FINAL_WARNING_MS));
    expect(onExpire).toHaveBeenCalledTimes(1);
  });

  it('expires at once when the end has passed', () => {
    const { result, onExpire } = setup(inMs(-1000));
    expect(result.current.warning).toBe('final');
    expect(onExpire).toHaveBeenCalledTimes(1);
  });

  it('sets no timer for a session ending beyond the timer range', () => {
    const { onExpire } = setup(inMs(60 * 24 * 3_600_000));
    expect(vi.getTimerCount()).toBe(0);
    expect(onExpire).not.toHaveBeenCalled();
  });
});
