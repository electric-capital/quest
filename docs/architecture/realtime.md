# Realtime (Persistent Multiplexed WebSocket)

## Overview

A single persistent WebSocket per browser session carries every realtime signal from the backend to the web UI: subscribe / unsubscribe / catchup / resync against any conversation the user owns, the `send_message` and `stop` control plane, durable per-conversation events (`message_appended` with monotonic `seq`), transient streaming events (text deltas, sub-agent updates), and per-user globals (open-request count badge, conversation list mutations, wait-handle resolutions).

This is the channel that lets resumed runs (memory accept, action-request approve, slack debounce flush) push their continuation to a viewing tab without a reload, lets a Slack-driven conversation stream live in the web UI, lets a second tab observe a turn driven from the first, and lets the open-request badge update without polling.

## Key Files

### Backend (`chat/realtime/`)

- `chat/realtime/socket.py` -- the `WS /app/api/stream` endpoint (`stream_endpoint`). Spawns a reader / writer / heartbeat / subscription-sweep coroutine quartet per connection (`_reader_loop`, `_writer_loop`, `_heartbeat_loop`, `_subscription_sweep_loop`).
  - Owns `_handle_subscribe`, `_handle_unsubscribe`, `_handle_send_message`, `_handle_stop`, plus the per-connection subscription deadline map (used for TTL-based eviction; see [Subscription Protocol](#subscription-protocol)), delegating active-run tracking to `ConversationRunManager` (`chat/run_manager.py`) and execution plumbing to `RunHarness` (`chat/run_harness.py`).
  - The timing constants (the heartbeat's `PING_INTERVAL_SECONDS` / `PONG_DEADLINE_SECONDS`, `AUTH_REVALIDATE_INTERVAL_SECONDS`, the subscription `SUBSCRIPTION_TTL_SECONDS` / `SUBSCRIPTION_SWEEP_INTERVAL_SECONDS`) and the custom `CLOSE_*` WebSocket close codes (one per close cause: auth failure, heartbeat timeout, queue overflow, internal error) are at the top of the file.
- `chat/run_manager.py` -- `ConversationRunManager` (`run_manager`) keyed by `conversation_id`: atomic `reserve()`, `attach_task()`, `is_run_active()`, `has_active_run()`, `cancel_run()`, and `shutdown_all()` (called from `quest.py` lifespan teardown before `async_engine.dispose()`).
- `chat/run_harness.py` -- `RunHarness` shared across all six run entrypoints for flushing, transient mirroring, paired lifecycle envelopes, uniform `CancelledError` cleanup, and terminal one-shot session eviction.
- `chat/realtime/bus.py` -- `Bus` singleton with two channel namespaces (per-conversation and per-user). `SubscriberQueue` is a bounded `asyncio.Queue` (capacity `DEFAULT_QUEUE_MAXSIZE`) with two sticky overflow flags consumed by the writer loop. `connected_user_ids()` snapshots the users with at least one live connection, for install-wide fan-out of a per-user event (Quest Docs everyone shares).
- `chat/realtime/replay_buffer.py` -- per-conversation deque ring buffer (`DEFAULT_BUFFER_MAXLEN` entries). `slice(after_seq)` returns `[]` (up to date), a non-empty list (catchup window), or `None` (gap too large -- caller responds `resync`). `contiguous_slice()` serves `/tail` (see [Replay Buffer](#replay-buffer)). `eviction_loop()` is a background coroutine spawned from FastAPI lifespan; it sweeps every `EVICTION_SWEEP_INTERVAL_SECONDS` and drops conversations with no subscribers and no appends in the last `IDLE_EVICTION_SECONDS`.
- `chat/realtime/events.py` -- typed envelope helpers, one `make_<event_type>()` per envelope type (the per-user globals, the durable `message_appended`, the transient streaming envelopes and the TTL eviction notice); the field set of each envelope is the helper's signature.
- `chat/_flush_helper.py` -- `make_flush_callback()` is the single fan-out point for durable events. After `ChatStorage.append_structured_messages()` succeeds, the closure calls `chat.storage._publish_appended_to_bus()` for every newly-stamped `(seq, message)` pair.
- `chat/storage.py` -- `_publish_appended_to_bus()` is the shared helper called from both `append_message()` (single-message path used by user-message-at-turn-start) and `make_flush_callback()` (structured-message batch path). It pushes into `replay_buffer` and publishes `message_appended` to the bus. Failures are best-effort; they never roll back the disk write.
- `chat/routes/conversations.py` -- `GET /conversations/{id}` returns `last_message_seq` so the client can subscribe with a usable `last_seq` right after hydration; `GET /conversations/{id}/tail?after_seq=N` returns the message tail each `message_appended` triggers.
- `db/models.py:Conversation` -- the `last_message_seq` integer column (non-nullable, zero on both the server and application side so pre-migration rows start unstamped). Cached high-water mark; the JSON file is the source of truth for the actual seq stamped on each message.
- `db/conversation_store.py` -- `record_messages_appended()` mirrors the high-water seq into the DB. `_conversation_to_dict` includes `last_message_seq`. `get_conversation_meta()` is what `_handle_subscribe` reads to compute `current_seq` without re-reading the file.
- `alembic/versions/2a4c7e9b1d3f_add_last_message_seq_to_conversations.py` -- adds the column; `quest.py:lifespan` backfills it from the files, since the migration cannot portably read JSON.
- `quest.py` -- registers `chat.realtime.socket.router` and spawns `chat.realtime.replay_buffer.eviction_loop()` from the lifespan.

### Backend publish sites (per-user globals)

Every publisher is a best-effort `bus.publish_to_user(...)` wrapped in try/except so a publish failure never breaks the underlying write:

- `chat/action_request_routes.py` -- on resolve, publishes `wait_handle_resolved` (linked handle) and `request_count_changed` (recomputed open count); executing a `create_routine`/`edit_routine` request additionally publishes `routine_list_changed {project_id}` so the sidebar's routine list refreshes (no `conversation_id` on the envelope, so it routes to global handlers without an FE allow-list entry). On create, the dispatch handler in `chat/gemini_api/turn_tools.py` publishes `request_count_changed` after the `action_requests` row is inserted.
- `chat/wait_handle_routes.py` and `chat/connect_request_routes.py` -- on their resolve endpoints, publish `wait_handle_resolved`.
- `chat/slack_driven_runtime.py` -- `_flush_after()` publishes `wait_handle_resolved` on slack_reply resolve.
- `chat/wait_handles/wait_timer.py` -- on timeout flip, publishes `wait_handle_resolved` with `status="timed_out"`.
- `chat/gemini_api/session.py` -- `cancel_pending_wait_handles_for_conversation` publishes a `wait_handle_resolved` envelope with `status="cancelled"` per row it flips, so the persistent-WS `{op:"stop"}` handler unlocks the FE composer across tabs without waiting for a tail refetch. See [Wait Handles -- Composer Sync](wait-handles.md#composer-sync).
- `chat/routes/conversations.py` -- the `_publish_list_changed()` helper publishes `conversation_list_changed` after each create / archive / unarchive / rename / model PATCH.
- `chat/memory_suggestions.py` -- `publish_changed()` publishes `memory_suggestions_changed {conversation_id, pending_count, total_pending}` after the `suggest_memory` tool registers a suggestion and after every accept / dismiss (tool handler and REST routes alike), so the composer bubble on every tab shows the conversation's current pending count and the inbox badge the user's total. See [Memory Suggestions](memory-suggestions.md).
- `chat/docs/note_suggestions.py` -- `publish_changed()` publishes `doc_note_suggestions_changed {conversation_id, pending_count, total_pending}`, the Quest Doc notes twin of `memory_suggestions_changed`, whenever a conversation's pending doc note suggestions change, also when a doc delete takes them with it. See [Doc Note Suggestions](doc-notes-review.md#realtime).
- `chat/notifications.py` -- `publish_changed()` publishes `notifications_changed {open_count}` when a notification is created or dismissed ([Notifications](notifications.md)).
- `chat/unread.py` -- `publish_changed()` publishes `conversation_unread_changed` when a run ends or a client acknowledges a conversation ([Conversation Unread State](conversation-unread.md)).
- `chat/slack_socket_mode.py` -- `_handle_top_level_dm` publishes `conversation_list_changed` after the `slack_conversations` row is created.
- `chat/gemini_api/tool_handlers/_common.py` -- the shared `_publish_file_list_changed` helper is called from each workspace-mutating tool handler on the success path: the write / edit handlers of both file tool families (`write_workspace_file`, `edit_workspace_file`, `write_file`, `edit_file`), `copy_file`, `_handle_download_drive_file`, `_handle_google_export_doc`, `_handle_run_script`, `_handle_run_python` (plugin file-download handlers like the GitHub plugin's `github_get_job_log` call the same helper). Failed writes do not emit. The caller passes the scope explicitly:
  - `write_file` / `edit_file` publish the scope of the path's space (`chat://` -> `"conversation"`, `proj://` -> `"project"`, `autoproject://` -> `"autoproject"` with `autoproject_id`); `copy_file` publishes the destination's scope only (also after an `OSError` mid-copy, since part of a folder merge may have been written).
  - The `*_workspace_file` tools, downloads, exports and plugin downloads always publish `scope="conversation"`: they write the conversation workspace, project conversations included (`project_id` is still carried).
  - The two container tools (`run_script`, `run_python`, `_publish_mount_changes()` in `chat/gemini_api/tool_handlers/sandbox.py`) emit `scope: "conversation"` plus `scope: "project"` in project conversations or `scope: "autoproject"` in AutoProject runs (the `/project` and `/autoproject` mounts are writable) after every container run (timeouts and non-zero exits included; skipped only when podman or the image is missing) because the model code could have written zero or many files through the `:Z` / `:z` mounts and a cheap diff is not available.
- `chat/file_routes.py` -- the local `_publish_file_list_changed()` helper is called from the mutating REST routes so a write driven from one tab refreshes file browsers in any other tab the same user has open: conversation routes publish `scope="conversation"`, the `/projects/{id}/files` routes `scope="project"` with `conversation_id: null`, the `/autoprojects/{id}/files` routes `scope="autoproject"`, the copy routes one event per scope.
- `chat/docs/events.py` -- the Quest Docs globals `doc_list_changed`, `doc_changed {doc_id, updated_at}` and `doc_notes_changed {doc_id, instructions_version, memories_version}`, sent to the doc's **audience**: the owner plus every direct share recipient (`doc_audience()`), and, when the doc has an "everyone" share row, every user connected right now (`bus.connected_user_ids()` in `chat/realtime/bus.py`). That broadcast is not filtered by the recipients' gates, and an account deletion sends none of them (see [Quest Docs -- Known Limitations](quest-docs.md#known-limitations)). `doc_changed` normally carries the row's new `updated_at`; `updated_at: null` (`publish_doc_gone_or_access_changed_to()`) means "this doc's existence or your access to it changed; re-fetch", for the changes that do not bump `updated_at`, and is always sent before that change's `doc_list_changed`. `doc_notes_changed` always comes alone, from `publish_notes_changed()` in `chat/docs/service.py` ([Doc Notes -- Realtime](doc-notes.md#realtime)). Who publishes what: the module docstring and [Quest Docs API -- Realtime Events](../api/quest-docs-api.md#realtime-events). Event-loop thread only: never from inside `asyncio.to_thread`. See [Quest Docs](quest-docs.md#realtime).
- `chat/autoprojects/events.py` -- the AutoProjects globals `autoproject_list_changed` and `autoproject_changed {autoproject_id, event_seq, brief_version, active_run}`, to the owner only; its module docstring lists the publishers. See [AutoProjects -- Realtime Events](autoprojects.md#realtime-events).
- `chat/tables/events.py` -- the Quest Tables globals `table_list_changed` / `table_changed {table_id, updated_at, schema_version}`, on the Quest Docs pattern (audience, null `updated_at` and order); its module docstring lists the publishers. See [Quest Tables -- Realtime Events](quest-tables.md#realtime-events).

### Frontend

- `frontend/src/services/PersistentWebSocket.ts` -- `PersistentWebSocketClient` singleton (`persistentWebSocket`). Owns:
  - the socket lifecycle, exponential-backoff reconnect (`RECONNECT_BASE_MS` doubling up to `RECONNECT_CAP_MS`), the client-originated ping every `CLIENT_PING_INTERVAL_MS`,
  - the inbound-frame watchdog (`WATCHDOG_DEADLINE_MS`, ticked every `WATCHDOG_TICK_MS` -- a tick much shorter than the deadline so it still fires under background-tab `setTimeout` throttling),
  - per-conversation `lastSeqByConversation` map persisted to `sessionStorage` under `LAST_SEQ_STORAGE_KEY`,
  - and a per-conversation `subscriptionRefreshTimers` map of `setInterval` handles that re-issue `subscribe` every `SUBSCRIPTION_REFRESH_INTERVAL_MS` (shorter than the server-side `SUBSCRIPTION_TTL_SECONDS`) while the conversation stays in the `subscribed` map so the server-side TTL never lapses.
  - the `subscribed` map, which counts holders per conversation: every `subscribe` adds one, every `unsubscribe` takes one away, and the wire `unsubscribe` goes out only when the last holder leaves (`resubscribe` re-sends without a new hold),
  - and `onReconnect` handlers, fired on every open after the first, because per-user globals published while no socket was open are not replayed; views fed by globals (the AutoProject hooks, `FileBrowser`) re-fetch there.
  - The public surface is the class's public methods (connect / disconnect, subscribe / unsubscribe / resubscribe, `send`, the global, per-conversation and reconnect handler registrations, and the last-seq accessors); all the constants above sit at the top of the file.
- `frontend/src/services/WebSocketManager.ts` -- thin compatibility shim over `persistentWebSocket`. Translates per-conversation transient events (`text_delta`, `sub_agent_*`) into the existing `streamingMessages` UI contract, bundles streaming text deltas into a synthetic `text` message at the next `message_appended` flush boundary, handles `subscription_expired` by clearing the streaming buffer for that conversation (so the next durable `message_appended` boundary triggers a tail fetch and rebuilds canonical state), and forwards `sendMessage` / `stopStreaming` to the persistent socket.
- `frontend/src/api/config.ts` -- `endpoints.persistentStream()` builds the `WS /app/api/stream` URL (with `ws://` / `wss://` protocol picked from `window.location.protocol`).
- `frontend/src/api/client.ts` -- `fetchConversationTail(conversationId, afterSeq)` hits `GET /conversations/{id}/tail?after_seq=N`.
- `frontend/src/contexts/AuthContext.tsx` -- calls `persistentWebSocket.connect()` once when `isAuthenticated` becomes true and `disconnect()` on logout / account-delete.
- `frontend/src/hooks/useConversation.ts` -- subscribes to `onConversationEvent(conversationId, ...)` on mount, records `response.last_message_seq` from `fetchConversation` so the first subscribe carries a usable `last_seq`, fetches the tail on each `message_appended` event, hands the fetched rows to `conversationStore.insertMessagesBySeq` so racing tail-fetches stay in disk order regardless of resolve order, and reconciles optimistic user bubbles in-place.
  - The effect cleanup detaches the per-conversation event handler but does NOT send a wire `unsubscribe`; the conversation just stays subscribed on the server until the TTL expires (or the WS closes). This ensures transient `text_delta` events emitted while the user is on a different conversation still land in `conversationStore[id]` instead of being dropped, so coming back mid-stream produces a complete in-progress bubble.
  - The same seq-ordered insert runs on `subscribed` envelopes with `mode: "catchup"`.
  - It also copies the `pending_count` of this conversation's suggestion-count globals (`memory_suggestions_changed`, `project_memory_suggestions_changed`, `doc_note_suggestions_changed`) into the store.
- `frontend/src/components/sidebar/RequestsBadge.tsx` -- `RequestsBadge` and `RequestsView.tsx` subscribe for `request_count_changed`; `hooks/usePendingSuggestionCounts.ts` follows the three `*_suggestions_changed` globals for both. The sidebar's list data hooks `frontend/src/hooks/useTopLevelConversations.ts` and `frontend/src/hooks/useProjectConversations.ts` subscribe for `conversation_list_changed`; `frontend/src/hooks/useProjectRoutines.ts` re-fetches a project's routines on `routine_list_changed`.
- `frontend/src/components/ActionRequestMessage.tsx` -- subscribes for `wait_handle_resolved` whose `request_id` matches `message.request_id` and updates status / feedback; `ConnectRequestMessage.tsx` likewise by `handle_id`.
- `frontend/src/hooks/useDocs.ts`, `useProjectDocsIndex.ts` and `useDoc.ts` (same directory) -- `doc_list_changed` and `doc_changed` ([Quest Docs -- Realtime consumers](quest-docs.md#realtime-consumers)). `useDocNotes.ts` -- `doc_notes_changed` and null-`updated_at` `doc_changed` for its own doc, and `doc_note_suggestions_changed` ([Doc Notes -- Frontend](doc-notes.md#frontend)).
- `useTables.ts`, `useProjectTablesIndex.ts`, `useTable.ts` and `useTableChanges.ts` (same directory) -- likewise for `table_list_changed` and `table_changed` ([Quest Tables Frontend](quest-tables-frontend.md#realtime-consumers)).
- `useAutoProjects.ts`, `useAutoProject.ts`, `useAutoProjectRuns.ts` and `useAutoProjectRun.ts` (same directory) -- `autoproject_list_changed` and `autoproject_changed`; `useAutoProjectRunActivity.ts` holds the active run's conversation channel and releases it when the run ends ([AutoProjects Frontend -- Activity and Subscriptions](autoprojects-frontend.md#activity-and-subscriptions)).
- `frontend/src/components/FileBrowser.tsx` -- subscribes for `file_list_changed` and filters by the card's own `source` (`fileListEventMatchesSource()`): a Chat Files card (`{kind: 'conversation', id}`) refreshes on `scope === "conversation"` with a matching `conversation_id`, a Project Files card (`{kind: 'project', id}`) on `scope === "project"` with a matching `project_id` -- so a project-space write from any sibling conversation, the project routes or a copy refreshes every open Project Files card of that project, while a chat-space write refreshes only that conversation's Chat Files card.
  - A short debounce (`FILE_LIST_REFRESH_DEBOUNCE_MS`) coalesces bursts of writes within a single turn into one `silentRefresh()` call.

## Subscription Protocol

Client ops (sent as JSON):

- `{op: "subscribe", conversation_id, last_seq}` -- subscribe to a conversation channel and reconcile against the client's known seq. The client persists `last_seq` per conversation in `sessionStorage`. Each `subscribe` op records (or refreshes) a per-`(connection, conversation)` deadline of `now + SUBSCRIPTION_TTL_SECONDS` on the server. Re-subscribing is idempotent and just pushes the deadline forward, which is exactly how the FE keeps inactive subs alive (see below).
- `{op: "unsubscribe", conversation_id}` -- explicit teardown, sent only when the last client-side holder of the conversation releases it (the AutoProject activity line); `useConversation` never releases, so tab switching does NOT fire this op.
- `{op: "send_message", conversation_id, message, ...}` -- start a model run on this conversation. Mirrors the historical per-turn WS message envelope; the optional fields are the keys `_handle_send_message` reads off the envelope (the client-side shape is `WebSocketSendMessage` in `frontend/src/api/types.ts`). Notes on the less obvious ones:
  - `attachments` is the array of composer-pasted image refs returned by `POST /conversations/{id}/composer-attachments` (see [Chat API -- Composer Attachments](../api/chat-api.md#composer-attachments)).
  - `flags` is the optional out-of-band per-conversation flag selection from the composer Flags popover (a list of strings, honored first-message-only, validated against `KNOWN_FLAGS` and merged with any `%%flags` magic line; see [Conversation Flags -- Composer UI](conversation-flags.md#composer-ui-out-of-band-selection)).
  - `attached_filenames` is the optional list of workspace-relative names of generic files the composer just uploaded for this turn (via the existing `POST /files/upload` route -- distinct from the `attachments` image path).
  - `_handle_send_message` validates it is a list of non-empty strings, forwards it through `_run_send_message` into `run_conversation_turn`, and the names surface only in that turn's `<message_metadata>` block (no per-turn workspace enumeration; see [Gemini API -- Message Metadata Wrapping](gemini-api.md#message-metadata-wrapping)).
  - Server-side validation in `_handle_send_message` allows empty `message` text when at least one attachment is present, caps the `attachments` count (the literal in that function, matching the composer's `MAX_COMPOSER_ATTACHMENTS`), and re-validates each ref's `mime_type` against its `_ALLOWED_MIMES` local (the raster types the composer paste handler accepts) and `workspace_path` (no `..` segments).
  - The user is also re-read fresh from the DB before the run starts; a deleted user row rejects the send with `reason: "user_not_found"` (see [Fresh User Per Turn](#fresh-user-per-turn)).
  - The optional `expensive_resume_acknowledged: true` field marks that the user clicked through the expensive-resume warning card; without it, a non-first-message send into a flagged long-idle/long-context conversation is rejected with `reason: "expensive_resume_unacknowledged"` (see [Expensive-Resume Warning](expensive-resume.md)). See [Message Attachments](#message-attachments).
- `{op: "stop", conversation_id}` -- cancel any in-flight run for the conversation and cancel pending wait handles; ignored for a conversation the user does not own.
- `{op: "ping"}` / `{op: "pong"}` -- liveness. The server pings every `PING_INTERVAL_SECONDS`; any inbound frame on the client side bumps the watchdog deadline.

Server reply to `subscribe` (single envelope, three modes):

- `mode: "up_to_date"` -- client's `last_seq >= server.last_seq`; start streaming live.
- `mode: "catchup"` -- gap fits in the replay buffer; envelope carries `messages: [...]` with each message body and its `seq` stamp.
- `mode: "resync"` (with a `reason` string naming the branch that downgraded it: the two replay-buffer verdicts in `_handle_subscribe` -- see [Replay Buffer](#replay-buffer) -- or the writer loop's queue overflow -- see [Backpressure](#backpressure)) -- gap exceeds the buffer or queue overflowed. Client refetches `GET /conversations/{id}` and takes `last_seq` from it.

Every mode also carries the conversation's unread seqs ([Conversation Unread State](conversation-unread.md#realtime)) and `run_active: bool` -- whether a model run is streaming on the conversation right now (`is_run_active()` in `chat/realtime/socket.py`, delegating to `run_manager.is_run_active()` across WS sends, wait-handle resumes past their hold gates, scheduled routines, Slack runs, cross-user subagents, and inference API runs). See [Run-State Reconcile on Subscribe](#run-state-reconcile-on-subscribe).

Live envelopes the server emits on a subscribed channel:

- Durable: `message_appended {conversation_id, seq}`. The client's `lastSeqByConversation` map is updated on receipt and the new tail is fetched via REST.
- Transient: `text_delta {conversation_id, content}`, `sub_agent_tool_use`, `sub_agent_tool_result`, `sub_agent_finished`, plus run-lifecycle envelopes:
  - `send_message_accepted {conversation_id, seq, client_send_id?}` (sent ONLY to the sending connection right after the user row is appended and before the run task starts; the sender's delivery receipt -- see [Delivery Receipt and Failed Sends](#delivery-receipt-and-failed-sends)),
  - `resume_started {conversation_id}` (a headless wait-handle resume began streaming on this conversation; the FE enters the same streaming/stop composer state as a local send until the paired `send_message_finished` arrives -- see [Wait Handles](wait-handles.md#suspend--resume)),
  - `send_message_finished {interrupted, error}` (published by both the WS send path and the headless resume; `error: true` when the run raised; the durable error bubble arrives separately as a persisted `{"type": "error"}` message via `message_appended` -- see [Conversation Loop -- Error Surfacing](gemini-api.md#error-surfacing) -- and the FE uses the flag to skip the success desktop notification),
  - `send_message_rejected {reason}`, where `reason` is
    - `"already_running"` for the per-conversation send-lock,
    - `"read_only_conversation"` for subagent, inference API, and Slack conversations,
    - `"attachments_unsupported_during_resume"` when a composer-paste send lands on a conversation whose saved SDK history still has a dangling tool_use (see [Message Attachments](#message-attachments)),
    - `"user_not_found"` when the user row no longer exists at the fresh per-turn re-read (see [Fresh User Per Turn](#fresh-user-per-turn)),
    - `"expensive_resume_unacknowledged"` when a non-first-message send into a flagged long-idle/long-context conversation lacks the `expensive_resume_acknowledged: true` envelope field (see [Expensive-Resume Warning](expensive-resume.md)),
    - or, on an AutoProject run conversation, the AutoProject service's refusal code ([AutoProjects API -- Starting a Run](../api/autoprojects-api.md#starting-a-run)),
  - `stop_acknowledged`,
  - the TTL-eviction envelope `subscription_expired {conversation_id}` (see [Subscription TTL](#subscription-ttl-and-refresh)),
  - and pass-through `conversation_updated` and `error`.
  - None of these carry a `seq`; a late subscriber misses any in-flight ones but folds the next `message_appended` flush into history.
- Per-user globals: the envelopes of the `make_*` helpers in `chat/realtime/events.py` that the [publish sites](#backend-publish-sites-per-user-globals) send, each with its helper's field set. Two conventions the helpers enforce: `file_list_changed`'s `scope` is set explicitly by the publisher (a member of `FILE_LIST_SCOPES`, `make_file_list_changed` raises otherwise) and never derived from `project_id`; `doc_changed` and `table_changed` with a null `updated_at` mean the item's existence or the receiver's access changed. The Quest Docs and Quest Tables envelopes carry no `conversation_id`, so they reach the global handlers without an allow-list entry (consumers listed under [Frontend](#frontend)). `file_list_changed` carries one but is per-user-scoped, because project-scoped writes must reach sibling-conversation tabs that don't subscribe to the triggering conversation.

The frontend tells per-conversation envelopes from per-user globals by their `conversation_id`, except for the globals that carry one too (`conversation_list_changed`, `file_list_changed`, the memory and doc-note suggestion counts and the like), which the explicit allow-list `isPerUserGlobalWithConversationId` in `PersistentWebSocket.handleMessage` names. A global that carries a `conversation_id` without an entry there reaches only that conversation's handlers, never the global ones.

## Run-State Reconcile on Subscribe

The run-lifecycle envelopes `resume_started` / `send_message_finished` are transient: one published while a tab's socket was down (network blip, watchdog `forceReconnect`, a server heartbeat close after an event-loop stall) is gone for good. The durable rows still arrive through the reconnect `catchup`, so before this reconcile a run that ended during the gap left the tab with its final answer on screen but the "Generating response..." spinner and the locked composer in place until a page reload -- the client's only signal that a run had ended was the transient envelope it never received.

`WebSocketManager.syncRunState(conversationId, run_active)` runs on every `subscribed` ack, from both `useConversation`'s handler (the viewed conversation) and the streaming buffer's own handler (a conversation whose `ChatPanel` is unmounted while the user is on another screen, drained by the `SUBSCRIPTION_REFRESH_INTERVAL_MS` subscribe refresh):

- `run_active: false` while the tab is streaming -- the run is over: drain the buffer like an abandoned send (no synthetic "interrupted" marker; a stopped run persists its own durable marker, which the catchup delivered) and fire `onStreamComplete`. Skipped while a tracked send is still awaiting its `send_message_accepted` receipt: the hook subscribes and sends back-to-back on a fresh conversation, so the ack for that subscribe is computed before the server has registered the run.
- `run_active: true` while the tab is idle -- a run this tab did not start, or lost track of across a reconnect / page reload, is streaming: enter the same streaming/stop composer state as a `resume_started` (`attachToResumeStream`) so the composer shows the stop button instead of offering a send the server would reject with `already_running`. This is also what makes a page reload mid-run, or a second tab, show the spinner.
- Field absent (older server) -- no-op.

`RunHarness` clears the `streaming` flag on `ConversationRunManager` in the same event-loop step that publishes `send_message_finished` (with zero `await`s in between), so an ack computed after that publish never reports a finished run as live. Pre-spawn reservations and held resumes (sibling cards pending, stopped card) stay reserved in `run_manager` with `streaming=False` until they publish `resume_started`, so they enforce mutual exclusion without latching a streaming state on clients.

---

## Subscription TTL and Refresh

A subscription is a per-`(connection, conversation)` server-side deadline rather than a lifecycle-bound resource. Each `subscribe` op writes `now + SUBSCRIPTION_TTL_SECONDS` into the connection's deadline map (replacing any prior value, so re-subscribing simply pushes the deadline forward). `_subscription_sweep_loop` runs every `SUBSCRIPTION_SWEEP_INTERVAL_SECONDS`; for each entry whose deadline has passed it calls `bus.unsubscribe_conversation(...)` and emits a transient `{type: "subscription_expired", conversation_id}` envelope to that connection.

The frontend keeps an interested subscription alive by re-issuing `subscribe` every `SUBSCRIPTION_REFRESH_INTERVAL_MS` (`frontend/src/services/PersistentWebSocket.ts`) for every conversation in `PersistentWebSocket`'s `subscribed` map, regardless of which conversation the user is currently viewing. The refresh interval is deliberately shorter than the server's `SUBSCRIPTION_TTL_SECONDS` so a healthy client never lets a subscription lapse. The React lifecycle does NOT fire `unsubscribe` on tab switch / unmount: the cleanup only detaches the per-conversation event handler, so transient `text_delta` events on the away-conversation keep landing while the user is briefly elsewhere.

When the client receives `subscription_expired` for a conversation that is still in its `subscribed` map, `WebSocketManager` clears the streaming buffer for that conversation. Canonical state is rebuilt the next time a `message_appended` flush boundary lands and the existing tail-fetch / `insertMessagesBySeq` path runs. If the client wants to keep observing the conversation past the eviction it just re-subscribes (the refresh `setInterval` does this automatically while the conv stays in `subscribed`); the next `subscribe` op is reconciled like any other, replying `up_to_date` / `catchup` / `resync` against `last_seq`.

The explicit `{op: "unsubscribe"}` op is for genuine teardown -- it removes the subscription from the bus and from the connection's deadline map -- and the client sends it only when a conversation's last holder releases it.

## Seq Allocation

`chat_history.json` is the source of truth: every appended message is stamped with a per-conversation monotonic `seq` inside the same write that appends it. `conversations.last_message_seq` is a denormalised cache so the subscribe handler can answer `up_to_date` / `catchup` / `resync` without re-reading the file.

`append_message()` (single-message path) and `append_structured_messages()` (batch path) in `chat/storage.py` share `_append_to_transcript()`. Under a per-conversation `asyncio.Lock` (appends to one conversation land in call order; other conversations proceed), a worker thread does one parse, takes the high-water from it (`_seq_high_water_from()`: the max `seq`, or `len(messages)` for a pre-migration file without stamps), stamps, and rewrites once. One DB session (`record_messages_appended()`) then advances `last_message_seq`, `last_message_at` and `auto_title`. Both paths return `(seq, message)` pairs, so the bus publish advertises a seq the disk already records. A started append finishes even if its caller is cancelled (`run_to_completion()`), so the flush counter and the publish match the disk.

Every `chat_history.json` writer replaces the file atomically with compact JSON (`write_json_atomic()`) under the conversation's `threading.Lock`; the synchronous writers on the event loop (notice flags, action-request status) take it too, so nothing interleaves with a threaded append and readers never see a partial file.

The bus publish happens AFTER both writes succeed. A DB-write failure after a successful file write is recovered on the next append, which overwrites the DB column from the file's high-water.

## Replay Buffer

In-memory only. Per-conversation `collections.deque` (capacity `DEFAULT_BUFFER_MAXLEN`) of `(seq, message)` pairs, plus a per-conversation last-append timestamp for idle eviction. Append path is `_publish_appended_to_bus` -> `replay_buffer.append`. Slice path is `_handle_subscribe` -> `replay_buffer.slice(after_seq)`:

- empty deque or `after_seq >= latest` -- return `[]` (caller answers `up_to_date` if the DB seq matches, or downgrades to `resync` with reason `buffer_unavailable` if the DB seq is ahead but the buffer was evicted).
- `after_seq + 1 < earliest_seq` -- return `None` (caller answers `resync` with reason `buffer_evicted`).
- otherwise -- return the messages with `seq > after_seq`.

`append` stores a JSON round-trip copy of each row, identical to what a file read returns.

The second consumer is `GET /conversations/{id}/tail`, which every open tab fetches on each `message_appended`. After the ownership check, `get_conversation_tail` (`chat/routes/conversations.py`) calls `contiguous_slice(after_seq, last_message_seq)`, which answers only when the buffered seqs run without a hole from `after_seq + 1` to the conversation row's high-water seq (its docstring lists the `None` cases). On `None`, or when the window holds a row rewritten in place on resolve (`_REWRITTEN_IN_PLACE_TYPES` in `chat/routes/conversations.py`: approval and connect cards, AutoProject questions), the route reads the file in a worker thread.

After a server restart the buffer is empty, the DB still has `last_message_seq`, and the chat history file has the durable bodies, so every reconnecting client gets `resync` and recovers via REST. The `eviction_loop` background task drops buffers with no subscribers and no appends for `IDLE_EVICTION_SECONDS` so the memory footprint stays bounded across many long-lived but inactive conversations.

## Send Lock and Stop Semantics

`ConversationRunManager` (`chat/run_manager.py`) is the single per-conversation registry of active runs across all six entrypoints. `_handle_send_message` calls `run_manager.reserve()` synchronously before crossing any pre-flight `await` (attachments resume check, expensive-resume gate, flag persistence, AutoProject run start, message append, fresh user reload); a racing tab or overlapping origin is rejected immediately with `{type: "send_message_rejected", reason: "already_running"}`. A failed pre-flight releases the reservation in `finally`; once the task is spawned, `attach_task()` binds release to task completion (success, error, or cancel).

The reverse guard in `maybe_kick_resume` (`chat/wait_handles/resume.py`) defers via `run_manager.add_done_callback()` while any run or pre-spawn reservation holds the conversation, preventing interleaved appends on the shared in-memory session.

In practice the `already_running` rejection is a backstop rather than the primary UX: `RunHarness` publishes paired `resume_started` / `send_message_finished` envelopes and mirrors transient events (`text_delta`, sub-agent updates) on the conversation channel for headless runs (resumes, scheduled routines, Slack runs, cross-user subagents, inference runs), so viewing tabs enter the streaming/stop composer state while any run is active. See [Wait Handles -- Suspend / Resume](wait-handles.md#suspend--resume).

`_handle_stop` first checks that the user owns the conversation (`get_conversation_meta`): `ConversationRunManager` is keyed by conversation id alone, so a stop for anyone else's conversation is ignored without a reply. Then it

- cancels the active run in `run_manager` via `cancel_conversation_runs()` (`reason="user_stop"`), covering WS sends, headless resumes, scheduled routines, Slack runs, cross-user subagents, and inference runs; `RunHarness`'s `CancelledError` handler saves the interrupted SDK history, evicts the session, appends the durable `interrupted` marker, flushes, and publishes `send_message_finished {interrupted: true}`,
- unconditionally calls `cancel_pending_wait_handles_for_conversation()` so a stop click on a sentinel-suspended run (where the model task already returned cleanly) still flips dangling rows to `cancelled`,
- and marks an AutoProject run `stopped`, also a `waiting` one with no live turn (`stop_autoproject_run()`, [AutoProjects -- Stop, Failure and Settling](autoprojects.md#stop-failure-and-settling)).

It replies a `stop_acknowledged` envelope so the client UI can clear its "thinking" spinner immediately.

Only `stop` (or server shutdown via `run_manager.shutdown_all()`) cancels a run; a socket drop never does. The run task is tracked by `ConversationRunManager`, not owned by the connection: when a socket closes (reload, navigation, network loss), the teardown in `stream_endpoint` only removes that connection's subscriptions and the run keeps going. Its durable events still reach `chat_history.json` through the flush callback whether or not anyone is subscribed (bus publish failures are swallowed), so a reconnecting tab recovers through catchup or `resync` plus REST. Binding the run to the socket that started it was rejected because a page reload or a phone losing signal would then discard a long turn mid-flight.

## Fresh User Per Turn

The persistent WS is held open for the whole browser session and is never re-handshaked when the user connects/disconnects a data source in Settings. Because of this, `_handle_send_message` in `chat/realtime/socket.py` re-reads the user fresh from the DB via `get_user_by_id(conn.user_id)` at the start of every `send_message` turn and threads that fresh dict into `_run_send_message` instead of the connect-time `conn.user` snapshot. It also refreshes `conn.user` so any later snapshot consumer benefits from the fresh read.

This is a correctness invariant, not an optimization: credential/connection-gated decisions made inside a run -- `system:*` skill gates, the connected-services enumeration in the system prompt, `authed_get` token loaders, and sub-agent spawns -- must never depend on connection-cached user state. The DB is authoritative and is read fresh each turn.

Without it, a service connected after the tab's WebSocket opened would stay invisible to the model until a page reload, although Settings > Data Connections (which reads the user fresh) shows it connected.

Failure handling: a missing user row (deleted account) rejects the send with `{type: "send_message_rejected", reason: "user_not_found"}`. A failed lookup closes the connection as `auth_revoked`.

## Heartbeat and Auth

The ping / pong-deadline loop (`_heartbeat_loop`) uses `PING_INTERVAL_SECONDS` / `PONG_DEADLINE_SECONDS`. Every `AUTH_REVALIDATE_INTERVAL_SECONDS`, `_revalidate_auth` re-reads the cookie via `get_user_from_cookie` and checks admission. Revoked / expired cookies, lost admission, or identity changes close the socket with `CLOSE_AUTH_FAILED`; the client probes `GET /app/api/me` to reconnect or enter the `AuthContext` sign-in flow.

`_reader_loop` checks fresh admission before control messages; sends recheck
before model launch. Lookup failures close the connection. See
[Authentication](auth.md#admission-checks).

The client runs its own watchdog independent of the OS TCP layer. `WATCHDOG_DEADLINE_MS` is the deadline; `lastFrameAt` is bumped on every inbound message; the watchdog ticks every `WATCHDOG_TICK_MS` so background-tab `setTimeout` throttling still leaves room before the deadline. On deadline, `forceReconnect()` tears down the (probably half-open) socket and the existing `onclose` handler triggers reconnect. The client also sends its own `{op: "ping"}` every `CLIENT_PING_INTERVAL_MS` so any reverse proxy / NAT idle timeout sees traffic in both directions; the server replies with `{type: "pong"}` and bumps its own `last_pong_at` so client-driven liveness counts.

Auth on the persistent WS: signed session cookie first (honouring impersonation `imp` via `auth/session.get_user_from_cookie`), then `?api_key=` query param fallback, then `chat.auth.check_user_allowed` against the user's email. See [Admin Impersonation](admin-impersonation.md) and [Auth](auth.md).

## Backpressure

`SubscriberQueue.put_nowait` is non-blocking. On `QueueFull` the queue's `overflowed` (per-user channel) and `overflowed_conversations` (per-conversation channel) sticky flags are set. The writer loop checks them on the next drain:

- per-conversation overflow -- emits `{type: "resync", conversation_id, reason: "queue_overflow"}` and clears the marker so the client recovers via REST.
- per-user overflow -- emits an `error` envelope carrying `CLOSE_QUEUE_OVERFLOW` as its `code` and `queue_overflow` as its `error`, then closes the socket; the client reconnects from scratch.

This bounds memory per slow consumer and keeps a stuck tab from holding up everyone else.

## Delivery Receipt and Failed Sends

`persistentWebSocket.send()` returns `false` when the socket is closed, and a half-open socket (a backgrounded phone with the radio off) accepts `ws.send` into the browser buffer for up to the `WATCHDOG_DEADLINE_MS` watchdog deadline without the frame ever reaching the server. Neither case produces a server reply, so without a receipt an unsent message would leave the optimistic bubble and the stop button hanging until a reload silently wiped them.

Two pieces close that gap:

- **Server receipt.** `_handle_send_message` sends the SENDING connection `send_message_accepted {conversation_id, seq, client_send_id?}` immediately after `ChatStorage.append_message` returns and before the run task is created. `client_send_id` is an opaque string from the request envelope echoed verbatim (omitted when absent or not a non-empty string); `seq` is the user row's seq. No receipt is ever sent when the append fails (the existing `append_failed` error envelope goes out instead), so a receipt always means the row is on disk. `message_appended` still fans out to every subscriber as before; the receipt is the sender-only signal that its own frame arrived.
- **Client tracking.** `useConversation.sendMessage` stamps each optimistic bubble with a `client_send_id` and `WebSocketManager.sendMessage` keeps a `PendingSend` (the exact envelope) keyed by it.
  - A `send()` that returns `false` fails the send at once (`send_failed: "not_connected"`). Otherwise a timer (`SEND_ACK_TIMEOUT_MS` in `frontend/src/services/sendAck.ts`, generous against a loaded server's append time) waits for the receipt; on expiry, if the bubble is still unstamped (no receipt AND no reconciling row via catchup / tail-fetch), the send is failed with `send_failed: "unconfirmed"`.
  - Failing a send ends the streaming state without the synthetic "interrupted" marker (same teardown as `send_message_rejected`) and leaves the bubble in place, dimmed, with an inline notice and **Retry** / **Discard** buttons (`Message.tsx`). Retry re-dispatches the identical envelope under the same `client_send_id` (bubble text preserved, failed state cleared while in flight); Discard drops the bubble and the tracking.
  - A receipt that lands after the failure (slow rather than lost) clears the failed state and re-enters the streaming state via `attachToResumeStream` so the run's events render. `send_message_rejected` removes the in-flight tracked bubble by id and leaves parked failed sends alone.

The `client_send_id` and `send_failed` fields are client-only and never persisted (the server ignores `client_send_id` beyond echoing it).

## Optimistic Reconciliation

The user-message bubble is rendered optimistically by `useConversation.sendMessage` with `optimistic: true` so the UI is responsive before the server's `message_appended` round-trip arrives. When the server-side `message_appended` event lands, the conversation hook fetches the new tail (the user message has now been stamped with a `seq`) and reconciles the optimistic placeholder in-place: same content, now with `seq` and timestamp, no duplicate. If the optimistic flag is missing on a `message_appended`-driven append (e.g. the tab is observing a turn driven by a different tab), the new bubble is folded into the messages list via `insertMessagesBySeq`.

`insertMessagesBySeq` (in `frontend/src/store/conversationStore.ts`) merges newly-fetched rows at their seq position, dedupes against existing seqs, and keeps non-seq'd optimistic placeholders pinned to the tail. This is what guarantees disk-order rendering when separate `message_appended` events trigger overlapping tail-fetches that resolve out-of-order (a small `stats` row fetch landing first would otherwise render above the assistant text).

## Streaming-to-Finalized Swap

On the primary tab (the one driving the run), `WebSocketManager.handlePersistentEvent` calls `conversationStore.finalizeStreamingTextInPlace(conversationId, seq)` whenever a `message_appended` event carries a `seq`. If `partialResponse` is non-empty -- i.e. an assistant text bubble was streaming -- this synthesises a persisted text row at the event's `seq`, marks it `synthetic`, inserts it at the seq-ordered position, and clears `partialResponse` in a single store update.

When the tail-fetch lands, `insertMessagesBySeq` replaces the synthetic entry in place at the same `seq` (preserving array index, React key, and DOM node) so React reconciles the canonical row's timestamp and metadata into the existing bubble instead of unmount + remount. Tool boundaries (where `partialResponse` is empty) and subscribed (non-primary) tabs (which never accumulate `partialResponse`) take the plain canonical-insert path with no synthetic.

## Sub-Agent Events

Sub-agent events (`sub_agent_tool_use`, `sub_agent_tool_result`, `sub_agent_finished`) are transient on the wire -- they ride the per-conversation channel during a live run. Persistence happens at the parent `tool_result` flush boundary: `run_conversation_turn()` attaches the accumulated sub-agent events to the parent message's `sub_agent_tool_calls` array.

So a viewer who joins mid-`agent_task_parallel` misses the live sub-agent stream, but on the next `message_appended` for the parent `tool_result`, the REST tail-fetch hydrates the full sub-agent tree from the persisted message. Every event carries `parent_tool_id` + `agent_name` so the FE groups them under the right 1st-level agent row.

### Nested (2nd-level) Sub-Agent Events

When a 1st-level sub-agent spawns a 2nd-level sub-agent via `agent_task_nested` (only in a `nested_subagents` conversation -- see [Conversation Flags](conversation-flags.md) and [Gemini API -- Nested Sub-Agents](gemini-api.md#nested-sub-agents)), the same three event types carry extra fields so the FE can render the grandchild one extra indent level deep:

- The `agent_task_nested` call is emitted as a **NODE** `sub_agent_tool_use` (under the 1st-level agent's `parent_tool_id`) carrying `nested_agent_id` (stable id for the node + its grandchild events), `nested_agent_name`, and `nested_agent_model`. A matching NODE `sub_agent_tool_result` carries `nested_agent_id` + `nested_agent_status` (`success` / `error`) to flip the node from RUNNING to its terminal badge -- this resolves even when the grandchild never spawned (e.g. a rejected model).
- The 2nd-level agent's own `sub_agent_tool_use` / `sub_agent_tool_result` / `sub_agent_finished` events carry `nested_parent_id == nested_agent_id` so the FE nests its tool calls under the node rather than flat under the 1st-level row.

The field shapes are in `frontend/src/api/types.ts` (`SubAgentToolUseMessage`, `SubAgentToolResultMessage`, `SubAgentFinishedMessage`, `PersistedSubAgentEvent`). The live path (`frontend/src/services/WebSocketManager.ts`) and the reload-hydration path (`frontend/src/hooks/useConversation.ts`) both key a 2nd-level `sub_agent_finished` under `nested_parent_id` (falling back to `parent_tool_id` for normal 1st-level agents) so the nested node's badge resolves on reload. Rendering is in `frontend/src/components/ToolUseMessage.tsx` (see [Frontend Architecture](frontend.md)).

## Live Updates Replace Polling

The badges, lists and cards follow events, not timers: `RequestsBadge` and `RequestsView` load their count once and then follow `request_count_changed`; an action-request card flips on `wait_handle_resolved` scoped by `request_id`; the sidebar lists refresh on `conversation_list_changed`; and `FileBrowser` refreshes on `file_list_changed` mid-turn, after each workspace mutation, rather than at the end of a turn. The one poll left is the project drill-down's (`PROJECT_CONVERSATIONS_POLL_INTERVAL_MS` in `frontend/src/hooks/useProjectConversations.ts`), because the scheduler creates routine-run conversations without publishing `conversation_list_changed`.

## Message Attachments

The chat composer accepts raster images pasted from the clipboard (the types in `ALLOWED_PASTE_MIME_TYPES` in `frontend/src/components/Composer.tsx`) and ships them on the next `send_message` as lightweight refs. The end-to-end is:

1. The FE paste handler in `frontend/src/components/Composer.tsx` (`handlePaste`) filters `event.clipboardData.items` by `ALLOWED_PASTE_MIME_TYPES`, queues each as a `PastedImage` with a local `URL.createObjectURL` preview, enforces `MAX_COMPOSER_ATTACHMENTS` (same file), and surfaces inline rejection notices for unsupported MIME types.
2. On send, `handleSendMessage` two-phases: first `uploadComposerAttachments(conversationId, files)` in `frontend/src/api/fileApi.ts` POSTs the bytes to `POST /app/api/conversations/{id}/composer-attachments` (see [Chat API -- Composer Attachments](../api/chat-api.md#composer-attachments)); then the returned `ComposerAttachmentRef[]` rides on `WebSocketSendMessage.attachments` via `webSocketManager.sendMessage` and `persistentWebSocket.send`. Upload errors leave the queued thumbnails intact so the user can retry without re-pasting.
3. `_handle_send_message` in `chat/realtime/socket.py` re-validates each ref (its `_ALLOWED_MIMES` local, no `..` in `workspace_path`, the count cap literal mirroring `MAX_COMPOSER_ATTACHMENTS`), allows empty-text-with-attachments, then refuses the send with `send_message_rejected {reason: "attachments_unsupported_during_resume"}` when the conversation's saved SDK history still has a dangling tool_use -- folding pasted images into synthesised tool_results is out of scope. The rejection is detected by `provider.get_pending_tool_use_args_from_history` against `_load_sdk_history(conv_id)` and is wrapped in try/except (any detection failure falls through to the normal path).
4. The user-message append goes through `ChatStorage.append_message(..., attachments=...)` in `chat/storage.py`, which adds an `attachments` field to the message row on `chat_history.json` so a transcript reload re-renders the thumbnails.
5. `run_conversation_turn(..., attachments=...)` in `chat/gemini_api/conversation.py` builds a multimodal user turn via `_build_user_message_with_attachments`: resolve each `workspace_path` under the conversation workspace, call `provider.upload_file` (Anthropic returns the content-block dict directly; Gemini awaits the File API ACTIVE state), and wrap with `provider.make_file_part`. Upload failures (Anthropic's per-image cap `ANTHROPIC_IMAGE_MAX_BYTES` in `chat/llm/file_limits.py`, Gemini File API errors) degrade to a text note that points the model at the workspace path so the file is still discoverable.
6. The transcript renderer in `frontend/src/components/Message.tsx` renders a `message-attachments` row of `<img>` thumbnails under the user bubble (skipped for assistant messages). Each thumbnail sources from `GET /files/download?path=...` and clicks into the existing `FileViewerModal` popover.

The bytes always land under `pasted/<attachment_id>.<ext>` in the conversation workspace (project conversations included) so the on-disk layout is visibly distinct from the user-managed workspace root. The upload endpoint sniffs magic bytes and rejects on `mime_mismatch`; see [File Browser API](../api/file-browser-api.md) for how the file browser auto-refreshes after the upload (the endpoint publishes `file_list_changed` like the other workspace-mutating routes).

## Constraints

- **Single-process FastAPI deploy.** The bus is a plain `asyncio` singleton with no Redis. Multi-process scaling would require a cross-process fan-out layer; the Slack Socket Mode constraint already pins this deployment to a single process. See [Slack Socket Mode -- Constraints](slack-socket-mode.md).
- **Replay buffer is in-memory only.** A server restart drops every buffer; clients recover from the file as described in [Replay Buffer](#replay-buffer).
- **Backpressure is per-subscriber.** A slow consumer is dropped (per-conversation: `resync`; per-user: socket close) rather than backpressured against the publisher; publishers never block on the bus.
- **`chat_history.json` writes are not multi-process safe.** The per-conversation append and file locks are in-process; the single-process deploy makes this a non-issue in practice.

## Design Decisions

**Why a persistent multiplexed WS instead of per-turn sockets?**
Three problems: a per-turn WS closed when the model suspended on a wait handle, so the headless resume's continuation could not be pushed and the user had to reload; Slack-driven conversations had no live channel to the web UI, so a tab on one saw no progress while the bot ran; and the open-request badge polled every 30s. One persistent socket fixes all three with a single fan-out point.

**Why JSON file as seq truth instead of the DB?**
Two writes (file + DB) cannot be made atomic across processes, but the file is what a client ultimately reads bodies from. Stamping seq inside the write that appends the body makes seq and message ordering atomic on disk. The DB cache is denormalised; if it falls behind on a write failure, the next append recovers it from the file. Treating the DB as truth would need an Alembic-backed migration of message bodies (awkward) or a window where seq is on disk but not in the DB (a subscribing client told `current_seq=N` while the file already shows `N+1`).

**Why durable + transient instead of pushing every event with a seq?**
Stamping every text delta with a seq would multiply append-points by orders of magnitude (every chunk versus every flush event), and a late subscriber needing to replay 5,000 deltas through the buffer would be useless anyway. The existing `FLUSH_EVENT_TYPES` boundary set already gives the natural durable-event cadence -- one seq per appended `chat_history.json` message -- and transients fold themselves into the next flushed text/tool message at the same boundary.

**Why does `/tail` prove buffer coverage when catchup trusts whatever is buffered?**
A tab never refetches a seq it holds, so a tail row the buffer skipped or kept stale would stay missing or wrong until reload. The check is one pass over the buffer, against a whole-transcript parse per message per tab.

**Why a server-side per-conversation send lock instead of optimistic concurrency?**
Two tabs racing `send_message` for the same conversation would both append to `chat_history.json` and `sdk_history.json` and corrupt the dangling-tool_use shape the resume bucket depends on. The lock is the simplest correct primitive: the second tab gets `send_message_rejected` immediately and can disable its composer. A FIFO queue would complicate UX (long unexplained delays), and per-file optimistic concurrency would require restructuring the storage layer.

**Why a client-side watchdog on top of the server's heartbeat?**
A half-open WebSocket (NAT timeout, mobile sleep, mid-tunnel drop) can leave the OS TCP layer unaware that the path is dead -- outbound writes keep buffering. Without a client-side deadline on inbound frames the user sees a stale UI for minutes. The watchdog adds an inbound-frame deadline (`WATCHDOG_DEADLINE_MS`) that fires `forceReconnect` and triggers the existing reconnect / resubscribe / catchup flow.

**Why keep `requestEvents.ts` after the persistent WS arrived?**
The per-user `request_count_changed` round-trip is fast but not instant; emitting the local `emitRequestCountChange()` after the same-tab approve/revise/stop REST call still updates the badge immediately (idempotent with the server event arriving milliseconds later). Cross-tab events go through the persistent WS exclusively.

**Why TTL-based subscription eviction instead of unsubscribing on tab switch?**
Unsubscribing on every conversation switch would drop the away-conversation's transient `text_delta` events, so coming back mid-stream would show an assistant message with missing middle chunks.

A TTL-with-refresh model keeps the sub alive across UI churn (the FE re-subscribes every `SUBSCRIPTION_REFRESH_INTERVAL_MS` while the conv is in its `subscribed` map, ahead of the `SUBSCRIPTION_TTL_SECONDS` server deadline) while still bounding server state -- any client that goes away without explicit teardown is GC'd within one TTL by the per-connection sweep. The explicit `unsubscribe` is sent only when a conversation's last client-side holder lets go.

**Why does the resolve endpoint still call `maybe_kick_resume` instead of relying on the bus?**
The bus is only a fan-out layer; it does not run the model. Resolving a wait handle just flips the DB row -- closing the dangling tool_use still requires running `run_conversation_turn(message="")` against the conversation. The persistent WS only makes the resumed continuation visible to viewing tabs (see [Wait Handles](wait-handles.md)).
