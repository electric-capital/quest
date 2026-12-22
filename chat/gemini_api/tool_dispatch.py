"""Shared tool dispatch for the LLM integration.

Routes tool calls to the appropriate handler function via two name-keyed
handler tables (no per-tool ``elif`` ladder):

- ``TOOL_CALL_HANDLERS``: dynamic tools invoked through the ``tool_call``
  meta tool. Keys mirror ``chat.llm.tool_schemas.TOOL_CALL_REGISTRY``;
  plugins extend both at once via :func:`register_dynamic_tool` (the
  spec/handler pair registered as one unit).
- ``DIRECT_TOOL_HANDLERS``: tools the model calls by their own name.
  Unknown direct names fall through to HTTP route dispatch
  (curl_proxy_get / curl_proxy_post).

Every handler shares one signature: ``async (ctx: ToolContext, args: dict)
-> str | (str, extra_parts)``.

Provider-agnostic: uses LLMProvider interface for file upload operations.
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from typing import Any, Awaitable, Callable, Union

from chat.route_dispatch import execute_tool_call
from chat.llm.config import get_provider_for_model
from chat.llm.run_profiles import RunProfile, resolve_run_profile
from chat.llm.tool_registry import TOOL_REGISTRY
from chat.gemini_api.authed_get import handle_authed_get, handle_authed_post
from chat.gemini_api.tool_handlers import (
    _handle_get_current_time,
    _handle_list_workspace_files,
    _handle_get_workspace_file,
    _handle_load_gmail_attachment,
    _handle_write_workspace_file,
    _handle_edit_workspace_file,
    _handle_list_files,
    _handle_read_file,
    _handle_write_file,
    _handle_edit_file,
    _handle_copy_file,
    _handle_download_drive_file,
    _handle_google_export_doc,
    _handle_google_export_sheet,
    _handle_google_export_slides,
    _handle_archive_gmail_message,
    _handle_unarchive_gmail_message,
    _handle_triage_gmail_messages,
    _handle_list_gmail_quest_labels,
    _handle_modify_gmail_labels,
    _handle_get_gmail_messages,
    _handle_list_gmail_labels,
    _handle_get_gmail_message_urls,
    _handle_create_gmail_draft,
    _handle_update_gmail_draft,
    _handle_delete_gmail_draft,
    _handle_save_gmail_attachment,
    _handle_send_gmail_to_self,
    _handle_set_conversation_name,
    _handle_memory_search,
    _handle_memory_list,
    _handle_memory_get,
    _handle_suggest_memory,
    _handle_project_memory_search,
    _handle_project_memory_list,
    _handle_project_memory_get,
    _handle_suggest_project_memory,
    _handle_list_skills,
    _handle_search_skills,
    _handle_load_skills,
    _handle_list_my_skills,
    _handle_get_skill,
    _handle_list_routines,
    _handle_run_script,
    _handle_run_python,
    _handle_project_db_query,
    _handle_get_response_content,
    _handle_list_docs,
    _handle_search_docs,
    _handle_read_doc,
    _handle_create_doc,
    _handle_edit_doc,
    _handle_append_to_doc,
    _handle_add_doc_image,
    _handle_list_doc_notes,
    _handle_suggest_doc_note,
    _suggest_doc_note_not_available_result,
    _handle_get_my_usage_summary,
    _handle_query_my_tool_calls,
    _handle_list_my_action_requests,
)
from chat.gemini_api.tool_handlers import autoproject_runs as autoproject_runs_handlers
from chat.gemini_api.tool_handlers import browser as _browser
from chat.gemini_api.tool_handlers.tables import (
    _handle_delete_rows,
    _handle_get_table,
    _handle_insert_rows,
    _handle_list_tables,
    _handle_query_rows,
    _handle_update_rows,
    _handle_upsert_rows,
)

# Threshold in bytes: tool results larger than this are logged to the
# dedicated large_tool_results log file.
_LARGE_RESULT_THRESHOLD = 2048

logger = logging.getLogger(__name__)
_large_tool_logger = logging.getLogger("large_tool_results")


def _get_connected_services(ctx: "ToolContext") -> dict[str, bool]:
    """The conversation's connected-services map (used for system skill
    gating): the user's connectors plus the per-project legacy project
    database pseudo-key."""
    from api.instructions import get_user_connected_services
    from chat.project_db import with_project_db_service
    from chat.video_renders import VIDEO_SERVICE_KEY
    services = with_project_db_service(
        get_user_connected_services(ctx.user), ctx.project_id,
    )
    if not ctx.profile.allow_video_rendering:
        services[VIDEO_SERVICE_KEY] = False
    return services


def _log_large_tool_result(
    tool_name: str,
    args: dict[str, Any],
    result: str,
    model: str,
    is_sub_agent: bool,
    agent_name: str | None = None,
    user_email: str | None = None,
    conversation_id: str | None = None,
) -> None:
    """Log a tool call result to the large_tool_results log if it exceeds the size threshold.

    Results are logged as one JSON object per line for easy programmatic parsing.

    Args:
        tool_name: Name of the tool that produced the result.
        args: The parameters sent to the tool.
        result: The full result string from the tool.
        model: The LLM model ID (e.g. 'gemini-3.1-pro-preview').
        is_sub_agent: Whether the caller is a sub-agent.
        agent_name: Sub-agent display name (only set when is_sub_agent=True).
        user_email: The user's email address.
        conversation_id: The conversation UUID.
    """
    result_length = len(result.encode("utf-8"))
    if result_length <= _LARGE_RESULT_THRESHOLD:
        return

    # Derive provider from model, falling back gracefully
    try:
        provider = get_provider_for_model(model) if model else "unknown"
    except ValueError:
        provider = "unknown"

    entry = {
        "timestamp": datetime.now(dt_timezone.utc).isoformat(),
        "tool_name": tool_name,
        "tool_args": args,
        "result": result,
        "result_length_bytes": result_length,
        "model": model,
        "provider": provider,
        "call_type": "sub_agent" if is_sub_agent else "top_level",
        "agent_name": agent_name,
        "user_email": user_email,
        "conversation_id": conversation_id,
    }

    _large_tool_logger.info(json.dumps(entry, default=str))


# ---------------------------------------------------------------------------
# Dispatch context and handler tables
# ---------------------------------------------------------------------------


@dataclass
class ToolContext:
    """Per-call context threaded to every table-dispatched tool handler."""

    app: Any
    provider: Any
    user: dict[str, Any]
    conversation_id: str | None
    timezone: str
    project_id: str | None = None
    model: str = ""
    is_sub_agent: bool = False
    agent_name: str | None = None
    is_public: bool = False
    # One-shot inference API run (origin="inference_api"): the
    # approval-free mutating tools are refused -- see
    # chat.llm.tool_schemas.mutating_tool_call_tools().
    is_inference_api: bool = False
    # Cross-user subagent run (origin="user_subagent").
    is_user_subagent: bool = False
    # Slack-driven conversation (origin="slack"): cannot open action
    # requests, so an approval-gated doc write is refused there.
    is_slack: bool = False
    # Sandbox script calling through the POST /api/tool-call bridge
    # (chat/gemini_api/script_tool_call.py): conversation_id is None, while
    # project_id / is_public are the launching conversation's (from the
    # sandbox lease), so the artifact access rule scopes the script like it.
    is_script: bool = False
    # Routine run (scheduled or one-click; the conversation has a
    # routine_id). Not a run kind of its own: run_kind stays "top_level",
    # so its doc reads record notes deliveries like any conversation. Only
    # what a routine run must not do reads it (suggest_doc_note: nobody
    # reviews a routine conversation's suggestions as it runs).
    is_routine: bool = False
    # AutoProject run (the conversation has an autoproject_id,
    # origin="autoproject"): autoproject_id is the conversation row's
    # AutoProject, autoproject_run_id its autoproject_runs row. Not a run kind
    # of its own: run_kind stays "top_level". The run-scoped AutoProject tools
    # resolve the AutoProject and run from here, never from tool arguments.
    autoproject_id: str | None = None
    autoproject_run_id: str | None = None
    # Optional pre-resolved connected_services map (when supplied by the
    # caller, avoids re-resolving on unknown-tool / access error listings).
    connected_services: dict[str, bool] | None = None
    # True when a sandbox script runs under a restricted lease launched from
    # an inference API or cross-user subagent run (read-only + no usage stats).
    block_mutating_override: bool = False

    @property
    def is_autoproject_run(self) -> bool:
        """Whether the conversation is an AutoProject run, whatever the
        caller kind. Tools that only the run's own top-level model may
        call combine it with ``is_sub_agent`` / ``is_script``."""
        return self.autoproject_id is not None

    @property
    def block_mutating_tools(self) -> bool:
        """Runs that must not change connected-service state, including
        when they delegate work to a sub-agent or sandbox."""
        return self.is_inference_api or self.is_user_subagent or self.block_mutating_override

    @property
    def profile(self) -> RunProfile:
        """Canonical :class:`RunProfile` policy for this dispatch context."""
        return resolve_run_profile(
            is_public=self.is_public,
            is_routine=self.is_routine,
            is_autoproject=self.autoproject_id is not None,
            is_sub_agent=self.is_sub_agent,
            is_script=self.is_script,
            is_slack=self.is_slack,
            is_user_subagent=self.is_user_subagent,
            is_inference_api=self.is_inference_api,
            block_mutating_tools=self.block_mutating_tools,
        )

    @property
    def run_kind(self) -> str:
        """The ``chat.docs.access.RUN_KINDS`` value for this call, derived
        from :attr:`profile`."""
        return self.profile.artifact_run_kind


ToolResult = Union[str, tuple[str, list]]
ToolHandler = Callable[[ToolContext, dict], Awaitable[ToolResult]]


def _as_bool(raw: Any) -> bool:
    """Coerce a loosely-typed boolean tool argument (True or 'true')."""
    return raw is True or (isinstance(raw, str) and raw.lower() == "true")


def _split_result(out: ToolResult) -> tuple[str, list]:
    if isinstance(out, tuple):
        return out
    return out, []


def invalid_tool_arguments_result(tool_name: str, error: str) -> str:
    """Structured error result for a tool call whose arguments the provider
    could not parse (``StreamEvent.tool_args_error``).

    The call is never dispatched -- the loops hand this back to the model
    as the tool result so it can re-issue the call with valid arguments,
    instead of the malformed call killing the run.
    """
    return json.dumps({
        "error": (
            f"Tool '{tool_name}' was not executed: {error} "
            "Re-issue the call with the arguments as a valid JSON object."
        ),
    })


async def _tool_get_current_time(ctx: ToolContext, args: dict) -> str:
    return _handle_get_current_time(ctx.timezone)


async def _tool_list_workspace_files(ctx: ToolContext, args: dict) -> str:
    return await _handle_list_workspace_files(
        ctx.user["id"], ctx.conversation_id, project_id=ctx.project_id,
    )


async def _tool_get_workspace_file(ctx: ToolContext, args: dict) -> tuple[str, list]:
    return await _handle_get_workspace_file(
        ctx.provider, ctx.user["id"], ctx.conversation_id, args.get("path", ""),
        project_id=ctx.project_id, model=ctx.model,
    )


async def _tool_write_workspace_file(ctx: ToolContext, args: dict) -> str:
    return await _handle_write_workspace_file(
        ctx.user["id"], ctx.conversation_id, args.get("path", ""),
        args.get("content", ""), project_id=ctx.project_id,
    )


async def _tool_edit_workspace_file(ctx: ToolContext, args: dict) -> str:
    return await _handle_edit_workspace_file(
        ctx.user["id"], ctx.conversation_id, args.get("path", ""),
        args.get("old_string", ""), args.get("new_string", ""),
        replace_all=_as_bool(args.get("replace_all")),
        project_id=ctx.project_id,
    )


# Space-aware file tools (chat:// / proj:// / autoproject:// paths; devplan
# 00009, revised 2026-10-08; issue #213). Offered in project conversations
# (chat:// + proj://) and AutoProject runs (chat:// + autoproject://, keyed off
# ctx.autoproject_id). A proj:// path without ctx.project_id or in an
# AutoProject run returns a structured ``no_project`` error, an autoproject://
# path outside an AutoProject run ``no_autoproject``, a bare or malformed path
# ``invalid_path`` -- the handlers never raise.


async def _tool_list_files(ctx: ToolContext, args: dict) -> str:
    return await _handle_list_files(
        ctx.user["id"], ctx.conversation_id, ctx.project_id, args.get("path"),
        autoproject_id=ctx.autoproject_id,
    )


async def _tool_read_file(ctx: ToolContext, args: dict) -> tuple[str, list]:
    return await _handle_read_file(
        ctx.provider, ctx.user["id"], ctx.conversation_id, ctx.project_id,
        args.get("path"), model=ctx.model, autoproject_id=ctx.autoproject_id,
    )


async def _tool_write_file(ctx: ToolContext, args: dict) -> str:
    return await _handle_write_file(
        ctx.user["id"], ctx.conversation_id, ctx.project_id,
        args.get("path"), args.get("content", ""), autoproject_id=ctx.autoproject_id,
    )


async def _tool_edit_file(ctx: ToolContext, args: dict) -> str:
    return await _handle_edit_file(
        ctx.user["id"], ctx.conversation_id, ctx.project_id,
        args.get("path"), args.get("old_string", ""), args.get("new_string", ""),
        replace_all=_as_bool(args.get("replace_all")),
        autoproject_id=ctx.autoproject_id,
    )


async def _tool_copy_file(ctx: ToolContext, args: dict) -> str:
    return await _handle_copy_file(
        ctx.user["id"], ctx.conversation_id, ctx.project_id,
        args.get("src"), args.get("dest"),
        overwrite=_as_bool(args.get("overwrite")),
        include_hidden=_as_bool(args.get("include_hidden")),
        autoproject_id=ctx.autoproject_id,
    )


# Read tools over the calling run's own AutoProject (issue #213): listed only
# in AutoProject runs (AUTOPROJECT_ONLY_TOOL_CALL_TOOLS); the handlers refuse a
# conversation without ctx.autoproject_id.


async def _tool_list_autoproject_runs(ctx: ToolContext, args: dict) -> str:
    return await autoproject_runs_handlers.handle_list_autoproject_runs(ctx, args)


async def _tool_read_autoproject_run(ctx: ToolContext, args: dict) -> str:
    return await autoproject_runs_handlers.handle_read_autoproject_run(ctx, args)


async def _tool_memory_search(ctx: ToolContext, args: dict) -> str:
    return await _handle_memory_search(ctx.user["id"], args.get("query", ""))


async def _tool_memory_list(ctx: ToolContext, args: dict) -> str:
    return await _handle_memory_list(ctx.user["id"])


async def _tool_memory_get(ctx: ToolContext, args: dict) -> str:
    return await _handle_memory_get(ctx.user["id"], args.get("ids"))


async def _tool_suggest_memory(ctx: ToolContext, args: dict) -> str:
    if not ctx.profile.allow_suggestions:
        return json.dumps({
            "error": ctx.profile.capability_denial_message("suggest_memory", "suggestions"),
        })
    return await _handle_suggest_memory(
        ctx.user["id"], ctx.conversation_id, args.get("content"),
        reasoning=args.get("reasoning"),
        replaces_memory_id=args.get("replaces_memory_id"),
    )


async def _tool_project_memory_search(ctx: ToolContext, args: dict) -> str:
    return await _handle_project_memory_search(ctx.project_id, args.get("query", ""))


async def _tool_project_memory_list(ctx: ToolContext, args: dict) -> str:
    return await _handle_project_memory_list(ctx.project_id)


async def _tool_project_memory_get(ctx: ToolContext, args: dict) -> str:
    return await _handle_project_memory_get(ctx.project_id, args.get("ids"))


async def _tool_suggest_project_memory(ctx: ToolContext, args: dict) -> str:
    if not ctx.profile.allow_suggestions:
        return json.dumps({
            "error": ctx.profile.capability_denial_message(
                "suggest_project_memory", "suggestions",
            ),
        })
    return await _handle_suggest_project_memory(
        ctx.user["id"], ctx.project_id, ctx.conversation_id, args.get("content"),
        reasoning=args.get("reasoning"),
        replaces_memory_id=args.get("replaces_memory_id"),
    )


async def _tool_wait_for_handles_stub(ctx: ToolContext, args: dict) -> str:
    # Top-level wait_for_handles rides on tool_call and is intercepted by the
    # conversation loop (chat/gemini_api/turn_tools.py) before dispatch ever
    # sees it; reaching this handler means a non-top-level caller tried to block.
    return json.dumps({
        "error": ctx.profile.capability_denial_message("wait_for_handles", "wait_handles"),
    })


async def _tool_list_service_connections(ctx: ToolContext, args: dict) -> str:
    if not ctx.profile.allow_service_connections:
        return json.dumps({
            "error": ctx.profile.capability_denial_message(
                "list_service_connections", "service_connections",
            ),
        })
    from chat.connect_requests import list_service_connections
    return json.dumps(list_service_connections(ctx.user))


async def _tool_request_service_connection_stub(ctx: ToolContext, args: dict) -> str:
    # Like wait_for_handles: the top-level loop intercepts this arm before
    # dispatch; reaching here means a sub-agent (or another run kind with
    # no inline card) called it.
    return json.dumps({
        "error": ctx.profile.capability_denial_message(
            "request_service_connection", "service_connections",
        ),
    })


async def _tool_download_drive_file(ctx: ToolContext, args: dict) -> str:
    return await _handle_download_drive_file(
        ctx.user, ctx.conversation_id, args.get("file_id", ""),
        filename=args.get("filename"), project_id=ctx.project_id,
    )


async def _tool_google_export_doc(ctx: ToolContext, args: dict) -> str:
    return await _handle_google_export_doc(
        ctx.user, ctx.conversation_id, args.get("document_id", ""),
        args.get("format", ""),
        filename=args.get("filename"), project_id=ctx.project_id,
    )


async def _tool_google_export_sheet(ctx: ToolContext, args: dict) -> str:
    return await _handle_google_export_sheet(
        ctx.user, ctx.conversation_id, args.get("spreadsheet_id", ""),
        args.get("format", ""),
        filename=args.get("filename"), project_id=ctx.project_id,
    )


async def _tool_google_export_slides(ctx: ToolContext, args: dict) -> str:
    return await _handle_google_export_slides(
        ctx.user, ctx.conversation_id, args.get("presentation_id", ""),
        args.get("format", ""),
        filename=args.get("filename"), project_id=ctx.project_id,
    )


async def _tool_authed_get(ctx: ToolContext, args: dict) -> str:
    return await handle_authed_get(
        args.get("url", ""), headers=args.get("headers"), user=ctx.user,
        force_large_response=_as_bool(args.get("force_large_response")),
        conversation_id=ctx.conversation_id,
        project_id=ctx.project_id,
        output_file=args.get("output_file"),
        connection=args.get("connection"),
    )


async def _tool_authed_post(ctx: ToolContext, args: dict) -> str:
    return await handle_authed_post(
        args.get("url", ""), body=args.get("body"),
        headers=args.get("headers"), user=ctx.user,
        force_large_response=_as_bool(args.get("force_large_response")),
        conversation_id=ctx.conversation_id,
        project_id=ctx.project_id,
        output_file=args.get("output_file"),
        connection=args.get("connection"),
    )


async def _tool_get_response_content(ctx: ToolContext, args: dict) -> str:
    return await _handle_get_response_content(
        ctx.conversation_id, args.get("hash", ""),
        int(args.get("offset", 0)), int(args.get("length", 0)),
    )


async def _tool_archive_gmail_message(ctx: ToolContext, args: dict) -> str:
    return await _handle_archive_gmail_message(
        ctx.user,
        message_id=args.get("message_id"),
        add_labels=args.get("add_labels") or [],
        message_ids=args.get("message_ids"),
    )


async def _tool_unarchive_gmail_message(ctx: ToolContext, args: dict) -> str:
    return await _handle_unarchive_gmail_message(
        ctx.user,
        message_ids=args.get("message_ids"),
        message_id=args.get("message_id"),
    )


async def _tool_triage_gmail_messages(ctx: ToolContext, args: dict) -> str:
    return await _handle_triage_gmail_messages(
        ctx.user,
        args.get("message_ids") or [],
        read=args.get("read"),
        starred=args.get("starred"),
    )


async def _tool_list_gmail_quest_labels(ctx: ToolContext, args: dict) -> str:
    return await _handle_list_gmail_quest_labels(ctx.user)


async def _tool_modify_gmail_labels(ctx: ToolContext, args: dict) -> str:
    return await _handle_modify_gmail_labels(
        ctx.user,
        args.get("message_ids") or [],
        args.get("add_labels") or [],
        args.get("remove_labels") or [],
    )


async def _tool_get_gmail_messages(ctx: ToolContext, args: dict) -> str:
    return await _handle_get_gmail_messages(
        ctx.user, ctx.conversation_id, args.get("message_ids") or [],
        include_html=args.get("include_html", False),
        include_urls=args.get("include_urls", False),
    )


async def _tool_list_gmail_labels(ctx: ToolContext, args: dict) -> str:
    return await _handle_list_gmail_labels(ctx.user, label_id=args.get("label_id"))


async def _tool_get_gmail_message_urls(ctx: ToolContext, args: dict) -> str:
    return await _handle_get_gmail_message_urls(
        ctx.user, ctx.conversation_id, args.get("message_id", ""),
        identifiers=args.get("identifiers"),
    )


async def _tool_create_gmail_draft(ctx: ToolContext, args: dict) -> str:
    return await _handle_create_gmail_draft(ctx.user, ctx.conversation_id, args)


async def _tool_update_gmail_draft(ctx: ToolContext, args: dict) -> str:
    return await _handle_update_gmail_draft(ctx.user, ctx.conversation_id, args)


async def _tool_delete_gmail_draft(ctx: ToolContext, args: dict) -> str:
    return await _handle_delete_gmail_draft(ctx.user, args.get("draft_id", ""))


async def _tool_save_gmail_attachment(ctx: ToolContext, args: dict) -> str:
    return await _handle_save_gmail_attachment(
        ctx.user,
        ctx.conversation_id,
        args.get("message_id", ""),
        args.get("attachment_id", ""),
        filename=args.get("filename"),
        path=args.get("path"),
        project_id=ctx.project_id,
    )


async def _tool_send_gmail_to_self(ctx: ToolContext, args: dict) -> str:
    return await _handle_send_gmail_to_self(
        ctx.user, args.get("subject"), args.get("body_md"),
        conversation_id=ctx.conversation_id,
        attachments=args.get("attachments"),
    )


async def _tool_set_conversation_name(ctx: ToolContext, args: dict) -> str:
    if not ctx.profile.allow_conversation_naming:
        return json.dumps({
            "error": ctx.profile.capability_denial_message(
                "set_conversation_name", "conversation_naming",
            ),
        })
    return await _handle_set_conversation_name(
        ctx.user["id"], ctx.conversation_id, args.get("name", ""),
    )


async def _tool_project_db_query(ctx: ToolContext, args: dict) -> str:
    return await _handle_project_db_query(ctx.project_id, args.get("query", ""))


async def _tool_load_gmail_attachment(ctx: ToolContext, args: dict) -> tuple[str, list]:
    return await _handle_load_gmail_attachment(
        ctx.provider, ctx.user, args.get("message_id", ""),
        args.get("attachment_id", ""),
        filename=args.get("filename", "attachment"),
        mime_type=args.get("mime_type", "application/octet-stream"),
        model=ctx.model,
    )


async def _tool_list_skills(ctx: ToolContext, args: dict) -> str:
    return await _handle_list_skills(
        ctx.user["id"],
        connected_services=await asyncio.to_thread(_get_connected_services, ctx),
        has_project=bool(ctx.project_id),
        is_autoproject_run=ctx.is_autoproject_run,
    )


async def _tool_search_skills(ctx: ToolContext, args: dict) -> str:
    return await _handle_search_skills(
        ctx.user["id"], args.get("keyword", ""),
        connected_services=await asyncio.to_thread(_get_connected_services, ctx),
        has_project=bool(ctx.project_id),
        is_autoproject_run=ctx.is_autoproject_run,
    )


async def _tool_load_skills(ctx: ToolContext, args: dict) -> str:
    if getattr(ctx, "is_public", False):
        # Public runs: the PUBLIC_SYSTEM_SKILLS roster only, built
        # without the proxy URL or the user's API key.
        from chat.gemini_api.tool_handlers.skills import _handle_public_load_skills
        return await _handle_public_load_skills(
            ctx.user, ctx.conversation_id, args.get("skill_ids", []),
            is_autoproject_run=ctx.is_autoproject_run,
        )
    from chat.gemini_api.constants import get_proxy_base_url
    return await _handle_load_skills(
        ctx.user["id"], args.get("skill_ids", []),
        connected_services=await asyncio.to_thread(_get_connected_services, ctx),
        has_project=bool(ctx.project_id),
        base_url=get_proxy_base_url(),
        api_key=ctx.user.get("api_key", ""),
        conversation_id=ctx.conversation_id,
        user=ctx.user,
        is_autoproject_run=ctx.is_autoproject_run,
    )


async def _tool_list_my_skills(ctx: ToolContext, args: dict) -> str:
    return await _handle_list_my_skills(
        ctx.user["id"], project_id=ctx.project_id,
        exclude_own=args.get("exclude_own", False),
        exclude_shared=args.get("exclude_shared", False),
        exclude_public=args.get("exclude_public", False),
        exclude_project=args.get("exclude_project", False),
    )


async def _tool_get_skill(ctx: ToolContext, args: dict) -> str:
    return await _handle_get_skill(
        ctx.user["id"], args.get("skill_id", ""), project_id=ctx.project_id,
        conversation_id=ctx.conversation_id,
    )


async def _tool_list_routines(ctx: ToolContext, args: dict) -> str:
    return await _handle_list_routines(ctx.user["id"], project_id=ctx.project_id)


def _script_timeout(args: dict) -> int | None:
    timeout = args.get("timeout")
    return int(timeout) if timeout is not None else None


async def _tool_run_script(ctx: ToolContext, args: dict) -> str:
    return await _handle_run_script(
        ctx.user["id"], ctx.conversation_id, args.get("path", ""),
        args=args.get("args", ""), timeout=_script_timeout(args),
        project_id=ctx.project_id,
        public=ctx.is_public,
        block_mutating_tools=ctx.block_mutating_tools,
        autoproject_id=ctx.autoproject_id,
        autoproject_run_id=ctx.autoproject_run_id,
    )


async def _tool_run_python(ctx: ToolContext, args: dict) -> str:
    return await _handle_run_python(
        ctx.user["id"], ctx.conversation_id, args.get("script", ""),
        args=args.get("args", ""), timeout=_script_timeout(args),
        project_id=ctx.project_id,
        public=ctx.is_public,
        block_mutating_tools=ctx.block_mutating_tools,
        autoproject_id=ctx.autoproject_id,
        autoproject_run_id=ctx.autoproject_run_id,
    )


def _doc_caller(ctx: ToolContext):
    """The Quest Docs service caller for this dispatch context.

    A sandbox script dispatches with ``conversation_id=None`` (no
    read-before-edit record of its own) and the project, public flag and
    AutoProject of the conversation that launched it, taken from its sandbox
    lease by the script tool-call bridge, so it reads what that conversation
    reads. ``ctx.autoproject_id`` is set for an AutoProject run and its
    sub-agents and scripts.
    """
    from chat.docs.service import Caller
    return Caller(
        user=ctx.user, conversation_id=ctx.conversation_id,
        project_id=ctx.project_id, is_public=ctx.is_public, run_kind=ctx.run_kind,
        autoproject_id=ctx.autoproject_id,
    )


async def _tool_list_docs(ctx: ToolContext, args: dict) -> str:
    return await _handle_list_docs(_doc_caller(ctx), args)


async def _tool_search_docs(ctx: ToolContext, args: dict) -> str:
    return await _handle_search_docs(_doc_caller(ctx), args)


async def _tool_read_doc(ctx: ToolContext, args: dict) -> str:
    return await _handle_read_doc(_doc_caller(ctx), args)


async def _tool_create_doc(ctx: ToolContext, args: dict) -> str:
    return await _handle_create_doc(_doc_caller(ctx), args)


async def _tool_edit_doc(ctx: ToolContext, args: dict) -> str:
    return await _handle_edit_doc(_doc_caller(ctx), args)


async def _tool_append_to_doc(ctx: ToolContext, args: dict) -> str:
    return await _handle_append_to_doc(_doc_caller(ctx), args)


async def _tool_add_doc_image(ctx: ToolContext, args: dict) -> str:
    return await _handle_add_doc_image(_doc_caller(ctx), args)


def _may_suggest_doc_notes(ctx: ToolContext) -> bool:
    """Whether this run kind may suggest doc notes at all: derived from
    ``ctx.profile.allow_suggestions`` plus a live ``conversation_id``.
    The one predicate behind the suggest_doc_note refusal and
    list_doc_notes' ``can_suggest`` (which the docs service ANDs with the
    doc's write verdict)."""
    return ctx.profile.allow_suggestions and bool(ctx.conversation_id)


