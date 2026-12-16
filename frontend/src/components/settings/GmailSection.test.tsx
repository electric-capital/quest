// GmailSection: floating Save / Discard gutter through the shared
// useSaveStatus hook and SettingsSaveGutter.
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { GmailSection } from './GmailSection';

const fetchSettings = vi.fn();
const updateSettings = vi.fn();

vi.mock('../../api/client', () => ({
  fetchSettings: (...args: unknown[]) => fetchSettings(...args),
  updateSettings: (...args: unknown[]) => updateSettings(...args),
}));

beforeEach(() => {
  fetchSettings.mockResolvedValue({ settings: { gmail_labels: ['receipts'] } });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('GmailSection save and discard', () => {
  it('disables Save and Discard until edited, saves changes, and shows Saved', async () => {
    let finish: () => void = () => {};
    updateSettings.mockReturnValue(new Promise<void>((resolve) => { finish = resolve; }));
    render(<GmailSection />);

    const save = await screen.findByRole('button', { name: 'Save' });
    const discard = screen.getByRole('button', { name: 'Discard' });
    expect(save).toHaveProperty('disabled', true);
    expect(discard).toHaveProperty('disabled', true);

    fireEvent.change(screen.getByPlaceholderText(/New label name/), {
      target: { value: 'invoices' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Add' }));

    expect(save).toHaveProperty('disabled', false);
    expect(discard).toHaveProperty('disabled', false);
    fireEvent.click(save);

    const saving = await screen.findByRole('button', { name: 'Saving...' });
    expect(saving).toHaveProperty('disabled', true);
    expect(updateSettings).toHaveBeenCalledWith({ gmail_labels: ['receipts', 'invoices'] });

    finish();
    const note = await screen.findByText('Saved');
    expect(note.className).toBe('settings-save-status saved');
    expect(screen.getByRole('button', { name: 'Save' })).toHaveProperty('disabled', true);
    expect(screen.getByRole('button', { name: 'Discard' })).toHaveProperty('disabled', true);
  });

  it('reverts unsaved label edits when Discard is clicked', async () => {
    render(<GmailSection />);

    await screen.findByText('receipts');
    fireEvent.click(screen.getByRole('button', { name: 'Remove label receipts' }));
    expect(screen.queryByText('receipts')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    expect(screen.getByText('receipts')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Save' })).toHaveProperty('disabled', true);
    expect(screen.getByRole('button', { name: 'Discard' })).toHaveProperty('disabled', true);
  });

  it('shows the failure message when the save is rejected', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    updateSettings.mockRejectedValue(new Error('Too many labels'));
    render(<GmailSection />);

    await screen.findByText('receipts');
    fireEvent.click(screen.getByRole('button', { name: 'Remove label receipts' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    const note = await screen.findByText('Too many labels');
    expect(note.className).toBe('settings-save-status error');
  });
});
