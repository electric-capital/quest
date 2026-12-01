/**
 * Per-project table lists for the unfiltered All Tables view.
 *
 * Delegates fan-out, staleness guards, debounced `table_list_changed` refreshes,
 * and automatic WS reconnect recovery to `useProjectResourceIndex`.
 */

import { useCallback } from 'react';
import { TABLES_MAX_PAGE_SIZE, listTables } from '../api/tablesApi';
import type { Project, TableListRow } from '../api/types';
import { useProjectResourceIndex, type ProjectResourceIndex } from './useKeysetResource';

/** Quiet period after the last `table_list_changed` before the re-fan-out. */
export const TABLES_INDEX_REFRESH_DEBOUNCE_MS = 600;

export type ProjectTablesIndex = ProjectResourceIndex<TableListRow>;

export function useProjectTablesIndex(projects: Project[], enabled: boolean): ProjectTablesIndex {
  const fetchProjectItems = useCallback(async (projectId: string) => {
    const response = await listTables({ projectId, limit: TABLES_MAX_PAGE_SIZE });
    return response.tables;
  }, []);

  return useProjectResourceIndex<TableListRow>({
    projects,
    enabled,
    fetchProjectItems,
    eventType: 'table_list_changed',
    debounceMs: TABLES_INDEX_REFRESH_DEBOUNCE_MS,
  });
}
