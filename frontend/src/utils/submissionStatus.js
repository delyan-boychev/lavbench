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
 * The translation key explaining a platform failure: the task's evaluator failing has
 * its own note, every other cause the general one.
 * @param {{ failure_code?: string | null } | null | undefined} submission
 */
export function platformFailureNoteKey(submission) {
  return submission?.failure_code === 'evaluator_error'
    ? 'submissions.evaluator_error_note'
    : 'submissions.failed_infra_note';
}
