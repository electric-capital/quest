"""REST API endpoints for file browser functionality.

Three workspaces are browsable: a conversation's own workspace
(/conversations/{id}/files..., every conversation incl. project ones and
AutoProject runs), a project's shared workspace (/projects/{id}/files...) and an
AutoProject's workspace (/autoprojects/{id}/files..., gated by the AutoProjects feature
gate). All three route sets share the root-parameterised handlers below;
the copy routes move entries between a project conversation's workspace
and its project's, and between an AutoProject run's workspace and its AutoProject's.
"""

import asyncio
import json
import logging
import os
import posixpath
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import httpx
from fastapi import HTTPException, Depends, APIRouter, UploadFile, File, Query, Form
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from starlette.background import BackgroundTask
from typing import List, Optional
from urllib.parse import quote
from chat.realtime import bus, events as realtime_events
from chat.conversation_access import (
    resolve_owned_project_workspace,
    resolve_owned_workspace,
)
from chat.auth import get_current_user_cookie_or_apikey_checked
from chat.autoprojects.http import resolve_autoproject_workspace_for_route
from chat.file_storage import (
    list_workspace_files,
    save_uploaded_file,
    save_uploaded_file_with_path,
    get_file_download,
    get_file_content,
    read_file_bytes,
    create_folder_zip,
    delete_workspace_item,
    count_workspace_item_files,
    create_workspace_folder,
    copy_entry,
    CopyEntryError,
    is_scratch_source,
)
from config.limits import max_upload_bytes
from chat.google_doc_export import (
    ExportPayloadTooLargeError,
    MARKDOWN_CONTENT_TYPE,
    prepare_google_doc_payload,
)
from chat.image_sanitizer import ImageSanitizeError, sanitize_image
from auth.google_credentials import make_authenticated_request


# Composer paste attachment configuration.
# Only PNG and JPEG are accepted; other clipboard image types (gif/webp/svg)
# are rejected up front. Magic-byte sniffing is performed in addition to the
# content_type check so a tampered request can't smuggle non-image bytes.
_COMPOSER_ATTACHMENT_ALLOWED_MIMES = frozenset({"image/png", "image/jpeg"})
# 10 MB per image: gives some headroom over Anthropic's 5 MB limit (the
# provider returns None for oversized images and the conversation loop
# substitutes a text note). Gemini accepts larger files.
_COMPOSER_ATTACHMENT_MAX_SIZE = 10 * 1024 * 1024
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"


def _sniff_image_mime(data: bytes) -> Optional[str]:
    """Return the inferred image MIME by magic bytes, or None if unknown."""
    if data.startswith(_PNG_MAGIC):
        return "image/png"
    if data.startswith(_JPEG_MAGIC):
        return "image/jpeg"
    return None


# Raster image types served inline with their real MIME by the download
# endpoint, so the chat UI can embed workspace images directly via
# <img src=".../files/download?path=...."> (inline markdown images and
# composer-attachment thumbnails). SVG is deliberately NOT here: served
# inline as image/svg+xml, a workspace SVG opened directly would execute
# its scripts on the app origin. Whatever is in neither map stays a
# generic octet-stream attachment download.
_INLINE_IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

# Video types served the same way, for the file viewer's <video>: Safari
# plays only a real video MIME type from a route that answers Range requests
# (FileResponse does). VIDEO_EXTENSIONS in the frontend's FileBrowser.tsx
# mirrors the keys.
_INLINE_VIDEO_MIMES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}

_INLINE_MIMES = {**_INLINE_IMAGE_MIMES, **_INLINE_VIDEO_MIMES}

logger = logging.getLogger(__name__)

DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"


def _publish_file_list_changed(
    user_id: int,
    scope: str,
    conversation_id: Optional[str],
    project_id: Optional[str],
    autoproject_id: Optional[str] = None,
) -> None:
    """Best-effort: publish ``file_list_changed`` so file browsers in any
    tab silent-refresh.

    ``scope`` is the workspace that changed, set explicitly by each route:
    ``"conversation"`` for the conversation routes (project conversations
    and AutoProject runs included -- they write to their own conversation
    workspace), ``"project"`` for the project routes, whose events reach
    every sibling conversation's tab via the ``scope === "project"`` filter
    on the FE, and ``"autoproject"`` for the AutoProject routes (``autoproject_id`` required).
    """
    try:
        bus.publish_to_user(
            user_id,
            realtime_events.make_file_list_changed(
                conversation_id=conversation_id,
                project_id=project_id,
                scope=scope,
                autoproject_id=autoproject_id,
            ),
        )
    except Exception:
        logger.debug(
            "[file_routes] publish file_list_changed failed "
            "(user_id=%s, scope=%s, conversation_id=%s, project_id=%s, "
            "autoproject_id=%s)",
            user_id, scope, conversation_id, project_id, autoproject_id,
            exc_info=True,
        )


