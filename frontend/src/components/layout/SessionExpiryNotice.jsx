import React from 'react';
import { useTranslation } from 'react-i18next';
import Notice from '../ui/Notice';
import { useAuth } from '../../AuthContext';
import { useServerClock } from '../../hooks/useServerClock';
import { useSessionExpiry } from '../../hooks/useSessionExpiry';
import { formatClock } from '../../utils/formatDate';

/**
 * A non-modal warning 10 and 2 minutes before the session ends; at the end, the login page.
 * @param {{ timeZone?: string }} props
 */
export default function SessionExpiryNotice({ timeZone = undefined }) {
  const { t } = useTranslation();
  const { sessionExpiresAt, expireSession } = useAuth();
  const { serverNow } = useServerClock();
  const { warning, endsAtMs } = useSessionExpiry(sessionExpiresAt, {
    serverNow,
    onExpire: expireSession,
  });
  if (!warning) return null;
  return (
    <div className="max-w-[1400px] mx-auto px-3 pb-2" data-testid="session-expiry">
      <Notice tone={warning === 'final' ? 'error' : 'warning'} role="alert">
        {t('nav.session_ends', { time: formatClock(endsAtMs, timeZone) })}
      </Notice>
    </div>
  );
}
