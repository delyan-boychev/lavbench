import { describe, it, expect } from 'vitest';
import { formatCountdown } from '../countdown';

describe('formatCountdown', () => {
  it('shows minutes and seconds under an hour', () => {
    expect(formatCountdown(5 * 60_000 + 9_000)).toBe('05:09');
  });

  it('rounds a partial second up, so zero shows only at the end', () => {
    expect(formatCountdown(1)).toBe('00:01');
  });

  it('counts hours past a day instead of folding them into days', () => {
    expect(formatCountdown((26 * 3600 + 2 * 60 + 3) * 1000)).toBe('26:02:03');
  });

  it('drops the seconds from an hour up when compact', () => {
    expect(formatCountdown((3600 + 2 * 60 + 3) * 1000, { compact: true })).toBe('1:02');
    expect(formatCountdown(59_000, { compact: true })).toBe('00:59');
  });

  it('treats a passed time as zero', () => {
    expect(formatCountdown(-5_000)).toBe('00:00');
  });
});