@contextmanager
def _file_errors():
    """Map the file_storage ``ValueError`` / ``FileNotFoundError`` contract
    onto 400 ``invalid_path`` / 404 ``not_found``."""
    try:
        yield
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_path", "message": str(e)},
        )
    except FileNotFoundError as e:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": str(e)},
        )


# ---------------------------------------------------------------------------
# Root-parameterised handlers. ``root`` is a browsable workspace root from
# ``resolve_owned_workspace`` (conversation workspace),
# ``resolve_owned_project_workspace`` (shared project workspace) or
# ``resolve_autoproject_workspace_for_route`` (AutoProject workspace); the route wrappers
# below own authentication, ownership and the realtime event.
# ---------------------------------------------------------------------------


async def _list(root: Path, path: str) -> dict:
    """List one directory: ``{currentPath, files, canGoUp}``."""
    with _file_errors():
        return await asyncio.to_thread(list_workspace_files, root, path)


async def _upload(
    root: Path,
    files: List[UploadFile],
    paths: Optional[List[str]],
    path: str,
) -> dict:
    """Save uploaded files under ``path``: ``{uploadedFiles, errors}``.

    Per-file failures are collected in ``errors`` rather than failing the
    request.
    """
    uploaded_files = []
    errors = []
    # Admin-configurable (Settings > Limits); read once per request.
    limit = max_upload_bytes()

    for i, file in enumerate(files):
        try:
            # Check the size the multipart parser recorded before pulling the
            # (disk-spooled) file into memory, then the bytes actually read.
            content = None
            if file.size is None or file.size <= limit:
                content = await file.read()
            if content is None or len(content) > limit:
                errors.append({
                    "filename": file.filename or "unknown",
                    "error": "file_too_large",
                    "message": f"File exceeds maximum size of {limit // (1024 * 1024)}MB"
                })
                continue

            # Determine the save path for this file
            if paths and i < len(paths) and "/" in paths[i]:
                # Folder upload: paths[i] contains relative path like "folder/sub/file.txt"
                result = await save_uploaded_file_with_path(
                    root,
                    paths[i],
                    content,
                    path  # base destination path
                )
            else:
                # Flat upload: use existing behavior
                result = await save_uploaded_file(
                    root,
                    file.filename or "unnamed_file",
                    content,
                    path
                )
            uploaded_files.append(result)

        except ValueError as e:
            # Use the relative path when available (more informative for folder uploads)
            err_filename = (paths[i] if paths and i < len(paths) else None) or file.filename or "unknown"
            errors.append({
                "filename": err_filename,
                "error": "invalid_file",
                "message": str(e)
            })
        except Exception as e:
            err_filename = (paths[i] if paths and i < len(paths) else None) or file.filename or "unknown"
            errors.append({
                "filename": err_filename,
                "error": "upload_failed",
                "message": str(e)
            })

    return {
        "uploadedFiles": uploaded_files,
        "errors": errors
    }


async def _read_content(root: Path, path: str) -> dict:
    """Text content of a viewable file: ``{name, path, content, size}``."""
    with _file_errors():
        content, filename, size = await asyncio.to_thread(
            get_file_content, root, path
        )
    return {
        "name": filename,
        "path": path,
        "content": content,
        "size": size
    }


def _download(root: Path, path: str) -> FileResponse:
    """Serve one file; raster images and videos inline with their real MIME."""
    with _file_errors():
        file_path, filename = get_file_download(root, path)
    inline_mime = _INLINE_MIMES.get(os.path.splitext(filename)[1].lower())
    if inline_mime:
        return FileResponse(
            path=file_path,
            filename=filename,
            media_type=inline_mime,
            content_disposition_type="inline",
        )
    return FileResponse(
        path=file_path,
        filename=filename,
        media_type="application/octet-stream"
    )


def _sanitize_in_thread(root: Path, path: str) -> tuple[bytes, str, str]:
    """Read + sanitize, run under ``asyncio.to_thread``: ``(data, mime, name)``."""
    data, filename = read_file_bytes(root, path)
    content, mime = sanitize_image(data)
    return content, mime, filename


async def _download_sanitized(root: Path, path: str) -> Response:
    """Serve a metadata-stripped copy of a raster image as an attachment.

    The copy is built in memory by ``chat.image_sanitizer`` (format picked
    by magic bytes, pixel data untouched) and never written to the
    workspace. 400 ``unsanitizable_image`` when the file is not a PNG /
    JPEG / GIF / WebP or its container is malformed.
    """
    with _file_errors():
        # Inside the path-error mapping: ImageSanitizeError IS a ValueError
        # and must not be reported as ``invalid_path``.
        try:
            content, mime, filename = await asyncio.to_thread(
                _sanitize_in_thread, root, path
            )
        except ImageSanitizeError as e:
            raise HTTPException(
                status_code=400,
                detail={"error": "unsanitizable_image", "message": str(e)},
            )
    # Always an attachment: this copy exists to be saved, never embedded.
    ascii_name = filename.encode("ascii", "replace").decode("ascii").replace('"', "")
    disposition = (
        f'attachment; filename="{ascii_name}"; '
        f"filename*=utf-8''{quote(filename)}"
    )
    return Response(
        content=content,
        media_type=mime,
        headers={"Content-Disposition": disposition},
    )


