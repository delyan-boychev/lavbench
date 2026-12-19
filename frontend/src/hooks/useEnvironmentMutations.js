import { useMutation, useQueryClient } from '@tanstack/react-query';
import EnvironmentService from '../services/EnvironmentService';
import { dataOf, environmentKeys } from './useEnvironmentQuery';

// Every admin action answers with the fresh environment, so the list updates without a refetch
function useEnvironmentAction(challengeId, action) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (/** @type {any} */ variables) =>
      /** @type {Promise<any>} */ (dataOf(action(variables))),
    onSuccess: (environment) => {
      qc.setQueryData(environmentKeys.list(challengeId), (/** @type {any} */ list) =>
        Array.isArray(list?.environments)
          ? {
              ...list,
              environments: list.environments.map((row) =>
                row.id === environment.id ? environment : row,
              ),
            }
          : list,
      );
    },
  });
}

export function usePublishEnvironment(challengeId) {
  return useEnvironmentAction(challengeId, (environmentId) =>
    EnvironmentService.publish(challengeId, environmentId),
  );
}

export function useRetryEnvironmentBuild(challengeId) {
  return useEnvironmentAction(challengeId, (environmentId) =>
    EnvironmentService.retryBuild(challengeId, environmentId),
  );
}

export function useLaunchWorkspace() {
  return useMutation({
    mutationFn: (/** @type {string} */ taskId) =>
      /** @type {Promise<{ launch_url: string, launch_token: string, expires_at: string, open_path: string }>} */ (
        dataOf(EnvironmentService.launch(taskId))
      ),
  });
}

/** A restore answers with the student's card, which replaces the cached one until the signal refetches it. */
export function useRestoreTaskFiles(challengeId, taskId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => /** @type {Promise<any>} */ (dataOf(EnvironmentService.restore(taskId))),
    onSuccess: (workspace) => {
      qc.setQueryData(environmentKeys.task(challengeId, taskId), (/** @type {any} */ env) =>
        env ? { ...env, workspace } : env,
      );
    },
  });
}

/** Staff restore one task's files for a student; the answer is that student's row. */
export function useRestoreWorkspaceFiles(challengeId, environmentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (/** @type {{ userId: string, taskId: string }} */ { userId, taskId }) =>
      /** @type {Promise<any>} */ (
        dataOf(EnvironmentService.restoreWorkspace(challengeId, environmentId, userId, taskId))
      ),
    onSuccess: (row, { userId }) => {
      qc.setQueryData(
        environmentKeys.workspaces(challengeId, environmentId),
        (/** @type {any} */ list) =>
          list
            ? {
                ...list,
                workspaces: list.workspaces.map((r) =>
                  r.user_id === userId ? { ...r, ...row } : r,
                ),
              }
            : list,
      );
    },
  });
}
