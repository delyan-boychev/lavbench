import React from 'react';
import { useTranslation } from 'react-i18next';
import { Clock } from 'lucide-react';
import { useServerNow } from '../../hooks/useServerClock';
import { formatClock } from '../../utils/formatDate';

/**
 * The server's time of day in the competition's timezone, the clock every deadline follows.
 * @param {{ timeZone?: string }} props
 */
export default function ServerClock({ timeZone = undefined }) {
  const { t } = useTranslation();
  const nowMs = useServerNow();
  const tzLabel = timeZone ? timeZone.replace(/_/g, ' ') : '';
  return (
    <span
      className="inline-flex items-center gap-1 text-xs font-mono tabular-nums text-slate-300 whitespace-nowrap"
      title={t('nav.server_time_title', { timezone: tzLabel })}
      data-testid="server-clock"
    >
      <Clock size={12} aria-hidden="true" className="text-slate-500" />
      <span className="sr-only">{t('nav.server_time')}</span>
      {/* Phones get hours and minutes, so the header keeps one line */}
      <span className="sm:hidden">{formatClock(nowMs, timeZone)}</span>
      <span className="hidden sm:inline">{formatClock(nowMs, timeZone, { seconds: true })}</span>
    </span>
  );
}
