import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, within } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import EnvironmentFields from '../EnvironmentFields';
import { environmentChoice } from '../../../utils/workspaceSetting';

const mockStatus = vi.fn();
vi.mock('../../../hooks/useSystemStatusQuery', () => ({
  useSystemStatusQuery: (options) => mockStatus(options),
}));

const CATALOG = {
  available: true,
  python_versions: [
    { version: '3.12', python: '3.12.16', name: 'Python 3.12', default: true },
    { version: '3.11', python: '3.11.13', name: 'Python 3.11', default: false },
  ],
  profiles: [
    { id: 'cpu-compact', name: 'CPU Compact', cpu_cores: 2, memory_gib: 8 },
    { id: 'cpu-standard', name: 'CPU Standard', cpu_cores: 2, memory_gib: 12 },
  ],
  gpu_types: ['nvidia-l4'],
};
const loaded = { data: CATALOG, isError: false };

function renderFields(props = {}) {
  const onChange = vi.fn();
  renderWithProviders(
    <EnvironmentFields
      value={environmentChoice(null)}
      onChange={onChange}
      catalog={loaded}
      {...props}
    />,
  );
  return onChange;
}

describe('EnvironmentFields', () => {
  beforeEach(() => {
    mockStatus.mockReset();
    mockStatus.mockReturnValue({ data: { gpu_worker_online: true } });
  });

  it('shows the catalog defaults for empty choices without changing the value', () => {
    const onChange = renderFields();
    expect(screen.getByRole('combobox', { name: /Python version/ })).toHaveTextContent(
      'Python 3.12.16',
    );
    expect(screen.getByRole('combobox', { name: /Machine/ })).toHaveTextContent(
      'CPU Compact (2 vCPU, 8 GiB memory)',
    );
    expect(screen.getByRole('combobox', { name: /GPU/ })).toHaveTextContent('No GPU');
    expect(onChange).not.toHaveBeenCalled();
  });

  it('reports each edited field by its key', () => {
    const onChange = renderFields();
    fireEvent.click(screen.getByRole('combobox', { name: /Python version/ }));
    fireEvent.click(screen.getByRole('option', { name: 'Python 3.11.13' }));
    expect(onChange).toHaveBeenLastCalledWith('python_version', '3.11');
    fireEvent.click(screen.getByRole('combobox', { name: /GPU/ }));
    fireEvent.click(screen.getByRole('option', { name: 'nvidia-l4' }));
    expect(onChange).toHaveBeenLastCalledWith('gpu_type', 'nvidia-l4');
    fireEvent.change(screen.getByLabelText(/Requirements/), {
      target: { value: 'pandas==2.3.3' },
    });
    expect(onChange).toHaveBeenLastCalledWith('requirements', 'pandas==2.3.3');
  });

  it('writes the requirements in a monospace box without spell checking', () => {
    renderFields({ value: { ...environmentChoice(null), requirements: 'pandas==2.3.3' } });
    const box = screen.getByLabelText(/Requirements/);
    expect(box.tagName).toBe('TEXTAREA');
    expect(box).toHaveValue('pandas==2.3.3');
    expect(box).toHaveClass('font-mono');
    expect(box).toHaveAttribute('spellcheck', 'false');
  });

  it('keeps stored values the catalog no longer offers, marked as retired', () => {
    renderFields({
      value: {
        python_version: '3.10',
        requirements: '',
        profile_id: 'cpu-old',
        gpu_type: 'nvidia-t4',
      },
    });
    expect(screen.getByRole('combobox', { name: /Python version/ })).toHaveTextContent(
      '3.10 (no longer offered)',
    );
    expect(screen.getByRole('combobox', { name: /Machine/ })).toHaveTextContent(
      'cpu-old (no longer offered)',
    );
    expect(screen.getByRole('combobox', { name: /GPU/ })).toHaveTextContent(
      'nvidia-t4 (no longer offered)',
    );
  });

  it('offers no GPU choice where the platform has none, unless one is stored', () => {
    const noGpu = { data: { ...CATALOG, gpu_types: [] }, isError: false };
    const { unmount } = renderWithProviders(
      <EnvironmentFields value={environmentChoice(null)} onChange={vi.fn()} catalog={noGpu} />,
    );
    expect(screen.queryByRole('combobox', { name: /GPU/ })).not.toBeInTheDocument();
    unmount();
    renderWithProviders(
      <EnvironmentFields
        value={{ ...environmentChoice(null), gpu_type: 'nvidia-l4' }}
        onChange={vi.fn()}
        catalog={noGpu}
      />,
    );
    expect(screen.getByRole('combobox', { name: /GPU/ })).toBeInTheDocument();
  });

  it('warns about a GPU choice while no GPU worker is online', () => {
    mockStatus.mockReturnValue({ data: { gpu_worker_online: false } });
    const { unmount } = renderWithProviders(
      <EnvironmentFields value={environmentChoice(null)} onChange={vi.fn()} catalog={loaded} />,
    );
    expect(screen.queryByTestId('gpu-worker-hint')).not.toBeInTheDocument();
    unmount();
    renderWithProviders(
      <EnvironmentFields
        value={{ ...environmentChoice(null), gpu_type: 'nvidia-l4' }}
        onChange={vi.fn()}
        catalog={loaded}
      />,
    );
    expect(screen.getByTestId('gpu-worker-hint')).toHaveTextContent('No GPU worker online');
    expect(mockStatus).toHaveBeenCalledWith({ role: 'admin' });
  });

  it('explains a failed catalog load and retries it', () => {
    const refetch = vi.fn();
    renderFields({ catalog: { isError: true, refetch } });
    expect(
      screen.getByText('Could not load the Python versions and machines from nanoColab.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: /Python version/ })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it('shows the server errors under their fields and disables every field', () => {
    renderFields({
      disabled: true,
      errors: {
        python_version: 'Python version must be one of: 3.12, 3.11.',
        requirements: 'pandaz is not on PyPI.',
      },
    });
    expect(screen.getByText('Python version must be one of: 3.12, 3.11.')).toBeInTheDocument();
    expect(screen.getByText('pandaz is not on PyPI.')).toBeInTheDocument();
    const fields = screen.getByTestId('environment-fields');
    for (const box of within(fields).getAllByRole('combobox')) expect(box).toBeDisabled();
    expect(screen.getByLabelText(/Requirements/)).toBeDisabled();
  });
});
