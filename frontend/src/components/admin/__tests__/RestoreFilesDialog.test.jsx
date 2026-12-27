import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import RestoreFilesDialog from '../RestoreFilesDialog';

const TASKS = [
  { id: 't1', title: 'Image classification' },
  { id: 't2', title: 'Sentiment' },
];

function renderDialog(props = {}) {
  const onConfirm = vi.fn();
  const onClose = vi.fn();
  renderWithProviders(
    <RestoreFilesDialog
      student="Quiet-Falcon-a1b2"
      tasks={TASKS}
      isPending={false}
      onConfirm={onConfirm}
      onClose={onClose}
      {...props}
    />,
  );
  return { onConfirm, onClose };
}

describe('RestoreFilesDialog', () => {
  it('asks for a task before it restores', () => {
    const { onConfirm } = renderDialog();
    expect(screen.getByText('Restore task files for Quiet-Falcon-a1b2?')).toBeInTheDocument();
    const restore = screen.getByRole('button', { name: 'Restore files' });
    expect(restore).toBeDisabled();
    fireEvent.click(screen.getByRole('combobox', { name: /Task/ }));
    fireEvent.click(screen.getByRole('option', { name: 'Image classification' }));
    fireEvent.click(restore);
    expect(onConfirm).toHaveBeenCalledWith('t1');
  });

  it('names the only task and starts on Cancel', async () => {
    const { onConfirm, onClose } = renderDialog({ tasks: [TASKS[1]] });
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument();
    expect(screen.getByText('Sentiment')).toBeInTheDocument();
    const cancel = screen.getByRole('button', { name: 'Cancel' });
    await waitFor(() => expect(cancel).toHaveFocus());
    fireEvent.click(cancel);
    expect(onClose).toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Restore files' }));
    expect(onConfirm).toHaveBeenCalledWith('t2');
  });

  it('renders nothing without a student', () => {
    renderDialog({ student: null });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });
});
