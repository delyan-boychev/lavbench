import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, fireEvent } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import { useAuth } from '../../../AuthContext';
import { useApp } from '../../../context/AppContext';
import { useGuide } from '../../../context/GuideContext';
import Navbar from '../Navbar';

// Mock AuthContext
vi.mock('../../../AuthContext', () => ({
  useAuth: vi.fn(),
}));

// Mock AppContext
vi.mock('../../../context/AppContext', () => ({
  useApp: vi.fn(),
}));

// Mock react-router for useLocation
vi.mock('react-router', () => ({
  useLocation: () => ({ pathname: '/' }),
}));

// Mock Logo
vi.mock('../../ui/Logo', () => ({
  default: () => <div data-testid="logo" />,
}));

// Fixed server clock, so the header makes no request
vi.mock('../../../hooks/useServerClock', () => ({
  useServerClock: () => ({
    offsetMs: 0,
    serverNow: () => Date.parse('2026-06-13T11:00:00Z'),
    synced: true,
  }),
  useServerNow: () => Date.parse('2026-06-13T11:00:00Z'),
}));

// Mock Badge
vi.mock('../../ui/Badge', () => ({
  default: ({ status }) => <span data-testid="badge">{status}</span>,
}));

describe('Navbar Component', () => {
  const mockLogout = vi.fn();
  const mockToggleTheme = vi.fn();
  const mockShowToast = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    useApp.mockReturnValue({
      theme: 'dark',
      toggleTheme: mockToggleTheme,
      showToast: mockShowToast,
    });
  });

  it('shows a competitor their name, without alias or role badge', () => {
    useAuth.mockReturnValue({
      currentUser: {
        username: 'testuser',
        role: 'competitor',
        alias_id: 'Alias-123',
        name: 'John',
        surname: 'Doe',
      },
      logout: mockLogout,
    });

    renderWithProviders(<Navbar />);

    expect(screen.getByTestId('logo')).toBeInTheDocument();
    expect(screen.getAllByText('John Doe').length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole('button', { name: 'Open menu' }));
    expect(screen.queryByText(/Alias-123/)).toBeNull();
    expect(screen.queryAllByTestId('badge').some((b) => b.textContent === 'competitor')).toBe(
      false,
    );
  });

  it('keeps the role badge for staff', () => {
    useAuth.mockReturnValue({
      currentUser: {
        username: 'judge',
        role: 'jury',
        alias_id: 'Alias-9',
        name: 'Ann',
        surname: 'Lee',
      },
      logout: mockLogout,
    });
    renderWithProviders(<Navbar />);
    expect(screen.getAllByTestId('badge').some((b) => b.textContent === 'jury')).toBe(true);
    expect(screen.queryByText(/Alias-9/)).toBeNull();
  });

  it.each(['competitor', 'jury', 'admin'])(
    'shows no cluster status pill and opens no live stream for the %s role',
    (role) => {
      useAuth.mockReturnValue({
        currentUser: { username: 'testuser', role, alias_id: 'Alias-123' },
        logout: mockLogout,
      });
      const streams = [];
      global.EventSource = class {
        constructor(url) {
          streams.push(url);
        }
        close() {}
      };

      renderWithProviders(<Navbar />);

      expect(streams).toEqual([]);
      expect(screen.queryByText('Cluster')).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Open menu' }));
      expect(screen.queryByText('Cluster')).not.toBeInTheDocument();
    },
  );

  it('triggers theme toggle on clicking the theme button', () => {
    useAuth.mockReturnValue({
      currentUser: { username: 'testuser', role: 'competitor', alias_id: 'Alias-123' },
      logout: mockLogout,
    });

    renderWithProviders(<Navbar />);

    const themeBtn = screen.getByTitle('Switch to light mode');
    fireEvent.click(themeBtn);

    expect(mockToggleTheme).toHaveBeenCalledTimes(1);
  });

  it('calls logout and shows success toast when clicking Sign out', () => {
    useAuth.mockReturnValue({
      currentUser: { username: 'testuser', role: 'competitor', alias_id: 'Alias-123' },
      logout: mockLogout,
    });

    renderWithProviders(<Navbar />);

    const signoutBtn = screen.getByTitle('Sign out');
    fireEvent.click(signoutBtn);

    expect(mockLogout).toHaveBeenCalledTimes(1);
    expect(mockShowToast).toHaveBeenCalledWith('Signed out successfully.');
  });

  it('renders and fetches docs based on role permissions', async () => {
    useAuth.mockReturnValue({
      currentUser: { username: 'testuser', role: 'competitor', alias_id: 'Alias-123' },
      logout: mockLogout,
    });

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url) => {
        if (url.includes('/api/docs/competitor')) {
          return Promise.resolve({
            ok: true,
            json: () =>
              Promise.resolve({
                title: 'Competitor Guide',
                content: 'Competitor Guide Content',
              }),
          });
        }
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({}),
        });
      }),
    );

    renderWithProviders(<Navbar />);

    const docsBtn = screen.getByText('Docs');
    fireEvent.click(docsBtn);

    expect(screen.getByText('Documentation & Guides')).toBeInTheDocument();

    expect(await screen.findByText('Competitor Guide Content')).toBeInTheDocument();
  });

  it('explains a failed guide load in an error notice, in the API error text', async () => {
    useAuth.mockReturnValue({
      currentUser: { username: 'testuser', role: 'competitor', alias_id: 'Alias-123' },
      logout: mockLogout,
    });
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        status: 503,
        json: () => Promise.resolve({ error: 'Busy', code: 'ERR_SERVICE_BUSY' }),
      }),
    );

    renderWithProviders(<Navbar />);
    fireEvent.click(screen.getByText('Docs'));

    const notice = await screen.findByRole('alert');
    expect(notice).toHaveTextContent('The server is busy. Please try again in a few seconds.');
    expect(notice).toHaveClass('text-rose-400');
  });

  it("falls back to the first guide the role may read instead of another role's tab", async () => {
    useAuth.mockReturnValue({
      currentUser: { username: 'testuser', role: 'competitor', alias_id: 'Alias-123' },
      logout: mockLogout,
    });
    const fetchMock = vi.fn().mockImplementation((url) =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve(
            url.includes('/api/docs/competitor') ? { content: 'Competitor Guide Content' } : {},
          ),
      }),
    );
    vi.stubGlobal('fetch', fetchMock);
    function AdminLink() {
      const { openGuide } = useGuide();
      return <button onClick={() => openGuide('admin', '10')}>admin guide</button>;
    }
    renderWithProviders(
      <>
        <AdminLink />
        <Navbar />
      </>,
    );
    fireEvent.click(screen.getByText('admin guide'));
    expect(await screen.findByText('Competitor Guide Content')).toBeInTheDocument();
    const urls = fetchMock.mock.calls.map(([url]) => String(url));
    expect(urls.some((url) => url.includes('/api/docs/admin'))).toBe(false);
  });

  it('scrolls the tab row to the guide it opens at', async () => {
    useAuth.mockReturnValue({
      currentUser: { username: 'admin', role: 'admin', alias_id: 'Alias-1' },
      logout: mockLogout,
    });
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, json: () => Promise.resolve({ content: 'Guide' }) }),
    );
    const scrolled = [];
    const original = window.HTMLElement.prototype.scrollIntoView;
    window.HTMLElement.prototype.scrollIntoView = function scrollIntoView() {
      scrolled.push(this.textContent);
    };
    function AdminLink() {
      const { openGuide } = useGuide();
      return <button onClick={() => openGuide('admin', '10')}>admin guide</button>;
    }
    renderWithProviders(
      <>
        <AdminLink />
        <Navbar />
      </>,
    );
    fireEvent.click(screen.getByText('admin guide'));
    expect(await screen.findByRole('button', { name: 'Admin Guide', pressed: true })).toBeVisible();
    expect(scrolled).toContain('Admin Guide');
    window.HTMLElement.prototype.scrollIntoView = original;
  });

  it('renders blockquote alerts correctly and cleans the tag even with leading newlines', async () => {
    useAuth.mockReturnValue({
      currentUser: { username: 'testuser', role: 'competitor', alias_id: 'Alias-123' },
      logout: mockLogout,
    });

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url) => {
        if (url.includes('/api/docs/competitor')) {
          return Promise.resolve({
            ok: true,
            json: () =>
              Promise.resolve({
                title: 'Competitor Guide',
                content: '> [!NOTE]\n> This is a test note.',
              }),
          });
        }
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({}),
        });
      }),
    );

    renderWithProviders(<Navbar />);

    const docsBtn = screen.getByText('Docs');
    fireEvent.click(docsBtn);

    expect(await screen.findByText('This is a test note.')).toBeInTheDocument();
    expect(screen.queryByText(/\[!NOTE\]/)).toBeNull();
    expect(screen.getByText('Note')).toBeInTheDocument();
  });

  it('shows the server clock and the window countdown of the selected competition', () => {
    useAuth.mockReturnValue({
      currentUser: { username: 'testuser', role: 'competitor', alias_id: 'Alias-123' },
      logout: mockLogout,
    });
    useApp.mockReturnValue({
      theme: 'dark',
      toggleTheme: mockToggleTheme,
      showToast: mockShowToast,
      selectedChallenge: {
        id: 1,
        title: 'Challenge Alpha',
        timezone: 'UTC',
        window: {
          state: 'open',
          opens_at: '2026-06-13T10:00:00Z',
          ends_at: '2026-06-13T12:00:00Z',
          closes_at: '2026-06-13T12:01:00Z',
          results: 'pending',
        },
      },
    });

    renderWithProviders(<Navbar />);

    expect(screen.getByTestId('server-clock')).toHaveTextContent('11:00:00');
    const countdown = screen.getByTestId('countdown');
    expect(countdown).toHaveTextContent('window_open');
    expect(countdown).toHaveTextContent('Ends in1 h 00 min');
  });

  it('shows no countdown without a selected competition', () => {
    useAuth.mockReturnValue({
      currentUser: { username: 'testuser', role: 'competitor', alias_id: 'Alias-123' },
      logout: mockLogout,
    });
    renderWithProviders(<Navbar />);
    expect(screen.queryByTestId('countdown')).toBeNull();
  });
});
