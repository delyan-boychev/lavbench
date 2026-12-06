import { describe, it, expect } from 'vitest';
import { submitPaths } from '../submitPaths';

describe('submitPaths', () => {
  it('prefers the status row, then the task, and offers nothing without either', () => {
    const task = { submit_paths: ['upload'] };
    expect(submitPaths(task, { submit_paths: ['workspace'] })).toEqual(['workspace']);
    expect(submitPaths(task, null)).toEqual(['upload']);
    expect(submitPaths(task)).toEqual(['upload']);
    expect(submitPaths(undefined, undefined)).toEqual([]);
  });
});
