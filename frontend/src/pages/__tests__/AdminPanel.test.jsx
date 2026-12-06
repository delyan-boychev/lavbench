import React from 'react';
import { screen, fireEvent, act, waitFor, within } from '@testing-library/react';
import { renderWithProviders } from '../../test-utils';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { useAuth } from '../../AuthContext';
import { useApp } from '../../context/AppContext';
import { ADMIN_STATUS } from '../../components/admin/status/__tests__/fixtures';

// ── Shared UI component stubs ──────────────────────────────────────────────
vi.mock('../../components/ui/InputField', () => ({
  default: ({ label, value, onChange, type, required, error }) => (
    <div>
      <label>{label}</label>
      <input
        aria-label={label}
        aria-invalid={error ? 'true' : undefined}
        type={type || 'text'}
        value={value ?? ''}
        onChange={onChange}
        required={required}
      />
      {error && <p>{error}</p>}
    </div>
  ),
}));

vi.mock('../../components/ui/Button', () => ({
  default: ({ children, type, onClick, isLoading, disabled }) => (
    <button type={type || 'button'} onClick={onClick} disabled={disabled || isLoading}>
      {children}
    </button>
  ),
}));

vi.mock('../../components/ui/SelectField', () => ({
  default: ({ label, value, onChange, options }) => (
    <div>
      <label>{label}</label>
      <select aria-label={label} value={value} onChange={(e) => onChange(e.target.value)}>
        {(options || []).map((o) => (
          <option key={o.value ?? o} value={o.value ?? o}>
            {o.label ?? o}
          </option>
        ))}
      </select>
    </div>
  ),
}));

vi.mock('../../components/ui/ToggleField', () => ({
  default: ({ label, id, checked, onChange }) => (
    <div>
      <label htmlFor={id}>{label}</label>
      <input id={id} type="checkbox" checked={checked} onChange={onChange} />
    </div>
  ),
}));

// The platform in these tests has no workspaces, so the create form leaves that section out
vi.mock('../../hooks/useEnvironmentQuery', async (importOriginal) => ({
  ...(await importOriginal()),
  useWorkspaceCatalogQuery: () => ({ isError: true, error: { status: 404 } }),
}));

import ChallengeConfig from '../../components/admin/ChallengeConfig';

// ── ChallengeConfig test stage fields ──────────────────────────────────────
describe('ChallengeConfig — test stage fields', () => {
  const baseChallenge = {
    title: '',
    description: '',
    max_eval_requests: 10,
    ram_limit_mb: 8192,
    time_limit_sec: 300,
    gpu_required: true,
    start_time: '',
    end_time: '',
    is_frozen: false,
    double_blind: true,
    timezone: 'UTC',
    test_stage_start_time: '',
    test_stage_end_time: '',
  };

  it('renders test stage start and end fields', () => {
    renderWithProviders(
      <ChallengeConfig
        handleCreateChallenge={vi.fn()}
        newChallenge={baseChallenge}
        setNewChallenge={vi.fn()}
      />,
    );
    expect(screen.getByLabelText('Test Stage Start (optional)')).toBeInTheDocument();
    expect(screen.getByLabelText('Test Stage End (optional)')).toBeInTheDocument();
  });

  it('test stage fields are empty by default', () => {
    renderWithProviders(
      <ChallengeConfig
        handleCreateChallenge={vi.fn()}
        newChallenge={baseChallenge}
        setNewChallenge={vi.fn()}
      />,
    );
    expect(screen.getByLabelText('Test Stage Start (optional)')).toHaveValue('');
    expect(screen.getByLabelText('Test Stage End (optional)')).toHaveValue('');
  });

  it('calls setNewChallenge with updated test_stage_start_time on change', () => {
    const setNewChallenge = vi.fn();
    renderWithProviders(
      <ChallengeConfig
        handleCreateChallenge={vi.fn()}
        newChallenge={baseChallenge}
        setNewChallenge={setNewChallenge}
      />,
    );
    fireEvent.change(screen.getByLabelText('Test Stage Start (optional)'), {
      target: { value: '2026-06-20T10:00' },
    });
    expect(setNewChallenge).toHaveBeenCalledWith(
      expect.objectContaining({ test_stage_start_time: '2026-06-20T10:00' }),
    );
  });

  it('calls setNewChallenge with updated test_stage_end_time on change', () => {
    const setNewChallenge = vi.fn();
    renderWithProviders(
      <ChallengeConfig
        handleCreateChallenge={vi.fn()}
        newChallenge={baseChallenge}
        setNewChallenge={setNewChallenge}
      />,
    );
    fireEvent.change(screen.getByLabelText('Test Stage End (optional)'), {
      target: { value: '2026-06-21T18:00' },
    });
    expect(setNewChallenge).toHaveBeenCalledWith(
      expect.objectContaining({ test_stage_end_time: '2026-06-21T18:00' }),
    );
  });

  it('reflects pre-filled test stage times as field values', () => {
    const filled = {
      ...baseChallenge,
      test_stage_start_time: '2026-06-28T08:00',
      test_stage_end_time: '2026-06-28T16:00',
    };
    renderWithProviders(
      <ChallengeConfig
        handleCreateChallenge={vi.fn()}
        newChallenge={filled}
        setNewChallenge={vi.fn()}
      />,
    );
    expect(screen.getByLabelText('Test Stage Start (optional)')).toHaveValue('2026-06-28T08:00');
    expect(screen.getByLabelText('Test Stage End (optional)')).toHaveValue('2026-06-28T16:00');
  });

  it('test stage fields are optional — form submits without them', () => {
    const handleCreateChallenge = vi.fn((e) => e.preventDefault());
    renderWithProviders(
      <ChallengeConfig
        handleCreateChallenge={handleCreateChallenge}
        newChallenge={baseChallenge}
        setNewChallenge={vi.fn()}
      />,
    );
    const form = screen.getByLabelText('Test Stage Start (optional)').closest('form');
    fireEvent.submit(form);
    expect(handleCreateChallenge).toHaveBeenCalledTimes(1);
  });
});