async def _tool_list_doc_notes(ctx: ToolContext, args: dict) -> str:
    # Every run kind and public conversations (on their own project's
    # public docs); the doc_notes gate is checked first, in the handler.
    return await _handle_list_doc_notes(
        _doc_caller(ctx), args, may_suggest=_may_suggest_doc_notes(ctx),
    )


async def _tool_suggest_doc_note(ctx: ToolContext, args: dict) -> str:
    # The suggest_project_memory backstop for doc notes, with routine runs
    # refused too. Slack and public conversations may suggest: the
    # access rule decides which docs, and every suggestion waits for the
    # user's accept.
    caller = _doc_caller(ctx)
    if not _may_suggest_doc_notes(ctx):
        return _suggest_doc_note_not_available_result()
    return await _handle_suggest_doc_note(caller, args)


def _table_caller(ctx: ToolContext):
    """The Quest Tables service caller for this dispatch context.

    As for docs: a sandbox script carries the project and public flag of
    the conversation that launched it (from its sandbox lease), with no
    conversation id of its own.
    """
    from chat.tables.service import Caller
    return Caller(
        user=ctx.user, conversation_id=ctx.conversation_id,
        project_id=ctx.project_id, is_public=ctx.is_public, run_kind=ctx.run_kind,
        autoproject_id=ctx.autoproject_id,
    )


