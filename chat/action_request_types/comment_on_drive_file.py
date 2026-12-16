"""CommentOnDriveFileHandler -- approve-to-comment action request for Drive.

The model issues a
``create_action_request(request_type="comment_on_drive_file",
params={"file_id": "...", ...}, reasoning="...")``
call which appends an inline approval card to the chat. On Approve, the
handler either creates a new top-level comment on the file/Doc/Sheet/Slides
via ``POST /drive/v3/files/{fileId}/comments`` or replies to an existing
comment thread via ``POST /drive/v3/files/{fileId}/comments/{commentId}/replies``
(with optional ``action: "resolve"`` or ``"reopen"``).

Proposal-time upstream validation (``validate_against_upstream``) fetches
live file metadata (and the parent comment when replying) so missing files,
folders, non-commentable items, missing/deleted comments, and no-op
resolve/reopen calls fail same-turn while capturing document title and
thread context for the approval card.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

import httpx

# Imported as a module-local name (rather than via _drive) so tests can
# monkeypatch
# ``chat.action_request_types.comment_on_drive_file.make_authenticated_request``.
from auth.google_credentials import make_authenticated_request
from chat.action_request_types._drive import (
    DRIVE_API_BASE,
    DRIVE_SCOPE as _DRIVE_SCOPE,
    _DRIVE_ID_RE,
    _FOLDER_MIME_TYPE,
    _MIME_TYPE_LABELS,
    _drive_full_scope_reauth_message,
    _is_scope_error,
    drive_item_url,
)
from chat.action_request_types._google import _extract_google_api_error, require_google_scope
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types.base import ActionRequestHandler
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

# Server-injected `comment_context` snapshot (from validate_against_upstream)
# is intentionally excluded from _ALLOWED_PARAMS so the model cannot spoof it.
_ALLOWED_PARAMS = frozenset({
    "file_id",
    "content",
    "comment_id",
    "action",
    "quoted_text",
})

_VALID_ACTIONS = ("resolve", "reopen")
_MAX_COMMENT_LENGTH = 10_000
_MAX_QUOTED_TEXT_LENGTH = 2_000
_PARENT_EXCERPT_MAX_LEN = 300

_COMMENT_CREATE_FIELDS = (
    "id,content,author(displayName,emailAddress),createdTime,resolved,"
    "quotedFileContent(value)"
)
_REPLY_CREATE_FIELDS = (
    "id,content,action,author(displayName,emailAddress),createdTime"
)


def _reauth_message() -> str:
    return _drive_full_scope_reauth_message("Commenting on Google Drive files")


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


class CommentOnDriveFileHandler(ActionRequestHandler):
    """Create a Drive comment or reply to/resolve/reopen an existing thread.

    Params:
        file_id (str, required): Bare Drive file / Doc / Sheet / Slides ID.
        content (str, optional*): Plain-text comment or reply body (max 10,000
            chars). *Required for new comments and for replies without an
            ``action``; optional when replying with ``action`` (``"resolve"``
            or ``"reopen"``).
        comment_id (str, optional): Existing comment ID to reply to. When
            omitted, creates a new top-level comment thread.
        action (str, optional): ``"resolve"`` or ``"reopen"``. Only valid
            alongside ``comment_id``.
        quoted_text (str, optional): Passage from the document to attach as
            quoted context on a new comment (max 2,000 chars). Only valid when
            creating a new comment (``comment_id`` omitted).
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.COMMENT_ON_DRIVE_FILE

    @property
    def display_name(self) -> str:
        return "Comment on Drive File"

    @property
    def approve_label(self) -> str:
        return "Post Comment"

    @property
    def resolved_label(self) -> str:
        return "Commented"

    def summary_snippet(self, params: dict) -> str:
        ctx = params.get("comment_context")
        file_name = ""
        if isinstance(ctx, dict):
            file_name = str(ctx.get("file_name") or "").strip()
        target = file_name or str(params.get("file_id") or "")

        content = str(params.get("content") or "").strip()
        comment_id = str(params.get("comment_id") or "").strip()
        action = str(params.get("action") or "").strip()

        if comment_id:
            if action == "resolve":
                prefix = f"Reply & resolve on {target}" if content else f"Resolve thread on {target}"
            elif action == "reopen":
                prefix = f"Reply & reopen on {target}" if content else f"Reopen thread on {target}"
            else:
                prefix = f"Reply on {target}"
            return f"{prefix}: {content}" if content else prefix

        if target and content:
            return f"{target}: {content}"
        return target or content

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        file_id = params.get("file_id")
        if file_id is None or not isinstance(file_id, str):
            raise ValueError("Missing required parameter: file_id")
        file_id = file_id.strip()
        if not file_id:
            raise ValueError("file_id must be a non-empty string")
        if not _DRIVE_ID_RE.match(file_id):
            raise ValueError(
                "file_id must be a bare Google Drive file ID (not a full URL)."
            )

        validated: dict = {"file_id": file_id}

        comment_id = params.get("comment_id")
        if comment_id is not None:
            if not isinstance(comment_id, str):
                raise ValueError("comment_id must be a string if provided")
            comment_id = comment_id.strip()
            if not comment_id:
                raise ValueError("comment_id must be a non-empty string if provided")
            if not _DRIVE_ID_RE.match(comment_id):
                raise ValueError(
                    f"comment_id is not a valid Drive comment ID: {comment_id!r}"
                )
            validated["comment_id"] = comment_id

        action = params.get("action")
        if action is not None:
            if not isinstance(action, str) or action.strip() not in _VALID_ACTIONS:
                allowed = ", ".join(_VALID_ACTIONS)
                raise ValueError(f"action must be one of: {allowed}")
            if "comment_id" not in validated:
                raise ValueError(
                    "action ('resolve' / 'reopen') is only valid when replying to "
                    "an existing comment (comment_id must be provided)."
                )
            validated["action"] = action.strip()

        quoted_text = params.get("quoted_text")
        if quoted_text is not None:
            if not isinstance(quoted_text, str):
                raise ValueError("quoted_text must be a string if provided")
            quoted_text = quoted_text.strip()
            if not quoted_text:
                raise ValueError("quoted_text must be a non-empty string if provided")
            if len(quoted_text) > _MAX_QUOTED_TEXT_LENGTH:
                raise ValueError(
                    f"quoted_text exceeds the {_MAX_QUOTED_TEXT_LENGTH}-character limit"
                )
            if "comment_id" in validated:
                raise ValueError(
                    "quoted_text is only valid when creating a new comment "
                    "(omit comment_id)."
                )
            validated["quoted_text"] = quoted_text

        content = params.get("content")
        if content is not None:
            if not isinstance(content, str):
                raise ValueError("content must be a string")
            content = content.strip()
            if not content:
                raise ValueError("content must be a non-empty string")
            if len(content) > _MAX_COMMENT_LENGTH:
                raise ValueError(
                    f"content exceeds the {_MAX_COMMENT_LENGTH}-character limit"
                )
            validated["content"] = content
        elif "action" not in validated:
            raise ValueError(
                "Missing required parameter: content (required unless replying "
                "with action='resolve' or 'reopen')."
            )

        return validated

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """Fetch live file metadata (and parent comment when replying) so
        invalid targets fail same-turn and the card shows document & thread
        context."""
        google_services_oauth = (user or {}).get("google_services_oauth") or {}
        if not google_services_oauth.get("access_token"):
            return params

        file_id = params["file_id"]
        quoted_id = quote(file_id, safe="")
        meta_url = (
            f"{DRIVE_API_BASE}/files/{quoted_id}"
            "?fields=id,name,mimeType,webViewLink,trashed,capabilities(canComment)"
            "&supportsAllDrives=true"
        )

        snapshot: dict = {}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                meta_resp = await make_authenticated_request(
                    client, user, "GET", meta_url,
                )
                if meta_resp.status_code == 404:
                    raise ValueError(f"Drive file not found: {file_id}")
                if meta_resp.status_code >= 400:
                    logger.warning(
                        "[comment_on_drive_file] Metadata pre-check HTTP %s for %s; deferring",
                        meta_resp.status_code,
                        file_id,
                    )
                    return params
                file_meta = meta_resp.json()

                file_name = str(file_meta.get("name") or "").strip() or file_id
                file_mime = str(file_meta.get("mimeType") or "")
                if file_mime == _FOLDER_MIME_TYPE:
                    raise ValueError(
                        f"Cannot comment on '{file_name}': Google Drive folders "
                        "do not support comments."
                    )
                if file_meta.get("trashed") is True:
                    raise ValueError(
                        f"Cannot comment on '{file_name}' because it is in the trash."
                    )
                capabilities = file_meta.get("capabilities") or {}
                if capabilities.get("canComment") is False:
                    raise ValueError(
                        f"You do not have permission to comment on '{file_name}'."
                    )

                snapshot["file_name"] = str(file_meta.get("name") or "")
                snapshot["mime_type"] = file_mime
                snapshot["web_view_link"] = str(file_meta.get("webViewLink") or "")

                comment_id = params.get("comment_id")
                if comment_id:
                    quoted_cid = quote(comment_id, safe="")
                    comment_url = (
                        f"{DRIVE_API_BASE}/files/{quoted_id}/comments/{quoted_cid}"
                        "?fields=id,content,deleted,resolved,"
                        "author(displayName,emailAddress),quotedFileContent(value)"
                    )
                    c_resp = await make_authenticated_request(
                        client, user, "GET", comment_url,
                    )
                    if c_resp.status_code == 404:
                        raise ValueError(
                            f"Comment '{comment_id}' not found on '{file_name}'. "
                            f"Read /drive/v3/files/{file_id}/comments first to get "
                            "current comment IDs."
                        )
                    if c_resp.status_code < 400:
                        c_meta = c_resp.json()
                        if c_meta.get("deleted") is True:
                            raise ValueError(
                                f"Cannot reply to comment '{comment_id}' on "
                                f"'{file_name}' because it has been deleted."
                            )
                        is_resolved = bool(c_meta.get("resolved", False))
                        action = params.get("action")
                        if not params.get("content"):
                            if action == "resolve" and is_resolved:
                                raise ValueError(
                                    f"Comment '{comment_id}' on '{file_name}' "
                                    "is already resolved."
                                )
                            if action == "reopen" and not is_resolved:
                                raise ValueError(
                                    f"Comment '{comment_id}' on '{file_name}' "
                                    "is already open."
                                )

                        author_obj = c_meta.get("author") or {}
                        author_name = (
                            str(author_obj.get("displayName") or "").strip()
                            or str(author_obj.get("emailAddress") or "").strip()
                        )
                        parent_content = str(c_meta.get("content") or "").strip()
                        quoted_obj = c_meta.get("quotedFileContent") or {}
                        parent_quoted = str(quoted_obj.get("value") or "").strip()

                        snapshot["parent_comment"] = {
                            "author": author_name,
                            "content": _truncate(parent_content, _PARENT_EXCERPT_MAX_LEN),
                            "quoted_text": _truncate(parent_quoted, _PARENT_EXCERPT_MAX_LEN),
                            "resolved": is_resolved,
                        }
        except ValueError:
            raise
        except Exception:
            logger.warning(
                "[comment_on_drive_file] Upstream pre-check failed for %s; deferring",
                file_id,
                exc_info=True,
            )
            return params

        return {**params, "comment_context": snapshot}

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        ctx = params.get("comment_context")
        if not isinstance(ctx, dict):
            ctx = {}

        file_name = str(ctx.get("file_name") or "").strip()
        mime_type = str(ctx.get("mime_type") or "").strip()
        kind = _MIME_TYPE_LABELS.get(mime_type, "")
        if file_name and kind:
            file_value = f"{file_name} ({kind})"
        elif file_name:
            file_value = file_name
        else:
            file_value = str(params.get("file_id") or "")

        fields: list[dict] = [{"key": "File", "value": file_value}]

        comment_id = params.get("comment_id")
        action = params.get("action")
        content = params.get("content")

        if comment_id:
            if action == "resolve":
                action_label = "Reply & resolve thread" if content else "Resolve thread"
            elif action == "reopen":
                action_label = "Reply & reopen thread" if content else "Reopen thread"
            else:
                action_label = "Reply to comment"
            fields.append({"key": "Action", "value": action_label})

            parent = ctx.get("parent_comment")
            if isinstance(parent, dict) and (parent.get("content") or parent.get("author")):
                author = str(parent.get("author") or "").strip()
                excerpt = str(parent.get("content") or "").strip()
                status_tag = " [resolved]" if parent.get("resolved") else ""
                if author and excerpt:
                    thread_val = f"{author}: {excerpt}{status_tag}"
                else:
                    thread_val = f"{author or excerpt}{status_tag}"
                fields.append({"key": "Thread", "value": thread_val})
                if parent.get("quoted_text"):
                    fields.append({
                        "key": "Quoted text",
                        "value": str(parent["quoted_text"]),
                    })
            else:
                fields.append({"key": "Thread", "value": str(comment_id)})

            if content:
                fields.append({"key": "Reply", "value": str(content)})
        else:
            fields.append({"key": "Action", "value": "New comment"})
            if params.get("quoted_text"):
                fields.append({
                    "key": "Quoted text",
                    "value": str(params["quoted_text"]),
                })
            if content:
                fields.append({"key": "Comment", "value": str(content)})

        return fields

    async def execute(
        self,
        params: dict,
        user: dict,
        *,
        conversation_id: str | None = None,
        project_id: str | None = None,
    ) -> dict:
        require_google_scope(user, _DRIVE_SCOPE, _reauth_message())

        file_id = params["file_id"]
        quoted_id = quote(file_id, safe="")
        ctx = params.get("comment_context")
        if not isinstance(ctx, dict):
            ctx = {}
        file_name = str(ctx.get("file_name") or "")
        mime_type = str(ctx.get("mime_type") or "")
        file_url = (
            str(ctx.get("web_view_link") or "")
            or drive_item_url(file_id, mime_type)
        )

        comment_id = params.get("comment_id")
        if comment_id:
            quoted_cid = quote(comment_id, safe="")
            url = (
                f"{DRIVE_API_BASE}/files/{quoted_id}/comments/{quoted_cid}/replies"
                f"?fields={_REPLY_CREATE_FIELDS}"
            )
            body: dict = {}
            if params.get("content"):
                body["content"] = params["content"]
            if params.get("action"):
                body["action"] = params["action"]
        else:
            url = (
                f"{DRIVE_API_BASE}/files/{quoted_id}/comments"
                f"?fields={_COMMENT_CREATE_FIELDS}"
            )
            body = {"content": params["content"]}
            if params.get("quoted_text"):
                body["quotedFileContent"] = {
                    "mimeType": "text/plain",
                    "value": params["quoted_text"],
                }

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await make_authenticated_request(
                    client, user, "POST", url, json=body,
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_reauth_message()) from exc
            raise

        if _is_scope_error(response):
            raise RuntimeError(_reauth_message())

        if response.status_code >= 400:
            raise RuntimeError(
                f"Google Drive API error: {_extract_google_api_error(response)}"
            )

        payload = response.json()
        if comment_id:
            result: dict = {
                "success": True,
                "file_id": file_id,
                "file_name": file_name,
                "url": file_url,
                "comment_id": comment_id,
                "reply_id": str(payload.get("id") or ""),
                "content": str(payload.get("content") or params.get("content") or ""),
            }
            if params.get("action") or payload.get("action"):
                result["action"] = str(payload.get("action") or params.get("action") or "")
            return result

        return {
            "success": True,
            "file_id": file_id,
            "file_name": file_name,
            "url": file_url,
            "comment_id": str(payload.get("id") or ""),
            "content": str(payload.get("content") or params.get("content") or ""),
        }
