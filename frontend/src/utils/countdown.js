const pad = (n) => String(n).padStart(2, '0');

/**
 * A countdown with its units, such as "47 h 45 min", "12 min 05 s" or "55 s": the two largest
 * units, so "47:45" can never be read as minutes. Hours are not folded into days.
 * @param {number} ms Time left; negative counts as zero
 * @param {(key: string, options?: Record<string, unknown>) => string} t
 * @returns {string}
 */
export function formatCountdown(ms, t) {
  const total = Math.max(0, Math.ceil(ms / 1000));
  const hours = Math.floor(total / 3_600);
  const minutes = Math.floor((total % 3_600) / 60);
  const seconds = total % 60;
  if (hours > 0) return t('common.countdown.hours_minutes', { hours, minutes: pad(minutes) });
  if (minutes > 0) {
    return t('common.countdown.minutes_seconds', { minutes, seconds: pad(seconds) });
  }
  return t('common.countdown.seconds', { seconds });
}