async def _tool_list_tables(ctx: ToolContext, args: dict) -> str:
    return await _handle_list_tables(_table_caller(ctx), args)


async def _tool_get_table(ctx: ToolContext, args: dict) -> str:
    return await _handle_get_table(_table_caller(ctx), args)


async def _tool_query_rows(ctx: ToolContext, args: dict) -> str:
    return await _handle_query_rows(_table_caller(ctx), args)


async def _tool_insert_rows(ctx: ToolContext, args: dict) -> str:
    return await _handle_insert_rows(_table_caller(ctx), args)


async def _tool_update_rows(ctx: ToolContext, args: dict) -> str:
    return await _handle_update_rows(_table_caller(ctx), args)


async def _tool_upsert_rows(ctx: ToolContext, args: dict) -> str:
    return await _handle_upsert_rows(_table_caller(ctx), args)


async def _tool_delete_rows(ctx: ToolContext, args: dict) -> str:
    return await _handle_delete_rows(_table_caller(ctx), args)


async def _tool_get_my_usage_summary(ctx: ToolContext, args: dict) -> str:
    return await _handle_get_my_usage_summary(
        ctx.user["id"],
        start_date=args.get("start_date"),
        end_date=args.get("end_date"),
        project_id=args.get("project_id"),
        routine_id=args.get("routine_id"),
    )


