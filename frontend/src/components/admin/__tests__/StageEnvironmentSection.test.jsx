import React, { useState } from 'react';
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import StageEnvironmentSection from '../StageEnvironmentSection';
import { stageEnvironmentDraft } from '../../../utils/workspaceSetting';

vi.mock('../../../hooks/useSystemStatusQuery', () => ({
  useSystemStatusQuery: () => ({ data: { gpu_worker_online: true } }),
}));

const CATALOG = {
  available: true,
  python_versions: [{ version: '3.12', python: '3.12.16', name: 'Python 3.12', default: true }],
  profiles: [{ id: 'cpu-compact', name: 'CPU Compact', cpu_cores: 2, memory_gib: 8 }],
  gpu_types: [],
};
const loaded = { data: CATALOG, isError: false };
const ROW = {
  id: 'e1',
  challenge_id: 'c1',
  stage_id: 's1',
  published_at: null,
  locked: false,
  follows_default: true,
  python_version: '3.12',
  requirements: 'pandas==2.3.3',
  profile_id: 'cpu-compact',
  cpu_cores: 2,
  memory_gib: 8,
  gpu_type: null,
  build: { state: 'READY' },
};

function Harness({ row = ROW, onDraft = vi.fn(), onFieldEdit = vi.fn(), ...props }) {
  const [draft, setDraft] = useState(row ? stageEnvironmentDraft(row) : null);
  return (
    <StageEnvironmentSection
      draft={draft}
      onChange={(next) => {
        onDraft(next);
        setDraft(next);
      }}
      row={row}
      catalog={loaded}
      hasSetting
      onFieldEdit={onFieldEdit}
      {...props}
    />
  );
}

describe('StageEnvironmentSection', () => {
  it('is hidden when the platform has no workspaces', () => {
    renderWithProviders(
      <Harness catalog={{ data: { ...CATALOG, available: false }, isError: false }} />,
    );
    expect(screen.queryByTestId('stage-environment')).not.toBeInTheDocument();
  });

  it('follows the competition by default and shows the build', () => {
    renderWithProviders(<Harness />);
    expect(screen.getByText('Environment and compute')).toBeInTheDocument();
    expect(screen.getByLabelText("Use the competition's environment and compute")).toBeChecked();
    expect(screen.queryByTestId('environment-fields')).not.toBeInTheDocument();
    expect(screen.getByTestId('environment-build')).toHaveTextContent('Built');
  });

  it('opens the fields when the stage gets its own, starting from its row', () => {
    const onDraft = vi.fn();
    const onFieldEdit = vi.fn();
    renderWithProviders(<Harness onDraft={onDraft} onFieldEdit={onFieldEdit} />);
    fireEvent.click(screen.getByLabelText("Use the competition's environment and compute"));
    expect(onDraft).toHaveBeenLastCalledWith({ ...stageEnvironmentDraft(ROW), use_default: false });
    expect(onFieldEdit).toHaveBeenCalledWith('use_default');
    expect(screen.getByLabelText(/Requirements/)).toHaveValue('pandas==2.3.3');
    fireEvent.change(screen.getByLabelText(/Requirements/), {
      target: { value: 'numpy==2.3.4' },
    });
    expect(onDraft).toHaveBeenLastCalledWith(
      expect.objectContaining({ use_default: false, requirements: 'numpy==2.3.4' }),
    );
  });

  it('locks the stage the API marks locked', () => {
    renderWithProviders(<Harness row={{ ...ROW, follows_default: false, locked: true }} />);
    expect(
      screen.getByText(
        'This stage has started or its workspaces are published, so its environment and compute are locked.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Use the competition's environment and compute")).toBeDisabled();
    expect(screen.getByLabelText(/Requirements/)).toBeDisabled();
  });

  it('waits for the stage row before taking a choice', () => {
    renderWithProviders(<Harness row={null} />);
    expect(screen.getByLabelText("Use the competition's environment and compute")).toBeDisabled();
    expect(screen.queryByTestId('environment-build')).not.toBeInTheDocument();
  });

  it('points to the competition settings when it has no environment yet', () => {
    const onOpenSettings = vi.fn();
    renderWithProviders(
      <Harness hasSetting={false} onOpenSettings={onOpenSettings} settingsReturnId="stage-env" />,
    );
    expect(
      screen.getByText(/The competition has no environment and compute yet/),
    ).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Use the competition's environment and compute"),
    ).not.toBeInTheDocument();
    const link = screen.getByRole('button', { name: 'Edit workspace settings' });
    expect(link).toHaveAttribute('data-return-id', 'stage-env');
    fireEvent.click(link);
    expect(onOpenSettings).toHaveBeenCalledTimes(1);
  });

  it('shows a refused choice', () => {
    renderWithProviders(
      <Harness
        row={{ ...ROW, follows_default: false }}
        errors={{
          use_default: 'Save the environment first.',
          requirements: 'pandaz is not on PyPI.',
        }}
      />,
    );
    expect(screen.getByText('Save the environment first.')).toBeInTheDocument();
    expect(screen.getByText('pandaz is not on PyPI.')).toBeInTheDocument();
  });
});