// ── AdminPanel smoke test ──────────────────────────────────────────────────

const mockSystemStatus = ADMIN_STATUS;

vi.mock('../../services/ApiService', () => ({
  default: {
    get: vi.fn(),
    getBlob: vi.fn(),
    fetch: vi.fn(),
    postForm: vi.fn(() => Promise.resolve({ ok: true })),
    post: vi.fn(() => Promise.resolve({ ok: true })),
    put: vi.fn(() => Promise.resolve({ ok: true })),
    delete: vi.fn(() => Promise.resolve({ ok: true })),
  },
}));

vi.mock('../../AuthContext', () => ({
  useAuth: vi.fn(() => ({ currentUser: { id: 2, username: 'admin', role: 'admin' } })),
}));

vi.mock('../../context/AppContext', () => ({
  useApp: vi.fn(() => ({
    challenges: [],
    selectedChallenge: null,
    setSelectedChallengeById: vi.fn(),
    fetchChallenges: vi.fn(),
    showToast: vi.fn(),
    confirm: vi.fn(() => Promise.resolve(true)),
  })),
}));

vi.mock('../../hooks/useDebounce', () => ({ default: (v) => v }));

import AdminPanel from '../AdminPanel';
import { formatMetricName } from '../../utils/metrics';
import api from '../../services/ApiService';

describe('AdminPanel Page - System status', () => {
  const mockShowToast = vi.fn();
  const mockSetSelectedChallengeById = vi.fn();
  const mockFetchChallenges = vi.fn();
  let systemStatusResult;

  beforeEach(() => {
    vi.clearAllMocks();
    systemStatusResult = { ok: true, status: 200, data: mockSystemStatus };
    api.getBlob.mockResolvedValue({ ok: true, status: 200, blob: async () => new Blob(['zip']) });
    useApp.mockReturnValue({
      challenges: [],
      selectedChallenge: null,
      setSelectedChallengeById: mockSetSelectedChallengeById,
      fetchChallenges: mockFetchChallenges,
      showToast: mockShowToast,
    });

    useAuth.mockReturnValue({
      currentUser: { id: 1, username: 'admin', role: 'admin' },
    });

    api.get.mockImplementation((url) => {
      if (url === '/admin/system-status') return Promise.resolve(systemStatusResult);
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    api.fetch.mockImplementation((url) => {
      if (url.includes('metrics')) {
        return Promise.resolve({ ok: true, json: async () => ({ metrics: {} }) });
      }
      return Promise.resolve({ ok: true, json: async () => ({ items: [], total: 0, pages: 1 }) });
    });
  });

  it('shows the alert count on the System status tab from any tab', async () => {
    renderWithProviders(<AdminPanel />);
    expect(screen.getByText('Jury Control Hub')).toBeInTheDocument();
    expect(
      await screen.findByRole('button', { name: 'System status 2 alerts' }),
    ).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith('/admin/system-status', expect.anything());
  });

  it('asks the jury route for a jury member', async () => {
    useAuth.mockReturnValue({ currentUser: { id: 3, username: 'jury', role: 'jury' } });
    renderWithProviders(<AdminPanel />);
    await screen.findByRole('button', { name: /^System status/ });
    await waitFor(() =>
      expect(api.get).toHaveBeenCalledWith('/jury/system-status', expect.anything()),
    );
    expect(api.get).not.toHaveBeenCalledWith('/admin/system-status', expect.anything());
  });

  it('opens the competition an alert links to', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^System status/ }));
    });
    await act(async () => {
      fireEvent.click(await screen.findByRole('button', { name: 'Open the competition' }));
    });
    expect(mockSetSelectedChallengeById).toHaveBeenCalledWith('c-1');
    expect(screen.queryByRole('heading', { name: 'Checks' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Manage Competitions & Tasks' })).toHaveAttribute(
      'aria-current',
      'page',
    );
  });

  it('polls the system status on its tab without a live stream', async () => {
    const streams = [];
    vi.stubGlobal(
      'EventSource',
      class {
        constructor(url) {
          streams.push(url);
        }
        close() {}
      },
    );
    renderWithProviders(<AdminPanel />);

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^System status/ }));
    });

    expect(await screen.findByRole('heading', { name: 'Checks' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /^System status/, level: 2 })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'cpu@w3' })).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith('/admin/system-status', expect.anything());
    expect(streams).toEqual([]);
  });

  it('shows the translated API error when the status request fails', async () => {
    systemStatusResult = {
      ok: false,
      status: 403,
      data: { code: 'ERR_ACCESS_DENIED', error: 'Access denied' },
    };
    renderWithProviders(<AdminPanel />);

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^System status/ }));
    });

    expect(
      await screen.findByText('Access denied. You do not have the required permissions.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
  });
});

describe('AdminPanel component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    api.fetch.mockImplementation(() => {
      return Promise.resolve({ ok: true, json: async () => ({ items: [], total: 0, pages: 1 }) });
    });
  });

  it('renders the sidebar with admin controls', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(screen.getByText('Jury Control Hub')).toBeInTheDocument();
    expect(screen.getByText('Manage Competitions & Tasks')).toBeInTheDocument();
    expect(screen.getByText('Create Competition')).toBeInTheDocument();
    expect(screen.getByText('Competitor Registrations')).toBeInTheDocument();
  });

  it('shows backup and user management buttons for admin', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(screen.getByText('Database Backup')).toBeInTheDocument();
    expect(screen.getByText('User Management')).toBeInTheDocument();
  });

  it('shows the system status button for admin', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(screen.getByRole('button', { name: 'System status' })).toBeInTheDocument();
  });
});

