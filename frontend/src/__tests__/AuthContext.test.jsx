import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AuthProvider, useAuth } from '../AuthContext';

// The result of the last login started from the test consumer
let lastLoginResult;

function TestConsumer() {
  const auth = useAuth();
  return (
    <div>
      <span data-testid="loading">{String(auth.authLoading)}</span>
      <span data-testid="has-user">{String(!!auth.currentUser)}</span>
      <span data-testid="check-error">{String(auth.authCheckError)}</span>
      <button data-testid="login-btn" onClick={() => auth.login('testuser', 'password123')}>
        Login
      </button>
      <button data-testid="logout-btn" onClick={() => auth.logout()}>
        Logout
      </button>
      <button data-testid="retry-btn" onClick={() => auth.fetchUser()}>
        Retry
      </button>
      <span data-testid="error">{String(auth.authError || '')}</span>
      <span data-testid="expires">{String(auth.sessionExpiresAt)}</span>
      <button data-testid="expire-btn" onClick={() => auth.expireSession()}>
        Expire
      </button>
      <button
        data-testid="login-result-btn"
        onClick={async () => {
          lastLoginResult = await auth.login('testuser', 'wrong');
        }}
      >
        Login result
      </button>
    </div>
  );
}

const mockGet = vi.fn();
const mockPost = vi.fn();

function renderAuth(queryClient = new QueryClient()) {
  const view = render(
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <TestConsumer />
      </AuthProvider>
    </QueryClientProvider>,
  );
  return { ...view, queryClient };
}

vi.mock('../services/ApiService', () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: (...args) => mockPost(...args),
    refreshCsrfToken: vi.fn().mockResolvedValue(),
  },
}));

