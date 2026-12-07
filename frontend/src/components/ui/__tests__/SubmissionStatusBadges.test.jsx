import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import SubmissionStatusBadges from '../SubmissionStatusBadges';
import { isPlatformFailure, isRefused } from '../../../utils/submissionStatus';

describe('SubmissionStatusBadges', () => {
  it('shows only the status for a submission whose code failed', () => {
    render(<SubmissionStatusBadges submission={{ status: 'failed', detailed_status: 'failed' }} />);
    expect(screen.getByText('Failed')).toBeInTheDocument();
    expect(screen.queryByText('Platform error')).not.toBeInTheDocument();
  });

  it('adds the platform error badge when the platform failed the submission', () => {
    render(
      <SubmissionStatusBadges submission={{ status: 'failed', detailed_status: 'failed_infra' }} />,
    );
    expect(screen.getByText('Failed')).toBeInTheDocument();
    expect(screen.getByText('Platform error')).toBeInTheDocument();
  });

  it('shows only the refused badge when the files were refused before scoring', () => {
    render(
      <SubmissionStatusBadges submission={{ status: 'failed', detailed_status: 'refused' }} />,
    );
    expect(screen.getByText('Refused')).toBeInTheDocument();
    expect(screen.queryByText('Failed')).not.toBeInTheDocument();
    expect(screen.queryByText('Platform error')).not.toBeInTheDocument();
  });

  it('shows a run sent again as Already submitted, not Refused', () => {
    render(
      <SubmissionStatusBadges
        submission={{
          status: 'failed',
          detailed_status: 'refused',
          failure_code: 'already_submitted',
        }}
      />,
    );
    expect(screen.getByText('Already submitted')).toBeInTheDocument();
    expect(screen.queryByText('Refused')).not.toBeInTheDocument();
    expect(screen.queryByText('Failed')).not.toBeInTheDocument();
  });

  it.each([
    [{ detailed_status: 'refused' }, true],
    [{ detailed_status: 'failed_infra' }, false],
    [null, false],
  ])('isRefused(%o) is %s', (submission, expected) => {
    expect(isRefused(submission)).toBe(expected);
  });

  it('shows only the status for a completed submission', () => {
    render(
      <SubmissionStatusBadges submission={{ status: 'completed', detailed_status: 'completed' }} />,
    );
    expect(screen.getByText('Completed')).toBeInTheDocument();
    expect(screen.queryByText('Platform error')).not.toBeInTheDocument();
  });

  it.each([
    [{ detailed_status: 'failed_infra' }, true],
    [{ detailed_status: 'failed' }, false],
    [{ detailed_status: null }, false],
    [null, false],
  ])('isPlatformFailure(%o) is %s', (submission, expected) => {
    expect(isPlatformFailure(submission)).toBe(expected);
  });
});
