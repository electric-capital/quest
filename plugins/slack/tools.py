"""Slack dynamic tools (plugin module).

The tool_call-routed Slack tools:

- Legacy grandfathered tools moved from the pre-plugin core registry
  (``list_slack_teams``, ``list_slack_conversations``,
  ``get_slack_conversation_history``, ``get_slack_conversation_replies``,
  ``search_slack_messages``, ``get_slack_user_info``, ``list_slack_users``,
  ``find_slack_channel``, and the no-approval self-DM send
  ``send_slack_dm_to_self`` -- also the one plugin tool in the core
  public-project allowlist via ``_PUBLIC_ALLOWLIST_MIGRATED_TOOLS`` in
  config/plugins.py). Their names predate plugin packaging so they ride
  on the manifest's ``unprefixed_tools`` grandfather list.
- ``slack_download_file`` -- download a Slack-hosted file (PDF, image,
  document, etc.) into the calling conversation's workspace using the
  standard ``slack_`` plugin prefix.
"""

import json
import logging
import mimetypes
import os
import re
import unicodedata
from pathlib import Path
from typing import Any

import httpx

from config.plugin_tool_helpers import arg_str as _arg_str
from config.plugin_types import PluginTool

from plugins.slack import upstream
from plugins.slack.upstream import (
    MAX_FILE_DOWNLOAD_BYTES,
    SLACK_API_BASE,
    get_user_slack_oauth,
)

logger = logging.getLogger(__name__)

_SLACK_DM_SELF_MAX_FILES = 10
_SLACK_FILE_ID_RE = re.compile(r"^F[A-Za-z0-9]{1,64}$")
_SLACK_FILES_DEFAULT_DIR = "slack-files"


# ---------------------------------------------------------------------------
# Argument coercion + result rendering helpers
# ---------------------------------------------------------------------------

def _arg_int(value, default: int) -> int:
    """Coerce a model-supplied optional integer argument."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _arg_bool(value) -> bool:
    """Coerce a model-supplied boolean-ish tool argument to bool."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


async def _run_slack_endpoint(coro) -> str:
    """Await a Slack endpoint coroutine and render a tool result.

    Unwraps ToolResultWithNotices (limit-cap advisories) by merging the
    notices into the response dict under a ``notices`` key, and converts
    HTTPException -- the endpoints' error channel -- to the structured
    ``{"error": ...}`` JSON the other dynamic tools return.
    """
    from fastapi import HTTPException

    from chat.tool_notices import ToolResultWithNotices

    try:
        result = await coro
    except HTTPException as e:
        detail = e.detail
        if isinstance(detail, dict):
            payload = dict(detail)
            payload.setdefault("error", f"slack_http_{e.status_code}")
        else:
            payload = {"error": f"slack_http_{e.status_code}", "message": str(detail)}
        return json.dumps(payload)
    except Exception as e:
        return json.dumps({"error": f"Slack request failed: {e}"})

    notices: list[str] = []
    if isinstance(result, ToolResultWithNotices):
        notices = result.notices
        result = result.result

    if isinstance(result, dict):
        if notices:
            result = {**result, "notices": notices}
        return json.dumps(result, default=str)
    if isinstance(result, list):
        return json.dumps(result, default=str)
    return str(result)


# ---------------------------------------------------------------------------
# Handlers ((ctx, args) shape -- see config/plugin_types.py PluginTool)
# ---------------------------------------------------------------------------

async def _tool_list_slack_teams(ctx, args: dict) -> str:
    return await _run_slack_endpoint(upstream.list_teams(
        user=ctx.user,
        limit=_arg_int(args.get("limit"), 100),
        cursor=_arg_str(args.get("cursor")),
    ))


async def _tool_list_slack_conversations(ctx, args: dict) -> str:
    exclude_archived = args.get("exclude_archived")
    return await _run_slack_endpoint(upstream.list_conversations(
        user=ctx.user,
        types=_arg_str(args.get("types")) or "public_channel,private_channel",
        limit=_arg_int(args.get("limit"), 50),
        cursor=_arg_str(args.get("cursor")),
        exclude_archived=True if exclude_archived is None else _arg_bool(exclude_archived),
        team_id=_arg_str(args.get("team_id")),
    ))


