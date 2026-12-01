/**
 * Catchup / resync handling and suggestion counts in ``useConversation``.
 *
 * The hook owns the per-conversation subscription on the persistent socket
 * and turns the server's ``subscribed`` verdicts into store updates:
 * ``catchup`` applies the embedded rows, ``resync`` refetches the whole
 * conversation, ``message_appended`` tail-fetches past the last known seq.
 * It also keeps the pending doc-note suggestion count, seeded from the GET
 * payload and replaced by ``doc_note_suggestions_changed`` per-user globals.
 * The realtime singletons and the API client are mocked; the store is real.
 */
import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ConversationDetail, Message, MessageContent } from '../api/types';
import { conversationStore } from '../store/conversationStore';
import { useConversation } from './useConversation';

type Envelope = Record<string, unknown>;
type Handler = (event: Envelope) => void;
type TailResponse = { messages: Array<Record<string, unknown>>; last_message_seq: number };

const mocks = vi.hoisted(() => {
  const handlers = new Map<string, Set<Handler>>();
  const globals = new Set<Handler>();
  const reconnects = new Set<() => void>();
  const lastSeq = new Map<string, number>();
  return {
    handlers,
    globals,
    reconnects,
    lastSeq,
    fetchConversation: vi.fn<(id: string) => Promise<ConversationDetail>>(),
    fetchConversationTail: vi.fn<(id: string, afterSeq: number) => Promise<TailResponse>>(),
    subscribe: vi.fn<(id: string) => void>(),
    unsubscribe: vi.fn<(id: string) => void>(),
    syncRunState: vi.fn<(id: string, runActive: unknown) => void>(),
    attachToResumeStream: vi.fn<(id: string) => void>(),
    emit(conversationId: string, event: Envelope) {
      for (const h of Array.from(handlers.get(conversationId) ?? [])) h(event);
    },
    emitGlobal(event: Envelope) {
      for (const h of Array.from(globals)) h(event);
    },
    emitReconnect() {
      for (const h of Array.from(reconnects)) h();
    },
  };
});

vi.mock('../api/client', () => ({
  fetchConversation: mocks.fetchConversation,
  fetchConversationTail: mocks.fetchConversationTail,
  fetchConversationLoadedSkills: vi.fn(),
  ApiClientError: class ApiClientError extends Error {},
}));

vi.mock('../services/PersistentWebSocket', () => ({
  persistentWebSocket: {
    subscribe: (id: string) => mocks.subscribe(id),
    unsubscribe: (id: string) => mocks.unsubscribe(id),
    onConversationEvent: (conversationId: string, handler: Handler) => {
      let set = mocks.handlers.get(conversationId);
      if (!set) {
        set = new Set();
        mocks.handlers.set(conversationId, set);
      }
      set.add(handler);
      return () => {
        mocks.handlers.get(conversationId)?.delete(handler);
      };
    },
    onGlobalEvent: (handler: Handler) => {
      mocks.globals.add(handler);
      return () => {
        mocks.globals.delete(handler);
      };
    },
    onReconnect: (handler: () => void) => {
      mocks.reconnects.add(handler);
      return () => {
        mocks.reconnects.delete(handler);
      };
    },
    getLastSeq: (id: string) => mocks.lastSeq.get(id) ?? 0,
    setLastSeq: (id: string, seq: number) => {
      mocks.lastSeq.set(id, Math.max(seq, mocks.lastSeq.get(id) ?? 0));
    },
  },
}));

vi.mock('../services/WebSocketManager', () => ({
  webSocketManager: {
    syncRunState: (id: string, runActive: unknown) => mocks.syncRunState(id, runActive),
    attachToResumeStream: (id: string) => mocks.attachToResumeStream(id),
    sendMessage: vi.fn(),
    onConversationRenamed: () => () => {},
  },
}));

let counter = 0;

function message(role: Message['role'], content: string, seq: number): Message {
  return { role, content, timestamp: `2026-01-01T00:00:${String(seq).padStart(2, '0')}Z`, seq };
}

function detail(id: string, messages: Message[], overrides: Partial<ConversationDetail> = {}): ConversationDetail {
  const last = messages.length > 0 ? messages[messages.length - 1].seq ?? 0 : 0;
  return {
    id,
    user_id: 1,
    created_at: '2026-01-01T00:00:00Z',
    messages,
    last_message_seq: last,
    ...overrides,
  };
}

