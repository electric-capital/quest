import { afterEach, describe, it, expect, vi } from 'vitest';
import { cleanup, render, screen, fireEvent, act } from '@testing-library/react';
import { UsageBarChart } from './UsageBarChart';
import type { AdminUsageBucket } from '../api/types';

function makePoint(day: string, value: number): AdminUsageBucket {
  return {
    start: day,
    end: day,
    conversations: value,
    routine_conversations: 0,
    user_messages: value * 3,
    active_users: 1,
    new_users: 0,
    call_count: value * 2,
    total_tokens: value * 1000,
    cost_usd: value * 0.05,
    cost_source: 'estimated',
    known_cost_usd: value * 0.05,
  };
}

const SAMPLE_POINTS: AdminUsageBucket[] = [
  makePoint('2026-12-10', 2),
  makePoint('2026-12-11', 5),
  makePoint('2026-12-12', 3),
  makePoint('2026-12-13', 8),
  makePoint('2026-12-14', 4),
  makePoint('2026-12-15', 6),
];

describe('UsageBarChart', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('defaults to the latest period readout and updates when a bar is tapped or hovered', () => {
    const { container } = render(
      <UsageBarChart
        title="Conversations"
        points={SAMPLE_POINTS}
        granularity="daily"
        today="2026-12-15"
        valueOf={(b) => b.conversations}
        integer
        formatValue={(v) => String(v)}
        formatAxis={(v) => String(v)}
      />,
    );

    const readoutValue = () =>
      container.querySelector('.usage-chart-readout-value')?.textContent;

    // Defaults to the latest point (in progress).
    expect(screen.getByText('Dec 15, 2026')).toBeTruthy();
    expect(readoutValue()).toBe('6');

    const hits = container.querySelectorAll('.usage-chart-hit');
    expect(hits).toHaveLength(SAMPLE_POINTS.length);

    // Tapping a bar selects it (touch devices without hover).
    fireEvent.click(hits[1].parentElement!);
    expect(screen.getByText('Dec 11, 2026')).toBeTruthy();
    expect(readoutValue()).toBe('5');

    // Hovering another bar updates the readout; mouse leave resets to latest.
    fireEvent.mouseEnter(hits[3].parentElement!);
    expect(screen.getByText('Dec 13, 2026')).toBeTruthy();
    expect(readoutValue()).toBe('8');

    fireEvent.mouseLeave(container.querySelector('svg')!);
    expect(screen.getByText('Dec 15, 2026')).toBeTruthy();
    expect(readoutValue()).toBe('6');
  });

  it('matches SVG viewBox width to container width via ResizeObserver without stretching', () => {
    let resizeCb: ResizeObserverCallback | null = null;
    class FakeResizeObserver {
      constructor(cb: ResizeObserverCallback) {
        resizeCb = cb;
      }
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    vi.stubGlobal('ResizeObserver', FakeResizeObserver);

    const { container } = render(
      <UsageBarChart
        title="Messages"
        points={SAMPLE_POINTS}
        granularity="daily"
        today="2026-12-15"
        valueOf={(b) => b.user_messages ?? 0}
        integer
        formatValue={(v) => String(v)}
        formatAxis={(v) => String(v)}
      />,
    );

    const svg = container.querySelector('svg')!;
    expect(svg.getAttribute('preserveAspectRatio')).toBeNull();
    expect(svg.getAttribute('viewBox')).toBe('0 0 600 170');

    act(() => {
      resizeCb?.(
        [{ contentRect: { width: 324 } } as ResizeObserverEntry],
        {} as ResizeObserver,
      );
    });

    expect(svg.getAttribute('viewBox')).toBe('0 0 324 170');
  });
});
