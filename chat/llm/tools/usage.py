"""User-scoped self-usage statistics and action-request history tool definitions."""

from analytics.reports import TOOL_CALL_GROUP_BY_CHOICES
from chat.llm.tool_registry import ToolDefinition


def _usage_intent(example: str) -> dict:
    return {
        "type": "string",
        "description": (
            "A brief, user-friendly summary of your intent "
            f"(max 50 characters). Example: '{example}'."
        ),
    }


_DATE_START_PROP = {
    "type": "string",
    "description": (
        "Optional inclusive start date in UTC: 'YYYY-MM-DD' (from 00:00:00 UTC) "
        "or an ISO-8601 timestamp."
    ),
}

_DATE_END_PROP = {
    "type": "string",
    "description": (
        "Optional end date in UTC: 'YYYY-MM-DD' (inclusive through the end of "
        "that UTC day) or an exclusive ISO-8601 timestamp."
    ),
}


USAGE_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="get_my_usage_summary",
        spec={
            "name": "get_my_usage_summary",
            "description": (
                "Summarize the current user's own Quest activity over an optional "
                "UTC date window (and optional project or routine filter): human "
                "messages and active days, surviving conversation counts by kind, "
                "top tools/services called, top skills loaded, and action-request "
                "counts grouped by request_type and status. Scoped strictly to "
                "the current user."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": _DATE_START_PROP,
                    "end_date": _DATE_END_PROP,
                    "project_id": {
                        "type": "string",
                        "description": "Optional project UUID to filter activity to one project.",
                    },
                    "routine_id": {
                        "type": "string",
                        "description": "Optional routine UUID to filter activity to one routine.",
                    },
                    "intent_message": _usage_intent("Summarize my Quest usage"),
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_get_my_usage_summary",
        skill="system:usage_stats",
        capability="usage_stats",
        script_allowed=True,
    ),
    ToolDefinition(
        name="query_my_tool_calls",
        spec={
            "name": "query_my_tool_calls",
            "description": (
                "Query grouped counts of the current user's own tool calls from "
                "Quest's analytics ledger. Supports filtering by UTC date range, "
                "tool_name, service (for authed_get/authed_post, e.g. 'gmail', "
                "'drive'), project_id, and routine_id, and grouping by "
                "tool_service, day, week, month, project, routine, or conversation. "
                "Records dispatched calls only (no arguments, filenames, or "
                "outcomes -- use list_my_action_requests for file/write details)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": _DATE_START_PROP,
                    "end_date": _DATE_END_PROP,
                    "tool_name": {
                        "type": "string",
                        "description": (
                            "Optional exact effective tool name filter (e.g. "
                            "'authed_get', 'load_gmail_attachment', "
                            "'create_action_request', 'archive_gmail_message')."
                        ),
                    },
                    "service": {
                        "type": "string",
                        "description": (
                            "Optional service filter for authed_get/authed_post "
                            "calls (e.g. 'gmail', 'drive', 'calendar', 'github')."
                        ),
                    },
                    "project_id": {
                        "type": "string",
                        "description": "Optional project UUID filter.",
                    },
                    "routine_id": {
                        "type": "string",
                        "description": "Optional routine UUID filter.",
                    },
                    "group_by": {
                        "type": "string",
                        "enum": list(TOOL_CALL_GROUP_BY_CHOICES),
                        "default": "tool_service",
                        "description": (
                            "How to group matching tool calls: 'tool_service' "
                            "(default), 'day', 'week', 'month', 'project', "
                            "'routine', or 'conversation'."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 100,
                        "description": "Maximum number of groups to return (1-500, default 100).",
                    },
                    "intent_message": _usage_intent("Query my tool call counts"),
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_query_my_tool_calls",
        skill="system:usage_stats",
        capability="usage_stats",
        script_allowed=True,
    ),
    ToolDefinition(
        name="list_my_action_requests",
        spec={
            "name": "list_my_action_requests",
            "description": (
                "List the current user's own approval-gated action requests "
                "(newest first, cursor-paged) with project/routine/conversation "
                "context and a structured summary of each request. Ideal for "
                "counting and auditing approved writes such as upload_to_drive "
                "(exact file counts, workspace paths, renamed Drive filenames, "
                "folders, and Drive file IDs), organize_drive_files, "
                "send_gmail_message, send_slack_message, and calendar invites."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "request_type": {
                        "type": "string",
                        "description": (
                            "Optional action request type filter (e.g. "
                            "'upload_to_drive', 'organize_drive_files', "
                            "'send_gmail_message', 'send_slack_message')."
                        ),
                    },
                    "status": {
                        "type": "string",
                        "enum": ["open", "executed", "denied", "stopped"],
                        "description": (
                            "Optional status filter ('executed' for approved "
                            "and completed writes)."
                        ),
                    },
                    "start_date": _DATE_START_PROP,
                    "end_date": _DATE_END_PROP,
                    "project_id": {
                        "type": "string",
                        "description": "Optional project UUID filter.",
                    },
                    "routine_id": {
                        "type": "string",
                        "description": "Optional routine UUID filter.",
                    },
                    "conversation_id": {
                        "type": "string",
                        "description": "Optional conversation UUID filter.",
                    },
                    "include_details": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "When true, also include truncated raw params and "
                            "result objects (caps page limit to 25). Leave false "
                            "for fast counting and summaries."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "default": 50,
                        "description": (
                            "Page size (1-100, default 50; capped at 25 when "
                            "include_details is true)."
                        ),
                    },
                    "cursor": {
                        "type": "string",
                        "description": (
                            "Opaque next_cursor from a previous response to "
                            "fetch the next page."
                        ),
                    },
                    "intent_message": _usage_intent("List my past action requests"),
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_list_my_action_requests",
        skill="system:usage_stats",
        capability="usage_stats",
        script_allowed=True,
    ),
)
