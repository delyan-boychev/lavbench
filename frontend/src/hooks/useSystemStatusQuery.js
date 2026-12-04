import { useQuery } from '@tanstack/react-query';
import api from '../services/ApiService';
import { requireOk } from '../services/apiResult';

/**
 * @typedef {import('../types/api').paths['/api/admin/system-status']['get']['responses']['200']['content']['application/json']} SystemStatus
 */

export const SYSTEM_STATUS_POLL_MS = 15_000;

// The admin gets the full snapshot; the jury gets its projection of the same snapshot
const ROUTES = { admin: '/admin/system-status', jury: '/jury/system-status' };

/**
 * Poll the system status for the given staff role.
 * @param {{ role?: string, enabled?: boolean }} [options]
 * @returns {import('@tanstack/react-query').UseQueryResult<SystemStatus, Error>}
 */
export function useSystemStatusQuery({ role = 'admin', enabled = true } = {}) {
  const route = ROUTES[role];
  return useQuery({
    queryKey: ['system-status', role],
    queryFn: async ({ signal }) => {
      const res = requireOk(await api.get(route, { signal }));
      return /** @type {SystemStatus} */ (res.data);
    },
    enabled: enabled && Boolean(route),
    staleTime: SYSTEM_STATUS_POLL_MS,
    refetchInterval: SYSTEM_STATUS_POLL_MS,
    // A hidden tab does not poll; focusing it refetches once the data is stale
    refetchIntervalInBackground: false,
  });
}

/**
 * The sidebar count: errors when there are any, else warnings.
 * @param {{ severity: string }[] | undefined} alerts
 * @returns {{ count: number, severity: 'error' | 'warning' | null }}
 */
export function alertBadge(alerts) {
  const list = Array.isArray(alerts) ? alerts : [];
  const errors = list.filter((alert) => alert.severity === 'error').length;
  if (errors) return { count: errors, severity: 'error' };
  return { count: list.length, severity: list.length ? 'warning' : null };
}
