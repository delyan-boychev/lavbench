import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, fireEvent, act } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import SystemStatus from '../SystemStatus';
import api from '../../../services/ApiService';
import { ADMIN_STATUS, JURY_STATUS } from '../status/__tests__/fixtures';

vi.mock('../../../services/ApiService', () => ({
  default: { get: vi.fn() },
}));

function respond(data) {
  api.get.mockResolvedValue({ ok: true, status: 200, data });
}

describe('SystemStatus', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // The snapshot arrives 12 s after the server computed it
    vi.spyOn(Date, 'now').mockReturnValue(Date.parse(ADMIN_STATUS.updated_at) + 12_000);
    respond(ADMIN_STATUS);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('shows a loading indicator until the first response', () => {
    api.get.mockReturnValue(new Promise(() => {}));
    renderWithProviders(<SystemStatus role="admin" />);
    expect(screen.getByText('Loading...')).toBeInTheDocument();
  });

  it('gives the admin the full page from the admin route', async () => {
    renderWithProviders(<SystemStatus role="admin" />);
    await screen.findByRole('heading', { name: /System status/ });
    expect(api.get).toHaveBeenCalledWith(
      '/admin/system-status',
      expect.objectContaining({ signal: expect.anything() }),
    );
    expect(await screen.findByRole('heading', { name: 'Checks' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Workers' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Queues' })).toBeInTheDocument();
    expect(screen.getByText('37 queued', { exact: false })).toBeInTheDocument();
    expect(screen.getByText('0 consumers, N/A queued')).toBeInTheDocument();
    expect(screen.getByText('Updated 12 seconds ago')).toBeInTheDocument();
  });

  it('says one consumer in the singular', async () => {
    respond({ ...ADMIN_STATUS, queues: [{ name: 'cpu_queue', consumers: 1, queued: 0 }] });
    renderWithProviders(<SystemStatus role="admin" />);
    expect(await screen.findByText('1 consumer, 0 queued')).toBeInTheDocument();
  });

  it('shows the counts with the busy slots', async () => {
    renderWithProviders(<SystemStatus role="admin" />);
    expect(await screen.findByText('8 of 8 slots')).toBeInTheDocument();
    expect(screen.getByText('14 min')).toBeInTheDocument();
    expect(screen.getByText('Platform failures (15 min)').nextElementSibling).toHaveTextContent(
      '1',
    );
    // Submissions whose files are still being collected, and how long the oldest has waited
    expect(screen.getByText('Collecting files').nextElementSibling).toHaveTextContent('4');
    expect(screen.getByText('Oldest collecting').nextElementSibling).toHaveTextContent('1 min');
  });

  it('gives the jury symptoms only, from the jury route', async () => {
    respond(JURY_STATUS);
    renderWithProviders(<SystemStatus role="jury" />);
    await screen.findByRole('heading', { name: 'Alerts Errors: 1, warnings: 0' });
    expect(api.get).toHaveBeenCalledWith('/jury/system-status', expect.anything());
    expect(screen.queryByRole('heading', { name: 'Checks' })).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Workers' })).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Queues' })).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Workspaces' })).toBeInTheDocument();
  });

  it('passes an alert link up', async () => {
    const onOpenLink = vi.fn();
    renderWithProviders(<SystemStatus role="admin" onOpenLink={onOpenLink} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Open the competition' }));
    expect(onOpenLink).toHaveBeenCalledWith(ADMIN_STATUS.alerts[0].link);
  });

  it('shows the translated API error with a retry button', async () => {
    api.get.mockResolvedValue({
      ok: false,
      status: 403,
      data: { code: 'ERR_ACCESS_DENIED', error: 'Access denied' },
    });
    renderWithProviders(<SystemStatus role="admin" />);
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Access denied. You do not have the required permissions.',
    );
    respond(ADMIN_STATUS);
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Retry' })));
    expect(await screen.findByRole('heading', { name: 'Checks' })).toBeInTheDocument();
  });

  it('keeps the last data and flags a failed refresh', async () => {
    renderWithProviders(<SystemStatus role="admin" />);
    await screen.findByRole('heading', { name: 'Checks' });
    api.get.mockResolvedValue({ ok: false, status: 503, data: null });
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Refresh now' })));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      /Could not refresh\. Showing the status from .*\(/,
    );
    expect(screen.getByRole('heading', { name: 'Checks' })).toBeInTheDocument();
  });

  it('warns when the server sent an old snapshot', async () => {
    Date.now.mockReturnValue(Date.parse(ADMIN_STATUS.updated_at) + 5 * 60_000);
    renderWithProviders(<SystemStatus role="admin" />);
    expect(await screen.findByText(/may be out of date/)).toBeInTheDocument();
  });
});
