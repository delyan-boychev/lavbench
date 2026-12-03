import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useRetryAfter } from '../useRetryAfter';

describe('useRetryAfter', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  // The countdown re-arms after each render, so time passes a second at a time
  const pass = (seconds) => {
    for (let i = 0; i < seconds; i += 1) {
      act(() => {
        vi.advanceTimersByTime(1_000);
      });
    }
  };

  it('counts down the Retry-After of an error and ends on time', () => {
    const { result } = renderHook(() => useRetryAfter());
    act(() => result.current.wait({ retryAfter: 3 }));
    expect(result.current.secondsLeft).toBe(3);
    expect(result.current.waiting).toBe(true);
    pass(1);
    expect(result.current.secondsLeft).toBe(2);
    pass(2);
    expect(result.current.waiting).toBe(false);
    expect(result.current.secondsLeft).toBe(0);
  });

  it('caps a long wait at a minute by default', () => {
    const { result } = renderHook(() => useRetryAfter());
    act(() => result.current.wait({ retryAfter: 600 }));
    expect(result.current.secondsLeft).toBe(60);
  });

  it('keeps the full wait of a lock the server enforces', () => {
    const { result } = renderHook(() => useRetryAfter({ maxSeconds: Infinity }));
    act(() => result.current.wait({ retryAfter: 600 }));
    expect(result.current.secondsLeft).toBe(600);
  });

  it('ignores an error without a Retry-After', () => {
    const { result } = renderHook(() => useRetryAfter());
    act(() => result.current.wait({ retryAfter: null }));
    act(() => result.current.wait(undefined));
    expect(result.current.waiting).toBe(false);
  });
});
