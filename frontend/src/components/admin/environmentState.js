import { useQuery, useQueryClient } from '@tanstack/react-query';
import EnvironmentService from '../../services/EnvironmentService';
import { environmentKeys } from '../../hooks/useEnvironmentQuery';

export const ACTIVE_STATES = ['QUEUED', 'RESOLVING', 'BUILDING', 'TESTING'];

/**
 * @param {string} name
 * @returns {string}
 */
export function normalizeName(name) {
  return name
    .trim()
    .replace(/[-_.]+/g, '-')
    .toLowerCase();
}

const POLL_MS = 4000;

/**
 * @typedef {{
 *   bases: import('./EnvironmentEditor').BaseImage[],
 *   competition: import('./EnvironmentEditor').Environment | null,
 *   competition_locked: boolean,
 *   stages: { stage_id: string, title: string, locked: boolean,
 *     build: import('./EnvironmentEditor').Environment | null }[],
 *   suggestions: import('./EnvironmentEditor').Suggestion[],
 * }} EnvironmentsOverview
 */

/**
 * @param {EnvironmentsOverview | undefined} overview
 * @returns {boolean}
 */
function anyBuilding(overview) {
  if (!overview) return false;
  const builds = [overview.competition, ...overview.stages.map((stage) => stage.build)];
  return builds.some((item) => item && ACTIVE_STATES.includes(item.build_state));
}

/**
 * @param {string | number} challengeId
 * @param {boolean} [enabled]
 * @returns {{ overview: EnvironmentsOverview | undefined, failed: boolean, isLoading: boolean, refresh: () => void }}
 */
export function useEnvironments(challengeId, enabled = true) {
  const queryClient = useQueryClient();
  const queryKey = ['environment-builds', String(challengeId)];
  const { data, isLoading } = useQuery({
    queryKey,
    queryFn: () => EnvironmentService.getBuilds(challengeId),
    enabled,
    refetchInterval: (query) =>
      query.state.data?.ok && anyBuilding(query.state.data.data) ? POLL_MS : false,
  });
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey });
    // A READY build changes the image the workspace cards show
    queryClient.invalidateQueries({ queryKey: environmentKeys.challenge(challengeId) });
  };
  return {
    overview: data?.ok ? data.data : undefined,
    failed: Boolean(data && !data.ok),
    isLoading,
    refresh,
  };
}
