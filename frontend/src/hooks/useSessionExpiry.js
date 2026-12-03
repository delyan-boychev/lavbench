import { useEffect, useState } from 'react';

// Warn ten and two minutes before the session ends, as GOV.UK's timeout pattern does
export const SESSION_WARNING_MS = 10 * 60_000;
export const SESSION_FINAL_WARNING_MS = 2 * 60_000;
const MAX_TIMEOUT_MS = 2 ** 31 - 1;

/**
 * Where a session stands: no warning, the first warning, the last warning, or ended. A timer
 * wakes only at those three moments, so nothing ticks while the session is far from its end.
 * @param {string | null | undefined} expiresAt ISO end of the session, from the server
 * @param {{ serverNow: () => number, onExpire: () => void }} options
 * @returns {{ warning: null | 'soon' | 'final', endsAtMs: number | null }}
 */
export function useSessionExpiry(expiresAt, { serverNow, onExpire }) {
  const endsAtMs = expiresAt ? Date.parse(expiresAt) : null;
  const [nowMs, setNowMs] = useState(() => serverNow());

  useEffect(() => {
    if (endsAtMs === null || Number.isNaN(endsAtMs)) return undefined;
    const left = endsAtMs - serverNow();
    if (left <= 0) {
      onExpire();
      return undefined;
    }
    const delay = Math.min(
      ...[left - SESSION_WARNING_MS, left - SESSION_FINAL_WARNING_MS, left].filter((d) => d > 0),
    );
    if (delay > MAX_TIMEOUT_MS) return undefined;
    const timer = setTimeout(() => setNowMs(serverNow()), delay + 50);
    return () => clearTimeout(timer);
  }, [endsAtMs, nowMs, serverNow, onExpire]);

  if (endsAtMs === null || Number.isNaN(endsAtMs)) return { warning: null, endsAtMs: null };
  const left = endsAtMs - nowMs;
  const warning =
    left <= SESSION_FINAL_WARNING_MS ? 'final' : left <= SESSION_WARNING_MS ? 'soon' : null;
  return { warning, endsAtMs };
}
