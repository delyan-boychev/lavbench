import { useQuery } from '@tanstack/react-query';
import api from '../services/ApiService';
import { requireOk, retryUnlessClientError } from '../services/apiResult';

// Only while the competitor has runs waiting or running; finished runs change nothing here
export const MY_STATUS_POLL_MS = 30_000;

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
    refetchInterval: (query) => (query.state.data?.active_runs > 0 ? MY_STATUS_POLL_MS : false),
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

/**
 * Whether the server counts no runs left today on the task, so picking a notebook or files
 * would only be refused.
 * @param {any} row The task's row of my-status
 */
export function noRunsLeftToday(row) {
  return row?.runs_left_today === 0;
}
