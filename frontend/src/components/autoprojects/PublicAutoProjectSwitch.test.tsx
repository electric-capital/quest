// @vitest-environment jsdom
//
// The New AutoProject page's public switch: what it reports, and how the "i"
// bubble opens and closes by mouse, tap and keyboard.

import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { PublicAutoProjectSwitch } from './PublicAutoProjectSwitch';

afterEach(cleanup);

function setup(props: Partial<Parameters<typeof PublicAutoProjectSwitch>[0]> = {}) {
  const onChange = vi.fn();
  render(<PublicAutoProjectSwitch checked={false} onChange={onChange} {...props} />);
  return {
    onChange,
    toggle: screen.getByRole('switch', { name: 'Create public AutoProject' }) as HTMLInputElement,
    info: screen.getByRole('button', { name: 'About public AutoProjects' }),
    bubble: screen.getByText(/Updates get internet access/),
  };
}

describe('PublicAutoProjectSwitch', () => {
  it('reports the new state from the switch and from its label', () => {
    const { onChange, toggle } = setup();
    fireEvent.click(toggle);
    fireEvent.click(screen.getByText('Create public AutoProject'));
    expect(onChange.mock.calls).toEqual([[true], [true]]);
  });

  it('cannot be changed while disabled', () => {
    expect(setup({ checked: true, disabled: true }).toggle.disabled).toBe(true);
  });

  it('describes the switch with the bubble, which starts hidden', () => {
    const { toggle, info, bubble } = setup();
    expect(bubble.hidden).toBe(true);
    expect(bubble.textContent).toContain('Cannot be changed later.');
    expect(toggle.getAttribute('aria-describedby')).toBe(bubble.id);
    expect(info.getAttribute('aria-expanded')).toBe('false');
  });

  it('shows the bubble while the mouse is over it', () => {
    const { info, bubble } = setup();
    fireEvent.pointerEnter(info);
    expect(bubble.hidden).toBe(false);
    fireEvent.pointerLeave(info);
    expect(bubble.hidden).toBe(true);
  });

  it('opens on one tap and closes on the next, without touching the switch', () => {
    const { info, bubble, onChange } = setup();
    // The order a browser sends for a tap.
    const tap = () => {
      fireEvent.pointerEnter(info);
      fireEvent.pointerDown(info);
      fireEvent.pointerLeave(info);
      fireEvent.click(info);
    };
    tap();
    expect(bubble.hidden).toBe(false);
    expect(info.getAttribute('aria-expanded')).toBe('true');
    tap();
    expect(bubble.hidden).toBe(true);
    expect(onChange).not.toHaveBeenCalled();
  });

  it('closes an opened bubble on Escape and on a press elsewhere, not on one inside it', () => {
    const { info, bubble } = setup();
    fireEvent.click(info);
    fireEvent.pointerDown(bubble);
    expect(bubble.hidden).toBe(false);
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(bubble.hidden).toBe(true);
    fireEvent.click(info);
    fireEvent.pointerDown(document.body);
    expect(bubble.hidden).toBe(true);
  });
});
