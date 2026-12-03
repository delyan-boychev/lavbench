import { describe, it, expect } from 'vitest';
import { alertBadge } from '../useSystemStatusQuery';

describe('alertBadge', () => {
  it('counts errors when there are any', () => {
    expect(
      alertBadge([{ severity: 'warning' }, { severity: 'error' }, { severity: 'error' }]),
    ).toEqual({ count: 2, severity: 'error' });
  });

  it('counts warnings otherwise', () => {
    expect(alertBadge([{ severity: 'warning' }])).toEqual({ count: 1, severity: 'warning' });
  });

  it('is empty without alerts or data', () => {
    expect(alertBadge([])).toEqual({ count: 0, severity: null });
    expect(alertBadge(undefined)).toEqual({ count: 0, severity: null });
  });
});
