import { describe, it, expect } from 'vitest';
import { submitPaths, submittedToastKey } from '../submitPaths';

describe('submitPaths', () => {
  it('prefers the status row, then the task, and offers nothing without either', () => {
    const task = { submit_paths: ['upload'] };
    expect(submitPaths(task, { submit_paths: ['workspace'] })).toEqual(['workspace']);
    expect(submitPaths(task, null)).toEqual(['upload']);
    expect(submitPaths(task)).toEqual(['upload']);
    expect(submitPaths(undefined, undefined)).toEqual([]);
  });
});

describe('submittedToastKey', () => {
  it('says a run already submitted from JupyterLab was not queued again', () => {
    const answer = (headers) => ({ res: { headers: new Headers(headers) } });
    expect(submittedToastKey(answer({ 'Idempotent-Replayed': 'true' }))).toBe(
      'challenge.already_submitted',
    );
    expect(submittedToastKey(answer({}))).toBe('challenge.submission_queued');
    expect(submittedToastKey(null)).toBe('challenge.submission_queued');
  });

  it('says a workspace file submission is received while its files are collected', () => {
    const received = { res: { headers: new Headers() }, data: { status: 'received' } };
    expect(submittedToastKey(received)).toBe('challenge.submission_received');
  });
});