async def _tool_get_slack_conversation_history(ctx, args: dict) -> str:
    channel = _arg_str(args.get("channel"))
    if not channel:
        return json.dumps({"error": "channel is required (a Slack channel ID, e.g. 'C1234567890')."})

    return await _run_slack_endpoint(upstream.get_conversation_history(
        channel=channel,
        user=ctx.user,
        limit=_arg_int(args.get("limit"), 50),
        cursor=_arg_str(args.get("cursor")),
        oldest=_arg_str(args.get("oldest")),
        latest=_arg_str(args.get("latest")),
        inclusive=_arg_bool(args.get("inclusive")),
    ))


async def _tool_get_slack_conversation_replies(ctx, args: dict) -> str:
    channel = _arg_str(args.get("channel"))
    ts = _arg_str(args.get("ts"))
    if not channel or not ts:
        return json.dumps({
            "error": "channel and ts are required (channel ID and the thread parent message timestamp)."
        })

    return await _run_slack_endpoint(upstream.get_conversation_replies(
        channel=channel,
        ts=ts,
        user=ctx.user,
        limit=_arg_int(args.get("limit"), 50),
        cursor=_arg_str(args.get("cursor")),
        oldest=_arg_str(args.get("oldest")),
        latest=_arg_str(args.get("latest")),
        inclusive=_arg_bool(args.get("inclusive")),
    ))


async def _tool_search_slack_messages(ctx, args: dict) -> str:
    query = _arg_str(args.get("query"))
    if not query:
        return json.dumps({"error": "query is required."})

    return await _run_slack_endpoint(upstream.search_messages(
        query=query,
        user=ctx.user,
        count=_arg_int(args.get("count"), 20),
        page=_arg_int(args.get("page"), 1),
        sort=_arg_str(args.get("sort")) or "score",
        sort_dir=_arg_str(args.get("sort_dir")) or "desc",
        team_id=_arg_str(args.get("team_id")),
    ))


async def _tool_get_slack_user_info(ctx, args: dict) -> str:
    user_id = _arg_str(args.get("user_id"))
    if not user_id:
        return json.dumps({"error": "user_id is required (a Slack user ID, e.g. 'U1234567890')."})

    return await _run_slack_endpoint(upstream.get_user_info(user_id=user_id, user=ctx.user))


async def _tool_list_slack_users(ctx, args: dict) -> str:
    return await _run_slack_endpoint(upstream.list_users(
        user=ctx.user,
        limit=_arg_int(args.get("limit"), 50),
        cursor=_arg_str(args.get("cursor")),
        team_id=_arg_str(args.get("team_id")),
    ))


async def _tool_send_slack_dm_to_self(ctx, args: dict) -> str:
    """Send a bot-delivered Slack DM to the user themselves, optionally
    attaching workspace files.

    The recipient is fixed to the authenticated user's own Slack ID, so
    this needs no approval (unlike the send_slack_message action request)
    and is safe to expose in public-project conversations: outbound-only,
    reading nothing beyond the workspace files the model names.
    """
    message = _arg_str(args.get("message"))
    if not message:
        return json.dumps({"error": "message is required."})

    files = args.get("files")
    if files is None:
        files = []
    if not isinstance(files, list) or not all(
        isinstance(f, str) and f.strip() for f in files
    ):
        return json.dumps({
            "error": "files must be a list of workspace-relative file paths.",
        })
    files = [f.strip() for f in files]
    if len(files) > _SLACK_DM_SELF_MAX_FILES:
        return json.dumps({
            "error": (
                f"Too many files ({len(files)}); at most "
                f"{_SLACK_DM_SELF_MAX_FILES} files per DM."
            ),
        })

    resolved: list[tuple[str, bytes]] = []
    if files:
        from chat.action_request_types._io_attachments import read_workspace_file_bytes

        for raw_path in files:
            try:
                filename, data, _content_type = await read_workspace_file_bytes(
                    ctx.conversation_id, ctx.project_id, raw_path,
                )
            except RuntimeError as exc:
                return json.dumps({"error": str(exc)})
            resolved.append((filename, data))

    return await _run_slack_endpoint(
        upstream.send_dm_to_self(user=ctx.user, text=message, files=resolved or None)
    )