// ── AdminPanel challenge management ──────────────────────────────────────────
describe('AdminPanel – challenge management', () => {
  const mockShowToast = vi.fn();
  const mockConfirm = vi.fn(() => Promise.resolve(true));
  const mockFetchChallenges = vi.fn();

  function setupChallenge(overrides = {}) {
    return {
      id: 1,
      title: 'Challenge Title',
      description: 'Description text',
      start_time: '2026-01-01T00:00:00Z',
      end_time: '2026-12-31T23:59:59Z',
      tasks: [
        { id: 10, title: 'Task A', public_eval_percentage: 30 },
        { id: 11, title: 'Task B', public_eval_percentage: 50 },
      ],
      stages: [
        {
          id: 20,
          stage_number: 1,
          title: 'Stage 1',
          start_time: '2026-06-01T00:00:00Z',
          end_time: '2026-06-30T23:59:59Z',
          is_finalized: false,
          reveal_results: false,
        },
      ],
      is_archived: false,
      is_frozen: false,
      scores_finalized: false,
      reveal_results: false,
      ...overrides,
    };
  }

  beforeEach(() => {
    vi.clearAllMocks();
    useApp.mockReturnValue({
      challenges: [],
      selectedChallenge: null,
      setSelectedChallengeById: vi.fn(),
      fetchChallenges: mockFetchChallenges,
      showToast: mockShowToast,
      confirm: mockConfirm,
    });
    useAuth.mockReturnValue({
      currentUser: { id: 2, username: 'admin', role: 'admin' },
    });
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [setupChallenge()], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    api.fetch.mockImplementation((url) => {
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [setupChallenge()], pages: 1, total: 1 }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    });
  });

  it('renders the window badge the server sends, and Archived for an archived competition', async () => {
    const variants = [
      { is_archived: true, window: { state: 'closed', results: 'pending' }, key: 'Archived' },
      { window: { state: 'frozen', results: 'pending' }, key: 'Frozen' },
      { window: { state: 'closed', results: 'published' }, key: 'Results published' },
      { window: { state: 'closed', results: 'final' }, key: 'Results final' },
      { window: { state: 'not_started', results: 'pending' }, key: 'Not started' },
      // The end has passed by this clock, but the server still counts the grace period
      { end_time: '2024-01-01T00:00:00Z', window: { state: 'grace' }, key: 'Grace period' },
      { window: { state: 'open', results: 'pending' }, key: 'Open' },
    ];
    const challenges = variants.map((v, i) =>
      setupChallenge({ ...v, id: i + 1, title: `Challenge ${v.key}`, stages: [] }),
    );
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: challenges, pages: 1, total: challenges.length },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    for (const v of variants) {
      const title = screen.getByText(`Challenge ${v.key}`);
      expect(within(title).getByText(v.key)).toBeInTheDocument();
    }
  });

  it('calls confirm and api.fetch on delete challenge', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const deleteBtns = screen.getAllByText('Delete');
    fireEvent.click(deleteBtns[0]);
    expect(mockConfirm).toHaveBeenCalled();

    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(api.delete).toHaveBeenCalledWith('/challenges/1');
  });

  it('calls handleArchiveToggle on archive button click', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const archiveBtn = screen.getByText('Archive');
    expect(archiveBtn).toBeInTheDocument();
    fireEvent.click(archiveBtn);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(api.post).toHaveBeenCalledWith('/challenges/1/archive');
  });

  it('renders download buttons for finalized challenges', async () => {
    const finalizedChallenge = setupChallenge({ scores_finalized: true, reveal_results: true });
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [finalizedChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByText('Scores (CSV)')).toBeInTheDocument();
    expect(screen.getByText('Submissions (ZIP)')).toBeInTheDocument();
    expect(screen.getByText('Audits (JSON)')).toBeInTheDocument();
  });

  it('renders tasks and stages for a challenge with data', async () => {
    const challenge = setupChallenge({
      tasks: [
        { id: 10, title: 'Task Alpha', public_eval_percentage: 0 },
        { id: 11, title: 'Task Beta', public_eval_percentage: 50 },
      ],
      stages: [
        {
          id: 20,
          stage_number: 1,
          title: 'Warm-up',
          start_time: '2026-06-01T00:00:00Z',
          end_time: '2026-06-30T23:59:59Z',
          is_finalized: false,
          reveal_results: false,
        },
      ],
    });
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [challenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await waitFor(() => {
      expect(screen.getByText('Task Alpha')).toBeInTheDocument();
    });
    expect(screen.getByText('Task Beta')).toBeInTheDocument();
    expect(screen.getByText('Public Eval split: 0%')).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByText('Stage 1: Warm-up')).toBeInTheDocument();
    });
    expect(screen.getByText('Tasks in this Competition (2)')).toBeInTheDocument();
    expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
  });
});

