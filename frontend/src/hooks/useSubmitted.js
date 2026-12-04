import { useCallback } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router';

/**
 * After a submit: refresh the lists and runs left, then open My submissions with the new
 * run highlighted, where its row takes the focus and its queue place is announced.
 * @param {string} challengeId
 * @param {string} taskId
 * @returns {(submissionId: string | undefined) => void}
 */
export function useSubmitted(challengeId, taskId) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  return useCallback(
    (submissionId) => {
      queryClient.invalidateQueries({ queryKey: ['submissions', taskId] });
      queryClient.invalidateQueries({ queryKey: ['my-status', challengeId] });
      navigate(`/challenges/${challengeId}/submissions`, {
        state: { submissionId, submitted: true },
      });
    },
    [navigate, queryClient, challengeId, taskId],
  );
}
