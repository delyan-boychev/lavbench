import { describe, it, expect } from 'vitest';
import { competitorKey } from '../competitorKey';

describe('competitorKey', () => {
  it('uses the user id when the server sends one', () => {
    expect(competitorKey({ id: 'u1', alias_id: 'Quiet Owl' })).toBe('u1');
  });

  it('falls back to the alias in alias views, where the id is null', () => {
    expect(competitorKey({ id: null, alias_id: 'Quiet Owl' })).toBe('Quiet Owl');
  });

  it('is null without a user', () => {
    expect(competitorKey(null)).toBeNull();
    expect(competitorKey({})).toBeNull();
  });
});