async def _download_folder(root: Path, path: str) -> FileResponse:
    """Serve a folder as a temporary zip, deleted after the response."""
    try:
        with _file_errors():
            temp_zip_path, folder_name = await asyncio.to_thread(
                create_folder_zip, root, path
            )
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail={
                "error": "zip_creation_failed",
                "message": str(e)
            }
        )
    return FileResponse(
        path=temp_zip_path,
        filename=f"{folder_name}.zip",
        media_type="application/zip",
        background=BackgroundTask(os.unlink, temp_zip_path),
    )


async def _info(root: Path, path: str) -> dict:
    """``{name, type, fileCount}`` for a file or folder."""
    with _file_errors():
        result = await asyncio.to_thread(count_workspace_item_files, root, path)
    return {
        "name": result["name"],
        "type": result["type"],
        "fileCount": result["count"],
    }


async def _delete(root: Path, path: str) -> dict:
    """Delete a file or folder: ``{name, type, deletedCount}``."""
    with _file_errors():
        result = await asyncio.to_thread(delete_workspace_item, root, path)
    return {
        "name": result["name"],
        "type": result["type"],
        "deletedCount": result["deleted_count"],
    }


class CreateFolderRequest(BaseModel):
    """Request body for creating a new folder in the workspace."""
    path: str  # parent directory (relative, "" or "/" for workspace root)
    name: str  # folder name to create (no slashes, no ..)


def _create_folder(root: Path, body: CreateFolderRequest) -> dict:
    """Create one empty folder: ``{name, path}``."""
    with _file_errors():
        result = create_workspace_folder(root, body.path, body.name)
    return {
        "name": result["name"],
        "path": result["path"],
    }


class SaveToDriveRequest(BaseModel):
    """Request body for saving a workspace file to Google Drive."""
    path: str
    title: str


