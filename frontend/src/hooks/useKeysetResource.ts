/**
 * Shared keyset-paged list & per-project resource index hooks backed by
 * `useGlobalRealtimeSync`.
 *
 * Unifies the duplicated request-seq, cursor-guarded `loadMore`, silent window
 * refresh, trailing-debounced WS invalidation, and automatic WS reconnect
 * recovery shared by Quest Docs (`useDocs`, `useProjectDocsIndex`) and Quest
 * Tables (`useTables`, `useProjectTablesIndex`).
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ApiClientError } from '../api/request';
import type { Project } from '../api/types';
import type { WsGlobalEvent } from '../api/wsTypes';
import { useGlobalRealtimeSync } from './useRealtimeSync';

export interface KeysetPage<T> {
  items: T[];
  hasMore: boolean;
  nextCursor: string | null;
}

export interface UseKeysetResourceOptions<T extends { id: string }> {
  /** Cache / identity key for the active stream; `null` disables fetching. */
  key: string | null;
  pageSize: number;
  maxPageSize: number;
  fetchPage: (params: { limit: number; cursor?: string }) => Promise<KeysetPage<T>>;
  /** Global WS event type that invalidates this list. */
  eventType: WsGlobalEvent['type'];
  debounceMs: number;
  fallbackError: string;
}

export interface KeysetResourceResult<T> {
  items: T[];
  loading: boolean;
  loadingMore: boolean;
  error: string | null;
  hasMore: boolean;
  loadMore: () => void;
  refresh: () => Promise<void>;
}

interface ListState<T> {
  key: string | null;
  items: T[];
  nextCursor: string | null;
  error: string | null;
}

const EMPTY_LIST: ListState<never> = { key: null, items: [], nextCursor: null, error: null };

export function useKeysetResource<T extends { id: string }>({
  key,
  pageSize,
  maxPageSize,
  fetchPage,
  eventType,
  debounceMs,
  fallbackError,
}: UseKeysetResourceOptions<T>): KeysetResourceResult<T> {
  const [state, setState] = useState<ListState<T>>(EMPTY_LIST);
  const [loadingMore, setLoadingMore] = useState(false);

  const stateRef = useRef<ListState<T>>(EMPTY_LIST);
  const commit = useCallback((next: ListState<T>) => {
    stateRef.current = next;
    setState(next);
  }, []);

  const requestSeqRef = useRef(0);
  const loadMoreSeqRef = useRef(0);

  const fetchWindow = useCallback(
    async (count: number) => {
      if (key === null) return;
      const seq = ++requestSeqRef.current;
      try {
        const page = await fetchPage({ limit: count });
        if (seq !== requestSeqRef.current) return;
        commit({
          key,
          items: page.items,
          nextCursor: page.hasMore ? page.nextCursor : null,
          error: null,
        });
      } catch (err) {
        if (seq !== requestSeqRef.current) return;
        if (stateRef.current.key === key) return;
        commit({
          key,
          items: [],
          nextCursor: null,
          error: err instanceof ApiClientError ? err.message : fallbackError,
        });
      }
    },
    [key, fetchPage, commit, fallbackError],
  );

  // First page on mount and whenever arguments change.
  useEffect(() => {
    requestSeqRef.current += 1;
    loadMoreSeqRef.current += 1;
    commit(EMPTY_LIST);
    setLoadingMore(false);
    void fetchWindow(pageSize);
  }, [fetchWindow, pageSize, commit]);

  const refresh = useCallback(async () => {
    if (key === null) return;
    const loaded = stateRef.current.key === key ? stateRef.current.items.length : 0;
    await fetchWindow(Math.min(maxPageSize, Math.max(pageSize, loaded)));
  }, [fetchWindow, key, maxPageSize, pageSize]);

  const loadMore = useCallback(() => {
    const cursor = stateRef.current.key === key ? stateRef.current.nextCursor : null;
    if (key === null || !cursor || loadingMore) return;
    const seq = requestSeqRef.current;
    const token = ++loadMoreSeqRef.current;
    setLoadingMore(true);
    void (async () => {
      try {
        const page = await fetchPage({ limit: pageSize, cursor });
        if (seq !== requestSeqRef.current) return;
        const prev = stateRef.current;
        if (prev.key !== key || prev.nextCursor !== cursor) return;
        const seen = new Set(prev.items.map((item) => item.id));
        commit({
          ...prev,
          items: [...prev.items, ...page.items.filter((item) => !seen.has(item.id))],
          nextCursor: page.hasMore ? page.nextCursor : null,
        });
      } catch {
        // Keep the list; the next click retries.
      } finally {
        if (token === loadMoreSeqRef.current) setLoadingMore(false);
      }
    })();
  }, [key, fetchPage, pageSize, loadingMore, commit]);

  useGlobalRealtimeSync({
    enabled: key !== null,
    debounceMs,
    onEvent: (event) => event.type === eventType,
    onRefresh: () => {
      void refresh();
    },
  });

  const current = key !== null && state.key === key ? state : (EMPTY_LIST as ListState<T>);
  return {
    items: current.items,
    loading: key !== null && state.key !== key,
    loadingMore: key !== null && loadingMore,
    error: current.error,
    hasMore: current.nextCursor !== null,
    loadMore,
    refresh,
  };
}

