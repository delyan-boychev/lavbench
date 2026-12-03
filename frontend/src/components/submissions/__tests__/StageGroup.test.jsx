import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import StageGroup from '../StageGroup';

vi.mock('../BestSubmissionCard', () => ({
  default: ({ task }) => <div data-testid={`best-${task.id}`} />,
}));

const tasks = [
  { id: 't1', title: 'Task One' },
  { id: 't2', title: 'Task Two' },
];

describe('StageGroup', () => {
  it('labels the stage with its window state from the server', () => {
    render(
      <StageGroup
        stage={{ id: 's1', title: 'Stage A', window: { state: 'closed', results: 'pending' } }}
        tasks={tasks}
        challenge={{ title: 'Challenge' }}
        bestSubs={{}}
      />,
    );
    expect(screen.getByText('Stage A')).toBeInTheDocument();
    expect(screen.getByText('Results pending')).toBeInTheDocument();
  });

  it('uses the challenge title and no badge for tasks without a stage', () => {
    render(
      <StageGroup stage={null} tasks={tasks} challenge={{ title: 'Challenge' }} bestSubs={{}} />,
    );
    expect(screen.getByText('Challenge')).toBeInTheDocument();
    expect(screen.queryByText('Results pending')).toBeNull();
  });

  it('shows the best run of a task and opens a task without one', () => {
    const onTaskClick = vi.fn();
    render(
      <StageGroup
        stage={null}
        tasks={tasks}
        challenge={{ title: 'Challenge' }}
        bestSubs={{ t1: { id: 1 } }}
        onTaskClick={onTaskClick}
      />,
    );
    expect(screen.getByTestId('best-t1')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Task Two'));
    expect(onTaskClick).toHaveBeenCalledWith('t2');
  });

  it('renders nothing without tasks', () => {
    const { container } = render(<StageGroup stage={null} tasks={[]} bestSubs={{}} />);
    expect(container).toBeEmptyDOMElement();
  });
});