describe('AuthContext', () => {
  beforeEach(() => {
    vi.stubGlobal('crypto', {
      subtle: {
        digest: vi.fn().mockResolvedValue(new Uint8Array(32).fill(0xab)),
      },
    });
    vi.stubGlobal(
      'CustomEvent',
      class extends Event {
        constructor(type, init) {
          super(type, init);
          Object.assign(this, init?.detail || {});
        }
      },
    );
    mockGet.mockReset();
    mockPost.mockReset();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('initializes with authLoading true and no user', async () => {
    renderAuth();
    await waitFor(() => {
      expect(screen.getByTestId('loading').textContent).toBe('false');
    });
    expect(screen.getByTestId('has-user').textContent).toBe('false');
  });

  it('loads user when cookie session exists', async () => {
    mockGet.mockResolvedValue({
      ok: true,
      data: { user: { id: 1, username: 'testuser', role: 'competitor' } },
    });
    renderAuth();
    await waitFor(() => {
      expect(screen.getByTestId('has-user').textContent).toBe('true');
    });
    expect(screen.getByTestId('has-user').textContent).toBe('true');
  });

  it('clears user on logout', async () => {
    mockGet.mockResolvedValue({
      ok: true,
      data: { user: { id: 1, username: 'testuser', role: 'competitor' } },
    });
    mockPost.mockResolvedValue({ ok: true, data: {} });
    const queryClient = new QueryClient();
    queryClient.setQueryData(['submissions'], [{ id: 1 }]);
    renderAuth(queryClient);
    await waitFor(() => {
      expect(screen.getByTestId('has-user').textContent).toBe('true');
    });
    act(() => {
      screen.getByTestId('logout-btn').click();
    });
    await waitFor(() => {
      expect(screen.getByTestId('has-user').textContent).toBe('false');
    });
    expect(queryClient.getQueryData(['submissions'])).toBeUndefined();
  });

  it('ends the Hub session of a workspace opened in this browser after logging out', async () => {
    mockGet.mockResolvedValue({
      ok: true,
      data: { user: { id: 1, username: 'testuser', role: 'competitor' } },
    });
    mockPost.mockResolvedValue({ ok: true, data: {} });
    const stored = new Map([['lavbench.hubLogoutUrl', 'https://hub.example/hub/logout']]);
    vi.stubGlobal('localStorage', {
      getItem: (key) => stored.get(key) ?? null,
      setItem: (key, value) => stored.set(key, value),
      removeItem: (key) => stored.delete(key),
    });
    const assign = vi.fn();
    const location = vi.spyOn(window, 'location', 'get');
    location.mockReturnValue(/** @type {any} */ ({ ...window.location, assign }));
    try {
      renderAuth(new QueryClient());
      await waitFor(() => {
        expect(screen.getByTestId('has-user').textContent).toBe('true');
      });
      act(() => {
        screen.getByTestId('logout-btn').click();
      });
      await waitFor(() => {
        expect(assign).toHaveBeenCalledWith('https://hub.example/hub/logout');
      });
      expect(mockPost).toHaveBeenCalledWith('/auth/logout');
      expect(stored.has('lavbench.hubLogoutUrl')).toBe(false);
    } finally {
      location.mockRestore();
    }
  });

  it('clears the local session and query cache on a global 401 event', async () => {
    mockGet.mockResolvedValue({
      ok: true,
      status: 200,
      data: { user: { id: 1, username: 'testuser', role: 'competitor' } },
    });
    const queryClient = new QueryClient();
    queryClient.setQueryData(['leaderboard'], [{ rank: 1 }]);
    renderAuth(queryClient);

    await waitFor(() => expect(screen.getByTestId('has-user').textContent).toBe('true'));
    act(() => window.dispatchEvent(new CustomEvent('auth:unauthorized')));

    expect(screen.getByTestId('has-user').textContent).toBe('false');
    expect(queryClient.getQueryData(['leaderboard'])).toBeUndefined();
    expect(mockPost).not.toHaveBeenCalledWith('/auth/logout');
  });

  it.each([
    ['503 response', () => Promise.resolve({ ok: false, status: 503, data: {} })],
    ['network failure', () => Promise.reject(new Error('network unavailable'))],
  ])('preserves a known user after a transient %s', async (_label, transientResult) => {
    mockGet
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        data: { user: { id: 1, username: 'testuser', role: 'competitor' } },
      })
      .mockImplementationOnce(transientResult);
    renderAuth();

    await waitFor(() => expect(screen.getByTestId('has-user').textContent).toBe('true'));
    act(() => screen.getByTestId('retry-btn').click());

    await waitFor(() => expect(screen.getByTestId('check-error').textContent).toBe('true'));
    expect(screen.getByTestId('has-user').textContent).toBe('true');
  });

  it('logs in successfully with valid credentials', async () => {
    mockPost.mockResolvedValue({
      ok: true,
      data: { user: { id: 1, username: 'testuser', role: 'competitor' } },
    });
    mockGet.mockResolvedValue({ ok: false });
    renderAuth();
    await waitFor(() => expect(screen.getByTestId('loading').textContent).toBe('false'));
    await act(async () => {
      screen.getByTestId('login-btn').click();
    });
    expect(screen.getByTestId('has-user').textContent).toBe('true');
    expect(mockPost).toHaveBeenCalled();
  });

  it('sets error on failed login', async () => {
    mockPost.mockResolvedValue({
      ok: false,
      status: 401,
      data: { error: 'Invalid credentials', code: 'ERR_INVALID_CREDENTIALS' },
    });

    renderAuth();

    await act(async () => {
      screen.getByTestId('login-btn').click();
    });

    waitFor(() => {
      expect(screen.getByTestId('error').textContent).toBeTruthy();
    });
  });

  describe('session end', () => {
    const user = { id: 1, username: 'testuser', role: 'competitor' };

    it('keeps the session end the server sends with /me', async () => {
      mockGet.mockResolvedValue({
        ok: true,
        status: 200,
        data: { user, session_expires_at: '2026-06-14T10:00:00Z' },
      });
      renderAuth();
      await waitFor(() =>
        expect(screen.getByTestId('expires').textContent).toBe('2026-06-14T10:00:00Z'),
      );
    });

    it('keeps the session end the server sends with the login', async () => {
      mockGet.mockResolvedValue({ ok: false, status: 401 });
      mockPost.mockResolvedValue({
        ok: true,
        data: { user, session_expires_at: '2026-06-14T12:00:00Z' },
      });
      renderAuth();
      await waitFor(() => expect(screen.getByTestId('loading').textContent).toBe('false'));
      await act(async () => {
        screen.getByTestId('login-btn').click();
      });
      expect(screen.getByTestId('expires').textContent).toBe('2026-06-14T12:00:00Z');
    });

    it('ends the session with a reason for the login page', async () => {
      mockGet.mockResolvedValue({
        ok: true,
        status: 200,
        data: { user, session_expires_at: '2026-06-14T10:00:00Z' },
      });
      renderAuth();
      await waitFor(() => expect(screen.getByTestId('has-user').textContent).toBe('true'));
      act(() => screen.getByTestId('expire-btn').click());
      expect(screen.getByTestId('has-user').textContent).toBe('false');
      expect(screen.getByTestId('expires').textContent).toBe('null');
      expect(screen.getByTestId('error').textContent).toBe('auth.session_ended');
    });

    it('passes the lockout length of a refused login to the page', async () => {
      mockGet.mockResolvedValue({ ok: false, status: 401 });
      mockPost.mockResolvedValue({
        ok: false,
        status: 429,
        data: { error: 'Locked', code: 'ERR_RATE_LIMIT_EXCEEDED', retry_after: 300 },
      });
      renderAuth();
      await waitFor(() => expect(screen.getByTestId('loading').textContent).toBe('false'));
      await act(async () => {
        screen.getByTestId('login-result-btn').click();
      });
      await waitFor(() =>
        expect(lastLoginResult).toEqual(
          expect.objectContaining({ success: false, retryAfter: 300 }),
        ),
      );
    });
  });
});
