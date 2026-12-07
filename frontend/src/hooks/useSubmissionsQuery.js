import { useRef } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import TaskService from '../services/TaskService';
import { requireOk, retryUnlessClientError } from '../services/apiResult';

// Staff watching one active submission's detail
export const ACTIVE_SUBMISSION_POLL_MS = 5_000;
// A competitor's own list; the log stream is the main signal, so it polls rarely
export const OWN_LIST_POLL_MIN_MS = 15_000;
export const OWN_LIST_POLL_MAX_MS = 30_000;
export const OWN_LIST_POLL_BACKOFF_CAP_MS = 120_000;

/**
 * Delay before the next poll of a competitor's own list.
 * @param {number} failures Fetches that failed in a row
 */
export function ownListPollMs(failures = 0) {
  const base = OWN_LIST_POLL_MIN_MS + Math.random() * (OWN_LIST_POLL_MAX_MS - OWN_LIST_POLL_MIN_MS);
  return Math.min(base * 2 ** failures, OWN_LIST_POLL_BACKOFF_CAP_MS);
}

const ACTIVE_STATUSES = new Set(['received', 'queued', 'running']);

/** @param {{ status?: string } | null | undefined} submission */
export function isActiveSubmission(submission) {
  return ACTIVE_STATUSES.has(submission?.status ?? '');
}

/** @param {{ items?: any[] } | undefined} data */
function activeCount(data) {
  return data?.items?.filter(isActiveSubmission).length ?? 0;
}

/**
 * Whether a submissions query failed because the finalised competition locks the
 * competitor's own submissions
 * @param {unknown} error
 */
export function isSubmissionsLocked(error) {
  return /** @type {{ code?: string } | null} */ (error)?.code === 'ERR_SUBMISSIONS_LOCKED';
}

/**
 * The signed-in competitor's own submissions for a task. The page polls every 15-30 s
 * while any of its submissions is received, queued or running, and stops once all are
 * finished.
 * @param {string | undefined} taskId
 * @param {number} [page]
 * @param {number} [perPage]
 * @param {{ enabled?: boolean }} [options]
 */
export function useSubmissionsQuery(taskId, page = 1, perPage = 10, options = {}) {
  const { enabled = true } = options;
  // TanStack resets its failure count at every new fetch, so the backoff keeps its own
  const failures = useRef(0);
  const queryClient = useQueryClient();
  const queryKey = ['submissions', taskId, page, perPage];
  return useQuery({
    queryKey,
    // The thrown ApiRequestError keeps the response code and message
    queryFn: () =>
      TaskService.getSubmissions(taskId, page, perPage)
        .then(requireOk)
        .then((res) => {
          failures.current = 0;
          // A run that ended may have given its run back: a refused file or a platform failure
          if (activeCount(res.data) < activeCount(queryClient.getQueryData(queryKey))) {
            queryClient.invalidateQueries({ queryKey: ['my-status'] });
          }
          return res.data;
        })
        .catch((error) => {
          failures.current += 1;
          throw error;
        }),
    enabled: enabled && !!taskId,
    retry: retryUnlessClientError,
    staleTime: 10_000,
    // React Query pauses interval refetches while the tab is hidden
    refetchInterval: (query) =>
      query.state.data?.items?.some(isActiveSubmission) ? ownListPollMs(failures.current) : false,
  });
}