function rows(id: string): Array<[string, string, number | undefined]> {
  return (conversationStore.getConversation(id).messages as Message[]).map((m) => [m.role, m.content, m.seq]);
}

/**
 * Mount the hook against a two-message conversation and wait for the load.
 * ``overrides`` extend the GET payload; ``prime`` runs against the fresh id
 * before the hook mounts (to put stale state in the store).
 */
async function mountLoaded(
  overrides: Partial<ConversationDetail> = {},
  prime?: (id: string) => void,
) {
  counter += 1;
  const id = `conv-${counter}`;
  prime?.(id);
  mocks.fetchConversation.mockResolvedValueOnce(
    detail(id, [message('user', 'hi', 1), message('assistant', 'hello', 2)], overrides),
  );
  const rendered = renderHook(() => useConversation(id));
  await waitFor(() => expect(rendered.result.current.isLoaded).toBe(true));
  return { id, ...rendered };
}

function resetMocks() {
  mocks.fetchConversation.mockReset();
  mocks.fetchConversationTail.mockReset();
  mocks.subscribe.mockReset();
  mocks.unsubscribe.mockReset();
  mocks.syncRunState.mockReset();
  mocks.attachToResumeStream.mockReset();
  mocks.handlers.clear();
  mocks.globals.clear();
  mocks.reconnects.clear();
  mocks.lastSeq.clear();
}

