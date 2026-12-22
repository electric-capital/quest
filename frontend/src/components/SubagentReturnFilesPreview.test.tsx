// Preview on a returned file opens the viewer with the flag for its type.
import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { SubagentReturnFilesPreview } from './SubagentReturnFilesPreview';

vi.mock('../hooks/useWorkspaceDownload', () => ({ useWorkspaceDownload: () => vi.fn() }));
vi.mock('./FileViewerModal', () => ({
  FileViewerModal: (props: { conversationId: string; filePath: string; isVideo?: boolean }) => (
    <div data-testid="file-viewer">{props.conversationId}|{props.filePath}|{String(props.isVideo)}</div>
  ),
}));

afterEach(cleanup);

it.each([
  ['clip.webm', true],
  ['report.pdf', false],
])('previews %s with isVideo=%s', async (name, isVideo) => {
  render(<SubagentReturnFilesPreview conversationId="c1" files={[{ name, path: name, size_bytes: 10 }]} />);
  fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
  expect((await screen.findByTestId('file-viewer')).textContent).toBe(`c1|${name}|${isVideo}`);
});
