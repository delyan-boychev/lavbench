import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import WorkspaceSummary from '../WorkspaceSummary';

const ROW = {
  challenge_id: 'c-1',
  challenge_title: 'Spring round',
  stage_id: 's-2',
  stage_title: 'Stage 2',
  phase: 'open',
  state: 'problem',
  fetched_at: '2026-12-03T09:59:40Z',
  alert: false,
};

describe('WorkspaceSummary', () => {
  it('shows each environment with its phase, state and check time', () => {
    render(<WorkspaceSummary workspaces={[ROW]} timeZone="UTC" />);
    const card = screen.getByRole('heading', { name: 'Spring round / Stage 2' }).closest('li');
    expect(within(card).getByText('Open')).toBeInTheDocument();
    expect(within(card).getByText('Problem')).toBeInTheDocument();
    expect(within(card).getByText(/\(UTC\)/)).toBeInTheDocument();
  });

  it('names a competition without stages by itself', () => {
    render(
      <WorkspaceSummary
        workspaces={[{ ...ROW, stage_id: null, stage_title: null, state: 'ready' }]}
        timeZone="UTC"
      />,
    );
    expect(screen.getByRole('heading', { name: 'Spring round' })).toBeInTheDocument();
    expect(screen.getByText('Ready')).toBeInTheDocument();
  });

  it('renders nothing without workspaces', () => {
    const { container } = render(<WorkspaceSummary workspaces={[]} timeZone="UTC" />);
    expect(container).toBeEmptyDOMElement();
  });
});