// ---------------------------------------------------------------------------
// Per-project resource index (All Docs / All Tables views)
// ---------------------------------------------------------------------------

export interface ProjectResourceIndex<T> {
  byProject: Record<string, T[]>;
  loading: boolean;
  loaded: boolean;
  failedProjectIds: string[];
}

interface IndexState<T> {
  key: string | null;
  byProject: Record<string, T[]>;
  failedProjectIds: string[];
}

const EMPTY_INDEX_STATE: IndexState<never> = { key: null, byProject: {}, failedProjectIds: [] };
const EMPTY_INDEX_RESULT: ProjectResourceIndex<never> = {
  byProject: {},
  loading: false,
  loaded: false,
  failedProjectIds: [],
};
const SEP = '\n';

export interface UseProjectResourceIndexOptions<T> {
  projects: Project[];
  enabled: boolean;
  fetchProjectItems: (projectId: string) => Promise<T[]>;
  eventType: WsGlobalEvent['type'];
  debounceMs: number;
}

export function useProjectResourceIndex<T>({
  projects,
  enabled,
  fetchProjectItems,
  eventType,
  debounceMs,
}: UseProjectResourceIndexOptions<T>): ProjectResourceIndex<T> {
  const idsKey = enabled
    ? projects
        .map((p) => p.id)
        .sort()
        .join(SEP)
    : null;

  const [state, setState] = useState<IndexState<T>>(EMPTY_INDEX_STATE);
  const stateRef = useRef<IndexState<T>>(EMPTY_INDEX_STATE);
  const commit = useCallback((next: IndexState<T>) => {
    stateRef.current = next;
    setState(next);
  }, []);
  const seqRef = useRef(0);

  const load = useCallback(async () => {
    if (idsKey === null) return;
    const seq = ++seqRef.current;
    const projectIds = idsKey ? idsKey.split(SEP) : [];
    const results = await Promise.allSettled(
      projectIds.map((projectId) => fetchProjectItems(projectId)),
    );
    if (seq !== seqRef.current) return;

    const previous = stateRef.current.byProject;
    const byProject: Record<string, T[]> = {};
    const failedProjectIds: string[] = [];
    results.forEach((result, i) => {
      const projectId = projectIds[i];
      if (result.status === 'fulfilled') {
        byProject[projectId] = result.value;
      } else if (previous[projectId]) {
        byProject[projectId] = previous[projectId];
      } else {
        failedProjectIds.push(projectId);
      }
    });
    commit({ key: idsKey, byProject, failedProjectIds });
  }, [idsKey, fetchProjectItems, commit]);

  useEffect(() => {
    if (idsKey === null) {
      seqRef.current += 1;
      commit(EMPTY_INDEX_STATE);
      return;
    }
    void load();
  }, [idsKey, load, commit]);

  useGlobalRealtimeSync({
    enabled: idsKey !== null,
    debounceMs,
    onEvent: (event) => event.type === eventType,
    onRefresh: () => {
      void load();
    },
  });

  return useMemo(() => {
    if (idsKey === null) return EMPTY_INDEX_RESULT;
    const current = new Set(idsKey ? idsKey.split(SEP) : []);
    const byProject: Record<string, T[]> = {};
    for (const [projectId, items] of Object.entries(state.byProject)) {
      if (current.has(projectId)) byProject[projectId] = items;
    }
    return {
      byProject,
      loading: state.key !== idsKey,
      loaded: state.key !== null,
      failedProjectIds: state.failedProjectIds.filter((id) => current.has(id)),
    };
  }, [idsKey, state]);
}
