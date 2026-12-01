/**
 * Self-contained badge for everything unanswered in the inbox: open action
 * requests, suggestions awaiting review (personal and project memories,
 * doc notes) and open system notifications.
 *
 * The open requests come from a one-shot REST fetch on mount, then the
 * persistent WS per-user global ``request_count_changed``, with the local
 * same-tab ``onRequestCountChange`` bus kept as a latency shortcut for
 * clicks in this tab (see open question 5 in 00062). The suggestion counts
 * are usePendingSuggestionCounts, shared with the inbox's Memories tab
 * label; the open notifications are useOpenNotificationCount, shared with
 * its Other tab label.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchActionRequestCounts } from '../../api/client';
import {
  totalPendingSuggestions,
  usePendingSuggestionCounts,
} from '../../hooks/usePendingSuggestionCounts';
import { useOpenNotificationCount } from '../../hooks/useOpenNotificationCount';
import { useGlobalRealtimeSync } from '../../hooks/useRealtimeSync';
import { onRequestCountChange } from '../../services/requestEvents';

export function RequestsBadge() {
  const [openRequests, setOpenRequests] = useState(0);
  const pendingSuggestions = usePendingSuggestionCounts();
  const openNotifications = useOpenNotificationCount();
  const inFlightRef = useRef(false);

  const loadCount = useCallback(async () => {
    if (inFlightRef.current) return;
    inFlightRef.current = true;
    try {
      const resp = await fetchActionRequestCounts();
      setOpenRequests(resp.counts.open);
    } catch {
      // Silently ignore fetch errors
    } finally {
      inFlightRef.current = false;
    }
  }, []);

  // One-shot fetch on mount.
  useEffect(() => {
    void loadCount();
  }, [loadCount]);

  // Local same-tab signal (e.g. immediate update after Approve/Deny in this tab).
  useEffect(() => {
    return onRequestCountChange(loadCount);
  }, [loadCount]);

  // Persistent WS: cross-tab + cross-device updates + reconnect recovery.
  useGlobalRealtimeSync({
    onEvent: (event) => {
      if (event.type !== 'request_count_changed') return false;
      const counts = event.counts ?? null;
      if (counts && typeof counts.open === 'number') {
        setOpenRequests(counts.open);
        return false;
      }
      return true;
    },
    onRefresh: () => {
      void loadCount();
    },
  });

  const count = openRequests + totalPendingSuggestions(pendingSuggestions) + openNotifications;
  if (count <= 0) return null;
  return <span className="requests-badge">{count > 9 ? '9+' : count}</span>;
}
