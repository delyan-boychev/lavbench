import { describe, it, expect } from 'vitest';
import { isPlatformFailure, platformFailureNoteKey } from '../submissionStatus';

describe('submissionStatus', () => {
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
