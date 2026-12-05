import { useQuery } from '@tanstack/react-query';
import ChallengeService from '../services/ChallengeService';
import { LIVE_QUERY_OPTIONS } from './useSSEInvalidation';

/**
 * One page of one leaderboard view ('' for the general ranking, else a stage or task id).
 * @param {string | undefined} challengeId
 * @param {{ view?: string, page?: number, refetchInterval?: number | false }} [options]
 */
export function useLeaderboardQuery(challengeId, options = {}) {
  const { view = '', page = 1, refetchInterval = false } = options;
  return useQuery({
    queryKey: ['leaderboard', challengeId, view, page],
    queryFn: () =>
      ChallengeService.getLeaderboard(challengeId, { view, page }).then((res) => {
        if (!res.ok) throw new Error('Failed to load leaderboard');
        return res.data;
      }),
    enabled: !!challengeId,
    ...LIVE_QUERY_OPTIONS,
    // The previous page of the same view stays on screen while the next one loads
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[2] === view ? previous : undefined,
    // React Query pauses interval refetches while the tab is hidden
    refetchInterval,
  });
}