async def _tool_query_my_tool_calls(ctx: ToolContext, args: dict) -> str:
    return await _handle_query_my_tool_calls(
        ctx.user["id"],
        start_date=args.get("start_date"),
        end_date=args.get("end_date"),
        tool_name=args.get("tool_name"),
        service=args.get("service"),
        project_id=args.get("project_id"),
        routine_id=args.get("routine_id"),
        group_by=args.get("group_by", "tool_service"),
        limit=args.get("limit", 100),
    )


async def _tool_list_my_action_requests(ctx: ToolContext, args: dict) -> str:
    return await _handle_list_my_action_requests(
        ctx.user["id"],
        request_type=args.get("request_type"),
        status=args.get("status"),
        start_date=args.get("start_date"),
        end_date=args.get("end_date"),
        project_id=args.get("project_id"),
        routine_id=args.get("routine_id"),
        conversation_id=args.get("conversation_id"),
        include_details=args.get("include_details", False),
        limit=args.get("limit", 50),
        cursor=args.get("cursor"),
    )


# Dynamic and direct handler tables, materialized from the declarative core
# ToolDefinitions registered in chat/llm/tool_schemas.py (plugin tools are
# added dynamically via register_dynamic_tool()).
import chat.llm.tool_schemas as _tool_schemas  # noqa: E402, F401

