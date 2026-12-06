import React, { useState } from 'react';
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import { useGuide } from '../../../context/GuideContext';
import FormView from '../../ui/FormView';
import WorkspaceSettingsSection from '../WorkspaceSettingsSection';
import { workspacesOffered } from '../../../hooks/useEnvironmentQuery';
import { workspaceDraft } from '../../../utils/workspaceSetting';

const CATALOG = {
  available: true,
  python_versions: [
    { version: '3.12', python: '3.12.16', name: 'Python 3.12', default: true },
    { version: '3.11', python: '3.11.13', name: 'Python 3.11', default: false },
  ],
  gpu_types: [],
  profiles: [
    { id: 'cpu-compact', name: 'CPU Compact', cpu_cores: 2, memory_gib: 8, default: true },
    { id: 'cpu-standard', name: 'CPU Standard', cpu_cores: 2, memory_gib: 12 },
  ],
  workspace_gib: { min: 10, max: 98, default: 10 },
  auto_publish_lead_hours: 6,
};
const loaded = { data: CATALOG, isError: false, error: null };
const NEW_ERROR = 'Could not load the environment choices from nanoColab';

function Harness({ initial, catalog = loaded, onDraft = vi.fn(), ...props }) {
  const [draft, setDraft] = useState(initial);
  return (
    <WorkspaceSettingsSection
      draft={draft}
      onChange={(next) => {
        onDraft(next);
        setDraft(next);
      }}
      catalog={catalog}
      timezone="Europe/Sofia"
      {...props}
    />
  );
}

function GuideProbe() {
  const { isOpen, tab, section } = useGuide();
  return <span data-testid="guide">{`${isOpen}|${tab}|${section}`}</span>;
}

