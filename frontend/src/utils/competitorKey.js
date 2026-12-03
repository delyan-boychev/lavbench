/**
 * The key staff views use for a competitor: the user id, or the alias where the jury judges
 * by alias and the server sends no id. Row keys, best-submission and download URLs use it.
 * @param {{ id?: string | null, alias_id?: string | null } | null | undefined} user
 * @returns {string | null}
 */
export const competitorKey = (user) => user?.id ?? user?.alias_id ?? null;
