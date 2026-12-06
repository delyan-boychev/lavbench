import { useQuery } from '@tanstack/react-query';
import api from '../services/ApiService';
import { requireOk, retryUnlessClientError } from '../services/apiResult';

// Only while the competitor has runs waiting or running; finished runs change nothing here
export const MY_STATUS_POLL_MS = 30_000;
const MAX_TIMEOUT_MS = 2 ** 31 - 1;
// One draw per page spreads refetches at a shared midnight; a changing interval restarts the timer
const UNBLOCK_JITTER_MS = 500 + Math.random() * 2500;

/**
 * Milliseconds from the server's time until the first blocked task frees, or Infinity.
 * @param {any} status
 */
export function msUntilUnblocked(status) {
  const now = Date.parse(status?.server_time);
  let next = Infinity;
  for (const row of status?.tasks ?? []) {
    const at = Date.parse(row.blocked?.resets_at);
    if (at < next) next = at;
  }
  return next - now;
}

/** @param {any} status */
function refetchInterval(status) {
  if (status?.active_runs > 0) return MY_STATUS_POLL_MS;
  const wait = msUntilUnblocked(status);
  if (!Number.isFinite(wait)) return false;
  return Math.min(Math.max(wait, 0) + UNBLOCK_JITTER_MS, MAX_TIMEOUT_MS);
}

/**
 * The competitor's runs left per task, active runs and queue places, from the same rules as
 * the submit gate. Submits, kills and finished runs invalidate it.
 * @param {string | undefined} challengeId
 * @param {{ enabled?: boolean }} [options]
 */
export function useMyStatusQuery(challengeId, { enabled = true } = {}) {
  return useQuery({
    queryKey: ['my-status', challengeId],
    queryFn: async ({ signal }) => {
      const res = requireOk(await api.get(`/challenges/${challengeId}/my-status`, { signal }));
      return res.data;
    },
    enabled: enabled && Boolean(challengeId),
    staleTime: 10_000,
    retry: retryUnlessClientError,
    refetchInterval: (query) => refetchInterval(query.state.data),
  });
}

/**
 * One task's row of the competitor's status.
 * @param {any} status
 * @param {string | undefined} taskId
 */
export function taskStatus(status, taskId) {
  return status?.tasks?.find((row) => String(row.task_id) === String(taskId)) ?? null;
}
