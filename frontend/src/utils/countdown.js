const pad = (n) => String(n).padStart(2, '0');

/**
 * A countdown such as "26:02:03" or "05:09"; `compact` gives "1:02" from an hour up, for
 * narrow headers. Hours are not folded into days, so the text needs no translation.
 * @param {number} ms Time left; negative counts as zero
 * @param {{ compact?: boolean }} [options]
 * @returns {string}
 */
export function formatCountdown(ms, { compact = false } = {}) {
  const total = Math.max(0, Math.ceil(ms / 1000));
  const hours = Math.floor(total / 3_600);
  const minutes = Math.floor((total % 3_600) / 60);
  const seconds = total % 60;
  if (hours === 0) return `${pad(minutes)}:${pad(seconds)}`;
  return compact ? `${hours}:${pad(minutes)}` : `${pad(hours)}:${pad(minutes)}:${pad(seconds)}`;
}
