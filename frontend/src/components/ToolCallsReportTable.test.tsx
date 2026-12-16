import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { ToolCallsReportTable } from './ToolCallsReportTable';
import type { AdminToolCallsReportResponse } from '../api/types';

vi.mock('../api/client', () => ({
  fetchAdminToolCallsReport: vi.fn(),
}));

import { fetchAdminToolCallsReport } from '../api/client';

const mockedFetch = vi.mocked(fetchAdminToolCallsReport);

const SAMPLE_RESPONSE: AdminToolCallsReportResponse = {
  call_count: 10,
  conversation_count: 3,
  backfill: { completed_at: '2026-10-01T00:00:00', row_count: 2 },
  tools: [
    {
      tool: 'authed_get',
      service: 'gmail',
      call_count: 4,
      dynamic_count: 4,
      routine_call_count: 1,
      sub_agent_call_count: 0,
      script_call_count: 0,
      backfill_count: 0,
      conversation_count: 2,
      user_count: 2,
      last_called_at: '2026-10-05T12:00:00',
    },
    {
      tool: 'authed_get',
      service: 'github',
      call_count: 3,
      dynamic_count: 3,
      routine_call_count: 0,
      sub_agent_call_count: 1,
      script_call_count: 0,
      backfill_count: 0,
      conversation_count: 2,
      user_count: 1,
      last_called_at: '2026-10-04T12:00:00',
    },
    {
      tool: 'run_python',
      service: null,
      call_count: 2,
      dynamic_count: 0,
      routine_call_count: 0,
      sub_agent_call_count: 0,
      script_call_count: 0,
      backfill_count: 0,
      conversation_count: 1,
      user_count: 1,
      last_called_at: '2026-10-03T12:00:00',
    },
    {
      tool: 'authed_get',
      service: null,
      call_count: 1,
      dynamic_count: 1,
      routine_call_count: 0,
      sub_agent_call_count: 0,
      script_call_count: 0,
      backfill_count: 1,
      conversation_count: 1,
      user_count: 1,
      last_called_at: '2026-10-02T12:00:00',
    },
  ],
};

describe('ToolCallsReportTable', () => {
  beforeEach(() => {
    mockedFetch.mockReset();
    mockedFetch.mockResolvedValue(SAMPLE_RESPONSE);
  });

  afterEach(() => {
    cleanup();
  });

  it('renders authed_get service buckets with badges and plain tools without badges', async () => {
    const { container } = render(<ToolCallsReportTable />);

    await waitFor(() => {
      expect(screen.getByText('gmail')).toBeTruthy();
    });

    expect(screen.getByText('github')).toBeTruthy();
    expect(screen.getByText('other')).toBeTruthy();
    expect(screen.getByText('run_python')).toBeTruthy();

    const rows = container.querySelectorAll('tbody tr');
    expect(rows).toHaveLength(4);
    expect(rows[0].querySelector('td')?.getAttribute('title')).toBe('authed_get · gmail');
    expect(rows[1].querySelector('td')?.getAttribute('title')).toBe('authed_get · github');
    expect(rows[2].querySelector('td')?.getAttribute('title')).toBe('run_python');
    expect(rows[2].querySelector('.tool-service-badge')).toBeNull();
    expect(rows[3].querySelector('td')?.getAttribute('title')).toContain('authed_get · other');
    expect(rows[3].querySelector('.tool-service-other')?.textContent).toBe('other');
  });
});
