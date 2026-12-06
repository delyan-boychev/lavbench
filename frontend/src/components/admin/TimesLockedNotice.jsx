import React from 'react';
import { useTranslation } from 'react-i18next';
import Notice from '../ui/Notice';
import ExtendEndButton from './ExtendEndButton';

/**
 * Why a stage's or competition's times are greyed out, with Extend while the server allows it.
 * @param {{
 *   owner: { end_time: string, can_extend?: boolean | null },
 *   challengeId: string,
 *   stageId?: string | null,
 *   timezone: string,
 * }} props
 */
export default function TimesLockedNotice({ owner, challengeId, stageId = null, timezone }) {
  const { t } = useTranslation();
  return (
    <Notice className="flex flex-wrap items-center justify-between gap-3">
      <span>
        {owner.can_extend ? t('admin.stages.times_locked') : t('admin.stages.times_locked_closed')}
      </span>
      {owner.can_extend && (
        <ExtendEndButton
          challengeId={challengeId}
          stageId={stageId}
          currentEnd={owner.end_time}
          timezone={timezone}
        />
      )}
    </Notice>
  );
}
