import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import BestSubmissionCard from '../BestSubmissionCard';

const sub = { id: 7, created_at: null, public_score: 0.5, is_final_selection: true };

function renderCard(props = {}) {
  render(
    <BestSubmissionCard
      sub={sub}
      task={{ id: 't1', title: 'Task One' }}
      onView={vi.fn()}
      challenge={{ timezone: 'UTC' }}
      {...props}
    />,
  );
}

describe('BestSubmissionCard', () => {
  it('marks the final selection with the shared badge', () => {
    renderCard();
    expect(screen.getByText('Final').closest('span')).toHaveClass('rounded-full');
  });

  it('shows no final badge for another submission', () => {
    renderCard({ sub: { ...sub, is_final_selection: false } });
    expect(screen.queryByText('Final')).not.toBeInTheDocument();
  });
});
