import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router';
import { useAuth } from '../../../AuthContext';
import { useApp } from '../../../context/AppContext';
import { GuideProvider, useGuide } from '../../../context/GuideContext';
import CompetitionBar from '../CompetitionBar';

// Mock AuthContext
vi.mock('../../../AuthContext', () => ({
  useAuth: vi.fn(),
}));

// Mock AppContext
vi.mock('../../../context/AppContext', () => ({
  useApp: vi.fn(),
}));

// Mock SelectField to make assertion on its presence simpler
vi.mock('../../ui/SelectField', () => ({
  default: ({ options, value, onChange, placeholder }) => (
    <div data-testid="mock-custom-select">
      <span data-testid="select-placeholder">{placeholder}</span>
      <select data-testid="select-element" value={value} onChange={(e) => onChange(e.target.value)}>
        {options.map((opt) => (
          <option key={opt.value} value={opt.value}>
            {opt.label}
          </option>
        ))}
      </select>
    </div>
  ),
}));

function Probe() {
  const { howtoOpen } = useGuide();
  const location = useLocation();
  return <span data-testid="probe">{`${howtoOpen}|${location.pathname}`}</span>;
}

function renderBar(path = '/challenges/1') {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <GuideProvider>
        <CompetitionBar />
        <Probe />
      </GuideProvider>
    </MemoryRouter>,
  );
}

describe('CompetitionBar Component', () => {
  const mockSetSelectedChallengeById = vi.fn();

  const mockChallenges = [
    { id: 1, title: 'Challenge Alpha', is_archived: false },
    { id: 2, title: 'Challenge Beta', is_archived: false },
  ];

  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders dropdown for jury/admin users', () => {
    useAuth.mockReturnValue({
      currentUser: { id: 1, username: 'jury_user', role: 'jury' },
    });

    useApp.mockReturnValue({
      challenges: mockChallenges,
      selectedChallenge: mockChallenges[0],
      setSelectedChallengeById: mockSetSelectedChallengeById,
    });

    renderBar();

    expect(screen.getByTestId('mock-custom-select')).toBeInTheDocument();
    expect(screen.queryByTestId('competitor-competition-label')).not.toBeInTheDocument();
    expect(screen.getByText('Challenge Alpha')).toBeInTheDocument();
  });

  it('marks an archived competition with a badge', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'admin', role: 'admin' } });
    const archived = { id: 3, title: 'Challenge Gamma', is_archived: true };
    useApp.mockReturnValue({
      challenges: [...mockChallenges, archived],
      selectedChallenge: archived,
      setSelectedChallengeById: mockSetSelectedChallengeById,
    });

    renderBar('/challenges/3');

    expect(screen.getByText('Archived')).toHaveClass('rounded-full');
  });

  it('renders stylized badge instead of selectbox for competitor role', () => {
    useAuth.mockReturnValue({
      currentUser: { id: 2, username: 'competitor_user', role: 'competitor' },
    });

    useApp.mockReturnValue({
      challenges: mockChallenges,
      selectedChallenge: mockChallenges[0],
      setSelectedChallengeById: mockSetSelectedChallengeById,
    });

    renderBar();

    expect(screen.queryByTestId('mock-custom-select')).not.toBeInTheDocument();

    const badge = screen.getByTestId('competitor-competition-label');
    expect(badge).toBeInTheDocument();
    expect(badge).toHaveTextContent('Challenge Alpha');
    // Theme classes the light theme overrides, not fixed colours
    expect(badge).toHaveClass('bg-indigo-500/10', 'text-indigo-400');
    expect(badge.style.color).toBe('');
    expect(screen.getByTitle('Your assigned competition')).toBeInTheDocument();
  });

  it('displays fallback text when competitor has no challenge selected', () => {
    useAuth.mockReturnValue({
      currentUser: { id: 2, username: 'competitor_user', role: 'competitor' },
    });

    useApp.mockReturnValue({
      challenges: mockChallenges,
      selectedChallenge: null,
      setSelectedChallengeById: mockSetSelectedChallengeById,
    });

    renderBar();

    const badge = screen.getByTestId('competitor-competition-label');
    expect(badge).toBeInTheDocument();
    expect(badge).toHaveTextContent('No Competition Assigned');
  });

  it('offers staff no stage panel button', () => {
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'jury_user', role: 'jury' } });
    useApp.mockReturnValue({
      challenges: mockChallenges,
      selectedChallenge: mockChallenges[0],
      setSelectedChallengeById: mockSetSelectedChallengeById,
    });
    renderBar();
    expect(screen.queryByTestId('howto-open')).toBeNull();
  });

  it('reopens the stage panel on the task page for a competitor', () => {
    useAuth.mockReturnValue({
      currentUser: { id: 2, username: 'competitor_user', role: 'competitor' },
    });
    useApp.mockReturnValue({
      challenges: mockChallenges,
      selectedChallenge: mockChallenges[0],
      setSelectedChallengeById: mockSetSelectedChallengeById,
    });
    renderBar('/challenges/1/leaderboard');
    const button = screen.getByRole('button', { name: 'How this stage works' });
    expect(screen.getByTestId('probe')).toHaveTextContent('false|/challenges/1/leaderboard');
    fireEvent.click(button);
    expect(screen.getByTestId('probe')).toHaveTextContent('true|/challenges/1');
  });

  it('stays on the task page when the panel is opened there', () => {
    useAuth.mockReturnValue({
      currentUser: { id: 2, username: 'competitor_user', role: 'competitor' },
    });
    useApp.mockReturnValue({
      challenges: mockChallenges,
      selectedChallenge: mockChallenges[0],
      setSelectedChallengeById: mockSetSelectedChallengeById,
    });
    renderBar('/challenges/1');
    fireEvent.click(screen.getByTestId('howto-open'));
    expect(screen.getByTestId('probe')).toHaveTextContent('true|/challenges/1');
  });

  it('shows no stage panel button without a competition', () => {
    useAuth.mockReturnValue({
      currentUser: { id: 2, username: 'competitor_user', role: 'competitor' },
    });
    useApp.mockReturnValue({
      challenges: [],
      selectedChallenge: null,
      setSelectedChallengeById: mockSetSelectedChallengeById,
    });
    renderBar('/challenges');
    expect(screen.queryByTestId('howto-open')).toBeNull();
  });
});
