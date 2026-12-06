import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import Badge, { OriginBadge } from '../Badge';

describe('Badge Component', () => {
  it('renders completed status correctly', () => {
    render(<Badge status="completed" />);
    const badge = screen.getByText('Completed');
    expect(badge).toBeInTheDocument();
  });

  it('renders failed status correctly', () => {
    render(<Badge status="failed" />);
    const badge = screen.getByText('Failed');
    expect(badge).toBeInTheDocument();
  });

  it('renders an infrastructure failure distinctly from an ordinary failure', () => {
    render(<Badge status="failed_infra" />);
    expect(screen.getByText('Platform error')).toBeInTheDocument();
  });

  it('renders running status correctly', () => {
    render(<Badge status="running" />);
    const badge = screen.getByText('Running');
    expect(badge).toBeInTheDocument();
  });

  it('renders queued status correctly', () => {
    render(<Badge status="queued" />);
    const badge = screen.getByText('Queued');
    expect(badge).toBeInTheDocument();
  });

  it('renders other known statuses correctly', () => {
    const { rerender } = render(<Badge status="building_env" />);
    expect(screen.getByText('Building Env')).toBeInTheDocument();

    rerender(<Badge status="running_inference" />);
    expect(screen.getByText('Inference')).toBeInTheDocument();

    rerender(<Badge status="evaluating" />);
    expect(screen.getByText('Evaluating')).toBeInTheDocument();

    rerender(<Badge status="admin" />);
    expect(screen.getByText('Admin')).toBeInTheDocument();
  });

  it('handles custom/unknown statuses gracefully', () => {
    render(<Badge status="unknown_status" />);
    const badge = screen.getByText('UNKNOWN_STATUS');
    expect(badge).toBeInTheDocument();
  });

  it.each([
    ['operational', 'Operational'],
    ['degraded_performance', 'Degraded performance'],
    ['partial_outage', 'Partial outage'],
    ['major_outage', 'Major outage'],
    ['under_maintenance', 'Under maintenance'],
    ['online', 'Online'],
    ['stale', 'Stale'],
    ['check_ok', 'OK'],
    ['check_warning', 'Warning'],
    ['check_error', 'Error'],
    ['check_unknown', 'Unknown'],
  ])('renders the %s status as text with an icon', (status, label) => {
    const { container } = render(<Badge status={status} />);
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(container.querySelector('svg')).toBeInTheDocument();
  });

  it('handles null/undefined status gracefully', () => {
    const { container } = render(<Badge status={null} />);
    const badge = container.querySelector('span');
    expect(badge).toBeInTheDocument();
    expect(badge.textContent).toBe('');
  });

  it('labels the environment states and accepts a label with live detail', () => {
    const { rerender } = render(<Badge status="env_ready" />);
    expect(screen.getByText('Ready')).toBeInTheDocument();
    rerender(<Badge status="env_not_open" />);
    expect(screen.getByText('Not open yet')).toBeInTheDocument();
    rerender(<Badge status="env_uploading" label="Uploading 40%" />);
    expect(screen.getByText('Uploading 40%')).toBeInTheDocument();
  });

  it.each([
    ['anonymous', 'Anon'],
    ['you', 'You'],
    ['baseline', 'Baseline'],
    ['final_selection', 'Final selection'],
    ['action_create', 'Create'],
    ['action_update', 'Update'],
    ['action_delete', 'Delete'],
    ['action_finalize', 'Finalize'],
  ])('labels the %s status', (status, label) => {
    render(<Badge status={status} />);
    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it('marks the final selection with a star', () => {
    const { container } = render(<Badge status="final_selection" />);
    expect(container.querySelector('svg')).toBeInTheDocument();
  });

  it('explains itself in a tooltip when given a title', () => {
    render(<Badge status="anonymous" title="Requested anonymity" />);
    expect(screen.getByText('Anon')).toHaveAttribute('title', 'Requested anonymity');
  });

  it('labels the build states and spins while one runs', () => {
    const { container, rerender } = render(<Badge status="build_failed" />);
    expect(screen.getByText('Build failed')).toBeInTheDocument();
    expect(container.querySelector('svg')).not.toHaveClass('animate-spin');
    rerender(<Badge status="build_building" />);
    expect(screen.getByText('Building')).toBeInTheDocument();
    expect(container.querySelector('svg')).toHaveClass('animate-spin');
  });

  it('owns which origins have a badge: none for a baseline or an old row', () => {
    const { container, rerender } = render(<OriginBadge origin="emergency_upload" />);
    expect(screen.getByText('Emergency upload')).toBeInTheDocument();
    rerender(<OriginBadge origin="baseline" />);
    expect(container).toBeEmptyDOMElement();
    rerender(<OriginBadge origin={null} />);
    expect(container).toBeEmptyDOMElement();
  });
});
