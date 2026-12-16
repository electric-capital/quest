"""Gmail Simple tool handlers wrapping the /api/gmail-simple/* endpoint
functions as direct dynamic tools, plus save_gmail_attachment.
"""

import base64
import json
import mimetypes
import os
import tempfile
from pathlib import Path
from urllib.parse import quote

import httpx


# ---------------------------------------------------------------------------
# Gmail Simple tool handlers
#
# Wrap the /api/gmail-simple/* endpoint handlers (api/gmail) so the same
# operations are direct dynamic tools. The HTTP routes stay registered in
# quest.py -- sandboxed scripts keep calling them over the local proxy.
# ---------------------------------------------------------------------------

async def _run_gmail_simple_endpoint(coro) -> str:
    """Await a gmail-simple endpoint coroutine and render a tool result.

    Converts the endpoint's native return shapes (PlainTextResponse for the
    markdown message documents, plain dicts for JSON endpoints) to strings,
    and HTTPException -- the endpoints' error channel -- to the structured
    ``{"error": ...}`` JSON the other dynamic tools return.
    """
    from fastapi import HTTPException
    from starlette.responses import Response

    try:
        result = await coro
    except HTTPException as e:
        detail = e.detail
        if isinstance(detail, dict):
            payload = dict(detail)
            payload.setdefault("error", f"gmail_http_{e.status_code}")
        else:
            payload = {"error": f"gmail_http_{e.status_code}", "message": str(detail)}
        return json.dumps(payload)
    except Exception as e:
        return json.dumps({"error": f"Gmail request failed: {e}"})

    if isinstance(result, Response):
        body = result.body
        if isinstance(body, bytes):
            return body.decode("utf-8", errors="replace")
        return str(body)
    if isinstance(result, (dict, list)):
        return json.dumps(result, default=str)
    return str(result)


