/**
 * Data layer for AutoProject folders (GET /app/api/autoprojects/folders).
 *
 * Mirrors useAutoProjects: fetches on mount while enabled, refreshes on the
 * `autoproject_list_changed` realtime global (debounced) and on socket
 * reconnect, drops superseded responses, and keeps the previous list on screen
 * if a background refresh fails.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { listAutoProjectFolders } from '../api/autoprojectsApi';
import { ApiClientError } from '../api/request';
import type { AutoProjectFolder } from '../api/types';
import { persistentWebSocket } from '../services/PersistentWebSocket';
import { AUTOPROJECTS_REFRESH_DEBOUNCE_MS } from './useAutoProjects';

export interface UseAutoProjectFoldersOptions {
  /** False (gate closed) = no fetch and an empty list. */
  enabled?: boolean;
}

export interface AutoProjectFoldersList {
  folders: AutoProjectFolder[];
  loading: boolean;
  error: string | null;
  refresh: () => Promise<void>;
}

interface FoldersState {
  loaded: boolean;
  folders: AutoProjectFolder[];
  error: string | null;
}

const EMPTY: FoldersState = { loaded: false, folders: [], error: null };

export function useAutoProjectFolders({
  enabled = true,
}: UseAutoProjectFoldersOptions = {}): AutoProjectFoldersList {
  const [state, setState] = useState<FoldersState>(EMPTY);
  const stateRef = useRef<FoldersState>(EMPTY);
  const commit = useCallback((next: FoldersState) => {
    stateRef.current = next;
    setState(next);
  }, []);
  const requestSeqRef = useRef(0);

  const refresh = useCallback(async () => {
    if (!enabled) return;
    const seq = ++requestSeqRef.current;
    try {
      const response = await listAutoProjectFolders();
      if (seq !== requestSeqRef.current) return;
      commit({ loaded: true, folders: response.folders, error: null });
    } catch (err) {
      if (seq !== requestSeqRef.current) return;
      if (stateRef.current.loaded) return;
      commit({
        loaded: true,
        folders: [],
        error: err instanceof ApiClientError ? err.message : 'Failed to load folders',
      });
    }
  }, [enabled, commit]);

  useEffect(() => {
    requestSeqRef.current += 1;
    commit(EMPTY);
    void refresh();
  }, [refresh, commit]);

  useEffect(() => {
    if (!enabled) return;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const schedule = () => {
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => {
        timer = null;
        void refresh();
      }, AUTOPROJECTS_REFRESH_DEBOUNCE_MS);
    };
    const unsubscribeEvents = persistentWebSocket.onGlobalEvent((event) => {
      if (event.type === 'autoproject_list_changed') schedule();
    });
    const unsubscribeReconnect = persistentWebSocket.onReconnect(schedule);
    return () => {
      unsubscribeEvents();
      unsubscribeReconnect();
      if (timer !== null) clearTimeout(timer);
    };
  }, [enabled, refresh]);

  if (!enabled) {
    return { folders: [], loading: false, error: null, refresh };
  }
  return {
    folders: state.folders,
    loading: !state.loaded,
    error: state.error,
    refresh,
  };
}
