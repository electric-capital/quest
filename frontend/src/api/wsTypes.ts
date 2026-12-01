/**
 * Typed WebSocket wire protocol for `WS /app/api/stream`.
 *
 * Mirrors `chat/realtime/protocol.py` 1-to-1 (verified by
 * `tests/test_realtime_protocol.py`). Every server -> client envelope carries
 * an explicit `channel` discriminator (`'global' | 'conversation'`) so
 * `PersistentWebSocket` routes frames without a type deny-list.
 */

import type { ComposerAttachmentRef } from './types';

export type WsEventChannel = 'global' | 'conversation';
export type FileListScope = 'conversation' | 'project' | 'autoproject';
export type SubscribeMode = 'up_to_date' | 'catchup' | 'resync';
export type SubAgentStatus = 'success' | 'error';

// ---------------------------------------------------------------------------
// Client -> Server ops
// ---------------------------------------------------------------------------

export interface SubscribeOp {
  op: 'subscribe';
  conversation_id: string;
  last_seq?: number;
}

export interface UnsubscribeOp {
  op: 'unsubscribe';
  conversation_id: string;
}

export interface PingOp {
  op: 'ping';
}

export interface PongOp {
  op: 'pong';
}

export interface SendMessageOp {
  op: 'send_message';
  conversation_id: string;
  message: string;
  timezone?: string;
  model?: string;
  thinking_effort?: string;
  skill_ids?: string[];
  flags?: string[];
  attachments?: ComposerAttachmentRef[];
  attached_filenames?: string[];
  expensive_resume_acknowledged?: boolean;
  client_send_id?: string;
}

export interface StopOp {
  op: 'stop';
  conversation_id: string;
}

export type WsClientOp =
  | SubscribeOp
  | UnsubscribeOp
  | PingOp
  | PongOp
  | SendMessageOp
  | StopOp;

// ---------------------------------------------------------------------------
// Server -> Client: Per-user globals (channel = 'global')
// ---------------------------------------------------------------------------

export interface RequestCountChangedEvent {
  channel?: 'global';
  type: 'request_count_changed';
  counts?: {
    all?: number;
    open?: number;
    executed?: number;
    denied?: number;
    stopped?: number;
    [key: string]: number | undefined;
  };
}

export interface ConversationListChangedEvent {
  channel?: 'global';
  type: 'conversation_list_changed';
  conversation_id: string;
  action?: string;
}

export interface ConversationUnreadChangedEvent {
  channel?: 'global';
  type: 'conversation_unread_changed';
  conversation_id: string;
  project_id?: string | null;
  unread_seq: number;
  read_seq: number;
}

export interface FileListChangedEvent {
  channel?: 'global';
  type: 'file_list_changed';
  conversation_id: string | null;
  project_id: string | null;
  scope: FileListScope;
  autoproject_id?: string;
}

export interface RoutineListChangedEvent {
  channel?: 'global';
  type: 'routine_list_changed';
  project_id: string;
}

export interface DocListChangedEvent {
  channel?: 'global';
  type: 'doc_list_changed';
}

export interface DocChangedEvent {
  channel?: 'global';
  type: 'doc_changed';
  doc_id: string;
  updated_at: string | null;
}

export interface DocNotesChangedEvent {
  channel?: 'global';
  type: 'doc_notes_changed';
  doc_id: string;
  instructions_version: number;
  memories_version: number;
}

export interface TableListChangedEvent {
  channel?: 'global';
  type: 'table_list_changed';
}

export interface TableChangedWsEvent {
  channel?: 'global';
  type: 'table_changed';
  table_id: string;
  updated_at: string | null;
  schema_version: number | null;
}

export interface AutoProjectListChangedEvent {
  channel?: 'global';
  type: 'autoproject_list_changed';
}

export interface AutoProjectChangedWsEvent {
  channel?: 'global';
  type: 'autoproject_changed';
  autoproject_id: string;
  event_seq: number;
  brief_version: number;
  agent_brief_version?: number;
  active_run: { id: string; seq: number; status: string } | null;
}

export interface MemorySuggestionsChangedEvent {
  channel?: 'global';
  type: 'memory_suggestions_changed';
  conversation_id: string | null;
  pending_count: number;
  total_pending: number;
}

export interface ProjectMemorySuggestionsChangedEvent {
  channel?: 'global';
  type: 'project_memory_suggestions_changed';
  conversation_id: string;
  pending_count: number;
  total_pending: number;
}

export interface DocNoteSuggestionsChangedEvent {
  channel?: 'global';
  type: 'doc_note_suggestions_changed';
  conversation_id: string;
  pending_count: number;
  total_pending: number;
}

export interface NotificationsChangedEvent {
  channel?: 'global';
  type: 'notifications_changed';
  open_count: number;
}

export interface WaitHandleResolvedEvent {
  channel?: 'global';
  type: 'wait_handle_resolved';
  conversation_id: string;
  handle_id: string;
  kind: string;
  status: string;
  request_id?: number;
  response?: Record<string, unknown>;
}

