// FileBrowser per file space: the card title, which routes it calls
// (conversation vs project), the per-source file_list_changed filter, the
// per-source navigation/dotfile state, the rowActions extension point, and
// the compact variant used by the AutoProject page's files card.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { FileEntry } from '../api/types';
import type { FileSource } from '../api/fileApi';
import { FileBrowserStateProvider } from '../contexts/FileBrowserStateContext';
import { DownloadWarningProvider } from '../contexts/DownloadWarningContext';
import { FileBrowser, fileListEventMatchesSource, isVideoFile, isViewableFile } from './FileBrowser';

const mocks = vi.hoisted(() => ({
  listFiles: vi.fn(),
  uploadFiles: vi.fn(),
  deleteFile: vi.fn(),
  getFileInfo: vi.fn(),
  downloadFile: vi.fn(),
  downloadFolder: vi.fn(),
  saveBlobToDisk: vi.fn(),
  globalHandlers: new Set<(event: Record<string, unknown>) => void>(),
  reconnectHandlers: new Set<() => void>(),
}));

vi.mock('../api/fileApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/fileApi')>();
  return {
    ...actual,
    listFiles: mocks.listFiles,
    uploadFiles: mocks.uploadFiles,
    deleteFile: mocks.deleteFile,
    getFileInfo: mocks.getFileInfo,
    downloadFile: mocks.downloadFile,
    downloadFolder: mocks.downloadFolder,
    saveBlobToDisk: mocks.saveBlobToDisk,
  };
});

vi.mock('../services/PersistentWebSocket', () => ({
  persistentWebSocket: {
    onGlobalEvent: (handler: (event: Record<string, unknown>) => void) => {
      mocks.globalHandlers.add(handler);
      return () => mocks.globalHandlers.delete(handler);
    },
    onReconnect: (handler: () => void) => {
      mocks.reconnectHandlers.add(handler);
      return () => mocks.reconnectHandlers.delete(handler);
    },
  },
}));

// The real modal is not under test; a stub (loaded through
// LazyFileViewerModal's dynamic import) records its source.
vi.mock('./FileViewerModal', () => ({
  FileViewerModal: (props: { source?: FileSource; filePath: string; isVideo?: boolean }) => (
    <div data-testid="file-viewer" data-video={String(!!props.isVideo)}>{props.source?.kind}:{props.source?.id}|{props.filePath}</div>
  ),
}));

const CHAT: FileSource = { kind: 'conversation', id: 'c1' };
const PROJECT: FileSource = { kind: 'project', id: 'p1' };
const AUTOPROJECT: FileSource = { kind: 'autoproject', id: 'ap1' };

const entry = (name: string, type: 'file' | 'folder' = 'file'): FileEntry => ({
  name, type, size: type === 'file' ? 10 : null, lastModified: '2026-10-01T00:00:00Z',
});

/** listFiles answers per (space, path). */
function serveListing(listings: Record<string, FileEntry[]>) {
  mocks.listFiles.mockImplementation(async (source: FileSource, path: string) => {
    const currentPath = path || '/';
    return {
      currentPath,
      files: listings[`${source.kind}:${source.id}:${currentPath}`] ?? [],
      canGoUp: currentPath !== '/',
    };
  });
}

function emit(event: Record<string, unknown>) {
  act(() => {
    for (const handler of [...mocks.globalHandlers]) handler(event);
  });
}

function renderCards(ui: React.ReactElement) {
  return render(
    <DownloadWarningProvider>
      <FileBrowserStateProvider>{ui}</FileBrowserStateProvider>
    </DownloadWarningProvider>,
  );
}

/** The card element whose heading is `title`. */
function card(title: string): HTMLElement {
  return screen.getByRole('heading', { name: title }).closest('.file-browser') as HTMLElement;
}

beforeEach(() => {
  serveListing({});
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  mocks.listFiles.mockReset();
  mocks.uploadFiles.mockReset();
  mocks.deleteFile.mockReset();
  mocks.getFileInfo.mockReset();
  mocks.downloadFile.mockReset();
  mocks.downloadFolder.mockReset();
  mocks.saveBlobToDisk.mockReset();
  mocks.globalHandlers.clear();
  mocks.reconnectHandlers.clear();
});