async def _tool_find_slack_channel(ctx, args: dict) -> str:
    """Search for Slack channels by name substring.

    Fetches channels visible to the user via conversations.list and filters
    by case-insensitive substring match on channel name. Uses auth.teams.list
    (bot token) to resolve workspace team IDs and names, since org-level
    installs store an Enterprise ID (E-prefix) rather than a workspace ID
    (T-prefix) in default_team_id.

    Returns:
        JSON string with matching channels, each containing channel_id,
        channel_name, team_id, and team_name.
    """
    slack_oauth = get_user_slack_oauth(ctx.user)
    user_token = slack_oauth.get("access_token")
    if not user_token:
        return json.dumps({
            "error": "Slack not connected. The user needs to connect Slack via Settings > Data Connections."
        })

    search_lower = str(args.get("search", "")).strip().lower()
    if not search_lower:
        return json.dumps({"error": "Search string cannot be empty."})

    try:
        async with httpx.AsyncClient() as client:
            user_headers = {"Authorization": f"Bearer {user_token}"}

            # Resolve workspace team IDs. The stored default_team_id is an
            # Enterprise ID (E-prefix) for org-level installs, but
            # conversations.list requires workspace IDs (T-prefix).
            # Use auth.teams.list (bot token) to discover workspaces.
            workspace_teams: list[dict[str, str]] = []  # [{id, name}, ...]
            try:
                bot_token = upstream.get_slack_bot_token()
                teams_resp = await client.get(
                    f"{SLACK_API_BASE}/auth.teams.list",
                    params={"limit": 100},
                    headers={"Authorization": f"Bearer {bot_token}"},
                )
                teams_data = teams_resp.json()
                if teams_data.get("ok"):
                    workspace_teams = [
                        {"id": t["id"], "name": t.get("name", t["id"])}
                        for t in teams_data.get("teams", [])
                    ]
            except Exception:
                logger.warning(
                    "[find_slack_channel] Failed to fetch workspace teams",
                    exc_info=True,
                )

            # Fall back to default_team_id if auth.teams.list didn't work
            if not workspace_teams:
                default_team_id = slack_oauth.get("default_team_id", "")
                if not default_team_id:
                    return json.dumps({
                        "error": "Could not determine workspace. Please reconnect Slack via Settings > Data Connections."
                    })
                workspace_teams = [{"id": default_team_id, "name": ""}]

            # Search channels across all workspaces
            matches = []
            for workspace in workspace_teams:
                ws_id = workspace["id"]
                ws_name = workspace["name"]
                cursor = None
                max_pages = 10
                page = 0

                while page < max_pages:
                    page += 1
                    params: dict[str, Any] = {
                        "types": "public_channel,private_channel",
                        "limit": 200,
                        "exclude_archived": True,
                        "team_id": ws_id,
                    }
                    if cursor:
                        params["cursor"] = cursor

                    resp = await client.get(
                        f"{SLACK_API_BASE}/conversations.list",
                        params=params,
                        headers=user_headers,
                    )
                    data = resp.json()

                    if not data.get("ok"):
                        logger.warning(
                            "[find_slack_channel] conversations.list failed for "
                            "workspace %s: %s",
                            ws_id, data.get("error"),
                        )
                        break  # Skip this workspace, try others

                    for channel in data.get("channels", []):
                        channel_name = channel.get("name", "")
                        if search_lower in channel_name.lower():
                            matches.append({
                                "channel_id": channel["id"],
                                "channel_name": channel_name,
                                "team_id": ws_id,
                                "team_name": ws_name,
                            })

                    next_cursor = data.get("response_metadata", {}).get("next_cursor", "")
                    if not next_cursor:
                        break
                    cursor = next_cursor

        return json.dumps({
            "match_count": len(matches),
            "channels": matches,
        })

    except Exception as e:
        logger.exception("[find_slack_channel] Failed to search channels")
        return json.dumps({"error": f"Channel search failed: {e}"})


