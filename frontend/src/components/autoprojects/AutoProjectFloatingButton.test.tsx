import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { AutoProjectFloatingButton } from './AutoProjectFloatingButton';

afterEach(cleanup);

describe('AutoProjectFloatingButton', () => {
  it('renders a New Request button in idle mode and invokes onJumpToComposer', () => {
    const onJumpToComposer = vi.fn();
    const onJumpToLatest = vi.fn();
    render(
      <AutoProjectFloatingButton
        mode="composer"
        onJumpToComposer={onJumpToComposer}
        onJumpToLatest={onJumpToLatest}
      />,
    );
    const btn = screen.getByRole('button', { name: 'New Request — jump to composer' });
    expect(btn.textContent).toBe('New Request');
    expect(btn.dataset.mode).toBe('composer');
    fireEvent.click(btn);
    expect(onJumpToComposer).toHaveBeenCalledTimes(1);
    expect(onJumpToLatest).not.toHaveBeenCalled();
  });

  it('renders the animated Quest logo with a Working label in working mode and invokes onJumpToLatest', () => {
    const onJumpToComposer = vi.fn();
    const onJumpToLatest = vi.fn();
    render(
      <AutoProjectFloatingButton
        mode="working"
        onJumpToComposer={onJumpToComposer}
        onJumpToLatest={onJumpToLatest}
      />,
    );
    const btn = screen.getByRole('button', { name: 'Working — jump to latest update' });
    expect(btn.classList.contains('autoproject-floating-jump--working')).toBe(true);
    expect(btn.textContent).toBe('Working');
    expect(btn.querySelector('.autoproject-floating-logo.quest-logo--animated')).toBeTruthy();
    expect(btn.querySelectorAll('.quest-logo-wedge')).toHaveLength(6);
    fireEvent.click(btn);
    expect(onJumpToLatest).toHaveBeenCalledTimes(1);
    expect(onJumpToComposer).not.toHaveBeenCalled();
  });

  it('renders an Answer button in answer mode and invokes onJumpToComposer', () => {
    const onJumpToComposer = vi.fn();
    const onJumpToLatest = vi.fn();
    render(
      <AutoProjectFloatingButton
        mode="answer"
        onJumpToComposer={onJumpToComposer}
        onJumpToLatest={onJumpToLatest}
      />,
    );
    const btn = screen.getByRole('button', { name: 'Jump to composer to answer' });
    expect(btn.textContent).toBe('Answer');
    expect(btn.classList.contains('autoproject-floating-jump--attention')).toBe(true);
    fireEvent.click(btn);
    expect(onJumpToComposer).toHaveBeenCalledTimes(1);
    expect(onJumpToLatest).not.toHaveBeenCalled();
  });

  it('renders a Needs you button in waiting mode and invokes onJumpToLatest', () => {
    const onJumpToComposer = vi.fn();
    const onJumpToLatest = vi.fn();
    render(
      <AutoProjectFloatingButton
        mode="waiting"
        onJumpToComposer={onJumpToComposer}
        onJumpToLatest={onJumpToLatest}
      />,
    );
    const btn = screen.getByRole('button', { name: 'Jump to latest update (needs your input)' });
    expect(btn.textContent).toBe('Needs you');
    expect(btn.classList.contains('autoproject-floating-jump--attention')).toBe(true);
    fireEvent.click(btn);
    expect(onJumpToLatest).toHaveBeenCalledTimes(1);
    expect(onJumpToComposer).not.toHaveBeenCalled();
  });
});
