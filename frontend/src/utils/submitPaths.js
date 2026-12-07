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
 * The toast after a submit: a run already submitted from JupyterLab is replayed, not queued.
 * @param {{ res?: { headers?: Headers } } | null | undefined} result
 * @returns {string}
 */
export function submittedToastKey(result) {
  const replayed = result?.res?.headers?.get?.('Idempotent-Replayed') === 'true';
  return replayed ? 'challenge.already_submitted' : 'challenge.submission_queued';
}