TOOL_CALL_HANDLERS: dict[str, ToolHandler] = TOOL_REGISTRY.build_tool_call_handlers()
DIRECT_TOOL_HANDLERS: dict[str, ToolHandler] = TOOL_REGISTRY.build_direct_tool_handlers()


def register_tool_call_handler(name: str, handler: ToolHandler) -> None:
    """Register a plugin-contributed dynamic tool handler.

    The name must already be present in TOOL_CALL_REGISTRY (register the
    spec first via chat.llm.tool_schemas.register_tool_call_tool) so the
    two tables can never drift for plugin tools.
    """
    from chat.llm.tool_schemas import TOOL_CALL_REGISTRY
    if name in TOOL_CALL_HANDLERS:
        raise ValueError(f"Tool handler already registered: {name!r}")
    if name not in TOOL_CALL_REGISTRY:
        raise ValueError(
            f"Tool {name!r} has no TOOL_CALL_REGISTRY spec; register the "
            "spec before the handler"
        )
    TOOL_CALL_HANDLERS[name] = handler


def register_dynamic_tool(spec: dict, handler: ToolHandler) -> None:
    """Register a dynamic tool's spec AND handler as one unit.

    The single registration surface for tool_call-routed tools contributed
    outside the core tables (the plugin loader): the spec lands in
    ``TOOL_CALL_REGISTRY`` and the handler in ``TOOL_CALL_HANDLERS``, and a
    failure on the handler side removes the just-added spec again, so the
    two tables can never hold a spec without its handler. Raises ValueError
    (duplicate name, malformed spec, non-callable handler) with both tables
    unchanged.
    """
    from chat.llm.tool_schemas import (
        PLUGIN_TOOL_NAMES,
        TOOL_CALL_REGISTRY,
        register_tool_call_tool,
    )
    if not callable(handler):
        raise ValueError(
            f"Tool {spec.get('name', '')!r} handler is not callable"
        )
    register_tool_call_tool(spec)
    try:
        register_tool_call_handler(spec["name"], handler)
    except BaseException:
        # Undo only the spec this call added; whatever blocked the handler
        # step (e.g. a pre-existing handler entry) is not ours to remove.
        TOOL_CALL_REGISTRY.pop(spec["name"], None)
        PLUGIN_TOOL_NAMES.discard(spec["name"])
        raise


