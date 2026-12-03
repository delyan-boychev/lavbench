import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import EnvironmentEditor from '../EnvironmentEditor';

const { showToast } = vi.hoisted(() => ({ showToast: vi.fn() }));

vi.mock('../../../context/NotificationsContext', async (importOriginal) => ({
  ...(await importOriginal()),
  useNotifications: () => ({ showToast, confirm: vi.fn() }),
}));

vi.mock('../../../services/EnvironmentService', () => ({
  default: {
    putCompetitionBuild: vi.fn(),
    putStageBuild: vi.fn(),
    lookupPackage: vi.fn(),
  },
}));

import EnvironmentService from '../../../services/EnvironmentService';

const BASES = [
  {
    image_id: 'python-ml',
    name: 'Python ML (CPU)',
    description: 'pandas and scikit-learn',
    digest: `r@sha256:${'a'.repeat(64)}`,
    packages: [
      { name: 'pandas', version: '2.2.3' },
      { name: 'scikit-learn', version: '1.6.1' },
    ],
    default: true,
    accelerator: 'cpu',
  },
  {
    image_id: 'python-gpu',
    name: 'Python GPU',
    description: 'CUDA 12',
    digest: `r@sha256:${'c'.repeat(64)}`,
    packages: [],
    default: false,
    accelerator: 'gpu',
  },
];

const XGBOOST = {
  name: 'xgboost',
  summary: 'XGBoost Python Package',
  latest: '2.1.3',
  versions: ['1.7.6', '2.0.0', '2.1.3'],
  requires_python: '>=3.8',
};

/**
 * @param {Record<string, unknown>} [props]
 */
function renderEditor(props = {}) {
  const onSaved = vi.fn();
  render(
    <EnvironmentEditor
      challengeId="c1"
      environment={null}
      bases={BASES}
      suggestions={[]}
      locked={false}
      onSaved={onSaved}
      {...props}
    />,
  );
  return onSaved;
}

const search = () => screen.getByTestId('environment-search');
const prepare = () =>
  screen.getByRole('button', { name: /Prepare environment|Use this starting point/ });

beforeEach(() => {
  vi.clearAllMocks();
  showToast.mockReset();
  EnvironmentService.lookupPackage.mockImplementation(async (name) =>
    name === 'xgboost'
      ? { ok: true, data: XGBOOST }
      : { ok: false, status: 404, data: { code: 'ERR_PACKAGE_NOT_FOUND' } },
  );
  EnvironmentService.putCompetitionBuild.mockResolvedValue({
    ok: true,
    data: { build_state: 'QUEUED' },
  });
});

