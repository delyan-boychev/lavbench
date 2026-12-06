import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import TimesLockedNotice from '../TimesLockedNotice';

vi.mock('../ExtendEndButton', () => ({
  default: ({ stageId }) => <button type="button">Extend {stageId}</button>,
}));

describe('TimesLockedNotice', () => {
  it('points to Extend while the server allows it', () => {
    renderWithProviders(
      <TimesLockedNotice
        owner={{ end_time: '2099-05-01T17:00:00Z', can_extend: true }}
        challengeId="c1"
        stageId="s1"
        timezone="UTC"
      />,
    );
    expect(screen.getByText(/Use Extend to move the end later/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Extend s1' })).toBeInTheDocument();
  });

  it('says the end has passed once it can no longer move', () => {
    renderWithProviders(
      <TimesLockedNotice
        owner={{ end_time: '2020-05-01T17:00:00Z', can_extend: false }}
        challengeId="c1"
        timezone="UTC"
      />,
    );
    expect(screen.getByText(/grace period have passed/)).toBeInTheDocument();
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });
});
