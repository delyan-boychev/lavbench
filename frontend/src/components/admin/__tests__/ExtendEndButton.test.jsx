import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import ExtendEndButton from '../ExtendEndButton';

const { mockExtend, mockShowToast } = vi.hoisted(() => ({
  mockExtend: vi.fn(),
  mockShowToast: vi.fn(),
}));

vi.mock('../../../hooks/useStageMutations', () => ({
  useExtendEnd: () => ({ mutateAsync: mockExtend, isPending: false }),
}));

vi.mock('../../../context/AppContext', () => ({
  useApp: () => ({ showToast: mockShowToast }),
}));

function openDialog(props = {}) {
  renderWithProviders(
    <ExtendEndButton
      challengeId="c1"
      stageId="s1"
      currentEnd="2099-05-01T17:00:00Z"
      timezone="UTC"
      {...props}
    />,
  );
  fireEvent.click(screen.getByRole('button', { name: 'Extend' }));
  return screen.getByRole('dialog');
}

const submit = (dialog, reason) => {
  fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: reason } });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Extend' }));
};

describe('ExtendEndButton', () => {
  beforeEach(() => vi.clearAllMocks());

  it('sends the new end and the reason for the owner, then closes', async () => {
    mockExtend.mockResolvedValue({ ok: true });
    const dialog = openDialog();
    submit(dialog, 'power cut in room 2');
    await waitFor(() =>
      expect(mockExtend).toHaveBeenCalledWith({
        challengeId: 'c1',
        stageId: 's1',
        end_time: '2099-05-01T17:00',
        reason: 'power cut in room 2',
      }),
    );
    expect(mockShowToast).toHaveBeenCalledWith('The end was moved.');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('keeps the dialog open with the refused field marked', async () => {
    mockExtend.mockRejectedValue({
      status: 400,
      code: 'ERR_INVALID_DATE_RANGE',
      data: { code: 'ERR_INVALID_DATE_RANGE', error: 'Later only.', field: 'end_time' },
    });
    const dialog = openDialog({ stageId: null });
    submit(dialog, 'power cut in room 2');
    await waitFor(() =>
      expect(within(dialog).getByLabelText(/New end/)).toHaveAttribute('aria-invalid', 'true'),
    );
    expect(mockExtend.mock.calls[0][0].stageId).toBeNull();
  });
});