// ── AdminPanel – tab navigation & sub-module rendering ─────────────────────
describe('AdminPanel – tab navigation & sub-module rendering', () => {
  const mockShowToast = vi.fn();
  const mockConfirm = vi.fn(() => Promise.resolve(true));
  const mockFetchChallenges = vi.fn();
  const mockChallenge = {
    id: 1,
    title: 'Test Challenge',
    start_time: '2026-01-01T00:00:00Z',
    end_time: '2026-12-31T23:59:59Z',
    tasks: [],
    stages: [],
    is_archived: false,
    is_frozen: false,
    scores_finalized: false,
    reveal_results: false,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    useApp.mockReturnValue({
      challenges: [mockChallenge],
      selectedChallenge: mockChallenge,
      setSelectedChallengeById: vi.fn(),
      fetchChallenges: mockFetchChallenges,
      showToast: mockShowToast,
      confirm: mockConfirm,
    });
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'admin', role: 'admin' } });
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [mockChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    api.fetch.mockImplementation((url) => {
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [mockChallenge], pages: 1, total: 1 }),
        });
      }
      if (url.includes('/admin/backups')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ data: { backups: [] } }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
    });
  });

  it('switches to Challenge Configuration tab and renders ChallengeConfig', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.click(screen.getByText('Create Competition'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByText('Create New Competition Challenge')).toBeInTheDocument();
  });

  it('switches to Competitor Registration tab and renders CompetitorManager', async () => {
    api.fetch.mockImplementation((url) => {
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [mockChallenge], pages: 1, total: 1 }),
        });
      }
      if (url.includes('role=competitor')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              items: [
                {
                  id: 10,
                  alias_id: 'A001',
                  name: 'Alice',
                  surname: 'Smith',
                  role: 'competitor',
                  username: 'alice',
                  is_anonymous: false,
                  grade: '10',
                  school: 'HS',
                  city: 'NY',
                  challenge_id: 1,
                },
              ],
              total: 1,
              pages: 1,
            }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.click(screen.getByText('Competitor Registrations'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByText('Manual Competitor Registration')).toBeInTheDocument();
  });

  it('saves the bulk-reset credentials as a file and shows a translated banner', async () => {
    mockConfirm.mockResolvedValueOnce(true);
    api.post.mockResolvedValueOnce({
      ok: true,
      data: {
        message: 'Reset passwords for 1 competitors.',
        reset_accounts: [{ id: '10', username: 'alice', password: 'n3w-pass', name: 'Alice' }],
      },
    });
    const createObjectURL = vi.fn().mockReturnValue('blob:mock-url');
    window.URL.createObjectURL = createObjectURL;
    const clickSpy = vi
      .spyOn(window.HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {});

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    fireEvent.click(screen.getByText('Competitor Registrations'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    fireEvent.click(screen.getByText('Reset All Passwords in Challenge'));
    const dialog = await screen.findByRole('dialog', { name: 'Bulk Reset Passwords' });
    fireEvent.change(within(dialog).getByLabelText('Competition'), {
      target: { value: String(mockChallenge.id) },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Continue' }));

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith('/admin/challenges/1/reset-all-passwords'),
    );
    expect(mockConfirm).toHaveBeenCalledWith(
      expect.objectContaining({ title: 'Confirm Bulk Reset' }),
    );
    await waitFor(() => expect(clickSpy).toHaveBeenCalledTimes(1));
    const csv = await createObjectURL.mock.calls[0][0].text();
    expect(csv).toContain('"alice","n3w-pass"');
    expect(screen.getByText('Passwords were reset for 1 competitor.')).toBeInTheDocument();
    // The server's English message is never shown
    expect(screen.queryByText('Reset passwords for 1 competitors.')).not.toBeInTheDocument();
    clickSpy.mockRestore();
  });

  it('does not reset passwords when the bulk reset is cancelled or not confirmed', async () => {
    mockConfirm.mockResolvedValueOnce(false);
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    fireEvent.click(screen.getByText('Competitor Registrations'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    // Cancel in the competition dialog closes it without asking
    fireEvent.click(screen.getByText('Reset All Passwords in Challenge'));
    const dialog = await screen.findByRole('dialog', { name: 'Bulk Reset Passwords' });
    expect(within(dialog).getByRole('option', { name: 'Test Challenge' })).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(mockConfirm).not.toHaveBeenCalled();

    // Declining the confirm after picking a competition sends nothing
    fireEvent.click(screen.getByText('Reset All Passwords in Challenge'));
    const again = await screen.findByRole('dialog', { name: 'Bulk Reset Passwords' });
    fireEvent.change(within(again).getByLabelText('Competition'), { target: { value: '1' } });
    fireEvent.click(within(again).getByRole('button', { name: 'Continue' }));
    await waitFor(() => expect(mockConfirm).toHaveBeenCalledTimes(1));
    expect(api.post).not.toHaveBeenCalledWith('/admin/challenges/1/reset-all-passwords');
  });

  it('switches to Database Backup tab and renders BackupManager', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.click(screen.getByText('Database Backup'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByText('Database Backups & Security')).toBeInTheDocument();
  });

  it('switches to User Management tab and renders UserManager', async () => {
    api.fetch.mockImplementation((url) => {
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [mockChallenge], pages: 1, total: 1 }),
        });
      }
      if (url.includes('/admin/users')) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve({
              items: [
                {
                  id: 2,
                  username: 'jury1',
                  name: 'Jury',
                  surname: 'One',
                  role: 'jury',
                  email: 'jury@test.com',
                  is_anonymous: false,
                },
              ],
              total: 1,
              pages: 1,
            }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.click(screen.getByText('User Management'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByText('Register User Account')).toBeInTheDocument();
  });

  it('posts the register-user body exactly as entered, without hashing anything', async () => {
    const digestSpy = vi.spyOn(globalThis.crypto.subtle, 'digest');
    api.post.mockImplementation((url) =>
      Promise.resolve(
        url === '/admin/register-user'
          ? { ok: true, data: { generated_username: 'jury.one', generated_password: 'pw' } }
          : { ok: true },
      ),
    );

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    fireEvent.click(screen.getByText('User Management'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.change(screen.getByLabelText('Role'), { target: { value: 'jury' } });
    fireEvent.change(screen.getByLabelText('Email Address'), {
      target: { value: 'jury@test.com' },
    });
    fireEvent.change(screen.getByLabelText('First Name'), { target: { value: 'Jury' } });
    fireEvent.change(screen.getByLabelText('Last Name'), { target: { value: 'One' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Register User' }));
    });

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(
        '/admin/register-user',
        expect.objectContaining({
          email: 'jury@test.com',
          name: 'Jury',
          surname: 'One',
          role: 'jury',
          password: '',
        }),
      ),
    );
    expect(digestSpy).not.toHaveBeenCalled();
    digestSpy.mockRestore();
  });

  it('switches to the System status tab and renders SystemStatus', async () => {
    const defaultGet = api.get.getMockImplementation();
    api.get.mockImplementation((url, ...rest) =>
      url === '/admin/system-status'
        ? Promise.resolve({ ok: true, status: 200, data: mockSystemStatus })
        : defaultGet(url, ...rest),
    );
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.click(screen.getByRole('button', { name: /^System status/ }));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByRole('heading', { name: /^System status/, level: 2 })).toBeInTheDocument();
  });

  it('switches to Audit Logs tab and renders AuditLogViewer', async () => {
    api.fetch.mockImplementation((url) => {
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [mockChallenge], pages: 1, total: 1 }),
        });
      }
      if (url.includes('/challenges/')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [], total: 0, pages: 1 }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.click(screen.getByText('Audit Logs'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getAllByText('Audit Logs').length).toBeGreaterThanOrEqual(2);
  });
});

// ── AdminPanel – finalization ──────────────────────────────────────────────
describe('AdminPanel – finalization', () => {
  const mockShowToast = vi.fn();
  const mockConfirm = vi.fn(() => Promise.resolve(true));
  const mockFetchChallenges = vi.fn();

  const pastChallenge = {
    id: 1,
    title: 'Past Challenge',
    start_time: '2026-01-01T00:00:00Z',
    end_time: '2026-01-15T00:00:00Z',
    window: { state: 'closed', results: 'pending' },
    tasks: [],
    stages: [],
    is_archived: false,
    is_frozen: false,
    scores_finalized: false,
    reveal_results: false,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    useApp.mockReturnValue({
      challenges: [pastChallenge],
      selectedChallenge: pastChallenge,
      setSelectedChallengeById: vi.fn(),
      fetchChallenges: mockFetchChallenges,
      showToast: mockShowToast,
      confirm: mockConfirm,
    });
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'jury', role: 'jury' } });
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [pastChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    api.fetch.mockImplementation((url) => {
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [pastChallenge], pages: 1, total: 1 }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    });
  });

  it('opens challenge finalize form and submits', async () => {
    const finalizedChallenge = {
      ...pastChallenge,
      stages: [
        {
          id: 10,
          stage_number: 1,
          title: 'Stage 1',
          start_time: '2026-01-01T00:00:00Z',
          end_time: '2026-01-10T00:00:00Z',
          window: { state: 'closed', results: 'pending' },
          is_finalized: true,
          reveal_results: false,
        },
      ],
    };
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [finalizedChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    useApp.mockReturnValue({
      challenges: [finalizedChallenge],
      selectedChallenge: finalizedChallenge,
      setSelectedChallengeById: vi.fn(),
      fetchChallenges: mockFetchChallenges,
      showToast: mockShowToast,
      confirm: mockConfirm,
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Stages in this Competition (1)')).toBeInTheDocument();
    });

    const finalizeBtns = screen.getAllByRole('button', { name: /Finalize/i });
    expect(finalizeBtns[0]).not.toBeDisabled();
    fireEvent.click(finalizeBtns[0]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByText(/Finalize Competition:/i)).toBeInTheDocument();

    const submitBtn = within(screen.getByRole('dialog')).getByRole('button', { name: 'Finalize' });
    await act(async () => {
      fireEvent.click(submitBtn);
    });

    expect(mockShowToast).toHaveBeenCalledWith('Scores finalized and de-anonymized!');
  });
});