def unregister_dynamic_tool(name: str) -> None:
    """Remove a dynamic tool registered via :func:`register_dynamic_tool`.

    Drops the spec, the handler, and the plugin-tool classification entry;
    a name that is not registered is a no-op. Only for names added through
    :func:`register_dynamic_tool` -- never call it with a core tool name.
    """
    from chat.llm.tool_schemas import PLUGIN_TOOL_NAMES, TOOL_CALL_REGISTRY
    TOOL_CALL_REGISTRY.pop(name, None)
    TOOL_CALL_HANDLERS.pop(name, None)
    PLUGIN_TOOL_NAMES.discard(name)


async def _dispatch_tool_call(
    app,
    provider,
    user: dict[str, Any],
    conversation_id: str,
    timezone: str,
    tool_name: str,
    args: dict[str, Any],
    project_id: str | None = None,
    model: str = "",
    is_sub_agent: bool = False,
    agent_name: str | None = None,
    is_public: bool = False,
    is_inference_api: bool = False,
    is_user_subagent: bool = False,
    is_slack: bool = False,
    is_script: bool = False,
    is_routine: bool = False,
    autoproject_id: str | None = None,
    autoproject_run_id: str | None = None,
    connected_services: dict[str, bool] | None = None,
    block_mutating_tools: bool = False,
) -> tuple[str, list]:
    """Dispatch a tool call to the appropriate handler.

    Handles all local tools (get_current_time, list_workspace_files,
    get_workspace_file, write_workspace_file, memory_search, memory_list,
    memory_get)
    and falls back to route dispatch for HTTP tools
    (curl_proxy_get, curl_proxy_post).

    This function does NOT handle agent-specific tools (agent_task,
    agent_task_parallel, agent_task_response) -- those are handled by
    the caller since they require loop-specific context.

    An unexpected exception from any handler is converted into a
    structured ``{"error": ...}`` result so a single failing tool call is
    surfaced to the model (which can retry or adapt) instead of aborting
    the entire conversation run.

    Args:
        app: FastAPI app instance (for route dispatch).
        provider: LLMProvider instance (for file uploads).
        user: Authenticated user dict.
        conversation_id: Conversation UUID.
        timezone: User's IANA timezone string.
        tool_name: Name of the tool to execute.
        args: Tool call arguments (intent_message already popped).
        project_id: The conversation's project UUID, or None for a
            standalone conversation. Gates ``proj://`` paths of the
            space-aware file tools and project_db_query; the
            ``*_workspace_file`` tools always use the conversation
            workspace.
        model: The LLM model ID string (for large result logging).
        is_sub_agent: Whether the caller is a sub-agent (for large result logging).
        agent_name: Sub-agent display name (for large result logging).
        is_public: Whether the conversation belongs to a public project or
            is a run of a public AutoProject.
            When True, only tools in the public allowlist execute (hard
            reject, not just prompt trimming), the sandbox runs with the
            internet-enabled public profile, and the user's API key is
            never injected into containers.
        is_inference_api: Whether the conversation is a one-shot inference
            API run (origin="inference_api"). When True, the approval-free
            mutating dynamic tools (``mutating_tool_call_tools()``) and the
            mutating internal proxy paths are hard-rejected, and sandbox
            containers get a lease that refuses them on the bridge too.
        is_user_subagent: Whether the conversation is a cross-user
            subagent run (origin="user_subagent"). Uses the same mutation
            restrictions as inference runs, including proxy and sandbox calls.
        is_slack: Whether the conversation is Slack-driven (origin="slack").
        is_script: Whether the call comes from a sandbox script through the
            POST /api/tool-call bridge. Together with is_sub_agent and
            is_inference_api these derive ``ToolContext.run_kind``, which
            the Quest Docs access rule consumes.
        is_routine: Whether the conversation is a routine run (scheduled
            or one-click). It does not change ``run_kind`` (a routine run
            is ``top_level`` and records doc notes deliveries); it keeps
            suggest_doc_note out (``ToolContext.is_routine``).
        autoproject_id: The conversation's AutoProject id when it is an
            AutoProject run (``conversations.autoproject_id``), else None. Like
            is_routine it does not change ``run_kind``; it sets
            ``ToolContext.is_autoproject_run``, switches the space-aware file
            tools to ``chat://`` + ``autoproject://`` (``proj://`` is
            refused), mounts the AutoProject workspace at ``/autoproject`` in
            the sandbox, and scopes list_autoproject_runs /
            read_autoproject_run to this AutoProject.
        autoproject_run_id: The ``autoproject_runs`` row id of that
            conversation, set together with autoproject_id. The run-scoped
            AutoProject tools act on this run only.

    Returns:
        Tuple of (result_string, extra_parts) where extra_parts is a
        list of provider-specific content parts (empty for most tools).
    """
    try:
        return await _dispatch_tool_call_inner(
            app, provider, user, conversation_id, timezone,
            tool_name, args, project_id=project_id, model=model,
            is_sub_agent=is_sub_agent, agent_name=agent_name,
            is_public=is_public, is_inference_api=is_inference_api,
            is_user_subagent=is_user_subagent, is_slack=is_slack,
            is_script=is_script, is_routine=is_routine,
            autoproject_id=autoproject_id, autoproject_run_id=autoproject_run_id,
            connected_services=connected_services,
            block_mutating_tools=block_mutating_tools,
        )
    except Exception as exc:
        label = tool_name
        if tool_name == "tool_call" and args.get("tool_name"):
            label = f"tool_call:{args['tool_name']}"
        logger.exception(
            "Tool '%s' raised (conversation=%s, user=%s)",
            label, conversation_id, user.get("email"),
        )
        return json.dumps({"error": f"Tool '{label}' failed: {exc}"}), []


