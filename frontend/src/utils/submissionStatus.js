/**
 * Whether a submission failed for platform reasons (enqueue, worker, Docker, GPU, or the
 * task's own evaluator) rather than because of the competitor's code. Its status stays
 * "failed"; the detailed status carries the cause.
 * @param {{ detailed_status?: string | null } | null | undefined} submission
 */
export function isPlatformFailure(submission) {
  return submission?.detailed_status === 'failed_infra';
}

/**
 * Whether the submitted files were refused before scoring (an invalid file, or a notebook
 * that does not record the prepared run). Like a platform failure it does not count.
 * @param {{ detailed_status?: string | null } | null | undefined} submission
 */
export function isRefused(submission) {
  return submission?.detailed_status === 'refused';
}

// Refusals that are not the student's mistake, each with its own badge
const REFUSAL_BADGES = { withdrawn: 'killed', already_submitted: 'already_submitted' };

/**
 * The status badge of a submission. A refused one shows only Refused, Stopped or Already
 * submitted, never Failed next to it: it was not scored and uses no run.
 * @param {{ status?: string | null, detailed_status?: string | null, failure_code?: string | null } | null | undefined} submission
 */
export function statusBadge(submission) {
  if (!isRefused(submission)) {
    return submission?.status;
  }
  return REFUSAL_BADGES[submission.failure_code] ?? 'refused';
}

/**
 * Whether a button press named a run accepted earlier whose submission then failed, so the
 * student has to run again.
 * @param {{ failure_code?: string | null, refusal?: { status?: string } | null } | null | undefined} submission
 */
function namesFailedRun(submission) {
  return (
    submission?.failure_code === 'already_submitted' && submission.refusal?.status === 'failed'
  );
}

/**
 * The verdict of a failed or refused submission, a key under submissions.verdict.
 * @param {{ failure_code?: string | null, refusal?: { status?: string } | null }} submission
 */
export function verdictCode(submission) {
  const code = submission.failure_code;
  if (code !== 'already_submitted') {
    return code;
  }
  // Only the detail reads the earlier submission's status; a list row says nothing of it
  if (!submission.refusal?.status) {
    return `${code}_status_unknown`;
  }
  return namesFailedRun(submission) ? `${code}_failed` : code;
}

/**
 * The tone of a failed or refused submission's verdict: information when nothing is left to
 * do, a warning when an earlier submission of the run failed, an error otherwise.
 * @param {{ failure_code?: string | null, refusal?: { status?: string } | null } | null | undefined} submission
 */
export function verdictTone(submission) {
  if (submission?.failure_code !== 'already_submitted') {
    return 'error';
  }
  return namesFailedRun(submission) ? 'warning' : 'info';
}

// Platform failures whose verdict has its own note
const NOTED_PLATFORM_VERDICTS = new Set(['evaluator_error', 'scoring_error', 'worker_capacity']);

/**
 * The translation key explaining a platform failure: a failing evaluator, an unexpected
 * scoring error and a worker too small for the stage have their own notes, every other
 * cause the general one.
 * @param {{ failure_code?: string | null } | null | undefined} submission
 */
export function platformFailureNoteKey(submission) {
  const code = submission?.failure_code;
  return NOTED_PLATFORM_VERDICTS.has(code)
    ? `submissions.${code}_note`
    : 'submissions.failed_infra_note';
}
