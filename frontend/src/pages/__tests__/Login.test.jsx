import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, act, waitFor } from '@testing-library/react';
import { useAuth } from '../../AuthContext';

import { useApp } from '../../context/AppContext';
import Login from '../Login';

const mockNavigate = vi.fn();
const mockLogin = vi.fn();
let mockLocationState = null;

vi.mock('react-router', () => ({
  useNavigate: () => mockNavigate,
  useLocation: () => ({ pathname: '/login', search: '', hash: '', state: mockLocationState }),
}));

vi.mock('../../AuthContext', () => ({
  useAuth: vi.fn(() => ({
    currentUser: null,
    authLoading: false,
    authError: null,
    login: mockLogin,
  })),
}));

vi.mock('../../context/AppContext', () => ({
  useApp: vi.fn(() => ({
    theme: 'dark',
    toggleTheme: vi.fn(),
  })),
}));

describe('Login Page', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockLocationState = null;
  });

  it('returns to the deep link it was redirected from after login', async () => {
    mockLocationState = {
      from: { pathname: '/challenges/abc/submissions', search: '?task=2', hash: '' },
    };
    mockLogin.mockResolvedValue({ success: true });
    render(<Login />);

    fireEvent.change(screen.getByPlaceholderText('comp_ali_lov_3812, jury, or admin_...'), {
      target: { value: 'testuser' },
    });
    fireEvent.change(screen.getByPlaceholderText('••••••••'), { target: { value: 'password123' } });

    await act(async () => {
      fireEvent.click(screen.getByText('Sign In'));
    });

    expect(mockNavigate).toHaveBeenCalledWith('/challenges/abc/submissions?task=2', {
      replace: true,
    });
  });

  it('ignores redirect targets that are not in-app paths', async () => {
    mockLocationState = { from: { pathname: '//evil.example.com/x', search: '' } };
    mockLogin.mockResolvedValue({ success: true });
    render(<Login />);

    fireEvent.change(screen.getByPlaceholderText('comp_ali_lov_3812, jury, or admin_...'), {
      target: { value: 'testuser' },
    });
    fireEvent.change(screen.getByPlaceholderText('••••••••'), { target: { value: 'password123' } });

    await act(async () => {
      fireEvent.click(screen.getByText('Sign In'));
    });

    expect(mockNavigate).toHaveBeenCalledWith('/challenges', { replace: true });
  });

  it('redirects to /challenges when already authenticated', () => {
    useAuth.mockReturnValue({
      currentUser: { id: 1, username: 'testuser' },
      authLoading: false,
      authError: null,
      login: mockLogin,
    });

    render(<Login />);

    expect(mockNavigate).toHaveBeenCalledWith('/challenges', { replace: true });
  });

  it('renders login form for unauthenticated user', () => {
    render(<Login />);

    expect(screen.getByText('Sign In')).toBeInTheDocument();
    expect(screen.getByText('Password')).toBeInTheDocument();
    expect(screen.getByText('Username')).toBeInTheDocument();
  });

  it('submits form on button click', async () => {
    mockLogin.mockResolvedValue({ success: true });
    render(<Login />);

    fireEvent.change(screen.getByPlaceholderText('comp_ali_lov_3812, jury, or admin_...'), {
      target: { value: 'testuser' },
    });
    fireEvent.change(screen.getByPlaceholderText('••••••••'), { target: { value: 'password123' } });

    await act(async () => {
      fireEvent.click(screen.getByText('Sign In'));
    });

    expect(mockLogin).toHaveBeenCalledWith('testuser', 'password123');
  });

  it('displays error from authError', () => {
    useAuth.mockReturnValue({
      currentUser: null,
      authLoading: false,
      authError: 'Authentication failed.',
      login: mockLogin,
    });

    render(<Login />);

    expect(screen.getByText('Authentication failed.')).toBeInTheDocument();
  });

  it('shows loading state during authentication', async () => {
    let resolveLogin;
    mockLogin.mockReturnValue(
      new Promise((resolve) => {
        resolveLogin = resolve;
      }),
    );

    render(<Login />);

    fireEvent.change(screen.getByPlaceholderText('comp_ali_lov_3812, jury, or admin_...'), {
      target: { value: 'testuser' },
    });
    fireEvent.change(screen.getByPlaceholderText('••••••••'), { target: { value: 'password123' } });

    act(() => {
      fireEvent.click(screen.getByText('Sign In'));
    });

    expect(screen.getByText('Signing In...')).toBeInTheDocument();
    expect(screen.getByText('Signing In...')).toBeDisabled();

    await act(async () => {
      resolveLogin({ success: true });
    });

    await waitFor(() => {
      expect(mockNavigate).toHaveBeenCalledWith('/challenges', { replace: true });
    });
  });

  it('renders language switch button', () => {
    render(<Login />);

    expect(screen.getByText('BG')).toBeInTheDocument();
  });

  it('toggles language when language button is clicked', async () => {
    render(<Login />);

    const langBtn = screen.getByTitle('Премини на български');
    await act(async () => {
      fireEvent.click(langBtn);
    });

    expect(screen.getByText('BG')).toBeInTheDocument();
  });

  it('renders theme toggle button', () => {
    render(<Login />);

    expect(screen.getByTitle('Switch to light mode')).toBeInTheDocument();
  });

  it('renders MoonIcon when theme is light', () => {
    useApp.mockReturnValue({
      theme: 'light',
      toggleTheme: vi.fn(),
    });

    render(<Login />);

    expect(screen.getByTitle('Switch to dark mode')).toBeInTheDocument();
  });

  it('calls toggleTheme when theme button is clicked', async () => {
    const mockToggleTheme = vi.fn();
    useApp.mockReturnValue({
      theme: 'dark',
      toggleTheme: mockToggleTheme,
    });

    render(<Login />);

    await act(async () => {
      fireEvent.click(screen.getByTitle('Switch to light mode'));
    });

    expect(mockToggleTheme).toHaveBeenCalled();
  });

  it('displays error from authError object with code', () => {
    useAuth.mockReturnValue({
      currentUser: null,
      authLoading: false,
      authError: { code: 'INVALID_CREDENTIALS', error: 'Invalid email or password' },
      login: mockLogin,
    });

    render(<Login />);

    // A code without a translation falls back to the server's message
    expect(screen.getByText('Invalid email or password')).toBeInTheDocument();
  });

  describe('sign-in help', () => {
    const mockSetAuthError = vi.fn();
    const authState = (overrides = {}) => ({
      currentUser: null,
      authLoading: false,
      authError: null,
      login: mockLogin,
      setAuthError: mockSetAuthError,
      ...overrides,
    });
    const usernameField = () =>
      screen.getByPlaceholderText('comp_ali_lov_3812, jury, or admin_...');
    const passwordField = () => screen.getByPlaceholderText('••••••••');

    beforeEach(() => {
      useAuth.mockReturnValue(authState());
    });

    it('tells password managers which field is which', () => {
      render(<Login />);
      expect(usernameField()).toHaveAttribute('autocomplete', 'username');
      expect(passwordField()).toHaveAttribute('autocomplete', 'current-password');
    });

    it('shows and hides the password', () => {
      render(<Login />);
      expect(passwordField()).toHaveAttribute('type', 'password');
      fireEvent.click(screen.getByRole('button', { name: 'Show password' }));
      expect(passwordField()).toHaveAttribute('type', 'text');
      fireEvent.click(screen.getByRole('button', { name: 'Hide password' }));
      expect(passwordField()).toHaveAttribute('type', 'password');
    });

    it('points out Cyrillic letters, since usernames and passwords are Latin', () => {
      render(<Login />);
      const hint = /You are typing Cyrillic letters/;
      fireEvent.change(passwordField(), { target: { value: 'pass' } });
      expect(screen.queryByText(hint)).toBeNull();
      fireEvent.change(passwordField(), { target: { value: 'парола' } });
      expect(screen.getByText(hint)).toBeInTheDocument();
    });

    it('clears the last error when a field is edited', () => {
      useAuth.mockReturnValue(authState({ authError: 'auth.session_ended' }));
      render(<Login />);
      expect(screen.getByText('Your session ended; log in again.')).toBeInTheDocument();
      fireEvent.change(usernameField(), { target: { value: 'a' } });
      expect(mockSetAuthError).toHaveBeenCalledWith('');
    });

    it('counts down the lockout the server reports and blocks the button meanwhile', async () => {
      vi.useFakeTimers();
      try {
        mockLogin.mockResolvedValue({ success: false, retryAfter: 125 });
        render(<Login />);
        fireEvent.change(usernameField(), { target: { value: 'user' } });
        fireEvent.change(passwordField(), { target: { value: 'wrong' } });
        await act(async () => {
          fireEvent.click(screen.getByText('Sign In'));
        });

        expect(screen.getByRole('alert')).toHaveTextContent('Too many failed login attempts.');
        expect(screen.getByTestId('lockout-countdown')).toHaveTextContent(
          'Wait 2 min 05 s, then try again.',
        );
        expect(screen.getByText('Sign In').closest('button')).toBeDisabled();

        // The countdown re-arms after each render, so time passes a second at a time
        const pass = (seconds) => {
          for (let i = 0; i < seconds; i += 1) {
            act(() => {
              vi.advanceTimersByTime(1_000);
            });
          }
        };
        pass(5);
        expect(screen.getByTestId('lockout-countdown')).toHaveTextContent(
          'Wait 2 min 00 s, then try again.',
        );

        pass(120);
        expect(screen.queryByTestId('lockout-countdown')).toBeNull();
        expect(screen.getByText('Sign In').closest('button')).toBeEnabled();
      } finally {
        vi.useRealTimers();
      }
    });
  });
});