# The direct (non-tool_call) tools a public run may dispatch
# besides the allowlisted dynamic tools: derived from ToolDefinitions with
# routing="direct" and public_allowed=True (run_script, run_python, load_skills).
_PUBLIC_DIRECT_TOOLS: frozenset[str] = (
    TOOL_REGISTRY.public_direct_tool_names() - {"tool_call"}
)

# The loop tools of an AutoProject run (AUTOPROJECT_RUN_TOOLS): refused by
# shared dispatch, which only sub-agents and scripts reach with these names.
_AUTOPROJECT_RUN_LOOP_TOOLS = frozenset({
    "complete_autoproject_run",
    "ask_autoproject_question",
    "update_autoproject_agent_brief",
})


async def _dispatch_tool_call_inner(
    app,
    provider,
    user: dict[str, Any],
    conversation_id: str,
    timezone: str,
    tool_name: str,
    args: dict[str, Any],
    project_id: str | None = None,
    model: str = "",
    is_sub_agent: bool = False,
    agent_name: str | None = None,
    is_public: bool = False,
    is_inference_api: bool = False,
    is_user_subagent: bool = False,
    is_slack: bool = False,
    is_script: bool = False,
    is_routine: bool = False,
    autoproject_id: str | None = None,
    autoproject_run_id: str | None = None,
    connected_services: dict[str, bool] | None = None,
    block_mutating_tools: bool = False,
) -> tuple[str, list]:
    """Un-guarded dispatch body; see ``_dispatch_tool_call``."""
    extra_parts = []
    log_tool_name = tool_name

    ctx = ToolContext(
        app=app,
        provider=provider,
        user=user,
        conversation_id=conversation_id,
        timezone=timezone,
        project_id=project_id,
        model=model,
        is_sub_agent=is_sub_agent,
        agent_name=agent_name,
        is_public=is_public,
        is_inference_api=is_inference_api,
        is_user_subagent=is_user_subagent,
        is_slack=is_slack,
        is_script=is_script,
        is_routine=is_routine,
        autoproject_id=autoproject_id,
        autoproject_run_id=autoproject_run_id,
        connected_services=connected_services,
        block_mutating_override=block_mutating_tools,
    )
    profile = ctx.profile

    # Public enforcement for direct (non-tool_call) tools. Dynamic
    # tools are checked uniformly through TOOL_REGISTRY.check_dynamic_tool_dispatch
    # below (which enforces public allowlist, read_only_external, and RunProfile
    # capabilities from one source of truth).
    if profile.is_public and tool_name != "tool_call":
        if (
            tool_name not in _PUBLIC_DIRECT_TOOLS
            and tool_name not in TOOL_REGISTRY.public_tool_call_allowlist(
                autoproject_run=ctx.is_autoproject_run,
            )
        ):
            return json.dumps({
                "error": (
                    f"Tool '{tool_name}' is not available in "
                    f"{profile.public_scope_label}."
                ),
            }), []

    # The AutoProject-run loop tools act on the calling run and only its own
    # top-level model may call them. The top-level loop handles them in
    # TURN_TOOL_HANDLERS before shared dispatch, so reaching here means a
    # sub-agent or a script asked: refuse explicitly rather than with an
    # unknown-tool error.
    requested_loop_tool = (
        args.get("tool_name") if tool_name == "tool_call" else tool_name
    )
    if requested_loop_tool in _AUTOPROJECT_RUN_LOOP_TOOLS:
        return json.dumps({
            "error": (
                f"{requested_loop_tool} can only be called by the AutoProject run's "
                "own model, not by a sub-agent or a script."
            ),
        }), []

    if tool_name == "tool_call":
        from chat.llm.tool_schemas import TOOL_CALL_REGISTRY

        inner_tool_name = args.get("tool_name", "")
        inner_args = args.get("arguments", {})

        if not inner_tool_name:
            result = json.dumps({"error": "tool_call requires a 'tool_name' parameter."})
        else:
            denied = TOOL_REGISTRY.check_dynamic_tool_dispatch(
                inner_tool_name,
                profile,
                has_project=bool(project_id),
                is_autoproject_run=ctx.is_autoproject_run,
                connected_services=ctx.connected_services,
            )
            if denied is not None:
                return denied, []
            if inner_tool_name not in TOOL_CALL_REGISTRY:
                script_allow = None
                if profile.is_script:
                    from chat.gemini_api.script_tool_call import SCRIPT_TOOL_CALL_ALLOWLIST
                    script_allow = SCRIPT_TOOL_CALL_ALLOWLIST
                available = ", ".join(
                    TOOL_REGISTRY.available_dynamic_tools(
                        profile,
                        has_project=bool(project_id),
                        is_autoproject_run=ctx.is_autoproject_run,
                        connected_services=ctx.connected_services,
                        script_allowlist=script_allow,
                    )
                )
                result = json.dumps({
                    "error": (
                        f"Unknown tool: '{inner_tool_name}'. "
                        f"Available dynamic tools: {available}."
                    ),
                })
            elif not isinstance(inner_args, dict):
                result = json.dumps({"error": "tool_call 'arguments' must be a JSON object."})
            else:
                # Pop intent_message from inner_args if present (same pattern as caller)
                inner_args.pop("intent_message", None)
                log_tool_name = f"tool_call:{inner_tool_name}"
                handler = TOOL_CALL_HANDLERS.get(inner_tool_name)
                if handler is None:
                    # Should not reach here if TOOL_CALL_REGISTRY is in sync
                    result = json.dumps({"error": f"tool_call: no handler for '{inner_tool_name}'."})
                else:
                    try:
                        result, extra_parts = _split_result(await handler(ctx, inner_args))
                    except Exception as exc:
                        result = json.dumps({"error": f"tool_call '{inner_tool_name}' failed: {exc}"})
    elif tool_name in DIRECT_TOOL_HANDLERS:
        # Enforce the same profile policy on bare direct aliases of dynamic tools.
        if tool_name in TOOL_REGISTRY.tool_call_specs:
            denied = TOOL_REGISTRY.check_dynamic_tool_dispatch(
                tool_name,
                profile,
                has_project=bool(project_id),
                is_autoproject_run=ctx.is_autoproject_run,
            )
            if denied is not None:
                return denied, []
        result, extra_parts = _split_result(
            await DIRECT_TOOL_HANDLERS[tool_name](ctx, args)
        )
    else:
        # HTTP tools (curl_proxy_get, curl_proxy_post) via route dispatch
        result, notices = await execute_tool_call(
            app, user, tool_name, args, conversation_id=conversation_id,
            block_mutating=profile.read_only_external,
        )
        for notice in notices:
            extra_parts.append(provider.make_text_part(notice))

    _log_large_tool_result(
        log_tool_name, args, result, model, is_sub_agent,
        agent_name=agent_name,
        user_email=user.get("email"),
        conversation_id=conversation_id,
    )

    return result, extra_parts