export type WsGlobalEvent =
  | RequestCountChangedEvent
  | ConversationListChangedEvent
  | ConversationUnreadChangedEvent
  | FileListChangedEvent
  | RoutineListChangedEvent
  | DocListChangedEvent
  | DocChangedEvent
  | DocNotesChangedEvent
  | TableListChangedEvent
  | TableChangedWsEvent
  | AutoProjectListChangedEvent
  | AutoProjectChangedWsEvent
  | MemorySuggestionsChangedEvent
  | ProjectMemorySuggestionsChangedEvent
  | DocNoteSuggestionsChangedEvent
  | NotificationsChangedEvent
  | WaitHandleResolvedEvent;

// ---------------------------------------------------------------------------
// Server -> Client: Connection control frames (channel = 'global')
// ---------------------------------------------------------------------------

export interface PingEvent {
  channel?: 'global';
  type: 'ping';
}

export interface PongEvent {
  channel?: 'global';
  type: 'pong';
}

export interface WsErrorEvent {
  channel?: WsEventChannel;
  type: 'error';
  code?: number;
  error?: string;
  message?: string;
  conversation_id?: string;
}

export type WsControlEvent = PingEvent | PongEvent | WsErrorEvent;

// ---------------------------------------------------------------------------
// Server -> Client: Per-conversation events (channel = 'conversation')
// ---------------------------------------------------------------------------

export interface SubscribedEvent {
  channel?: 'conversation';
  type: 'subscribed';
  conversation_id: string;
  current_seq?: number;
  run_active?: boolean;
  unread_seq?: number;
  read_seq?: number;
  mode: SubscribeMode;
  reason?: string;
  messages?: Array<Record<string, unknown>>;
}

export interface UnsubscribedEvent {
  channel?: 'conversation';
  type: 'unsubscribed';
  conversation_id: string;
}

export interface SubscriptionExpiredEvent {
  channel?: 'conversation';
  type: 'subscription_expired';
  conversation_id: string;
}

export interface ResyncEvent {
  channel?: 'conversation';
  type: 'resync';
  conversation_id: string;
  reason?: string;
}

export interface MessageAppendedEvent {
  channel?: 'conversation';
  type: 'message_appended';
  conversation_id: string;
  seq: number;
}

export interface ResumeStartedEvent {
  channel?: 'conversation';
  type: 'resume_started';
  conversation_id: string;
}

export interface SendMessageAcceptedEvent {
  channel?: 'conversation';
  type: 'send_message_accepted';
  conversation_id: string;
  seq: number;
  client_send_id?: string;
}

export interface SendMessageRejectedEvent {
  channel?: 'conversation';
  type: 'send_message_rejected';
  conversation_id: string;
  reason: string;
  message?: string;
  active_run?: Record<string, unknown>;
}

export interface SendMessageFinishedEvent {
  channel?: 'conversation';
  type: 'send_message_finished';
  conversation_id: string;
  interrupted?: boolean;
  error?: boolean;
}

export interface StopAcknowledgedEvent {
  channel?: 'conversation';
  type: 'stop_acknowledged';
  conversation_id: string;
}

export interface TextDeltaEvent {
  channel?: 'conversation';
  type: 'text_delta';
  conversation_id: string;
  content: string;
}

export interface SubAgentToolUseEvent {
  channel?: 'conversation';
  type: 'sub_agent_tool_use';
  conversation_id: string;
  parent_tool_id?: string;
  agent_name?: string;
  tool_name?: string;
  tool_input?: Record<string, unknown>;
  parameters?: Record<string, unknown>;
  tool_id?: string;
  intent_message?: string;
  nested_agent_id?: string;
  nested_agent_name?: string;
  nested_agent_model?: string;
  nested_parent_id?: string;
}

export interface SubAgentToolResultEvent {
  channel?: 'conversation';
  type: 'sub_agent_tool_result';
  conversation_id: string;
  parent_tool_id?: string;
  agent_name?: string;
  tool_id?: string;
  tool_output?: string;
  output?: string;
  nested_agent_id?: string;
  nested_agent_status?: SubAgentStatus;
  nested_parent_id?: string;
}

export interface SubAgentFinishedEvent {
  channel?: 'conversation';
  type: 'sub_agent_finished';
  conversation_id: string;
  parent_tool_id?: string;
  agent_name?: string;
  status?: SubAgentStatus;
  error?: string;
  nested_parent_id?: string;
}

export interface ConversationUpdatedEvent {
  channel?: 'conversation';
  type: 'conversation_updated';
  conversation_id: string;
  custom_name?: string;
}

export type WsConversationEvent =
  | SubscribedEvent
  | UnsubscribedEvent
  | SubscriptionExpiredEvent
  | ResyncEvent
  | MessageAppendedEvent
  | ResumeStartedEvent
  | SendMessageAcceptedEvent
  | SendMessageRejectedEvent
  | SendMessageFinishedEvent
  | StopAcknowledgedEvent
  | TextDeltaEvent
  | SubAgentToolUseEvent
  | SubAgentToolResultEvent
  | SubAgentFinishedEvent
  | ConversationUpdatedEvent
  | WsErrorEvent;

export type WsServerEvent = WsGlobalEvent | WsConversationEvent | WsControlEvent;
