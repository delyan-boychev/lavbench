import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { useAuth } from '../../../AuthContext';
import ChallengeService from '../../../services/ChallengeService';
import Row from '../LeaderboardRow';

vi.mock('../../../AuthContext', () => ({ useAuth: vi.fn() }));

vi.mock('../../../context/NotificationsContext', async (importOriginal) => ({
  ...(await importOriginal()),
  useNotifications: () => ({ showToast: vi.fn(), confirm: vi.fn() }),
}));

vi.mock('../../../services/ChallengeService', () => ({
  default: { downloadSubmission: vi.fn() },
}));

vi.mock('../../../utils/download', () => ({ saveBlob: vi.fn() }));

const tasks = [{ id: 10, title: 'Task 1' }];

function renderRow(props) {
  return render(
    <table>
      <tbody>
        <Row
          rank={1}
          tasks={tasks}
          isFinalized={false}
          doubleBlind={true}
          isExpanded={false}
          onToggleExpand={vi.fn()}
          challengeId={12}
          showPublicCols
          activeTab="general"
          challenge={{ id: 12 }}
          {...props}
        />
      </tbody>
    </table>,
  );
}

describe('LeaderboardRow', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('shows a competitor their own name and the alias others see', () => {
    useAuth.mockReturnValue({
      currentUser: { id: 'me', role: 'competitor', name: 'Ana', surname: 'Petrova' },
    });
    renderRow({
      entry: { rank: 1, public_score: 0.5, user: { id: 'me', alias_id: 'Quiet Owl' } },
      isCurrentUser: true,
    });
    expect(screen.getByText('Ana Petrova')).toBeInTheDocument();
    expect(screen.getByText('You')).toHaveClass('rounded-full');
    expect(screen.getByTestId('others-see-alias')).toHaveTextContent('Others see you as Quiet Owl');
  });

  it('labels the baseline row with a badge instead of a name', () => {
    useAuth.mockReturnValue({ currentUser: { id: 'j1', role: 'jury' } });
    renderRow({
      entry: { rank: null, public_score: 0.3, is_baseline_entry: true, label: 'Baseline' },
      isCurrentUser: false,
    });
    expect(screen.getByText('Baseline')).toHaveClass('rounded-full');
  });

  it('drops the alias line once the board shows real names', () => {
    useAuth.mockReturnValue({
      currentUser: { id: 'me', role: 'competitor', name: 'Ana', surname: 'Petrova' },
    });
    renderRow({
      entry: {
        rank: 1,
        public_score: 0.5,
        user: { id: 'me', alias_id: 'Quiet Owl', name: 'Ana', surname: 'Petrova' },
      },
      isCurrentUser: true,
      isFinalized: true,
    });
    expect(screen.queryByTestId('others-see-alias')).toBeNull();
  });

  it('shows another competitor only by alias during a blind contest', () => {
    useAuth.mockReturnValue({ currentUser: { id: 'me', role: 'competitor' } });
    renderRow({
      entry: { rank: 2, public_score: 0.4, user: { id: 'u2', alias_id: 'Brave Fox' } },
      isCurrentUser: false,
    });
    expect(screen.getByText('Brave Fox')).toBeInTheDocument();
    expect(screen.queryByText('You')).toBeNull();
    expect(screen.queryByTestId('others-see-alias')).toBeNull();
  });

  it('downloads an alias-view entry by its alias', async () => {
    useAuth.mockReturnValue({ currentUser: { id: 'j1', role: 'jury' } });
    ChallengeService.downloadSubmission.mockResolvedValue({
      ok: true,
      blob: () => Promise.resolve(new Blob(['x'])),
    });
    renderRow({
      entry: {
        rank: 1,
        public_score: 0.9,
        user: { id: null, alias_id: 'Quiet Owl', is_anonymous: true },
        task_scores: { 10: { public_score: 0.9, submission_id: 5 } },
      },
      isCurrentUser: false,
      isExpanded: true,
    });
    fireEvent.click(screen.getAllByTitle(/download/i)[0]);
    await waitFor(() => {
      expect(ChallengeService.downloadSubmission).toHaveBeenCalledWith(12, 10, 'Quiet Owl');
    });
  });
});
