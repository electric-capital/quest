"""Shared Google Drive plumbing for Drive-backed action request handlers.

Used by ``upload_to_drive.py``, ``create_drive_folder.py``,
``update_drive_sharing.py``, ``copy_drive_file.py``,
``organize_drive_files.py``, and ``comment_on_drive_file.py``: API base
constants, Drive OAuth scope check helpers, Google-API error extraction,
item-URL and MIME-label helpers, best-effort folder-name resolution for
preview cards, and the ``create_folder()`` call shared by uploads, copies,
and folder creation.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import quote

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._google import _extract_google_api_error

logger = logging.getLogger(__name__)

# Upload host/path (distinct from the read/metadata base used by authed_get
# and folder creation).
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"

DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
DRIVE_WRITE_SCOPES = (DRIVE_FILE_SCOPE, DRIVE_SCOPE)

_FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
_DOC_MIME_TYPE = "application/vnd.google-apps.document"
_SHEET_MIME_TYPE = "application/vnd.google-apps.spreadsheet"
_SLIDES_MIME_TYPE = "application/vnd.google-apps.presentation"

_MIME_TYPE_LABELS = {
    _DOC_MIME_TYPE: "Google Doc",
    _SHEET_MIME_TYPE: "Google Sheet",
    _SLIDES_MIME_TYPE: "Google Slides",
    _FOLDER_MIME_TYPE: "Folder",
    "application/vnd.google-apps.form": "Google Form",
    "application/vnd.google-apps.drawing": "Google Drawing",
}

_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,256}$")


def drive_item_url(file_id: str, mime_type: str = "") -> str:
    """Return the canonical Google Workspace / Drive URL for an item."""
    if mime_type == _DOC_MIME_TYPE:
        return f"https://docs.google.com/document/d/{file_id}/edit"
    if mime_type == _SHEET_MIME_TYPE:
        return f"https://docs.google.com/spreadsheets/d/{file_id}/edit"
    if mime_type == _SLIDES_MIME_TYPE:
        return f"https://docs.google.com/presentation/d/{file_id}/edit"
    if mime_type == _FOLDER_MIME_TYPE:
        return f"https://drive.google.com/drive/folders/{file_id}"
    return f"https://drive.google.com/file/d/{file_id}/view"


def _drive_reauth_message() -> str:
    return (
        "Google Drive write access requires reconnecting Google Services via "
        "Settings > Data Connections."
    )


def _drive_full_scope_reauth_message(action: str = "This Google Drive operation") -> str:
    return (
        f"{action} requires full Google Drive access. "
        "Please reconnect Google Services via Settings > Data Connections."
    )


def _drive_sharing_reauth_message() -> str:
    return (
        "Managing Google Drive sharing settings requires full Drive access. "
        "Please reconnect Google Services via Settings > Data Connections."
    )


def _is_scope_error(response: httpx.Response) -> bool:
    """Distinguish OAuth scope 401/403 errors from file-level ACL 403s."""
    if response.status_code == 401:
        return True
    if response.status_code != 403:
        return False
    try:
        payload = response.json()
    except Exception:
        payload = {}
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        errors = error.get("errors")
        if isinstance(errors, list):
            for entry in errors:
                if (
                    isinstance(entry, dict)
                    and entry.get("reason") == "insufficientPermissions"
                ):
                    return True
    error_text = _extract_google_api_error(response).lower()
    return (
        "insufficient authentication scopes" in error_text
        or "access_token_scope_insufficient" in error_text
        or "insufficient permission" in error_text
    )


async def _resolve_folder_name(folder_id: str, user: dict | None) -> str | None:
    """Best-effort: resolve a Drive folder id to its human name for the
    preview card. Mirrors ``_resolve_calendar_name`` -- failures are
    swallowed and the raw id (or "My Drive (root)") is shown instead.
    """
    if not user or not user.get("google_services_oauth"):
        return None

    path = quote(folder_id, safe="")
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await make_authenticated_request(
                client,
                user,
                "GET",
                f"{DRIVE_API_BASE}/files/{path}?fields=name&supportsAllDrives=true",
            )
        if response.status_code >= 400:
            return None
        payload = response.json()
        name = payload.get("name")
        if name and str(name).strip():
            return str(name).strip()
    except Exception:
        logger.warning(
            "[drive] Failed to resolve folder name for %s",
            folder_id,
            exc_info=True,
        )
    return None


async def create_folder(
    user: dict,
    name: str,
    parent_folder_id: str | None = None,
) -> dict:
    """Create a Drive folder via ``files.create`` and return the payload.

    Assumes the caller has already verified the Google connection and the
    ``drive.file`` scope (per-handler preconditions). Raises RuntimeError
    on API errors, using the same reauth/error-extraction heuristics as
    the multipart upload call.
    """
    metadata: dict = {"name": name, "mimeType": _FOLDER_MIME_TYPE}
    if parent_folder_id:
        metadata["parents"] = [parent_folder_id]

    url = f"{DRIVE_API_BASE}/files?supportsAllDrives=true&fields=id,name"

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await make_authenticated_request(
                client,
                user,
                "POST",
                url,
                json=metadata,
            )
    except Exception as exc:
        from fastapi import HTTPException
        if isinstance(exc, HTTPException):
            raise RuntimeError(_drive_reauth_message()) from exc
        raise

    if response.status_code in (401, 403):
        error_text = _extract_google_api_error(response).lower()
        if "insufficient" in error_text or "permission" in error_text or "scope" in error_text:
            raise RuntimeError(_drive_reauth_message())

    if response.status_code >= 400:
        raise RuntimeError(
            f"Google Drive API error: {_extract_google_api_error(response)}"
        )

    return response.json()
