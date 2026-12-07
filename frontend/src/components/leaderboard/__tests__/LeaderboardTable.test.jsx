import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithProviders } from '../../../test-utils';
import { useAuth } from '../../../AuthContext';
import { useApp } from '../../../context/AppContext';
import ChallengeService from '../../../services/ChallengeService';
import LeaderboardTable from '../LeaderboardTable';

vi.mock('../../../AuthContext', () => ({
  useAuth: vi.fn(),
}));

vi.mock('../../../context/AppContext', () => ({
  useApp: vi.fn(),
}));

vi.mock('../../../services/ChallengeService', () => ({
  default: {
    saveManualPoints: vi.fn(),
  },
}));

vi.mock('../../../services/ApiService', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
}));

// Pages rows the way the API sends them and keeps the tab as LeaderboardView does;
// `data` is the rows of every tab, or an object of rows per tab
function Board({
  data: rowsByTab = [],
  tasks = [],
  window: boardWindow = null,
  metricName = undefined,
  isNormalized = false,
  ownRow = undefined,
  page = 1,
  pages = 1,
  onPageChange = () => {},
  initialTab = 'general',
  hasPoints = undefined,
  editableTaskIds = tasks.map((task) => task.id),
  pointsReasonRequired = false,
  ...props
}) {
  const [tab, setTab] = React.useState(initialTab);
  const data = Array.isArray(rowsByTab) ? rowsByTab : rowsByTab[tab] || [];
  const board = {
    items: data,
    tasks,
    window: boardWindow,
    metric_name: metricName,
    is_normalized: isNormalized,
    participants: data.filter((e) => !e.is_baseline_entry).length,
    has_private_scores: data.some(
      (e) =>
        e.private_score != null ||
        Object.values(e.task_scores || {}).some((score) => score?.private_score != null),
    ),
    has_points: hasPoints ?? data.some((e) => e.total_points > 0),
    editable_task_ids: editableTaskIds,
    points_reason_required: pointsReasonRequired,
    total: data.length,
    page,
    pages,
    per_page: 100,
    own_row: ownRow,
  };
  return (
    <LeaderboardTable
      board={board}
      tab={tab}
      onTabChange={setTab}
      onPageChange={onPageChange}
      {...props}
    />
  );
}

