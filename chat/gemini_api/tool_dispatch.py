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
    _handle_list_gmail_quest_labels,
    _handle_modify_gmail_labels,
    _handle_get_gmail_messages,
    _handle_list_gmail_labels,
    _handle_get_gmail_message_urls,
    _handle_create_gmail_draft,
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
    _doc_notes_closed_result,
    _suggest_doc_note_not_available_result,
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
    return with_project_db_service(
        get_user_connected_services(ctx.user), ctx.project_id,
    )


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
        return self.is_inference_api or self.is_user_subagent

    @property
    def run_kind(self) -> str:
        """The ``chat.docs.access.RUN_KINDS`` value for this call.

        First match wins: script, sub_agent, inference_api, user_subagent,
        slack, else top_level (routine runs included: they are ordinary
        conversations; ``is_routine`` marks them). Whether the conversation
        is public is the separate ``is_public`` field.
        """
        if self.is_script:
            return "script"
        if self.is_sub_agent:
            return "sub_agent"
        if self.is_inference_api:
            return "inference_api"
        if self.is_user_subagent:
            return "user_subagent"
        if self.is_slack:
            return "slack"
        return "top_level"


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
    # Top-level web/Slack conversations only: a suggestion is reviewed in
    # the conversation's own composer panel, which sub-agent, cross-user
    # subagent, inference-API and sandbox-script runs never have. The
    # prompts hide the tool there (system_prompt.py); this is the backstop.
    if ctx.is_sub_agent or ctx.is_user_subagent or ctx.is_inference_api or ctx.is_script:
        return json.dumps({
            "error": (
                "suggest_memory is only available to the top-level agent of "
                "a user's own conversation. Include the proposed memory text "
                "in your response so the caller can suggest it."
            ),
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
    # Same top-level-only backstop as suggest_memory. Public-project
    # conversations may suggest: the memory belongs to their own project and
    # waits for the user's accept.
    if ctx.is_sub_agent or ctx.is_user_subagent or ctx.is_inference_api or ctx.is_script:
        return json.dumps({
            "error": (
                "suggest_project_memory is only available to the top-level "
                "agent of a project conversation. Include the "
                "proposed project memory text in your response so the "
                "caller can suggest it."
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
    # sees it; reaching this handler means a sub-agent tried to block.
    return json.dumps({
        "error": "wait_for_handles is only available to the top-level agent. Sub-agents cannot block on user-input handles."
    })


async def _tool_list_service_connections(ctx: ToolContext, args: dict) -> str:
    # Read-only view of the Settings connector rows (chat/connect_requests.py).
    # Offered by the same prompts as request_service_connection; a run kind
    # that cannot show the card has nothing to do with the answer.
    if ctx.is_sub_agent or ctx.is_user_subagent or ctx.is_inference_api or ctx.is_script:
        return json.dumps({
            "error": (
                "list_service_connections is only available to the top-level "
                "agent. Report which service you were missing in your "
                "response instead."
            ),
        })
    from chat.connect_requests import list_service_connections
    return json.dumps(list_service_connections(ctx.user))


async def _tool_request_service_connection_stub(ctx: ToolContext, args: dict) -> str:
    # Like wait_for_handles: the top-level loop intercepts this arm before
    # dispatch; reaching here means a sub-agent (or another run kind with
    # no inline card) called it.
    return json.dumps({
        "error": (
            "request_service_connection is only available to the top-level "
            "agent. Report which service is missing in your response so the "
            "parent can offer the connect card."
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
        ctx.user, args.get("message_id", ""),
        add_labels=args.get("add_labels") or [],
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


async def _tool_send_gmail_to_self(ctx: ToolContext, args: dict) -> str:
    return await _handle_send_gmail_to_self(
        ctx.user, args.get("subject"), args.get("body_md"),
        conversation_id=ctx.conversation_id,
        attachments=args.get("attachments"),
    )


async def _tool_set_conversation_name(ctx: ToolContext, args: dict) -> str:
    if ctx.is_autoproject_run:
        # The AutoProject-run prompt does not offer the tool: a run conversation's
        # name is never shown (the AutoProject page shows the AutoProject's title).
        return json.dumps({
            "error": (
                "An AutoProject run has no conversation name to set. "
                "The AutoProject's title is set through complete_autoproject_run's "
                "autoproject_title while it is still the default one, and "
                "changed afterwards with the rename_autoproject action request."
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
        # Public projects: the PUBLIC_SYSTEM_SKILLS roster only, built
        # without the proxy URL or the user's API key.
        from chat.gemini_api.tool_handlers.skills import _handle_public_load_skills
        return await _handle_public_load_skills(
            ctx.user, ctx.conversation_id, args.get("skill_ids", []),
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


# The run kinds whose conversation may suggest doc notes: a suggestion is
# reviewed by the conversation's user in that conversation's composer
# bubble or the inbox, which sub-agent, cross-user subagent, inference-API
# and sandbox-script runs never have.
_SUGGEST_DOC_NOTE_RUN_KINDS = frozenset({"top_level", "slack"})


def _may_suggest_doc_notes(ctx: ToolContext) -> bool:
    """Whether this run kind may suggest doc notes at all: a top-level or
    Slack conversation of the user's own that is not a routine run (the
    prompt also leaves suggest_doc_note out there; this is the backstop).
    The one predicate behind the suggest_doc_note refusal and
    list_doc_notes' ``can_suggest`` (which the docs service ANDs with the
    doc's write verdict)."""
    return (
        ctx.run_kind in _SUGGEST_DOC_NOTE_RUN_KINDS
        and not ctx.is_routine
        and bool(ctx.conversation_id)
    )


async def _tool_list_doc_notes(ctx: ToolContext, args: dict) -> str:
    # Every run kind and public conversations (on their own project's
    # public docs); the doc_notes gate is checked first, in the handler.
    return await _handle_list_doc_notes(
        _doc_caller(ctx), args, may_suggest=_may_suggest_doc_notes(ctx),
    )


async def _tool_suggest_doc_note(ctx: ToolContext, args: dict) -> str:
    # The suggest_project_memory backstop for doc notes, with routine runs
    # refused too. Order: the doc_notes gate first (closed reads the same
    # for every run kind), then the run kind, then the handler. Slack and
    # public-project conversations may suggest: the access rule decides
    # which docs, and every suggestion waits for the user's accept.
    caller = _doc_caller(ctx)
    closed = _doc_notes_closed_result(caller)
    if closed is not None:
        return closed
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


# Dynamic tools invoked through the tool_call meta tool. Keys must stay in
# sync with chat.llm.tool_schemas.TOOL_CALL_REGISTRY (asserted by
# tests/test_tool_dispatch_table.py); plugin tools are added to both via
# register_tool_call_handler().
TOOL_CALL_HANDLERS: dict[str, ToolHandler] = {
    "get_current_time": _tool_get_current_time,
    # The nine Slack tools are plugin-registered (plugins/slack) via
    # register_tool_call_handler().
    "list_workspace_files": _tool_list_workspace_files,
    "get_workspace_file": _tool_get_workspace_file,
    "write_workspace_file": _tool_write_workspace_file,
    "edit_workspace_file": _tool_edit_workspace_file,
    "list_files": _tool_list_files,
    "read_file": _tool_read_file,
    "write_file": _tool_write_file,
    "edit_file": _tool_edit_file,
    "copy_file": _tool_copy_file,
    # AutoProject run reads (AutoProject runs only; see AUTOPROJECT_ONLY_TOOL_CALL_TOOLS).
    "list_autoproject_runs": _tool_list_autoproject_runs,
    "read_autoproject_run": _tool_read_autoproject_run,
    "memory_search": _tool_memory_search,
    "memory_list": _tool_memory_list,
    "memory_get": _tool_memory_get,
    "suggest_memory": _tool_suggest_memory,
    "project_memory_search": _tool_project_memory_search,
    "project_memory_list": _tool_project_memory_list,
    "project_memory_get": _tool_project_memory_get,
    "suggest_project_memory": _tool_suggest_project_memory,
    "wait_for_handles": _tool_wait_for_handles_stub,
    "list_service_connections": _tool_list_service_connections,
    "request_service_connection": _tool_request_service_connection_stub,
    "download_drive_file": _tool_download_drive_file,
    "google_export_doc": _tool_google_export_doc,
    "google_export_sheet": _tool_google_export_sheet,
    "google_export_slides": _tool_google_export_slides,
    "archive_gmail_message": _tool_archive_gmail_message,
    "list_gmail_quest_labels": _tool_list_gmail_quest_labels,
    "modify_gmail_labels": _tool_modify_gmail_labels,
    "get_gmail_messages": _tool_get_gmail_messages,
    "list_gmail_labels": _tool_list_gmail_labels,
    "get_gmail_message_urls": _tool_get_gmail_message_urls,
    "create_gmail_draft": _tool_create_gmail_draft,
    "send_gmail_to_self": _tool_send_gmail_to_self,
    "set_conversation_name": _tool_set_conversation_name,
    "project_db_query": _tool_project_db_query,
    "authed_get": _tool_authed_get,
    "authed_post": _tool_authed_post,
    "get_response_content": _tool_get_response_content,
    # Quest Docs (chat/docs/service.py; gated per user by the docs feature
    # gate inside the handlers).
    "list_docs": _tool_list_docs,
    "search_docs": _tool_search_docs,
    "read_doc": _tool_read_doc,
    "create_doc": _tool_create_doc,
    "edit_doc": _tool_edit_doc,
    "append_to_doc": _tool_append_to_doc,
    "add_doc_image": _tool_add_doc_image,
    # Quest Doc notes (gated per caller by the doc_notes feature gate
    # inside the handlers; suggest_doc_note has its run-kind backstop).
    "list_doc_notes": _tool_list_doc_notes,
    "suggest_doc_note": _tool_suggest_doc_note,
    # Quest Tables (chat/tables/service.py; gated per user by the tables
    # feature gate inside the handlers).
    "list_tables": _tool_list_tables,
    "get_table": _tool_get_table,
    "query_rows": _tool_query_rows,
    "insert_rows": _tool_insert_rows,
    "update_rows": _tool_update_rows,
    "upsert_rows": _tool_upsert_rows,
    "delete_rows": _tool_delete_rows,
    # Browser tools (public projects only; chat/browser_sessions.py). The
    # handlers take the ToolContext directly: they refuse non-public
    # conversations and apply the ``browser`` gate themselves.
    "browser_navigate": _browser.handle_browser_navigate,
    "browser_snapshot": _browser.handle_browser_snapshot,
    "browser_click": _browser.handle_browser_click,
    "browser_type": _browser.handle_browser_type,
    "browser_select": _browser.handle_browser_select,
    "browser_press": _browser.handle_browser_press,
    "browser_hover": _browser.handle_browser_hover,
    "browser_scroll": _browser.handle_browser_scroll,
    "browser_back": _browser.handle_browser_back,
    "browser_wait": _browser.handle_browser_wait,
    "browser_screenshot": _browser.handle_browser_screenshot,
    "browser_evaluate": _browser.handle_browser_evaluate,
    "browser_close": _browser.handle_browser_close,
}

# Tools the model calls by their own (top-level) name. Anything not in this
# table falls through to HTTP route dispatch (curl_proxy_get /
# curl_proxy_post). agent_task* / create_action_request / the suspend tools
# never reach dispatch -- the conversation loop handles them.
DIRECT_TOOL_HANDLERS: dict[str, ToolHandler] = {
    "get_current_time": _tool_get_current_time,
    "list_workspace_files": _tool_list_workspace_files,
    "get_workspace_file": _tool_get_workspace_file,
    "load_gmail_attachment": _tool_load_gmail_attachment,
    "write_workspace_file": _tool_write_workspace_file,
    "list_files": _tool_list_files,
    "read_file": _tool_read_file,
    "write_file": _tool_write_file,
    "edit_file": _tool_edit_file,
    "copy_file": _tool_copy_file,
    "memory_search": _tool_memory_search,
    "memory_list": _tool_memory_list,
    "memory_get": _tool_memory_get,
    "list_skills": _tool_list_skills,
    "search_skills": _tool_search_skills,
    "load_skills": _tool_load_skills,
    "list_my_skills": _tool_list_my_skills,
    "get_skill": _tool_get_skill,
    "list_routines": _tool_list_routines,
    "run_script": _tool_run_script,
    "run_python": _tool_run_python,
    "project_db_query": _tool_project_db_query,
}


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
        is_public: Whether the conversation belongs to a public project.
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


# The direct (non-tool_call) tools a public conversation may dispatch
# besides the allowlisted dynamic tools: the two sandbox runners and
# load_skills, whose public arm admits PUBLIC_SYSTEM_SKILLS alone.
_PUBLIC_DIRECT_TOOLS = frozenset({"run_script", "run_python", "load_skills"})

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
    )

    # Public-project enforcement. This is the security boundary, not the
    # trimmed PUBLIC_TOOLS schema or the filtered prompt: anything outside
    # the allowlist is rejected here regardless of what the model asked for.
    # Plugin-registered tools are blocked automatically -- the allowlist is
    # core-only and plugins cannot extend it.
    if is_public:
        from chat.llm.tool_schemas import PUBLIC_TOOL_CALL_ALLOWLIST
        if tool_name == "tool_call":
            requested = args.get("tool_name", "")
            if requested and requested not in PUBLIC_TOOL_CALL_ALLOWLIST:
                # List what the public prompt offers: the four
                # *_workspace_file tools stay allowlisted for replayed calls
                # but are hidden from a project conversation's prompt.
                from chat.llm.tool_schemas import PROJECT_HIDDEN_WORKSPACE_TOOLS
                offered = PUBLIC_TOOL_CALL_ALLOWLIST
                if project_id:
                    offered = offered - PROJECT_HIDDEN_WORKSPACE_TOOLS
                available = ", ".join(sorted(offered))
                return json.dumps({
                    "error": (
                        f"Tool '{requested}' is not available in public-project "
                        f"conversations. Available dynamic tools: {available}."
                    ),
                }), []
        elif tool_name not in _PUBLIC_DIRECT_TOOLS and \
                tool_name not in PUBLIC_TOOL_CALL_ALLOWLIST:
            return json.dumps({
                "error": (
                    f"Tool '{tool_name}' is not available in public-project "
                    "conversations."
                ),
            }), []

    # Inference and cross-user runs cannot approve connected-service writes.
    # Enforce this regardless of the prompt, and propagate it to proxy and
    # sandbox calls below. Writes to the run's own workspace stay allowed.
    if ctx.block_mutating_tools and tool_name == "tool_call":
        from chat.llm.tool_schemas import mutating_tool_call_tools
        requested = args.get("tool_name", "")
        if requested and requested in mutating_tool_call_tools():
            run_label = "cross-user subagent" if is_user_subagent else "inference API"
            return json.dumps({
                "error": (
                    f"Tool '{requested}' is not available in {run_label} "
                    "runs: it changes external state and these runs "
                    "are read-only. Report what the caller should do "
                    "instead in the final response."
                ),
            }), []

    # The AutoProject-run loop tools act on the calling run and only its own
    # top-level model may call them. The top-level
    # loop handles both names in TURN_TOOL_HANDLERS before shared dispatch,
    # so reaching here means a sub-agent or a script asked: refuse
    # explicitly rather than with an unknown-tool error.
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
        elif inner_tool_name not in TOOL_CALL_REGISTRY:
            # List what the prompt offers: the project-only tools only in a
            # project, the *_workspace_file tools only outside one; an AutoProject
            # run has the scheme file tools (not the other project-only
            # ones) and the AutoProject-only tools, which every other
            # conversation lacks.
            from chat.gemini_api.system_prompt import AUTOPROJECT_RUN_EXCLUDED_TOOLS
            from chat.llm.tool_schemas import (
                PROJECT_HIDDEN_WORKSPACE_TOOLS,
                PROJECT_ONLY_TOOL_CALL_TOOLS,
                AUTOPROJECT_ONLY_TOOL_CALL_TOOLS,
            )
            if autoproject_id:
                hidden = AUTOPROJECT_RUN_EXCLUDED_TOOLS
            elif project_id:
                hidden = (
                    PROJECT_HIDDEN_WORKSPACE_TOOLS | AUTOPROJECT_ONLY_TOOL_CALL_TOOLS
                )
            else:
                hidden = (
                    PROJECT_ONLY_TOOL_CALL_TOOLS | AUTOPROJECT_ONLY_TOOL_CALL_TOOLS
                )
            names = [n for n in TOOL_CALL_REGISTRY if n not in hidden]
            available = ", ".join(sorted(names))
            result = json.dumps({"error": f"Unknown tool: '{inner_tool_name}'. Available dynamic tools: {available}."})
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
        result, extra_parts = _split_result(
            await DIRECT_TOOL_HANDLERS[tool_name](ctx, args)
        )
    else:
        # HTTP tools (curl_proxy_get, curl_proxy_post) via route dispatch
        result, notices = await execute_tool_call(
            app, user, tool_name, args, conversation_id=conversation_id,
            block_mutating=ctx.block_mutating_tools,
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
