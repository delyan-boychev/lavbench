import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent, act, within } from '@testing-library/react';
import { renderWithProviders } from '../../test-utils';
import { useAuth } from '../../AuthContext';
import { useApp } from '../../context/AppContext';
import AdminPanel from '../AdminPanel';

// Mock AuthContext
const { mockShowToast } = vi.hoisted(() => ({ mockShowToast: vi.fn() }));
vi.mock('../../context/NotificationsContext', async (importOriginal) => ({
  ...(await importOriginal()),
  useNotifications: () => ({ showToast: mockShowToast, confirm: vi.fn() }),
}));

vi.mock('../../AuthContext', () => ({
  useAuth: vi.fn(),
}));

// Mock AppContext
vi.mock('../../context/AppContext', () => ({
  useApp: vi.fn(),
}));

describe('AdminPanel - Stages and Finalization Actions', () => {
  const mockSetSelectedChallengeById = vi.fn();
  const mockFetchChallenges = vi.fn();
  const mockConfirm = vi.fn();

  const mockStagesChallenge = {
    id: 1,
    title: 'Challenge Alpha',
    is_active: true,
    is_archived: false,
    end_time: '2026-06-13T12:00:00Z',
    window: { state: 'closed', results: 'pending' },
    stages: [
      {
        id: 10,
        title: 'Stage 1',
        stage_number: 1,
        start_time: '2026-06-13T10:00:00Z',
        end_time: '2026-06-13T12:00:00Z',
        is_finalized: false,
        window: { state: 'closed', results: 'pending' },
      },
    ],
    tasks: [],
  };

  /** Render the panel with these challenges as the list API and the context send them. */
  async function renderWith(challenge) {
    useApp.mockReturnValue({
      challenges: [challenge],
      selectedChallenge: challenge,
      setSelectedChallengeById: mockSetSelectedChallengeById,
      fetchChallenges: mockFetchChallenges,
      showToast: mockShowToast,
      confirm: mockConfirm,
    });
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url) =>
        Promise.resolve({
          ok: true,
          json: async () =>
            url.includes('/challenges') ? { items: [challenge], total: 1, pages: 1 } : {},
        }),
      ),
    );
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });
  }

  beforeEach(() => {
    vi.clearAllMocks();

    useAuth.mockReturnValue({
      currentUser: { id: 1, username: 'jury_user', role: 'jury' },
    });

    useApp.mockReturnValue({
      challenges: [mockStagesChallenge],
      selectedChallenge: mockStagesChallenge,
      setSelectedChallengeById: mockSetSelectedChallengeById,
      fetchChallenges: mockFetchChallenges,
      showToast: mockShowToast,
      confirm: mockConfirm,
    });

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url) => {
        if (url.includes('/challenges')) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: [mockStagesChallenge],
              total: 1,
              pages: 1,
            }),
          });
        }
        return Promise.resolve({
          ok: true,
          json: async () => ({}),
        });
      }),
    );
  });

  it('renders stages list in the challenge view', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });
    expect(screen.getByText(/Stage 1\s*:\s*Stage 1/)).toBeInTheDocument();
  });

  it('triggers stage creation modal when "+ Add Stage" is clicked and handles submission', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });

    const addStageBtn = screen.getByText('Add Stage');
    expect(addStageBtn).toBeInTheDocument();

    fireEvent.click(addStageBtn);

    expect(screen.getByText('Create New Stage')).toBeInTheDocument();

    const titleInput = screen.getByLabelText(/Stage Title/i);
    const stageNumInput = screen.getByLabelText(/Stage Number/i);
    const startInput = screen.getByLabelText(/Start Time/i);
    const endInput = screen.getByLabelText(/End Time/i);

    fireEvent.change(titleInput, { target: { value: 'Stage 2' } });
    fireEvent.change(stageNumInput, { target: { value: '2' } });
    fireEvent.change(startInput, { target: { value: '2026-06-13T10:00' } });
    fireEvent.change(endInput, { target: { value: '2026-06-13T12:00' } });

    const submitBtn = screen.getByText('Create Stage');

    await act(async () => {
      fireEvent.click(submitBtn);
    });

    expect(global.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/api/challenges/1/stages'),
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({
          title: 'Stage 2',
          stage_number: 2,
          start_time: '2026-06-13T10:00',
          end_time: '2026-06-13T12:00',
        }),
      }),
    );

    expect(mockShowToast).toHaveBeenCalledWith('Stage created successfully!');
  });

  it('triggers stage editing and submits update', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });

    const stageRow = screen.getByText(/Stage 1\s*:\s*Stage 1/).closest('div').parentElement;
    const editBtn = within(stageRow).getByRole('button', { name: 'Edit' });
    fireEvent.click(editBtn);

    expect(screen.getByText('Edit Stage: Stage 1')).toBeInTheDocument();
    // The stage form replaces the competition list
    expect(screen.queryByText('Stages in this Competition (1)')).not.toBeInTheDocument();

    const titleInput = screen.getByLabelText(/Stage Title/i);
    fireEvent.change(titleInput, { target: { value: 'Stage 1 Renamed' } });

    const saveBtn = screen.getByRole('button', { name: 'Save Changes' });

    await act(async () => {
      fireEvent.click(saveBtn);
    });

    expect(global.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/api/challenges/1/stages/10'),
      expect.objectContaining({
        method: 'PUT',
        body: JSON.stringify({
          title: 'Stage 1 Renamed',
          stage_number: 1,
        }),
      }),
    );

    expect(mockShowToast).toHaveBeenCalledWith('Stage updated successfully!');
  });

  it('triggers stage deletion API call when confirmed', async () => {
    mockConfirm.mockResolvedValue(true);
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });

    const stageRow = screen.getByText(/Stage 1\s*:\s*Stage 1/).closest('div').parentElement;
    const deleteBtn = within(stageRow).getByRole('button', { name: 'Delete' });

    await act(async () => {
      fireEvent.click(deleteBtn);
    });

    expect(mockConfirm).toHaveBeenCalledWith(
      expect.objectContaining({
        title: 'Delete Stage',
      }),
    );

    expect(global.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/api/challenges/1/stages/10'),
      expect.objectContaining({
        method: 'DELETE',
      }),
    );

    expect(mockShowToast).toHaveBeenCalledWith('Stage "Stage 1" deleted.');
  });

  it('triggers stage finalization modal and submits configuration', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });

    const stageRow = screen.getByText(/Stage 1\s*:\s*Stage 1/).closest('div').parentElement;
    const finalizeBtn = within(stageRow).getByRole('button', { name: 'Finalize' });
    fireEvent.click(finalizeBtn);

    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByText('Finalize Stage: Stage 1')).toBeInTheDocument();
    expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();

    const submitBtn = within(dialog).getByRole('button', { name: 'Finalize Stage' });

    await act(async () => {
      fireEvent.click(submitBtn);
    });

    expect(global.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/api/challenges/1/stages/10/finalize'),
      expect.objectContaining({
        method: 'POST',
      }),
    );

    expect(mockShowToast).toHaveBeenCalledWith('Stage finalized successfully!');
  });

  it('offers the competition Finalize once the server closes it, whatever its stages', async () => {
    await renderWith(mockStagesChallenge);

    // The server skips test stages and needs no stage finalised; the dialog shows its reason
    const finalizeChallengeBtn = screen.getAllByRole('button', { name: /Finalize/i })[0];
    expect(finalizeChallengeBtn).not.toBeDisabled();
  });

  it('offers no Finalize and shows the grace badge while the server says grace', async () => {
    const grace = { state: 'grace', results: 'pending' };
    await renderWith({
      ...mockStagesChallenge,
      window: grace,
      stages: [{ ...mockStagesChallenge.stages[0], window: grace }],
    });

    expect(screen.queryByRole('button', { name: /Finalize/i })).not.toBeInTheDocument();
    expect(screen.getAllByText('Grace period')).toHaveLength(2);
  });

  it('allows challenge finalization when all stages are finalized', async () => {
    const mockFinalizedChallenge = {
      ...mockStagesChallenge,
      stages: [
        {
          id: 10,
          title: 'Stage 1',
          stage_number: 1,
          start_time: '2026-06-13T10:00:00Z',
          end_time: '2026-06-13T12:00:00Z',
          is_finalized: true,
        },
      ],
    };

    useApp.mockReturnValue({
      challenges: [mockFinalizedChallenge],
      selectedChallenge: mockFinalizedChallenge,
      setSelectedChallengeById: mockSetSelectedChallengeById,
      fetchChallenges: mockFetchChallenges,
      showToast: mockShowToast,
      confirm: mockConfirm,
    });

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url) => {
        if (url.includes('/challenges')) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: [mockFinalizedChallenge],
              total: 1,
              pages: 1,
            }),
          });
        }
        return Promise.resolve({
          ok: true,
          json: async () => ({}),
        });
      }),
    );

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });

    // The "Finalize" button should be enabled now
    const finalizeChallengeBtn = screen.getAllByRole('button', { name: /Finalize/i })[0];
    expect(finalizeChallengeBtn).not.toBeDisabled();

    fireEvent.click(finalizeChallengeBtn);

    // The confirmation is a dialog over the list, which keeps its own Finalize button
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByText(/Finalize Competition:/i)).toBeInTheDocument();
    expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();

    const confirmBtn = within(dialog).getByRole('button', { name: 'Finalize' });

    await act(async () => {
      fireEvent.click(confirmBtn);
    });

    expect(global.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/api/challenges/1/finalize'),
      expect.objectContaining({
        method: 'POST',
      }),
    );

    expect(mockShowToast).toHaveBeenCalledWith('Scores finalized and de-anonymized!');
  });

  // ── Stage error paths ────────────────────────────────────────────────────

  it('handles stage finalization API error', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });

    const stageRow = screen.getByText(/Stage 1\s*:\s*Stage 1/).closest('div').parentElement;
    const finalizeBtn = within(stageRow).getByRole('button', { name: 'Finalize' });
    fireEvent.click(finalizeBtn);
    expect(screen.getByText('Finalize Stage: Stage 1')).toBeInTheDocument();

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url) => {
        if (url.includes('/api/challenges/1/stages/10/finalize')) {
          return Promise.resolve({ ok: false, json: () => Promise.resolve({ error: 'fail' }) });
        }
        return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
      }),
    );

    const submitBtn = screen.getByRole('button', { name: 'Finalize Stage' });
    await act(async () => {
      fireEvent.click(submitBtn);
    });

    expect(mockShowToast).toHaveBeenCalled();
  });

  it('skips stage delete API call when user cancels confirm', async () => {
    mockConfirm.mockResolvedValue(false);

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });

    const stageRow = screen.getByText(/Stage 1\s*:\s*Stage 1/).closest('div').parentElement;
    const deleteBtn = within(stageRow).getByText('Delete');
    fireEvent.click(deleteBtn);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(mockConfirm).toHaveBeenCalled();
    const deleteCalls = global.fetch.mock.calls.filter(
      ([url]) => typeof url === 'string' && url.includes('/challenges/1/stages/10'),
    );
    expect(deleteCalls).toHaveLength(0);
  });

  it('renders the published-results badge of a finalized revealed stage', async () => {
    const revealedStageChallenge = {
      ...mockStagesChallenge,
      stages: [
        {
          ...mockStagesChallenge.stages[0],
          is_finalized: true,
          reveal_results: true,
          window: { state: 'closed', results: 'published' },
        },
      ],
    };
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url) => {
        if (url.includes('/challenges')) {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              items: [revealedStageChallenge],
              total: 1,
              pages: 1,
            }),
          });
        }
        return Promise.resolve({ ok: true, json: async () => ({}) });
      }),
    );

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });

    // The stage badge should show "public" when finalized and revealed
    expect(screen.getByText('Results published')).toBeInTheDocument();
  });
});
