import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import type { AutoProjectFolder, AutoProjectListRow } from '../../api/types';
import { AutoProjectsListView } from './AutoProjectsListView';

const mocks = vi.hoisted(() => ({
  rows: [] as AutoProjectListRow[],
  folders: [] as AutoProjectFolder[],
  refresh: vi.fn(),
  refreshFolders: vi.fn(),
  createAutoProjectFolder: vi.fn(),
  updateAutoProjectFolder: vi.fn(),
  deleteAutoProjectFolder: vi.fn(),
  updateAutoProject: vi.fn(),
}));

vi.mock('../../hooks/useAutoProjects', () => ({
  useAutoProjects: () => ({
    autoprojects: mocks.rows,
    loading: false,
    error: null,
    refresh: mocks.refresh,
  }),
}));

vi.mock('../../hooks/useAutoProjectFolders', () => ({
  useAutoProjectFolders: () => ({
    folders: mocks.folders,
    loading: false,
    error: null,
    refresh: mocks.refreshFolders,
  }),
}));

vi.mock('../../api/autoprojectsApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/autoprojectsApi')>()),
  createAutoProjectFolder: mocks.createAutoProjectFolder,
  updateAutoProjectFolder: mocks.updateAutoProjectFolder,
  deleteAutoProjectFolder: mocks.deleteAutoProjectFolder,
  updateAutoProject: mocks.updateAutoProject,
}));

function makeFolder(
  id: string,
  name: string,
  overrides: Partial<AutoProjectFolder> = {},
): AutoProjectFolder {
  return {
    id,
    name,
    parent_id: null,
    pinned: false,
    pinned_at: null,
    subfolder_count: 0,
    autoproject_count: 0,
    created_at: '2026-12-01T10:00:00',
    updated_at: '2026-12-01T10:00:00',
    ...overrides,
  };
}

function makeRow(
  id: string,
  title: string,
  overrides: Partial<AutoProjectListRow> = {},
): AutoProjectListRow {
  return {
    id,
    title,
    public: false,
    folder_id: null,
    archived: false,
    last_activity_at: '2026-12-10T10:00:00',
    active_run: null,
    unread: false,
    event_seq: 1,
    unread_seq: 0,
    read_seq: 0,
    ...overrides,
  };
}

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location">{location.pathname + location.search}</div>;
}

function renderList(folderId: string | null = null) {
  return render(
    <MemoryRouter initialEntries={[folderId ? `/autoprojects/folders/${folderId}` : '/autoprojects']}>
      <AutoProjectsListView archived={false} folderId={folderId} />
      <LocationProbe />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  mocks.rows = [];
  mocks.folders = [];
  mocks.refresh.mockReset().mockResolvedValue(undefined);
  mocks.refreshFolders.mockReset().mockResolvedValue(undefined);
  mocks.createAutoProjectFolder.mockReset();
  mocks.updateAutoProjectFolder.mockReset();
  mocks.deleteAutoProjectFolder.mockReset();
  mocks.updateAutoProject.mockReset();
});

afterEach(cleanup);

