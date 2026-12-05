import { describe, expect, it } from 'vitest';
import { notebookModeOn } from '../notebookMode';

describe('notebookModeOn', () => {
  it('follows what the server sends with the competition', () => {
    expect(notebookModeOn({ notebook_runs_available: true })).toBe(true);
    expect(notebookModeOn({ notebook_runs_available: false })).toBe(false);
  });

  it('takes an unknown competition to run notebooks', () => {
    expect(notebookModeOn(null)).toBe(true);
    expect(notebookModeOn({})).toBe(true);
  });
});
