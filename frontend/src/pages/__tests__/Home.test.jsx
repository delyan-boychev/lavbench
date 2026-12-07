import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import Home from '../Home';

vi.mock('../../components/challenge/ChallengeOverview', () => ({
  default: () => <div data-testid="challenge-overview">Challenge Overview</div>,
}));

vi.mock('../../components/challenge/TaskSidebar', () => ({
  default: () => <div data-testid="task-sidebar">Task Sidebar</div>,
}));

vi.mock('../../components/challenge/TaskDetail', () => ({
  default: () => <div data-testid="task-detail">Task Detail</div>,
}));

vi.mock('../../components/challenge/NotebookSubmit', () => ({
  default: () => <div data-testid="notebook-submit">Notebook Submit</div>,
}));

vi.mock('../../components/challenge/WorkspaceCard', () => ({
  default: () => <div data-testid="workspace-card">Workspace Card</div>,
}));

const howto = vi.hoisted(() => ({ props: null, open: false, reveal: vi.fn() }));

vi.mock('../../components/challenge/HowThisRoundWorks', () => ({
  default: (props) => {
    howto.props = props;
    return <div data-testid="howto-panel">How this stage works</div>;
  },
  howtoKey: (userId, task, challenge) => `howto:${userId}:${task?.stage_id || challenge.id}`,
}));

vi.mock('../../hooks/useMyStatusQuery', () => ({
  useMyStatusQuery: vi.fn(() => ({ data: undefined })),
  taskStatus: (status, taskId) => status?.tasks?.find((r) => r.task_id === taskId) ?? null,
}));

vi.mock('../../context/GuideContext', () => ({
  useGuide: () => ({ howtoOpen: howto.open }),
}));

vi.mock('../../hooks/useReveal', () => ({
  useReveal: () => [{ current: null }, howto.reveal],
}));

vi.mock('../../AuthContext', () => ({
  useAuth: vi.fn(() => ({ currentUser: { role: 'competitor' } })),
}));

vi.mock('../../components/ui/EmptyState', () => ({
  default: ({ message }) => <div data-testid="empty-state">{message}</div>,
}));

vi.mock('react-router', () => ({
  useParams: vi.fn(),
  useNavigate: vi.fn(),
}));

vi.mock('../../context/AppContext', () => ({
  useApp: vi.fn(),
}));

import { useParams } from 'react-router';
import { useApp } from '../../context/AppContext';
import { useAuth } from '../../AuthContext';
import { useMyStatusQuery } from '../../hooks/useMyStatusQuery';