describe('FileBrowser source', () => {
  it('titles a conversation card "Chat Files" and lists via the conversation source', async () => {
    renderCards(<FileBrowser source={CHAT} />);
    expect(screen.getByRole('heading', { name: 'Chat Files' })).toBeTruthy();
    await waitFor(() => expect(mocks.listFiles).toHaveBeenCalledWith(CHAT, '/'));
  });

  it('titles a project card "Project Files" and lists via the project source', async () => {
    renderCards(<FileBrowser source={PROJECT} />);
    expect(screen.getByRole('heading', { name: 'Project Files' })).toBeTruthy();
    await waitFor(() => expect(mocks.listFiles).toHaveBeenCalledWith(PROJECT, '/'));
    expect(mocks.listFiles.mock.calls.every(([s]) => (s as FileSource).kind === 'project')).toBe(true);
    expect(await screen.findByText(/Shared by every chat in this project; chats reach these files as proj:\/\/ paths/)).toBeTruthy();
  });

  it('renders the no-conversation empty state for a null source without fetching', () => {
    renderCards(<FileBrowser source={null} />);
    expect(screen.getByText('Select a conversation to browse files')).toBeTruthy();
    expect(mocks.listFiles).not.toHaveBeenCalled();
  });

  it('uploads and deletes through the card\'s own source', async () => {
    serveListing({ 'project:p1:/': [entry('a.txt')] });
    mocks.uploadFiles.mockResolvedValue({ uploadedFiles: [], errors: [] });
    mocks.deleteFile.mockResolvedValue({ name: 'a.txt', type: 'file', deletedCount: 1 });
    vi.spyOn(window, 'confirm').mockReturnValue(true);

    const { container } = renderCards(<FileBrowser source={PROJECT} />);
    await screen.findByText('a.txt');

    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(['x'], 'up.txt');
    fireEvent.change(input, { target: { files: [file] } });
    await waitFor(() => expect(mocks.uploadFiles).toHaveBeenCalled());
    expect(mocks.uploadFiles.mock.calls[0][0]).toEqual(PROJECT);

    fireEvent.click(screen.getByTitle('More options'));
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(mocks.deleteFile).toHaveBeenCalledWith(PROJECT, '/a.txt'));
  });

  it('opens the viewer on the card\'s source', async () => {
    serveListing({ 'project:p1:/': [entry('notes.md')] });
    renderCards(<FileBrowser source={PROJECT} />);
    fireEvent.click(await screen.findByText('notes.md'));
    expect((await screen.findByTestId('file-viewer')).textContent).toBe('project:p1|/notes.md');
  });

  it.each(['clip.mp4', 'CLIP.WEBM'])('opens %s in the viewer as a video', async (name) => {
    serveListing({ 'project:p1:/': [entry(name)] });
    renderCards(<FileBrowser source={PROJECT} />);
    fireEvent.click(await screen.findByText(name));
    const viewer = await screen.findByTestId('file-viewer');
    expect(viewer.textContent).toBe(`project:p1|/${name}`);
    expect(viewer.dataset.video).toBe('true');
  });
});

describe('isVideoFile', () => {
  it('covers the types the download route serves as video, all viewable', () => {
    for (const name of ['clip.mp4', 'a.b.webm', 'CLIP.MP4']) {
      expect(isVideoFile(name)).toBe(true);
      expect(isViewableFile(name)).toBe(true);
    }
    for (const name of ['clip.mov', 'clip.avi', 'mp4']) {
      expect(isVideoFile(name)).toBe(false);
      expect(isViewableFile(name)).toBe(false);
    }
    expect(isVideoFile('report.pdf')).toBe(false);
  });
});

