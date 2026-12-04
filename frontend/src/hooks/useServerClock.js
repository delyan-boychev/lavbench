import { useCallback, useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import api from '../services/ApiService';
import { requireOk } from '../services/apiResult';

export const CLOCK_REFRESH_MS = 5 * 60_000;
const SAMPLES_KEPT = 3;
const CLOCK_KEY = ['server-clock'];

/**
 * One clock reading by Cristian's algorithm: the server time minus the midpoint of the request.
 * @param {number} sentMs
 * @param {number} receivedMs
 * @param {string} serverTime ISO time the server put in its answer
 */
export function clockSample(sentMs, receivedMs, serverTime) {
  return {
    offsetMs: Date.parse(serverTime) - (sentMs + receivedMs) / 2,
    roundTripMs: receivedMs - sentMs,
  };
}

/** The offset of the reading with the shortest round trip, the least skewed by the network. */
export function bestOffset(samples) {
  if (!samples.length) return 0;
  return samples.reduce((best, s) => (s.roundTripMs < best.roundTripMs ? s : best)).offsetMs;
}

/**
 * The server clock: `serverNow()` is the server's time in ms, so countdowns and refetches
 * follow the server even when the computer's clock is wrong. One query is shared by the app.
 */
export function useServerClock({ enabled = true } = {}) {
  const queryClient = useQueryClient();
  const { data } = useQuery({
    queryKey: CLOCK_KEY,
    queryFn: async ({ signal }) => {
      const sentMs = Date.now();
      const res = requireOk(await api.get('/status', { signal }));
      const sample = clockSample(sentMs, Date.now(), res.data.server_time);
      const cached = /** @type {{ samples?: any[] } | undefined} */ (
        queryClient.getQueryData(CLOCK_KEY)
      );
      const previous = cached?.samples ?? [];
      const samples = [...previous, sample].slice(-SAMPLES_KEPT);
      return { samples, offsetMs: bestOffset(samples) };
    },
    enabled,
    staleTime: CLOCK_REFRESH_MS,
    refetchInterval: CLOCK_REFRESH_MS,
    // A computer waking from sleep may have a wrong clock until it syncs
    refetchOnWindowFocus: 'always',
  });
  const offsetMs = data?.offsetMs ?? 0;
  const serverNow = useCallback(() => Date.now() + offsetMs, [offsetMs]);
  return { offsetMs, serverNow, synced: Boolean(data) };
}

/**
 * The server time in ms, re-read once a second while `enabled`; for clocks and countdowns.
 * @param {{ enabled?: boolean }} [options]
 */
export function useServerNow({ enabled = true } = {}) {
  const { serverNow } = useServerClock();
  const [nowMs, setNowMs] = useState(serverNow);
  useEffect(() => {
    if (!enabled) return undefined;
    setNowMs(serverNow()); // eslint-disable-line react-hooks/set-state-in-effect
    const timer = setInterval(() => setNowMs(serverNow()), 1000);
    return () => clearInterval(timer);
  }, [enabled, serverNow]);
  return nowMs;
}