describe('useConversation realtime reconciliation', () => {
  beforeEach(resetMocks);

  it('loads the conversation, seeds the subscribe baseline and subscribes', async () => {
    const { id, result } = await mountLoaded();

    expect(mocks.fetchConversation).toHaveBeenCalledTimes(1);
    expect(mocks.subscribe).toHaveBeenCalledWith(id);
    expect(mocks.lastSeq.get(id)).toBe(2);
    expect(result.current.messages).toHaveLength(2);
    expect(rows(id)).toEqual([
      ['user', 'hi', 1],
      ['assistant', 'hello', 2],
    ]);
  });

  it('an up_to_date ack only reconciles the run state', async () => {
    const { id } = await mountLoaded();

    act(() => {
      mocks.emit(id, { type: 'subscribed', conversation_id: id, mode: 'up_to_date', current_seq: 2, run_active: true });
    });

    expect(mocks.syncRunState).toHaveBeenCalledWith(id, true);
    expect(mocks.fetchConversation).toHaveBeenCalledTimes(1);
    expect(mocks.fetchConversationTail).not.toHaveBeenCalled();
    expect(rows(id)).toHaveLength(2);
  });

  it('applies a catchup payload in seq order and reconciles the optimistic bubble', async () => {
    const { id } = await mountLoaded();

    // The user sent "again" just before the socket dropped: the bubble is
    // still optimistic when the reconnect catchup delivers its row.
    act(() => {
      conversationStore.addMessage(id, {
        role: 'user',
        content: 'again',
        timestamp: '2026-01-01T00:01:00Z',
        optimistic: true,
        client_send_id: 'send-1',
      } as MessageContent);
    });

    act(() => {
      mocks.emit(id, {
        type: 'subscribed',
        conversation_id: id,
        mode: 'catchup',
        current_seq: 4,
        run_active: false,
        // Out of order on purpose: insertion is by seq, not arrival order.
        messages: [message('assistant', 'late reply', 4), message('user', 'again', 3)],
      });
    });

    expect(mocks.syncRunState).toHaveBeenCalledWith(id, false);
    expect(mocks.fetchConversation).toHaveBeenCalledTimes(1);
    expect(rows(id)).toEqual([
      ['user', 'hi', 1],
      ['assistant', 'hello', 2],
      ['user', 'again', 3],
      ['assistant', 'late reply', 4],
    ]);
    const reconciled = conversationStore.getConversation(id).messages[2] as Message;
    expect(reconciled.optimistic).toBeUndefined();
    expect(reconciled.client_send_id).toBeUndefined();
  });

  it('a resync ack refetches the whole conversation and re-seeds the baseline', async () => {
    const { id } = await mountLoaded();
    mocks.fetchConversation.mockResolvedValueOnce(
      detail(id, [message('user', 'hi', 1), message('assistant', 'hello', 2), message('user', 'more', 10)]),
    );

    act(() => {
      mocks.emit(id, { type: 'subscribed', conversation_id: id, mode: 'resync', run_active: false });
    });

    await waitFor(() => expect(mocks.fetchConversation).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(rows(id)).toHaveLength(3));
    expect(rows(id)[2]).toEqual(['user', 'more', 10]);
    expect(mocks.lastSeq.get(id)).toBe(10);
  });

  it('a server-pushed resync event (bus overflow) takes the same recovery path', async () => {
    const { id } = await mountLoaded();
    mocks.fetchConversation.mockResolvedValueOnce(
      detail(id, [message('user', 'hi', 1), message('assistant', 'rewritten', 2)]),
    );

    act(() => {
      mocks.emit(id, { type: 'resync', conversation_id: id });
    });

    await waitFor(() => expect(mocks.fetchConversation).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(rows(id)[1]).toEqual(['assistant', 'rewritten', 2]));
  });

  it('message_appended tail-fetches past lastAppliedSeq without skipping batched seqs or re-fetching duplicates', async () => {
    const { id } = await mountLoaded();
    // PersistentWebSocket may advance its lastSeq to 5 before dispatching
    // (batched/skipped seqs 3 and 4). useConversation must anchor tail fetch
    // on its locally applied seq (2), NOT lastKnown - 1 (4).
    mocks.lastSeq.set(id, 5);
    mocks.fetchConversationTail.mockResolvedValueOnce({
      messages: [
        message('user', 'q2', 3) as unknown as Record<string, unknown>,
        message('assistant', 'a2', 4) as unknown as Record<string, unknown>,
        message('assistant', 'tail', 5) as unknown as Record<string, unknown>,
      ],
      last_message_seq: 5,
    });

    act(() => {
      mocks.emit(id, { type: 'message_appended', conversation_id: id, seq: 5 });
    });

    expect(mocks.fetchConversationTail).toHaveBeenCalledWith(id, 2);
    await waitFor(() => expect(rows(id)).toHaveLength(5));
    expect(rows(id).map((r) => r[2])).toEqual([1, 2, 3, 4, 5]);

    // A duplicate delivery of seq <= lastAppliedSeq is skipped without a redundant fetch.
    act(() => {
      mocks.emit(id, { type: 'message_appended', conversation_id: id, seq: 5 });
    });
    expect(mocks.fetchConversationTail).toHaveBeenCalledTimes(1);
    expect(rows(id)).toHaveLength(5);
  });

  it('coalesces concurrent message_appended bursts into a single follow-up tail fetch', async () => {
    const { id } = await mountLoaded();
    let resolveFirst!: (val: TailResponse) => void;
    const firstPromise = new Promise<TailResponse>((resolve) => {
      resolveFirst = resolve;
    });
    mocks.fetchConversationTail
      .mockReturnValueOnce(firstPromise)
      .mockResolvedValueOnce({
        messages: [
          message('assistant', 'm4', 4) as unknown as Record<string, unknown>,
          message('assistant', 'm5', 5) as unknown as Record<string, unknown>,
        ],
        last_message_seq: 5,
      });

    act(() => {
      mocks.emit(id, { type: 'message_appended', conversation_id: id, seq: 3 });
      mocks.emit(id, { type: 'message_appended', conversation_id: id, seq: 4 });
      mocks.emit(id, { type: 'message_appended', conversation_id: id, seq: 5 });
    });
    expect(mocks.fetchConversationTail).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveFirst({
        messages: [message('assistant', 'm3', 3) as unknown as Record<string, unknown>],
        last_message_seq: 3,
      });
    });

    await waitFor(() => expect(mocks.fetchConversationTail).toHaveBeenCalledTimes(2));
    expect(mocks.fetchConversationTail).toHaveBeenLastCalledWith(id, 3);
    await waitFor(() => expect(rows(id)).toHaveLength(5));
  });

  it('unsubscribes when switching away and drops stale loadConversation responses on rapid switches', async () => {
    counter += 1;
    const idA = `conv-${counter}`;
    counter += 1;
    const idB = `conv-${counter}`;

    let resolveA!: (val: ConversationDetail) => void;
    const promiseA = new Promise<ConversationDetail>((resolve) => {
      resolveA = resolve;
    });
    mocks.fetchConversation
      .mockReturnValueOnce(promiseA)
      .mockResolvedValueOnce(
        detail(idB, [message('user', 'b-msg', 1)], { custom_name: 'Conv B', origin: 'slack' }),
      );

    const onModelLoaded = vi.fn();
    const { result, rerender, unmount } = renderHook(
      ({ cid }) => useConversation(cid, { onModelLoaded }),
      { initialProps: { cid: idA } },
    );

    expect(mocks.subscribe).toHaveBeenCalledWith(idA);

    // Rapidly switch to B before A resolves.
    rerender({ cid: idB });
    expect(mocks.unsubscribe).toHaveBeenCalledWith(idA);
    expect(mocks.subscribe).toHaveBeenCalledWith(idB);

    await waitFor(() => expect(result.current.isLoaded).toBe(true));
    expect(result.current.customName).toBe('Conv B');
    expect(result.current.origin).toBe('slack');

    // Now stale response for A arrives late: must NOT overwrite B's state or
    // leave A stuck loading.
    await act(async () => {
      resolveA(
        detail(idA, [message('user', 'a-msg', 1)], {
          custom_name: 'Stale A',
          model: 'stale-model',
          origin: 'web',
        }),
      );
    });

    expect(result.current.customName).toBe('Conv B');
    expect(result.current.origin).toBe('slack');
    expect(onModelLoaded).not.toHaveBeenCalled();
    expect(conversationStore.getConversationSnapshot(idA).isLoading).toBe(false);

    unmount();
    expect(mocks.unsubscribe).toHaveBeenCalledWith(idB);
  });

  it('reconciles non-seq state on WebSocket reconnect', async () => {
    const { id, result } = await mountLoaded({ pending_memory_suggestions: 1 });
    mocks.fetchConversation.mockResolvedValueOnce(
      detail(id, [message('user', 'hi', 1), message('assistant', 'hello', 2)], {
        pending_memory_suggestions: 4,
      }),
    );

    act(() => {
      mocks.emitReconnect();
    });

    await waitFor(() => expect(result.current.pendingMemorySuggestions).toBe(4));
  });

  it('a headless resume_started enters the streaming state', async () => {
    const { id } = await mountLoaded();

    act(() => {
      mocks.emit(id, { type: 'resume_started', conversation_id: id });
    });

    expect(mocks.attachToResumeStream).toHaveBeenCalledWith(id);
  });
});