async def upload_to_google_doc(
    user: dict,
    title: str,
    payload: bytes,
    content_type: str = MARKDOWN_CONTENT_TYPE,
) -> dict:
    """Upload a document payload (markdown or DOCX) to Google Drive as a Google Doc.

    Shared by the workspace file browser's ``/files/save-to-drive`` routes
    and Quest Docs' ``/docs/{doc_id}/save-to-drive`` route. Drive converts
    the uploaded bytes (tagged with ``content_type``) into a native Google
    Document. Returns ``{id, name, url}`` of the created Doc.
    """
    boundary = f"----quest_doc_import_{uuid.uuid4().hex}"
    metadata = json.dumps({
        "name": title,
        "mimeType": "application/vnd.google-apps.document",
    })
    multipart_body = (
        f"--{boundary}\r\n"
        f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{metadata}\r\n"
        f"--{boundary}\r\n"
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8") + payload + f"\r\n--{boundary}--".encode("utf-8")

    url = f"{DRIVE_UPLOAD_BASE}/files?uploadType=multipart"

    async with httpx.AsyncClient(timeout=120.0) as client:
        response = await make_authenticated_request(
            client,
            user,
            "POST",
            url,
            content=multipart_body,
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        )

    try:
        data = response.json()
    except ValueError:
        data = {}

    if not response.is_success:
        error_msg = (
            data.get("error", {}).get("message")
            if isinstance(data, dict) and isinstance(data.get("error"), dict)
            else None
        ) or "Drive API error"
        raise HTTPException(status_code=response.status_code, detail=error_msg)

    doc_id = data.get("id", "") if isinstance(data, dict) else ""
    doc_name = data.get("name", title) if isinstance(data, dict) else title
    return {
        "id": doc_id,
        "name": doc_name,
        "url": f"https://docs.google.com/document/d/{doc_id}/edit",
    }


def _prepare_workspace_google_doc(root: Path, rel_path: str) -> tuple[bytes, str]:
    """Read a workspace markdown file and embed any referenced local images."""
    content, _filename, _size = get_file_content(root, rel_path)
    parent_dir = PurePosixPath(rel_path.lstrip("/")).parent

    def _load_image(src: str) -> Optional[bytes]:
        cleaned = src.split("#", 1)[0].split("?", 1)[0].strip()
        if not cleaned:
            return None
        candidate = (
            cleaned.lstrip("/")
            if cleaned.startswith("/")
            else str(parent_dir / cleaned)
        )
        normalized = posixpath.normpath(candidate)
        if normalized in (".", "") or normalized == ".." or normalized.startswith("../"):
            return None
        try:
            data, _name = read_file_bytes(root, normalized)
            return data
        except (ValueError, FileNotFoundError, OSError):
            return None

    return prepare_google_doc_payload(content, _load_image)


async def _save_to_drive(root: Path, body: SaveToDriveRequest, user: dict) -> dict:
    """Upload a workspace markdown file (with any referenced local images) to
    Google Drive as a Google Doc. Returns ``{id, name, url}``."""
    with _file_errors():
        try:
            payload, content_type = await asyncio.to_thread(
                _prepare_workspace_google_doc, root, body.path,
            )
        except ExportPayloadTooLargeError as exc:
            raise HTTPException(
                status_code=400,
                detail={"error": "payload_too_large", "message": str(exc)},
            )

    return await upload_to_google_doc(user, body.title, payload, content_type)


# Create APIRouter for file endpoints
router = APIRouter(
    prefix="/app/api",
    tags=["files"]
)


# ---------------------------------------------------------------------------
# Conversation workspace routes: the conversation's own workspace for every
# conversation, standalone or in a project. Events: scope "conversation".
# ---------------------------------------------------------------------------


@router.get("/conversations/{conversation_id}/files")
async def list_files(
    conversation_id: str,
    path: str = Query(default="", description="Relative path within workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked)
):
    """List a directory of the conversation workspace.

    Returns ``{currentPath, files, canGoUp}``; 404 if the conversation is
    not the caller's or the directory is missing, 400 for an invalid path.
    """
    _meta, root = await resolve_owned_workspace(user["id"], conversation_id)
    return await _list(root, path)


@router.post("/conversations/{conversation_id}/files/upload")
async def upload_files(
    conversation_id: str,
    files: List[UploadFile] = File(...),
    paths: Optional[List[str]] = Form(None),
    path: str = Query(default="", description="Destination path within workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked)
):
    """Upload files into the conversation workspace.

    ``paths`` carries per-file relative paths for folder uploads. Returns
    ``{uploadedFiles, errors}``; 404 if the conversation is not the caller's.
    """
    user_id = user["id"]
    meta, root = await resolve_owned_workspace(user_id, conversation_id)
    result = await _upload(root, files, paths, path)
    if result["uploadedFiles"]:
        _publish_file_list_changed(
            user_id, "conversation", conversation_id, meta.get("project_id"),
        )
    return result


@router.post("/conversations/{conversation_id}/composer-attachments")
async def upload_composer_attachments(
    conversation_id: str,
    files: List[UploadFile] = File(...),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Persist images pasted into the chat composer.

    Accepts PNG/JPEG only and stores each file under
    ``workspace/pasted/<attachment_id>.<ext>`` so the on-disk layout is
    distinct from the user-managed workspace root. Returns the array of
    refs the composer will pass with the next ``send_message`` envelope.

    The endpoint is intentionally stricter than ``/files/upload``: it
    rejects non-image content_types, validates magic bytes, and caps the
    per-file size at 10 MB. Anthropic's 5 MB image limit is enforced
    later in ``anthropic_provider.upload_file`` -- larger files still
    land on disk and the LLM handoff degrades to a text note.
    """
    user_id = user["id"]

    meta, workspace_path = await resolve_owned_workspace(user_id, conversation_id)

    attachments: list[dict] = []
    errors: list[dict] = []

    for upload in files:
        original_name = upload.filename or "pasted-image"
        try:
            content = await upload.read()
        except Exception as exc:
            errors.append({
                "filename": original_name,
                "error": "read_failed",
                "message": str(exc),
            })
            continue

        if len(content) == 0:
            errors.append({
                "filename": original_name,
                "error": "empty_file",
                "message": "Empty file",
            })
            continue

        if len(content) > _COMPOSER_ATTACHMENT_MAX_SIZE:
            errors.append({
                "filename": original_name,
                "error": "file_too_large",
                "message": (
                    f"Image exceeds maximum size of "
                    f"{_COMPOSER_ATTACHMENT_MAX_SIZE // (1024 * 1024)}MB"
                ),
            })
            continue

        declared_mime = (upload.content_type or "").lower()
        sniffed_mime = _sniff_image_mime(content)
        # Trust the sniffed MIME when present; fall back to declared content
        # type only when sniffing is inconclusive (defends against a hostile
        # client lying about content_type).
        mime_type = sniffed_mime or declared_mime
        if mime_type not in _COMPOSER_ATTACHMENT_ALLOWED_MIMES:
            errors.append({
                "filename": original_name,
                "error": "unsupported_mime",
                "message": "Only PNG and JPEG images are accepted",
            })
            continue
        if sniffed_mime is None or (
            declared_mime
            and declared_mime in _COMPOSER_ATTACHMENT_ALLOWED_MIMES
            and declared_mime != sniffed_mime
        ):
            # Mismatch between declared content_type and the magic-byte
            # sniff: reject so a tampered request can't pass off arbitrary
            # bytes as a JPEG/PNG. (A missing content_type is OK as long as
            # the magic bytes are valid.)
            errors.append({
                "filename": original_name,
                "error": "mime_mismatch",
                "message": "File contents do not match a PNG or JPEG image",
            })
            continue

        ext = "png" if mime_type == "image/png" else "jpg"
        attachment_id = uuid.uuid4().hex
        stored_filename = f"{attachment_id}.{ext}"

        try:
            saved = await save_uploaded_file(
                workspace_path,
                stored_filename,
                content,
                "pasted",
            )
        except ValueError as exc:
            errors.append({
                "filename": original_name,
                "error": "invalid_file",
                "message": str(exc),
            })
            continue
        except Exception as exc:
            errors.append({
                "filename": original_name,
                "error": "save_failed",
                "message": str(exc),
            })
            continue

        # ``saved["path"]`` is "/pasted/<attachment_id>.<ext>"; strip the
        # leading slash for the workspace-relative ref carried on the WS
        # envelope and the persisted message row.
        workspace_rel = saved["path"].lstrip("/")
        attachments.append({
            "attachment_id": attachment_id,
            "filename": stored_filename,
            "workspace_path": workspace_rel,
            "mime_type": mime_type,
            "size_bytes": saved["size"],
        })

    if attachments:
        _publish_file_list_changed(
            user_id, "conversation", conversation_id, meta.get("project_id"),
        )

    return {
        "attachments": attachments,
        "errors": errors,
    }


@router.get("/conversations/{conversation_id}/files/content")
async def read_file_content(
    conversation_id: str,
    path: str = Query(..., description="File path within workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked)
):
    """Read the text content of a conversation-workspace file.

    Returns ``{name, path, content, size}``; 404 if the conversation or file
    is missing, 400 for an invalid path or unsupported type.
    """
    _meta, root = await resolve_owned_workspace(user["id"], conversation_id)
    return await _read_content(root, path)


@router.get("/conversations/{conversation_id}/files/download")
async def download_file(
    conversation_id: str,
    path: str = Query(..., description="File path within workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked)
):
    """Download a conversation-workspace file (raster images inline)."""
    _meta, root = await resolve_owned_workspace(user["id"], conversation_id)
    return _download(root, path)


@router.get("/conversations/{conversation_id}/files/download-sanitized")
async def download_sanitized_file(
    conversation_id: str,
    path: str = Query(..., description="Image path within workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked)
):
    """Download a metadata-stripped copy of a conversation-workspace image.

    PNG / JPEG / GIF / WebP only (by magic bytes); 400
    ``unsanitizable_image`` otherwise. See ``chat.image_sanitizer``.
    """
    _meta, root = await resolve_owned_workspace(user["id"], conversation_id)
    return await _download_sanitized(root, path)


@router.get("/conversations/{conversation_id}/files/download-folder")
async def download_folder_as_zip(
    conversation_id: str,
    path: str = Query(..., description="Folder path within workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked)
):
    """Download a conversation-workspace folder as a zip archive.

    404 if the conversation or folder is missing, 400 for an invalid path,
    500 if zip creation fails.
    """
    _meta, root = await resolve_owned_workspace(user["id"], conversation_id)
    return await _download_folder(root, path)


@router.get("/conversations/{conversation_id}/files/info")
async def file_info(
    conversation_id: str,
    path: str = Query(..., description="File or folder path within workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked)
):
    """``{name, type, fileCount}`` for a conversation-workspace entry."""
    _meta, root = await resolve_owned_workspace(user["id"], conversation_id)
    return await _info(root, path)


@router.delete("/conversations/{conversation_id}/files")
async def delete_file(
    conversation_id: str,
    path: str = Query(..., description="File or folder path within workspace to delete"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked)
):
    """Delete a conversation-workspace file or folder.

    Returns ``{name, type, deletedCount}``; 404 if the conversation or path
    is missing, 400 for an invalid path or the root.
    """
    user_id = user["id"]
    meta, root = await resolve_owned_workspace(user_id, conversation_id)
    result = await _delete(root, path)
    _publish_file_list_changed(
        user_id, "conversation", conversation_id, meta.get("project_id"),
    )
    return result


@router.post("/conversations/{conversation_id}/files/create-folder")
async def create_folder(
    conversation_id: str,
    body: CreateFolderRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Create an empty folder in the conversation workspace.

    Returns ``{name, path}``; 404 if the conversation or parent is missing,
    400 for an invalid path or name.
    """
    user_id = user["id"]
    meta, root = await resolve_owned_workspace(user_id, conversation_id)
    result = _create_folder(root, body)
    _publish_file_list_changed(
        user_id, "conversation", conversation_id, meta.get("project_id"),
    )
    return result


@router.post("/conversations/{conversation_id}/files/save-to-drive")
async def save_file_to_drive(
    conversation_id: str,
    body: SaveToDriveRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked)
):
    """Save a conversation-workspace markdown file to Google Drive as a Doc.

    Returns ``{id, name, url}`` of the created Doc.
    """
    _meta, root = await resolve_owned_workspace(user["id"], conversation_id)
    return await _save_to_drive(root, body, user)


# ---------------------------------------------------------------------------
# Copy / move between a conversation's workspace and the shared workspace it
# belongs to: a project conversation and its project (devplan 00009 section
# 7.3), an AutoProject run and its AutoProject. Events: both scopes.
# ---------------------------------------------------------------------------


class CopyEntryRequest(BaseModel):
    """Request body for the copy-to-/copy-from-project and -autoproject routes."""
    path: str  # source path in the source space
    dest: Optional[str] = None  # destination path; default = ``path``
    overwrite: bool = False
    move: bool = False
    include_hidden: bool = False


_COPY_ERROR_STATUS = {
    "not_found": 404,
    "destination_exists": 409,
}

# The shared spaces a conversation workspace copies to and from.
_SHARED_PROJECT = "project"
_SHARED_AUTOPROJECT = "autoproject"


@dataclass(frozen=True)
class _SharedSpace:
    """The shared workspace on the other side of a copy.

    ``scope`` is the ``file_list_changed`` scope of that workspace; the
    ids are those its events carry (``project_id`` also rides on the
    conversation-scope event, as for every project conversation write).
    """
    scope: str
    root: Path
    project_id: Optional[str] = None
    autoproject_id: Optional[str] = None


async def _resolve_shared_space(user: dict, meta: dict, shared: str) -> _SharedSpace:
    """The shared workspace of the owned conversation ``meta``.

    Project: 400 ``not_a_project_conversation`` for a conversation outside
    a project, then 404 unless the caller owns the project. AutoProject: 400
    ``not_an_autoproject_run_conversation`` for a conversation that is not an AutoProject
    run, then 403 ``autoprojects_disabled`` while the gate is closed and 404
    ``autoproject_not_found`` (``resolve_autoproject_workspace_for_route``).
    """
    if shared == _SHARED_PROJECT:
        project_id = meta.get("project_id")
        if not project_id:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "not_a_project_conversation",
                    "message": "This conversation is not part of a project",
                },
            )
        _project, root = await resolve_owned_project_workspace(user["id"], project_id)
        return _SharedSpace(scope="project", root=root, project_id=project_id)

    autoproject_id = meta.get("autoproject_id")
    if not autoproject_id:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "not_an_autoproject_run_conversation",
                "message": "This conversation is not an AutoProject run",
            },
        )
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    # An AutoProject run is never in a project: its events carry project_id None.
    return _SharedSpace(scope="autoproject", root=root, autoproject_id=autoproject_id)


