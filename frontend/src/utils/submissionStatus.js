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

/**
 * The badge of a detailed status. A received submission its student stopped is refused, so
 * it uses no run, but it reads Stopped.
 * @param {{ detailed_status?: string | null, failure_code?: string | null } | null | undefined} submission
 */
export function detailBadgeStatus(submission) {
  return submission?.failure_code === 'withdrawn' ? 'killed' : submission?.detailed_status;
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
