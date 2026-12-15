import { afterEach, describe, it, expect, vi, beforeEach } from 'vitest';
import { cleanup, render, screen, waitFor, fireEvent } from '@testing-library/react';
import { ProvidersReportTable, formatDurationMs } from './ProvidersReportTable';
import type { AdminProviderReportRow } from '../api/types';

vi.mock('../api/client', () => ({
  fetchAdminProviderReport: vi.fn(),
}));

import { fetchAdminProviderReport } from '../api/client';

const mockedFetch = vi.mocked(fetchAdminProviderReport);

const SAMPLE_ROWS: AdminProviderReportRow[] = [
  {
    provider_id: 'vertex',
    label: 'Vertex AI',
    kind: 'vertex',
    kind_label: 'Vertex AI',
    status: 'configured',
    model_count: 2,
    user_count: 5,
    conversation_count: 14,
    routine_conversation_count: 3,
    known_cost_usd: 12.5,
    known_cost_source: 'estimated',
    cost_routines_usd: 2.0,
    cost_routines_source: 'estimated',
    cost_subagents_usd: 1.5,
    cost_subagents_source: 'estimated',
    avg_duration_ms: 2450,
    timed_call_count: 40,
    usage_by_model: [
      {
        model: 'claude-opus-4-8',
        provider: 'anthropic',
        call_count: 25,
        total_tokens: 150000,
        estimated_cost_usd: 10.0,
        cost_source: 'estimated',
        metrics: {
          input_tokens: 50000,
          output_tokens: 20000,
          cache_read_input_tokens: 70000,
          cache_creation_input_tokens: 10000,
          cache_creation_5m_input_tokens: 10000,
          cache_creation_1h_input_tokens: 0,
        },
      },
      {
        model: 'gemini-3.8-flash',
        provider: 'gemini',
        call_count: 15,
        total_tokens: 90000,
        estimated_cost_usd: 2.5,
        cost_source: 'estimated',
        metrics: {
          prompt_token_count: 70000,
          cached_content_token_count: 20000,
          candidates_token_count: 15000,
          thoughts_token_count: 5000,
          tool_use_prompt_token_count: 0,
        },
      },
    ],
    usage_total: {
      call_count: 40,
      total_tokens: 240000,
      estimated_cost_usd: 12.5,
      cost_source: 'estimated',
    },
  },
  {
    provider_id: 'openrouter-old',
    label: 'openrouter-old',
    kind: 'openrouter',
    kind_label: 'OpenRouter',
    status: 'deleted',
    model_count: 2,
    user_count: 2,
    conversation_count: 4,
    routine_conversation_count: 0,
    known_cost_usd: 2.5,
    known_cost_source: 'reported',
    cost_routines_usd: 0,
    cost_routines_source: null,
    cost_subagents_usd: null,
    cost_subagents_source: null,
    avg_duration_ms: 680,
    timed_call_count: 8,
    usage_by_model: [
      {
        model: 'openrouter-old:deepseek/deepseek-v4-flash-0731',
        provider: 'openrouter',
        call_count: 8,
        total_tokens: 60000,
        estimated_cost_usd: 2.5,
        cost_source: 'reported',
        metrics: {
          prompt_tokens: 50000,
          cached_prompt_tokens: 10000,
          completion_tokens: 10000,
          reasoning_tokens: 0,
        },
      },
    ],
    usage_total: {
      call_count: 8,
      total_tokens: 60000,
      // Partial: another model on this provider lacked pricing.
      estimated_cost_usd: null,
      cost_source: null,
    },
  },
];

describe('formatDurationMs', () => {
  it('formats null, sub-second, seconds, and minute durations', () => {
    expect(formatDurationMs(null)).toBe('—');
    expect(formatDurationMs(0)).toBe('—');
    expect(formatDurationMs(420)).toBe('420ms');
    expect(formatDurationMs(2450)).toBe('2.5s');
    expect(formatDurationMs(65000)).toBe('1m 5s');
    expect(formatDurationMs(119600)).toBe('2m');
  });
});

describe('ProvidersReportTable', () => {
  beforeEach(() => {
    mockedFetch.mockReset();
  });

  afterEach(() => {
    cleanup();
  });

  it('renders provider stats, partial lower-bound cost, status badges, and summary', async () => {
    mockedFetch.mockResolvedValueOnce({ providers: SAMPLE_ROWS });
    render(<ProvidersReportTable />);

    await waitFor(() => {
      expect(screen.getByText('Vertex AI')).toBeTruthy();
    });

    // Header summary aggregates across providers and flags partial cost with >=.
    expect(screen.getByText(/2 providers · 48 calls · 300K tokens · ≥ ~\$15\.00 in range/)).toBeTruthy();

    // Vertex AI exact cost, share, routine breakdown, and latency.
    expect(screen.getByText('~$12.50')).toBeTruthy();
    expect(screen.getByText('83% of spend')).toBeTruthy();
    expect(screen.getByText('3 routine')).toBeTruthy();
    expect(screen.getByText('2.5s')).toBeTruthy();

    // Deleted provider renders badge, >= lower bound (reported, no ~), and sub-second latency.
    expect(screen.getByText('deleted')).toBeTruthy();
    expect(screen.getByText('openrouter-old')).toBeTruthy();
    expect(screen.getByText('≥ $2.50')).toBeTruthy();
    expect(screen.getByText('17% of spend')).toBeTruthy();
    expect(screen.getByText('680ms')).toBeTruthy();
  });

  it('renders empty state when no provider calls occurred in range', async () => {
    mockedFetch.mockResolvedValueOnce({ providers: [] });
    render(<ProvidersReportTable />);

    await waitFor(() => {
      expect(screen.getByText('No provider calls in this range.')).toBeTruthy();
    });
  });

  it('renders error banner on fetch failure and refetches on range change', async () => {
    mockedFetch.mockRejectedValueOnce(new Error('boom'));
    render(<ProvidersReportTable />);

    await waitFor(() => {
      expect(screen.getByText('error: boom')).toBeTruthy();
    });

    mockedFetch.mockResolvedValueOnce({ providers: [] });
    const select = screen.getByRole('combobox');
    fireEvent.change(select, { target: { value: 'all' } });

    await waitFor(() => {
      expect(mockedFetch).toHaveBeenCalledTimes(2);
      expect(mockedFetch).toHaveBeenLastCalledWith(undefined, undefined);
    });
  });
});
