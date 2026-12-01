import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ApiClientError } from '../../api/request';
import type { AutoProject, AutoProjectAgentBriefState } from '../../api/types';
import { AutoProjectAgentBrief } from './AutoProjectAgentBrief';
import { AutoProjectBriefHistory } from './AutoProjectBriefHistory';
import { makeAutoProject } from './autoprojectTestFixtures';

const mocks = vi.hoisted(() => ({
  putAutoProjectAgentBrief: vi.fn(),
  listAutoProjectAgentBriefVersions: vi.fn(),
  getAutoProjectAgentBriefVersion: vi.fn(),
  restoreAutoProjectAgentBriefVersion: vi.fn(),
  isMobile: false,
}));

vi.mock('../../api/autoprojectsApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/autoprojectsApi')>();
  return {
    ...actual,
    putAutoProjectAgentBrief: mocks.putAutoProjectAgentBrief,
    listAutoProjectAgentBriefVersions: mocks.listAutoProjectAgentBriefVersions,
    getAutoProjectAgentBriefVersion: mocks.getAutoProjectAgentBriefVersion,
    restoreAutoProjectAgentBriefVersion: mocks.restoreAutoProjectAgentBriefVersion,
  };
});

vi.mock('../../hooks/useIsMobile', () => ({ useIsMobile: () => mocks.isMobile }));
vi.mock('../../contexts/AppConfigContext', () => ({
  useAppConfig: () => ({ appName: 'Quest' }),
}));

beforeEach(() => {
  mocks.isMobile = false;
  mocks.putAutoProjectAgentBrief.mockReset();
  mocks.listAutoProjectAgentBriefVersions.mockReset();
  mocks.getAutoProjectAgentBriefVersion.mockReset();
  mocks.restoreAutoProjectAgentBriefVersion.mockReset();
});

afterEach(cleanup);

function renderAgentBrief(overrides: Partial<AutoProject> = {}, historyOpen = false) {
  const onAgentBrief = vi.fn();
  const onStale = vi.fn();
  const onOpenHistory = vi.fn();
  const onOpenFile = vi.fn();
  const ap = makeAutoProject({
    agent_brief: '## Resources\n\n- Drive folder ID: `1a2b3c`\n- Sheet ID: `sheet-99`',
    agent_brief_version: 2,
    agent_brief_updated_at: '2026-11-10T12:00:00Z',
    agent_brief_source: 'run:r2',
    agent_brief_run_seq: 2,
    ...overrides,
  });
  const result = render(
    <AutoProjectAgentBrief
      autoproject={ap}
      onAgentBrief={onAgentBrief}
      onStale={onStale}
      historyOpen={historyOpen}
      onOpenHistory={onOpenHistory}
      onOpenFile={onOpenFile}
    />,
  );
  return { ...result, ap, onAgentBrief, onStale, onOpenHistory, onOpenFile };
}