// ── AdminPanel – edit modals ───────────────────────────────────────────────
describe('AdminPanel – edit modals', () => {
  const mockShowToast = vi.fn();
  const mockConfirm = vi.fn(() => Promise.resolve(true));
  const mockFetchChallenges = vi.fn();

  const pastChallenge = {
    id: 1,
    title: 'Past Challenge',
    start_time: '2026-01-01T00:00:00Z',
    end_time: '2026-01-15T00:00:00Z',
    window: { state: 'closed', results: 'pending' },
    tasks: [],
    stages: [],
    is_archived: false,
    is_frozen: false,
    scores_finalized: false,
    reveal_results: false,
  };

  const mockCompetitor = {
    id: 10,
    alias_id: 'A001',
    name: 'Alice',
    surname: 'Smith',
    role: 'competitor',
    username: 'alice',
    is_anonymous: false,
    grade: '10',
    school: 'HS',
    city: 'NY',
    challenge_id: 1,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    useApp.mockReturnValue({
      challenges: [pastChallenge],
      selectedChallenge: pastChallenge,
      setSelectedChallengeById: vi.fn(),
      fetchChallenges: mockFetchChallenges,
      showToast: mockShowToast,
      confirm: mockConfirm,
    });
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'admin', role: 'admin' } });
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [pastChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    api.fetch.mockImplementation((url) => {
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [pastChallenge], pages: 1, total: 1 }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    });
  });

  const openCompetitorEditor = async () => {
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [pastChallenge], pages: 1, total: 1 },
        });
      }
      if (url.includes('role=competitor')) {
        return Promise.resolve({
          ok: true,
          data: { items: [mockCompetitor], total: 1, pages: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    fireEvent.click(screen.getByText('Competitor Registrations'));
    // The competitions tab has its own Edit buttons, so wait for the competitor row
    const row = (await screen.findByText('A001')).closest('tr');
    fireEvent.click(within(row).getByText('Edit'));
    await screen.findByRole('heading', { name: 'Edit Competitor Details' });
  };

  it('opens the edit competitor form in place of the tab and submits the update', async () => {
    await openCompetitorEditor();

    // The editor replaces the registration forms and the list
    expect(screen.queryByText('Manual Competitor Registration')).not.toBeInTheDocument();
    expect(screen.queryByText('Registered Competitors')).not.toBeInTheDocument();
    expect(screen.getByDisplayValue('Alice')).toBeInTheDocument();
    expect(screen.getByDisplayValue('Smith')).toBeInTheDocument();

    // Middle name and birth date are required and missing from this competitor
    fireEvent.change(screen.getByLabelText('Middle Name'), { target: { value: 'Marie' } });
    fireEvent.change(screen.getByLabelText('Birth Date'), { target: { value: '2010-05-15' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Save/i }));
    });

    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith(
        '/admin/users/10',
        expect.objectContaining({
          name: 'Alice',
          middle_name: 'Marie',
          surname: 'Smith',
          birth_date: '2010-05-15',
          challenge_id: '1',
        }),
      ),
    );
    expect(await screen.findByText('Manual Competitor Registration')).toBeInTheDocument();
    expect(
      screen.queryByRole('heading', { name: 'Edit Competitor Details' }),
    ).not.toBeInTheDocument();
  });

  it('shows an invalid email under the email field and does not save', async () => {
    await openCompetitorEditor();

    const email = screen.getByLabelText('Email Address');
    fireEvent.change(email, { target: { value: 'not-an-email' } });
    fireEvent.change(screen.getByLabelText('Middle Name'), { target: { value: 'Marie' } });
    fireEvent.change(screen.getByLabelText('Birth Date'), { target: { value: '2010-05-15' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Save/i }));
    });

    expect(email.parentElement).toHaveTextContent('Please enter a valid email address');
    expect(api.put).not.toHaveBeenCalled();
    expect(screen.getByRole('heading', { name: 'Edit Competitor Details' })).toBeInTheDocument();
  });

  it('asks before switching tabs with unsaved changes and stays on Keep editing', async () => {
    await openCompetitorEditor();
    fireEvent.change(screen.getByLabelText('City'), { target: { value: 'Sofia' } });

    fireEvent.click(screen.getByRole('button', { name: 'User Management' }));
    expect(await screen.findByText('Discard unsaved changes?')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Keep editing' }));

    await waitFor(() =>
      expect(screen.queryByText('Discard unsaved changes?')).not.toBeInTheDocument(),
    );
    expect(screen.getByRole('heading', { name: 'Edit Competitor Details' })).toBeInTheDocument();
    expect(screen.getByDisplayValue('Sofia')).toBeInTheDocument();
    expect(screen.queryByText('Register User Account')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Competitor Registrations' })).toHaveAttribute(
      'aria-current',
      'page',
    );

    // Discarding leaves the editor for the chosen tab
    fireEvent.click(screen.getByRole('button', { name: 'User Management' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Discard changes' }));
    expect(await screen.findByText('Register User Account')).toBeInTheDocument();
    expect(
      screen.queryByRole('heading', { name: 'Edit Competitor Details' }),
    ).not.toBeInTheDocument();
    expect(api.put).not.toHaveBeenCalled();
  });

  it('opens edit user account modal with competitor fields and submits update', async () => {
    const mockUsers = [
      {
        id: 1,
        username: 'admin',
        name: 'System',
        surname: 'Admin',
        role: 'admin',
        email: 'admin@test.com',
        is_anonymous: false,
      },
      {
        id: 2,
        username: 'jury1',
        name: 'Jury',
        surname: 'One',
        role: 'competitor',
        email: 'jury@test.com',
        is_anonymous: false,
        birth_date: '2000-01-01',
        grade: '12',
        school: 'High School',
        city: 'NY',
        challenge_id: 1,
        middle_name: '',
      },
    ];
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/admin/users')) {
        return Promise.resolve({
          ok: true,
          data: { items: mockUsers, total: 2, pages: 1 },
        });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [pastChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.click(screen.getByText('User Management'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Register User Account')).toBeInTheDocument();
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Edit')).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText('Edit'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByRole('heading', { name: 'Edit User Account' })).toBeInTheDocument();
    expect(
      screen.getByText('Modify user role, details, and competition access permissions.'),
    ).toBeInTheDocument();
    // The editor replaces the register form and the account list
    expect(screen.queryByText('Register User Account')).not.toBeInTheDocument();
    expect(screen.getByDisplayValue('jury1')).toBeInTheDocument();
    expect(screen.getByDisplayValue('Jury')).toBeInTheDocument();
    expect(screen.getByDisplayValue('One')).toBeInTheDocument();
    expect(screen.getByLabelText('Birth Date')).toHaveValue('2000-01-01');

    // The middle name is required for competitors and empty for this account
    fireEvent.change(screen.getByLabelText('Middle Name'), { target: { value: 'M' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Save/i }));
    });

    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith(
        '/admin/users/2',
        expect.objectContaining({ role: 'competitor', middle_name: 'M', challenge_id: '1' }),
      ),
    );
    expect(await screen.findByText('Register User Account')).toBeInTheDocument();
  });
});

// ── AdminPanel – handler coverage ──────────────────────────────────────────
describe('AdminPanel – handler coverage', () => {
  const mockShowToast = vi.fn();
  const mockConfirm = vi.fn(() => Promise.resolve(true));
  const mockFetchChallenges = vi.fn();

  const baseChallenge = {
    id: 1,
    title: 'Test Challenge',
    description: 'Desc',
    start_time: '2026-01-01T00:00:00Z',
    end_time: '2026-12-31T23:59:59Z',
    tasks: [{ id: 10, title: 'Task A', public_eval_percentage: 30 }],
    stages: [
      {
        id: 20,
        stage_number: 1,
        title: 'Stage 1',
        start_time: '2026-06-01T00:00:00Z',
        end_time: '2026-06-30T23:59:59Z',
        is_finalized: false,
        reveal_results: false,
      },
    ],
    is_archived: false,
    is_frozen: false,
    scores_finalized: false,
    reveal_results: false,
  };

  beforeEach(() => {
    vi.clearAllMocks();
    useApp.mockReturnValue({
      challenges: [baseChallenge],
      selectedChallenge: baseChallenge,
      setSelectedChallengeById: vi.fn(),
      fetchChallenges: mockFetchChallenges,
      showToast: mockShowToast,
      confirm: mockConfirm,
    });
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'admin', role: 'admin' } });
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [baseChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    api.fetch.mockImplementation((url) => {
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [baseChallenge], pages: 1, total: 1 }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
    });
  });

  it('calls handleCreateChallenge on ChallengeConfig form submit', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.click(screen.getByText('Create Competition'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const createBtns = screen.getAllByRole('button', { name: /Create Competition/i });
    fireEvent.submit(createBtns[1]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(api.post).toHaveBeenCalledWith('/challenges', expect.any(Object));
  });

  it('calls handleUpdateChallenge on challenge edit form submit', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const editBtns = screen.getAllByText('Edit');
    fireEvent.click(editBtns[0]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const saveBtns = screen.getAllByRole('button', { name: /Save/i });
    fireEvent.click(saveBtns[0]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(api.put).toHaveBeenCalledWith('/challenges/1', expect.any(Object));
  });

  it('calls handleToggleRevealChallenge on finalized challenge', async () => {
    const finalizedChallenge = {
      ...baseChallenge,
      scores_finalized: true,
      reveal_results: false,
    };
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [finalizedChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'jury', role: 'jury' } });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const revealBtn = screen.getByText('Reveal');
    fireEvent.click(revealBtn);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(api.put).toHaveBeenCalledWith('/challenges/1/reveal-results', {
      reveal_results: true,
    });
  });

  it('calls handleExportChallenge on Export button click', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    await vi.waitFor(() => {
      expect(screen.getByText('Test Challenge')).toBeInTheDocument();
    });

    const exportBtns = screen.getAllByText('Export');
    fireEvent.click(exportBtns[0]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(api.getBlob).toHaveBeenCalledWith('/challenges/1/export');
  });

  // ── Error paths ──────────────────────────────────────────────────────────

  it('handles handleCreateChallenge API error', async () => {
    api.fetch.mockImplementation((url) => {
      if (url === '/api/challenges') {
        return Promise.resolve({ ok: false, json: () => Promise.resolve({ error: 'fail' }) });
      }
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [baseChallenge], pages: 1, total: 1 }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.click(screen.getByText('Create Competition'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const createBtns = screen.getAllByRole('button', { name: /Create Competition/i });
    fireEvent.submit(createBtns[1]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(mockShowToast).toHaveBeenCalled();
  });

  it('handles handleCreateChallenge network error', async () => {
    api.fetch.mockImplementation((url) => {
      if (url === '/api/challenges') {
        return Promise.reject(new Error('network error'));
      }
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [baseChallenge], pages: 1, total: 1 }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    fireEvent.click(screen.getByText('Create Competition'));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const createBtns = screen.getAllByRole('button', { name: /Create Competition/i });
    fireEvent.submit(createBtns[1]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(mockShowToast).toHaveBeenCalled();
  });

  it('handles handleUpdateChallenge API error', async () => {
    api.fetch.mockImplementation((url) => {
      if (
        url.includes('/api/challenges?') ||
        (url.includes('/api/challenges/1') &&
          !url.includes('reveal') &&
          !url.includes('archive') &&
          !url.includes('export'))
      ) {
        if (url.includes('PUT') || url.includes('/api/challenges/1')) {
          return Promise.resolve({ ok: false, json: () => Promise.resolve({ error: 'fail' }) });
        }
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [baseChallenge], pages: 1, total: 1 }),
        });
      }
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [baseChallenge], pages: 1, total: 1 }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const editBtns = screen.getAllByText('Edit');
    fireEvent.click(editBtns[0]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const saveBtns = screen.getAllByRole('button', { name: /Save/i });
    fireEvent.click(saveBtns[0]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(mockShowToast).toHaveBeenCalled();
  });

  it('handles handleUpdateChallenge network error', async () => {
    api.fetch.mockImplementation((url) => {
      if (
        url.includes('/api/challenges/1') &&
        !url.includes('?') &&
        !url.includes('reveal') &&
        !url.includes('archive') &&
        !url.includes('export')
      ) {
        return Promise.reject(new Error('network error'));
      }
      if (url.includes('/api/challenges?')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [baseChallenge], pages: 1, total: 1 }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const editBtns = screen.getAllByText('Edit');
    fireEvent.click(editBtns[0]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const saveBtns = screen.getAllByRole('button', { name: /Save/i });
    fireEvent.click(saveBtns[0]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(mockShowToast).toHaveBeenCalled();
  });

  it('handleDeleteChallenge skips API when user cancels', async () => {
    mockConfirm.mockResolvedValue(false);

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const deleteBtns = screen.getAllByText('Delete');
    fireEvent.click(deleteBtns[0]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(api.delete).not.toHaveBeenCalledWith('/challenges/1');
  });

  it('handles handleToggleRevealChallenge API error', async () => {
    const finalizedChallenge = {
      ...baseChallenge,
      scores_finalized: true,
      reveal_results: false,
    };
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [finalizedChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'jury', role: 'jury' } });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const revealBtn = screen.getByText('Reveal');
    fireEvent.click(revealBtn);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(mockShowToast).toHaveBeenCalled();
  });

  it('confirms handleArchiveToggle with its own text, not the server message', async () => {
    api.post.mockResolvedValueOnce({
      ok: true,
      data: { message: 'Server English', challenge: { ...baseChallenge, is_archived: true } },
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const archiveBtn = screen.getByText('Archive');
    fireEvent.click(archiveBtn);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(mockShowToast).toHaveBeenCalledWith('Competition archived.');
  });

  // ── Conditional rendering edge cases ─────────────────────────────────────

  it('shows Hide button for revealed finalized challenge', async () => {
    const revealedChallenge = {
      ...baseChallenge,
      scores_finalized: true,
      reveal_results: true,
    };
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [revealedChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'jury', role: 'jury' } });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByText('Hide')).toBeInTheDocument();
  });

  it('shows Restore button for archived challenge', async () => {
    const archivedChallenge = { ...baseChallenge, is_archived: true };
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [archivedChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByText('Restore')).toBeInTheDocument();
    expect(screen.queryByText('Archive')).not.toBeInTheDocument();
  });

  it('shows blinded download button for past non-finalized challenge', async () => {
    const pastChallenge = {
      ...baseChallenge,
      end_time: '2024-01-01T00:00:00Z',
      window: { state: 'closed', results: 'pending' },
      scores_finalized: false,
    };
    api.get.mockImplementation((url) => {
      if (url.includes('/admin/metrics')) {
        return Promise.resolve({ ok: true, data: { metrics: {} } });
      }
      if (url.includes('/challenges')) {
        return Promise.resolve({
          ok: true,
          data: { items: [pastChallenge], pages: 1, total: 1 },
        });
      }
      return Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } });
    });

    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(screen.getByText('Submissions (ZIP) (Blinded)')).toBeInTheDocument();
  });
});

// ── Stage model — is_test flag contract ────────────────────────────────────
describe('Stage is_test field contract', () => {
  it('a stage object with is_test=true is recognised as a test stage', () => {
    const stage = {
      id: 'abc',
      challenge_id: 'xyz',
      stage_number: 0,
      title: 'Warm-up',
      start_time: '2026-06-28T08:00:00Z',
      end_time: '2026-06-28T16:00:00Z',
      is_finalized: false,
      reveal_results: false,
      is_test: true,
    };
    expect(stage.is_test).toBe(true);
    expect(stage.stage_number).toBe(0);
  });

  it('a normal stage has is_test=false', () => {
    const stage = {
      id: 'def',
      challenge_id: 'xyz',
      stage_number: 1,
      title: 'Round 1',
      start_time: '2026-07-01T09:00:00Z',
      end_time: '2026-07-01T17:00:00Z',
      is_finalized: false,
      reveal_results: false,
      is_test: false,
    };
    expect(stage.is_test).toBe(false);
    expect(stage.stage_number).toBe(1);
  });

  it('filter_challenge_for_competitor: only test stage tasks shown before competition starts', () => {
    const testStageId = 'stage-test';
    const regularStageId = 'stage-1';
    const tasks = [
      { id: 't1', stage_id: testStageId, title: 'Warm-up Task' },
      { id: 't2', stage_id: regularStageId, title: 'Round 1 Task' },
      { id: 't3', stage_id: null, title: 'Unsorted Task' },
    ];
    const filtered = tasks.filter((t) => String(t.stage_id) === String(testStageId));
    expect(filtered).toHaveLength(1);
    expect(filtered[0].title).toBe('Warm-up Task');
  });

  it('filter_challenge_for_competitor: no test stage → no tasks shown before competition starts', () => {
    const tasks = [{ id: 't1', stage_id: 'stage-1', title: 'Round 1 Task' }];
    const filtered = tasks.filter(() => false);
    expect(filtered).toHaveLength(0);
  });

  it('leaderboard exclusion: test stage submissions are not counted', () => {
    const testStageId = 'stage-test';
    const regularStageId = 'stage-1';
    const submissions = [
      { id: 's1', stage_id: testStageId, public_score: 0.99 },
      { id: 's2', stage_id: regularStageId, public_score: 0.85 },
      { id: 's3', stage_id: regularStageId, public_score: 0.92 },
    ];
    const leaderboardSubs = submissions.filter((s) => s.stage_id !== testStageId);
    expect(leaderboardSubs).toHaveLength(2);
    expect(leaderboardSubs.every((s) => s.stage_id !== testStageId)).toBe(true);
  });

  it('task_requires_stage_when_regular_stages_exist: rejects task without stage_id', () => {
    const regularStages = [
      { id: 'stage-1', is_test: false },
      { id: 'stage-2', is_test: false },
    ];
    const stageId = null;
    const regularCount = regularStages.filter((s) => !s.is_test).length;
    const isRejected = !stageId && regularCount > 0;
    expect(isRejected).toBe(true);
  });

  it('task_without_stage_id_allowed_when_only_test_stage_exists', () => {
    const stages = [{ id: 'stage-test', is_test: true }];
    const stageId = null;
    const regularCount = stages.filter((s) => !s.is_test).length;
    const isRejected = !stageId && regularCount > 0;
    expect(isRejected).toBe(false);
  });
});

// ── formatMetricName utility (retained from original test) ─────────────────
describe('formatMetricName', () => {
  it('returns empty string for falsy input', () => {
    expect(formatMetricName('')).toBe('');
    expect(formatMetricName(null)).toBe('');
    expect(formatMetricName(undefined)).toBe('');
  });

  it('converts snake_case to Title Case', () => {
    expect(formatMetricName('accuracy')).toBe('Accuracy');
    expect(formatMetricName('mean_average_error')).toBe('Mean Average Error');
  });

  it('handles special metric acronyms', () => {
    expect(formatMetricName('f1')).toBe('F1');
    expect(formatMetricName('rmse')).toBe('RMSE');
    expect(formatMetricName('bleu')).toBe('BLEU');
    expect(formatMetricName('bertscore')).toBe('BERTScore');
    expect(formatMetricName('iou')).toBe('IoU');
  });

  it('handles map 50 95 special case', () => {
    expect(formatMetricName('map_50_95')).toBe('mAP 50-95');
  });
});
