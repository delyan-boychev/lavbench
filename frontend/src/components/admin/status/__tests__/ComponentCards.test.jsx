import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import ComponentCards from '../ComponentCards';

describe('ComponentCards', () => {
  it('shows each component with its status and reasons', () => {
    render(
      <ComponentCards
        components={{
          api: 'operational',
          scoring: 'degraded_performance',
          workspaces: 'operational',
        }}
        reasons={{ scoring: ['delayed', 'platform_failures'] }}
      />,
    );
    const scoring = screen.getByRole('heading', { name: 'Scoring' }).closest('li');
    expect(within(scoring).getByText('Degraded performance')).toBeInTheDocument();
    expect(within(scoring).getByText('Runs wait longer than usual')).toBeInTheDocument();
    expect(within(scoring).getByText('Runs fail for platform reasons')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Workspaces (nanoColab)' })).toBeInTheDocument();
    expect(screen.queryByText(/not in use/)).not.toBeInTheDocument();
  });

  it('leaves out the workspaces card when no competition window is open', () => {
    render(
      <ComponentCards
        components={{ api: 'operational', scoring: 'operational', workspaces: null }}
        reasons={{}}
      />,
    );
    expect(screen.getAllByRole('heading', { level: 4 })).toHaveLength(2);
    expect(
      screen.getByText('Workspaces: not in use (no competition window open)'),
    ).toBeInTheDocument();
  });
});
