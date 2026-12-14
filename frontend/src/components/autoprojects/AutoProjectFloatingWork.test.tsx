import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { AutoProjectFloatingWork } from './AutoProjectFloatingWork';

afterEach(cleanup);

describe('AutoProjectFloatingWork', () => {
  it('renders working state with animated Quest logo, live label, prompt, details, and Stop', () => {
    const onJumpToUpdate = vi.fn();
    const onViewDetails = vi.fn();
    const onStop = vi.fn();
    render(
      <AutoProjectFloatingWork
        mode="working"
        label="Reading files"
        seq={3}
        prompt="Summarize the Q3 revenue report"
        startedAt="2026-12-14T10:00:00Z"
        onJumpToUpdate={onJumpToUpdate}
        onViewDetails={onViewDetails}
        onStop={onStop}
      />,
    );

    const bar = screen.getByTestId('autoproject-floating-work');
    expect(bar.dataset.mode).toBe('working');
    expect(bar.querySelector('.autoproject-floating-work-logo.quest-logo--animated')).toBeTruthy();
    expect(screen.getByText('Reading files')).toBeTruthy();
    expect(screen.getByText('Update 3')).toBeTruthy();
    expect(screen.getByText('Summarize the Q3 revenue report')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Reading files — jump to update 3' }));
    expect(onJumpToUpdate).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'View details' }));
    expect(onViewDetails).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it('renders pending start without Stop or View details', () => {
    const onJumpToUpdate = vi.fn();
    render(
      <AutoProjectFloatingWork
        mode="working"
        label="Starting"
        seq={null}
        prompt="Draft the brief"
        startedAt="2026-12-14T10:00:00Z"
        onJumpToUpdate={onJumpToUpdate}
      />,
    );

    expect(screen.getByText('Starting')).toBeTruthy();
    expect(screen.getByText('New update')).toBeTruthy();
    expect(screen.getByText('Draft the brief')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'View details' })).toBeNull();
  });

  it('renders waiting state with attention dot, Review button, and Close details when open', () => {
    const onJumpToUpdate = vi.fn();
    const onViewDetails = vi.fn();
    render(
      <AutoProjectFloatingWork
        mode="waiting"
        label="Waiting for your approval"
        seq={2}
        prompt="Send the newsletter"
        onJumpToUpdate={onJumpToUpdate}
        onViewDetails={onViewDetails}
        detailsOpen
        onStop={vi.fn()}
      />,
    );

    const bar = screen.getByTestId('autoproject-floating-work');
    expect(bar.dataset.mode).toBe('waiting');
    expect(bar.querySelector('.autoproject-floating-work-dot')).toBeTruthy();
    expect(bar.querySelector('.quest-logo--animated')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    expect(onJumpToUpdate).toHaveBeenCalledTimes(1);

    const detailsBtn = screen.getByRole('button', { name: 'Close details' });
    expect(detailsBtn.getAttribute('aria-pressed')).toBe('true');
    fireEvent.click(detailsBtn);
    expect(onViewDetails).toHaveBeenCalledTimes(1);
  });

  it('shows Stopping... disabled state and stop error alert', () => {
    render(
      <AutoProjectFloatingWork
        mode="working"
        label="Thinking"
        seq={4}
        onJumpToUpdate={vi.fn()}
        onStop={vi.fn()}
        stopping
        stopError="Not connected"
      />,
    );

    const stoppingBtn = screen.getByRole('button', { name: 'Stopping...' }) as HTMLButtonElement;
    expect(stoppingBtn.disabled).toBe(true);
    expect(screen.getByRole('alert').textContent).toBe('Not connected');
  });
});
