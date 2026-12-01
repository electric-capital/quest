"""Typed WebSocket wire protocol schemas for ``WS /app/api/stream``.

Single source of truth on the backend for every client -> server operation
and server -> client event envelope. Every server -> client envelope carries
an explicit ``channel`` discriminator (``"global"`` for per-user / control
frames, ``"conversation"`` for per-conversation frames) so the frontend
routes frames without a type deny-list.

Note on ``file_list_changed``: that event already owns ``scope`` for its
workspace target (``"conversation" | "project" | "autoproject"``), so the
envelope-level routing discriminator is named ``channel`` across all events.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


EventChannel = Literal["global", "conversation"]
FileListScope = Literal["conversation", "project", "autoproject"]
ConversationListAction = Literal[
    "created",
    "archived",
    "unarchived",
    "renamed",
    "model_changed",
    "moved_to_project",
]
WaitHandleKind = Literal[
    "slack_reply",
    "action_request",
    "service_connection",
    "user_subagent",
    "autoproject_question",
]
WaitHandleStatus = Literal[
    "accepted",
    "rejected",
    "timed_out",
    "cancelled",
    "stopped",
]
SubAgentStatus = Literal["success", "error"]
SubscribeMode = Literal["up_to_date", "catchup", "resync"]


# ---------------------------------------------------------------------------
# Client -> Server operations
# ---------------------------------------------------------------------------


class ComposerAttachmentPayload(BaseModel):
    attachment_id: str = ""
    filename: str = ""
    workspace_path: str
    mime_type: Literal["image/png", "image/jpeg"]
    size_bytes: int = 0


class SubscribeOp(BaseModel):
    op: Literal["subscribe"]
    conversation_id: str
    last_seq: int = 0


class UnsubscribeOp(BaseModel):
    op: Literal["unsubscribe"]
    conversation_id: str


class PingOp(BaseModel):
    op: Literal["ping"]


class PongOp(BaseModel):
    op: Literal["pong"]


class SendMessageOp(BaseModel):
    op: Literal["send_message"]
    conversation_id: str
    message: str
    timezone: Optional[str] = None
    model: Optional[str] = None
    thinking_effort: Optional[str] = None
    skill_ids: Optional[list[str]] = None
    flags: Optional[list[str]] = None
    attachments: Optional[list[ComposerAttachmentPayload]] = None
    attached_filenames: Optional[list[str]] = None
    expensive_resume_acknowledged: Optional[bool] = None
    client_send_id: Optional[str] = None


class StopOp(BaseModel):
    op: Literal["stop"]
    conversation_id: str


ClientWsOp = Annotated[
    Union[
        SubscribeOp,
        UnsubscribeOp,
        PingOp,
        PongOp,
        SendMessageOp,
        StopOp,
    ],
    Field(discriminator="op"),
]


# ---------------------------------------------------------------------------
# Server -> Client: Per-user globals (channel = "global")
# ---------------------------------------------------------------------------


class RequestCountChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["request_count_changed"] = "request_count_changed"
    counts: dict[str, int]


class ConversationListChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["conversation_list_changed"] = "conversation_list_changed"
    conversation_id: str
    action: str


class ConversationUnreadChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["conversation_unread_changed"] = "conversation_unread_changed"
    conversation_id: str
    project_id: Optional[str] = None
    unread_seq: int
    read_seq: int


class FileListChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["file_list_changed"] = "file_list_changed"
    conversation_id: Optional[str] = None
    project_id: Optional[str] = None
    scope: FileListScope
    autoproject_id: Optional[str] = None


class RoutineListChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["routine_list_changed"] = "routine_list_changed"
    project_id: str


class DocListChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["doc_list_changed"] = "doc_list_changed"


class DocChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["doc_changed"] = "doc_changed"
    doc_id: str
    updated_at: Optional[str] = None


class DocNotesChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["doc_notes_changed"] = "doc_notes_changed"
    doc_id: str
    instructions_version: int
    memories_version: int


class TableListChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["table_list_changed"] = "table_list_changed"


class TableChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["table_changed"] = "table_changed"
    table_id: str
    updated_at: Optional[str] = None
    schema_version: Optional[int] = None


class AutoProjectListChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["autoproject_list_changed"] = "autoproject_list_changed"


class AutoProjectChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["autoproject_changed"] = "autoproject_changed"
    autoproject_id: str
    event_seq: int
    brief_version: int
    agent_brief_version: int = 0
    active_run: Optional[dict[str, Any]] = None


class MemorySuggestionsChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["memory_suggestions_changed"] = "memory_suggestions_changed"
    conversation_id: Optional[str] = None
    pending_count: int
    total_pending: int


class ProjectMemorySuggestionsChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["project_memory_suggestions_changed"] = "project_memory_suggestions_changed"
    conversation_id: str
    pending_count: int
    total_pending: int


class DocNoteSuggestionsChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["doc_note_suggestions_changed"] = "doc_note_suggestions_changed"
    conversation_id: str
    pending_count: int
    total_pending: int


class NotificationsChangedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["notifications_changed"] = "notifications_changed"
    open_count: int


class WaitHandleResolvedEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["wait_handle_resolved"] = "wait_handle_resolved"
    conversation_id: str
    handle_id: str
    kind: str
    status: str
    request_id: Optional[int] = None
    response: Optional[dict[str, Any]] = None


# ---------------------------------------------------------------------------
# Server -> Client: Connection control frames (channel = "global")
# ---------------------------------------------------------------------------


class PingEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["ping"] = "ping"


class PongEvent(BaseModel):
    channel: Literal["global"] = "global"
    type: Literal["pong"] = "pong"


class WsErrorEvent(BaseModel):
    channel: EventChannel = "global"
    type: Literal["error"] = "error"
    code: Optional[int] = None
    error: Optional[str] = None
    message: Optional[str] = None
    conversation_id: Optional[str] = None


# ---------------------------------------------------------------------------
# Server -> Client: Per-conversation events (channel = "conversation")
# ---------------------------------------------------------------------------


class SubscribedEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["subscribed"] = "subscribed"
    conversation_id: str
    current_seq: int
    run_active: bool
    unread_seq: int = 0
    read_seq: int = 0
    mode: SubscribeMode
    reason: Optional[str] = None
    messages: Optional[list[dict[str, Any]]] = None


class UnsubscribedEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["unsubscribed"] = "unsubscribed"
    conversation_id: str


class SubscriptionExpiredEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["subscription_expired"] = "subscription_expired"
    conversation_id: str


class ResyncEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["resync"] = "resync"
    conversation_id: str
    reason: str


class MessageAppendedEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["message_appended"] = "message_appended"
    conversation_id: str
    seq: int


class ResumeStartedEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["resume_started"] = "resume_started"
    conversation_id: str


class SendMessageAcceptedEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["send_message_accepted"] = "send_message_accepted"
    conversation_id: str
    seq: int
    client_send_id: Optional[str] = None


class SendMessageRejectedEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["send_message_rejected"] = "send_message_rejected"
    conversation_id: str
    reason: str
    message: Optional[str] = None
    active_run: Optional[dict[str, Any]] = None


class SendMessageFinishedEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["send_message_finished"] = "send_message_finished"
    conversation_id: str
    interrupted: bool = False
    error: bool = False


class StopAcknowledgedEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["stop_acknowledged"] = "stop_acknowledged"
    conversation_id: str


class TextDeltaEvent(BaseModel):
    channel: Literal["conversation"] = "conversation"
    type: Literal["text_delta"] = "text_delta"
    conversation_id: str
    content: str


class SubAgentToolUseEvent(BaseModel):
    model_config = ConfigDict(extra="allow")

    channel: Literal["conversation"] = "conversation"
    type: Literal["sub_agent_tool_use"] = "sub_agent_tool_use"
    conversation_id: str
    parent_tool_id: str = ""
    agent_name: str = ""
    tool_name: str = "unknown"
    tool_input: Optional[dict[str, Any]] = None
    parameters: Optional[dict[str, Any]] = None
    tool_id: str = ""
    intent_message: Optional[str] = None
    nested_agent_id: Optional[str] = None
    nested_agent_name: Optional[str] = None
    nested_agent_model: Optional[str] = None
    nested_parent_id: Optional[str] = None


class SubAgentToolResultEvent(BaseModel):
    model_config = ConfigDict(extra="allow")

    channel: Literal["conversation"] = "conversation"
    type: Literal["sub_agent_tool_result"] = "sub_agent_tool_result"
    conversation_id: str
    parent_tool_id: str = ""
    agent_name: str = ""
    tool_id: str = ""
    tool_output: Optional[str] = None
    output: Optional[str] = None
    nested_agent_id: Optional[str] = None
    nested_agent_status: Optional[SubAgentStatus] = None
    nested_parent_id: Optional[str] = None


class SubAgentFinishedEvent(BaseModel):
    model_config = ConfigDict(extra="allow")

    channel: Literal["conversation"] = "conversation"
    type: Literal["sub_agent_finished"] = "sub_agent_finished"
    conversation_id: str
    parent_tool_id: str = ""
    agent_name: str = ""
    status: SubAgentStatus = "success"
    error: Optional[str] = None
    nested_parent_id: Optional[str] = None


class ConversationUpdatedEvent(BaseModel):
    model_config = ConfigDict(extra="allow")

    channel: Literal["conversation"] = "conversation"
    type: Literal["conversation_updated"] = "conversation_updated"
    conversation_id: str
    custom_name: str = ""


GlobalWsEvent = Annotated[
    Union[
        RequestCountChangedEvent,
        ConversationListChangedEvent,
        ConversationUnreadChangedEvent,
        FileListChangedEvent,
        RoutineListChangedEvent,
        DocListChangedEvent,
        DocChangedEvent,
        DocNotesChangedEvent,
        TableListChangedEvent,
        TableChangedEvent,
        AutoProjectListChangedEvent,
        AutoProjectChangedEvent,
        MemorySuggestionsChangedEvent,
        ProjectMemorySuggestionsChangedEvent,
        DocNoteSuggestionsChangedEvent,
        NotificationsChangedEvent,
        WaitHandleResolvedEvent,
    ],
    Field(discriminator="type"),
]

ConversationWsEvent = Annotated[
    Union[
        SubscribedEvent,
        UnsubscribedEvent,
        SubscriptionExpiredEvent,
        ResyncEvent,
        MessageAppendedEvent,
        ResumeStartedEvent,
        SendMessageAcceptedEvent,
        SendMessageRejectedEvent,
        SendMessageFinishedEvent,
        StopAcknowledgedEvent,
        TextDeltaEvent,
        SubAgentToolUseEvent,
        SubAgentToolResultEvent,
        SubAgentFinishedEvent,
        ConversationUpdatedEvent,
        WsErrorEvent,
    ],
    Field(discriminator="type"),
]

ServerWsEvent = Annotated[
    Union[
        RequestCountChangedEvent,
        ConversationListChangedEvent,
        ConversationUnreadChangedEvent,
        FileListChangedEvent,
        RoutineListChangedEvent,
        DocListChangedEvent,
        DocChangedEvent,
        DocNotesChangedEvent,
        TableListChangedEvent,
        TableChangedEvent,
        AutoProjectListChangedEvent,
        AutoProjectChangedEvent,
        MemorySuggestionsChangedEvent,
        ProjectMemorySuggestionsChangedEvent,
        DocNoteSuggestionsChangedEvent,
        NotificationsChangedEvent,
        WaitHandleResolvedEvent,
        PingEvent,
        PongEvent,
        WsErrorEvent,
        SubscribedEvent,
        UnsubscribedEvent,
        SubscriptionExpiredEvent,
        ResyncEvent,
        MessageAppendedEvent,
        ResumeStartedEvent,
        SendMessageAcceptedEvent,
        SendMessageRejectedEvent,
        SendMessageFinishedEvent,
        StopAcknowledgedEvent,
        TextDeltaEvent,
        SubAgentToolUseEvent,
        SubAgentToolResultEvent,
        SubAgentFinishedEvent,
        ConversationUpdatedEvent,
    ],
    Field(discriminator="type"),
]

GLOBAL_EVENT_TYPES: frozenset[str] = frozenset({
    "request_count_changed",
    "conversation_list_changed",
    "conversation_unread_changed",
    "file_list_changed",
    "routine_list_changed",
    "doc_list_changed",
    "doc_changed",
    "doc_notes_changed",
    "table_list_changed",
    "table_changed",
    "autoproject_list_changed",
    "autoproject_changed",
    "memory_suggestions_changed",
    "project_memory_suggestions_changed",
    "doc_note_suggestions_changed",
    "notifications_changed",
    "wait_handle_resolved",
})

CONVERSATION_EVENT_TYPES: frozenset[str] = frozenset({
    "subscribed",
    "unsubscribed",
    "subscription_expired",
    "resync",
    "message_appended",
    "resume_started",
    "send_message_accepted",
    "send_message_rejected",
    "send_message_finished",
    "stop_acknowledged",
    "text_delta",
    "sub_agent_tool_use",
    "sub_agent_tool_result",
    "sub_agent_finished",
    "conversation_updated",
    "error",
})

CONTROL_EVENT_TYPES: frozenset[str] = frozenset({
    "ping",
    "pong",
    "error",
})

CLIENT_OP_TYPES: frozenset[str] = frozenset({
    "subscribe",
    "unsubscribe",
    "ping",
    "pong",
    "send_message",
    "stop",
})

server_ws_event_adapter: TypeAdapter[Any] = TypeAdapter(ServerWsEvent)
client_ws_op_adapter: TypeAdapter[Any] = TypeAdapter(ClientWsOp)