async def _copy_between_spaces(
    user: dict,
    conversation_id: str,
    body: CopyEntryRequest,
    *,
    shared: str,
    into_shared: bool,
) -> dict:
    """Shared body of the copy routes: between the conversation workspace
    and its ``shared`` space (``"project"`` or ``"autoproject"``), into the shared
    space when ``into_shared``.

    Refusals before the copy: see ``_resolve_shared_space``.
    ``copy_entry`` refusals map to 404 ``not_found``, 409
    ``destination_exists`` and 400 for the rest; an I/O failure while
    copying is 500 ``copy_failed`` (both spaces are still announced as
    changed, since part of a merge may have been written). A move whose
    copy completed but whose source removal failed returns 200 with
    ``moved: false``. Scratch roots (``is_scratch_source``) are refused as
    a source into the shared space only: copying into the conversation
    workspace promotes nothing.
    """
    user_id = user["id"]
    meta, conversation_root = await resolve_owned_workspace(user_id, conversation_id)
    space = await _resolve_shared_space(user, meta, shared)

    if into_shared and is_scratch_source(body.path):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "forbidden_source",
                "message": (
                    ".responses/, .subagent_responses/ and pasted/ hold "
                    "conversation scratch files and cannot be copied to "
                    f"the {shared}"
                ),
            },
        )

    def publish_both() -> None:
        _publish_file_list_changed(
            user_id, "conversation", conversation_id, space.project_id,
        )
        _publish_file_list_changed(
            user_id, space.scope, conversation_id, space.project_id,
            autoproject_id=space.autoproject_id,
        )

    dest = body.dest if body.dest and body.dest.strip("/ ") else body.path
    src_root, dst_root = (
        (conversation_root, space.root) if into_shared
        else (space.root, conversation_root)
    )
    try:
        result = await asyncio.to_thread(
            copy_entry, src_root, body.path, dst_root, dest,
            overwrite=body.overwrite,
            include_hidden=body.include_hidden,
            move=body.move,
        )
    except CopyEntryError as e:
        raise HTTPException(
            status_code=_COPY_ERROR_STATUS.get(e.code, 400),
            detail={"error": e.code, "message": e.message},
        )
    except OSError as e:
        logger.warning(
            "copy %s %s failed (conversation=%s, path=%r): %s",
            "to" if into_shared else "from", shared, conversation_id,
            body.path, e,
        )
        publish_both()
        raise HTTPException(
            status_code=500,
            detail={
                "error": "copy_failed",
                "message": f"The copy failed: {e.strerror or e}",
            },
        )

    publish_both()
    return result


