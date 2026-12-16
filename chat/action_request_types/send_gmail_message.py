"""SendGmailMessageHandler -- approve-to-send action request for Gmail.

The model issues a
``create_action_request(request_type="send_gmail_message", params={...},
reasoning="...")`` call which appends an inline approval card to the chat.
The user reviews recipients, subject, reply threading, attachments, and the
rendered email body on the card, then clicks **Send** (or Revise / Stop).
Nothing is sent until the user explicitly approves.

Supports two mutually exclusive modes:

1. **Compose / reply mode**: ``to`` and ``subject`` plus ``body_md``
   (recommended; markdown rendered to sanitized HTML via
   ``api.gmail.helpers.convert_markdown_to_html`` -- no remote images,
   ``cid:`` inline images supported) and/or ``body`` (plain text), with
   optional ``cc``, ``bcc``, reply threading (``in_reply_to_message_id``,
   ``references``, ``thread_id``), and ``attachments`` (``workspace``,
   ``drive``, ``gmail``).
2. **Send-from-draft mode**: ``draft_id`` alone. Proposal-time validation
   reads the draft from Gmail so the card shows its recipients, subject,
   attachments, and body; on approval Gmail's ``drafts.send`` sends it.

Unapproved direct sends remain restricted to ``send_gmail_to_self`` (see
``docs/api/gmail-api.md``).
"""

from __future__ import annotations

import base64
import logging
import os
import re
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from api.gmail.constants import (
    DRIVE_API_BASE,
    GMAIL_API_BASE,
    _MAX_TOTAL_ATTACHMENT_SIZE,
)
from api.gmail.draft_endpoints import (
    _DRAFT_ID_RE,
    _resolve_request_attachments,
    _resolve_workspace_attachment,
    build_composed_email_message,
)
from api.gmail.helpers import (
    clean_email_markdown,
    convert_html_to_markdown,
    decode_message_body,
    extract_attachments,
    extract_headers,
)
from api.gmail.models import DraftAttachment
from auth.google_credentials import make_authenticated_request
from chat.action_request_types._google import (
    GOOGLE_NOT_CONNECTED_MESSAGE,
    _extract_google_api_error,
    require_google_scope,
)
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types.base import ActionRequestHandler
from chat.action_request_types.forward_gmail_message import (
    _MESSAGE_ID_RE,
    _RECIPIENT_FIELDS,
    _SEND_SCOPES,
    _format_size,
    _gmail_reauth_message,
    _normalize_recipients,
)
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

_COMPOSE_PARAMS = frozenset({
    "to",
    "cc",
    "bcc",
    "subject",
    "body_md",
    "body",
    "in_reply_to_message_id",
    "references",
    "thread_id",
    "attachments",
})
# Model-suppliable keys. Server-injected preview keys (``draft_*``,
# ``attachment_previews``, ``reply_thread_subject``) are populated by
# ``validate_against_upstream`` / ``precard_check`` and rejected if supplied
# by the model.
_ALLOWED_PARAMS = _COMPOSE_PARAMS | frozenset({"draft_id"})

_ALLOWED_ATTACHMENT_KEYS = frozenset({
    "type",
    "drive_file_id",
    "workspace_path",
    "message_id",
    "attachment_id",
    "filename",
})

_MAX_SUBJECT_LEN = 500
_MAX_BODY_LEN = 200_000
_MAX_HEADER_LEN = 2000
_MAX_ATTACHMENTS = 20
_HTTP_TIMEOUT = 120.0

_HEADER_FORBIDDEN_RE = re.compile(r"[\r\n\x00]")


