import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import StatusAlerts from '../StatusAlerts';
import { ALERTS } from './fixtures';

function renderAlerts(alerts = ALERTS, onOpenLink = vi.fn()) {
  render(<StatusAlerts alerts={alerts} timeZone="UTC" onOpenLink={onOpenLink} />);
  return onOpenLink;
}

describe('StatusAlerts', () => {
  it('is a polite status region with the counts in its heading', () => {
    renderAlerts();
    const region = screen.getByRole('status');
    expect(region).toHaveAccessibleName('Alerts Errors: 2, warnings: 1');
  });

  it('says so in one line when there is nothing to do', () => {
    renderAlerts([]);
    expect(screen.getByRole('status')).toHaveTextContent('No alerts');
    expect(screen.queryByRole('listitem')).not.toBeInTheDocument();
  });

  it('keeps the server order and fills each text from its params', () => {
    renderAlerts();
    const items = screen.getAllByRole('listitem').map((item) => item.textContent);
    expect(items[0]).toContain('Task Sentiment in Spring round: The task has no labels.parquet.');
    expect(items[1]).toContain(
      'No periodic job has run for 11 min. Check celery_beat and the internal worker.',
    );
    expect(items[1]).toContain('since');
    expect(items[2]).toContain('Worker cpu@w3 runs version 1.4.0; the server runs 1.5.0+abc123.');
  });

  it('uses the variant for an event that never happened', () => {
    renderAlerts([{ ...ALERTS[1], params: { minutes: null } }]);
    expect(
      screen.getByText('No periodic job has run yet. Check celery_beat and the internal worker.'),
    ).toBeInTheDocument();
  });

  it('names the machine no live worker can serve, with its GPU when it has one', () => {
    const alert = {
      key: 'ENVIRONMENT_NO_WORKER:e1',
      severity: 'error',
      code: 'ENVIRONMENT_NO_WORKER',
      params: {
        challenge: 'Spring round',
        stage: 'Round 1',
        memory_gib: 16,
        cpu_cores: 4,
        gpu_type: null,
      },
      since: null,
      link: { section: 'competition-mgmt', challenge_id: 'c1', task_id: null },
    };
    renderAlerts([
      alert,
      { ...alert, key: 'g', params: { ...alert.params, gpu_type: 'nvidia-l4' } },
    ]);
    const [cpu, gpu] = screen.getAllByRole('listitem').map((item) => item.textContent);
    expect(cpu).toContain(
      'No live evaluation worker can run the notebooks of Spring round / Round 1 with 16 GiB',
    );
    expect(cpu).toContain('CPU_RAM_PER_TASK_GB');
    expect(gpu).toContain('on a nvidia-l4 GPU with 16 GiB of memory and 4 CPU cores');
    expect(gpu).toContain('WORKER_GPU_TYPE=nvidia-l4');
  });

  it('counts with plurals', () => {
    renderAlerts([
      {
        key: 'DEAD_LETTERS',
        severity: 'warning',
        code: 'DEAD_LETTERS',
        params: { count: 1 },
        since: null,
        link: { section: 'submission-queue', challenge_id: null, task_id: null },
      },
    ]);
    expect(
      screen.getByText('1 message could not be delivered and waits in the dead-letter list.'),
    ).toBeInTheDocument();
  });

  it('fills a task problem with the fields the alert carries', () => {
    renderAlerts([
      {
        key: 'TASK_PROBLEM:t1:ERR_BASELINE_SUBMISSION_MISMATCH',
        severity: 'error',
        code: 'TASK_PROBLEM',
        params: {
          task: 'Task A',
          challenge: 'Round 1',
          problem: 'ERR_BASELINE_SUBMISSION_MISMATCH',
          reason: 'ids_mismatch',
          detail: 'English',
          expected_ids: 3,
          missing_ids: 1,
          unexpected_ids: 1,
        },
        since: null,
        link: { section: 'competition-mgmt', challenge_id: 'c1', task_id: 't1' },
      },
    ]);
    const item = screen.getByRole('listitem');
    expect(item).toHaveTextContent(
      'Task Task A in Round 1: The stored baseline_submission.parquet does not match the new labels.parquet: 1 of the 3 expected ids are missing and 1 ids are not in the task. Upload a matching baseline.',
    );
    expect(item.textContent).not.toContain('{{');
  });

  it('names the task whose evaluator fails', () => {
    renderAlerts([
      {
        key: 'EVALUATOR_FAILING:t-1',
        severity: 'error',
        code: 'EVALUATOR_FAILING',
        params: { task: 'Sentiment', challenge: 'Spring round', count: 3 },
        since: null,
        link: { section: 'competition-mgmt', challenge_id: 'c-1', task_id: 't-1' },
      },
    ]);
    expect(
      screen.getByText(/^The evaluator of task Sentiment in Spring round failed on 3 runs/),
    ).toBeInTheDocument();
  });

  it('links to the section to act in, but not to this page', () => {
    const onOpenLink = renderAlerts();
    const [task, scheduler] = screen.getAllByRole('listitem');
    expect(within(scheduler).queryByRole('button')).not.toBeInTheDocument();
    fireEvent.click(within(task).getByRole('button', { name: 'Open the competition' }));
    expect(onOpenLink).toHaveBeenCalledWith(ALERTS[0].link);
  });
});
