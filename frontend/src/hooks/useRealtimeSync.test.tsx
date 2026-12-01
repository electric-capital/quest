/**
 * Tests for unified client realtime sync (`useGlobalRealtimeSync`),
 * `conversationStore` LRU eviction, and O(N) `ChatPanel` message grouping /
 * model attribution (#271).
 */
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { MessageContent } from '../api/types';
import type { WsGlobalEvent } from '../api/wsTypes';
import { computeModelByIndex, groupConsecutiveToolCalls } from '../components/ChatPanel';
import { conversationStore, MAX_CACHED_CONVERSATIONS } from '../store/conversationStore';
import { useGlobalRealtimeSync } from './useRealtimeSync';

const mocks = vi.hoisted(() => {
  const globalHandlers = new Set<(e: WsGlobalEvent) => void>();
  const reconnectHandlers = new Set<() => void>();
  return {
    globalHandlers,
    reconnectHandlers,
    emitGlobal(event: WsGlobalEvent) {
      for (const h of Array.from(globalHandlers)) h(event);
    },
    emitReconnect() {
      for (const h of Array.from(reconnectHandlers)) h();
    },
  };
});

vi.mock('../services/PersistentWebSocket', () => ({
  persistentWebSocket: {
    onGlobalEvent: (handler: (e: WsGlobalEvent) => void) => {
      mocks.globalHandlers.add(handler);
      return () => {
        mocks.globalHandlers.delete(handler);
      };
    },
    onReconnect: (handler: () => void) => {
      mocks.reconnectHandlers.add(handler);
      return () => {
        mocks.reconnectHandlers.delete(handler);
      };
    },
  },
}));

describe('useGlobalRealtimeSync', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    mocks.globalHandlers.clear();
    mocks.reconnectHandlers.clear();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('triggers onRefresh on matching global events (with debounce) and immediately on reconnect', () => {
    const onRefresh = vi.fn();
    renderHook(() =>
      useGlobalRealtimeSync({
        debounceMs: 300,
        onEvent: (event) => event.type === 'doc_list_changed',
        onRefresh,
      }),
    );

    act(() => {
      mocks.emitGlobal({ type: 'table_list_changed' });
      mocks.emitGlobal({ type: 'doc_list_changed' });
      mocks.emitGlobal({ type: 'doc_list_changed' });
    });
    expect(onRefresh).not.toHaveBeenCalled();

    act(() => {
      vi.advanceTimersByTime(300);
    });
    expect(onRefresh).toHaveBeenCalledTimes(1);

    // Reconnect reconciles immediately by default.
    act(() => {
      mocks.emitReconnect();
    });
    expect(onRefresh).toHaveBeenCalledTimes(2);
  });

  it('respects maxWaitMs under continuous event bursts and cleans up on unmount', () => {
    const onRefresh = vi.fn();
    const { unmount } = renderHook(() =>
      useGlobalRealtimeSync({
        debounceMs: 200,
        maxWaitMs: 500,
        onEvent: (event) => event.type === 'table_changed',
        onRefresh,
      }),
    );

    act(() => {
      mocks.emitGlobal({ type: 'table_changed', table_id: 't1', updated_at: '1', schema_version: 1 });
      vi.advanceTimersByTime(150);
      mocks.emitGlobal({ type: 'table_changed', table_id: 't1', updated_at: '2', schema_version: 1 });
      vi.advanceTimersByTime(150);
      mocks.emitGlobal({ type: 'table_changed', table_id: 't1', updated_at: '3', schema_version: 1 });
      vi.advanceTimersByTime(200);
    });
    // Burst hit 500ms maxWaitMs even though events kept arriving every 150ms.
    expect(onRefresh).toHaveBeenCalledTimes(1);

    unmount();
    expect(mocks.globalHandlers.size).toBe(0);
    expect(mocks.reconnectHandlers.size).toBe(0);
  });
});

describe('conversationStore LRU eviction', () => {
  it('caps inactive non-streaming conversations while keeping streaming and pinned ones', () => {
    const streamingId = 'lru-streaming';
    const pinnedId = 'lru-pinned';
    conversationStore.startStreaming(streamingId);
    conversationStore.pinConversation(pinnedId);
    conversationStore.setMessages(pinnedId, []);

    for (let i = 0; i < MAX_CACHED_CONVERSATIONS + 15; i++) {
      const id = `lru-conv-${i}`;
      conversationStore.setMessages(id, [
        { role: 'user', content: `msg ${i}`, timestamp: '2026-01-01T00:00:00Z', seq: 1 } as MessageContent,
      ]);
    }

    expect(conversationStore.cachedCount).toBeLessThanOrEqual(MAX_CACHED_CONVERSATIONS);
    expect(conversationStore.isStreaming(streamingId)).toBe(true);
    expect(conversationStore.getConversationSnapshot(pinnedId).isLoaded).toBe(true);

    // Cleanup
    conversationStore.endStreaming(streamingId);
    conversationStore.unpinConversation(pinnedId);
  });
});

describe('ChatPanel O(N) grouping and model attribution', () => {
  it('pairs interleaved tool_use / tool_result entries and attributes models per turn', () => {
    const messages: MessageContent[] = [
      { role: 'user', content: 'q1', timestamp: '2026-01-01T00:00:00Z' },
      { role: 'assistant', type: 'tool_use', tool_name: 'a', tool_input: {}, tool_id: 't1', timestamp: '2026-01-01T00:00:01Z' },
      { role: 'assistant', type: 'tool_use', tool_name: 'b', tool_input: {}, tool_id: 't2', timestamp: '2026-01-01T00:00:02Z' },
      { role: 'assistant', type: 'tool_result', tool_id: 't2', tool_output: 'r2', timestamp: '2026-01-01T00:00:03Z' },
      { role: 'assistant', type: 'tool_result', tool_id: 't1', tool_output: 'r1', timestamp: '2026-01-01T00:00:04Z' },
      { role: 'assistant', content: 'answer 1', timestamp: '2026-01-01T00:00:05Z' },
      { type: 'stats', stats: { model: 'gemini-3-pro', input_tokens: 1, output_tokens: 1, duration_ms: 10, tool_calls: 2 }, timestamp: '2026-01-01T00:00:06Z' },
      { role: 'user', content: 'q2', timestamp: '2026-01-01T00:00:07Z' },
      { role: 'assistant', content: 'answer 2', timestamp: '2026-01-01T00:00:08Z' },
      { type: 'stats', stats: { model: 'claude-sonnet', input_tokens: 1, output_tokens: 1, duration_ms: 10, tool_calls: 0 }, timestamp: '2026-01-01T00:00:09Z' },
    ];

    const grouped = groupConsecutiveToolCalls(messages);
    expect(grouped[0]).toMatchObject({ kind: 'message', index: 0 });
    expect(grouped[1]).toMatchObject({ kind: 'tool_group' });
    if (grouped[1].kind === 'tool_group') {
      expect(grouped[1].items).toHaveLength(2);
      expect(grouped[1].items[0].toolUse.tool_id).toBe('t1');
      expect(grouped[1].items[0].toolResult?.tool_output).toBe('r1');
      expect(grouped[1].items[1].toolUse.tool_id).toBe('t2');
      expect(grouped[1].items[1].toolResult?.tool_output).toBe('r2');
    }

    const models = computeModelByIndex(messages);
    expect(models.get(5)).toBe('gemini-3-pro');
    expect(models.get(8)).toBe('claude-sonnet');
    expect(models.has(0)).toBe(false);
    expect(models.has(7)).toBe(false);
  });
});
