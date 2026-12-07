import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { CircleHelp, X } from 'lucide-react';
import Button from '../ui/Button';
import Notice from '../ui/Notice';
import { useGuide } from '../../context/GuideContext';
import { formatClock, formatDateTime } from '../../utils/formatDate';
import { submitPaths } from '../../utils/submitPaths';

// The competitor guide's section on stages, times and limits
const GUIDE_SECTION = '2';

/** @param {string} key */
function wasDismissed(key) {
  try {
    return window.localStorage.getItem(key) === '1';
  } catch {
    return false;
  }
}

/**
 * The storage key of the panel's dismissal, one per user and stage.
 * @param {string | number | undefined} userId
 * @param {{ stage_id?: string | null } | null | undefined} task
 * @param {{ id: string }} challenge
 */
export function howtoKey(userId, task, challenge) {
  return `howto:${userId}:${task?.stage_id || challenge.id}`;
}

/**
 * "How this stage works": the rules of the stage in one place, all from data the server
 * sends, so no rule value is written into the text. It opens on the first visit to each
 * stage; after it is dismissed, the "?" in the competition bar opens it again.
 * Parents key it by `howtoKey`, so each stage starts from its own stored state.
 * @param {{ storageKey: string, challenge: any, task: any, myStatus: any, taskRow: any }} props
 */
export default function HowThisRoundWorks({ storageKey, challenge, task, myStatus, taskRow }) {
  const { t } = useTranslation();
  const { howtoOpen, closeHowto, openGuide } = useGuide();
  const [dismissed, setDismissed] = useState(() => wasDismissed(storageKey));
  if (dismissed && !howtoOpen) return null;

  const tz = challenge.timezone || 'UTC';
  const stageWindow = task?.window ?? challenge.window;
  const paths = submitPaths(task, taskRow);
  const where = paths.includes('workspace')
    ? paths.includes('upload')
      ? 'workspace_and_upload'
      : 'workspace'
    : paths.includes('upload')
      ? 'upload'
      : null;
  // A task that offers no way to submit says so instead of describing one
  const noWay = Boolean(task) && where === null;
  const minutes = Math.round((myStatus?.final_selection_window_seconds ?? 0) / 60);

  const dismiss = () => {
    try {
      window.localStorage.setItem(storageKey, '1');
    } catch {
      // Private browsing may refuse storage; the panel then closes for this visit only
    }
    setDismissed(true);
    closeHowto();
  };

  const mode = task?.evaluation_mode === 'file' ? 'file' : 'notebook';
  const rules = [
    stageWindow?.opens_at &&
      t('challenge.howto.times', {
        opens: formatDateTime(stageWindow.opens_at, tz),
        ends: formatDateTime(stageWindow.ends_at, tz),
      }),
    stageWindow?.grace_seconds > 0 &&
      t('challenge.howto.grace', { count: stageWindow.grace_seconds }),
    taskRow &&
      t('challenge.howto.daily', {
        count: taskRow.daily_limit,
        time: formatClock(taskRow.resets_at, tz),
      }),
    taskRow?.period_limit != null && t('challenge.howto.period', { count: taskRow.period_limit }),
    myStatus && t('challenge.howto.active', { count: myStatus.max_active_runs }),
    where && t(`challenge.howto.where_${mode}_${where}`),
    t('challenge.howto.failed'),
    // The server closes the choice this long after the end plus the grace, or after the last run
    stageWindow?.closes_at
      ? t('challenge.howto.counted', {
          count: minutes,
          time: formatDateTime(stageWindow.closes_at, tz),
        })
      : t('challenge.howto.counted_no_end'),
    t('challenge.howto.ties'),
    t('challenge.howto.results'),
  ].filter(Boolean);
  const steps = paths.includes('workspace')
    ? [
        t('challenge.howto.step_open'),
        t('challenge.howto.step_work', { folder: task.folder_name }),
        t('challenge.howto.step_run'),
        t(`challenge.howto.step_submit_${mode}`),
      ]
    : [];

  return (
    <section
      className="surface p-5 flex flex-col gap-3"
      aria-labelledby="howto-title"
      data-testid="howto-panel"
    >
      <div className="flex items-start justify-between gap-3">
        <h2 id="howto-title" className="text-sm font-bold text-slate-100 flex items-center gap-2">
          <CircleHelp size={16} aria-hidden="true" className="text-indigo-400" />
          {t('challenge.howto.title')}
        </h2>
        <button
          type="button"
          onClick={dismiss}
          aria-label={t('challenge.howto.close')}
          className="inline-flex items-center justify-center w-8 h-8 rounded text-slate-400 hover:text-slate-200 cursor-pointer"
        >
          <X size={16} />
        </button>
      </div>
      {noWay && <Notice tone="warning">{t('challenge.howto.where_none')}</Notice>}
      {steps.length > 0 && (
        <div className="flex flex-col gap-1.5" data-testid="howto-steps">
          <h3 className="text-xs font-semibold text-slate-200">
            {t('challenge.howto.steps_title')}
          </h3>
          <ol className="list-decimal pl-5 flex flex-col gap-1.5 text-xs text-slate-300">
            {steps.map((step) => (
              <li key={step}>{step}</li>
            ))}
          </ol>
        </div>
      )}
      <ul className="list-disc pl-5 flex flex-col gap-1.5 text-xs text-slate-300">
        {rules.map((rule) => (
          <li key={rule}>{rule}</li>
        ))}
      </ul>
      <div className="flex flex-wrap items-center gap-3">
        <Button variant="primary" onClick={dismiss}>
          {t('challenge.howto.got_it')}
        </Button>
        <Button variant="secondary" onClick={() => openGuide('competitor', GUIDE_SECTION)}>
          {t('challenge.howto.guide')}
        </Button>
      </div>
    </section>
  );
}
