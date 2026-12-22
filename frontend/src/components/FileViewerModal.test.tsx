// FileViewerModal reads from its file space: a project source fetches text
// content, images and Save to Drive through the project routes, while the
// legacy `conversationId` prop keeps the conversation routes. A video is
// streamed by the <video> element itself, never fetched.
import { StrictMode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { FileViewerModal } from './FileViewerModal';

// pdf.js needs browser canvas APIs jsdom lacks.
vi.mock('./PdfViewer', () => ({ PdfViewer: () => null }));

const ORIGIN = window.location.origin;
let fetchMock: ReturnType<typeof vi.fn>;
let originalCreateObjectURL: typeof URL.createObjectURL;

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
}

const fetchedUrls = () => fetchMock.mock.calls.map(([url]) => String(url));

beforeEach(() => {
  fetchMock = vi.fn(async (url: string) => {
    if (String(url).includes('/files/content')) {
      return jsonResponse({ name: 'notes.md', path: '/notes.md', content: '# Notes', size: 7 });
    }
    if (String(url).includes('/files/save-to-drive')) {
      return jsonResponse({ id: 'g1', name: 'notes', url: 'https://docs.example/g1' });
    }
    return new Response(new Blob(['img']));
  });
  vi.stubGlobal('fetch', fetchMock);
  originalCreateObjectURL = URL.createObjectURL;
  URL.createObjectURL = vi.fn(() => 'blob:img');
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  URL.createObjectURL = originalCreateObjectURL;
});

const noop = () => {};

describe('FileViewerModal with a project source', () => {
  it('loads text content and saves to Drive through the project routes', async () => {
    render(
      <FileViewerModal
        isOpen
        source={{ kind: 'project', id: 'p1' }}
        filePath="/notes.md"
        fileName="notes.md"
        onClose={noop}
        onDownload={noop}
      />,
    );
    await screen.findByRole('heading', { name: 'Notes' });
    expect(fetchedUrls()).toEqual([`${ORIGIN}/app/api/projects/p1/files/content?path=%2Fnotes.md`]);

    fireEvent.click(screen.getByRole('button', { name: 'Save to Drive' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByText('Saved successfully!');
    const [url, init] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(url).toBe(`${ORIGIN}/app/api/projects/p1/files/save-to-drive`);
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({ path: '/notes.md', title: 'notes' });
  });

  it('fetches an image from the project download route', async () => {
    render(
      <FileViewerModal
        isOpen
        source={{ kind: 'project', id: 'p1' }}
        filePath="/charts/a.png"
        fileName="a.png"
        isImage
        onClose={noop}
        onDownload={noop}
      />,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(fetchedUrls()).toEqual(['/app/api/projects/p1/files/download?path=%2Fcharts%2Fa.png']);
  });
});

describe('FileViewerModal with a conversationId', () => {
  it('keeps the conversation routes', async () => {
    render(
      <FileViewerModal
        isOpen
        conversationId="c1"
        filePath="/charts/a.png"
        fileName="a.png"
        isImage
        onClose={noop}
        onDownload={noop}
      />,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(fetchedUrls()).toEqual(['/app/api/conversations/c1/files/download?path=%2Fcharts%2Fa.png']);
  });
});

describe('FileViewerModal with a video', () => {
  const CLIP_URL = '/app/api/projects/p1/files/download?path=%2Fout%2Fclip.mp4';
  let pause: ReturnType<typeof vi.spyOn>;
  let load: ReturnType<typeof vi.spyOn>;
  let play: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    // jsdom implements none of these.
    pause = vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
    load = vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
    play = vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const viewer = (path = '/out/clip.mp4', props: { isOpen?: boolean; onDownload?: () => void } = {}) => (
    <FileViewerModal
      isOpen={props.isOpen ?? true}
      source={{ kind: 'project', id: 'p1' }}
      filePath={path}
      fileName={path.split('/').pop()!}
      isVideo
      onClose={noop}
      onDownload={props.onDownload ?? noop}
    />
  );
  const video = () => document.querySelector('video') as HTMLVideoElement;

  function setMedia(el: HTMLVideoElement, values: Record<string, unknown>) {
    for (const [name, value] of Object.entries(values)) {
      Object.defineProperty(el, name, { configurable: true, value });
    }
  }

  it('streams the download URL without fetching or autoplaying it', () => {
    render(<StrictMode>{viewer()}</StrictMode>);
    const el = video();
    expect(el.getAttribute('src')).toBe(CLIP_URL);
    expect(el.controls).toBe(true);
    expect(el.hasAttribute('playsinline')).toBe(true);
    expect(el.getAttribute('preload')).toBe('metadata');
    expect(el.autoplay).toBe(false);
    expect(play).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('shows dimensions and duration once known', () => {
    render(viewer());
    expect(screen.getByRole('status').textContent).toBe('Loading...');
    setMedia(video(), { videoWidth: 1080, videoHeight: 1920, duration: 75.2 });
    fireEvent.loadedMetadata(video());
    expect(screen.getByText('1080 \u00d7 1920 \u00b7 1:15')).toBeTruthy();
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('leaves out a duration the browser does not know', () => {
    render(viewer('/out/clip.webm'));
    setMedia(video(), { videoWidth: 640, videoHeight: 360, duration: Infinity });
    fireEvent.loadedMetadata(video());
    expect(screen.getByText('640 \u00d7 360')).toBeTruthy();
  });

  it('stops saying "Loading" when the browser defers loading until play', () => {
    render(viewer());
    fireEvent.suspend(video());
    expect(screen.queryByRole('status')).toBeNull();
    expect(video()).toBeTruthy();
  });

  it('replaces a video that fails with an error pointing at Download, until another file opens', () => {
    const onDownload = vi.fn();
    const { rerender } = render(viewer('/out/clip.mp4', { onDownload }));
    fireEvent.error(video());
    expect(screen.getByText(/can't be played here/)).toBeTruthy();
    expect(video()).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Download file' }));
    expect(onDownload).toHaveBeenCalledTimes(1);

    rerender(viewer('/out/other.mp4', { onDownload }));
    expect(screen.queryByText(/can't be played here/)).toBeNull();
    expect(video().getAttribute('src')).toContain('other.mp4');
  });

  it('tells a dropped connection from an unplayable file', () => {
    render(viewer());
    setMedia(video(), { error: { code: 2 } });
    fireEvent.error(video());
    expect(screen.getByText(/connection was lost/)).toBeTruthy();
  });

  it('stops the old video and forgets its metadata when the file changes', () => {
    const { rerender } = render(viewer());
    const first = video();
    setMedia(first, { videoWidth: 1920, videoHeight: 1080, duration: 5 });
    fireEvent.loadedMetadata(first);
    rerender(viewer('/out/other.mp4'));
    expect(pause.mock.contexts).toEqual([first]);
    expect(first.hasAttribute('src')).toBe(false);
    expect(load.mock.contexts).toEqual([first]);
    expect(screen.queryByText(/1920/)).toBeNull();
  });

  it('stops playback when the modal closes', () => {
    const { rerender } = render(viewer());
    const el = video();
    rerender(viewer('/out/clip.mp4', { isOpen: false }));
    expect(video()).toBeNull();
    expect(pause.mock.contexts).toEqual([el]);
    expect(el.hasAttribute('src')).toBe(false);
  });
});
