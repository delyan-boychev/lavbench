import { describe, it, expect } from 'vitest';
import {
  isPlatformFailure,
  platformFailureNoteKey,
  statusBadge,
  verdictCode,
  verdictTone,
} from '../submissionStatus';

describe('submissionStatus', () => {
  it('labels a refused submission refused, or stopped when its student stopped it', () => {
    const refused = { status: 'failed', detailed_status: 'refused' };
    expect(statusBadge({ ...refused, failure_code: 'withdrawn' })).toBe('killed');
    expect(statusBadge({ ...refused, failure_code: 'invalid_file' })).toBe('refused');
    expect(statusBadge({ ...refused, failure_code: 'already_submitted' })).toBe(
      'already_submitted',
    );
    expect(statusBadge({ status: 'failed', detailed_status: 'failed_infra' })).toBe('failed');
    expect(statusBadge({ status: 'completed', detailed_status: 'completed' })).toBe('completed');
  });

  it('tells a run already accepted as information, other verdicts as errors', () => {
    const again = { failure_code: 'already_submitted', refusal: { status: 'completed' } };
    expect(verdictTone(again)).toBe('info');
    expect(verdictTone({ failure_code: 'duplicate' })).toBe('error');
    expect(verdictTone(null)).toBe('error');
  });

  it('warns when the submission a run already has failed, so it must run again', () => {
    const again = { failure_code: 'already_submitted', refusal: { status: 'failed' } };
    expect(verdictTone(again)).toBe('warning');
    expect(verdictCode(again)).toBe('already_submitted_failed');
    expect(verdictCode({ ...again, refusal: { status: 'queued' } })).toBe('already_submitted');
    // A list row has no status yet, so it claims nothing about the earlier submission
    expect(verdictCode({ ...again, refusal: { submission_id: 'x' } })).toBe(
      'already_submitted_status_unknown',
    );
    expect(verdictCode({ failure_code: 'duplicate', refusal: { status: 'failed' } })).toBe(
      'duplicate',
    );
  });

  it('treats only failed_infra as a platform failure', () => {
    expect(isPlatformFailure({ detailed_status: 'failed_infra' })).toBe(true);
    expect(isPlatformFailure({ detailed_status: 'failed' })).toBe(false);
    expect(isPlatformFailure(null)).toBe(false);
  });

  it('explains a failing evaluator with its own note', () => {
    expect(
      platformFailureNoteKey({ detailed_status: 'failed_infra', failure_code: 'evaluator_error' }),
    ).toBe('submissions.evaluator_error_note');
  });

  it('explains an unexpected scoring error with its own note', () => {
    expect(
      platformFailureNoteKey({ detailed_status: 'failed_infra', failure_code: 'scoring_error' }),
    ).toBe('submissions.scoring_error_note');
  });

  it('explains a worker too small for the stage with its own note', () => {
    expect(
      platformFailureNoteKey({ detailed_status: 'failed_infra', failure_code: 'worker_capacity' }),
    ).toBe('submissions.worker_capacity_note');
  });

  it('uses the general note for every other platform failure', () => {
    expect(
      platformFailureNoteKey({ detailed_status: 'failed_infra', failure_code: 'platform' }),
    ).toBe('submissions.failed_infra_note');
    expect(platformFailureNoteKey(undefined)).toBe('submissions.failed_infra_note');
  });
});
