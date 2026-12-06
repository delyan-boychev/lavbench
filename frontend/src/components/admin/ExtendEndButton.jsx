import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import Button from '../ui/Button';
import ExtendEndModal from './ExtendEndModal';
import { useApp } from '../../context/AppContext';
import { useApiError } from '../../hooks/useApiError';
import { useFieldErrors } from '../../hooks/useFieldErrors';
import { useExtendEnd } from '../../hooks/useStageMutations';

/**
 * Extend and its dialog for a stage, or the competition without `stageId`; the parent shows it
 * only while the owner's `can_extend` from the API is true.
 * @param {{ challengeId: string, stageId?: string | null, currentEnd: string, timezone: string }} props
 */
export default function ExtendEndButton({ challengeId, stageId = null, currentEnd, timezone }) {
  const { t } = useTranslation();
  const { showToast } = useApp();
  const { showApiError } = useApiError();
  const errors = useFieldErrors();
  const extend = useExtendEnd();
  const [open, setOpen] = useState(false);

  const handleSubmit = async (body) => {
    errors.reset();
    try {
      await extend.mutateAsync({ challengeId, stageId, ...body });
      setOpen(false);
      showToast(t('environment.extended'));
    } catch (error) {
      errors.capture(error);
      showApiError(error, 'environment.extend_failed');
    }
  };

  return (
    <>
      <Button
        variant="secondary"
        onClick={() => {
          errors.reset();
          setOpen(true);
        }}
      >
        {t('environment.extend')}
      </Button>
      {open && (
        <ExtendEndModal
          currentEnd={currentEnd}
          timezone={timezone}
          isPending={extend.isPending}
          errors={errors.errors}
          onFieldEdit={errors.clear}
          onClose={() => setOpen(false)}
          onSubmit={handleSubmit}
        />
      )}
    </>
  );
}
