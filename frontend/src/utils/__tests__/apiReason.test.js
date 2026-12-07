import { describe, expect, it, vi } from 'vitest';
import { reasonText } from '../apiReason';

describe('reasonText', () => {
  it('translates a machine reason with its fields, the English detail as the fallback', () => {
    const t = vi.fn(() => 'translated');
    expect(reasonText(t, { reason: 'row_count', rows: 3, detail: 'English' })).toBe('translated');
    expect(t).toHaveBeenCalledWith('api_reasons.row_count', {
      reason: 'row_count',
      rows: 3,
      detail: 'English',
      defaultValue: 'English',
    });
  });

  it('shows the detail without a reason, and nothing without either', () => {
    const t = vi.fn();
    expect(reasonText(t, { detail: 'English' })).toBe('English');
    expect(reasonText(t, {})).toBe('');
    expect(t).not.toHaveBeenCalled();
  });
});
