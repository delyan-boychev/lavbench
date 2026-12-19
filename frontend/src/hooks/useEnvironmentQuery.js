import { useQuery } from '@tanstack/react-query';
import EnvironmentService from '../services/EnvironmentService';
import { requireOk, retryUnlessClientError } from '../services/apiResult';
import { LIVE_QUERY_OPTIONS } from './useSSEInvalidation';

export const environmentKeys = {
  challenge: (challengeId) => ['environment', String(challengeId)],
  list: (challengeId) => ['environment', String(challengeId), 'list'],
  workspaces: (challengeId, environmentId) => [
    'environment',
    String(challengeId),
    'workspaces',
    String(environmentId),
  ],
  catalog: ['workspace-catalog'],
  task: (challengeId, taskId) => ['environment', String(challengeId), 'task', String(taskId)],
};

/**
 * Off (404), not enabled (409) or not visible (403): the UI then shows nothing.
 * @param {unknown} error
 */
export function isEnvironmentHidden(error) {
  const status = /** @type {{ status?: number } | null} */ (error)?.status;
  return status === 403 || status === 404 || status === 409;
}

/**
 * True once the catalog has loaded and says nanoColab is on; never while it loads or fails.
 * @param {{ data?: { available?: boolean } }} catalog
 */
export function workspacesOffered(catalog) {
  return catalog.data?.available === true;
}

export const dataOf = (promise) => promise.then(requireOk).then((res) => res.data);

/**
 * @typedef {{
 *   refetchInterval?: number | false,
 *   refetchOnMount?: boolean | 'always',
 *   enabled?: boolean,
 * }} LiveOptions
 */

/** @typedef {{ environments: any[], setting_locked: boolean, environment_locked: boolean }} EnvironmentList */

/**
 * The environment list: each stage's environment, or the competition's when it has no stages,
 * whether the competition's setting is locked and whether every environment is frozen.
 * @param {string} challengeId
 * @param {LiveOptions} [options]
 */
export function useEnvironmentListQuery(challengeId, options = {}) {
  const { enabled = true, ...rest } = options;
  return useQuery({
    queryKey: environmentKeys.list(challengeId),
    queryFn: () =>
      dataOf(EnvironmentService.list(challengeId)).then(
        (data) =>
          /** @type {EnvironmentList} */ ({
            environments: data.environments || [],
            setting_locked: Boolean(data.setting_locked),
            environment_locked: Boolean(data.environment_locked),
          }),
      ),
    enabled: enabled && !!challengeId,
    retry: retryUnlessClientError,
    ...LIVE_QUERY_OPTIONS,
    ...rest,
  });
}

/**
 * Each stage's environment, or the competition's when it has no stages.
 * @param {string} challengeId
 * @param {LiveOptions} [options]
 */
export function useEnvironmentsQuery(challengeId, options = {}) {
  const query = useEnvironmentListQuery(challengeId, options);
  return { ...query, data: query.data?.environments };
}

/**
 * @param {string} challengeId
 * @param {string | null | undefined} environmentId
 * @param {LiveOptions} [options]
 */
export function useWorkspacesQuery(challengeId, environmentId, options = {}) {
  const { enabled = true, ...rest } = options;
  return useQuery({
    queryKey: environmentKeys.workspaces(challengeId, environmentId),
    queryFn: () =>
      dataOf(EnvironmentService.getWorkspaces(challengeId, environmentId)).then((data) => ({
        tasks: data.tasks || [],
        workspaces: data.workspaces || [],
      })),
    enabled: enabled && !!challengeId && !!environmentId,
    retry: retryUnlessClientError,
    ...LIVE_QUERY_OPTIONS,
    ...rest,
  });
}

/**
 * nanoColab's Python versions, machines and GPU types and the work space limits;
 * `available: false` means the platform has no nanoColab.
 * @param {boolean} enabled
 */
export function useWorkspaceCatalogQuery(enabled) {
  return useQuery({
    queryKey: environmentKeys.catalog,
    queryFn: () => dataOf(EnvironmentService.getCatalog()),
    enabled,
    retry: retryUnlessClientError,
    staleTime: 5 * 60_000,
  });
}

/**
 * @param {string} challengeId
 * @param {string} taskId
 * @param {LiveOptions} [options]
 */
export function useTaskEnvironmentQuery(challengeId, taskId, options = {}) {
  const { enabled = true, ...rest } = options;
  return useQuery({
    queryKey: environmentKeys.task(challengeId, taskId),
    queryFn: () => dataOf(EnvironmentService.getForTask(taskId)),
    enabled: enabled && !!taskId,
    retry: retryUnlessClientError,
    ...LIVE_QUERY_OPTIONS,
    ...rest,
  });
}
