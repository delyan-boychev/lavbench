import React from 'react';
import { useTranslation } from 'react-i18next';

/**
 * The words for a waiting run's place: its files still being collected, "Next in the queue"
 * or "About N runs ahead of you". The place is approximate, since running workers and staff
 * runs can go first.
 * @param {any} t The translate function
 * @param {{ status?: string, queue_position?: number | null }} submission
 * @returns {string}
 */
export function queuePositionText(t, submission) {
  if (submission?.status === 'received') return t('submissions.collecting_files');
  if (submission?.status !== 'queued' || submission.queue_position == null) return '';
  const ahead = Math.max(0, submission.queue_position - 1);
  return ahead > 0 ? t('submissions.queue_ahead', { count: ahead }) : t('submissions.queue_next');
}

/** A competitor's own queued run: how many runs wait before it. */
export default function QueuePosition({ submission }) {
  const { t } = useTranslation();
  const text = queuePositionText(t, submission);
  if (!text) return null;
  return (
    <span className="text-[11px] text-slate-400" data-testid="queue-position">
      {text}
    </span>
  );
}