def _default_slack_filename(file_id: str, file_obj: dict) -> str:
    """Derive a safe single-component filename from Slack ``files.info`` metadata."""
    from chat.gemini_api.tool_handlers import _sanitize_workspace_filename

    mimetype = (file_obj.get("mimetype") or "").split(";", 1)[0].strip().lower()
    filetype = (file_obj.get("filetype") or "").strip().lower()

    ext = ""
    if filetype and filetype.isalnum() and len(filetype) <= 10:
        ext = f".{filetype}"
    elif mimetype:
        guessed = mimetypes.guess_extension(mimetype) or ""
        if guessed:
            ext = guessed

    for candidate in (file_obj.get("name"), file_obj.get("title")):
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        cleaned = "".join(
            "_" if unicodedata.category(ch).startswith("C") else ch
            for ch in candidate
        )
        cleaned = _sanitize_workspace_filename(cleaned).strip()
        if cleaned and cleaned not in (".", ".."):
            # If falling back to title (often lacks an extension), append one.
            if candidate is file_obj.get("title") and ext and not Path(cleaned).suffix:
                cleaned = f"{cleaned}{ext}"
            return cleaned

    return f"slack-file-{file_id}{ext or '.bin'}"


def _resolve_save_destination(
    workspace_root: Path,
    path_arg: str | None,
    default_filename: str,
) -> Path | str:
    """Resolve the workspace-relative destination for a downloaded Slack file.

    Returns the resolved absolute Path, or an error message string.
    Mirrors ``m365_save_mail_attachment`` / ``github_get_job_log`` semantics:
    default directory ``slack-files/``; a trailing slash (or an existing
    directory) means "put the default filename inside"; absolute paths,
    ``..`` segments, and symlinks escaping the workspace are rejected.
    """
    if not path_arg:
        rel_path = Path(_SLACK_FILES_DEFAULT_DIR) / default_filename
    else:
        candidate = Path(path_arg)
        if candidate.is_absolute():
            return (
                "Invalid path: absolute paths are not allowed. "
                "Provide a workspace-relative path."
            )
        if any(part == ".." for part in candidate.parts):
            return "Invalid path: parent-directory traversal ('..') is not allowed."
        treat_as_dir = path_arg.endswith("/") or path_arg.endswith(os.sep)
        if not treat_as_dir:
            probe = workspace_root / candidate
            if probe.exists() and probe.is_dir():
                treat_as_dir = True
        rel_path = candidate / default_filename if treat_as_dir else candidate

    file_path = (workspace_root / rel_path).resolve()
    try:
        file_path.relative_to(workspace_root)
    except ValueError:
        return "Invalid path: resolved destination is outside the conversation workspace."
    if file_path.exists() and file_path.is_dir():
        return "Invalid path: destination resolves to a directory."
    return file_path


