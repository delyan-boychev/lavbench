import React, { createContext, useContext, useState, useEffect, useCallback, useMemo } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useChallengesQuery } from '../hooks/useChallengesQuery';
import { useServerClock } from '../hooks/useServerClock';

const MAX_TIMEOUT_MS = 2 ** 31 - 1;

// The server says when each window next changes (and which tasks show); the list is
// refetched then, so no page derives a state from the clock
export function nextWindowChangeMs(challenges) {
  let next = Infinity;
  for (const c of Array.isArray(challenges) ? challenges : []) {
    const windows = [c.window, ...(c.stages || []).map((st) => st.window)];
    for (const task of c.tasks || []) windows.push(task.window);
    for (const window of windows) {
      const ms = window?.changes_at ? Date.parse(window.changes_at) : NaN;
      if (ms < next) next = ms;
    }
  }
  return next;
}

const ChallengesContext = createContext(null);

// TanStack Query handles refetching; kept for API compatibility
const noop = () => {};

export const ChallengesProvider = ({ children, userId }) => {
  const { data: challenges = [], isLoading } = useChallengesQuery(userId);
  const [selectedChallenge, setSelectedChallengeState] = useState(null);
  const [selectedTask, setSelectedTask] = useState(null);
  const queryClient = useQueryClient();
  const { serverNow } = useServerClock({ enabled: userId !== null && userId !== undefined });

  useEffect(() => {
    const delay = nextWindowChangeMs(challenges) - serverNow();
    // A change already past means this clock is off; the next sample corrects it
    if (!Number.isFinite(delay) || delay < 0 || delay > MAX_TIMEOUT_MS) return;
    // Jitter spreads the refetch so every open tab does not hit the API at once
    const jitter = 500 + Math.random() * 2500;
    const timer = setTimeout(
      () => queryClient.invalidateQueries({ queryKey: ['challenges'] }),
      delay + jitter,
    );
    return () => clearTimeout(timer);
  }, [challenges, queryClient, serverNow]);

  // Auto-select first challenge when data loads
  useEffect(() => {
    if (challenges.length > 0) {
      setSelectedChallengeState(
        (prev) => challenges.find((c) => c.id === prev?.id) || challenges[0],
      );
    } else if (!isLoading) {
      setSelectedChallengeState(null);
      setSelectedTask(null);
    }
  }, [challenges, isLoading]);

  useEffect(() => {
    if (selectedChallenge) {
      setSelectedTask((t) => {
        if (!t) return selectedChallenge.tasks?.[0] || null;
        const found = selectedChallenge.tasks?.find((tk) => tk.id === t.id);
        return found || selectedChallenge.tasks?.[0] || null;
      });
    }
  }, [selectedChallenge]);

  const setSelectedChallengeById = useCallback(
    (id) => {
      if (!id) {
        setSelectedChallengeState(null);
        setSelectedTask(null);
        return;
      }
      // Unknown ids keep the current selection; pages render a not-found state via
      // useChallengeNotFound instead of silently showing another challenge
      const c = challenges.find((ch) => String(ch.id) === String(id));
      if (c) {
        setSelectedChallengeState(c);
        setSelectedTask(c.tasks?.[0] || null);
      }
    },
    [challenges],
  );

  const value = useMemo(
    () => ({
      challenges,
      selectedChallenge,
      setSelectedChallengeById,
      setSelectedChallenge: setSelectedChallengeState,
      selectedTask,
      setSelectedTask,
      fetchChallenges: noop,
      challengesLoading: isLoading,
    }),
    [challenges, selectedChallenge, setSelectedChallengeById, selectedTask, isLoading],
  );

  return <ChallengesContext.Provider value={value}>{children}</ChallengesContext.Provider>;
};

export const useChallenges = () => {
  const ctx = useContext(ChallengesContext);
  if (!ctx) throw new Error('useChallenges must be used within ChallengesProvider');
  return ctx;
};
