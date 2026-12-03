import React from 'react';
import { useTranslation } from 'react-i18next';
import Badge from '../../ui/Badge';
import { formatDateTime } from '../../../utils/formatDate';
import { formatBytes, formatTimeAgo } from '../../../utils/formatUnits';

const CHECKS = [
  'database',
  'broker_redis',
  'cache_redis',
  'scheduler',
  'backups',
  'server_disk',
  'workers',
  'nanocolab',
];

/** One line of readings for a check, in the viewer's language. */
function observedText(name, observed, t, locale) {
  const na = t('common.not_available');
  const value = (v) => (v == null ? na : v);
  const ago = (seconds) =>
    seconds == null ? t('status.checks.never') : formatTimeAgo(seconds, locale);
  const size = (bytes) => (bytes == null ? na : formatBytes(bytes, locale));
  switch (name) {
    case 'database':
      return observed.response_ms == null
        ? ''
        : t('status.observed.database', { ms: observed.response_ms });
    case 'broker_redis':
      return observed.aof === undefined
        ? ''
        : t('status.observed.broker_redis', {
            percent: value(observed.memory_percent),
            aof: value(observed.aof),
          });
    case 'cache_redis':
      return observed.evicted_keys === undefined
        ? ''
        : t('status.observed.cache_redis', {
            percent: value(observed.memory_percent),
            evicted: value(observed.evicted_keys),
          });
    case 'scheduler':
      return t('status.observed.scheduler', {
        age: ago(observed.tick_age_seconds),
        internal: observed.internal_workers,
        long: observed.long_workers,
      });
    case 'backups':
      return t('status.observed.backups', {
        database: ago(observed.database_age_seconds),
        full: ago(observed.full_age_seconds),
        free: size(observed.free_bytes),
      });
    case 'server_disk':
      return Object.entries(observed)
        .map(([key, bytes]) =>
          t('status.observed.disk', { disk: key.replace(/_free_bytes$/, ''), free: size(bytes) }),
        )
        .join('; ');
    case 'workers':
      return t('status.observed.workers', {
        online: observed.online,
        known: observed.known,
        running: observed.running,
        slots: observed.slots,
      });
    case 'nanocolab': {
      const contact = t('status.observed.nanocolab', { age: ago(observed.ok_age_seconds) });
      return observed.unavailable_error
        ? `${contact}. ${t('status.observed.nanocolab_error', { error: observed.unavailable_error })}`
        : contact;
    }
    default:
      return '';
  }
}

/**
 * The admin's causes: each check with its status, readings and the time of the reading.
 * @param {{
 *   checks: Record<string, { status: string, observed?: Record<string, any>, at?: string | null } | null>,
 *   timeZone: string,
 * }} props
 */
export default function CheckList({ checks, timeZone }) {
  const { t, i18n } = useTranslation();
  const locale = i18n.language || 'en';
  const shown = CHECKS.filter((name) => checks[name]);

  return (
    <section aria-labelledby="status-checks-heading" className="admin-card p-4 sm:p-6">
      <h3 id="status-checks-heading" className="text-sm font-bold text-white mb-3">
        {t('status.checks.heading')}
      </h3>
      <ul className="flex flex-col gap-1">
        {shown.map((name) => {
          const check = checks[name];
          const text =
            check.status === 'unknown'
              ? t('status.checks.no_reading')
              : observedText(name, check.observed || {}, t, locale);
          return (
            <li
              key={name}
              data-testid={`check-${name}`}
              className="py-2.5 grid grid-cols-[minmax(0,1fr)_auto] sm:grid-cols-[10rem_7rem_minmax(0,1fr)_auto] gap-x-4 gap-y-1 items-center text-xs"
            >
              <span className="font-bold text-slate-200">{t(`status.check.${name}`)}</span>
              <span className="justify-self-end sm:justify-self-start">
                <Badge status={`check_${check.status}`} />
              </span>
              <span className="text-slate-400 break-words col-span-2 sm:col-span-1">{text}</span>
              {check.at && (
                <time
                  dateTime={check.at}
                  className="text-slate-500 col-span-2 sm:col-span-1 whitespace-nowrap"
                >
                  {t('status.checks.reading_at', { time: formatDateTime(check.at, timeZone) })}
                </time>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}