describe('Home Page', () => {
  const mockSetSelectedChallengeById = vi.fn();
  const mockSetSelectedTask = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    howto.props = null;
    howto.open = false;
    useParams.mockReturnValue({ challengeId: undefined });
  });

  it('renders EmptyState when no selectedChallenge and no URL param', () => {
    useApp.mockReturnValue({
      selectedChallenge: null,
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: null,
      setSelectedTask: mockSetSelectedTask,
    });

    render(<Home />);
    expect(screen.getByTestId('empty-state')).toBeInTheDocument();
    expect(screen.getByTestId('empty-state')).toHaveTextContent(
      /No competition selected or active/,
    );
  });

  it('renders EmptyState when selectedChallenge has no tasks', () => {
    useApp.mockReturnValue({
      selectedChallenge: { id: 1, title: 'Challenge', tasks: [] },
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: null,
      setSelectedTask: mockSetSelectedTask,
    });

    render(<Home />);
    expect(screen.getByTestId('challenge-overview')).toBeInTheDocument();
    expect(screen.getByTestId('task-sidebar')).toBeInTheDocument();
    expect(screen.getByTestId('empty-state')).toBeInTheDocument();
    expect(screen.getByTestId('empty-state')).toHaveTextContent(/No task selected/);
  });

  it('renders ChallengeOverview + TaskSidebar + TaskDetail + NotebookSubmit when challenge with tasks is selected', () => {
    const mockTask = { id: 10, title: 'Task 1' };
    useApp.mockReturnValue({
      selectedChallenge: { id: 1, title: 'Challenge', tasks: [mockTask] },
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: mockTask,
      setSelectedTask: mockSetSelectedTask,
    });

    render(<Home />);
    expect(screen.getByTestId('challenge-overview')).toBeInTheDocument();
    expect(screen.getByTestId('task-sidebar')).toBeInTheDocument();
    expect(screen.getByTestId('task-detail')).toBeInTheDocument();
    expect(screen.getByTestId('notebook-submit')).toBeInTheDocument();
    expect(screen.queryByTestId('empty-state')).not.toBeInTheDocument();
  });

  it('shows the workspace card, then the submit card, above the task for competitors', () => {
    const mockTask = { id: 10, title: 'Task 1' };
    useApp.mockReturnValue({
      selectedChallenge: { id: 1, title: 'Challenge', tasks: [mockTask] },
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: mockTask,
      setSelectedTask: mockSetSelectedTask,
    });

    const { unmount } = render(<Home />);
    const order = ['workspace-card', 'notebook-submit', 'task-detail'].map((id) =>
      screen.getByTestId(id),
    );
    expect(order[0].compareDocumentPosition(order[1])).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(order[1].compareDocumentPosition(order[2])).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    unmount();

    useAuth.mockReturnValue({ currentUser: { role: 'jury' } });
    render(<Home />);
    expect(screen.queryByTestId('workspace-card')).not.toBeInTheDocument();
    useAuth.mockReturnValue({ currentUser: { role: 'competitor' } });
  });

  it('calls setSelectedChallengeById with URL param on mount', () => {
    useParams.mockReturnValue({ challengeId: '5' });
    useApp.mockReturnValue({
      selectedChallenge: null,
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: null,
      setSelectedTask: mockSetSelectedTask,
    });

    render(<Home />);
    expect(mockSetSelectedChallengeById).toHaveBeenCalledWith('5');
  });

  it('uses selectedTask from AppContext', () => {
    const mockTask = { id: 10, title: 'Task 1' };
    useApp.mockReturnValue({
      selectedChallenge: { id: 1, title: 'Challenge', tasks: [mockTask] },
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: mockTask,
      setSelectedTask: mockSetSelectedTask,
    });

    render(<Home />);
    expect(screen.getByTestId('task-detail')).toBeInTheDocument();
    expect(screen.getByTestId('notebook-submit')).toBeInTheDocument();
  });

  it('auto-selects first task when challenge has tasks but selectedTask is null', () => {
    const mockTask = { id: 10, title: 'Task 1' };
    useApp.mockReturnValue({
      selectedChallenge: { id: 1, title: 'Challenge', tasks: [mockTask] },
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: null,
      setSelectedTask: mockSetSelectedTask,
    });

    render(<Home />);
    expect(mockSetSelectedTask).toHaveBeenCalledWith(mockTask);
  });

  it('does not auto-select task when selectedTask already exists', () => {
    const mockTask = { id: 10, title: 'Task 1' };
    useApp.mockReturnValue({
      selectedChallenge: {
        id: 1,
        title: 'Challenge',
        tasks: [mockTask, { id: 11, title: 'Task 2' }],
      },
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: mockTask,
      setSelectedTask: mockSetSelectedTask,
    });

    render(<Home />);
    expect(mockSetSelectedTask).not.toHaveBeenCalled();
  });

  it('does not call setSelectedChallengeById when no URL param', () => {
    useApp.mockReturnValue({
      selectedChallenge: null,
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: null,
      setSelectedTask: mockSetSelectedTask,
    });

    render(<Home />);
    expect(mockSetSelectedChallengeById).not.toHaveBeenCalled();
  });

  it('shows a competitor the stage panel with the task row of their status', () => {
    const mockTask = { id: 10, title: 'Task 1', stage_id: 'st-1' };
    const row = { task_id: 10, daily_limit: 5, runs_left_today: 3, submit_paths: ['workspace'] };
    const status = { max_active_runs: 2, tasks: [row] };
    useMyStatusQuery.mockReturnValue({ data: status });
    useAuth.mockReturnValue({ currentUser: { id: 'u1', role: 'competitor' } });
    useApp.mockReturnValue({
      selectedChallenge: { id: 1, title: 'Challenge', tasks: [mockTask] },
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: mockTask,
      setSelectedTask: mockSetSelectedTask,
    });

    render(<Home />);

    const panel = screen.getByTestId('howto-panel');
    expect(panel.compareDocumentPosition(screen.getByTestId('challenge-overview'))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    expect(useMyStatusQuery).toHaveBeenCalledWith(1, { enabled: true });
    expect(howto.props.storageKey).toBe('howto:u1:st-1');
    expect(howto.props.myStatus).toBe(status);
    expect(howto.props.taskRow).toBe(row);
    expect(howto.reveal).not.toHaveBeenCalled();
  });

  it('brings the panel into view when the competition bar reopens it', () => {
    howto.open = true;
    useAuth.mockReturnValue({ currentUser: { id: 'u1', role: 'competitor' } });
    useApp.mockReturnValue({
      selectedChallenge: { id: 1, title: 'Challenge', tasks: [] },
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: null,
      setSelectedTask: mockSetSelectedTask,
    });
    render(<Home />);
    expect(howto.reveal).toHaveBeenCalled();
  });

  it('shows staff no stage panel and asks for no competitor status', () => {
    const mockTask = { id: 10, title: 'Task 1' };
    useAuth.mockReturnValue({ currentUser: { id: 'a1', role: 'admin' } });
    useApp.mockReturnValue({
      selectedChallenge: { id: 1, title: 'Challenge', tasks: [mockTask] },
      setSelectedChallengeById: mockSetSelectedChallengeById,
      selectedTask: mockTask,
      setSelectedTask: mockSetSelectedTask,
    });
    render(<Home />);
    expect(screen.queryByTestId('howto-panel')).toBeNull();
    expect(useMyStatusQuery).toHaveBeenCalledWith(1, { enabled: false });
    useAuth.mockReturnValue({ currentUser: { role: 'competitor' } });
  });
});
