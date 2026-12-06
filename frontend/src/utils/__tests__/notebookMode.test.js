import { describe, expect, it } from 'vitest';
import { notebookModeOn } from '../notebookMode';

describe('notebookModeOn', () => {
  it('follows what the server sends with the competition', () => {
    expect(notebookModeOn({ notebook_runs_available: true })).toBe(true);
    expect(notebookModeOn({ notebook_runs_available: false })).toBe(false);
  });

  it('never takes a missing value for notebook runs', () => {
    expect(notebookModeOn(null)).toBe(false);
    expect(notebookModeOn({})).toBe(false);
  });
});
