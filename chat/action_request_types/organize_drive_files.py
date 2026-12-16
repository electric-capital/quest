"""OrganizeDriveFilesHandler -- approve-to-organize action request for Drive.

The model issues a
``create_action_request(request_type="organize_drive_files",
params={"operations": [{"file_id": "...", ...}, ...]}, reasoning="...")``
call which appends an inline approval card to the chat. On Approve, the
handler sequentially applies each rename (``name``), folder move
(``addParents`` / ``removeParents``), or reversible trash/restore
(``trashed: true | false``) via
``PATCH /drive/v3/files/{fileId}?supportsAllDrives=true``.

Permanent deletion (``DELETE /drive/v3/files/{id}``) is never exposed.

Proposal-time upstream validation (``validate_against_upstream``) fetches
live file names, parents, and capabilities (``canRename``,
``canMoveItemWithinDrive``, ``canMoveItemOutOfDrive``, ``canTrash``,
``canUntrash``) plus destination folder metadata so invalid moves,
permission errors, and no-ops fail same-turn with no card while capturing
clear before -> after paths for the approval card.
"""

from __future__ import annotations

import logging
from urllib.parse import quote, urlencode

import httpx

# Imported as a module-local name (rather than via _drive) so tests can
# monkeypatch
# ``chat.action_request_types.organize_drive_files.make_authenticated_request``.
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

# Server-injected `organize_context` snapshot (from validate_against_upstream)
# is intentionally excluded from _ALLOWED_PARAMS so the model cannot spoof it.
_ALLOWED_PARAMS = frozenset({"operations"})
_OPERATION_ALLOWED = frozenset({"file_id", "name", "move_to_folder_id", "trashed"})

_MAX_OPERATIONS_PER_REQUEST = 25


def _reauth_message() -> str:
    return _drive_full_scope_reauth_message("Organizing Google Drive files")


def _format_parent_label(parents: list[str], folders: dict[str, str]) -> str:
    if not parents:
        return "My Drive"
    names = [folders.get(pid, pid) for pid in parents]
    return ", ".join(names)


def _describe_operation(op: dict, files_snap: dict, folders_snap: dict) -> str:
    fid = str(op.get("file_id") or "")
    info = files_snap.get(fid) if isinstance(files_snap, dict) else None
    old_name = str(info.get("name") or "").strip() if isinstance(info, dict) else ""
    label = old_name or fid

    parts: list[str] = []
    if "name" in op:
        parts.append(f"rename to {op['name']}")
    if "move_to_folder_id" in op:
        dest_id = str(op["move_to_folder_id"])
        dest_label = (
            folders_snap.get(dest_id, dest_id)
            if isinstance(folders_snap, dict)
            else dest_id
        )
        old_parents = info.get("parents") if isinstance(info, dict) else None
        if isinstance(old_parents, list) and old_parents:
            old_parent_label = _format_parent_label(old_parents, folders_snap)
            parts.append(f"move {old_parent_label} → {dest_label}")
        else:
            parts.append(f"move → {dest_label}")
    if "trashed" in op:
        if op["trashed"]:
            parts.append("move to Trash (reversible)")
        else:
            parts.append("restore from Trash")

    if len(parts) == 1 and "name" in op:
        return f"{label} → {op['name']}"
    return f"{label}: {'; '.join(parts)}" if parts else label


