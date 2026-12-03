import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import HfAssets from '../HfAssets';

const { showToast } = vi.hoisted(() => ({ showToast: vi.fn() }));

vi.mock('../../../context/NotificationsContext', async (importOriginal) => ({
  ...(await importOriginal()),
  useNotifications: () => ({ showToast, confirm: vi.fn() }),
}));

vi.mock('../../../services/EnvironmentService', () => ({
  default: {
    lookupHf: vi.fn(),
    putHfAssets: vi.fn(),
    downloadHf: vi.fn(),
  },
}));

import EnvironmentService from '../../../services/EnvironmentService';

const REVISION = 'a'.repeat(40);
const BERT = {
  kind: 'model',
  repo_id: 'google-bert/bert-base-uncased',
  revision: REVISION,
  size_bytes: 440 * 1024 * 1024,
  files: 12,
};

describe('HfAssets', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('pins a looked-up model and saves it with the build', async () => {
    EnvironmentService.lookupHf.mockResolvedValue({ ok: true, data: BERT });
    EnvironmentService.putHfAssets.mockResolvedValue({ ok: true, data: {} });
    const onChanged = vi.fn();
    render(
      <HfAssets
        challengeId="c1"
        build={{ hf_assets: [], hf_status: null }}
        onChanged={onChanged}
      />,
    );
    fireEvent.change(screen.getByTestId('hf-search'), {
      target: { value: 'google-bert/bert-base-uncased' },
    });
    const result = await screen.findByTestId('hf-search-result', {}, { timeout: 2000 });
    expect(result).toHaveTextContent('version aaaaaaa');
    fireEvent.click(screen.getByRole('button', { name: /Add/ }));
    await waitFor(() =>
      expect(EnvironmentService.putHfAssets).toHaveBeenCalledWith('c1', null, [BERT]),
    );
    expect(onChanged).toHaveBeenCalled();
  });

  it('shows each asset with its download state and offers to fetch the rest now', async () => {
    EnvironmentService.downloadHf.mockResolvedValue({ ok: true, data: [] });
    render(
      <HfAssets
        challengeId="c1"
        stageId="s1"
        build={{
          hf_assets: [BERT],
          hf_status: [{ ...BERT, state: 'NOT_DOWNLOADED', files_done: 0, bytes_done: 0 }],
        }}
        onChanged={vi.fn()}
      />,
    );
    expect(screen.getByText('google-bert/bert-base-uncased')).toBeInTheDocument();
    expect(screen.getByText(/downloads on first use/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Download now/ }));
    await waitFor(() => expect(EnvironmentService.downloadHf).toHaveBeenCalledWith('c1', 's1'));
  });

  it('shows a refused save as a toast', async () => {
    EnvironmentService.putHfAssets.mockResolvedValue({
      ok: false,
      data: { code: 'ERR_ENVIRONMENT_LOCKED', error: 'locked' },
    });
    render(<HfAssets challengeId="c1" build={{ hf_assets: [BERT] }} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Remove google-bert/bert-base-uncased' }));
    await waitFor(() => expect(showToast).toHaveBeenCalled());
    expect(showToast.mock.calls[0][1]).toBe('rose');
  });

  it('lets nobody change a locked build', () => {
    render(<HfAssets challengeId="c1" build={{ hf_assets: [BERT] }} locked onChanged={vi.fn()} />);
    expect(screen.queryByTestId('hf-search')).toBeNull();
    expect(screen.queryByRole('button', { name: /Remove/ })).toBeNull();
  });
});