describe('useConversation pending doc-note suggestions', () => {
  beforeEach(resetMocks);

  it('seeds the count from the GET payload into the hook and the store', async () => {
    const { id, result } = await mountLoaded({ pending_doc_note_suggestions: 3 });

    expect(result.current.pendingDocNoteSuggestions).toBe(3);
    expect(conversationStore.getConversation(id).pendingDocNoteSuggestions).toBe(3);
  });

  it('a payload without the field seeds 0', async () => {
    const { id, result } = await mountLoaded({}, (fresh) => {
      conversationStore.setPendingDocNoteSuggestions(fresh, 4);
    });

    expect(result.current.pendingDocNoteSuggestions).toBe(0);
    expect(conversationStore.getConversation(id).pendingDocNoteSuggestions).toBe(0);
  });

  it('a resync ack re-reads the count', async () => {
    const { id, result } = await mountLoaded({ pending_doc_note_suggestions: 1 });
    mocks.fetchConversation.mockResolvedValueOnce(
      detail(id, [message('user', 'hi', 1), message('assistant', 'hello', 2)], { pending_doc_note_suggestions: 4 }),
    );

    act(() => {
      mocks.emit(id, { type: 'subscribed', conversation_id: id, mode: 'resync', run_active: false });
    });

    await waitFor(() => expect(result.current.pendingDocNoteSuggestions).toBe(4));
    expect(conversationStore.getConversation(id).pendingDocNoteSuggestions).toBe(4);
  });

  it('a server-pushed resync event re-reads the count, and a missing field resets it to 0', async () => {
    const { id, result } = await mountLoaded({ pending_doc_note_suggestions: 2 });
    mocks.fetchConversation.mockResolvedValueOnce(
      detail(id, [message('user', 'hi', 1), message('assistant', 'hello', 2)], { pending_doc_note_suggestions: 5 }),
    );

    act(() => {
      mocks.emit(id, { type: 'resync', conversation_id: id });
    });

    await waitFor(() => expect(result.current.pendingDocNoteSuggestions).toBe(5));

    mocks.fetchConversation.mockResolvedValueOnce(
      detail(id, [message('user', 'hi', 1), message('assistant', 'hello', 2)]),
    );
    act(() => {
      mocks.emit(id, { type: 'resync', conversation_id: id });
    });

    await waitFor(() => expect(mocks.fetchConversation).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(result.current.pendingDocNoteSuggestions).toBe(0));
  });

  it('a doc_note_suggestions_changed global for this conversation replaces the count', async () => {
    const { id, result } = await mountLoaded({ pending_doc_note_suggestions: 1 });

    act(() => {
      mocks.emitGlobal({ type: 'doc_note_suggestions_changed', conversation_id: id, pending_count: 2, total_pending: 5 });
    });
    expect(result.current.pendingDocNoteSuggestions).toBe(2);
    expect(conversationStore.getConversation(id).pendingDocNoteSuggestions).toBe(2);

    act(() => {
      mocks.emitGlobal({ type: 'doc_note_suggestions_changed', conversation_id: id, pending_count: 0, total_pending: 3 });
    });
    expect(result.current.pendingDocNoteSuggestions).toBe(0);
  });

  it('ignores the event for another conversation or without a numeric pending_count', async () => {
    const { id, result } = await mountLoaded({ pending_doc_note_suggestions: 1 });

    act(() => {
      mocks.emitGlobal({ type: 'doc_note_suggestions_changed', conversation_id: 'someone-else', pending_count: 9, total_pending: 9 });
      mocks.emitGlobal({ type: 'doc_note_suggestions_changed', pending_count: 9, total_pending: 9 });
      mocks.emitGlobal({ type: 'doc_note_suggestions_changed', conversation_id: id, pending_count: '9', total_pending: 9 });
      mocks.emitGlobal({ type: 'doc_note_suggestions_changed', conversation_id: id, total_pending: 9 });
      mocks.emitGlobal({ type: 'doc_note_suggestions_changed', conversation_id: id, pending_count: null, total_pending: 9 });
    });

    expect(result.current.pendingDocNoteSuggestions).toBe(1);
    expect(conversationStore.getConversation(id).pendingDocNoteSuggestions).toBe(1);
  });

  it('each suggestions event updates only its own count', async () => {
    const { id, result } = await mountLoaded({
      pending_memory_suggestions: 1,
      pending_project_memory_suggestions: 2,
      pending_doc_note_suggestions: 3,
    });
    expect(result.current.pendingMemorySuggestions).toBe(1);
    expect(result.current.pendingProjectMemorySuggestions).toBe(2);
    expect(result.current.pendingDocNoteSuggestions).toBe(3);

    act(() => {
      mocks.emitGlobal({ type: 'project_memory_suggestions_changed', conversation_id: id, pending_count: 7, total_pending: 7 });
    });
    expect(result.current.pendingProjectMemorySuggestions).toBe(7);
    expect(result.current.pendingDocNoteSuggestions).toBe(3);
    expect(result.current.pendingMemorySuggestions).toBe(1);

    act(() => {
      mocks.emitGlobal({ type: 'doc_note_suggestions_changed', conversation_id: id, pending_count: 8, total_pending: 8 });
    });
    expect(result.current.pendingDocNoteSuggestions).toBe(8);
    expect(result.current.pendingProjectMemorySuggestions).toBe(7);
    expect(result.current.pendingMemorySuggestions).toBe(1);

    act(() => {
      mocks.emitGlobal({ type: 'memory_suggestions_changed', conversation_id: id, pending_count: 6, total_pending: 6 });
    });
    expect(result.current.pendingMemorySuggestions).toBe(6);
    expect(result.current.pendingDocNoteSuggestions).toBe(8);
    expect(result.current.pendingProjectMemorySuggestions).toBe(7);
  });
});