async def _tool_slack_download_file(ctx, args: dict) -> str:
    """Download a Slack file (PDF, image, document, etc.) into the workspace."""
    from fastapi import HTTPException

    from chat.gemini_api.tool_handlers import (
        conversation_workspace_dir,
        _publish_file_list_changed,
    )

    file_id = _arg_str(args.get("file_id"))
    if not file_id or not _SLACK_FILE_ID_RE.fullmatch(file_id):
        return json.dumps({
            "error": (
                "file_id is required and must be a Slack file ID starting with 'F' "
                "(e.g. 'F0123456789', from a message's 'files' array)."
            ),
        })

    if not getattr(ctx, "conversation_id", None):
        return json.dumps({
            "error": (
                "slack_download_file requires a conversation workspace, "
                "which this call has no access to."
            ),
        })

    try:
        info = await upstream.get_file_info(file_id=file_id, user=ctx.user)
    except HTTPException as exc:
        detail = exc.detail
        if isinstance(detail, dict):
            payload = dict(detail)
            payload.setdefault("error", f"slack_http_{exc.status_code}")
        else:
            payload = {"error": f"slack_http_{exc.status_code}", "message": str(detail)}
        return json.dumps(payload)
    except Exception as exc:
        return json.dumps({"error": f"Slack file lookup failed: {exc}"})

    file_obj = info.get("file") if isinstance(info, dict) else None
    if not isinstance(file_obj, dict):
        return json.dumps({"error": f"Slack returned no file metadata for '{file_id}'."})

    mode = (file_obj.get("mode") or "").lower()
    if mode == "tombstone":
        return json.dumps({
            "error": "file_deleted",
            "message": f"Slack file '{file_id}' has been deleted and can no longer be downloaded.",
        })

    download_url = file_obj.get("url_private_download") or file_obj.get("url_private")
    if not download_url:
        external_url = file_obj.get("external_url")
        external_type = file_obj.get("external_type")
        if mode == "external" or external_url:
            return json.dumps({
                "error": "external_file_not_hosted_by_slack",
                "message": (
                    f"Slack file '{file_id}' is an externally hosted file "
                    f"({external_type or 'external'}) rather than a Slack-hosted upload "
                    "and has no Slack download URL."
                ),
                "external_type": external_type,
                "external_url": external_url,
            })
        return json.dumps({
            "error": "no_download_url",
            "message": f"Slack file '{file_id}' does not have a downloadable private URL.",
        })

    declared_size = file_obj.get("size")
    if isinstance(declared_size, int) and declared_size > MAX_FILE_DOWNLOAD_BYTES:
        return json.dumps({
            "error": "file_too_large",
            "message": (
                f"File is {declared_size:,} bytes, above the "
                f"{MAX_FILE_DOWNLOAD_BYTES // (1024 * 1024)} MB download limit."
            ),
        })

    workspace_root = (
        await conversation_workspace_dir(ctx.conversation_id)
    ).resolve()
    default_filename = _default_slack_filename(file_id, file_obj)
    destination = _resolve_save_destination(
        workspace_root, _arg_str(args.get("path")), default_filename,
    )
    if isinstance(destination, str):
        return json.dumps({"error": destination})

    expected_mimetype = file_obj.get("mimetype")
    try:
        dl = await upstream.download_private_file(
            url=download_url,
            user=ctx.user,
            destination=destination,
            expected_mimetype=expected_mimetype,
            max_bytes=MAX_FILE_DOWNLOAD_BYTES,
        )
    except HTTPException as exc:
        detail = exc.detail
        if isinstance(detail, dict):
            payload = dict(detail)
            payload.setdefault("error", f"slack_http_{exc.status_code}")
        else:
            payload = {"error": f"slack_http_{exc.status_code}", "message": str(detail)}
        return json.dumps(payload)
    except Exception as exc:
        return json.dumps({"error": f"Failed to download Slack file: {exc}"})

    _publish_file_list_changed(
        ctx.user["id"], "conversation", ctx.conversation_id, ctx.project_id,
    )

    rel_written = destination.relative_to(workspace_root).as_posix()
    size_bytes = dl["size_bytes"]
    content_type = expected_mimetype or dl["content_type"]
    return json.dumps({
        "status": "success",
        "file_id": file_id,
        "path": rel_written,
        "filename": destination.name,
        "title": file_obj.get("title") or destination.name,
        "size_bytes": size_bytes,
        "content_type": content_type,
        "message": (
            f"Slack file saved to the workspace as '{rel_written}' "
            f"({size_bytes:,} bytes). Use get_workspace_file to read or inspect it."
        ),
    })


# ---------------------------------------------------------------------------
# Tool specs (legacy tools moved verbatim from the pre-plugin TOOL_CALL_REGISTRY)
# ---------------------------------------------------------------------------

FIND_SLACK_CHANNEL_TOOL = PluginTool(
    spec={
        "name": "find_slack_channel",
        "description": (
            "Search for Slack channels by name. Returns matching channels with their "
            "channel ID, name, team ID, and team name. Use this to look up a channel ID "
            "before sending a message via create_action_request. The search is a "
            "case-insensitive substring match on channel names. For example, searching "
            "'general' will match '#general', '#general-engineering', etc. "
            "Only returns public and private channels visible to the user (not DMs). "
            "Requires the user to have connected their Slack account."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "search": {
                    "type": "string",
                    "description": (
                        "Substring to search for in channel names. Case-insensitive. "
                        "Example: 'general', 'eng', 'random'."
                    ),
                },
                "intent_message": {
                    "type": "string",
                    "description": (
                        "A brief, user-friendly summary of your intent "
                        "(max 50 characters). Example: 'Find #general channel'."
                    ),
                },
            },
            "required": ["search"],
        },
    },
    handler=_tool_find_slack_channel,
    requires_service="slack",
)

