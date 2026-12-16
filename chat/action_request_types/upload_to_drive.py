"""UploadToDriveHandler -- approve-to-upload action request for Drive.

The model issues a
``create_action_request(request_type="upload_to_drive",
params={"files": [{"path": "...", ...}, ...], ...}, reasoning="...")``
call which appends an inline approval card to the chat. On Approve, the
handler reads each named workspace file off disk and uploads its bytes to
the user's Google Drive via multipart upload. On Deny/Revise nothing is
uploaded.

One request carries up to ``_MAX_FILES_PER_REQUEST`` files bound for a
single destination folder, so a batch of uploads costs the user one
approval round trip instead of one per file. The legacy single-file
shape (top-level ``path`` / ``filename``) is still accepted for
backward compatibility with pending pre-deploy rows and older sub-agent
proposals; ``execute()`` normalizes both shapes into one entry list.

By default each file is uploaded **as-is** (raw bytes stored verbatim,
returning a generic Drive view URL). Setting per-entry ``convert_to`` to
``"google_doc"``, ``"google_sheet"``, or ``"google_slides"`` sets the
target Google Workspace ``mimeType`` in the multipart upload metadata so
Drive natively converts the uploaded file into a Google Doc, Sheet, or
Slides presentation and returns the corresponding Workspace editor URL.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os

import httpx

# Imported as a module-local name (rather than via _drive) so existing
# tests can monkeypatch
# ``chat.action_request_types.upload_to_drive.make_authenticated_request``
# for the upload call. The folder-creation call goes through
# ``_drive.create_folder`` and is patched on the _drive module.
from auth.google_credentials import make_authenticated_request
from chat.action_request_types import _drive
from chat.action_request_types._drive import (
    DRIVE_UPLOAD_BASE,
    DRIVE_WRITE_SCOPES as _DRIVE_WRITE_SCOPES,
    _DOC_MIME_TYPE,
    _SHEET_MIME_TYPE,
    _SLIDES_MIME_TYPE,
    _drive_reauth_message,
    _resolve_folder_name,
    drive_item_url,
)
from chat.action_request_types._google import _extract_google_api_error, require_google_scope
from chat.action_request_types.base import ActionRequestHandler
from chat.action_request_types._io_attachments import (
    read_resolved_file_bytes,
    resolve_workspace_file,
)
from chat.action_request_types._param_validation import reject_unknown_params
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

# Match the shared IO-attachment cap (50 MB). uploadType=multipart is not
# resumable; a resumable upload path is out of scope for v1.
_UPLOAD_MAX_SIZE_BYTES = 50 * 1024 * 1024

# Per-request file-count cap. Uploads run sequentially on Approve, one
# file's bytes in memory at a time; the cap keeps a single approval from
# turning into a minutes-long upload marathon.
_MAX_FILES_PER_REQUEST = 10

# `folder_name` and `new_folder_parent_name` are server-injected after
# validation by the dispatch arm (conversation.py); they are not
# model-supplied and are therefore not in the allow-list (parallels
# `calendar_name` for create_calendar_invite). `path` / `filename` are
# the legacy single-file shape, kept for pending pre-deploy rows.
_ALLOWED_PARAMS = frozenset(
    {"files", "path", "filename", "folder_id", "new_folder_name", "new_folder_parent_id"}
)

_UPLOAD_ENTRY_ALLOWED = frozenset({"path", "filename", "convert_to"})

# Conversion targets supported via Drive multipart import (metadata mimeType
# triggers server-side conversion into native Google Workspace formats without
# needing Docs/Sheets/Slides write scopes).
_CONVERT_TARGETS: dict[str, dict] = {
    "google_doc": {
        "mime_type": _DOC_MIME_TYPE,
        "label": "Google Doc",
        "extensions": frozenset({".md", ".docx", ".html", ".htm", ".txt", ".rtf", ".odt"}),
    },
    "google_sheet": {
        "mime_type": _SHEET_MIME_TYPE,
        "label": "Google Sheet",
        "extensions": frozenset({".csv", ".tsv", ".xlsx", ".ods"}),
    },
    "google_slides": {
        "mime_type": _SLIDES_MIME_TYPE,
        "label": "Google Slides",
        "extensions": frozenset({".pptx", ".odp"}),
    },
}

# Explicit media-part Content-Types for convert-on-upload sources so Drive
# always receives the exact import format regardless of host /etc/mime.types.
_CONVERT_SOURCE_MIME_TYPES: dict[str, str] = {
    ".md": "text/markdown; charset=UTF-8",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".html": "text/html; charset=UTF-8",
    ".htm": "text/html; charset=UTF-8",
    ".txt": "text/plain; charset=UTF-8",
    ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".csv": "text/csv; charset=UTF-8",
    ".tsv": "text/tab-separated-values; charset=UTF-8",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odp": "application/vnd.oasis.opendocument.presentation",
}


def _effective_drive_name(path: str, filename: str | None, convert_to: str | None) -> str:
    """Resolve the Drive display name for an entry.

    Explicit ``filename`` always wins. Otherwise, raw uploads keep the
    basename (including extension), while converted uploads strip the source
    extension so e.g. ``q1-summary.md`` becomes a Google Doc named
    ``q1-summary``.
    """
    if filename:
        return filename
    basename = os.path.basename(path)
    if convert_to:
        stem, _ext = os.path.splitext(basename)
        if stem:
            return stem
    return basename


def _validate_entry_path(path: str, *, label: str) -> None:
    """Same-turn shape rejection for a workspace path. Existence / size
    are deferred to execute() (validate_params has no conversation_id
    for workspace access)."""
    if os.path.isabs(path):
        raise ValueError(
            f"{label} must be workspace-relative; absolute paths are not allowed."
        )
    if any(part == ".." for part in path.replace("\\", "/").split("/")):
        raise ValueError(
            f"{label} must not contain parent-directory traversal ('..')."
        )


def _upload_entries(params: dict) -> list[dict]:
    """Normalize validated params into a ``[{path, filename?}]`` list.

    Accepts both the canonical ``files`` shape and the legacy top-level
    ``path`` / ``filename`` shape (pending rows created before the
    multi-file change carry the latter).
    """
    files = params.get("files")
    if files:
        return list(files)
    entry: dict = {"path": params["path"]}
    if params.get("filename"):
        entry["filename"] = params["filename"]
    return [entry]


class UploadToDriveHandler(ActionRequestHandler):
    """Upload workspace files to Google Drive after explicit user approval.

    Params:
        files (list, optional*): Entries of ``{path, filename?}`` --
            workspace-relative source path plus an optional Drive name
            override (defaults to the basename). 1..10 entries, no
            duplicate paths. All files land in the same destination
            folder. *Exactly one of ``files`` or the legacy ``path``
            must be supplied.
        path (str, optional*): Legacy single-file shape: workspace-relative
            path of the file to upload. No absolute paths and no ``..``
            traversal. Mutually exclusive with ``files``.
        filename (str, optional): Legacy single-file shape: name to give
            the file in Drive. Only valid alongside ``path``.
        folder_id (str, optional): Target Drive folder id. Defaults to the
            Drive root ("My Drive"). Mutually exclusive with
            ``new_folder_name``.
        new_folder_name (str, optional): Create a new Drive folder with
            this name at approval time and upload the file(s) into it.
            Mutually exclusive with ``folder_id``.
        new_folder_parent_id (str, optional): Parent folder id for the new
            folder (shared drives supported). Only valid alongside
            ``new_folder_name``; defaults to the Drive root.
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.UPLOAD_TO_DRIVE

    @property
    def display_name(self) -> str:
        return "Upload to Drive"

    @property
    def approve_label(self) -> str:
        return "Upload"

    @property
    def resolved_label(self) -> str:
        return "Uploaded"

    def summary_snippet(self, params: dict) -> str:
        files = params.get("files")
        if isinstance(files, list) and files:
            first = files[0] if isinstance(files[0], dict) else {}
            convert_to = first.get("convert_to")
            name = _effective_drive_name(
                str(first.get("path") or ""),
                str(first.get("filename") or "") or None,
                str(convert_to) if convert_to else None,
            )
            if len(files) > 1:
                return f"{len(files)} files: {name}, ..."
            target = _CONVERT_TARGETS.get(str(convert_to or ""))
            if target:
                return f"{name} ({target['label']})"
            return name
        # Legacy single {path, filename?} shape from old chat history.
        path = str(params.get("path") or "")
        return str(params.get("filename") or "") or path.split("/")[-1]

    async def enrich_params_for_preview(self, params: dict, user: dict) -> None:
        if params.get("folder_id"):
            folder_name = await _resolve_folder_name(params["folder_id"], user)
            if folder_name:
                params["folder_name"] = folder_name
        if params.get("new_folder_parent_id"):
            parent_name = await _resolve_folder_name(
                params["new_folder_parent_id"], user,
            )
            if parent_name:
                params["new_folder_parent_name"] = parent_name

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        entries = _upload_entries(params)

        folder_id = params.get("folder_id")
        new_folder_name = params.get("new_folder_name")
        if new_folder_name:
            parent_value = params.get("new_folder_parent_name")
            parent_id = params.get("new_folder_parent_id")
            if not parent_value and parent_id and user:
                parent_value = await _resolve_folder_name(str(parent_id), user)
            if not parent_value:
                parent_value = str(parent_id) if parent_id else "My Drive (root)"
            folder_value = f'New folder "{new_folder_name}" in {parent_value}'
        elif folder_id:
            folder_value = params.get("folder_name")
            if not folder_value and user:
                folder_value = await _resolve_folder_name(str(folder_id), user)
            if not folder_value:
                folder_value = str(folder_id)
        else:
            folder_value = "My Drive (root)"

        if len(entries) == 1:
            path = entries[0].get("path", "")
            convert_to = entries[0].get("convert_to")
            filename = _effective_drive_name(
                path, entries[0].get("filename"), convert_to,
            )
            fields = [{"key": "File", "value": str(filename)}]
            target = _CONVERT_TARGETS.get(str(convert_to or ""))
            if target:
                fields.append({"key": "Convert to", "value": target["label"]})
            fields.extend([
                {"key": "Source", "value": str(path)},
                {"key": "Destination", "value": str(folder_value)},
            ])
            return fields

        fields: list[dict] = [
            {"key": "Files", "value": f"{len(entries)} files"},
        ]
        for i, entry in enumerate(entries):
            path = entry.get("path", "")
            convert_to = entry.get("convert_to")
            filename = entry.get("filename")
            effective = _effective_drive_name(path, filename, convert_to)
            # Show the rename inline only when an explicit filename changes
            # the Drive name (or when conversion strips the extension).
            if filename and filename != os.path.basename(path):
                value = f"{path} → {filename}"
            elif convert_to and effective != os.path.basename(path):
                value = f"{path} → {effective}"
            else:
                value = str(path)
            target = _CONVERT_TARGETS.get(str(convert_to or ""))
            if target:
                value = f"{value} (as {target['label']})"
            fields.append({"key": f"File {i + 1}", "value": value})
        fields.append({"key": "Destination", "value": str(folder_value)})
        return fields

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        from chat.gemini_api.tool_handlers import _sanitize_workspace_filename

        validated: dict = {}

        if params.get("files") is not None:
            if params.get("path") is not None or params.get("filename") is not None:
                raise ValueError(
                    "files and path/filename are mutually exclusive: put every "
                    "upload (including a single one) in the files list."
                )
            raw_files = params["files"]
            if not isinstance(raw_files, list) or not raw_files:
                raise ValueError(
                    "files must be a non-empty list of "
                    "{path, filename?, convert_to?} objects"
                )
            if len(raw_files) > _MAX_FILES_PER_REQUEST:
                raise ValueError(
                    f"files supports at most {_MAX_FILES_PER_REQUEST} entries per "
                    "request; split larger batches into multiple requests."
                )
            seen_paths: set[str] = set()
            normalized_entries: list[dict] = []
            for idx, entry in enumerate(raw_files):
                label = f"files[{idx}]"
                if not isinstance(entry, dict):
                    raise ValueError(
                        f"{label} must be an object with a `path` field"
                    )
                reject_unknown_params(
                    "files",
                    entry,
                    _UPLOAD_ENTRY_ALLOWED,
                    path=label,
                )
                path_raw = entry.get("path")
                if path_raw is None or not isinstance(path_raw, str):
                    raise ValueError(
                        f"{label} is missing required string field `path`"
                    )
                path = path_raw.strip()
                if not path:
                    raise ValueError(f"{label}.path must be a non-empty string")
                _validate_entry_path(path, label=f"{label}.path")
                if path in seen_paths:
                    raise ValueError(
                        f"{label}.path duplicates an earlier entry "
                        f"({path!r}); list each file once per request."
                    )
                seen_paths.add(path)
                normalized: dict = {"path": path}

                filename_raw = entry.get("filename")
                if filename_raw is not None:
                    if not isinstance(filename_raw, str):
                        raise ValueError(
                            f"{label}.filename must be a string if provided"
                        )
                    # Strip path separators / leading dots so we never write
                    # a hidden Drive name; if it sanitizes to empty, drop it
                    # and fall back to the basename at execute() time.
                    cleaned = _sanitize_workspace_filename(filename_raw.strip())
                    if cleaned:
                        normalized["filename"] = cleaned

                convert_raw = entry.get("convert_to")
                if convert_raw is not None:
                    if not isinstance(convert_raw, str) or not convert_raw.strip():
                        allowed_targets = ", ".join(sorted(_CONVERT_TARGETS))
                        raise ValueError(
                            f"{label}.convert_to must be one of: {allowed_targets}"
                        )
                    convert_to = convert_raw.strip()
                    target_spec = _CONVERT_TARGETS.get(convert_to)
                    if target_spec is None:
                        allowed_targets = ", ".join(sorted(_CONVERT_TARGETS))
                        raise ValueError(
                            f"{label}.convert_to={convert_to!r} is not supported; "
                            f"must be one of: {allowed_targets}"
                        )
                    ext = os.path.splitext(path)[1].lower()
                    if ext not in target_spec["extensions"]:
                        allowed_exts = ", ".join(sorted(target_spec["extensions"]))
                        raise ValueError(
                            f"{label}.convert_to={convert_to!r} is not compatible "
                            f"with source extension {ext or '(none)'!r}; "
                            f"supported extensions for {convert_to}: {allowed_exts}"
                        )
                    normalized["convert_to"] = convert_to

                normalized_entries.append(normalized)
            validated["files"] = normalized_entries
        else:
            path = params.get("path")
            if path is None or not isinstance(path, str):
                raise ValueError(
                    "Missing required parameter: files -- a non-empty list of "
                    "{path, filename?} objects to upload."
                )
            path = path.strip()
            if not path:
                raise ValueError("path must be a non-empty string")
            _validate_entry_path(path, label="path")
            validated["path"] = path

            filename = params.get("filename")
            if filename is not None:
                if not isinstance(filename, str):
                    raise ValueError("filename must be a string if provided")
                cleaned = _sanitize_workspace_filename(filename)
                if cleaned:
                    validated["filename"] = cleaned

        folder_id = params.get("folder_id")
        if folder_id is not None:
            if not isinstance(folder_id, str):
                raise ValueError("folder_id must be a string if provided")
            folder_id = folder_id.strip()
            if not folder_id:
                raise ValueError("folder_id must be a non-empty string if provided")
            validated["folder_id"] = folder_id

        new_folder_name = params.get("new_folder_name")
        if new_folder_name is not None:
            if not isinstance(new_folder_name, str):
                raise ValueError("new_folder_name must be a string if provided")
            # Drive folder names are metadata, not filesystem paths --
            # trim + non-empty only (no filename sanitization).
            new_folder_name = new_folder_name.strip()
            if not new_folder_name:
                raise ValueError("new_folder_name must be a non-empty string if provided")
            if "folder_id" in validated:
                raise ValueError(
                    "folder_id and new_folder_name are mutually exclusive: "
                    "pass folder_id to upload into an existing folder, or "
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
            if "new_folder_name" not in validated:
                raise ValueError(
                    "new_folder_parent_id is only valid together with new_folder_name."
                )
            validated["new_folder_parent_id"] = new_folder_parent_id

        return validated

    async def _upload_one(
        self,
        user: dict,
        drive_name: str,
        file_bytes: bytes,
        content_type: str,
        parent_folder_id: str | None,
        *,
        target_mime_type: str | None = None,
    ) -> dict:
        """POST one file's bytes to the Drive multipart upload endpoint and
        return the parsed response payload. Raises RuntimeError on API
        errors / reauth conditions."""
        # When target_mime_type is set (e.g. application/vnd.google-apps.document),
        # Google Drive natively converts the uploaded source bytes (tagged with
        # content_type in the media part) into that Google Workspace format.
        metadata: dict = {
            "name": drive_name,
            "mimeType": target_mime_type or content_type,
        }
        if parent_folder_id:
            metadata["parents"] = [parent_folder_id]

        # Assemble a multipart/related body as bytes (the Save-to-Drive code
        # builds a str then .encode()s it, which only works for text; raw
        # binary content must be concatenated as bytes).
        boundary = "----quest_drive_upload_boundary"
        metadata_json = json.dumps(metadata)
        multipart_body = (
            f"--{boundary}\r\n"
            f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{metadata_json}\r\n"
            f"--{boundary}\r\n"
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--".encode("utf-8")

        url = (
            f"{DRIVE_UPLOAD_BASE}/files"
            "?uploadType=multipart&supportsAllDrives=true"
        )

        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                response = await make_authenticated_request(
                    client,
                    user,
                    "POST",
                    url,
                    content=multipart_body,
                    headers={
                        "Content-Type": f"multipart/related; boundary={boundary}",
                    },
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

    async def execute(
        self,
        params: dict,
        user: dict,
        *,
        conversation_id: str | None = None,
        project_id: str | None = None,
    ) -> dict:
        require_google_scope(user, _DRIVE_WRITE_SCOPES, _drive_reauth_message())

        if conversation_id is None:
            raise RuntimeError(
                "Cannot upload to Drive: conversation_id is missing."
            )

        entries = _upload_entries(params)

        # Pre-flight: resolve + validate every workspace file (shared
        # traversal guards + size cap) BEFORE any Drive mutation, so a
        # missing/oversize file fails the whole batch up front rather than
        # after some files (or the new folder) already landed in Drive.
        # Bytes are read one file at a time in the upload loop below.
        resolved_paths = []
        for entry in entries:
            resolved_paths.append(await resolve_workspace_file(
                conversation_id,
                project_id,
                entry["path"],
                max_size_bytes=_UPLOAD_MAX_SIZE_BYTES,
            ))

        # Create the destination folder on the fly when requested.
        created_folder: dict | None = None
        if params.get("new_folder_name"):
            created_folder = await _drive.create_folder(
                user,
                params["new_folder_name"],
                params.get("new_folder_parent_id"),
            )

        if created_folder is not None:
            parent_folder_id = created_folder["id"]
        else:
            parent_folder_id = params.get("folder_id")

        uploaded: list[dict] = []
        try:
            for entry, file_path in zip(entries, resolved_paths):
                basename, file_bytes, guessed_type = read_resolved_file_bytes(
                    file_path, entry["path"],
                )
                convert_to = entry.get("convert_to")
                target_spec = _CONVERT_TARGETS.get(str(convert_to or ""))
                drive_name = _effective_drive_name(
                    basename, entry.get("filename"), convert_to,
                )
                if target_spec:
                    ext = os.path.splitext(entry["path"])[1].lower()
                    content_type = _CONVERT_SOURCE_MIME_TYPES.get(
                        ext, guessed_type or "application/octet-stream",
                    )
                    target_mime_type = target_spec["mime_type"]
                else:
                    content_type = guessed_type or (
                        mimetypes.guess_type(drive_name)[0] or "application/octet-stream"
                    )
                    target_mime_type = None
                payload = await self._upload_one(
                    user,
                    drive_name,
                    file_bytes,
                    content_type,
                    parent_folder_id,
                    target_mime_type=target_mime_type,
                )
                file_id = payload.get("id", "")
                if target_mime_type:
                    item_result = {
                        "file_id": file_id,
                        "name": payload.get("name", drive_name),
                        "url": drive_item_url(file_id, target_mime_type),
                        "converted_to": convert_to,
                    }
                else:
                    item_result = {
                        "file_id": file_id,
                        "name": payload.get("name", drive_name),
                        "url": f"https://drive.google.com/file/d/{file_id}/view",
                    }
                uploaded.append(item_result)
        except Exception as exc:
            # A re-approve of this still-open request would re-upload the
            # files that already succeeded (and, when a folder was created,
            # create a *duplicate* folder -- Drive permits same-name
            # siblings); carry the recovery path in the error message.
            notes: list[str] = []
            if uploaded:
                summary = ", ".join(
                    f"{f['name']} ({f['file_id']})" for f in uploaded
                )
                notes.append(
                    f"{len(uploaded)} of {len(entries)} files were already "
                    f"uploaded: {summary}; retrying this request would upload "
                    f"them again. Propose a new upload_to_drive request with "
                    f"only the remaining files."
                )
            if created_folder is not None:
                notes.append(
                    f"folder "
                    f"'{created_folder.get('name', params['new_folder_name'])}' "
                    f"was already created as {created_folder['id']}; retrying "
                    f"this request will create another folder. Consider a new "
                    f"upload_to_drive request with folder_id={created_folder['id']}."
                )
            if notes:
                raise RuntimeError(f"{exc} -- note: {' Also: '.join(notes)}") from exc
            raise

        if "files" in params:
            result: dict = {
                "success": True,
                "count": len(uploaded),
                "files": uploaded,
            }
        else:
            # Legacy single-`path` request: keep the flat result shape the
            # model (and any pending pre-deploy row) expects.
            result = {
                "success": True,
                "file_id": uploaded[0]["file_id"],
                "name": uploaded[0]["name"],
                "url": uploaded[0]["url"],
            }
        if created_folder is not None:
            # Surface the created folder so the model can chain follow-up
            # uploads into it with plain folder_id.
            result["folder_id"] = created_folder["id"]
            result["folder_name"] = created_folder.get(
                "name", params["new_folder_name"]
            )
            result["folder_url"] = (
                f"https://drive.google.com/drive/folders/{created_folder['id']}"
            )
        return result
