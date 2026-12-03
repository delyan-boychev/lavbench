import React, { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import WindowBadge from '../ui/WindowBadge';
import { useServerNow } from '../../hooks/useServerClock';
import { formatCountdown } from '../../utils/countdown';

// The moment each state counts down to; frozen and closed have none
const TARGET = { not_started: 'opens_at', open: 'ends_at', grace: 'closes_at' };
const TEN_MINUTES_MS = 10 * 60_000;
const ONE_MINUTE_MS = 60_000;

/**
 * The header's one countdown: the window's state word and the time to its next change,
 * on the server clock. Screen readers hear only state changes and the 10 and 1 minute marks.
 * @param {{ window: any }} props
 */
export default function CountdownTimer({ window }) {
  const { t } = useTranslation();
  const targetField = TARGET[window?.state];
  const targetMs = targetField && window[targetField] ? Date.parse(window[targetField]) : null;
  const nowMs = useServerNow({ enabled: targetMs !== null });
  const leftMs = targetMs !== null ? Math.max(0, targetMs - nowMs) : null;

  const mark =
    leftMs === null || window.state === 'not_started'
      ? ''
      : leftMs <= ONE_MINUTE_MS
        ? 'one_minute_left'
        : leftMs <= TEN_MINUTES_MS
          ? 'ten_minutes_left'
          : '';
  const milestone = `${window?.state ?? ''}|${mark}`;
  const [announcement, setAnnouncement] = useState('');
  const lastMilestone = useRef(milestone);
  useEffect(() => {
    if (lastMilestone.current === milestone) return;
    lastMilestone.current = milestone;
    setAnnouncement(mark ? t(`nav.countdown.${mark}`) : t(`nav.countdown.state_${window?.state}`));
  }, [milestone, mark, window?.state, t]);

  if (!window?.state) return null;

  return (
    <div
      className="flex items-center gap-1.5 min-w-0 whitespace-nowrap"
      data-testid="countdown"
      title={t(`nav.countdown.state_${window.state}`)}
    >
      <WindowBadge window={window} />
      {leftMs !== null && (
        <span className="text-xs font-bold font-mono tabular-nums text-slate-200">
          {/* Narrow headers get H:MM or MM:SS; wide ones the label and HH:MM:SS */}
          <span className="lg:hidden">{formatCountdown(leftMs, { compact: true })}</span>
          <span className="hidden lg:inline">
            <span className="font-sans font-semibold text-slate-400 mr-1">
              {t(`nav.countdown.until_${window.state}`)}
            </span>
            {formatCountdown(leftMs)}
          </span>
        </span>
      )}
      <span role="status" className="sr-only">
        {announcement}
      </span>
    </div>
  );
}
