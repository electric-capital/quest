/**
 * Data layer for a Quest Docs list: the user's own user docs (no
 * `projectId`), one project's docs, one AutoProject's docs
 * (`autoprojectId`), or the docs other people shared with the
 * user (`shared: true`, its own keyset stream; All Docs' "Shared with you").
 * Keyset-paged via `useKeysetResource` and kept current by the
 * `doc_list_changed` realtime global plus automatic WS reconnect recovery.
 */

import { useCallback, useMemo } from 'react';
import { DOCS_MAX_PAGE_SIZE, fetchDocs, type FetchDocsOptions } from '../api/docsApi';
import type { Doc } from '../api/types';
import { useKeysetResource } from './useKeysetResource';

/** Page size when the caller passes no `limit`. */
export const DOCS_DEFAULT_PAGE_SIZE = 50;

/** Quiet period after the last `doc_list_changed` before the re-fetch. */
export const DOCS_REFRESH_DEBOUNCE_MS = 300;

export interface UseDocsOptions {
  /** A project's docs; omitted / null = the user's own user docs. */
  projectId?: string | null;
  /** An AutoProject's docs; takes precedence over `projectId`. */
  autoprojectId?: string | null;
  /**
   * The docs other people shared with the user (user and project docs).
   * Takes precedence: `projectId` and `autoprojectId` are ignored while
   * this is set.
   */
  shared?: boolean;
  /** Page size (clamped to 1..200). */
  limit?: number;
  /** False (gate closed, nothing to show) = no fetch and an empty list. */
  enabled?: boolean;
}

export interface DocsList {
  docs: Doc[];
  loading: boolean;
  loadingMore: boolean;
  error: string | null;
  hasMore: boolean;
  loadMore: () => void;
  refresh: () => Promise<void>;
}

export function useDocs({
  projectId = null,
  autoprojectId = null,
  shared = false,
  limit = DOCS_DEFAULT_PAGE_SIZE,
  enabled = true,
}: UseDocsOptions = {}): DocsList {
  const pageSize = Math.min(DOCS_MAX_PAGE_SIZE, Math.max(1, Math.floor(limit)));
  const autoproject = shared ? null : autoprojectId || null;
  const project = shared || autoproject ? null : projectId || null;
  const stream = shared ? 'shared' : autoproject ? `autoproject:${autoproject}` : `project:${project ?? ''}`;
  const key = enabled ? `${stream}|${pageSize}` : null;
  const streamOpts = useMemo<FetchDocsOptions>(
    () => (shared ? { shared: true } : autoproject ? { autoprojectId: autoproject } : { projectId: project }),
    [shared, autoproject, project],
  );

  const fetchPage = useCallback(
    async ({ limit: count, cursor }: { limit: number; cursor?: string }) => {
      const response = await fetchDocs({ ...streamOpts, limit: count, ...(cursor ? { cursor } : {}) });
      return {
        items: response.docs,
        hasMore: response.has_more,
        nextCursor: response.next_cursor,
      };
    },
    [streamOpts],
  );

  const result = useKeysetResource<Doc>({
    key,
    pageSize,
    maxPageSize: DOCS_MAX_PAGE_SIZE,
    fetchPage,
    eventType: 'doc_list_changed',
    debounceMs: DOCS_REFRESH_DEBOUNCE_MS,
    fallbackError: 'Failed to load docs',
  });

  return {
    docs: result.items,
    loading: result.loading,
    loadingMore: result.loadingMore,
    error: result.error,
    hasMore: result.hasMore,
    loadMore: result.loadMore,
    refresh: result.refresh,
  };
}