describe('WorkspaceSettingsSection', () => {
  it('is hidden when the platform has no workspaces', () => {
    const off = {
      isError: false,
      error: null,
      data: { available: false, python_versions: [], profiles: [], gpu_types: [] },
    };
    expect(workspacesOffered(off)).toBe(false);
    // Neither a failed nor a loading catalog offers workspaces
    expect(workspacesOffered({ isError: true, error: { status: 503 } })).toBe(false);
    expect(workspacesOffered({ isError: false, error: null })).toBe(false);
    expect(workspacesOffered({ isError: false, error: null, data: { available: true } })).toBe(
      true,
    );
    renderWithProviders(<Harness initial={workspaceDraft(null)} catalog={off} />);
    expect(screen.queryByTestId('workspace-settings')).not.toBeInTheDocument();
  });

  it('shows the environment while workspaces are off, with the catalog defaults', () => {
    const onDraft = vi.fn();
    renderWithProviders(<Harness initial={workspaceDraft(null)} onDraft={onDraft} />);
    expect(screen.getByText('Python environment and compute')).toBeInTheDocument();
    expect(screen.getByText('Student workspaces')).toBeInTheDocument();
    // Notebook runs need the environment even without workspaces; empty means the default
    expect(screen.getByRole('combobox', { name: /Python version/ })).toHaveTextContent(
      'Python 3.12.16',
    );
    expect(screen.getByRole('combobox', { name: /Machine/ })).toHaveTextContent(
      'CPU Compact (2 vCPU, 8 GiB memory)',
    );
    expect(screen.getByLabelText(/Requirements/)).toHaveValue('');
    expect(screen.queryByLabelText(/Storage per student/)).not.toBeInTheDocument();
    expect(onDraft).not.toHaveBeenCalled();
    fireEvent.click(screen.getByLabelText('Give students a workspace'));
    expect(onDraft).toHaveBeenLastCalledWith(
      expect.objectContaining({ enabled: true, python_version: '', workspace_gib: 10 }),
    );
  });

  it('edits the Python version and the requirements', () => {
    const onDraft = vi.fn();
    renderWithProviders(<Harness initial={workspaceDraft(null)} onDraft={onDraft} />);
    fireEvent.click(screen.getByRole('combobox', { name: /Python version/ }));
    fireEvent.click(screen.getByRole('option', { name: 'Python 3.11.13' }));
    expect(onDraft).toHaveBeenLastCalledWith(expect.objectContaining({ python_version: '3.11' }));
    fireEvent.change(screen.getByLabelText(/Requirements/), {
      target: { value: 'pandas==2.3.3\npyarrow==21.0.0' },
    });
    expect(onDraft).toHaveBeenLastCalledWith(
      expect.objectContaining({ requirements: 'pandas==2.3.3\npyarrow==21.0.0' }),
    );
  });

  it('warns about each contest stage the test stage does not match', () => {
    renderWithProviders(
      <Harness
        initial={workspaceDraft(null)}
        hasStages
        differences={[
          { stage_title: 'Round 1', differs: ['python_version', 'packages'] },
          { stage_title: 'Final', differs: ['compute'] },
        ]}
      />,
    );
    const items = within(screen.getByTestId('test-stage-differences')).getAllByRole('listitem');
    expect(items.map((item) => item.textContent)).toEqual([
      'Round 1: Python version, packages',
      'Final: compute',
    ]);
  });

  it('lists the build of every environment, named by its stage', () => {
    const build = (state) => ({ state, error_code: null, error: null, digest: null });
    renderWithProviders(
      <Harness
        initial={workspaceDraft(null)}
        hasStages
        environments={[
          { id: null, stage_id: 's0', stage_title: 'Unsaved', build: build('NONE') },
          {
            id: 'e1',
            challenge_id: 'c1',
            stage_id: 's1',
            stage_title: 'Round 1',
            follows_default: true,
            python_version: '3.12',
            profile_id: 'cpu-compact',
            cpu_cores: 2,
            memory_gib: 8,
            build: build('BUILDING'),
          },
        ]}
      />,
    );
    const builds = screen.getAllByTestId('environment-build');
    expect(builds).toHaveLength(1);
    expect(builds[0]).toHaveTextContent('Round 1');
    expect(builds[0]).toHaveTextContent('Python 3.12 · CPU Compact (2 vCPU, 8 GiB memory)');
    expect(within(builds[0]).getByText('Building')).toBeInTheDocument();
  });

  it('keeps the help to one line per field, with the disk of the stages that follow it', () => {
    renderWithProviders(
      <Harness
        initial={{ ...workspaceDraft(null), enabled: true, auto_publish: true }}
        hasStages
        environments={[
          { stage_id: 's1', stage_title: 'Round 1', data_gib: 3, disk_gib: 13 },
          { stage_id: 's3', stage_title: 'Round 3', data_gib: 5, disk_gib: 15 },
          {
            stage_id: 's2',
            stage_title: 'Round 2',
            data_gib: 1,
            disk_gib: 21,
            published_at: '2099-01-01T00:00:00Z',
          },
        ]}
      />,
    );
    const section = screen.getByTestId('workspace-settings');
    expect(
      screen.getByText('Applies to every stage. Published stages keep their settings.'),
    ).toBeInTheDocument();
    expect(screen.getByText('Larger models need more memory')).toBeInTheDocument();
    expect(screen.getByText('10-98 GiB. Disk with task files: 13-15 GiB')).toBeInTheDocument();
    expect(screen.getByText('Round 2 is published and keeps 21 GiB')).toBeInTheDocument();
    expect(screen.getByLabelText('Publish automatically')).toHaveAccessibleDescription(
      '6 h before each stage starts',
    );
    expect(section).not.toHaveTextContent(/24 h|nanoColab/);
    expect(section).not.toHaveTextContent(/The disk is the|Workspaces open at each stage/);
  });

  it('adds the storage to the task data as it is typed', () => {
    renderWithProviders(<Harness initial={{ ...workspaceDraft(null), enabled: true }} />);
    expect(screen.getByText('10-98 GiB. Disk with task files: 10 GiB')).toBeInTheDocument();
    const size = screen.getByLabelText(/Storage per student \(GiB\)/);
    expect(size).toHaveAttribute('min', '10');
    expect(size).toHaveAttribute('max', '98');
    fireEvent.change(size, { target: { value: '25' } });
    expect(screen.getByText('10-98 GiB. Disk with task files: 25 GiB')).toBeInTheDocument();
  });

  it('folds the archive date under More options', () => {
    renderWithProviders(<Harness initial={{ ...workspaceDraft(null), enabled: true }} hasStages />);
    expect(screen.queryByLabelText('Keep archives until')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'More options' }));
    expect(screen.getByLabelText('Keep archives until')).toBeInTheDocument();
    expect(
      screen.getByText('Empty: 30 days after each stage ends (Europe/Sofia)'),
    ).toBeInTheDocument();
  });

  it('opens the admin guide at the workspaces section', () => {
    renderWithProviders(
      <>
        <Harness initial={workspaceDraft(null)} />
        <GuideProbe />
      </>,
    );
    const learnMore = screen.getByRole('button', { name: 'Learn more about student workspaces' });
    expect(learnMore).toHaveTextContent('Learn more');
    expect(learnMore).toHaveAttribute('aria-haspopup', 'dialog');
    fireEvent.click(learnMore);
    expect(screen.getByTestId('guide')).toHaveTextContent('true|admin|10');
  });

  it('locks every field once all stages are published', () => {
    const published = { published_at: '2099-01-01T00:00:00Z', data_gib: 1, disk_gib: 11 };
    renderWithProviders(
      <Harness
        initial={{ ...workspaceDraft(null), enabled: true }}
        hasStages
        settingLocked
        environmentLocked
        environments={[
          { ...published, stage_id: 's1', stage_title: 'Round 1' },
          { ...published, stage_id: 's2', stage_title: 'Round 2' },
        ]}
      />,
    );
    expect(
      screen.getByText('All stages are published, so these settings are locked.'),
    ).toBeInTheDocument();
    expect(screen.getByLabelText('Give students a workspace')).toBeDisabled();
    expect(screen.getByLabelText(/Storage per student/)).toBeDisabled();
    expect(screen.queryByText(/Disk with task files/)).not.toBeInTheDocument();
  });

  it('follows the lock the API sends, not the published stages it sees', () => {
    const published = { published_at: '2099-01-01T00:00:00Z', data_gib: 1, disk_gib: 11 };
    renderWithProviders(
      <Harness
        initial={{ ...workspaceDraft(null), enabled: true }}
        hasStages
        settingLocked={false}
        environmentLocked={false}
        environments={[{ ...published, stage_id: 's1', stage_title: 'Round 1' }]}
      />,
    );
    expect(screen.queryByText(/these settings are locked/)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/Storage per student/)).toBeEnabled();
    expect(screen.queryByText(/Infinity/)).not.toBeInTheDocument();
  });

  it('locks only the environment and compute once every stage has started', () => {
    renderWithProviders(
      <Harness
        initial={{ ...workspaceDraft(null), enabled: true }}
        hasStages
        settingLocked={false}
        environmentLocked
      />,
    );
    expect(
      screen.getByText(
        'Every stage has started or is published, so the environment and compute are locked.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/Requirements/)).toBeDisabled();
    expect(screen.getByLabelText('Give students a workspace')).toBeEnabled();
    expect(screen.getByLabelText(/Storage per student/)).toBeEnabled();
  });

  it('keeps the fields disabled without a lock notice while the lock is loading', () => {
    renderWithProviders(
      <Harness
        initial={{ ...workspaceDraft(null), enabled: true }}
        settingLocked={null}
        environmentLocked={null}
      />,
    );
    expect(screen.getByLabelText('Give students a workspace')).toBeDisabled();
    expect(screen.getByLabelText(/Storage per student/)).toBeDisabled();
    expect(screen.queryByText(/these settings are locked/)).not.toBeInTheDocument();
  });

  it('keeps the fields disabled and offers a retry when the environment list fails', () => {
    const retry = vi.fn();
    renderWithProviders(
      <Harness
        initial={{ ...workspaceDraft(null), enabled: true }}
        settingLocked={null}
        environmentLocked={null}
        listFailed
        onRetryList={retry}
      />,
    );
    expect(screen.getByRole('alert')).toHaveTextContent(/environments could not be loaded/);
    expect(screen.getByLabelText('Give students a workspace')).toBeDisabled();
    expect(screen.getByLabelText(/Requirements/)).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(retry).toHaveBeenCalled();
  });

  it('speaks of the whole competition when it has no stages', () => {
    renderWithProviders(
      <Harness
        initial={{ ...workspaceDraft(null), enabled: true, auto_publish: true }}
        settingLocked
        environmentLocked
      />,
    );
    expect(screen.getByText('Applies to the whole competition.')).toBeInTheDocument();
    expect(screen.getByLabelText('Publish automatically')).toHaveAccessibleDescription(
      '6 h before the competition starts',
    );
    expect(
      screen.getByText('The workspaces are published, so these settings are locked.'),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'More options' }));
    expect(
      screen.getByText('Empty: 30 days after the competition ends (Europe/Sofia)'),
    ).toBeInTheDocument();
    expect(screen.getByTestId('workspace-settings')).not.toHaveTextContent(/stage/i);
  });

  it('opens the fold for a refused archive date and the form focuses that field', async () => {
    const refusal = { archive_until: 'Keep archives until a date after the competition ends.' };
    function FormHarness() {
      const [errors, setErrors] = useState({});
      return (
        <FormView
          title="Edit"
          onSubmit={() => setErrors(refusal)}
          errors={errors}
          submitLabel="Save"
        >
          <Harness
            initial={{ ...workspaceDraft(null), enabled: true }}
            hasStages
            errors={errors}
            onFieldEdit={() => setErrors({})}
          />
        </FormView>
      );
    }
    renderWithProviders(<FormHarness />);
    expect(screen.queryByLabelText('Keep archives until')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    const field = await screen.findByLabelText('Keep archives until');
    await waitFor(() => expect(field).toHaveFocus());
    expect(field).toHaveAttribute('aria-invalid', 'true');
    // Opened once: the fold then follows its own button only
    fireEvent.change(field, { target: { value: '2099-01-01T10:00' } });
    const toggle = screen.getByRole('button', { name: 'More options' });
    fireEvent.click(toggle);
    expect(screen.queryByLabelText('Keep archives until')).not.toBeInTheDocument();
    fireEvent.click(toggle);
    expect(screen.getByLabelText('Keep archives until')).toBeInTheDocument();
  });

  it('scrolls to and focuses its heading when the form opens from a workspace link', () => {
    renderWithProviders(<Harness initial={workspaceDraft(null)} reveal />);
    expect(screen.getByRole('heading', { name: 'Python environment and compute' })).toHaveFocus();
  });

  it('offers a retry when the catalog cannot load', () => {
    const refetch = vi.fn();
    renderWithProviders(
      <Harness
        initial={{ ...workspaceDraft(null), enabled: true }}
        catalog={{ data: undefined, isError: true, error: { status: 503 }, refetch }}
      />,
    );
    expect(screen.getByText(new RegExp(NEW_ERROR))).toBeInTheDocument();
    expect(screen.queryByTestId('environment-fields')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(refetch).toHaveBeenCalled();
  });

  it('shows each field error under its field and clears it on edit', () => {
    const onFieldEdit = vi.fn();
    renderWithProviders(
      <Harness
        initial={{ ...workspaceDraft(null), enabled: true }}
        errors={{
          workspace_gib: 'Storage per student must be between 10 and 98 GiB.',
          profile_id: 'Machine must be one of: CPU Compact, CPU Standard.',
          python_version: 'Choose one of the offered Python versions.',
          requirements: 'The Python requirements cannot be installed: The list is too long.',
          archive_until: 'Keep archives until a date after the competition ends.',
        }}
        onFieldEdit={onFieldEdit}
      />,
    );
    const size = screen.getByLabelText(/Storage per student \(GiB\)/);
    expect(size).toHaveAttribute('aria-invalid', 'true');
    expect(
      screen.getByText('Storage per student must be between 10 and 98 GiB.'),
    ).toBeInTheDocument();
    expect(
      screen.getByText('Machine must be one of: CPU Compact, CPU Standard.'),
    ).toBeInTheDocument();
    expect(screen.getByText('Choose one of the offered Python versions.')).toBeInTheDocument();
    expect(screen.getByLabelText(/Requirements/)).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByLabelText('Keep archives until')).toHaveAttribute('aria-invalid', 'true');
    expect(
      screen.getByText('Keep archives until a date after the competition ends.'),
    ).toBeInTheDocument();
    fireEvent.change(size, { target: { value: '20' } });
    expect(onFieldEdit).toHaveBeenCalledWith('workspace_gib');
    fireEvent.change(screen.getByLabelText(/Requirements/), { target: { value: 'x==1' } });
    expect(onFieldEdit).toHaveBeenCalledWith('requirements');
  });

  it('keeps a stored profile nanoColab no longer lists', () => {
    renderWithProviders(
      <Harness initial={{ ...workspaceDraft(null), enabled: true, profile_id: 'cpu-old' }} />,
    );
    const select = screen.getByRole('combobox', { name: /Machine/ });
    expect(select).toHaveTextContent('cpu-old (no longer offered)');
    fireEvent.click(select);
    expect(within(screen.getByRole('listbox')).getAllByRole('option')).toHaveLength(3);
  });
});
