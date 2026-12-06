import React from 'react';
import { useTranslation } from 'react-i18next';
import InputField from '../ui/InputField';
import SelectField from '../ui/SelectField';
import ToggleField from '../ui/ToggleField';
import TimesLockedNotice from './TimesLockedNotice';
import { TIMEZONES } from '../../utils/timezones';

/** Local datetime value of an API time, or of a value the form already holds. */
const asLocal = (value) => (value ? String(value).substring(0, 16) : '');

/**
 * The fields of a competition, shared by the create and edit forms. An edited competition's
 * `times_locked` from the API greys out its times.
 * @param {{
 *   value: Record<string, any>,
 *   onChange: (patch: Record<string, any>) => void,
 *   idPrefix: string,
 *   limitsPlaceholder?: string,
 * }} props
 */
export default function CompetitionFields({ value, onChange, idPrefix, limitsPlaceholder = '' }) {
  const { t } = useTranslation();
  const timesLocked = Boolean(value.times_locked);
  // An empty limit is left out of the request, so the server keeps or applies its value
  const number = (key) => (e) =>
    onChange({ [key]: e.target.value === '' ? undefined : Number(e.target.value) });

  return (
    <>
      <InputField
        label={t('admin.competition_title')}
        value={value.title}
        onChange={(e) => onChange({ title: e.target.value })}
        required
      />
      <InputField
        multiline
        label={t('admin.description')}
        value={value.description ?? ''}
        onChange={(e) => onChange({ description: e.target.value })}
        rows={4}
      />
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <InputField
          label={t('admin.daily_limits')}
          type="number"
          value={value.max_eval_requests ?? ''}
          onChange={number('max_eval_requests')}
          placeholder={limitsPlaceholder}
        />
        <InputField
          label={t('admin.time_limit_override')}
          type="number"
          value={value.time_limit_sec ?? ''}
          onChange={number('time_limit_sec')}
          placeholder={limitsPlaceholder}
        />
      </div>
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <InputField
          label={t('admin.stages.start_time_label')}
          type="datetime-local"
          value={asLocal(value.start_time)}
          onChange={(e) => onChange({ start_time: e.target.value })}
          disabled={timesLocked}
          required
        />
        <InputField
          label={t('admin.stages.end_time_label')}
          type="datetime-local"
          value={asLocal(value.end_time)}
          onChange={(e) => onChange({ end_time: e.target.value })}
          disabled={timesLocked}
          required
        />
        <SelectField
          label={t('admin.timezone_choose')}
          value={value.timezone || 'UTC'}
          onChange={(val) => onChange({ timezone: val })}
          options={TIMEZONES}
          required
        />
      </div>
      {timesLocked && (
        <TimesLockedNotice
          owner={/** @type {any} */ (value)}
          challengeId={value.id}
          timezone={value.timezone || 'UTC'}
        />
      )}
      <div className="flex flex-col gap-3 mt-2.5">
        <ToggleField
          label={t('admin.double_blind_eval')}
          id={`${idPrefix}-double-blind`}
          checked={value.double_blind !== false}
          onChange={(e) => onChange({ double_blind: e.target.checked })}
        />
        <ToggleField
          label={t('admin.freeze_label')}
          id={`${idPrefix}-is-frozen`}
          checked={value.is_frozen || false}
          onChange={(e) => onChange({ is_frozen: e.target.checked })}
        />
      </div>
    </>
  );
}
