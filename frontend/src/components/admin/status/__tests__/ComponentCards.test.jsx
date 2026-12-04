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
    expect(screen.queryByText(/Workspaces: no status/)).not.toBeInTheDocument();
  });

  it('says why the workspaces have no card: nanoColab is off or no workspace window is near', () => {
    render(
      <ComponentCards
        components={{ api: 'operational', scoring: 'operational', workspaces: null }}
        reasons={{}}
      />,
    );
    expect(screen.getAllByRole('heading', { level: 4 })).toHaveLength(2);
    expect(
      screen.getByText(
        'Workspaces: no status. nanoColab is not set up, or no competition or stage with workspaces is open or about to open.',
      ),
    ).toBeInTheDocument();
  });
});