describe('file_list_changed filter', () => {
  it('maps conversation-scope events to the Chat Files card and project-scope events to Project Files', () => {
    const conv = { type: 'file_list_changed', scope: 'conversation', conversation_id: 'c1', project_id: 'p1' };
    const proj = { type: 'file_list_changed', scope: 'project', conversation_id: null, project_id: 'p1' };
    expect(fileListEventMatchesSource(conv, CHAT)).toBe(true);
    expect(fileListEventMatchesSource(conv, PROJECT)).toBe(false);
    expect(fileListEventMatchesSource(proj, PROJECT)).toBe(true);
    expect(fileListEventMatchesSource(proj, CHAT)).toBe(false);
    expect(fileListEventMatchesSource({ ...conv, conversation_id: 'c2' }, CHAT)).toBe(false);
    expect(fileListEventMatchesSource({ ...proj, project_id: 'p2' }, PROJECT)).toBe(false);
  });

  it('maps autoproject-scope events to the AutoProject files card only', () => {
    const ap = { type: 'file_list_changed', scope: 'autoproject', autoproject_id: 'ap1', conversation_id: null };
    expect(fileListEventMatchesSource(ap, AUTOPROJECT)).toBe(true);
    expect(fileListEventMatchesSource({ ...ap, autoproject_id: 'ap2' }, AUTOPROJECT)).toBe(false);
    expect(fileListEventMatchesSource(ap, CHAT)).toBe(false);
    expect(fileListEventMatchesSource(ap, PROJECT)).toBe(false);
    // A conversation event carrying the same id is not an AutoProject event.
    expect(fileListEventMatchesSource({ ...ap, scope: 'conversation' }, AUTOPROJECT)).toBe(false);
  });

  it('refreshes after a socket reconnect (events published while down are lost)', async () => {
    renderCards(<FileBrowser source={AUTOPROJECT} compact />);
    await waitFor(() => expect(mocks.listFiles).toHaveBeenCalledTimes(1));
    expect(mocks.reconnectHandlers.size).toBe(1);

    vi.useFakeTimers();
    act(() => {
      for (const handler of [...mocks.reconnectHandlers]) handler();
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(mocks.listFiles).toHaveBeenCalledTimes(2);
    expect(mocks.listFiles).toHaveBeenLastCalledWith(AUTOPROJECT, '/');
  });

  it('refreshes only the card whose space changed', async () => {
    renderCards(
      <>
        <FileBrowser source={CHAT} />
        <FileBrowser source={PROJECT} />
      </>,
    );
    await waitFor(() => expect(mocks.listFiles).toHaveBeenCalledTimes(2));
    const callsFor = (kind: string) =>
      mocks.listFiles.mock.calls.filter(([s]) => (s as FileSource).kind === kind).length;

    vi.useFakeTimers();
    // Mismatched ids and unrelated events: no refetch.
    emit({ type: 'file_list_changed', scope: 'conversation', conversation_id: 'other', project_id: 'p1' });
    emit({ type: 'file_list_changed', scope: 'project', conversation_id: null, project_id: 'other' });
    emit({ type: 'conversation_list_changed', scope: 'project', project_id: 'p1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(callsFor('conversation')).toBe(1);
    expect(callsFor('project')).toBe(1);

    emit({ type: 'file_list_changed', scope: 'conversation', conversation_id: 'c1', project_id: 'p1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(callsFor('conversation')).toBe(2);
    expect(callsFor('project')).toBe(1);

    emit({ type: 'file_list_changed', scope: 'project', conversation_id: null, project_id: 'p1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(callsFor('conversation')).toBe(2);
    expect(callsFor('project')).toBe(2);
  });
});

describe('per-source state', () => {
  it('keeps independent paths and dotfile toggles for two sources', async () => {
    serveListing({
      'conversation:c1:/': [entry('reports', 'folder'), entry('.hidden-chat')],
      'conversation:c1:/reports': [entry('q3.csv')],
      'project:p1:/': [entry('shared.md'), entry('.hidden-proj')],
    });
    renderCards(
      <>
        <FileBrowser source={CHAT} />
        <FileBrowser source={PROJECT} />
      </>,
    );
    const chat = card('Chat Files');
    const project = card('Project Files');

    fireEvent.click(await within(chat).findByText('reports'));
    await within(chat).findByText('q3.csv');
    expect(within(chat).getByTitle('/reports')).toBeTruthy();
    expect(within(project).getByTitle('/')).toBeTruthy();
    expect(within(project).getByText('shared.md')).toBeTruthy();

    expect(within(project).queryByText('.hidden-proj')).toBeNull();
    fireEvent.click(within(project).getByTitle('Show hidden files'));
    expect(within(project).getByText('.hidden-proj')).toBeTruthy();
    expect(within(chat).getByTitle('Show hidden files')).toBeTruthy();
  });
});

describe('rowActions extension point', () => {
  it('renders host actions between Download and Delete with the row context', async () => {
    serveListing({ 'conversation:c1:/': [entry('a.csv')] });
    const onSelect = vi.fn();
    const rowActions = vi.fn(() => [{ key: 'copy', label: 'Copy to project', onSelect }]);
    renderCards(<FileBrowser source={CHAT} rowActions={rowActions} />);

    fireEvent.click(await screen.findByTitle('More options'));
    const labels = screen.getAllByRole('button').map((b) => b.textContent);
    expect(labels.indexOf('Copy to project')).toBeGreaterThan(labels.indexOf('Download'));
    expect(labels.indexOf('Copy to project')).toBeLessThan(labels.indexOf('Delete'));
    expect(rowActions).toHaveBeenCalledWith({ entry: entry('a.csv'), path: '/a.csv', source: CHAT, showHidden: false });

    fireEvent.click(screen.getByRole('button', { name: 'Copy to project' }));
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('button', { name: 'Copy to project' })).toBeNull();
  });
});

describe('source switch race', () => {
  it('never shows a stale listing that resolves after the switch', async () => {
    let resolveC1: (value: unknown) => void = () => {};
    mocks.listFiles.mockImplementation((source: FileSource) => {
      if (source.id === 'c1') {
        return new Promise((resolve) => { resolveC1 = resolve; });
      }
      return Promise.resolve({ currentPath: '/', files: [entry('c2-file.txt')], canGoUp: false });
    });

    const ui = (source: FileSource) => (
      <DownloadWarningProvider>
        <FileBrowserStateProvider><FileBrowser source={source} /></FileBrowserStateProvider>
      </DownloadWarningProvider>
    );
    const { rerender } = render(ui(CHAT));
    await waitFor(() => expect(mocks.listFiles).toHaveBeenCalledWith(CHAT, '/'));

    const c2: FileSource = { kind: 'conversation', id: 'c2' };
    rerender(ui(c2));
    await screen.findByText('c2-file.txt');

    await act(async () => {
      resolveC1({ currentPath: '/', files: [entry('c1-stale.txt')], canGoUp: false });
    });
    expect(screen.queryByText('c1-stale.txt')).toBeNull();
    expect(screen.getByText('c2-file.txt')).toBeTruthy();
  });
});

describe('project-card downloads', () => {
  const warning = () => screen.queryByRole('dialog', { name: 'This download may carry hidden data' });

  it('shows the hidden-data warning before downloading a file from the project source', async () => {
    serveListing({ 'project:p1:/': [entry('report.html')] });
    mocks.downloadFile.mockResolvedValue({ url: 'blob:x', filename: 'report.html' });
    renderCards(<FileBrowser source={PROJECT} />);

    fireEvent.click(await screen.findByTitle('More options'));
    fireEvent.click(screen.getByRole('button', { name: 'Download' }));
    await waitFor(() => expect(warning()).toBeTruthy());
    expect(mocks.downloadFile).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Acknowledge and Download' }));
    await waitFor(() => expect(mocks.downloadFile).toHaveBeenCalledWith(PROJECT, '/report.html', 'original'));
    expect(mocks.saveBlobToDisk).toHaveBeenCalledWith({ url: 'blob:x', filename: 'report.html' });
  });

  it('shows the warning before zipping a project folder, and Cancel downloads nothing', async () => {
    serveListing({ 'project:p1:/': [entry('out', 'folder')] });
    mocks.downloadFolder.mockResolvedValue({ url: 'blob:z', filename: 'out.zip' });
    renderCards(<FileBrowser source={PROJECT} />);

    fireEvent.click(await screen.findByTitle('More options'));
    fireEvent.click(screen.getByRole('button', { name: 'Download as Zip' }));
    await waitFor(() => expect(warning()).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(warning()).toBeNull());
    expect(mocks.downloadFolder).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTitle('More options'));
    fireEvent.click(screen.getByRole('button', { name: 'Download as Zip' }));
    await waitFor(() => expect(warning()).toBeTruthy());
    expect(mocks.downloadFolder).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Acknowledge and Download' }));
    await waitFor(() => expect(mocks.downloadFolder).toHaveBeenCalledWith(PROJECT, '/out'));
  });
});

describe('host notice', () => {
  it('renders the notice with its tone and a dismiss button', async () => {
    serveListing({ 'conversation:c1:/': [entry('a.csv')] });
    const onDismiss = vi.fn();
    renderCards(
      <FileBrowser
        source={CHAT}
        notice={{ message: 'Could not copy "a.csv" to Project Files: nope', tone: 'error' }}
        onDismissNotice={onDismiss}
      />,
    );
    const notice = await screen.findByRole('alert');
    expect(notice.className).toContain('file-browser-notice-error');
    expect(notice.textContent).toContain('Could not copy "a.csv" to Project Files: nope');
    fireEvent.click(within(notice).getByRole('button', { name: 'Dismiss' }));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });
});

describe('compact variant', () => {
  it('has icon Upload and New folder buttons, no card heading and no full-width button row', async () => {
    serveListing({ 'autoproject:ap1:/': [entry('plan.md')] });
    const { container } = renderCards(
      <FileBrowser source={AUTOPROJECT} compact toolbarLead={<span>AutoProject files · 1</span>} />,
    );
    await screen.findByText('plan.md');
    expect(screen.queryByRole('heading')).toBeNull();
    expect(screen.getByText('AutoProject files · 1')).toBeTruthy();
    const upload = screen.getByRole('button', { name: 'Upload files' });
    const newFolder = screen.getByRole('button', { name: 'New folder' });
    expect(upload.textContent).toBe('');
    expect(newFolder.textContent).toBe('');
    expect(container.querySelector('.file-browser-actions')).toBeNull();
    // At the root: no Back / Forward / Up.
    expect(screen.queryByTitle('Up one level')).toBeNull();
    expect(screen.queryByTitle('Back')).toBeNull();

    const click = vi.spyOn(HTMLInputElement.prototype, 'click').mockImplementation(() => {});
    fireEvent.click(upload);
    expect(click).toHaveBeenCalledTimes(1);
    click.mockRestore();
  });

  it('shows Up and the path inside a folder', async () => {
    serveListing({ 'autoproject:ap1:/': [entry('out', 'folder')], 'autoproject:ap1:/out': [entry('a.csv')] });
    renderCards(<FileBrowser source={AUTOPROJECT} compact />);
    fireEvent.click(await screen.findByText('out'));
    await screen.findByText('a.csv');
    expect(screen.getByTitle('/out').textContent).toBe('/out');
    fireEvent.click(screen.getByRole('button', { name: 'Up one level' }));
    await screen.findByText('out');
  });

  it('has a one-line empty state with an upload button', async () => {
    renderCards(<FileBrowser source={AUTOPROJECT} compact />);
    const emptyState = await screen.findByText(/No files yet\. Drop files here or/);
    expect(within(emptyState).getByRole('button', { name: 'upload' })).toBeTruthy();
    expect(screen.queryByText(/autoproject:\/\/ paths/)).toBeNull();
  });

  it('leaves the default card unchanged: heading, button row, multi-line empty state', async () => {
    const { container } = renderCards(<FileBrowser source={AUTOPROJECT} />);
    expect(screen.getByRole('heading', { name: 'AutoProject files' })).toBeTruthy();
    expect(container.querySelector('.file-browser-actions')).not.toBeNull();
    expect(screen.getByRole('button', { name: 'Upload Files' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'New Folder' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'New folder' })).toBeNull();
    expect(await screen.findByText(/Shared across the updates of this AutoProject, as autoproject:\/\/ paths/)).toBeTruthy();
    expect(screen.getByText('No files yet')).toBeTruthy();
  });
});
