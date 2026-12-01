/**
 * Per-project doc lists for the unfiltered All Docs view.
 *
 * Delegates fan-out, staleness guards, debounced `doc_list_changed` refreshes,
 * and automatic WS reconnect recovery to `useProjectResourceIndex`.
 */

import { useCallback } from 'react';
import { DOCS_MAX_PAGE_SIZE, fetchDocs } from '../api/docsApi';
import type { Doc, Project } from '../api/types';
import { useProjectResourceIndex, type ProjectResourceIndex } from './useKeysetResource';

/** Quiet period after the last `doc_list_changed` before the re-fan-out. */
export const REFRESH_DEBOUNCE_MS = 600;

export type ProjectDocsIndex = ProjectResourceIndex<Doc>;

export function useProjectDocsIndex(projects: Project[], enabled: boolean): ProjectDocsIndex {
  const fetchProjectItems = useCallback(async (projectId: string) => {
    const response = await fetchDocs({ projectId, limit: DOCS_MAX_PAGE_SIZE });
    return response.docs;
  }, []);

  return useProjectResourceIndex<Doc>({
    projects,
    enabled,
    fetchProjectItems,
    eventType: 'doc_list_changed',
    debounceMs: REFRESH_DEBOUNCE_MS,
  });
}
