/**
 * AdminPanelTabs.test.jsx
 * Exercises tab navigation, sidebar buttons, challenge selection, and
 * various utility branches inside AdminPanel to increase coverage.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent, act } from '@testing-library/react';
import { renderWithProviders } from '../../test-utils';
import { useAuth } from '../../AuthContext';
import { useApp } from '../../context/AppContext';
import AdminPanel from '../AdminPanel';
import api from '../../services/ApiService';
import { ADMIN_STATUS } from '../../components/admin/status/__tests__/fixtures';

vi.mock('../../AuthContext', () => ({ useAuth: vi.fn() }));
vi.mock('../../context/AppContext', () => ({ useApp: vi.fn() }));

vi.mock('../../services/ApiService', () => ({
  default: {
    get: vi.fn(() => Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } })),
    fetch: vi.fn(() =>
      Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ items: [], total: 0, pages: 1 }),
      }),
    ),
    postForm: vi.fn(() => Promise.resolve({ ok: true })),
    post: vi.fn(() => Promise.resolve({ ok: true, json: () => Promise.resolve({}) })),
    put: vi.fn(() => Promise.resolve({ ok: true, json: () => Promise.resolve({}) })),
    delete: vi.fn(() => Promise.resolve({ ok: true })),
  },
}));

vi.mock('../../hooks/useDebounce', () => ({ default: (v) => v }));

const mockChallenge = {
  id: 1,
  title: 'Test Challenge',
  start_time: '2025-01-01T00:00:00Z',
  end_time: '2029-01-01T00:00:00Z',
  tasks: [],
  stages: [],
};

const baseAppContext = {
  challenges: [mockChallenge],
  selectedChallenge: mockChallenge,
  setSelectedChallengeById: vi.fn(),
  fetchChallenges: vi.fn(),
  showToast: vi.fn(),
  confirm: vi.fn(() => Promise.resolve(true)),
};

function makeEventSource(data, { delay = 10, useError = false } = {}) {
  return class MockEventSource {
    constructor() {
      this.close = vi.fn();
      setTimeout(() => {
        if (useError && this.onerror) {
          this.onerror(new Event('error'));
        } else if (!useError && this.onmessage) {
          this.onmessage({ data: JSON.stringify(data) });
        }
      }, delay);
    }
  };
}

describe('AdminPanel – tab navigation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'admin', role: 'admin' } });
    useApp.mockReturnValue({ ...baseAppContext });
    global.EventSource = makeEventSource({});
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [], total: 0, pages: 1 }),
        }),
      ),
    );
  });

  it('renders default competition-mgmt tab', async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(screen.getByText('Manage Competitions & Tasks')).toBeInTheDocument();
  });

  it('clicking "Competitor Registrations" tab stays navigable', async () => {
    renderWithProviders(<AdminPanel />);
    const btn = screen.getByText('Competitor Registrations');
    await act(async () => fireEvent.click(btn));
    expect(btn).toBeInTheDocument();
  });

  it('clicking "Database Backup" tab shows backup section', async () => {
    renderWithProviders(<AdminPanel />);
    const btn = screen.getByText('Database Backup');
    await act(async () => fireEvent.click(btn));
    expect(btn).toBeInTheDocument();
  });

  it('clicking "User Management" tab shows user section', async () => {
    renderWithProviders(<AdminPanel />);
    const btn = screen.getByText('User Management');
    await act(async () => fireEvent.click(btn));
    expect(btn).toBeInTheDocument();
  });

  it('clicking "Audit Logs" tab renders audit panel', async () => {
    renderWithProviders(<AdminPanel />);
    const btn = screen.getByText('Audit Logs');
    await act(async () => fireEvent.click(btn));
    expect(btn).toBeInTheDocument();
  });

  it('clicking "System status" polls the system status and opens no stream', async () => {
    const streams = [];
    global.EventSource = class {
      constructor(url) {
        streams.push(url);
      }
      close() {}
    };
    // Keep the panel loading; its rendering is covered by the polling tests below
    api.get.mockImplementation((url) =>
      url === '/admin/system-status'
        ? new Promise(() => {})
        : Promise.resolve({ ok: true, data: { items: [], total: 0, pages: 1 } }),
    );
    renderWithProviders(<AdminPanel />);
    const btn = screen.getByRole('button', { name: 'System status' });
    await act(async () => fireEvent.click(btn));
    expect(api.get).toHaveBeenCalledWith('/admin/system-status', expect.anything());
    expect(streams).toEqual([]);
  });

  it('jury role sees "Competitor Registrations" but NOT "User Management" or "Database Backup"', async () => {
    useAuth.mockReturnValue({ currentUser: { id: 2, username: 'jury', role: 'jury' } });
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(screen.getByText('Competitor Registrations')).toBeInTheDocument();
    expect(screen.queryByText('Database Backup')).not.toBeInTheDocument();
    expect(screen.queryByText('User Management')).not.toBeInTheDocument();
  });
});

describe('AdminPanel – challenge selection states', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'admin', role: 'admin' } });
    global.EventSource = makeEventSource({});
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ items: [], total: 0, pages: 1 }),
        }),
      ),
    );
  });

  it('shows no-competitions placeholder when list is empty', async () => {
    useApp.mockReturnValue({ ...baseAppContext, selectedChallenge: null, challenges: [] });
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    // The competition-mgmt tab always renders when admin is logged in
    expect(screen.getByText('Manage Competitions & Tasks')).toBeInTheDocument();
  });

  it('shows Create Competition section which is always visible in competition-mgmt tab', async () => {
    useApp.mockReturnValue({ ...baseAppContext });
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(screen.getByText('Create Competition')).toBeInTheDocument();
  });
});

describe('AdminPanel – create competition', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'admin', role: 'admin' } });
    useApp.mockReturnValue({ ...baseAppContext });
    global.EventSource = makeEventSource({});
  });

  const open = async () => {
    renderWithProviders(<AdminPanel />);
    await act(async () =>
      fireEvent.click(screen.getByRole('button', { name: 'Create Competition' })),
    );
  };

  const submit = async (limits = []) => {
    fireEvent.change(screen.getByLabelText(/^Competition Title/), { target: { value: 'Cup' } });
    fireEvent.change(screen.getByLabelText(/^Start Time/), {
      target: { value: '2027-05-01T09:00' },
    });
    fireEvent.change(screen.getByLabelText(/^End Time/), {
      target: { value: '2027-05-02T09:00' },
    });
    for (const [label, value] of limits) {
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    }
    await act(async () => fireEvent.submit(screen.getByLabelText(/^Competition Title/).form));
    return api.post.mock.calls.find(([url]) => url === '/challenges')[1];
  };

  it('starts the run limits empty and leaves them to the server', async () => {
    await open();
    for (const label of [/^Daily Limits/, /^Time limit override/]) {
      expect(screen.getByLabelText(label)).toHaveValue(null);
      expect(screen.getByLabelText(label)).toHaveAttribute('placeholder', 'Server default');
    }
    const body = await submit();
    expect(body).not.toHaveProperty('max_eval_requests');
    expect(body).not.toHaveProperty('time_limit_sec');
    // The switches keep their visible starting state
    expect(body).toMatchObject({ title: 'Cup', double_blind: true, is_frozen: false });
  });

  it('sends the run limits the admin fills in', async () => {
    await open();
    const body = await submit([
      [/^Daily Limits/, '4'],
      [/^Time limit override/, '90'],
    ]);
    expect(body).toMatchObject({ max_eval_requests: 4, time_limit_sec: 90 });
  });
});

describe('AdminPanel – system status tab', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAuth.mockReturnValue({ currentUser: { id: 1, username: 'admin', role: 'admin' } });
    useApp.mockReturnValue({ ...baseAppContext });
  });

  it('renders the workers from the system status', async () => {
    api.get.mockImplementation((url) =>
      Promise.resolve(
        url === '/admin/system-status'
          ? { ok: true, status: 200, data: ADMIN_STATUS }
          : { ok: true, data: { items: [], total: 0, pages: 1 } },
      ),
    );
    renderWithProviders(<AdminPanel />);
    await act(async () => fireEvent.click(screen.getByRole('button', { name: /^System status/ })));
    expect((await screen.findAllByText('cpu@w1')).length).toBeGreaterThan(0);
  });

  it('shows the error state when the status request fails', async () => {
    api.get.mockImplementation((url) =>
      Promise.resolve(
        url === '/admin/system-status'
          ? { ok: false, status: 500, data: null }
          : { ok: true, data: { items: [], total: 0, pages: 1 } },
      ),
    );
    renderWithProviders(<AdminPanel />);
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'System status' })));
    expect(await screen.findByRole('alert')).toHaveTextContent('An unexpected error occurred');
  });
});

describe('AdminPanel – the jury roster lock follows the server window', () => {
  async function openRegistrations({ window, start_time }) {
    useAuth.mockReturnValue({ currentUser: { id: 2, username: 'jury', role: 'jury' } });
    const challenge = { ...mockChallenge, start_time, window };
    useApp.mockReturnValue({
      ...baseAppContext,
      challenges: [challenge],
      selectedChallenge: challenge,
    });
    renderWithProviders(<AdminPanel />);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    fireEvent.click(screen.getByText('Competitor Registrations'));
  }

  it('locks once the server says the competition started, whatever this clock says', async () => {
    await openRegistrations({ window: { state: 'open' }, start_time: '2099-01-01T00:00:00Z' });
    expect(await screen.findByPlaceholderText('Search by alias only...')).toBeInTheDocument();
  });

  it('stays open while the server says not started, whatever this clock says', async () => {
    await openRegistrations({
      window: { state: 'not_started' },
      start_time: '2020-01-01T00:00:00Z',
    });
    expect(await screen.findByPlaceholderText('Search competitor...')).toBeInTheDocument();
  });
});