def _tool_arg_bool(value) -> bool:
    """Coerce a model-supplied boolean-ish tool argument to bool."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


async def _handle_get_gmail_messages(
    user: dict,
    conversation_id: str | None,
    message_ids: list,
    include_html=False,
    include_urls=False,
) -> str:
    """Fetch one or more Gmail messages as a markdown document.

    A single id uses the single-message renderer (no batch chrome); multiple
    ids go through the batch endpoint, which enforces the 50-id cap and keeps
    per-id failures from aborting the batch.
    """
    from api.gmail import get_message_simple, get_messages_batch

    if not isinstance(message_ids, list):
        return json.dumps({"error": "message_ids must be a list of Gmail message IDs."})
    ids = [str(item).strip() for item in message_ids if str(item).strip()]
    if not ids:
        return json.dumps({"error": "message_ids must contain at least one Gmail message ID."})

    include_html = _tool_arg_bool(include_html)
    include_urls = _tool_arg_bool(include_urls)

    if len(ids) == 1:
        coro = get_message_simple(
            ids[0],
            user=user,
            include_html=include_html,
            include_urls=include_urls,
            conversation_id=conversation_id,
        )
    else:
        coro = get_messages_batch(
            ",".join(ids),
            user=user,
            include_html=include_html,
            include_urls=include_urls,
            conversation_id=conversation_id,
        )
    return await _run_gmail_simple_endpoint(coro)


async def _handle_list_gmail_labels(user: dict, label_id=None) -> str:
    """List all Gmail labels, or fetch a single label when label_id is set."""
    from api.gmail import get_label_simple, list_labels_simple

    label_id = str(label_id).strip() if label_id is not None else ""
    if label_id:
        coro = get_label_simple(label_id, user=user)
    else:
        coro = list_labels_simple(user=user)
    return await _run_gmail_simple_endpoint(coro)


async def _handle_get_gmail_message_urls(
    user: dict,
    conversation_id: str | None,
    message_id: str,
    identifiers=None,
) -> str:
    """Resolve (#N#) URL identifiers for a fetched message back to full URLs."""
    from api.gmail import get_urls_by_identifiers, get_urls_for_message

    if not message_id or not str(message_id).strip():
        return json.dumps({"error": "message_id is required."})
    message_id = str(message_id).strip()

    if identifiers:
        if not isinstance(identifiers, list):
            return json.dumps({"error": "identifiers must be a list of numeric identifiers."})
        joined = ",".join(str(item).strip() for item in identifiers)
        coro = get_urls_by_identifiers(
            message_id, joined, user=user, conversation_id=conversation_id,
        )
    else:
        coro = get_urls_for_message(
            message_id, user=user, conversation_id=conversation_id,
        )
    return await _run_gmail_simple_endpoint(coro)


async def _handle_create_gmail_draft(
    user: dict,
    conversation_id: str | None,
    args: dict,
) -> str:
    """Create a Gmail draft from tool arguments.

    Builds the CreateDraftRequest the endpoint expects, with conversation_id
    supplied from dispatch context (never from the model) so workspace
    attachments resolve against the right workspace.
    """
    from pydantic import ValidationError

    from api.gmail import create_draft
    from api.gmail.models import CreateDraftRequest

    known_fields = set(CreateDraftRequest.model_fields) - {"conversation_id"}
    payload = {k: v for k, v in args.items() if k in known_fields}
    unknown = set(args) - known_fields - {"intent_message", "conversation_id"}
    if unknown:
        return json.dumps({
            "error": (
                f"Unknown draft parameter(s): {', '.join(sorted(unknown))}. "
                f"Allowed: {', '.join(sorted(known_fields))}."
            ),
        })

    try:
        draft_request = CreateDraftRequest(
            **payload, conversation_id=conversation_id,
        )
    except ValidationError as e:
        return json.dumps({"error": f"Invalid draft parameters: {e}"})

    return await _run_gmail_simple_endpoint(create_draft(draft_request, user=user))


async def _handle_update_gmail_draft(
    user: dict,
    conversation_id: str | None,
    args: dict,
) -> str:
    """Replace an existing Gmail draft in place from tool arguments.

    Builds the CreateDraftRequest expected by ``update_draft``, with
    ``conversation_id`` supplied from dispatch context (never from the model).
    """
    from pydantic import ValidationError

    from api.gmail import update_draft
    from api.gmail.models import CreateDraftRequest

    draft_id = args.get("draft_id")
    if not isinstance(draft_id, str) or not draft_id.strip():
        return json.dumps({"error": "draft_id is required."})
    draft_id = draft_id.strip()

    known_fields = set(CreateDraftRequest.model_fields) - {"conversation_id"}
    payload = {k: v for k, v in args.items() if k in known_fields}
    unknown = set(args) - known_fields - {"draft_id", "intent_message", "conversation_id"}
    if unknown:
        return json.dumps({
            "error": (
                f"Unknown draft parameter(s): {', '.join(sorted(unknown))}. "
                f"Allowed: {', '.join(sorted(known_fields | {'draft_id'}))}."
            ),
        })

    try:
        draft_request = CreateDraftRequest(
            **payload, conversation_id=conversation_id,
        )
    except ValidationError as e:
        return json.dumps({"error": f"Invalid draft parameters: {e}"})

    return await _run_gmail_simple_endpoint(
        update_draft(draft_id, draft_request, user=user)
    )


async def _handle_delete_gmail_draft(user: dict, draft_id: str) -> str:
    """Delete an existing unsent Gmail draft."""
    from api.gmail import delete_draft

    if not isinstance(draft_id, str) or not draft_id.strip():
        return json.dumps({"error": "draft_id is required."})

    return await _run_gmail_simple_endpoint(
        delete_draft(draft_id.strip(), user=user)
    )


def _resolve_gmail_save_destination(
    workspace_root: Path,
    path_arg: str | None,
    default_filename: str,
) -> Path | str:
    """Resolve the workspace-relative destination for a saved Gmail attachment.

    Mirrors ``m365_save_mail_attachment``: default directory
    ``gmail-attachments/``; a trailing slash (or an existing directory) puts
    ``default_filename`` inside; absolute paths, ``..`` traversal, and
    symlink escapes outside the workspace are rejected.
    """
    if not path_arg:
        rel_path = Path("gmail-attachments") / default_filename
    else:
        raw = path_arg.strip()
        if not raw:
            rel_path = Path("gmail-attachments") / default_filename
        else:
            candidate = Path(raw)
            if candidate.is_absolute():
                return (
                    "Invalid path: absolute paths are not allowed. "
                    "Provide a workspace-relative path."
                )
            if any(part == ".." for part in candidate.parts):
                return "Invalid path: parent-directory traversal ('..') is not allowed."
            treat_as_dir = raw.endswith("/") or raw.endswith(os.sep)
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
    return file_path


async def _handle_save_gmail_attachment(
    user: dict,
    conversation_id: str | None,
    message_id: str,
    attachment_id: str,
    filename: str | None = None,
    path: str | None = None,
    project_id: str | None = None,
) -> str:
    """Download a Gmail message attachment into the conversation workspace.

    Mirrors ``m365_save_mail_attachment`` and ``download_drive_file``: fetches
    the attachment asynchronously via ``make_authenticated_request``, enforces
    the size cap and workspace traversal guards, writes atomically to disk,
    and publishes ``file_list_changed``.
    """
    from api.gmail.constants import GMAIL_API_BASE
    from api.gmail.helpers import extract_attachments
    from auth.google_credentials import (
        get_valid_service_credentials,
        make_authenticated_request,
    )
    from chat.action_request_types._io_attachments import _ATTACHMENT_MAX_SIZE_BYTES
    from chat.gemini_api.tool_handlers._common import (
        _publish_file_list_changed,
        _sanitize_workspace_filename,
        conversation_workspace_dir,
    )

    if not isinstance(message_id, str) or not message_id.strip():
        return json.dumps({"error": "message_id is required."})
    if not isinstance(attachment_id, str) or not attachment_id.strip():
        return json.dumps({"error": "attachment_id is required."})
    if not conversation_id:
        return json.dumps({
            "error": (
                "save_gmail_attachment requires a conversation workspace, "
                "which this call has no access to."
            ),
        })

    if path is not None:
        if not isinstance(path, str):
            return json.dumps({"error": "Invalid path: path must be a string."})
        raw_path = path.strip()
        if raw_path:
            candidate = Path(raw_path)
            if candidate.is_absolute():
                return json.dumps({
                    "error": (
                        "Invalid path: absolute paths are not allowed. "
                        "Provide a workspace-relative path."
                    ),
                })
            if any(part == ".." for part in candidate.parts):
                return json.dumps({
                    "error": "Invalid path: parent-directory traversal ('..') is not allowed.",
                })

    message_id = message_id.strip()
    attachment_id = attachment_id.strip()

    credentials = await get_valid_service_credentials(user)
    if not credentials:
        return json.dumps({
            "error": "google_services_auth_required",
            "message": (
                "Google Services authorization required. Please connect "
                "Google Services via Settings > Data Connections."
            ),
        })

    resolved_filename = (filename or "").strip() if isinstance(filename, str) else ""
    content_type = ""

    async with httpx.AsyncClient(timeout=60.0) as client:
        # Auto-discover original filename + MIME type from message metadata
        # when filename wasn't supplied by the caller.
        if not resolved_filename:
            msg_url = f"{GMAIL_API_BASE}/users/me/messages/{quote(message_id, safe='')}"
            try:
                msg_resp = await make_authenticated_request(
                    client, user, "GET", msg_url, params={"format": "full"},
                )
                if msg_resp.is_success:
                    payload = (msg_resp.json() or {}).get("payload") or {}
                    for att in extract_attachments(payload):
                        if att.get("attachmentId") == attachment_id:
                            resolved_filename = att.get("filename") or ""
                            content_type = att.get("mimeType") or ""
                            break
            except Exception:
                # Non-fatal: fall back to attachment.bin below.
                pass

        att_url = (
            f"{GMAIL_API_BASE}/users/me/messages/{quote(message_id, safe='')}"
            f"/attachments/{quote(attachment_id, safe='')}"
        )
        try:
            att_resp = await make_authenticated_request(client, user, "GET", att_url)
        except Exception as exc:
            return json.dumps({"error": f"Failed to fetch Gmail attachment: {exc}"})

    if att_resp.status_code == 404:
        return json.dumps({
            "error": "attachment_not_found",
            "message": (
                f"Gmail attachment '{attachment_id}' on message '{message_id}' "
                "was not found."
            ),
        })
    if att_resp.status_code == 403:
        return json.dumps({
            "error": "insufficient_scope",
            "message": (
                "Gmail read permission not granted. Please reconnect Google "
                "Services via Settings > Data Connections."
            ),
        })
    if not att_resp.is_success:
        return json.dumps({
            "error": f"Failed to fetch Gmail attachment (HTTP {att_resp.status_code}): {att_resp.text}",
        })

    att_json = att_resp.json() or {}
    reported_size = att_json.get("size")
    if isinstance(reported_size, int) and reported_size > _ATTACHMENT_MAX_SIZE_BYTES:
        return json.dumps({
            "error": (
                f"Attachment is {reported_size:,} bytes, above the "
                f"{_ATTACHMENT_MAX_SIZE_BYTES // (1024 * 1024)}MB limit."
            ),
        })

    raw_b64 = att_json.get("data")
    if not raw_b64:
        return json.dumps({"error": "Gmail returned no data for this attachment."})

    try:
        data = base64.urlsafe_b64decode(raw_b64)
    except Exception as exc:
        return json.dumps({"error": f"Failed to decode Gmail attachment data: {exc}"})

    if len(data) > _ATTACHMENT_MAX_SIZE_BYTES:
        return json.dumps({
            "error": (
                f"Attachment is {len(data):,} bytes, above the "
                f"{_ATTACHMENT_MAX_SIZE_BYTES // (1024 * 1024)}MB limit."
            ),
        })

    workspace_root = (await conversation_workspace_dir(conversation_id)).resolve()
    default_filename = (
        _sanitize_workspace_filename(resolved_filename) or "attachment.bin"
    )
    destination = _resolve_gmail_save_destination(
        workspace_root, path, default_filename,
    )
    if isinstance(destination, str):
        return json.dumps({"error": destination})

    if not content_type:
        guessed, _ = mimetypes.guess_type(destination.name)
        content_type = guessed or "application/octet-stream"

    tmp_path: str | None = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(data)
        os.replace(tmp_path, destination)
        tmp_path = None
    except Exception as exc:
        return json.dumps({"error": f"Failed to save attachment to workspace: {exc}"})
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    _publish_file_list_changed(
        user["id"], "conversation", conversation_id, project_id,
    )

    rel_written = destination.relative_to(workspace_root).as_posix()
    return json.dumps({
        "status": "success",
        "path": rel_written,
        "filename": destination.name,
        "size_bytes": len(data),
        "content_type": content_type,
        "message": (
            f"Attachment saved to the workspace as '{rel_written}' "
            f"({len(data):,} bytes). Use get_workspace_file to read it, "
            "or run_python / run_script to process it."
        ),
    })


async def _handle_send_gmail_to_self(
    user: dict,
    subject,
    body_md,
    conversation_id: str | None = None,
    attachments=None,
) -> str:
    """Send a [Quest]-prefixed email from the user to themselves.

    ``conversation_id`` comes from dispatch context (never from the model)
    so workspace attachments resolve against the right workspace.
    """
    from pydantic import ValidationError

    from api.gmail import send_email_to_self
    from api.gmail.models import SendEmailToSelfRequest

    try:
        email_request = SendEmailToSelfRequest(
            subject=subject,
            body_md=body_md,
            attachments=attachments,
            conversation_id=conversation_id,
        )
    except ValidationError as e:
        return json.dumps({"error": f"Invalid parameters: {e}"})

    return await _run_gmail_simple_endpoint(
        send_email_to_self(email_request, user=user)
    )


# The Slack tool handlers (_run_slack_endpoint, the read handlers,
# send_slack_dm_to_self, find_slack_channel) and their argument coercers
# moved to the in-tree Slack plugin (plugins/slack/tools.py).

