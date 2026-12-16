// Project Settings > Project Access: the public projects and public
// AutoProjects as two groups (archived ones flagged, private ones left out),
// the PUT body (the AutoProject list only when it was changed), and the
// `autoprojects` feature off: no group, no mention, and nothing sent that
// would drop a stored AutoProject source.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { AutoProjectListRow, Project, ProjectDocSourcesResponse } from '../api/types';
import type { UseAutoProjectsOptions } from '../hooks/useAutoProjects';
import { ProjectDocSourcesSection } from './ProjectDocSourcesSection';

const mocks = vi.hoisted(() => ({
  projects: [] as Project[],
  features: ['autoprojects'] as string[],
  active: [] as AutoProjectListRow[],
  archived: [] as AutoProjectListRow[],
  listError: null as string | null,
  fetchProjectDocSources: vi.fn(),
  updateProjectDocSources: vi.fn(),
}));

vi.mock('../api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../api/client')>()),
  fetchProjectDocSources: mocks.fetchProjectDocSources,
  updateProjectDocSources: mocks.updateProjectDocSources,
}));
vi.mock('../contexts/AuthContext', () => ({ useAuth: () => ({ enabledFeatures: mocks.features }) }));
vi.mock('../contexts/ProjectsContext', () => ({ useProjects: () => ({ projects: mocks.projects }) }));
vi.mock('../hooks/useAutoProjects', () => ({
  useAutoProjects: ({ archived = false, enabled = true }: UseAutoProjectsOptions) => ({
    autoprojects: !enabled ? [] : archived ? mocks.archived : mocks.active,
    loading: false,
    error: enabled ? mocks.listError : null,
    refresh: vi.fn(),
  }),
}));

function project(id: string, overrides: Partial<Project> = {}): Project {
  return {
    id, user_id: 1, name: `Project ${id}`, guide: '', public: true, archived: false,
    created_at: '2026-10-01T00:00:00', updated_at: null, conversation_count: 0, ...overrides,
  };
}

function autoproject(id: string, overrides: Partial<AutoProjectListRow> = {}): AutoProjectListRow {
  return {
    id, title: `AutoProject ${id}`, public: true, folder_id: null, archived: false, last_activity_at: null,
    active_run: null, unread: false, event_seq: 0, unread_seq: 0, read_seq: 0, ...overrides,
  };
}

function response(sources: string[], autoprojectSources: string[]): ProjectDocSourcesResponse {
  return {
    sources: sources.map((id) => ({ id, name: `Project ${id}`, public: true, archived: false })),
    autoproject_sources: autoprojectSources.map((id) => ({
      id, title: `AutoProject ${id}`, public: true, archived: false,
    })),
  };
}

async function renderSection(saved: ProjectDocSourcesResponse = response([], [])) {
  mocks.fetchProjectDocSources.mockResolvedValue(saved);
  const utils = render(<ProjectDocSourcesSection projectId="own" />);
  await waitFor(() => expect(screen.queryByText('Loading project access...')).toBeNull());
  return utils;
}

const box = (name: string | RegExp) => screen.getByRole('checkbox', { name }) as HTMLInputElement;
const labels = (group: string) =>
  within(screen.getByRole('group', { name: group })).getAllByRole('checkbox')
    .map((el) => el.closest('label')?.textContent);

beforeEach(() => {
  mocks.projects = [project('own', { public: false }), project('p1'), project('p2', { public: false })];
  mocks.features = ['autoprojects'];
  mocks.active = [autoproject('a1'), autoproject('a2', { public: false })];
  mocks.archived = [autoproject('a3', { archived: true })];
  mocks.listError = null;
  mocks.fetchProjectDocSources.mockReset();
  mocks.updateProjectDocSources.mockReset();
});

afterEach(cleanup);

describe('ProjectDocSourcesSection', () => {
  it('lists public projects and public AutoProjects as two groups, archived ones flagged', async () => {
    await renderSection(response(['p1'], ['a3']));
    expect(labels('Public projects')).toEqual(['Project p1']);
    expect(labels('Public AutoProjects')).toEqual(['AutoProject a1', 'AutoProject a3Archived']);
    expect(box('Project p1').checked).toBe(true);
    expect(box('AutoProject a1').checked).toBe(false);
    expect(box(/AutoProject a3/).checked).toBe(true);
    expect(screen.getByText(/of your public projects and public AutoProjects\./)).toBeTruthy();
  });

  it('saves a changed AutoProject selection as its full list', async () => {
    mocks.updateProjectDocSources.mockResolvedValue(response(['p1'], ['a3', 'a1']));
    await renderSection(response(['p1'], ['a3']));
    fireEvent.click(box('AutoProject a1'));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mocks.updateProjectDocSources).toHaveBeenCalledWith('own', {
      source_project_ids: ['p1'], source_autoproject_ids: ['a3', 'a1'],
    }));
    expect(await screen.findByText('Saved')).toBeTruthy();
    expect(box('AutoProject a1').checked).toBe(true);
  });

  it('sends an empty AutoProject list when the last one is unticked', async () => {
    mocks.updateProjectDocSources.mockResolvedValue(response([], []));
    await renderSection(response([], ['a1']));
    fireEvent.click(box('AutoProject a1'));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mocks.updateProjectDocSources).toHaveBeenCalledWith('own', {
      source_project_ids: [], source_autoproject_ids: [],
    }));
  });

  it('leaves the AutoProject list out when only projects changed', async () => {
    mocks.updateProjectDocSources.mockResolvedValue(response(['p1'], ['a1']));
    await renderSection(response([], ['a1']));
    fireEvent.click(box('Project p1'));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mocks.updateProjectDocSources).toHaveBeenCalledWith('own', {
      source_project_ids: ['p1'],
    }));
  });

  it('has no AutoProjects group and sends no AutoProject list with the feature off', async () => {
    mocks.features = [];
    mocks.updateProjectDocSources.mockResolvedValue(response(['p1'], []));
    const { container } = await renderSection(response([], []));
    expect(labels('Public projects')).toEqual(['Project p1']);
    expect(container.textContent).not.toContain('AutoProject');
    fireEvent.click(box('Project p1'));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mocks.updateProjectDocSources).toHaveBeenCalledWith('own', {
      source_project_ids: ['p1'],
    }));
  });

  it('names what to create when there is nothing to pick', async () => {
    mocks.projects = [];
    mocks.active = [];
    mocks.archived = [];
    await renderSection();
    expect(screen.getByText(/You have no public projects or public AutoProjects\./)).toBeTruthy();
    cleanup();
    mocks.features = [];
    await renderSection();
    expect(screen.getByText(/You have no public projects\./)).toBeTruthy();
  });

  it('keeps saved AutoProjects when their list fails to load', async () => {
    mocks.active = [];
    mocks.archived = [];
    mocks.listError = 'Failed to load AutoProjects';
    await renderSection(response([], ['a1']));
    expect(screen.getByText('Failed to load AutoProjects')).toBeTruthy();
    expect(box('AutoProject a1').checked).toBe(true);
  });

  it('offers nothing to save when the sources fail to load', async () => {
    mocks.fetchProjectDocSources.mockRejectedValue(new Error('boom'));
    render(<ProjectDocSourcesSection projectId="own" />);
    expect(await screen.findByText('Failed to load project access')).toBeTruthy();
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Save' })).toBeNull();
  });
});
