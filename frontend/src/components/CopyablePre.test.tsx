// CopyablePre via markdownComponents: hover copy button on markdown <pre>
// blocks, plain-text extraction across highlighted spans, single trailing
// newline stripping, copied confirmation timer, and non-HTTPS clipboard
// fallbacks.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import ReactMarkdown from 'react-markdown';
import { RichMarkdown } from './RichMarkdown';
import { CopyablePre, markdownComponents } from './Message';

const originalClipboard = navigator.clipboard;
const originalExecCommand = document.execCommand;

function setClipboard(value: Clipboard | undefined) {
  Object.defineProperty(navigator, 'clipboard', {
    value,
    configurable: true,
  });
}

describe('CopyablePre', () => {
  beforeEach(() => {
    setClipboard(originalClipboard);
    document.execCommand = originalExecCommand;
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    setClipboard(originalClipboard);
    document.execCommand = originalExecCommand;
  });

  it('wraps markdown fenced code blocks and copies text without the trailing CommonMark newline', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText } as unknown as Clipboard);

    const { container } = render(
      <ReactMarkdown components={markdownComponents}>
        {'```bash\n  echo "hello"\n\n  echo "world"\n```'}
      </ReactMarkdown>,
    );

    const wrapper = container.querySelector('.pre-copy-wrapper');
    expect(wrapper).not.toBeNull();
    const pre = wrapper?.querySelector('pre');
    expect(pre).not.toBeNull();
    // react-markdown passes an AST `node` prop; CopyablePre must not leak it to the DOM.
    expect(pre?.hasAttribute('node')).toBe(false);

    const btn = screen.getByRole('button', { name: 'Copy to clipboard' });
    fireEvent.click(btn);

    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith('  echo "hello"\n\n  echo "world"');
    });
    expect(btn.classList.contains('copied')).toBe(true);
    expect(btn.getAttribute('title')).toBe('Copied!');
    expect(btn.getAttribute('aria-label')).toBe('Copied!');
  });

  it('copies syntax-highlighted code rendered through RichMarkdown as plain text', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText } as unknown as Clipboard);

    const { container } = render(
      <RichMarkdown components={markdownComponents}>
        {'```python\ndef greet(name):\n    return f"hi {name}"\n```'}
      </RichMarkdown>,
    );

    await waitFor(
      () => expect(container.querySelector('.hljs-keyword')?.textContent).toBe('def'),
      { timeout: 10_000 },
    );

    fireEvent.click(screen.getByRole('button', { name: 'Copy to clipboard' }));

    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith('def greet(name):\n    return f"hi {name}"');
    });
  });

  it('wraps indented code blocks as well as fenced blocks', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText } as unknown as Clipboard);

    render(
      <ReactMarkdown components={markdownComponents}>
        {'    line 1\n    line 2'}
      </ReactMarkdown>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Copy to clipboard' }));

    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith('line 1\nline 2');
    });
  });

  it('resets the copied state after 2 seconds', async () => {
    vi.useFakeTimers();
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText } as unknown as Clipboard);

    render(<CopyablePre><code>{'hello\n'}</code></CopyablePre>);
    const btn = screen.getByRole('button', { name: 'Copy to clipboard' });

    await act(async () => {
      fireEvent.click(btn);
      await Promise.resolve();
    });

    expect(btn.classList.contains('copied')).toBe(true);

    act(() => {
      vi.advanceTimersByTime(2000);
    });

    expect(btn.classList.contains('copied')).toBe(false);
    expect(btn.getAttribute('aria-label')).toBe('Copy to clipboard');
  });

  it('falls back to execCommand when navigator.clipboard is unavailable', async () => {
    setClipboard(undefined);
    const execCommand = vi.fn().mockReturnValue(true);
    document.execCommand = execCommand;

    render(<CopyablePre><code>{'plain http text\n'}</code></CopyablePre>);
    const btn = screen.getByRole('button', { name: 'Copy to clipboard' });

    fireEvent.click(btn);

    await waitFor(() => {
      expect(execCommand).toHaveBeenCalledWith('copy');
      expect(btn.classList.contains('copied')).toBe(true);
    });
  });

  it('selects the pre contents for manual copy when all clipboard APIs fail', async () => {
    setClipboard(undefined);
    document.execCommand = vi.fn().mockReturnValue(false);
    const selectAllChildren = vi.fn();
    const getSelectionSpy = vi.spyOn(window, 'getSelection').mockReturnValue({
      selectAllChildren,
    } as unknown as Selection);

    const { container } = render(<CopyablePre><code>{'fallback text'}</code></CopyablePre>);
    const btn = screen.getByRole('button', { name: 'Copy to clipboard' });

    fireEvent.click(btn);

    await waitFor(() => {
      expect(selectAllChildren).toHaveBeenCalledWith(container.querySelector('code'));
    });
    expect(btn.classList.contains('copied')).toBe(false);
    getSelectionSpy.mockRestore();
  });
});