describe('LeaderboardTable Component', () => {
  const mockShowToast = vi.fn();
  const mockFetchChallenges = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    useApp.mockReturnValue({
      showToast: mockShowToast,
      fetchChallenges: mockFetchChallenges,
    });
  });

  it('renders loading spinner when loading is true', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    renderWithProviders(<Board data={[]} tasks={[]} challenge={null} loading={true} />);
    expect(screen.getByText('Loading leaderboard...')).toBeInTheDocument();
  });

  it('renders empty state message when data is empty', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    renderWithProviders(
      <Board data={[]} tasks={[]} challenge={{ scores_finalized: false }} loading={false} />,
    );
    expect(screen.getByText('No scored submissions yet. Be the first!')).toBeInTheDocument();
  });

  it('renders participant alias IDs instead of true identity when scores are not finalized', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: false,
      metric_name: 'Accuracy',
    };
    const tasks = [{ id: 1, title: 'Task 1' }];
    const data = [
      {
        rank: 1,
        public_score: 0.9876,
        has_submitted: true,
        user: { alias_id: 'Alias-002' },
        task_scores: { 1: { public_score: 0.9876 } },
      },
      {
        rank: 2,
        public_score: 0.8523,
        has_submitted: true,
        user: { alias_id: 'Alias-001', name: 'My', surname: 'Name' },
        task_scores: { 1: { public_score: 0.8523 } },
      },
    ];

    // Competitors get no user ids; the server's own_row marks their row
    renderWithProviders(
      <Board
        data={data}
        tasks={tasks}
        challenge={challenge}
        loading={false}
        ownRow={{ entry: data[1], rank: 2, page: 1 }}
      />,
    );

    expect(screen.getByTitle('Rank 1')).toBeInTheDocument();
    expect(screen.getByTitle('Rank 2')).toBeInTheDocument();

    expect(screen.getByText('You')).toBeInTheDocument();
    expect(screen.getByText('My Name')).toBeInTheDocument();

    expect(screen.queryByText('John Doe')).not.toBeInTheDocument();
    expect(screen.getByText('Alias-002')).toBeInTheDocument();

    expect(screen.getAllByText('0.9876').length).toBeGreaterThan(0);
    expect(screen.getAllByText('0.8523').length).toBeGreaterThan(0);
  });

  it('reveals true identities and points to a competitor once the challenge is finalized', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: true,
      metric_name: 'Accuracy',
      reveal_results: true,
    };
    const tasks = [{ id: 1, title: 'Task 1' }];
    // The whitelisted user record a competitor receives: no school, grade or city
    const data = [
      {
        rank: 1,
        public_score: 0.9876,
        private_score: 0.9912,
        total_points: 95,
        has_submitted: true,
        user: {
          alias_id: 'Alias-002',
          name: 'John',
          surname: 'Doe',
          is_anonymous: false,
          manual_points: {},
        },
        task_scores: { 1: { public_score: 0.9876, private_score: 0.9912 } },
      },
    ];

    renderWithProviders(<Board data={data} tasks={tasks} challenge={challenge} loading={false} />);

    fireEvent.click(screen.getByTitle('Toggle details'));

    expect(screen.getAllByText('John Doe').length).toBe(2);
    expect(screen.queryByText('School:')).not.toBeInTheDocument();
    expect(screen.queryByText('Grade:')).not.toBeInTheDocument();
    expect(screen.queryByText('City:')).not.toBeInTheDocument();
    expect(screen.getByText('95 pts')).toBeInTheDocument();
  });

  it('shows school, grade and city to staff when the API sends them', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'admin' } });
    const challenge = { id: 12, scores_finalized: false, double_blind: false };
    const data = [
      {
        rank: 1,
        public_score: 0.9,
        has_submitted: true,
        user: {
          id: 2,
          username: 'user_two',
          alias_id: 'Alias-002',
          name: 'John',
          surname: 'Doe',
          school: 'Math High School',
          grade: '10',
          city: 'Sofia',
        },
        task_scores: {},
      },
    ];

    renderWithProviders(<Board data={data} tasks={[]} challenge={challenge} loading={false} />);
    fireEvent.click(screen.getByTitle('Toggle details'));

    expect(screen.getByText('Math High School')).toBeInTheDocument();
    expect(screen.getByText('10 grade')).toBeInTheDocument();
    expect(screen.getByText('Sofia')).toBeInTheDocument();
  });

  it('shows the alias when the API sends no name for a listed user', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = { id: 12, scores_finalized: false, double_blind: false };
    const data = [
      {
        rank: 1,
        public_score: 0.9,
        has_submitted: true,
        user: { id: 2, alias_id: 'Alias-002', is_anonymous: true, manual_points: {} },
        task_scores: {},
      },
    ];

    renderWithProviders(<Board data={data} tasks={[]} challenge={challenge} loading={false} />);

    expect(screen.getByText('Alias-002')).toBeInTheDocument();
  });

  it('renders the Baseline row from its label, without user data or a rank', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: false,
      metric_name: 'Accuracy',
      double_blind: false,
    };
    const tasks = [{ id: 10, title: 'Task 1' }];
    const data = [
      {
        rank: null,
        public_score: 0.9999,
        has_submitted: true,
        is_baseline_entry: true,
        label: 'Baseline',
        user: null,
        task_ranks: { 10: null },
        task_scores: {
          10: { submission_id: 999, public_score: 0.9999, private_score: null },
        },
      },
    ];

    // Only a task view lists it, with no expand button and no rank badge
    renderWithProviders(
      <Board data={data} tasks={tasks} challenge={challenge} loading={false} initialTab={10} />,
    );
    expect(screen.getByText('Baseline')).toBeInTheDocument();
    expect(screen.queryByTitle('Toggle details')).not.toBeInTheDocument();
    expect(screen.queryByTitle(/^Rank /)).not.toBeInTheDocument();
    expect(screen.getByText('0.9999')).toBeInTheDocument();
  });

  it('shows the ranks the API sends on the general, task and stage tabs', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = {
      id: 12,
      scores_finalized: false,
      double_blind: true,
      stages: [{ id: 's1', stage_number: 1, title: 'Round', start_time: '2020-01-01T00:00:00Z' }],
    };
    const tasks = [{ id: 10, title: 'Task 1', stage_id: 's1' }];
    const competitor = (id, alias, rank, taskRank, stageRank, score) => ({
      rank,
      public_score: score,
      has_submitted: score != null,
      user: { id, alias_id: alias, is_anonymous: false, manual_points: {} },
      task_ranks: { 10: taskRank },
      stage_ranks: { s1: stageRank },
      task_scores: { 10: { public_score: score, submission_id: score != null ? id : null } },
    });
    // The baseline outscores both competitors but holds no rank
    const baseline = {
      rank: null,
      public_score: 0.95,
      has_submitted: true,
      is_baseline_entry: true,
      label: 'Baseline',
      user: null,
      task_ranks: { 10: null },
      stage_ranks: { s1: null },
      task_scores: { 10: { public_score: 0.95, submission_id: 900 } },
    };
    const rows = [
      competitor(2, 'Alias-2', 1, 1, 2, 0.9),
      competitor(3, 'Alias-3', 2, 2, 1, 0.8),
      competitor(4, 'Alias-4', null, null, null, null),
    ];
    // The API orders each view; the table keeps that order and shows the view's ranks
    const data = {
      general: rows,
      10: [baseline, ...rows],
      s1: [rows[1], rows[0], rows[2]],
    };

    renderWithProviders(<Board data={data} tasks={tasks} challenge={challenge} loading={false} />);

    const rankTitles = () => screen.queryAllByTitle(/^Rank /).map((el) => el.getAttribute('title'));
    const rowNames = () =>
      screen
        .getAllByRole('row')
        .slice(1)
        .map((row) => row.querySelectorAll('td')[2].textContent);

    expect(rankTitles()).toEqual(['Rank 1', 'Rank 2']);
    expect(rowNames()).toEqual(['Alias-2', 'Alias-3', 'Alias-4']);

    fireEvent.click(screen.getByText('Task 1'));
    expect(rankTitles()).toEqual(['Rank 1', 'Rank 2']);
    expect(rowNames()).toEqual(['Baseline', 'Alias-2', 'Alias-3', 'Alias-4']);

    fireEvent.click(screen.getByText('Stage 1: Round'));
    expect(rankTitles()).toEqual(['Rank 1', 'Rank 2']);
    expect(rowNames()).toEqual(['Alias-3', 'Alias-2', 'Alias-4']);
  });

  it('does not renumber ranks the API sends with gaps or ties', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = { id: 12, scores_finalized: false, double_blind: true };
    const row = (id, rank, score) => ({
      rank,
      public_score: score,
      has_submitted: true,
      user: { id, alias_id: `Alias-${id}`, is_anonymous: false, manual_points: {} },
      task_scores: {},
    });
    const data = [row(2, 1, 0.9), row(3, 1, 0.9), row(4, 4, 0.5)];

    renderWithProviders(<Board data={data} tasks={[]} challenge={challenge} loading={false} />);

    expect(screen.queryAllByTitle(/^Rank /).map((el) => el.getAttribute('title'))).toEqual([
      'Rank 1',
      'Rank 1',
      'Rank 4',
    ]);
  });

  it('shows true name for other users when jury/admin view during blind mode', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'admin' } });
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: false,
      metric_name: 'Accuracy',
      double_blind: true,
    };
    const data = [
      {
        rank: 1,
        public_score: 0.95,
        user: {
          id: 2,
          username: 'other_user',
          alias_id: 'Alias-002',
          name: 'Jane',
          surname: 'Smith',
        },
        task_scores: {},
      },
    ];

    renderWithProviders(<Board data={data} tasks={[]} challenge={challenge} loading={false} />);
    expect(screen.getByText('Jane Smith')).toBeInTheDocument();
    expect(screen.queryByText('Alias-002')).not.toBeInTheDocument();
  });

  it('calls onRefresh when refresh button is clicked', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const onRefresh = vi.fn();
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: false,
      metric_name: 'Accuracy',
    };
    const data = [{ rank: 1, public_score: 0.5, user: { id: 1, username: 'me' }, task_scores: {} }];

    renderWithProviders(
      <Board data={data} tasks={[]} challenge={challenge} loading={false} onRefresh={onRefresh} />,
    );
    const refreshBtn = screen.getByTitle('Refresh');
    fireEvent.click(refreshBtn);
    expect(onRefresh).toHaveBeenCalled();
  });

  it('shows normalized badge when isNormalized is true', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: false,
      metric_name: 'Accuracy',
    };
    const data = [{ rank: 1, public_score: 0.5, user: { id: 1, username: 'me' }, task_scores: {} }];

    renderWithProviders(
      <Board data={data} tasks={[]} challenge={challenge} loading={false} isNormalized={true} />,
    );
    expect(screen.getByText('(normalized)')).toBeInTheDocument();
  });

  it('shows the window state the server sends instead of a staff status', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = { id: 12, title: 'Challenge A', metric_name: 'Accuracy' };
    const data = [{ rank: 1, public_score: 0.5, user: { id: 1, username: 'me' }, task_scores: {} }];

    renderWithProviders(
      <Board
        data={data}
        tasks={[]}
        challenge={challenge}
        loading={false}
        window={{ state: 'closed', results: 'published' }}
      />,
    );
    expect(screen.getByText('Results published')).toBeInTheDocument();
    expect(screen.queryByText('Public')).toBeNull();
    expect(screen.queryByText('Grading')).toBeNull();
  });

  it('hides a stage from competitors until it opens', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = {
      id: 12,
      title: 'Challenge A',
      metric_name: 'Accuracy',
      stages: [
        { id: 's1', stage_number: 1, title: 'Open', window: { state: 'open' } },
        { id: 's2', stage_number: 2, title: 'Later', window: { state: 'not_started' } },
      ],
    };
    const data = [{ rank: 1, public_score: 0.5, user: { id: 1, username: 'me' }, task_scores: {} }];

    renderWithProviders(<Board data={data} tasks={[]} challenge={challenge} loading={false} />);
    expect(screen.getByText('Stage 1: Open')).toBeInTheDocument();
    expect(screen.queryByText('Stage 2: Later')).toBeNull();
  });

  describe('alias view for the jury', () => {
    const challenge = { id: 12, title: 'Challenge A', metric_name: 'Accuracy' };
    const tasks = [{ id: 10, title: 'Task 1' }];
    const data = [
      {
        rank: 1,
        public_score: 0.9,
        total_points: 1,
        user: { id: null, alias_id: 'Quiet Owl', is_anonymous: true },
        task_scores: { 10: { public_score: 0.9 } },
      },
      {
        rank: 2,
        public_score: 0.8,
        total_points: 1,
        user: { id: null, alias_id: 'Brave Fox', is_anonymous: true },
        task_scores: { 10: { public_score: 0.8 } },
      },
    ];

    it('lists every competitor even though none has a user id, and marks none as you', () => {
      useAuth.mockReturnValue({ currentUser: { id: 1, role: 'jury' } });
      renderWithProviders(
        <Board data={data} tasks={tasks} challenge={challenge} loading={false} />,
      );
      expect(screen.getByText('Quiet Owl')).toBeInTheDocument();
      expect(screen.getByText('Brave Fox')).toBeInTheDocument();
      expect(screen.queryByText('You')).toBeNull();
    });

    it('expands one row only and saves manual points by alias', async () => {
      useAuth.mockReturnValue({ currentUser: { id: 1, role: 'jury' } });
      ChallengeService.saveManualPoints.mockResolvedValue({ ok: true });
      renderWithProviders(
        <Board
          data={data}
          tasks={tasks}
          challenge={challenge}
          loading={false}
          onRefresh={vi.fn()}
        />,
      );

      fireEvent.click(screen.getAllByTitle('Toggle details')[0]);
      const pointButtons = screen.getAllByRole('button', { name: /0 pts/i });
      expect(pointButtons).toHaveLength(1);
      fireEvent.click(pointButtons[0]);
      fireEvent.change(screen.getByPlaceholderText('Enter points'), { target: { value: '2' } });
      fireEvent.click(screen.getByRole('button', { name: /Save/i }));

      await waitFor(() => {
        expect(ChallengeService.saveManualPoints).toHaveBeenCalledWith(12, {
          user_id: 'Quiet Owl',
          points: { 10: 2 },
          reason: undefined,
        });
      });
    });
  });

  it('renders task tab buttons and switches view on click', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: false,
      metric_name: 'Accuracy',
    };
    const tasks = [
      { id: 10, title: 'Task Alpha' },
      { id: 20, title: 'Task Beta' },
    ];
    const data = [
      {
        rank: 1,
        public_score: 0.9,
        total_points: 1,
        user: { id: 1, username: 'me' },
        task_scores: { 10: { public_score: 0.9 }, 20: { public_score: 0.8 } },
      },
    ];

    renderWithProviders(<Board data={data} tasks={tasks} challenge={challenge} loading={false} />);
    expect(screen.getByText('General Leaderboard')).toBeInTheDocument();
    expect(screen.getByText('Task Alpha')).toBeInTheDocument();
    expect(screen.getByText('Task Beta')).toBeInTheDocument();

    fireEvent.click(screen.getByText('Task Alpha'));
    expect(screen.getByText('Task Alpha').closest('button')).toHaveClass('bg-indigo-600/20');
  });

  it('saves decimal manual points via modal', async () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'jury' } });
    ChallengeService.saveManualPoints.mockResolvedValue({ ok: true });
    const onRefresh = vi.fn();
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: false,
      metric_name: 'Accuracy',
      double_blind: false,
    };
    const tasks = [{ id: 10, title: 'Task 1' }];
    const data = [
      {
        rank: 1,
        public_score: 0.9,
        total_points: 1,
        user: { id: 5, username: 'player1', name: 'Player', surname: 'One' },
        task_scores: { 10: { public_score: 0.9 } },
      },
    ];

    renderWithProviders(
      <Board
        data={data}
        tasks={tasks}
        challenge={challenge}
        loading={false}
        onRefresh={onRefresh}
      />,
    );

    fireEvent.click(screen.getByTitle('Toggle details'));
    fireEvent.click(screen.getByRole('button', { name: /0 pts/i }));

    const pointsInput = screen.getByPlaceholderText('Enter points');
    fireEvent.change(pointsInput, { target: { value: '87.5' } });

    fireEvent.click(screen.getByRole('button', { name: /Save/i }));

    await waitFor(() => {
      expect(ChallengeService.saveManualPoints).toHaveBeenCalledWith(12, {
        user_id: 5,
        points: { 10: 87.5 },
        reason: undefined,
      });
    });
    expect(onRefresh).toHaveBeenCalled();
  });

  it('lets an admin edit manual points like the jury', async () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'admin' } });
    ChallengeService.saveManualPoints.mockResolvedValue({ ok: true });
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: false,
      double_blind: false,
    };
    const tasks = [{ id: 10, title: 'Task 1' }];
    const data = [
      {
        rank: 1,
        public_score: 0.9,
        total_points: 1,
        user: { id: 5, username: 'player1', name: 'Player', surname: 'One' },
        task_scores: { 10: { public_score: 0.9 } },
      },
    ];

    renderWithProviders(<Board data={data} tasks={tasks} challenge={challenge} loading={false} />);

    fireEvent.click(screen.getByTitle('Toggle details'));
    fireEvent.click(screen.getByRole('button', { name: /0 pts/i }));
    fireEvent.change(screen.getByPlaceholderText('Enter points'), { target: { value: '12' } });
    fireEvent.click(screen.getByRole('button', { name: /Save/i }));

    await waitFor(() => {
      expect(ChallengeService.saveManualPoints).toHaveBeenCalledWith(12, {
        user_id: 5,
        points: { 10: 12 },
        reason: undefined,
      });
    });
  });

  it.each([
    ['the real name when identities are shown', false, 'Player One'],
    ['the alias in a double-blind competition', true, 'Alias-005'],
  ])('titles the grading modal with %s, as the row shows it', (_label, doubleBlind, name) => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'jury' } });
    const challenge = { id: 12, scores_finalized: false, double_blind: doubleBlind };
    const tasks = [{ id: 10, title: 'Task 1' }];
    const data = [
      {
        rank: 1,
        public_score: 0.9,
        total_points: 1,
        user: { id: 5, username: 'player1', alias_id: 'Alias-005', name: 'Player', surname: 'One' },
        task_scores: { 10: { public_score: 0.9 } },
      },
    ];

    renderWithProviders(<Board data={data} tasks={tasks} challenge={challenge} loading={false} />);

    expect(screen.getByText(name)).toBeInTheDocument();
    fireEvent.click(screen.getByTitle('Toggle details'));
    fireEvent.click(screen.getByRole('button', { name: /0 pts/i }));

    expect(screen.getByText(`Grading Competitor: ${name}`)).toBeInTheDocument();
    expect(screen.queryByText(/\{\{name\}\}/)).not.toBeInTheDocument();
  });

  it('tells the jury that private scores stay hidden until the results are final', () => {
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: false,
      double_blind: false,
    };
    const tasks = [{ id: 10, title: 'Task 1' }];
    const data = [
      {
        rank: 1,
        public_score: 0.9,
        private_score: null,
        total_points: 0,
        user: { id: 5, username: 'player1', name: 'Player', surname: 'One' },
        task_scores: { 10: { public_score: 0.9, private_score: null } },
      },
    ];
    const notice = 'Private scores stay hidden from the jury until the results are finalised.';

    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'jury' } });
    const { unmount } = renderWithProviders(
      <Board data={data} tasks={tasks} challenge={challenge} loading={false} />,
    );
    expect(screen.getByText(notice)).toBeInTheDocument();
    // A task whose scores are not final shows no private column to the jury
    fireEvent.click(screen.getByText('Task 1'));
    expect(screen.queryByText('Private Score')).not.toBeInTheDocument();
    expect(screen.queryByText('NaN')).not.toBeInTheDocument();
    unmount();

    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'admin' } });
    renderWithProviders(<Board data={data} tasks={tasks} challenge={challenge} loading={false} />);
    expect(screen.queryByText(notice)).not.toBeInTheDocument();
  });

  describe('manual points form', () => {
    const tasks = [{ id: 10, title: 'Task 1' }];
    const data = [
      {
        rank: 1,
        public_score: 0.9,
        total_points: 1,
        user: { id: 5, username: 'player1', name: 'Player', surname: 'One' },
        task_scores: { 10: { public_score: 0.9 } },
      },
    ];

    function openGrading(challengeOverrides = {}, boardProps = {}) {
      useAuth.mockReturnValue({ currentUser: { id: 1, role: 'jury' } });
      const challenge = {
        id: 12,
        title: 'Challenge A',
        scores_finalized: false,
        metric_name: 'Accuracy',
        double_blind: false,
        ...challengeOverrides,
      };
      renderWithProviders(
        <Board data={data} tasks={tasks} challenge={challenge} loading={false} {...boardProps} />,
      );
      fireEvent.click(screen.getByTitle('Toggle details'));
      fireEvent.click(screen.getByRole('button', { name: /0 pts/i }));
    }

    it('shows invalid points under the field instead of a toast', async () => {
      openGrading();
      const pointsInput = screen.getByLabelText('Enter points (e.g. 10.5)');
      fireEvent.change(pointsInput, { target: { value: '200' } });
      fireEvent.click(screen.getByRole('button', { name: /Save/i }));

      const message = 'Points must be between 0 and 100, with at most 2 decimal places';
      expect(await screen.findByText(message)).toBeInTheDocument();
      expect(pointsInput).toHaveAttribute('aria-invalid', 'true');
      expect(pointsInput).toHaveAccessibleDescription(message);
      expect(pointsInput).toHaveFocus();
      expect(mockShowToast).not.toHaveBeenCalled();
      expect(ChallengeService.saveManualPoints).not.toHaveBeenCalled();

      // Editing the field clears its message
      fireEvent.change(pointsInput, { target: { value: '50' } });
      expect(screen.queryByText(message)).not.toBeInTheDocument();
      expect(pointsInput).not.toHaveAttribute('aria-invalid');
    });

    it('requires a reason under the field when the board says so', async () => {
      openGrading({}, { pointsReasonRequired: true });
      fireEvent.change(screen.getByLabelText('Enter points (e.g. 10.5)'), {
        target: { value: '40' },
      });
      fireEvent.click(screen.getByRole('button', { name: /Save/i }));

      const reason = screen.getByLabelText(/Reason \/ Changelog note/);
      expect(
        await screen.findByText('Changelog note is required when editing scores.'),
      ).toBeInTheDocument();
      expect(reason).toHaveAttribute('aria-invalid', 'true');
      expect(mockShowToast).not.toHaveBeenCalled();
      expect(ChallengeService.saveManualPoints).not.toHaveBeenCalled();
    });

    it('keeps the expanded breakdown and its edit button within the visible width', () => {
      useAuth.mockReturnValue({ currentUser: { id: 1, role: 'jury' } });
      renderWithProviders(
        <Board
          data={data}
          tasks={tasks}
          challenge={{ id: 12, scores_finalized: false, double_blind: false }}
          loading={false}
        />,
      );
      fireEvent.click(screen.getByTitle('Toggle details'));
      // jsdom has no layout: pin what holds the panel to the scroll container's width on phones
      const panel = screen.getByRole('button', { name: /0 pts/i }).closest('.sticky');
      expect(panel).toHaveClass('left-4', 'max-w-[calc(100cqw-2rem)]');
      expect(panel.closest('.overflow-x-auto')).toHaveClass('@container');
      const breakdown = screen.getByText('Detailed breakdown per task').parentElement;
      expect(breakdown).toHaveClass('md:col-span-2');
      expect(breakdown).not.toHaveClass('col-span-2');
    });

    it('offers no edit for a task whose points the board says are final', () => {
      useAuth.mockReturnValue({ currentUser: { id: 1, role: 'jury' } });
      renderWithProviders(
        <Board
          data={data}
          tasks={tasks}
          challenge={{ id: 12, scores_finalized: false, double_blind: false }}
          loading={false}
          editableTaskIds={[]}
        />,
      );
      fireEvent.click(screen.getByTitle('Toggle details'));
      expect(screen.queryByRole('button', { name: /0 pts/i })).not.toBeInTheDocument();
      expect(screen.getByText('0 pts')).toBeInTheDocument();
    });

    it('saves when Enter is pressed in the points field', async () => {
      ChallengeService.saveManualPoints.mockResolvedValue({ ok: true });
      const user = userEvent.setup();
      openGrading();
      const pointsInput = screen.getByLabelText('Enter points (e.g. 10.5)');
      await user.clear(pointsInput);
      await user.type(pointsInput, '42');

      // Save is the form's default button, which Enter in a field activates
      const save = screen.getByRole('button', { name: /Save/i });
      expect(save).toHaveAttribute('type', 'submit');
      expect(save.form).toBe(pointsInput.form);
      // The user-event library does not implement implicit submission for number inputs
      pointsInput.form.requestSubmit();

      await waitFor(() =>
        expect(ChallengeService.saveManualPoints).toHaveBeenCalledWith(12, {
          user_id: 5,
          points: { 10: 42 },
          reason: undefined,
        }),
      );
    });
  });

  it('renders stage tab buttons and switches view on click, sorting by stage-aggregated scores', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor' } });
    const challenge = {
      id: 12,
      title: 'Challenge A',
      scores_finalized: false,
      metric_name: 'Accuracy',
      stages: [
        { id: 'stage1', stage_number: 1, title: 'Stage Alpha', start_time: '2020-01-01T00:00:00Z' },
      ],
    };
    const tasks = [
      { id: 10, title: 'Task Alpha', stage_id: 'stage1' },
      { id: 20, title: 'Task Beta', stage_id: 'stage1' },
    ];
    const data = [
      {
        rank: 1,
        public_score: 1.5,
        user: { id: 1, username: 'user1', alias_id: 'Alias-1' },
        task_scores: {
          10: { public_score: 0.9, total_points: 1, submission_id: 101 },
          20: { public_score: 0.6, submission_id: 102 },
        },
      },
      {
        rank: 2,
        public_score: 1.6,
        user: { id: 2, username: 'user2', alias_id: 'Alias-2' },
        task_scores: {
          10: { public_score: 0.8, submission_id: 201 },
          20: { public_score: 0.8, submission_id: 202 },
        },
      },
    ];

    renderWithProviders(<Board data={data} tasks={tasks} challenge={challenge} loading={false} />);
    expect(screen.getByText('Stage 1: Stage Alpha')).toBeInTheDocument();

    // Click on Stage 1 tab
    fireEvent.click(screen.getByText('Stage 1: Stage Alpha'));
    expect(screen.getByText('Stage 1: Stage Alpha').closest('button')).toHaveClass(
      'bg-indigo-600/20',
    );
  });
  it('shows the stage sums the API sends on a stage tab', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'admin' } });
    const challenge = {
      id: 12,
      scores_finalized: false,
      stages: [{ id: 's1', stage_number: 1, title: 'Round', window: { state: 'open' } }],
    };
    const tasks = [
      { id: 10, title: 'In stage', stage_id: 's1' },
      { id: 20, title: 'Elsewhere', stage_id: null },
    ];
    const row = {
      rank: 1,
      public_score: 1.25,
      total_points: 30,
      user: { id: 1, username: 'user1', name: 'User', surname: 'One', manual_points: {} },
      task_scores: { 10: { public_score: 0.5 }, 20: { public_score: 0.75 } },
      stage_ranks: { s1: 1 },
      stage_scores: { s1: { public_score: 0.4321, private_score: null, total_points: 12 } },
    };
    renderWithProviders(
      <Board data={[row]} tasks={tasks} challenge={challenge} loading={false} initialTab="s1" />,
    );
    expect(screen.getByText('0.4321')).toBeInTheDocument();
    expect(screen.getByText('12 pts')).toBeInTheDocument();
  });

  it('shows a points column on a task tab only when the board has one', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, role: 'admin' } });
    const tasks = [{ id: 10, title: 'Task 1' }];
    const row = {
      rank: 1,
      public_score: 0.5,
      user: { id: 1, username: 'user1', manual_points: {} },
      task_scores: { 10: { public_score: 0.5 } },
      task_ranks: { 10: 1 },
    };
    const challenge = { id: 12, scores_finalized: false };
    const { unmount } = renderWithProviders(
      <Board data={[row]} tasks={tasks} challenge={challenge} initialTab={10} hasPoints />,
    );
    expect(screen.getByRole('columnheader', { name: 'Points' })).toBeInTheDocument();
    unmount();
    renderWithProviders(
      <Board data={[row]} tasks={tasks} challenge={challenge} initialTab={10} hasPoints={false} />,
    );
    expect(screen.queryByRole('columnheader', { name: 'Points' })).not.toBeInTheDocument();
  });

  describe('pages', () => {
    const challenge = { id: 12, scores_finalized: false, double_blind: true };
    const tasks = [{ id: 10, title: 'Task 1' }];
    const row = (id, rank) => ({
      rank,
      public_score: 1 - rank / 100,
      has_submitted: true,
      user: { alias_id: `Alias-${id}`, is_anonymous: false, manual_points: {} },
      task_ranks: { 10: rank },
      task_scores: { 10: { public_score: 1 - rank / 100 } },
    });
    const ownRow = { entry: row(1, 120), rank: 120, page: 3 };

    it('pins the own row from another page and jumps to its page', () => {
      useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor', name: 'Me' } });
      const onPageChange = vi.fn();

      renderWithProviders(
        <Board
          data={[row(2, 1), row(3, 2)]}
          tasks={tasks}
          challenge={challenge}
          loading={false}
          ownRow={ownRow}
          pages={3}
          onPageChange={onPageChange}
        />,
      );

      expect(screen.getByText('Your row is on page 3')).toBeInTheDocument();
      expect(screen.getByTitle('Rank 120')).toBeInTheDocument();
      expect(screen.getByText('You')).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: /Jump to my row/ }));
      expect(onPageChange).toHaveBeenCalledWith(3);
    });

    it('only highlights the own row when it is on the page shown', () => {
      useAuth.mockReturnValue({ currentUser: { id: 1, role: 'competitor', name: 'Me' } });

      renderWithProviders(
        <Board
          data={[row(2, 119), ownRow.entry]}
          tasks={tasks}
          challenge={challenge}
          loading={false}
          ownRow={ownRow}
          page={3}
          pages={3}
        />,
      );

      expect(screen.queryByText('Your row is on page 3')).not.toBeInTheDocument();
      expect(screen.getAllByTitle('Rank 120')).toHaveLength(1);
      expect(screen.getByText('You')).toBeInTheDocument();
    });

    it('pages staff views through the shared pagination', () => {
      useAuth.mockReturnValue({ currentUser: { id: 9, role: 'jury' } });
      const onPageChange = vi.fn();

      renderWithProviders(
        <Board
          data={[row(2, 1), row(3, 2)]}
          tasks={tasks}
          challenge={challenge}
          loading={false}
          pages={3}
          onPageChange={onPageChange}
        />,
      );

      expect(screen.queryByRole('button', { name: /Jump to my row/ })).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Next Page' }));
      expect(onPageChange).toHaveBeenCalledWith(2);
    });
  });
});
