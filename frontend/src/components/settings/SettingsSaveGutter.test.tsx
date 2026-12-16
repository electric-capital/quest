import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SettingsSaveGutter } from './SettingsSaveGutter';

afterEach(cleanup);

describe('SettingsSaveGutter', () => {
  it('disables Save and Discard when clean and idle', () => {
    render(
      <SettingsSaveGutter
        dirty={false}
        saveStatus="idle"
        onSave={vi.fn()}
        onDiscard={vi.fn()}
      />,
    );

    expect((screen.getByRole('button', { name: 'Discard' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByText('Unsaved changes')).toBeNull();
    expect(screen.queryByText('Saved')).toBeNull();
  });

  it('enables Save and Discard and shows Unsaved changes when dirty', () => {
    const onSave = vi.fn();
    const onDiscard = vi.fn();
    render(
      <SettingsSaveGutter
        dirty={true}
        saveStatus="idle"
        onSave={onSave}
        onDiscard={onDiscard}
      />,
    );

    expect(screen.getByText('Unsaved changes')).toBeTruthy();
    const discard = screen.getByRole('button', { name: 'Discard' }) as HTMLButtonElement;
    const save = screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement;
    expect(discard.disabled).toBe(false);
    expect(save.disabled).toBe(false);

    fireEvent.click(discard);
    fireEvent.click(save);
    expect(onDiscard).toHaveBeenCalledTimes(1);
    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it('keeps Discard enabled when dirty but saveDisabled is true', () => {
    render(
      <SettingsSaveGutter
        dirty={true}
        saveStatus="idle"
        saveDisabled={true}
        onSave={vi.fn()}
        onDiscard={vi.fn()}
      />,
    );

    expect((screen.getByRole('button', { name: 'Discard' }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('disables both buttons while saving', () => {
    render(
      <SettingsSaveGutter
        dirty={true}
        saveStatus="saving"
        onSave={vi.fn()}
        onDiscard={vi.fn()}
      />,
    );

    expect((screen.getByRole('button', { name: 'Discard' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Saving...' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('shows Saved when clean after saving, and switches back to Unsaved changes when edited again', () => {
    const { rerender } = render(
      <SettingsSaveGutter
        dirty={false}
        saveStatus="saved"
        onSave={vi.fn()}
        onDiscard={vi.fn()}
      />,
    );
    expect(screen.getByText('Saved').className).toBe('settings-save-status saved');

    rerender(
      <SettingsSaveGutter
        dirty={true}
        saveStatus="saved"
        onSave={vi.fn()}
        onDiscard={vi.fn()}
      />,
    );
    expect(screen.queryByText('Saved')).toBeNull();
    expect(screen.getByText('Unsaved changes')).toBeTruthy();
  });

  it('shows the save error with role="alert"', () => {
    render(
      <SettingsSaveGutter
        dirty={true}
        saveStatus="error"
        saveError="Too many labels"
        onSave={vi.fn()}
        onDiscard={vi.fn()}
      />,
    );

    const alert = screen.getByRole('alert');
    expect(alert.textContent).toBe('Too many labels');
    expect(alert.className).toBe('settings-save-status error');
  });
});
