/**
 * The ways the server offers to submit to a task (`workspace`, `upload`): the competitor's
 * status row when it has loaded, else the task's own list. Empty only while neither has loaded.
 * @param {{ submit_paths?: string[] } | null | undefined} task
 * @param {{ submit_paths?: string[] } | null | undefined} [row]
 * @returns {string[]}
 */
export function submitPaths(task, row = null) {
  return row?.submit_paths ?? task?.submit_paths ?? [];
}

/**
 * The toast after a submit: a run already submitted from JupyterLab is replayed, and a
 * workspace file submission is received while LavBench collects its files.
 * @param {{ res?: { headers?: Headers }, data?: { status?: string } } | null | undefined} result
 * @returns {string}
 */
export function submittedToastKey(result) {
  if (result?.res?.headers?.get?.('Idempotent-Replayed') === 'true') {
    return 'challenge.already_submitted';
  }
  return result?.data?.status === 'received'
    ? 'challenge.submission_received'
    : 'challenge.submission_queued';
}