describe('AutoProjectAgentBrief', () => {
  it('renders collapsed by default and expands on toggle', () => {
    renderAgentBrief();

    const toggle = screen.getByRole('button', { name: 'Agent brief' });
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByText(/Drive folder ID/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Edit agent brief' })).toBeNull();

    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText(/Drive folder ID/)).not.toBeNull();
    expect(screen.getByRole('button', { name: 'Edit agent brief' })).not.toBeNull();
    expect(screen.getByRole('button', { name: 'Agent brief history' })).not.toBeNull();

    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByText(/Drive folder ID/)).toBeNull();
  });

  it('shows empty state copy when expanded with no agent brief', () => {
    renderAgentBrief({
      agent_brief: '',
      agent_brief_version: 0,
      agent_brief_updated_at: null,
      agent_brief_source: null,
      agent_brief_run_seq: null,
    });

    fireEvent.click(screen.getByRole('button', { name: 'Agent brief' }));
    expect(screen.getByText(/No agent brief yet/i)).not.toBeNull();
    expect(screen.getByRole('button', { name: 'Write the agent brief' })).not.toBeNull();
    expect(screen.queryByRole('button', { name: 'Agent brief history' })).toBeNull();
  });

  it('edits and saves the agent brief through putAutoProjectAgentBrief', async () => {
    const saved: AutoProjectAgentBriefState = {
      agent_brief: '## Resources\n\n- Drive folder ID: `new-id`',
      agent_brief_version: 3,
      agent_brief_updated_at: '2026-11-10T13:00:00Z',
      agent_brief_source: 'ui',
      agent_brief_run_seq: null,
    };
    mocks.putAutoProjectAgentBrief.mockResolvedValue(saved);

    const { onAgentBrief } = renderAgentBrief();
    fireEvent.click(screen.getByRole('button', { name: 'Agent brief' }));
    fireEvent.click(screen.getByRole('button', { name: 'Edit agent brief' }));

    const textarea = screen.getByLabelText('Edit agent brief (markdown)');
    fireEvent.change(textarea, { target: { value: saved.agent_brief } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(mocks.putAutoProjectAgentBrief).toHaveBeenCalledWith('ap1', saved.agent_brief, 2);
      expect(onAgentBrief).toHaveBeenCalledWith(saved);
    });
  });

  it('opens the merge box on 409 stale_agent_brief', async () => {
    mocks.putAutoProjectAgentBrief.mockRejectedValue(
      new ApiClientError('The agent brief changed', 409, 'stale_agent_brief', undefined, {
        detail: {
          error: 'stale_agent_brief',
          message: 'The agent brief changed',
          current: {
            agent_brief: 'Server newer agent notes',
            agent_brief_version: 3,
            agent_brief_updated_at: '2026-11-10T13:00:00Z',
          },
        },
      }),
    );

    const { onStale } = renderAgentBrief();
    fireEvent.click(screen.getByRole('button', { name: 'Agent brief' }));
    fireEvent.click(screen.getByRole('button', { name: 'Edit agent brief' }));

    const textarea = screen.getByLabelText('Edit agent brief (markdown)');
    fireEvent.change(textarea, { target: { value: 'My draft agent notes' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    expect(
      await screen.findByText(/The agent brief changed while you were editing \(now version 3\)/),
    ).not.toBeNull();
    expect(screen.getByText('Server newer agent notes')).not.toBeNull();
    expect(onStale).toHaveBeenCalledTimes(1);
  });

  it('loads and restores versions in AutoProjectBriefHistory(kind="agent_brief")', async () => {
    mocks.listAutoProjectAgentBriefVersions.mockResolvedValue({
      versions: [
        { version: 2, source: 'run:r2', run_seq: 2, created_at: '2026-11-10T12:00:00Z', excerpt: 'v2' },
        { version: 1, source: 'ui', run_seq: null, created_at: '2026-11-10T11:00:00Z', excerpt: 'v1' },
      ],
    });
    mocks.getAutoProjectAgentBriefVersion.mockResolvedValue({
      version: 1,
      source: 'ui',
      run_seq: null,
      created_at: '2026-11-10T11:00:00Z',
      content: 'Old agent notes',
    });
    const restored: AutoProjectAgentBriefState = {
      agent_brief: 'Old agent notes',
      agent_brief_version: 3,
      agent_brief_updated_at: '2026-11-10T14:00:00Z',
      agent_brief_source: 'restore:1',
      agent_brief_run_seq: null,
    };
    mocks.restoreAutoProjectAgentBriefVersion.mockResolvedValue(restored);

    const onRestored = vi.fn();
    const ap = makeAutoProject({
      agent_brief: 'Current agent notes',
      agent_brief_version: 2,
    });
    render(
      <AutoProjectBriefHistory
        kind="agent_brief"
        autoproject={ap}
        onRestored={onRestored}
        onStale={vi.fn()}
      />,
    );

    const v1Button = await screen.findByRole('button', { name: /Version 1/ });
    fireEvent.click(v1Button);
    expect(await screen.findByText('Old agent notes')).not.toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Restore' }));
    const confirmButtons = screen.getAllByRole('button', { name: 'Restore' });
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);

    await waitFor(() => {
      expect(mocks.restoreAutoProjectAgentBriefVersion).toHaveBeenCalledWith('ap1', 1, 2);
      expect(onRestored).toHaveBeenCalledWith(restored);
    });
  });
});