LIST_SLACK_TEAMS_TOOL = PluginTool(
    spec={
        "name": "list_slack_teams",
        "description": (
            "List the Slack workspaces accessible to Quest (via the shared "
            "org-level bot token). Returns each workspace's team ID "
            "(T-prefixed) and name. Use a team ID as the team_id parameter "
            "of list_slack_conversations / search_slack_messages / "
            "list_slack_users to target a specific workspace."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of workspaces to return (default 100).",
                },
                "cursor": {
                    "type": "string",
                    "description": "Pagination cursor from a previous response's response_metadata.next_cursor.",
                },
                "intent_message": {
                    "type": "string",
                    "description": (
                        "A brief, user-friendly summary of your intent "
                        "(max 50 characters). Example: 'List Slack workspaces'."
                    ),
                },
            },
            "required": [],
        },
    },
    handler=_tool_list_slack_teams,
    requires_service="slack",
)

LIST_SLACK_CONVERSATIONS_TOOL = PluginTool(
    spec={
        "name": "list_slack_conversations",
        "description": (
            "List Slack conversations (channels, DMs, group messages) "
            "visible to the user. Returns the Slack conversations.list "
            "response (channel IDs start with 'C'). Paginate with the "
            "cursor from response_metadata.next_cursor. Requires the user "
            "to have connected their Slack account."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "types": {
                    "type": "string",
                    "description": (
                        "Comma-separated conversation types: public_channel, "
                        "private_channel, mpim, im "
                        "(default: 'public_channel,private_channel')."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of results (1-50, default 50).",
                },
                "cursor": {
                    "type": "string",
                    "description": "Pagination cursor from a previous response's response_metadata.next_cursor.",
                },
                "exclude_archived": {
                    "type": "boolean",
                    "description": "Exclude archived channels (default: true).",
                },
                "team_id": {
                    "type": "string",
                    "description": (
                        "Workspace team ID (T-prefixed, from list_slack_teams). "
                        "Omit to use the user's default workspace."
                    ),
                },
                "intent_message": {
                    "type": "string",
                    "description": (
                        "A brief, user-friendly summary of your intent "
                        "(max 50 characters). Example: 'List Slack channels'."
                    ),
                },
            },
            "required": [],
        },
    },
    handler=_tool_list_slack_conversations,
    requires_service="slack",
)

GET_SLACK_CONVERSATION_HISTORY_TOOL = PluginTool(
    spec={
        "name": "get_slack_conversation_history",
        "description": (
            "Get messages from a Slack channel or DM (Slack "
            "conversations.history). Timestamps are Unix seconds with "
            "microseconds (e.g. '1234567890.123456'). Paginate with the "
            "cursor from response_metadata.next_cursor while has_more is "
            "true. Requires the user to have connected their Slack account."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "channel": {
                    "type": "string",
                    "description": "Channel ID (e.g. 'C1234567890', from list_slack_conversations or find_slack_channel).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of messages (1-50, default 50).",
                },
                "cursor": {
                    "type": "string",
                    "description": "Pagination cursor from a previous response's response_metadata.next_cursor.",
                },
                "oldest": {
                    "type": "string",
                    "description": "Only messages after this Unix timestamp (e.g. '1234567890.123456').",
                },
                "latest": {
                    "type": "string",
                    "description": "Only messages before this Unix timestamp.",
                },
                "inclusive": {
                    "type": "boolean",
                    "description": "Include messages with timestamps exactly matching oldest/latest (default: false).",
                },
                "intent_message": {
                    "type": "string",
                    "description": (
                        "A brief, user-friendly summary of your intent "
                        "(max 50 characters). Example: 'Read #general history'."
                    ),
                },
            },
            "required": ["channel"],
        },
    },
    handler=_tool_get_slack_conversation_history,
    requires_service="slack",
)

