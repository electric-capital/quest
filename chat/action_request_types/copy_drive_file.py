"""CopyDriveFileHandler -- approve-to-copy action request for Google Drive.

The model issues a
``create_action_request(request_type="copy_drive_file",
params={"file_id": "...", ...}, reasoning="...")``
call which appends an inline approval card to the chat. On Approve, the
handler duplicates the source file (e.g. a template Google Doc, Sheet,
Slides deck, or regular file) via ``POST /drive/v3/files/{fileId}/copy``
with ``supportsAllDrives=true``, optionally placing it in an existing
``folder_id`` or a newly created ``new_folder_name``.

Proposal-time upstream validation (``validate_against_upstream``) checks
that the source exists, is not a folder (Drive does not support
``files.copy`` on folders), is not trashed, and is copyable, and validates
any destination folder while capturing human-readable names for the
approval card.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

import httpx

# Imported as a module-local name (rather than via _drive) so tests can
# monkeypatch
# ``chat.action_request_types.copy_drive_file.make_authenticated_request``.
from auth.google_credentials import make_authenticated_request
from chat.action_request_types import _drive
from chat.action_request_types._drive import (
    DRIVE_API_BASE,
    DRIVE_SCOPE as _DRIVE_SCOPE,
    _DRIVE_ID_RE,
    _FOLDER_MIME_TYPE,
    _MIME_TYPE_LABELS,
    _drive_full_scope_reauth_message,
    _is_scope_error,
    _resolve_folder_name,
    drive_item_url,
)
from chat.action_request_types._google import _extract_google_api_error, require_google_scope
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types.base import ActionRequestHandler
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

# Server-injected `copy_context` snapshot (from validate_against_upstream)
# is intentionally excluded from _ALLOWED_PARAMS so the model cannot spoof it.
_ALLOWED_PARAMS = frozenset({
    "file_id",
    "name",
    "folder_id",
    "new_folder_name",
    "new_folder_parent_id",
})


def _reauth_message() -> str:
    return _drive_full_scope_reauth_message("Copying Google Drive files")


class CopyDriveFileHandler(ActionRequestHandler):
    """Copy a Google Drive file (or template Doc/Sheet/Slides) after approval.

    Params:
        file_id (str, required): Bare Drive file ID to duplicate (not a folder).
        name (str, optional): New name for the copy. Defaults to Drive's
            standard "Copy of <source>" naming when omitted.
        folder_id (str, optional): Destination Drive folder ID (shared drives
            supported). Mutually exclusive with ``new_folder_name``.
        new_folder_name (str, optional): Create a new Drive folder on approval
            and place the copy inside it. Mutually exclusive with ``folder_id``.
        new_folder_parent_id (str, optional): Parent folder ID for the new
            folder. Only valid alongside ``new_folder_name``.
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.COPY_DRIVE_FILE

    @property
    def display_name(self) -> str:
        return "Copy Drive File"

    @property
    def approve_label(self) -> str:
        return "Copy"

    @property
    def resolved_label(self) -> str:
        return "Copied"

    def summary_snippet(self, params: dict) -> str:
        ctx = params.get("copy_context")
        source_name = ""
        if isinstance(ctx, dict):
            source_name = str(ctx.get("source_name") or "").strip()
        new_name = str(params.get("name") or "").strip()
        if source_name and new_name:
            if new_name == source_name:
                return new_name
            return f"{source_name} → {new_name}"
        if new_name:
            return new_name
        if source_name:
            return f"Copy of {source_name}"
        return str(params.get("file_id") or "")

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

        name = params.get("name")
        if name is not None:
            if not isinstance(name, str):
                raise ValueError("name must be a string if provided")
            name = name.strip()
            if not name:
                raise ValueError("name must be a non-empty string if provided")
            validated["name"] = name

        folder_id = params.get("folder_id")
        if folder_id is not None:
            if not isinstance(folder_id, str):
                raise ValueError("folder_id must be a string if provided")
            folder_id = folder_id.strip()
            if not folder_id:
                raise ValueError("folder_id must be a non-empty string if provided")
            if not _DRIVE_ID_RE.match(folder_id):
                raise ValueError(
                    "folder_id must be a bare Google Drive folder ID (not a full URL)."
                )
            validated["folder_id"] = folder_id

        new_folder_name = params.get("new_folder_name")
        if new_folder_name is not None:
            if not isinstance(new_folder_name, str):
                raise ValueError("new_folder_name must be a string if provided")
            new_folder_name = new_folder_name.strip()
            if not new_folder_name:
                raise ValueError(
                    "new_folder_name must be a non-empty string if provided"
                )
            if "folder_id" in validated:
                raise ValueError(
                    "folder_id and new_folder_name are mutually exclusive: "
                    "pass folder_id to copy into an existing folder, or "
                    "new_folder_name to create the destination folder on approval."
                )
            validated["new_folder_name"] = new_folder_name

        new_folder_parent_id = params.get("new_folder_parent_id")
        if new_folder_parent_id is not None:
            if not isinstance(new_folder_parent_id, str):
                raise ValueError("new_folder_parent_id must be a string if provided")
            new_folder_parent_id = new_folder_parent_id.strip()
            if not new_folder_parent_id:
                raise ValueError(
                    "new_folder_parent_id must be a non-empty string if provided"
                )
            if not _DRIVE_ID_RE.match(new_folder_parent_id):
                raise ValueError(
                    "new_folder_parent_id must be a bare Google Drive folder ID "
                    "(not a full URL)."
                )
            if "new_folder_name" not in validated:
                raise ValueError(
                    "new_folder_parent_id is only valid together with new_folder_name."
                )
            validated["new_folder_parent_id"] = new_folder_parent_id

        return validated

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """Verify source file exists and is copyable, check destination folder,
        and capture human-readable names for the approval card."""
        google_services_oauth = (user or {}).get("google_services_oauth") or {}
        if not google_services_oauth.get("access_token"):
            return params

        file_id = params["file_id"]
        quoted_id = quote(file_id, safe="")
        source_url = (
            f"{DRIVE_API_BASE}/files/{quoted_id}"
            "?fields=id,name,mimeType,webViewLink,trashed,capabilities(canCopy)"
            "&supportsAllDrives=true"
        )

        snapshot: dict = {}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                src_resp = await make_authenticated_request(
                    client, user, "GET", source_url,
                )
                if src_resp.status_code == 404:
                    raise ValueError(f"Drive file not found: {file_id}")
                if src_resp.status_code >= 400:
                    logger.warning(
                        "[copy_drive_file] Source pre-check HTTP %s for %s; deferring",
                        src_resp.status_code,
                        file_id,
                    )
                    return params
                src_meta = src_resp.json()

                src_name = str(src_meta.get("name") or "").strip() or file_id
                src_mime = str(src_meta.get("mimeType") or "")
                if src_mime == _FOLDER_MIME_TYPE:
                    raise ValueError(
                        f"Cannot copy '{src_name}': Google Drive does not support "
                        "copying folders. Create a folder and copy individual files instead."
                    )
                if src_meta.get("trashed") is True:
                    raise ValueError(
                        f"Cannot copy '{src_name}' because it is in the trash."
                    )
                capabilities = src_meta.get("capabilities") or {}
                if capabilities.get("canCopy") is False:
                    raise ValueError(
                        f"You do not have permission to copy '{src_name}'."
                    )

                snapshot["source_name"] = str(src_meta.get("name") or "")
                snapshot["source_mime_type"] = src_mime

                folder_id = params.get("folder_id")
                if folder_id and folder_id != "root":
                    dest_url = (
                        f"{DRIVE_API_BASE}/files/{quote(folder_id, safe='')}"
                        "?fields=id,name,mimeType,trashed&supportsAllDrives=true"
                    )
                    dest_resp = await make_authenticated_request(
                        client, user, "GET", dest_url,
                    )
                    if dest_resp.status_code == 404:
                        raise ValueError(f"Destination folder not found: {folder_id}")
                    if dest_resp.status_code < 400:
                        dest_meta = dest_resp.json()
                        dest_name = str(dest_meta.get("name") or "").strip() or folder_id
                        if dest_meta.get("mimeType") != _FOLDER_MIME_TYPE:
                            raise ValueError(
                                f"Destination '{dest_name}' ({folder_id}) is not a folder."
                            )
                        if dest_meta.get("trashed") is True:
                            raise ValueError(
                                f"Destination folder '{dest_name}' is in the trash."
                            )
                        snapshot["folder_name"] = dest_name
                elif folder_id == "root":
                    snapshot["folder_name"] = "My Drive (root)"

                parent_id = params.get("new_folder_parent_id")
                if parent_id and parent_id != "root":
                    parent_url = (
                        f"{DRIVE_API_BASE}/files/{quote(parent_id, safe='')}"
                        "?fields=id,name,mimeType,trashed&supportsAllDrives=true"
                    )
                    parent_resp = await make_authenticated_request(
                        client, user, "GET", parent_url,
                    )
                    if parent_resp.status_code == 404:
                        raise ValueError(f"Parent folder not found: {parent_id}")
                    if parent_resp.status_code < 400:
                        parent_meta = parent_resp.json()
                        parent_name = str(parent_meta.get("name") or "").strip() or parent_id
                        if parent_meta.get("mimeType") != _FOLDER_MIME_TYPE:
                            raise ValueError(
                                f"Parent '{parent_name}' ({parent_id}) is not a folder."
                            )
                        if parent_meta.get("trashed") is True:
                            raise ValueError(
                                f"Parent folder '{parent_name}' is in the trash."
                            )
                        snapshot["new_folder_parent_name"] = parent_name
                elif parent_id == "root":
                    snapshot["new_folder_parent_name"] = "My Drive (root)"
        except ValueError:
            raise
        except Exception:
            logger.warning(
                "[copy_drive_file] Upstream pre-check failed for %s; deferring",
                file_id,
                exc_info=True,
            )
            return params

        return {**params, "copy_context": snapshot}

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        ctx = params.get("copy_context")
        if not isinstance(ctx, dict):
            ctx = {}

        source_name = str(ctx.get("source_name") or "").strip()
        source_mime = str(ctx.get("source_mime_type") or "").strip()
        kind = _MIME_TYPE_LABELS.get(source_mime, "")
        if source_name and kind:
            source_value = f"{source_name} ({kind})"
        elif source_name:
            source_value = source_name
        else:
            source_value = str(params.get("file_id") or "")

        new_name = str(params.get("name") or "").strip()
        if new_name:
            name_value = new_name
        elif source_name:
            name_value = f"Copy of {source_name}"
        else:
            name_value = "Copy of source (Drive default)"

        folder_id = params.get("folder_id")
        new_folder_name = params.get("new_folder_name")
        if new_folder_name:
            parent_value = ctx.get("new_folder_parent_name")
            parent_id = params.get("new_folder_parent_id")
            if not parent_value and parent_id and user:
                parent_value = await _resolve_folder_name(str(parent_id), user)
            if not parent_value:
                parent_value = str(parent_id) if parent_id else "My Drive (root)"
            dest_value = f'New folder "{new_folder_name}" in {parent_value}'
        elif folder_id:
            dest_value = ctx.get("folder_name")
            if not dest_value and user:
                dest_value = await _resolve_folder_name(str(folder_id), user)
            if not dest_value:
                dest_value = str(folder_id)
        else:
            dest_value = "Same folder as source"

        return [
            {"key": "Source", "value": source_value},
            {"key": "New name", "value": name_value},
            {"key": "Destination", "value": str(dest_value)},
        ]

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

        created_folder: dict | None = None
        if params.get("new_folder_name"):
            created_folder = await _drive.create_folder(
                user,
                params["new_folder_name"],
                params.get("new_folder_parent_id"),
            )

        if created_folder is not None:
            target_folder_id = created_folder["id"]
        else:
            target_folder_id = params.get("folder_id")

        body: dict = {}
        if params.get("name"):
            body["name"] = params["name"]
        if target_folder_id:
            body["parents"] = [target_folder_id]

        url = (
            f"{DRIVE_API_BASE}/files/{quoted_id}/copy"
            "?supportsAllDrives=true&fields=id,name,mimeType,webViewLink,parents"
        )

        try:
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
        except Exception as exc:
            if created_folder is not None:
                folder_name = created_folder.get("name", params["new_folder_name"])
                raise RuntimeError(
                    f"{exc} -- note: folder '{folder_name}' was already created as "
                    f"{created_folder['id']}; retrying this request will create "
                    f"another folder. Propose a new copy_drive_file request with "
                    f"folder_id={created_folder['id']}."
                ) from exc
            raise

        copy_id = str(payload.get("id") or "")
        copy_mime = str(payload.get("mimeType") or "")
        copy_url = str(payload.get("webViewLink") or "") or drive_item_url(copy_id, copy_mime)
        result: dict = {
            "success": True,
            "file_id": copy_id,
            "name": str(payload.get("name") or params.get("name") or ""),
            "mime_type": copy_mime,
            "url": copy_url,
            "source_file_id": file_id,
        }
        if created_folder is not None:
            result["folder_id"] = created_folder["id"]
            result["folder_name"] = created_folder.get(
                "name", params["new_folder_name"],
            )
            result["folder_url"] = (
                f"https://drive.google.com/drive/folders/{created_folder['id']}"
            )
        return result
