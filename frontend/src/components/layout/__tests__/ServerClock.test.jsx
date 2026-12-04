import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import ServerClock from '../ServerClock';

vi.mock('../../../hooks/useServerClock', () => ({
  useServerNow: () => Date.parse('2026-06-13T09:05:07Z'),
}));

describe('ServerClock', () => {
  it('shows the server time in the competition timezone', () => {
    render(<ServerClock timeZone="Europe/Sofia" />);
    expect(screen.getByText('12:05')).toBeInTheDocument();
    expect(screen.getByText('12:05:07')).toBeInTheDocument();
    expect(screen.getByText('Server time')).toHaveClass('sr-only');
  });

  it('names the timezone in its title', () => {
    render(<ServerClock timeZone="America/New_York" />);
    expect(screen.getByTestId('server-clock').getAttribute('title')).toContain('America/New York');
  });
});
