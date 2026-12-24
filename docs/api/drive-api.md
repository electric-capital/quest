# Drive API Documentation

This document describes how Quest accesses Google Drive data for reads (file metadata, permissions, revisions, comments, changes, quota, shared drives), file downloads and Google Workspace exports, and writes (Save to Drive plus the agent-driven `upload_to_drive`, `create_drive_folder`, `copy_drive_file`, `organize_drive_files`, `comment_on_drive_file`, and `update_drive_sharing` action requests).

## Overview

Drive read operations use the `authed_get` tool to make authenticated GET requests directly to the Google Drive API v3 at `https://www.googleapis.com/drive/v3/...`. The `authed_get` handler in `chat/gemini_api/authed_get.py` matches the hostname and path, loads the user's Google Services OAuth credentials, and injects a Bearer token into each request. An `allowed_endpoints` validation mechanism restricts which API paths can be called, preventing access to arbitrary Drive API endpoints. Binary file content downloads use the separate `download_drive_file` tool, which downloads the file to the conversation workspace so the LLM can then read it with `get_workspace_file`.

## Authentication

Drive reads require the user to have connected Google Services. The `authed_get` handler loads credentials via `get_valid_service_credentials()` in `auth/google_credentials.py` and injects a Bearer token. If the user has not connected Google Services, the handler returns an error.

**OAuth scopes required** (granted via the separate Google Services OAuth flow at `/auth/google-services`):
- `drive.readonly` - Read access to Drive files and metadata
- `drive.file` - Write access to files created by the app (used by Save to Drive, uploads, and folder creation)
- `drive` - Full Drive access, required for `update_drive_sharing`, `copy_drive_file`, `organize_drive_files`, and `comment_on_drive_file` on arbitrary existing Drive items (and allows targeting pre-existing Drive folders on uploads/folder creation). Read-only endpoints in `authed_get` remain restricted by `allowed_endpoints` at the application layer.

The Google Drive entry in `_SERVICE_REGISTRY` sets `requires_user: True` (per-user OAuth credentials) and `retry_on_401: True` (automatic token refresh and retry on 401 responses).

## Drive Read Access (via `authed_get`)

Drive reads use `authed_get` with the Google Drive API v3. The `_SERVICE_REGISTRY` entry in `chat/gemini_api/authed_get.py` defines allowed endpoint patterns via regex validation -- requests to non-matching paths are rejected. See that file for the allowed endpoint list and `api/drive.py` (`get_instructions()`) for query parameter documentation provided to the LLM.

The allow-list covers these read-only resources (all GET, all under the existing `drive.readonly` scope, so no re-consent is needed):

| Resource | Paths | Notes |
|----------|-------|-------|
| Files | `files`, `files/{id}` | List/search and single-file metadata (`alt=media` blocked in the tool path, see below) |
| Export | `files/{id}/export` | Reachable only through the three export tools / `output_file` (see below) |
| Permissions | `files/{id}/permissions`, `.../permissions/{id}` | Who has access; a `type=anyone` entry means link-shared |
| Revisions | `files/{id}/revisions`, `.../revisions/{id}` | Version history; `alt=media` on a revision is blocked like any binary download |
| Comments | `files/{id}/comments`, `.../comments/{id}`, `.../comments/{id}/replies`, `.../replies/{id}` | Google requires `fields` on these calls; the skill text says so |
| Changes | `changes/startPageToken`, `changes` | Change-feed cursor + "what changed since"; `pageToken` required on `changes`, the model is told to persist `newStartPageToken` |
| About | `about` | Storage quota + connected account; `fields` required |
| Shared drives | `drives`, `drives/{id}` | List and single shared drive |

Write-shaped paths (`files/{id}/copy`, `files/{id}/watch`, `changes/watch`, `drives/{id}/hide|unhide`, `modifyLabels`) and the legacy `teamdrives` / `apps` resources stay unmatched. `tests/test_google_export_sheet_slides_handlers.py` pins the admitted and refused sets.

**Note:** The `alt=media` parameter is blocked in the `authed_get` tool call path. Binary file content must be downloaded using `download_drive_file` instead (see below). The `POST /api/authed-get` proxy endpoint still supports `alt=media` for sandbox scripts that need direct binary access.

## File Content Downloads (via `download_drive_file`)

Binary file content downloads use the `download_drive_file` tool call, which downloads the file to the conversation workspace (also in a project conversation). The LLM can then read or analyze the file using `get_workspace_file` (`read_file` with a `chat://` path in a project conversation).

Shortcuts resolve to fresh target metadata before type and size checks; the target name is used unless overridden. Resolution is bounded by `_MAX_DRIVE_SHORTCUT_HOPS` in the handler. Non-downloadable types return guidance without fetching media: native documents point to export tools using the target ID, folders to listing their contents.

