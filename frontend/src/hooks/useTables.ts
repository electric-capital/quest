/**
 * Data layer for a Quest Tables list: the user's own user tables (no
 * `projectId`), one project's tables, one AutoProject's tables, or the tables
 * other people shared with the user (`shared: true`). Keyset-paged via
 * `useKeysetResource` and kept current by the `table_list_changed` realtime
 * global plus automatic WS reconnect recovery.
 */

import { useCallback, useMemo } from 'react';
import { TABLES_MAX_PAGE_SIZE, listTables, type ListTablesOptions } from '../api/tablesApi';
import type { TableListRow } from '../api/types';
import { useKeysetResource } from './useKeysetResource';

/** Page size when the caller passes no `limit`. */
export const TABLES_DEFAULT_PAGE_SIZE = 50;

/** Quiet period after the last `table_list_changed` before the re-fetch. */
export const TABLES_REFRESH_DEBOUNCE_MS = 300;

export interface UseTablesOptions {
  /** A project's tables; omitted / null = the user's own user tables. */
  projectId?: string | null;
  /** An AutoProject's tables; takes precedence over `projectId`. */
  autoprojectId?: string | null;
  /**
   * The tables other people shared with the user (user and project tables).
   * Takes precedence: `projectId` and `autoprojectId` are ignored while
   * this is set.
   */
  shared?: boolean;
  /** Page size (clamped to 1..200). */
  limit?: number;
  /** False (gate closed, nothing to show) = no fetch and an empty list. */
  enabled?: boolean;
}

export interface TablesList {
  tables: TableListRow[];
  loading: boolean;
  loadingMore: boolean;
  error: string | null;
  hasMore: boolean;
  loadMore: () => void;
  refresh: () => Promise<void>;
}

export function useTables({
  projectId = null,
  autoprojectId = null,
  shared = false,
  limit = TABLES_DEFAULT_PAGE_SIZE,
  enabled = true,
}: UseTablesOptions = {}): TablesList {
  const pageSize = Math.min(TABLES_MAX_PAGE_SIZE, Math.max(1, Math.floor(limit)));
  const autoproject = shared ? null : autoprojectId || null;
  const project = shared || autoproject ? null : projectId || null;
  const stream = shared ? 'shared' : autoproject ? `autoproject:${autoproject}` : `project:${project ?? ''}`;
  const key = enabled ? `${stream}|${pageSize}` : null;
  const streamOpts = useMemo<ListTablesOptions>(
    () => (shared ? { shared: true } : autoproject ? { autoprojectId: autoproject } : { projectId: project }),
    [shared, autoproject, project],
  );

  const fetchPage = useCallback(
    async ({ limit: count, cursor }: { limit: number; cursor?: string }) => {
      const response = await listTables({ ...streamOpts, limit: count, ...(cursor ? { cursor } : {}) });
      return {
        items: response.tables,
        hasMore: response.has_more,
        nextCursor: response.next_cursor,
      };
    },
    [streamOpts],
  );

  const result = useKeysetResource<TableListRow>({
    key,
    pageSize,
    maxPageSize: TABLES_MAX_PAGE_SIZE,
    fetchPage,
    eventType: 'table_list_changed',
    debounceMs: TABLES_REFRESH_DEBOUNCE_MS,
    fallbackError: 'Failed to load tables',
  });

  return {
    tables: result.items,
    loading: result.loading,
    loadingMore: result.loadingMore,
    error: result.error,
    hasMore: result.hasMore,
    loadMore: result.loadMore,
    refresh: result.refresh,
  };
}