class OrganizeDriveFilesHandler(ActionRequestHandler):
    """Rename, move, or reversibly trash/restore Google Drive files after approval.

    Params:
        operations (list, required): 1..25 entries, each with:
            - ``file_id`` (str, required): Bare Drive file/folder ID (unique
              within one request).
            - ``name`` (str, optional): New name for the item.
            - ``move_to_folder_id`` (str, optional): Destination parent folder
              ID (or ``"root"`` for My Drive root).
            - ``trashed`` (bool, optional): ``true`` to move to Trash
              (reversible), ``false`` to restore from Trash. Cannot combine
              ``trashed: true`` with ``name`` or ``move_to_folder_id``.
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.ORGANIZE_DRIVE_FILES

    @property
    def display_name(self) -> str:
        return "Organize Drive Files"

    @property
    def approve_label(self) -> str:
        return "Apply Changes"

    @property
    def resolved_label(self) -> str:
        return "Organized"

    def summary_snippet(self, params: dict) -> str:
        ops = params.get("operations")
        if not isinstance(ops, list) or not ops:
            return ""
        ctx = params.get("organize_context")
        files_snap = ctx.get("files") if isinstance(ctx, dict) else {}
        folders_snap = ctx.get("folders") if isinstance(ctx, dict) else {}
        if not isinstance(files_snap, dict):
            files_snap = {}
        if not isinstance(folders_snap, dict):
            folders_snap = {}

        if len(ops) == 1 and isinstance(ops[0], dict):
            op = ops[0]
            fid = str(op.get("file_id") or "")
            info = files_snap.get(fid) if isinstance(files_snap.get(fid), dict) else {}
            old_name = str(info.get("name") or "").strip() or fid
            if op.get("trashed") is True:
                return f"Trash {old_name}"
            if op.get("trashed") is False and "name" not in op and "move_to_folder_id" not in op:
                return f"Restore {old_name}"
            if "name" in op and "move_to_folder_id" not in op:
                return f"Rename {old_name} → {op['name']}"
            if "move_to_folder_id" in op and "name" not in op:
                dest_id = str(op["move_to_folder_id"])
                dest_label = folders_snap.get(dest_id, dest_id)
                return f"Move {old_name} → {dest_label}"
            return _describe_operation(op, files_snap, folders_snap)

        first = ops[0] if isinstance(ops[0], dict) else {}
        first_fid = str(first.get("file_id") or "")
        first_info = files_snap.get(first_fid) if isinstance(files_snap.get(first_fid), dict) else {}
        first_name = str(first_info.get("name") or "").strip() or first_fid
        return f"{len(ops)} items: {first_name}, ..."

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        raw_ops = params.get("operations")
        if raw_ops is None or not isinstance(raw_ops, list) or not raw_ops:
            raise ValueError(
                "Missing required parameter: operations -- a non-empty list of "
                "{file_id, name?, move_to_folder_id?, trashed?} objects."
            )
        if len(raw_ops) > _MAX_OPERATIONS_PER_REQUEST:
            raise ValueError(
                f"operations supports at most {_MAX_OPERATIONS_PER_REQUEST} items "
                "per request; split larger batches into multiple requests."
            )

        seen_ids: set[str] = set()
        cleaned_ops: list[dict] = []
        for idx, item in enumerate(raw_ops):
            label = f"operations[{idx}]"
            if not isinstance(item, dict):
                raise ValueError(f"{label} must be an object")
            reject_unknown_params("operations", item, _OPERATION_ALLOWED, path=label)

            file_id = item.get("file_id")
            if file_id is None or not isinstance(file_id, str):
                raise ValueError(f"{label} is missing required string field `file_id`")
            file_id = file_id.strip()
            if not file_id:
                raise ValueError(f"{label}.file_id must be a non-empty string")
            if not _DRIVE_ID_RE.match(file_id):
                raise ValueError(
                    f"{label}.file_id must be a bare Google Drive file ID "
                    "(not a full URL)."
                )
            if file_id in seen_ids:
                raise ValueError(
                    f"{label}.file_id duplicates an earlier entry ({file_id!r}); "
                    "combine changes to the same file into one operation."
                )
            seen_ids.add(file_id)

            entry: dict = {"file_id": file_id}

            name = item.get("name")
            if name is not None:
                if not isinstance(name, str):
                    raise ValueError(f"{label}.name must be a string if provided")
                name = name.strip()
                if not name:
                    raise ValueError(f"{label}.name must be a non-empty string if provided")
                entry["name"] = name

            move_to = item.get("move_to_folder_id")
            if move_to is not None:
                if not isinstance(move_to, str):
                    raise ValueError(
                        f"{label}.move_to_folder_id must be a string if provided"
                    )
                move_to = move_to.strip()
                if not move_to:
                    raise ValueError(
                        f"{label}.move_to_folder_id must be a non-empty string if provided"
                    )
                if not _DRIVE_ID_RE.match(move_to):
                    raise ValueError(
                        f"{label}.move_to_folder_id must be a bare Google Drive "
                        "folder ID (not a full URL)."
                    )
                if move_to == file_id:
                    raise ValueError(
                        f"{label}.move_to_folder_id cannot equal file_id "
                        "(cannot move a folder into itself)."
                    )
                entry["move_to_folder_id"] = move_to

            trashed = item.get("trashed")
            if trashed is not None:
                if not isinstance(trashed, bool):
                    raise ValueError(f"{label}.trashed must be a boolean if provided")
                entry["trashed"] = trashed

            if len(entry) == 1:
                raise ValueError(
                    f"{label} must specify at least one change: "
                    "name, move_to_folder_id, or trashed."
                )

            if entry.get("trashed") is True and (
                "name" in entry or "move_to_folder_id" in entry
            ):
                raise ValueError(
                    f"{label} cannot combine trashed=true with name or "
                    "move_to_folder_id."
                )

            cleaned_ops.append(entry)

        return {"operations": cleaned_ops}

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """Fetch live file metadata, capabilities, and folder names so invalid
        moves, missing permissions, and no-ops fail same-turn with no card."""
        google_services_oauth = (user or {}).get("google_services_oauth") or {}
        if not google_services_oauth.get("access_token"):
            return params

        ops = params["operations"]
        live_files: dict[str, dict] = {}
        dest_folders: dict[str, dict] = {}
        folder_names: dict[str, str] = {"root": "My Drive (root)"}

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                # 1. Fetch live metadata for each target item.
                for op in ops:
                    fid = op["file_id"]
                    url = (
                        f"{DRIVE_API_BASE}/files/{quote(fid, safe='')}"
                        "?fields=id,name,mimeType,parents,trashed,driveId,webViewLink,"
                        "capabilities(canRename,canMoveItemWithinDrive,"
                        "canMoveItemOutOfDrive,canTrash,canUntrash)"
                        "&supportsAllDrives=true"
                    )
                    resp = await make_authenticated_request(client, user, "GET", url)
                    if resp.status_code == 404:
                        raise ValueError(f"Drive file not found: {fid}")
                    if resp.status_code >= 400:
                        logger.warning(
                            "[organize_drive_files] File pre-check HTTP %s for %s; deferring",
                            resp.status_code,
                            fid,
                        )
                        return params
                    live_files[fid] = resp.json()

                # 2. Fetch live metadata for each unique destination folder.
                unique_dests = {
                    op["move_to_folder_id"]
                    for op in ops
                    if "move_to_folder_id" in op and op["move_to_folder_id"] != "root"
                }
                for dest_id in sorted(unique_dests):
                    url = (
                        f"{DRIVE_API_BASE}/files/{quote(dest_id, safe='')}"
                        "?fields=id,name,mimeType,trashed,driveId"
                        "&supportsAllDrives=true"
                    )
                    resp = await make_authenticated_request(client, user, "GET", url)
                    if resp.status_code == 404:
                        raise ValueError(f"Destination folder not found: {dest_id}")
                    if resp.status_code >= 400:
                        logger.warning(
                            "[organize_drive_files] Dest folder pre-check HTTP %s for %s; deferring",
                            resp.status_code,
                            dest_id,
                        )
                        return params
                    dest_meta = resp.json()
                    dest_name = str(dest_meta.get("name") or "").strip() or dest_id
                    if dest_meta.get("mimeType") != _FOLDER_MIME_TYPE:
                        raise ValueError(
                            f"Destination '{dest_name}' ({dest_id}) is not a folder."
                        )
                    if dest_meta.get("trashed") is True:
                        raise ValueError(
                            f"Destination folder '{dest_name}' is in the trash."
                        )
                    dest_folders[dest_id] = dest_meta
                    folder_names[dest_id] = dest_name

                # 3. Validate capabilities and no-ops per operation.
                parent_ids_to_resolve: set[str] = set()
                for op in ops:
                    fid = op["file_id"]
                    meta = live_files[fid]
                    live_name = str(meta.get("name") or "").strip() or fid
                    caps = meta.get("capabilities") or {}
                    live_parents = meta.get("parents") or []
                    live_trashed = bool(meta.get("trashed", False))

                    all_noop = True

                    if "name" in op:
                        if caps.get("canRename") is False:
                            raise ValueError(
                                f"You do not have permission to rename '{live_name}'."
                            )
                        if op["name"] != live_name:
                            all_noop = False

                    if "move_to_folder_id" in op:
                        dest_id = op["move_to_folder_id"]
                        src_drive = str(meta.get("driveId") or "")
                        dst_drive = (
                            ""
                            if dest_id == "root"
                            else str(dest_folders[dest_id].get("driveId") or "")
                        )
                        if src_drive != dst_drive:
                            if caps.get("canMoveItemOutOfDrive") is False:
                                raise ValueError(
                                    f"You do not have permission to move '{live_name}' "
                                    "out of its current drive."
                                )
                        else:
                            if caps.get("canMoveItemWithinDrive") is False:
                                raise ValueError(
                                    f"You do not have permission to move '{live_name}'."
                                )
                        if not (len(live_parents) == 1 and live_parents[0] == dest_id):
                            all_noop = False
                        for pid in live_parents:
                            if pid not in folder_names:
                                parent_ids_to_resolve.add(pid)

                    if "trashed" in op:
                        if op["trashed"] is True:
                            if caps.get("canTrash") is False:
                                raise ValueError(
                                    f"You do not have permission to move '{live_name}' "
                                    "to Trash."
                                )
                            if not live_trashed:
                                all_noop = False
                        else:
                            if caps.get("canUntrash") is False:
                                raise ValueError(
                                    f"You do not have permission to restore '{live_name}' "
                                    "from Trash."
                                )
                            if live_trashed:
                                all_noop = False

                    if all_noop:
                        raise ValueError(
                            f"No changes to apply for '{live_name}': "
                            "it already matches the requested state."
                        )

                # 4. Best-effort resolve current parent folder names for preview.
                for pid in sorted(parent_ids_to_resolve):
                    try:
                        p_url = (
                            f"{DRIVE_API_BASE}/files/{quote(pid, safe='')}"
                            "?fields=name&supportsAllDrives=true"
                        )
                        p_resp = await make_authenticated_request(
                            client, user, "GET", p_url,
                        )
                        if p_resp.status_code < 400:
                            p_name = str(p_resp.json().get("name") or "").strip()
                            if p_name:
                                folder_names[pid] = p_name
                    except Exception:
                        pass
        except ValueError:
            raise
        except Exception:
            logger.warning(
                "[organize_drive_files] Upstream pre-check failed; deferring",
                exc_info=True,
            )
            return params

        snapshot = {
            "files": {
                fid: {
                    "name": str(m.get("name") or ""),
                    "mime_type": str(m.get("mimeType") or ""),
                    "parents": list(m.get("parents") or []),
                    "trashed": bool(m.get("trashed", False)),
                    "web_view_link": str(m.get("webViewLink") or ""),
                }
                for fid, m in live_files.items()
            },
            "folders": folder_names,
        }
        return {**params, "organize_context": snapshot}

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        ops = params.get("operations") or []
        ctx = params.get("organize_context")
        files_snap = ctx.get("files") if isinstance(ctx, dict) else {}
        folders_snap = ctx.get("folders") if isinstance(ctx, dict) else {}
        if not isinstance(files_snap, dict):
            files_snap = {}
        if not isinstance(folders_snap, dict):
            folders_snap = {}

        if len(ops) == 1 and isinstance(ops[0], dict):
            op = ops[0]
            fid = str(op.get("file_id") or "")
            info = files_snap.get(fid) if isinstance(files_snap.get(fid), dict) else {}
            old_name = str(info.get("name") or "").strip()
            mime_type = str(info.get("mime_type") or "").strip()
            kind = _MIME_TYPE_LABELS.get(mime_type, "")
            if old_name and kind:
                file_value = f"{old_name} ({kind})"
            elif old_name:
                file_value = old_name
            else:
                file_value = fid

            fields: list[dict] = [{"key": "File", "value": file_value}]
            if "name" in op:
                rename_val = (
                    f"{old_name} → {op['name']}" if old_name else str(op["name"])
                )
                fields.append({"key": "Rename", "value": rename_val})
            if "move_to_folder_id" in op:
                dest_id = str(op["move_to_folder_id"])
                dest_label = folders_snap.get(dest_id, dest_id)
                old_parents = info.get("parents")
                if isinstance(old_parents, list) and old_parents:
                    old_label = _format_parent_label(old_parents, folders_snap)
                    move_val = f"{old_label} → {dest_label}"
                else:
                    move_val = dest_label
                fields.append({"key": "Move", "value": move_val})
            if "trashed" in op:
                action_val = (
                    "Move to Trash (reversible)"
                    if op["trashed"]
                    else "Restore from Trash"
                )
                fields.append({"key": "Action", "value": action_val})
            return fields

        fields = [{"key": "Items", "value": f"{len(ops)} items"}]
        for idx, op in enumerate(ops, start=1):
            if not isinstance(op, dict):
                continue
            fields.append({
                "key": f"Item {idx}",
                "value": _describe_operation(op, files_snap, folders_snap),
            })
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

        ops = params["operations"]
        completed: list[dict] = []

        async with httpx.AsyncClient(timeout=60.0) as client:
            for op in ops:
                fid = op["file_id"]
                quoted_id = quote(fid, safe="")

                try:
                    query: dict[str, str] = {
                        "supportsAllDrives": "true",
                        "fields": "id,name,mimeType,parents,trashed,webViewLink",
                    }
                    if "move_to_folder_id" in op:
                        dest_id = op["move_to_folder_id"]
                        # Read fresh current parents so removeParents is accurate
                        # even if the file moved while the card sat open.
                        parents_url = (
                            f"{DRIVE_API_BASE}/files/{quoted_id}"
                            "?fields=parents&supportsAllDrives=true"
                        )
                        try:
                            p_resp = await make_authenticated_request(
                                client, user, "GET", parents_url,
                            )
                        except Exception as exc:
                            from fastapi import HTTPException
                            if isinstance(exc, HTTPException):
                                raise RuntimeError(_reauth_message()) from exc
                            raise
                        if _is_scope_error(p_resp):
                            raise RuntimeError(_reauth_message())
                        if p_resp.status_code >= 400:
                            raise RuntimeError(
                                f"Google Drive API error: {_extract_google_api_error(p_resp)}"
                            )
                        current_parents = p_resp.json().get("parents") or []
                        if dest_id not in current_parents:
                            query["addParents"] = dest_id
                        remove_parents = [p for p in current_parents if p != dest_id]
                        if remove_parents:
                            query["removeParents"] = ",".join(remove_parents)

                    patch_body: dict = {}
                    if "name" in op:
                        patch_body["name"] = op["name"]
                    if "trashed" in op:
                        patch_body["trashed"] = op["trashed"]

                    patch_url = f"{DRIVE_API_BASE}/files/{quoted_id}?{urlencode(query)}"
                    try:
                        resp = await make_authenticated_request(
                            client, user, "PATCH", patch_url, json=patch_body,
                        )
                    except Exception as exc:
                        from fastapi import HTTPException
                        if isinstance(exc, HTTPException):
                            raise RuntimeError(_reauth_message()) from exc
                        raise

                    if _is_scope_error(resp):
                        raise RuntimeError(_reauth_message())
                    if resp.status_code >= 400:
                        raise RuntimeError(
                            f"Google Drive API error: {_extract_google_api_error(resp)}"
                        )
                    payload = resp.json()
                except Exception as exc:
                    if completed:
                        done_list = ", ".join(
                            f"{item['name'] or item['file_id']} ({item['file_id']})"
                            for item in completed
                        )
                        raise RuntimeError(
                            f"{exc} Partial changes were already applied "
                            f"({len(completed)} of {len(ops)}: {done_list}); "
                            "propose a new organize_drive_files request with "
                            "only the remaining items."
                        ) from exc
                    raise

                out_id = str(payload.get("id") or fid)
                out_mime = str(payload.get("mimeType") or "")
                out_url = (
                    str(payload.get("webViewLink") or "")
                    or drive_item_url(out_id, out_mime)
                )
                completed.append({
                    "file_id": out_id,
                    "name": str(payload.get("name") or op.get("name") or ""),
                    "mime_type": out_mime,
                    "url": out_url,
                    "parents": list(payload.get("parents") or []),
                    "trashed": bool(payload.get("trashed", op.get("trashed", False))),
                })

        return {
            "success": True,
            "count": len(completed),
            "results": completed,
        }
