/**
 * Whether the competition's platform runs notebook tasks (it has evaluation workers and
 * nanoColab); the server sends this with every competition, and a missing value is not "on".
 * @param {{ notebook_runs_available?: boolean } | null | undefined} challenge
 */
export const notebookModeOn = (challenge) => challenge?.notebook_runs_available === true;