def _validate_header_string(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string if provided")
    cleaned = value.strip()
    if _HEADER_FORBIDDEN_RE.search(cleaned):
        raise ValueError(f"{field} must not contain newline or NUL characters")
    if len(cleaned) > _MAX_HEADER_LEN:
        raise ValueError(f"{field} must be at most {_MAX_HEADER_LEN} characters")
    return cleaned


def _validate_attachments(raw_attachments) -> list[dict]:
    if not isinstance(raw_attachments, list):
        raise ValueError("attachments must be a list of attachment objects")
    if len(raw_attachments) > _MAX_ATTACHMENTS:
        raise ValueError(f"attachments may contain at most {_MAX_ATTACHMENTS} items")

    validated: list[dict] = []
    for idx, item in enumerate(raw_attachments):
        path_label = f"attachments[{idx}]"
        if not isinstance(item, dict):
            raise ValueError(f"{path_label} must be an object")
        reject_unknown_params(
            path_label, item, _ALLOWED_ATTACHMENT_KEYS, path=path_label,
        )
        att_type = item.get("type")
        if att_type not in ("drive", "workspace", "gmail"):
            raise ValueError(
                f"{path_label}.type must be 'drive', 'workspace', or 'gmail'"
            )

        entry: dict = {"type": att_type}
        if att_type == "drive":
            drive_file_id = item.get("drive_file_id")
            if not isinstance(drive_file_id, str) or not drive_file_id.strip():
                raise ValueError(
                    f"{path_label}.drive_file_id is required when type='drive'"
                )
            entry["drive_file_id"] = drive_file_id.strip()
        elif att_type == "workspace":
            workspace_path = item.get("workspace_path")
            if not isinstance(workspace_path, str) or not workspace_path.strip():
                raise ValueError(
                    f"{path_label}.workspace_path is required when type='workspace'"
                )
            cleaned_path = workspace_path.strip()
            if os.path.isabs(cleaned_path):
                raise ValueError(
                    f"{path_label}.workspace_path must be workspace-relative; "
                    "absolute paths are not allowed"
                )
            if any(part == ".." for part in cleaned_path.replace("\\", "/").split("/")):
                raise ValueError(
                    f"{path_label}.workspace_path must not contain '..' traversal"
                )
            entry["workspace_path"] = cleaned_path
        elif att_type == "gmail":
            msg_id = item.get("message_id")
            att_id = item.get("attachment_id")
            if not isinstance(msg_id, str) or not msg_id.strip():
                raise ValueError(
                    f"{path_label}.message_id is required when type='gmail'"
                )
            if not isinstance(att_id, str) or not att_id.strip():
                raise ValueError(
                    f"{path_label}.attachment_id is required when type='gmail'"
                )
            entry["message_id"] = msg_id.strip()
            entry["attachment_id"] = att_id.strip()

        filename = item.get("filename")
        if filename is not None:
            if not isinstance(filename, str) or not filename.strip():
                raise ValueError(
                    f"{path_label}.filename must be a non-empty string if provided"
                )
            entry["filename"] = filename.strip()

        validated.append(entry)
    return validated


def _format_attachment_preview_items(params: dict) -> list[str]:
    """Build human-readable attachment labels for the approval card."""
    if params.get("draft_id"):
        draft_atts = params.get("draft_attachments") or []
        labels = []
        for att in draft_atts:
            name = str(att.get("filename") or "attachment")
            size = _format_size(att.get("size"))
            labels.append(f"{name} ({size})" if size else name)
        return labels

    attachments = params.get("attachments") or []
    previews = params.get("attachment_previews") or {}
    labels = []
    for idx, att in enumerate(attachments):
        meta = previews.get(str(idx)) or previews.get(idx) or {}
        name = meta.get("filename") or att.get("filename")
        if not name:
            if att.get("type") == "workspace":
                name = os.path.basename(att.get("workspace_path") or "file")
            elif att.get("type") == "drive":
                name = f"Drive file {att.get('drive_file_id', '')}"
            else:
                name = "Gmail attachment"
        size = _format_size(meta.get("size"))
        labels.append(f"{name} ({size})" if size else str(name))
    return labels


class SendGmailMessageHandler(ActionRequestHandler):
    """Send a composed email, reply, or existing Gmail draft after approval.

    Params (compose / reply mode):
        to (str | list[str]): Recipient email address(es). Required.
        subject (str): Email subject line. Required.
        body_md (str, optional): Markdown email body rendered to sanitized HTML
            (recommended; at least one of ``body_md`` or ``body`` required).
        body (str, optional): Plain-text email body (or custom plain-text
            alternative when paired with ``body_md``).
        cc, bcc (str | list[str], optional): Extra recipients.
        in_reply_to_message_id (str, optional): ``Message-ID`` header of the
            message being replied to.
        references (str, optional): ``References`` header value for threading.
        thread_id (str, optional): Gmail thread ID to attach the reply to.
        attachments (list[dict], optional): Attachment specs matching
            ``create_gmail_draft`` (``type`` = ``drive`` / ``workspace`` /
            ``gmail``).

    Params (send-from-draft mode, mutually exclusive with compose fields):
        draft_id (str): Existing Gmail draft ID to send.
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.SEND_GMAIL_MESSAGE

    @property
    def display_name(self) -> str:
        return "Send Gmail Message"

    @property
    def approve_label(self) -> str:
        return "Send"

    @property
    def resolved_label(self) -> str:
        return "Sent"

    def summary_snippet(self, params: dict) -> str:
        if params.get("draft_id"):
            subject = str(params.get("draft_subject") or "").strip()
            target = str(params.get("draft_to") or "").strip()
            if subject and target:
                return f"{subject} → {target}"
            return subject or target or f"Draft {params['draft_id']}"

        to = params.get("to") or []
        if isinstance(to, str):
            to = [to]
        target = ", ".join(str(a) for a in to)
        subject = str(params.get("subject") or "").strip()
        if subject and target:
            return f"{subject} → {target}"
        return subject or target

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        fields: list[dict] = []

        if params.get("draft_id"):
            fields.append({"key": "Draft", "value": str(params["draft_id"])})
            if params.get("draft_to"):
                fields.append({"key": "To", "value": str(params["draft_to"])})
            if params.get("draft_cc"):
                fields.append({"key": "Cc", "value": str(params["draft_cc"])})
            if params.get("draft_bcc"):
                fields.append({"key": "Bcc", "value": str(params["draft_bcc"])})
            fields.append({
                "key": "Subject",
                "value": str(params.get("draft_subject") or "(no subject)"),
            })
            if params.get("draft_thread_id"):
                fields.append({
                    "key": "Thread",
                    "value": f"Reply in thread {params['draft_thread_id']}",
                })
            att_labels = _format_attachment_preview_items(params)
            if att_labels:
                fields.append({"key": "Attachments", "value": ", ".join(att_labels)})
            draft_body = params.get("draft_body")
            if draft_body:
                if params.get("draft_body_is_markdown"):
                    fields.append({
                        "key": "Body",
                        "value": str(draft_body),
                        "type": "markdown",
                    })
                else:
                    fields.append({"key": "Body", "value": str(draft_body)})
            return fields

        fields.append({"key": "To", "value": ", ".join(params.get("to") or [])})
        if params.get("cc"):
            fields.append({"key": "Cc", "value": ", ".join(params["cc"])})
        if params.get("bcc"):
            fields.append({"key": "Bcc", "value": ", ".join(params["bcc"])})
        fields.append({"key": "Subject", "value": str(params.get("subject") or "")})

        if params.get("thread_id") or params.get("in_reply_to_message_id"):
            thread_bits = []
            if params.get("reply_thread_subject"):
                thread_bits.append(str(params["reply_thread_subject"]))
            if params.get("thread_id"):
                thread_bits.append(f"thread {params['thread_id']}")
            elif params.get("in_reply_to_message_id"):
                thread_bits.append(f"in reply to {params['in_reply_to_message_id']}")
            fields.append({"key": "Reply to", "value": " — ".join(thread_bits)})

        att_labels = _format_attachment_preview_items(params)
        if att_labels:
            fields.append({"key": "Attachments", "value": ", ".join(att_labels)})

        if params.get("body_md") is not None:
            fields.append({
                "key": "Body",
                "value": str(params["body_md"]),
                "type": "markdown",
            })
        elif params.get("body") is not None:
            fields.append({"key": "Body", "value": str(params["body"])})

        return fields

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        draft_id = params.get("draft_id")
        if draft_id is not None:
            other_keys = sorted(k for k in params if k != "draft_id" and params[k] is not None)
            if other_keys:
                raise ValueError(
                    "draft_id cannot be combined with compose fields "
                    f"({', '.join(other_keys)}). Either send an existing draft "
                    "by draft_id or compose a message."
                )
            if not isinstance(draft_id, str) or not draft_id.strip():
                raise ValueError("draft_id must be a non-empty string")
            draft_id = draft_id.strip()
            if not _DRAFT_ID_RE.match(draft_id):
                raise ValueError(
                    f"draft_id must be a valid Gmail draft id (got {draft_id!r})"
                )
            return {"draft_id": draft_id}

        validated: dict = {}

        if params.get("to") is None:
            raise ValueError("Missing required parameter: to (or provide draft_id)")
        for field in _RECIPIENT_FIELDS:
            if params.get(field) is None:
                continue
            addresses = _normalize_recipients(params[field], field)
            if field == "to" and not addresses:
                raise ValueError("to must contain at least one email address")
            if addresses:
                validated[field] = addresses

        subject = params.get("subject")
        if subject is None:
            raise ValueError("Missing required parameter: subject")
        if not isinstance(subject, str):
            raise ValueError("subject must be a string")
        subject = " ".join(subject.split())
        if not subject:
            raise ValueError("subject must be a non-empty string")
        if len(subject) > _MAX_SUBJECT_LEN:
            raise ValueError(f"subject must be at most {_MAX_SUBJECT_LEN} characters")
        validated["subject"] = subject

        body_md = params.get("body_md")
        body = params.get("body")
        if body_md is None and body is None:
            raise ValueError(
                "Either body_md (markdown, recommended) or body (plain text) is required"
            )
        if body_md is not None:
            if not isinstance(body_md, str) or not body_md.strip():
                raise ValueError("body_md must be a non-empty string if provided")
            if len(body_md) > _MAX_BODY_LEN:
                raise ValueError(f"body_md must be at most {_MAX_BODY_LEN} characters")
            validated["body_md"] = body_md
        if body is not None:
            if not isinstance(body, str) or not body.strip():
                raise ValueError("body must be a non-empty string if provided")
            if len(body) > _MAX_BODY_LEN:
                raise ValueError(f"body must be at most {_MAX_BODY_LEN} characters")
            validated["body"] = body

        if params.get("in_reply_to_message_id") is not None:
            validated["in_reply_to_message_id"] = _validate_header_string(
                params["in_reply_to_message_id"], "in_reply_to_message_id",
            )
        if params.get("references") is not None:
            validated["references"] = _validate_header_string(
                params["references"], "references",
            )
        if params.get("thread_id") is not None:
            thread_id = params["thread_id"]
            if not isinstance(thread_id, str) or not thread_id.strip():
                raise ValueError("thread_id must be a non-empty string if provided")
            thread_id = thread_id.strip()
            if not _MESSAGE_ID_RE.match(thread_id):
                raise ValueError(
                    f"thread_id must be a Gmail thread id (got {thread_id!r})"
                )
            validated["thread_id"] = thread_id

        if params.get("attachments") is not None:
            validated_atts = _validate_attachments(params["attachments"])
            if validated_atts:
                validated["attachments"] = validated_atts

        return validated

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """Verify Google connection, draft existence, Drive attachments, or thread.

        Missing Google Services connection, 404 draft/thread/Drive file, or
        unattachable native Google Drive files reject same-turn with ValueError
        before any card is written. Transient upstream errors are logged and
        allowed through so the card can still render.
        """
        google_services_oauth = user.get("google_services_oauth") or {}
        if not google_services_oauth.get("access_token"):
            raise ValueError(GOOGLE_NOT_CONNECTED_MESSAGE)

        if params.get("draft_id"):
            return await self._validate_draft_upstream(params, user)

        previews: dict[str, dict] = {}
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            if params.get("thread_id"):
                thread_id = params["thread_id"]
                url = f"{GMAIL_API_BASE}/users/me/threads/{quote(thread_id, safe='')}"
                try:
                    resp = await make_authenticated_request(
                        client, user, "GET", url,
                        params={"format": "metadata", "metadataHeaders": "Subject"},
                    )
                except ValueError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "send_gmail_message: could not inspect thread %s: %s",
                        thread_id, exc,
                    )
                else:
                    if resp.status_code == 404:
                        raise ValueError(
                            f"Gmail thread {thread_id!r} was not found. Use the "
                            "`Thread ID:` line from get_gmail_messages."
                        )
                    if resp.is_success:
                        messages = (resp.json() or {}).get("messages") or []
                        if messages:
                            hdrs = extract_headers(
                                (messages[0].get("payload") or {}).get("headers") or [],
                                ["subject"],
                            )
                            if hdrs.get("subject"):
                                params["reply_thread_subject"] = hdrs["subject"]

            for idx, att in enumerate(params.get("attachments") or []):
                if att.get("type") != "drive":
                    continue
                file_id = att["drive_file_id"]
                meta_url = f"{DRIVE_API_BASE}/files/{quote(file_id, safe='')}"
                try:
                    meta_resp = await make_authenticated_request(
                        client, user, "GET", meta_url,
                        params={"fields": "name,mimeType,size", "supportsAllDrives": "true"},
                    )
                except ValueError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "send_gmail_message: could not inspect Drive file %s: %s",
                        file_id, exc,
                    )
                    continue

                if meta_resp.status_code == 404:
                    raise ValueError(
                        f"Google Drive file {file_id!r} was not found or is not accessible."
                    )
                if not meta_resp.is_success:
                    logger.warning(
                        "send_gmail_message: Drive returned %s for %s: %s",
                        meta_resp.status_code, file_id,
                        _extract_google_api_error(meta_resp),
                    )
                    continue

                meta = meta_resp.json() or {}
                drive_name = meta.get("name") or "attachment"
                drive_mime = meta.get("mimeType") or "application/octet-stream"
                if drive_mime.startswith("application/vnd.google-apps."):
                    raise ValueError(
                        f"Cannot attach native Google file '{drive_name}' "
                        f"(type: {drive_mime}). Include a link in the email body "
                        f"instead: https://drive.google.com/file/d/{file_id}/view"
                    )
                previews[str(idx)] = {
                    "filename": att.get("filename") or drive_name,
                    "size": meta.get("size"),
                    "source": "drive",
                }

        if previews:
            params["attachment_previews"] = previews
        return params

    async def _validate_draft_upstream(self, params: dict, user: dict) -> dict:
        draft_id = params["draft_id"]
        url = f"{GMAIL_API_BASE}/users/me/drafts/{quote(draft_id, safe='')}"
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
                response = await make_authenticated_request(
                    client, user, "GET", url, params={"format": "full"},
                )
        except ValueError:
            raise
        except Exception as exc:
            logger.warning(
                "send_gmail_message: could not read draft %s for the card: %s",
                draft_id, exc,
            )
            return params

        if response.status_code == 404:
            raise ValueError(
                f"Gmail draft {draft_id!r} was not found. List drafts with "
                "authed_get on https://gmail.googleapis.com/gmail/v1/users/me/drafts."
            )
        if not response.is_success:
            logger.warning(
                "send_gmail_message: Gmail returned %s reading draft %s: %s",
                response.status_code, draft_id,
                _extract_google_api_error(response),
            )
            return params

        draft = response.json() or {}
        message = draft.get("message") or {}
        payload = message.get("payload") or {}
        headers = extract_headers(
            payload.get("headers") or [], ["to", "cc", "bcc", "subject"],
        )

        draft_to = (headers.get("to") or "").strip()
        if not draft_to:
            raise ValueError(
                f"Gmail draft {draft_id!r} has no recipients (To header is empty). "
                "Update the draft with update_gmail_draft before sending."
            )

        params["draft_to"] = draft_to
        if headers.get("cc"):
            params["draft_cc"] = headers["cc"].strip()
        if headers.get("bcc"):
            params["draft_bcc"] = headers["bcc"].strip()
        params["draft_subject"] = (headers.get("subject") or "").strip()
        if message.get("threadId"):
            params["draft_thread_id"] = message["threadId"]

        html_body, plain_body = decode_message_body(payload)
        if html_body:
            md_body = clean_email_markdown(convert_html_to_markdown(html_body))
            params["draft_body"] = md_body
            params["draft_body_is_markdown"] = True
        elif plain_body:
            params["draft_body"] = plain_body
            params["draft_body_is_markdown"] = False

        params["draft_attachments"] = [
            {
                "filename": att["filename"],
                "mime_type": att["mimeType"],
                "size": att["size"],
            }
            for att in extract_attachments(payload)
        ]
        return params

    async def precard_check(
        self,
        params: dict,
        user: dict,
        *,
        conversation_id: str | None = None,
        project_id: str | None = None,
        autoproject_id: str | None = None,
        is_slack_origin: bool = False,
    ) -> None:
        """Validate workspace attachments before creating an approval card."""
        attachments = params.get("attachments") or []
        if not attachments or params.get("draft_id"):
            return

        previews = dict(params.get("attachment_previews") or {})
        has_workspace = any(att.get("type") == "workspace" for att in attachments)
        if has_workspace and not conversation_id:
            raise ValueError(
                "Workspace attachments require a conversation workspace."
            )

        for idx, att in enumerate(attachments):
            if att.get("type") != "workspace":
                continue
            try:
                resolved = await _resolve_workspace_attachment(
                    conversation_id,
                    att["workspace_path"],
                    att.get("filename"),
                    project_id=project_id,
                )
            except HTTPException as exc:
                raise ValueError(str(exc.detail)) from exc
            previews[str(idx)] = {
                "filename": resolved["filename"],
                "size": len(resolved["data"]),
                "source": "workspace",
            }

        known_total = 0
        for meta in previews.values():
            raw_size = meta.get("size")
            if raw_size is not None:
                try:
                    known_total += int(raw_size)
                except (TypeError, ValueError):
                    pass
        if known_total > _MAX_TOTAL_ATTACHMENT_SIZE:
            total_mb = known_total / (1024 * 1024)
            raise ValueError(
                f"Total attachment size ({total_mb:.1f}MB) exceeds the 25MB limit."
            )

        if previews:
            params["attachment_previews"] = previews

    async def execute(
        self,
        params: dict,
        user: dict,
        *,
        conversation_id: str | None = None,
        project_id: str | None = None,
    ) -> dict:
        require_google_scope(user, _SEND_SCOPES, _gmail_reauth_message())

        sender = user.get("email")
        if not sender:
            raise RuntimeError("The signed-in user has no email address to send from.")

        if params.get("draft_id"):
            return await self._execute_send_draft(params, user)

        attachment_models = [
            DraftAttachment(**att) for att in (params.get("attachments") or [])
        ]
        try:
            resolved_attachments = await _resolve_request_attachments(
                user, attachment_models, conversation_id,
            )
        except HTTPException as exc:
            detail = exc.detail
            if isinstance(detail, dict):
                detail = detail.get("message") or str(detail)
            raise RuntimeError(str(detail)) from exc

        mime_message, attachment_summaries = build_composed_email_message(
            to=", ".join(params["to"]),
            subject=params["subject"],
            body=params.get("body"),
            body_md=params.get("body_md"),
            cc=", ".join(params["cc"]) if params.get("cc") else None,
            bcc=", ".join(params["bcc"]) if params.get("bcc") else None,
            from_email=sender,
            in_reply_to_message_id=params.get("in_reply_to_message_id"),
            references=params.get("references"),
            resolved_attachments=resolved_attachments,
        )

        encoded_message = base64.urlsafe_b64encode(
            mime_message.as_bytes()
        ).decode("utf-8")
        send_body: dict = {"raw": encoded_message}
        if params.get("thread_id"):
            send_body["threadId"] = params["thread_id"]

        send_url = f"{GMAIL_API_BASE}/users/me/messages/send"
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            send_response = await make_authenticated_request(
                client, user, "POST", send_url, json=send_body,
            )

        if send_response.status_code == 403:
            raise RuntimeError(_gmail_reauth_message())
        if not send_response.is_success:
            raise RuntimeError(
                f"Gmail refused to send the email: "
                f"{_extract_google_api_error(send_response)}"
            )

        sent = send_response.json() or {}
        return {
            "success": True,
            "message_id": sent.get("id", ""),
            "thread_id": sent.get("threadId", ""),
            "to": list(params["to"]),
            "cc": list(params.get("cc") or []),
            "bcc": list(params.get("bcc") or []),
            "subject": params["subject"],
            "attachments": attachment_summaries,
        }

    async def _execute_send_draft(self, params: dict, user: dict) -> dict:
        draft_id = params["draft_id"]
        send_url = f"{GMAIL_API_BASE}/users/me/drafts/send"
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            send_response = await make_authenticated_request(
                client, user, "POST", send_url, json={"id": draft_id},
            )

        if send_response.status_code == 404:
            raise RuntimeError(
                f"Gmail draft {draft_id!r} no longer exists (it may have been "
                "sent or deleted since the request was proposed)."
            )
        if send_response.status_code == 403:
            raise RuntimeError(_gmail_reauth_message())
        if not send_response.is_success:
            raise RuntimeError(
                f"Gmail refused to send draft {draft_id!r}: "
                f"{_extract_google_api_error(send_response)}"
            )

        sent = send_response.json() or {}
        return {
            "success": True,
            "message_id": sent.get("id", ""),
            "thread_id": sent.get("threadId", ""),
            "sent_draft_id": draft_id,
            "to": params.get("draft_to", ""),
            "subject": params.get("draft_subject", ""),
        }
