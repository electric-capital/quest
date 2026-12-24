// SaveToDriveDialog: pre-filled title, validation, Enter submit, Escape
// isolation (capture-phase stopPropagation so a parent ModalShell stays open),
// in-flight lock, error rendering, optional note, and Google Docs success link.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { SaveToDriveDialog } from './SaveToDriveDialog';

afterEach(() => {
  cleanup();
});

describe('SaveToDriveDialog', () => {
  it('renders pre-filled document name, submits trimmed value, and shows Open in Google Docs link', async () => {
    const onSave = vi.fn().mockResolvedValue({
      id: 'g1',
      name: 'Q4 Plan',
      url: 'https://docs.google.com/document/d/g1/edit',
    });
    const onClose = vi.fn();

    render(
      <SaveToDriveDialog
        isOpen
        defaultName="Roadmap"
        onSave={onSave}
        onClose={onClose}
      />,
    );

    const input = screen.getByLabelText('Document name') as HTMLInputElement;
    expect(input.value).toBe('Roadmap');

    fireEvent.change(input, { target: { value: '  Q4 Plan  ' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    });

    expect(onSave).toHaveBeenCalledWith('Q4 Plan');
    expect(screen.getByText('Saved successfully!')).toBeTruthy();
    const link = screen.getByRole('link', { name: 'Open in Google Docs' });
    expect(link.getAttribute('href')).toBe('https://docs.google.com/document/d/g1/edit');
    expect(link.getAttribute('target')).toBe('_blank');

    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('rejects an empty document name without calling onSave', async () => {
    const onSave = vi.fn();
    render(
      <SaveToDriveDialog isOpen defaultName="Roadmap" onSave={onSave} onClose={vi.fn()} />,
    );

    const input = screen.getByLabelText('Document name');
    fireEvent.change(input, { target: { value: '   ' } });
    fireEvent.keyDown(input, { key: 'Enter' });

    expect(onSave).not.toHaveBeenCalled();
    expect(screen.getByRole('alert').textContent).toBe('Document name cannot be empty');
  });

  it('shows errors and optional note, and resets state on reopen', async () => {
    const onSave = vi.fn().mockRejectedValueOnce(new Error('Google services authorization required.'));
    const { rerender } = render(
      <SaveToDriveDialog
        isOpen
        defaultName="Doc A"
        note="Embedded images are not included when saving to Google Docs."
        onSave={onSave}
        onClose={vi.fn()}
      />,
    );

    expect(
      screen.getByText('Embedded images are not included when saving to Google Docs.'),
    ).toBeTruthy();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    });
    expect(screen.getByRole('alert').textContent).toBe('Google services authorization required.');

    rerender(
      <SaveToDriveDialog
        isOpen={false}
        defaultName="Doc A"
        onSave={onSave}
        onClose={vi.fn()}
      />,
    );
    rerender(
      <SaveToDriveDialog
        isOpen
        defaultName="Doc B"
        onSave={onSave}
        onClose={vi.fn()}
      />,
    );
    expect((screen.getByLabelText('Document name') as HTMLInputElement).value).toBe('Doc B');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('stops Escape propagation so an underlying modal stays open, and blocks close while saving', async () => {
    let resolveSave!: (value: { id: string; name: string; url: string }) => void;
    const onSave = vi.fn(
      () =>
        new Promise<{ id: string; name: string; url: string }>((resolve) => {
          resolveSave = resolve;
        }),
    );
    const onClose = vi.fn();
    const parentBubbleEscape = vi.fn();
    document.addEventListener('keydown', parentBubbleEscape);

    try {
      render(
        <SaveToDriveDialog isOpen defaultName="Doc" onSave={onSave} onClose={onClose} />,
      );

      // Escape closes the dialog without bubbling to a parent modal listener.
      fireEvent.keyDown(document, { key: 'Escape' });
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(parentBubbleEscape).not.toHaveBeenCalled();

      // Start saving: Escape and Cancel are ignored until it settles.
      onClose.mockClear();
      fireEvent.click(screen.getByRole('button', { name: 'Save' }));
      expect(screen.getByRole('button', { name: 'Saving...' })).toBeTruthy();
      fireEvent.keyDown(document, { key: 'Escape' });
      expect(onClose).not.toHaveBeenCalled();
      expect(parentBubbleEscape).not.toHaveBeenCalled();

      await act(async () => {
        resolveSave({ id: 'g2', name: 'Doc', url: 'https://docs.google.com/document/d/g2/edit' });
      });
      expect(screen.getByText('Saved successfully!')).toBeTruthy();
    } finally {
      document.removeEventListener('keydown', parentBubbleEscape);
    }
  });
});