@router.post("/conversations/{conversation_id}/files/copy-to-project")
async def copy_to_project(
    conversation_id: str,
    body: CopyEntryRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Copy (or move) an entry from the conversation workspace into the
    project workspace. See ``chat.file_storage.copy_entry`` for the rules."""
    return await _copy_between_spaces(
        user, conversation_id, body, shared=_SHARED_PROJECT, into_shared=True,
    )


@router.post("/conversations/{conversation_id}/files/copy-from-project")
async def copy_from_project(
    conversation_id: str,
    body: CopyEntryRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Copy (or move) an entry from the project workspace into the
    conversation workspace. See ``chat.file_storage.copy_entry``."""
    return await _copy_between_spaces(
        user, conversation_id, body, shared=_SHARED_PROJECT, into_shared=False,
    )


@router.post("/conversations/{conversation_id}/files/copy-to-autoproject")
async def copy_to_autoproject(
    conversation_id: str,
    body: CopyEntryRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Copy (or move) an entry from an AutoProject run's conversation workspace into
    its AutoProject's workspace. See ``chat.file_storage.copy_entry``."""
    return await _copy_between_spaces(
        user, conversation_id, body, shared=_SHARED_AUTOPROJECT, into_shared=True,
    )


@router.post("/conversations/{conversation_id}/files/copy-from-autoproject")
async def copy_from_autoproject(
    conversation_id: str,
    body: CopyEntryRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Copy (or move) an entry from the AutoProject workspace into the AutoProject run's
    conversation workspace. See ``chat.file_storage.copy_entry``."""
    return await _copy_between_spaces(
        user, conversation_id, body, shared=_SHARED_AUTOPROJECT, into_shared=False,
    )


# ---------------------------------------------------------------------------
# Project workspace routes: the workspace shared by every conversation of
# the project (404 unless the caller owns it). Events: scope "project".
# ---------------------------------------------------------------------------


@router.get("/projects/{project_id}/files")
async def list_project_workspace_files(
    project_id: str,
    path: str = Query(default="", description="Relative path within the project workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """List a directory of the project workspace (empty for a project that
    never wrote a file)."""
    _project, root = await resolve_owned_project_workspace(user["id"], project_id)
    return await _list(root, path)


@router.post("/projects/{project_id}/files/upload")
async def upload_project_files(
    project_id: str,
    files: List[UploadFile] = File(...),
    paths: Optional[List[str]] = Form(None),
    path: str = Query(default="", description="Destination path within the project workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Upload files into the project workspace: ``{uploadedFiles, errors}``."""
    user_id = user["id"]
    _project, root = await resolve_owned_project_workspace(user_id, project_id)
    result = await _upload(root, files, paths, path)
    if result["uploadedFiles"]:
        _publish_file_list_changed(user_id, "project", None, project_id)
    return result


@router.get("/projects/{project_id}/files/content")
async def read_project_file_content(
    project_id: str,
    path: str = Query(..., description="File path within the project workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Read the text content of a project-workspace file."""
    _project, root = await resolve_owned_project_workspace(user["id"], project_id)
    return await _read_content(root, path)


@router.get("/projects/{project_id}/files/download")
async def download_project_file(
    project_id: str,
    path: str = Query(..., description="File path within the project workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Download a project-workspace file (raster images inline)."""
    _project, root = await resolve_owned_project_workspace(user["id"], project_id)
    return _download(root, path)


@router.get("/projects/{project_id}/files/download-sanitized")
async def download_sanitized_project_file(
    project_id: str,
    path: str = Query(..., description="Image path within the project workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Download a metadata-stripped copy of a project-workspace image."""
    _project, root = await resolve_owned_project_workspace(user["id"], project_id)
    return await _download_sanitized(root, path)


@router.get("/projects/{project_id}/files/download-folder")
async def download_project_folder_as_zip(
    project_id: str,
    path: str = Query(..., description="Folder path within the project workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Download a project-workspace folder as a zip archive."""
    _project, root = await resolve_owned_project_workspace(user["id"], project_id)
    return await _download_folder(root, path)


@router.get("/projects/{project_id}/files/info")
async def project_file_info(
    project_id: str,
    path: str = Query(..., description="File or folder path within the project workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """``{name, type, fileCount}`` for a project-workspace entry."""
    _project, root = await resolve_owned_project_workspace(user["id"], project_id)
    return await _info(root, path)


@router.delete("/projects/{project_id}/files")
async def delete_project_file(
    project_id: str,
    path: str = Query(..., description="File or folder path within the project workspace to delete"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Delete a project-workspace file or folder."""
    user_id = user["id"]
    _project, root = await resolve_owned_project_workspace(user_id, project_id)
    result = await _delete(root, path)
    _publish_file_list_changed(user_id, "project", None, project_id)
    return result


@router.post("/projects/{project_id}/files/create-folder")
async def create_project_folder(
    project_id: str,
    body: CreateFolderRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Create an empty folder in the project workspace."""
    user_id = user["id"]
    _project, root = await resolve_owned_project_workspace(user_id, project_id)
    result = _create_folder(root, body)
    _publish_file_list_changed(user_id, "project", None, project_id)
    return result


@router.post("/projects/{project_id}/files/save-to-drive")
async def save_project_file_to_drive(
    project_id: str,
    body: SaveToDriveRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Save a project-workspace markdown file to Google Drive as a Doc."""
    _project, root = await resolve_owned_project_workspace(user["id"], project_id)
    return await _save_to_drive(root, body, user)


# ---------------------------------------------------------------------------
# AutoProject workspace routes: the workspace shared by every run of an AutoProject.
# Each resolves the root through ``resolve_autoproject_workspace_for_route``: 403
# ``autoprojects_disabled`` while the gate is closed, 404 ``autoproject_not_found`` (same
# body for a missing and a foreign AutoProject); archived AutoProjects stay browsable.
# Events: scope "autoproject" with the AutoProject id and no conversation.
# ---------------------------------------------------------------------------


def _publish_autoproject_file_list_changed(user_id: int, autoproject_id: str) -> None:
    """``file_list_changed`` for a write through the AutoProject file routes."""
    _publish_file_list_changed(user_id, "autoproject", None, None, autoproject_id=autoproject_id)


@router.get("/autoprojects/{autoproject_id}/files")
async def list_autoproject_workspace_files(
    autoproject_id: str,
    path: str = Query(default="", description="Relative path within the AutoProject workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """List a directory of the AutoProject workspace (empty for an AutoProject that never
    wrote a file)."""
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    return await _list(root, path)


@router.post("/autoprojects/{autoproject_id}/files/upload")
async def upload_autoproject_files(
    autoproject_id: str,
    files: List[UploadFile] = File(...),
    paths: Optional[List[str]] = Form(None),
    path: str = Query(default="", description="Destination path within the AutoProject workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Upload files into the AutoProject workspace: ``{uploadedFiles, errors}``."""
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    result = await _upload(root, files, paths, path)
    if result["uploadedFiles"]:
        _publish_autoproject_file_list_changed(user["id"], autoproject_id)
    return result


@router.get("/autoprojects/{autoproject_id}/files/content")
async def read_autoproject_file_content(
    autoproject_id: str,
    path: str = Query(..., description="File path within the AutoProject workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Read the text content of an AutoProject-workspace file."""
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    return await _read_content(root, path)


@router.get("/autoprojects/{autoproject_id}/files/download")
async def download_autoproject_file(
    autoproject_id: str,
    path: str = Query(..., description="File path within the AutoProject workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Download an AutoProject-workspace file (raster images inline)."""
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    return _download(root, path)


@router.get("/autoprojects/{autoproject_id}/files/download-sanitized")
async def download_sanitized_autoproject_file(
    autoproject_id: str,
    path: str = Query(..., description="Image path within the AutoProject workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Download a metadata-stripped copy of an AutoProject-workspace image."""
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    return await _download_sanitized(root, path)


@router.get("/autoprojects/{autoproject_id}/files/download-folder")
async def download_autoproject_folder_as_zip(
    autoproject_id: str,
    path: str = Query(..., description="Folder path within the AutoProject workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Download an AutoProject-workspace folder as a zip archive."""
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    return await _download_folder(root, path)


@router.get("/autoprojects/{autoproject_id}/files/info")
async def autoproject_file_info(
    autoproject_id: str,
    path: str = Query(..., description="File or folder path within the AutoProject workspace"),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """``{name, type, fileCount}`` for an AutoProject-workspace entry."""
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    return await _info(root, path)


@router.delete("/autoprojects/{autoproject_id}/files")
async def delete_autoproject_file(
    autoproject_id: str,
    path: str = Query(
        ..., description="File or folder path within the AutoProject workspace to delete",
    ),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Delete an AutoProject-workspace file or folder: ``{name, type, deletedCount}``."""
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    result = await _delete(root, path)
    _publish_autoproject_file_list_changed(user["id"], autoproject_id)
    return result


@router.post("/autoprojects/{autoproject_id}/files/create-folder")
async def create_autoproject_folder(
    autoproject_id: str,
    body: CreateFolderRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Create an empty folder in the AutoProject workspace: ``{name, path}``."""
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    result = _create_folder(root, body)
    _publish_autoproject_file_list_changed(user["id"], autoproject_id)
    return result


@router.post("/autoprojects/{autoproject_id}/files/save-to-drive")
async def save_autoproject_file_to_drive(
    autoproject_id: str,
    body: SaveToDriveRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Save an AutoProject-workspace markdown file to Google Drive as a Doc."""
    _autoproject, root = await resolve_autoproject_workspace_for_route(user, autoproject_id)
    return await _save_to_drive(root, body, user)
