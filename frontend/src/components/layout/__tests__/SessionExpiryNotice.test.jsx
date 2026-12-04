import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import SessionExpiryNotice from '../SessionExpiryNotice';

const auth = vi.hoisted(() => ({ sessionExpiresAt: null, expireSession: vi.fn() }));
const NOW = Date.parse('2026-06-13T12:00:00Z');

vi.mock('../../../AuthContext', () => ({ useAuth: () => auth }));
vi.mock('../../../hooks/useServerClock', () => ({
  useServerClock: () => ({ serverNow: () => NOW }),
}));

const inMinutes = (m) => new Date(NOW + m * 60_000).toISOString();

describe('SessionExpiryNotice', () => {
  beforeEach(() => {
    auth.expireSession = vi.fn();
  });

  it('stays hidden while the session is far from its end', () => {
    auth.sessionExpiresAt = inMinutes(60);
    render(<SessionExpiryNotice timeZone="UTC" />);
    expect(screen.queryByTestId('session-expiry')).toBeNull();
  });

  it('warns with the end time ten minutes before', () => {
    auth.sessionExpiresAt = inMinutes(8);
    render(<SessionExpiryNotice timeZone="UTC" />);
    const alert = screen.getByRole('alert');
    expect(alert).toHaveTextContent('Your session ends at 12:08');
  });

  it('ends the session when it has run out', () => {
    auth.sessionExpiresAt = inMinutes(-1);
    render(<SessionExpiryNotice timeZone="UTC" />);
    expect(auth.expireSession).toHaveBeenCalled();
  });
});
