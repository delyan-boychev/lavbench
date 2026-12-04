import { describe, it, expect } from 'vitest';
import en from '../../../public/locales/en/translation.json';
import { formatCountdown } from '../countdown';

// The units come from the English locale, filled the way i18next fills them
const t = (key, values) =>
  key
    .split('.')
    .reduce((node, part) => node[part], en)
    .replace(/{{(\w+)}}/g, (_, name) => values[name]);

describe('formatCountdown', () => {
  it('shows hours and minutes from an hour up', () => {
    expect(formatCountdown((47 * 3600 + 45 * 60 + 12) * 1000, t)).toBe('47 h 45 min');
    expect(formatCountdown((3600 + 2 * 60) * 1000, t)).toBe('1 h 02 min');
  });

  it('shows minutes and seconds under an hour', () => {
    expect(formatCountdown((12 * 60 + 5) * 1000, t)).toBe('12 min 05 s');
  });

  it('shows only seconds under a minute', () => {
    expect(formatCountdown(55_000, t)).toBe('55 s');
  });

  it('rounds a partial second up, so zero shows only at the end', () => {
    expect(formatCountdown(1, t)).toBe('1 s');
    expect(formatCountdown(59_500, t)).toBe('1 min 00 s');
  });

  it('counts hours past a day instead of folding them into days', () => {
    expect(formatCountdown((26 * 3600 + 2 * 60 + 3) * 1000, t)).toBe('26 h 02 min');
  });

  it('treats a passed time as zero', () => {
    expect(formatCountdown(-5_000, t)).toBe('0 s');
  });
});
