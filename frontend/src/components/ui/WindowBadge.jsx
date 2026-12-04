import React from 'react';
import Badge from './Badge';

const STATE_BADGES = {
  not_started: 'window_not_started',
  open: 'window_open',
  grace: 'window_grace',
  frozen: 'window_frozen',
};

/**
 * The Badge status of a window from the server: its state, or once closed, its results.
 * @param {{ state?: string, results?: string } | null | undefined} window
 * @returns {string | null}
 */
export function windowBadgeStatus(window) {
  if (!window?.state) return null;
  if (window.state === 'closed') return `results_${window.results || 'pending'}`;
  return STATE_BADGES[window.state] ?? null;
}

/**
 * One place that turns a competition's or stage's window into words and a tone.
 * @param {{ window: { state?: string, results?: string } | null | undefined }} props
 */
export default function WindowBadge({ window }) {
  const status = windowBadgeStatus(window);
  return status ? <Badge status={status} /> : null;
}
