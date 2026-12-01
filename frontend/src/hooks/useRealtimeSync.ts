/**
 * Unified WebSocket global-event + reconnect reconciliation hook.
 *
 * Per-user globals published while the socket is disconnected are never
 * replayed by the server. Every view or hook that listens to global WS events
 * wires through `useGlobalRealtimeSync` so both live updates and reconnect
 * recovery stay paired by construction.
 */

import { useEffect, useRef } from 'react';
import { persistentWebSocket, type WsGlobalEvent } from '../services/PersistentWebSocket';

export interface GlobalRealtimeSyncOptions {
  /** When false, no WS subscriptions are attached and pending timers are cleared. */
  enabled?: boolean;
  /**
   * Called for every per-user global WS event. Return `true` to schedule
   * `onRefresh` (subject to `debounceMs` / `maxWaitMs`); return `false` or
   * `undefined` when the event is irrelevant or was applied inline.
   */
  onEvent: (event: WsGlobalEvent) => boolean | void;
  /**
   * Called to reconcile state on WS reconnect and whenever `onEvent` returns
   * `true`.
   */
  onRefresh: () => void;
  /** Trailing debounce delay in ms (0 = immediate). Defaults to 0. */
  debounceMs?: number;
  /** Optional upper bound (ms) before flushing under continuous event bursts. */
  maxWaitMs?: number;
  /**
   * When true (default), WS reconnect triggers `onRefresh` immediately instead
   * of waiting for `debounceMs`. Set false to route reconnect through the same
   * trailing debounce timer.
   */
  reconnectImmediate?: boolean;
}

export function useGlobalRealtimeSync({
  enabled = true,
  onEvent,
  onRefresh,
  debounceMs = 0,
  maxWaitMs,
  reconnectImmediate = true,
}: GlobalRealtimeSyncOptions): void {
  const onEventRef = useRef(onEvent);
  const onRefreshRef = useRef(onRefresh);
  onEventRef.current = onEvent;
  onRefreshRef.current = onRefresh;

  useEffect(() => {
    if (!enabled) return;

    let timer: ReturnType<typeof setTimeout> | null = null;
    let burstStart: number | null = null;

    const clearTimer = () => {
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      burstStart = null;
    };

    const flush = () => {
      clearTimer();
      onRefreshRef.current();
    };

    const schedule = () => {
      if (debounceMs <= 0) {
        flush();
        return;
      }
      if (maxWaitMs !== undefined) {
        const now = Date.now();
        if (burstStart === null) burstStart = now;
        if (timer !== null) clearTimeout(timer);
        const wait = Math.min(
          debounceMs,
          Math.max(0, burstStart + maxWaitMs - now),
        );
        timer = setTimeout(flush, wait);
        return;
      }
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(flush, debounceMs);
    };

    const unsubscribeEvents = persistentWebSocket.onGlobalEvent((event) => {
      if (onEventRef.current(event) === true) {
        schedule();
      }
    });

    const unsubscribeReconnect = persistentWebSocket.onReconnect?.(() => {
      if (reconnectImmediate) {
        flush();
      } else {
        schedule();
      }
    });

    return () => {
      unsubscribeEvents();
      unsubscribeReconnect?.();
      clearTimer();
    };
  }, [enabled, debounceMs, maxWaitMs, reconnectImmediate]);
}