GET_SLACK_CONVERSATION_REPLIES_TOOL = PluginTool(
    spec={
        "name": "get_slack_conversation_replies",
        "description": (
            "Get the replies in a Slack thread (Slack conversations.replies). "
            "Pass the parent message's timestamp as ts. Paginate with the "
            "cursor from response_metadata.next_cursor while has_more is "
            "true. Requires the user to have connected their Slack account."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "channel": {
                    "type": "string",
                    "description": "Channel ID the thread lives in (e.g. 'C1234567890').",
                },
                "ts": {
                    "type": "string",
                    "description": "Thread parent message timestamp (e.g. '1234567890.123456').",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of messages (1-50, default 50).",
                },
                "cursor": {
                    "type": "string",
                    "description": "Pagination cursor from a previous response's response_metadata.next_cursor.",
                },
                "oldest": {
                    "type": "string",
                    "description": "Only messages after this Unix timestamp.",
                },
                "latest": {
                    "type": "string",
                    "description": "Only messages before this Unix timestamp.",
                },
                "inclusive": {
                    "type": "boolean",
                    "description": "Include messages with timestamps exactly matching oldest/latest (default: false).",
                },
                "intent_message": {
                    "type": "string",
                    "description": (
                        "A brief, user-friendly summary of your intent "
                        "(max 50 characters). Example: 'Read thread replies'."
                    ),
                },
            },
            "required": ["channel", "ts"],
        },
    },
    handler=_tool_get_slack_conversation_replies,
    requires_service="slack",
)

SEARCH_SLACK_MESSAGES_TOOL = PluginTool(
    spec={
        "name": "search_slack_messages",
        "description": (
            "Search Slack messages (Slack search.messages). The query "
            "supports Slack search syntax (e.g. 'in:#general from:@user "
            "project update'). Results are paginated by page number, not "
            "cursor. Requires the user to have connected their Slack "
            "account."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query (supports Slack search syntax).",
                },
                "count": {
                    "type": "integer",
                    "description": "Number of results per page (max 100, default 20).",
                },
                "page": {
                    "type": "integer",
                    "description": "Page number, 1-indexed (default 1).",
                },
                "sort": {
                    "type": "string",
                    "description": "Sort by 'score' (relevance, default) or 'timestamp'.",
                },
                "sort_dir": {
                    "type": "string",
                    "description": "Sort direction: 'asc' or 'desc' (default 'desc').",
                },
                "team_id": {
                    "type": "string",
                    "description": (
                        "Workspace team ID (T-prefixed, from list_slack_teams). "
                        "Omit to use the user's default workspace."
                    ),
                },
                "intent_message": {
                    "type": "string",
                    "description": (
                        "A brief, user-friendly summary of your intent "
                        "(max 50 characters). Example: 'Search Slack for updates'."
                    ),
                },
            },
            "required": ["query"],
        },
    },
    handler=_tool_search_slack_messages,
    requires_service="slack",
)

GET_SLACK_USER_INFO_TOOL = PluginTool(
    spec={
        "name": "get_slack_user_info",
        "description": (
            "Get information about a Slack user by user ID (Slack "
            "users.info): name, display name, email (when visible), "
            "timezone, and status. User IDs start with 'U' (e.g. from "
            "message 'user' fields). Requires the user to have connected "
            "their Slack account."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "string",
                    "description": "Slack user ID (e.g. 'U1234567890').",
                },
                "intent_message": {
                    "type": "string",
                    "description": (
                        "A brief, user-friendly summary of your intent "
                        "(max 50 characters). Example: 'Look up Slack user'."
                    ),
                },
            },
            "required": ["user_id"],
        },
    },
    handler=_tool_get_slack_user_info,
    requires_service="slack",
)

LIST_SLACK_USERS_TOOL = PluginTool(
    spec={
        "name": "list_slack_users",
        "description": (
            "List the users in a Slack workspace (Slack users.list). "
            "Paginate with the cursor from response_metadata.next_cursor. "
            "Requires the user to have connected their Slack account."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of results (1-50, default 50).",
                },
                "cursor": {
                    "type": "string",
                    "description": "Pagination cursor from a previous response's response_metadata.next_cursor.",
                },
                "team_id": {
                    "type": "string",
                    "description": (
                        "Workspace team ID (T-prefixed, from list_slack_teams). "
                        "Omit to use the user's default workspace."
                    ),
                },
                "intent_message": {
                    "type": "string",
                    "description": (
                        "A brief, user-friendly summary of your intent "
                        "(max 50 characters). Example: 'List Slack users'."
                    ),
                },
            },
            "required": [],
        },
    },
    handler=_tool_list_slack_users,
    requires_service="slack",
)

