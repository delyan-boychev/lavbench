import React, { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import Button from '../ui/Button';
import Modal from '../ui/Modal';
import SelectField from '../ui/SelectField';

/**
 * Asks which task's original files to write back into a student's workspace; a single task
 * needs no choice. Key it by the student, so a new one starts without a choice.
 * @param {{
 *   student: string | null,
 *   tasks: { id: string, title: string }[],
 *   isPending: boolean,
 *   onConfirm: (taskId: string) => void,
 *   onClose: () => void,
 * }} props
 */
export default function RestoreFilesDialog({ student, tasks, isPending, onConfirm, onClose }) {
  const { t } = useTranslation();
  const [chosen, setChosen] = useState('');
  const cancelRef = useRef(null);
  const taskId = tasks.length === 1 ? tasks[0].id : chosen;

  const footer = (
    <>
      <Button ref={cancelRef} variant="secondary" onClick={onClose}>
        {t('common.cancel')}
      </Button>
      <Button onClick={() => onConfirm(taskId)} disabled={!taskId} isLoading={isPending}>
        {t('environment.workspaces.restore_button')}
      </Button>
    </>
  );

  return (
    <Modal
      isOpen={Boolean(student)}
      onClose={onClose}
      title={t('environment.workspaces.restore_title', { student })}
      size="sm"
      footer={footer}
      initialFocusRef={cancelRef}
    >
      <div className="flex flex-col gap-4">
        {tasks.length > 1 && (
          <SelectField
            label={t('environment.workspaces.restore_task')}
            value={taskId}
            onChange={setChosen}
            options={tasks.map((task) => ({ value: task.id, label: task.title }))}
            placeholder={t('environment.workspaces.restore_task_placeholder')}
          />
        )}
        {tasks.length === 1 && (
          <p className="text-sm font-semibold text-slate-200">{tasks[0].title}</p>
        )}
        <p className="text-sm text-slate-300 leading-relaxed">
          {t('environment.workspaces.restore_confirm')}
        </p>
      </div>
    </Modal>
  );
}