describe('EnvironmentEditor', () => {
  it('marks the default base and labels CPU and GPU', () => {
    renderEditor();
    expect(screen.getByTestId('environment-base-python-ml')).toHaveAttribute(
      'aria-checked',
      'true',
    );
    expect(screen.getByTestId('environment-base-python-gpu')).toHaveTextContent('GPU');
  });

  it('lists what the chosen starting point includes', () => {
    renderEditor();
    const list = screen.getByTestId('installed-libraries');
    expect(list).toHaveTextContent('Included in Python ML (CPU) (2)');
    expect(list).toHaveTextContent('pandas2.2.3');
    expect(list).toHaveTextContent('scikit-learn1.6.1');
    fireEvent.click(screen.getByTestId('environment-base-python-gpu'));
    expect(screen.queryByTestId('installed-libraries')).toBeNull();
    expect(screen.getByText('No libraries are listed for this image.')).toBeInTheDocument();
  });

  it('lists every installed library once ready', () => {
    renderEditor({
      environment: {
        base_image_id: 'python-ml',
        packages: [{ name: 'xgboost', version: null }],
        apt_packages: [],
        image_id: 'lb-env-1',
        accelerator: 'cpu',
        build_state: 'READY',
        digest: `r@sha256:${'e'.repeat(64)}`,
        resolved_packages: [
          { name: 'pandas', version: '2.2.3' },
          { name: 'xgboost', version: '2.1.3' },
        ],
        error_code: null,
        error_message: null,
      },
    });
    const installed = screen.getByRole('button', { name: /Installed libraries \(2\)/ });
    fireEvent.click(installed);
    expect(installed.parentElement).toHaveTextContent('xgboost2.1.3');
  });

  it('saves a plain base without preparing anything', async () => {
    const onSaved = renderEditor();
    EnvironmentService.putCompetitionBuild.mockResolvedValue({
      ok: true,
      data: { build_state: 'READY' },
    });
    fireEvent.click(screen.getByTestId('environment-base-python-gpu'));
    fireEvent.click(screen.getByRole('button', { name: 'Use this starting point' }));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(EnvironmentService.putCompetitionBuild).toHaveBeenCalledWith('c1', {
      base_image_id: 'python-gpu',
      packages: [],
      apt_packages: [],
    });
    expect(showToast).toHaveBeenCalledWith('Environment saved.');
  });

  it('looks a library up and adds a chosen version', async () => {
    const onSaved = renderEditor();
    fireEvent.change(search(), { target: { value: 'XGBoost' } });
    const result = await screen.findByTestId('environment-search-result');
    expect(result).toHaveTextContent('XGBoost Python Package');
    fireEvent.click(within(result).getByRole('combobox'));
    fireEvent.click(await screen.findByRole('option', { name: '2.0.0' }));
    fireEvent.click(within(result).getByRole('button', { name: /Add/ }));
    expect(screen.getByTestId('environment-packages')).toHaveTextContent('xgboost==2.0.0');
    fireEvent.click(prepare());
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(EnvironmentService.putCompetitionBuild.mock.calls[0][1].packages).toEqual([
      { name: 'xgboost', version: '2.0.0' },
    ]);
  });

  it('says when a library does not exist', async () => {
    renderEditor();
    fireEvent.change(search(), { target: { value: 'xgbost' } });
    expect(await screen.findByRole('alert')).toHaveTextContent('No library called "xgbost"');
  });

  it('turns an import name into the library to install', () => {
    renderEditor();
    fireEvent.change(search(), { target: { value: 'sklearn' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add scikit-learn' }));
    expect(screen.getByTestId('environment-packages')).toHaveTextContent('scikit-learn');
    expect(EnvironmentService.lookupPackage).not.toHaveBeenCalled();
  });

  it('offers the libraries tasks install for grading', () => {
    renderEditor({
      suggestions: [
        { name: 'lightgbm', version: null, tasks: ['Task'] },
        { name: 'scikit-learn', version: '1.5.0', tasks: ['Task'] },
        { name: 'xgboost', version: '2.1.3', tasks: ['Task'] },
      ],
    });
    const box = screen.getByTestId('environment-suggestions');
    expect(box).not.toHaveTextContent('scikit-learn');
    fireEvent.click(within(box).getByRole('button', { name: 'Add all' }));
    expect(screen.getByTestId('environment-packages')).toHaveTextContent('lightgbm');
    expect(screen.getByTestId('environment-packages')).toHaveTextContent('xgboost==2.1.3');
    expect(screen.queryByTestId('environment-suggestions')).toBeNull();
  });

  it('sends system packages from the advanced section', async () => {
    const onSaved = renderEditor();
    fireEvent.click(screen.getByRole('button', { name: /Advanced/ }));
    fireEvent.change(screen.getByPlaceholderText('libgomp1'), {
      target: { value: 'libgomp1, libgl1' },
    });
    fireEvent.click(prepare());
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(EnvironmentService.putCompetitionBuild.mock.calls[0][1].apt_packages).toEqual([
      'libgomp1',
      'libgl1',
    ]);
  });

  it('explains a failed preparation and allows a retry', () => {
    renderEditor({
      environment: {
        base_image_id: 'python-ml',
        packages: [{ name: 'numba', version: '0.58.1' }],
        apt_packages: [],
        image_id: 'lb-env-1',
        accelerator: 'cpu',
        build_state: 'FAILED',
        digest: null,
        resolved_packages: [],
        error_code: 'DEPENDENCY_CONFLICT',
        error_message: 'numba 0.58.1 needs numpy<1.27, the base has numpy 2.0.2.',
      },
    });
    const status = screen.getByTestId('environment-status');
    expect(status).toHaveTextContent('Some libraries cannot be installed together.');
    expect(status).toHaveTextContent('the base has numpy 2.0.2');
    expect(prepare()).not.toBeDisabled();
  });

  it('shows progress while preparing', () => {
    renderEditor({
      environment: {
        base_image_id: 'python-ml',
        packages: [{ name: 'xgboost', version: null }],
        apt_packages: [],
        image_id: 'lb-env-1',
        accelerator: 'cpu',
        build_state: 'BUILDING',
        digest: null,
        resolved_packages: [],
        error_code: null,
        error_message: null,
      },
    });
    expect(screen.getByTestId('environment-status')).toHaveTextContent('Installing the libraries');
    expect(prepare()).toBeDisabled();
  });

  it('shows an alias refusal from the server', async () => {
    EnvironmentService.putCompetitionBuild.mockResolvedValue({
      ok: false,
      status: 422,
      data: { code: 'ERR_PACKAGE_ALIAS', package: 'pil', suggestion: 'pillow' },
    });
    renderEditor({ suggestions: [{ name: 'pil', version: null, tasks: ['Task'] }] });
    fireEvent.click(screen.getByRole('button', { name: 'Add all' }));
    fireEvent.click(prepare());
    await waitFor(() =>
      expect(showToast).toHaveBeenCalledWith(
        '"pil" is the name you import. The library to install is pillow.',
        'rose',
      ),
    );
  });

  it('is read-only when a published stage uses it', () => {
    renderEditor({ locked: true });
    expect(screen.queryByTestId('environment-search')).toBeNull();
    expect(
      screen.queryByRole('button', { name: /Prepare environment|Use this starting point/ }),
    ).toBeNull();
    expect(screen.getByText(/can no longer change/)).toBeInTheDocument();
  });
});