SEND_SLACK_DM_TO_SELF_TOOL = PluginTool(
    spec={
        "name": "send_slack_dm_to_self",
        "description": (
            "Send a Slack DM to the user themselves, delivered by the "
            "Quest bot -- no approval needed. The right choice for 'send "
            "me a reminder' / 'DM me' style requests, notifications, and "
            "scheduled routines. Optionally attaches files from this "
            "conversation's workspace. "
            "Requires the user to have connected their Slack account."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": (
                        "Message text in Slack mrkdwn format (*bold*, "
                        "_italic_, <https://url|link text>), NOT standard "
                        "Markdown."
                    ),
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional paths, relative to this conversation's "
                        "workspace, of files to attach (max 10 files, 50 MB "
                        "each). The files are uploaded to the DM alongside "
                        "the message. Project files must be copied into this "
                        "conversation's workspace first (in a project "
                        "conversation: `copy_file` from `proj://` to "
                        "`chat://`)."
                    ),
                },
                "intent_message": {
                    "type": "string",
                    "description": (
                        "A brief, user-friendly summary of your intent "
                        "(max 50 characters). Example: 'DM report to user'."
                    ),
                },
            },
            "required": ["message"],
        },
    },
    handler=_tool_send_slack_dm_to_self,
    requires_service="slack",
    mutating=True,
)

SLACK_DOWNLOAD_FILE_TOOL = PluginTool(
    spec={
        "name": "slack_download_file",
        "description": (
            "Download a Slack-hosted file (PDF, image, spreadsheet, document, "
            "etc.) into this conversation's workspace (default folder "
            "'slack-files/'; override with 'path'). Get the file_id (starts "
            "with 'F', e.g. 'F0123456789') from the 'files' array on messages "
            "returned by get_slack_conversation_history, "
            "get_slack_conversation_replies, or search_slack_messages. Read "
            "the saved file afterwards with get_workspace_file (which handles "
            "PDFs and images) or process it with run_python / run_script. "
            "50 MB limit. Requires the user to have connected Slack with the "
            "'files:read' scope."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_id": {
                    "type": "string",
                    "description": (
                        "Slack file ID (starts with 'F', e.g. 'F0123456789'), "
                        "from a message's 'files' array."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Optional destination relative to this conversation's "
                        "workspace. A trailing '/' (or an existing directory) "
                        "means 'put the original filename inside this "
                        "directory'; otherwise the value is the full file "
                        "path. Defaults to 'slack-files/<original name>'."
                    ),
                },
                "intent_message": {
                    "type": "string",
                    "description": (
                        "A brief, user-friendly summary of your intent "
                        "(max 50 characters). Example: 'Download Slack PDF'."
                    ),
                },
            },
            "required": ["file_id"],
        },
    },
    handler=_tool_slack_download_file,
    requires_service="slack",
)


# Legacy pre-plugin tools whose infix names predate the ``slack_`` prefix rule.
_LEGACY_TOOLS = (
    FIND_SLACK_CHANNEL_TOOL,
    LIST_SLACK_TEAMS_TOOL,
    LIST_SLACK_CONVERSATIONS_TOOL,
    GET_SLACK_CONVERSATION_HISTORY_TOOL,
    GET_SLACK_CONVERSATION_REPLIES_TOOL,
    SEARCH_SLACK_MESSAGES_TOOL,
    GET_SLACK_USER_INFO_TOOL,
    LIST_SLACK_USERS_TOOL,
    SEND_SLACK_DM_TO_SELF_TOOL,
)

LEGACY_UNPREFIXED_TOOL_NAMES = frozenset(t.spec["name"] for t in _LEGACY_TOOLS)

ALL_TOOLS = (
    *_LEGACY_TOOLS,
    SLACK_DOWNLOAD_FILE_TOOL,
)

ALL_TOOL_NAMES = frozenset(t.spec["name"] for t in ALL_TOOLS)

# Script-bridge invocable tools (POST /api/tool-call). Excludes
# slack_download_file because workspace downloads require conversation
# context; send_slack_dm_to_self stays for pre-plugin parity (its file
# attachments fail with a structured error from the bridge).
SCRIPT_TOOL_NAMES = LEGACY_UNPREFIXED_TOOL_NAMES