**Implementation:** `_handle_download_drive_file()` in `chat/gemini_api/tool_handlers/drive.py` always preflights metadata, including filename overrides, against `_ATTACHMENT_MAX_SIZE_BYTES` in `chat/action_request_types/_io_attachments.py`. Its bounded download mode in `_make_authed_request()` (`chat/gemini_api/authed_get.py`) enforces the same cap while streaming, even when metadata or response lengths are absent or inaccurate. Temporary files are cleaned up on failure or cancellation; only a completed download replaces the destination. See the handler for tool parameters.

Native Google Workspace files have no `alt=media` bytes. They are exported to the workspace instead via three sibling tools sharing one implementation (`_export_workspace_file()` in `chat/gemini_api/tool_handlers/drive.py`, Drive `files/{id}/export`): `google_export_doc` (Docs, nine formats -- see [Docs API](docs-api.md#exporting-a-doc-to-the-workspace-via-google_export_doc)), `google_export_sheet` (Sheets: xlsx, ods, pdf, csv, tsv, zip -- csv/tsv first tab only; see [Sheets API](sheets-api.md#exporting-a-spreadsheet-to-the-workspace-via-google_export_sheet)) and `google_export_slides` (Slides: pptx, odp, pdf, txt, png, jpeg, svg -- images first slide only; see [Slides API](slides-api.md#exporting-a-presentation-to-the-workspace-via-google_export_slides)). Each tool pre-checks the file's `mimeType` and, when it is the wrong Workspace kind, returns a cross-pointer naming the right sibling tool and its id parameter; regular files are pointed at `download_drive_file`. The `^/drive/v3/files/[^/]+/export$` GET allow-list entry exists for these tools and `handle_authed_get()` blocks the path without `output_file` the same way it blocks `alt=media`, naming all three tools.

## Save to Drive (via File Browser)

The FileViewerModal provides a "Save to Drive" button for markdown files viewed in the file browser, and Quest Docs provides a "Save to Google Drive" item in the viewer's title menu (`DocHeader.tsx`). Both upload raw markdown content to Google Drive, where Google natively converts it to a Google Document.

**Endpoints:**
- Workspace files: POST `/app/api/conversations/{conversation_id}/files/save-to-drive` (and the sibling `/projects/{project_id}/files/save-to-drive` and `/autoprojects/{autoproject_id}/files/save-to-drive` routes)
- Quest Docs: POST `/app/api/docs/{doc_id}/save-to-drive` (see [Quest Docs API](quest-docs-api.md#docs))

**Implementation:** `upload_to_google_doc()` in `chat/file_routes.py` and `prepare_google_doc_payload()` in `chat/google_doc_export.py`, shared by `_save_to_drive()` in `chat/file_routes.py` and `save_ui_doc_to_drive()` in `chat/docs/routes.py`. Markdown with no referenced local images uploads as `text/markdown; charset=UTF-8`; markdown referencing local raster images (Quest Doc `assets/<name>` or workspace-relative image paths) is converted into an in-memory `.docx` (`application/vnd.openxmlformats-officedocument.wordprocessingml.document`) with those images embedded privately so Google Drive imports both the formatted text and images in one authenticated request. See those modules for request/response fields and size caps.

**Auth:** Session cookie or API key Bearer token (same as other file browser and Quest Docs endpoints)

Creates a new Google Document in the user's Drive root via multipart upload to the Google Drive API v3 with `application/vnd.google-apps.document` MIME type. Authentication handled via `make_authenticated_request()` from `auth/google_credentials.py`.

**OAuth scope required:** `drive.file` (per-app file creation scope, part of `GOOGLE_SERVICE_SCOPES` in `auth/config.py`). Users who connected Google Services before this scope was added must reconnect via Settings > Data Connections to grant the updated permissions.

**Frontend:** Shared `SaveToDriveDialog` in `frontend/src/components/SaveToDriveDialog.tsx`, backed by `saveFileToDrive()` in `frontend/src/api/fileApi.ts` (FileViewerModal for `.md` files) and `saveDocToDrive()` in `frontend/src/api/docsApi.ts` (Quest Docs title menu).

## Drive Upload (via `upload_to_drive` Action Request)

The agent uploads workspace files to the user's Drive by proposing an `upload_to_drive` action request (`create_action_request(request_type="upload_to_drive", params={...})`), which appends an inline approval card. One request carries up to `_MAX_FILES_PER_REQUEST` files bound for a single destination folder (`files` list of `{path, filename?, convert_to?}` entries), so a batch costs one approval instead of one per file.

By default files are stored as-is (generic Drive view links). Setting per-entry `convert_to` (targets and allowed extensions live in `_CONVERT_TARGETS` in `chat/action_request_types/upload_to_drive.py`) sets the target Google Workspace `mimeType` in the multipart upload metadata so Drive converts the source file into a native Google Doc, Sheet, or Slides deck and returns the Workspace editor URL — without needing Docs/Sheets/Slides write scopes. When `filename` is omitted on a converted entry, the source extension is stripped automatically.

**Handler:** `UploadToDriveHandler` in `chat/action_request_types/upload_to_drive.py` (see [Action Requests Architecture](../architecture/action-requests.md) for generic approval mechanics). Supports `folder_id` or on-the-fly `new_folder_name` + `new_folder_parent_id`, shared drives (`supportsAllDrives=true`), server-injected folder-name preview enrichment, and partial-batch / duplicate-folder recovery errors. Paths are conversation-workspace paths only; in a project conversation a project file must first be copied in (`copy_file` from `proj://` to `chat://`), and a not-found error says so (`PROJECT_COPY_FIRST_SUFFIX`, `chat/workspace_hints.py`). Every file is pre-flight resolved via `resolve_workspace_file()` in `chat/action_request_types/_io_attachments.py` before any Drive mutation.

## Drive Folder Creation (via `create_drive_folder` Action Request)

The agent creates a Drive folder by proposing a `create_drive_folder` action request (`CreateDriveFolderHandler` in `chat/action_request_types/create_drive_folder.py`, shared drives supported). On Approve, it calls `_drive.create_folder()` (`files.create` with `_FOLDER_MIME_TYPE`) and returns `folder_id`, `name`, and a Drive folder URL.

## Drive Template Copy (via `copy_drive_file` Action Request)

The agent duplicates an existing Drive file or template Doc/Sheet/Slides via `CopyDriveFileHandler` in `chat/action_request_types/copy_drive_file.py` (`POST /drive/v3/files/{fileId}/copy?supportsAllDrives=true`).

- Accepts `file_id`, optional `name`, and optional `folder_id` or `new_folder_name` + `new_folder_parent_id` (mirroring `upload_to_drive`).
- `validate_against_upstream()` verifies the source exists, rejects folders (Drive does not support `files.copy` on folders), trashed items, and non-copyable items (`capabilities.canCopy`), validates any destination folder, and injects `copy_context` with human names/types for the card.
- `execute()` enforces `DRIVE_SCOPE`, creates `new_folder_name` via `_drive.create_folder()` when requested (with duplicate-folder recovery notes on copy failure), and returns `file_id`, `name`, `mime_type`, `url`, and `source_file_id`.

## Drive File Organization (via `organize_drive_files` Action Request)

The agent renames, moves between folders, or reversibly trashes/restores Drive items via `OrganizeDriveFilesHandler` in `chat/action_request_types/organize_drive_files.py` (`PATCH /drive/v3/files/{fileId}?supportsAllDrives=true`). Permanent deletion (`DELETE /drive/v3/files/{id}`) is never exposed.

- Batchable up to `_MAX_OPERATIONS_PER_REQUEST` unique `file_id` operations per request (`name`, `move_to_folder_id`, `trashed`).
- `validate_against_upstream()` checks live metadata, destination folders, and capabilities (`canRename`, `canMoveItemWithinDrive`, `canMoveItemOutOfDrive`, `canTrash`, `canUntrash`) to reject invalid moves, missing permissions, and no-ops same-turn, while injecting `organize_context` with before → after names and folder paths for the card.
- `execute()` enforces `DRIVE_SCOPE`, reads live `parents` before each move to compute accurate `addParents` / `removeParents`, and lists already-applied items on partial batch failure.

## Drive Comments & Replies (via `comment_on_drive_file` Action Request)

The agent creates top-level comments (with optional `quoted_text`) or replies to existing threads (with optional `action`: `"resolve"` or `"reopen"`) on Docs, Sheets, Slides, and regular Drive files via `CommentOnDriveFileHandler` in `chat/action_request_types/comment_on_drive_file.py` (`POST /drive/v3/files/{id}/comments` and `.../comments/{commentId}/replies`, always passing `fields`).

- `validate_against_upstream()` rejects missing files, folders, trashed items, non-commentable files (`capabilities.canComment`), missing/deleted parent comments, and no-op resolve/reopen requests, while injecting `comment_context` with the file title and parent comment excerpt for the card.
- `execute()` enforces `DRIVE_SCOPE` and returns `comment_id` (plus `reply_id` and `action` for replies).

## Drive Sharing & Permissions (via `update_drive_sharing` Action Request)

The agent manages sharing permissions and file-level sharing restrictions on any Google Drive item (regular file, folder, Google Doc, Google Sheet, or Google Slides presentation; shared drives supported) by proposing an `update_drive_sharing` action request (`create_action_request(request_type="update_drive_sharing", params={...})`).

**Handler:** `UpdateDriveSharingHandler` in `chat/action_request_types/update_drive_sharing.py`.

- **Batchable per-file payload:** One request targets a single `file_id` and may combine `add` (grant `user`, `group`, `domain`, or `anyone` permissions), `update` (change `role` by `permission_id`), `remove` (revoke by `permission_id`), optional `send_notification_email` / `email_message` (for `user`/`group` grants only), and optional file-level flags (`copy_requires_writer_permission`, `writers_can_share`), capped at `_MAX_OPERATIONS_PER_REQUEST` permission operations per request. Ownership transfer (`role="owner"`) and modifying/removing existing owner permissions are rejected; ownership changes stay in the Google Drive UI.
- **Proposal-time upstream validation (`validate_against_upstream()`):** Fetches live file metadata and permissions so missing files (404), non-shareable files (`capabilities.canShare == false`), duplicate grants (pointing the model at `update` with the existing `permission_id`), unknown permission IDs, owner-permission mutations, and no-op requests fail on the same turn with no card. Injects the server-only `current_sharing` snapshot so `render_preview()` displays the file's name and kind, human principal labels (with explicit public/searchable warnings for `anyone`), and before → after roles/settings. Transient upstream errors log a warning and defer to `execute()`.
- **Execution (`execute()`):** Enforces `DRIVE_SCOPE`, executes grants, updates, removals, and file-flag updates sequentially with `supportsAllDrives=true`, distinguishes OAuth scope 403s from file-level ACL 403s via `_is_scope_error()` in `chat/action_request_types/_drive.py`, and lists already-applied changes on partial batch failures.

## Shared Notes for Drive Write Action Requests

**Shared plumbing:** All Drive write handlers share API base constants, scope/error helpers (`_is_scope_error()`, `drive_item_url()`), folder-name resolution, and `create_folder()` via `chat/action_request_types/_drive.py`.

**Auth:** `upload_to_drive` and `create_drive_folder` accept either `drive.file` or `drive` (`DRIVE_WRITE_SCOPES`). `copy_drive_file`, `organize_drive_files`, `comment_on_drive_file`, and `update_drive_sharing` require the full `drive` scope (`DRIVE_SCOPE`, part of `GOOGLE_SERVICE_SCOPES` in `auth/config.py`); legacy connections without it are flagged `needs_reauth`.

**Model-facing instructions:** `api/drive.py` (`get_instructions()`, "Google Drive Write Operations" section), surfaced via `system:drive` (with cross-pointers from `api/docs.py`, `api/sheets.py`, and `api/slides.py`). The `system:action_requests` routing map in `chat/system_skills/catalog.py` points to `system:drive` for all Drive write action requests.

All Drive write types slot into the existing action-request architecture: they block via an `action_request` wait handle plus `SuspendForActionRequest`, require only `ActionRequestType` enum additions in `db/models.py` (no DB migration or frontend changes), are disabled in Slack-driven runs, and are top-level only (sub-agents hand proposed requests back via `agent_task_response`).

## Design Decisions

**Why `authed_get` instead of proxy endpoints?**
Drive reads are standard Google Drive API GET requests. Using `authed_get` with per-user OAuth support eliminates the need for dedicated proxy endpoints in `quest.py`, reduces backend code, and follows the same pattern used for Google Calendar and other external API services. The `authed_get` handler already provides credential injection, hostname-based service matching, and 401 retry logic.

**Why a separate `download_drive_file` tool instead of `alt=media` via `authed_get`?**
Binary file content is useless to the LLM directly. The `download_drive_file` tool downloads the file to the workspace, where `get_workspace_file` can properly handle it (inline for text, uploaded via the provider's file API for binary/large files). The `alt=media` parameter is blocked in the `authed_get` tool call path to enforce this pattern. The `POST /api/authed-get` proxy endpoint still supports `alt=media` for sandbox scripts.

**Why request the full `drive` scope alongside `drive.readonly` and `drive.file`?**
Managing sharing permissions on arbitrary existing Drive files, folders, Docs, Sheets, and Slides requires the `drive` scope (`drive.file` only covers files created or opened by the app). Keeping write safety at the application layer mirrors the GCP (`cloud-platform`) and Sheets (`spreadsheets`) connectors: `authed_get` remains restricted to its read-only `allowed_endpoints` allow-list, and every Drive mutation goes through an explicit user-approved action request. Existing users see a reconnect prompt via `needs_reauth` until they grant the updated scope.

**Why support shared drives parameters?**
Many organizations use Google Workspace with shared drives. The `supportsAllDrives`, `includeItemsFromAllDrives`, `corpora`, and `driveId` parameters enable access to both personal and shared drive content.