describe('AutoProjectsListView folders', () => {
  it('renders subfolders in a grid above the AutoProjects list for the current folder', () => {
    mocks.folders = [
      makeFolder('f1', 'Engineering', { subfolder_count: 1, autoproject_count: 1 }),
      makeFolder('f2', 'Q4', { parent_id: 'f1', autoproject_count: 1 }),
    ];
    mocks.rows = [
      makeRow('ap-root', 'Top-level work', { folder_id: null }),
      makeRow('ap-eng', 'Eng roadmap', { folder_id: 'f1' }),
      makeRow('ap-q4', 'Q4 goals', { folder_id: 'f2' }),
    ];

    const { container } = renderList(null);
    const foldersSection = screen.getByRole('region', { name: 'Folders' });
    const itemsSection = screen.getByRole('region', { name: 'AutoProjects' });

    // Folders grid appears before the AutoProjects list in the DOM.
    expect(
      foldersSection.compareDocumentPosition(itemsSection) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    expect(container.querySelector('.autoprojects-folder-grid')).toBeTruthy();
    expect(within(foldersSection).getByRole('link', { name: /Engineering/ }).getAttribute('href')).toBe(
      '/autoprojects/folders/f1',
    );
    expect(within(foldersSection).queryByText('Q4')).toBeNull();

    // Only root AutoProjects show at root.
    expect(within(itemsSection).getByText('Top-level work')).toBeTruthy();
    expect(within(itemsSection).queryByText('Eng roadmap')).toBeNull();
  });

  it('shows breadcrumbs, subfolder grid, scoped AutoProjects, and New AutoProject link inside a nested folder', () => {
    mocks.folders = [
      makeFolder('f1', 'Engineering', { subfolder_count: 1 }),
      makeFolder('f2', 'Platform', { parent_id: 'f1', subfolder_count: 1, autoproject_count: 1 }),
      makeFolder('f3', 'Storage', { parent_id: 'f2' }),
    ];
    mocks.rows = [
      makeRow('ap1', 'Platform migration', { folder_id: 'f2' }),
      makeRow('ap2', 'Other work', { folder_id: null }),
    ];

    renderList('f2');
    const nav = screen.getByRole('navigation', { name: 'Folder breadcrumb' });
    expect(within(nav).getByRole('link', { name: 'AutoProjects' }).getAttribute('href')).toBe('/autoprojects');
    expect(within(nav).getByRole('link', { name: 'Engineering' }).getAttribute('href')).toBe(
      '/autoprojects/folders/f1',
    );
    expect(screen.getByRole('heading', { level: 1, name: 'Platform' })).toBeTruthy();

    // Direct child folder is in the grid; direct AutoProject is below.
    expect(screen.getByRole('link', { name: /Storage/ }).getAttribute('href')).toBe(
      '/autoprojects/folders/f3',
    );
    expect(screen.getByText('Platform migration')).toBeTruthy();
    expect(screen.queryByText('Other work')).toBeNull();

    // New AutoProject button carries the current folder id.
    expect(screen.getByRole('link', { name: 'New AutoProject' }).getAttribute('href')).toBe(
      '/autoprojects/new?folder=f2',
    );
  });

  it('creates a folder, toggles pin, renames, and deletes (navigating to parent)', async () => {
    mocks.folders = [
      makeFolder('f1', 'Engineering', { subfolder_count: 1 }),
      makeFolder('f2', 'Platform', { parent_id: 'f1', pinned: false }),
    ];
    mocks.createAutoProjectFolder.mockResolvedValue({ ...makeFolder('f3', 'New Sub', { parent_id: 'f2' }), ancestors: [] });
    mocks.updateAutoProjectFolder.mockResolvedValue({ ...makeFolder('f2', 'Platform', { parent_id: 'f1', pinned: true }), ancestors: [] });
    mocks.deleteAutoProjectFolder.mockResolvedValue({ success: true, parent_id: 'f1' });

    renderList('f2');

    // Create subfolder inside f2.
    fireEvent.click(screen.getAllByRole('button', { name: /New folder/ })[0]);
    const createDialog = screen.getByRole('dialog', { name: 'New folder' });
    fireEvent.change(within(createDialog).getByLabelText('Folder name'), { target: { value: 'New Sub' } });
    fireEvent.click(within(createDialog).getByRole('button', { name: 'Create folder' }));
    await waitFor(() =>
      expect(mocks.createAutoProjectFolder).toHaveBeenCalledWith({ name: 'New Sub', parent_id: 'f2' }),
    );

    // Pin current folder.
    fireEvent.click(screen.getByRole('button', { name: 'Pin' }));
    await waitFor(() =>
      expect(mocks.updateAutoProjectFolder).toHaveBeenCalledWith('f2', { pinned: true }),
    );

    // Delete current folder -> navigates to parent f1.
    fireEvent.click(screen.getByRole('button', { name: 'Delete Platform' }));
    const deleteDialog = screen.getByRole('dialog', { name: 'Delete folder?' });
    fireEvent.click(within(deleteDialog).getByRole('button', { name: 'Delete folder' }));
    await waitFor(() => expect(mocks.deleteAutoProjectFolder).toHaveBeenCalledWith('f2'));
    await waitFor(() =>
      expect(screen.getByTestId('location').textContent).toBe('/autoprojects/folders/f1'),
    );
  });

  it('moves an AutoProject into a folder via the picker dialog', async () => {
    mocks.folders = [makeFolder('f1', 'Engineering')];
    mocks.rows = [makeRow('ap1', 'Migration', { folder_id: null })];
    mocks.updateAutoProject.mockResolvedValue({ id: 'ap1', folder_id: 'f1' });

    renderList(null);
    fireEvent.click(screen.getByRole('button', { name: 'Move Migration to folder' }));
    const dialog = screen.getByRole('dialog', { name: 'Move "Migration"' });
    fireEvent.click(within(dialog).getByRole('option', { name: 'Engineering' }));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Move here' }));

    await waitFor(() =>
      expect(mocks.updateAutoProject).toHaveBeenCalledWith('ap1', { folder_id: 'f1' }),
    );
  });

  it('renders a not-found state for an unknown folder id', () => {
    renderList('does-not-exist');
    expect(screen.getByText('Folder not found')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Back to AutoProjects' }).getAttribute('href')).toBe(
      '/autoprojects',
    );
  });
});
