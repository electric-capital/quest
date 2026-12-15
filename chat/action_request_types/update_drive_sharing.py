"""UpdateDriveSharingHandler -- approve-to-update action request for Google
Drive sharing settings and permissions (applies to Drive files, folders,
Google Docs, Sheets, and Slides).

The model issues a
``create_action_request(request_type="update_drive_sharing",
params={"file_id": "...", "add": [...], "update": [...], "remove": [...], ...},
reasoning="...")`` call which appends an inline approval card to the chat. On
Approve, the handler applies the batched permission changes (create / update /
delete via the Drive v3 ``permissions`` API) and any file-level sharing flags
(``copyRequiresWriterPermission``, ``writersCanShare`` via ``files.update``)
with ``supportsAllDrives=true``.

Proposal-time upstream validation (``validate_against_upstream``) fetches the
live file metadata and current permissions so missing files, non-shareable
files, duplicate grants, unknown permission IDs, owner-permission mutations,
and no-op requests are rejected on the same turn with no card, while injecting
a server-only ``current_sharing`` snapshot so the approval card renders human
file names, principal identities, and before -> after roles.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import quote, urlencode

import httpx

# Imported as a module-local name (rather than via _drive) so tests can
# monkeypatch
# ``chat.action_request_types.update_drive_sharing.make_authenticated_request``.
from auth.google_credentials import make_authenticated_request
from chat.action_request_types._drive import (
    DRIVE_API_BASE,
    DRIVE_SCOPE as _DRIVE_SCOPE,
    _drive_sharing_reauth_message,
)
from chat.action_request_types._google import _extract_google_api_error, require_google_scope
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types.base import ActionRequestHandler
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

# Server-injected `current_sharing` snapshot (from validate_against_upstream)
# is intentionally excluded from _ALLOWED_PARAMS so the model cannot spoof it.
_ALLOWED_PARAMS = frozenset({
    "file_id",
    "add",
    "update",
    "remove",
    "send_notification_email",
    "email_message",
    "copy_requires_writer_permission",
    "writers_can_share",
})

_ADD_ENTRY_ALLOWED = frozenset({
    "type",
    "role",
    "email",
    "domain",
    "allow_file_discovery",
})

_UPDATE_ENTRY_ALLOWED = frozenset({
    "permission_id",
    "role",
})

_VALID_TYPES = ("user", "group", "domain", "anyone")
_VALID_ROLES = ("reader", "commenter", "writer", "fileOrganizer", "organizer")

_ROLE_LABELS = {
    "reader": "Viewer",
    "commenter": "Commenter",
    "writer": "Editor",
    "fileOrganizer": "Content manager",
    "organizer": "Manager",
    "owner": "Owner",
}

_MIME_TYPE_LABELS = {
    "application/vnd.google-apps.document": "Google Doc",
    "application/vnd.google-apps.spreadsheet": "Google Sheet",
    "application/vnd.google-apps.presentation": "Google Slides",
    "application/vnd.google-apps.folder": "Folder",
    "application/vnd.google-apps.form": "Google Form",
    "application/vnd.google-apps.drawing": "Google Drawing",
}

_MAX_OPERATIONS_PER_REQUEST = 25
_MAX_EMAIL_MESSAGE_LENGTH = 2000
_MAX_PERMISSION_PAGES = 10

_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,256}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DOMAIN_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)+$"
)

_PERMISSION_FIELDS = (
    "id,type,role,emailAddress,domain,displayName,allowFileDiscovery,deleted"
)


def _format_role(role: str) -> str:
    return _ROLE_LABELS.get(role, role)


def _principal_key(perm_type: str, email: str = "", domain: str = "") -> tuple[str, str]:
    if perm_type in ("user", "group"):
        return (perm_type, email.strip().lower())
    if perm_type == "domain":
        return ("domain", domain.strip().lower())
    return ("anyone", "")


def _format_principal(
    perm_type: str,
    *,
    email: str = "",
    domain: str = "",
    display_name: str = "",
    allow_file_discovery: bool | None = None,
) -> str:
    if perm_type == "user":
        if display_name and email and display_name.lower() != email.lower():
            return f"{display_name} ({email})"
        return email or display_name or "User"
    if perm_type == "group":
        label = email or display_name or "Group"
        return f"Group: {label}"
    if perm_type == "domain":
        scope = "searchable" if allow_file_discovery else "with link"
        return f"Anyone in {domain} ({scope})" if domain else f"Domain ({scope})"
    if perm_type == "anyone":
        if allow_file_discovery:
            return "Public on the web (searchable)"
        return "Anyone with the link (public)"
    return email or domain or display_name or perm_type or "Unknown"


def _validate_role(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    role = value.strip()
    if role == "owner":
        raise ValueError(
            f"{label}='owner' is not supported; ownership transfers must be "
            "made directly in Google Drive."
        )
    if role not in _VALID_ROLES:
        allowed = ", ".join(_VALID_ROLES)
        raise ValueError(f"{label} must be one of: {allowed}")
    return role


def _is_scope_error(response: httpx.Response) -> bool:
    """Distinguish OAuth scope errors from file-level ACL 403s."""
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
                if isinstance(entry, dict) and entry.get("reason") == "insufficientPermissions":
                    return True
    error_text = _extract_google_api_error(response).lower()
    return (
        "insufficient authentication scopes" in error_text
        or "access_token_scope_insufficient" in error_text
        or "insufficient permission" in error_text
    )


def _format_completed_summary(
    added: list[dict],
    updated: list[dict],
    removed: list[str],
    settings_updated: dict,
) -> str:
    parts: list[str] = []
    if added:
        labels = [
            f"{a.get('email') or a.get('domain') or a.get('type')} ({a.get('role')})"
            for a in added
        ]
        parts.append(f"added {', '.join(labels)}")
    if updated:
        labels = [f"{u.get('permission_id')} -> {u.get('role')}" for u in updated]
        parts.append(f"updated {', '.join(labels)}")
    if removed:
        parts.append(f"removed {', '.join(removed)}")
    if settings_updated:
        parts.append(f"updated file settings ({', '.join(sorted(settings_updated))})")
    return "; ".join(parts)


class UpdateDriveSharingHandler(ActionRequestHandler):
    """Manage sharing permissions and sharing flags on a Google Drive item
    (file, folder, Doc, Sheet, or Slides) after explicit user approval.
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.UPDATE_DRIVE_SHARING

    @property
    def display_name(self) -> str:
        return "Update Drive Sharing"

    @property
    def approve_label(self) -> str:
        return "Update Sharing"

    @property
    def resolved_label(self) -> str:
        return "Updated"

    def summary_snippet(self, params: dict) -> str:
        snapshot = params.get("current_sharing")
        file_name = ""
        if isinstance(snapshot, dict):
            file_name = str(snapshot.get("file_name") or "").strip()
        target = file_name or str(params.get("file_id") or "")

        add = params.get("add") or []
        update = params.get("update") or []
        remove = params.get("remove") or []
        has_settings = (
            params.get("copy_requires_writer_permission") is not None
            or params.get("writers_can_share") is not None
        )

        # Single-grant fast path reads nicely when collapsed.
        if (
            isinstance(add, list)
            and len(add) == 1
            and not update
            and not remove
            and not has_settings
            and isinstance(add[0], dict)
        ):
            entry = add[0]
            principal = _format_principal(
                str(entry.get("type") or ""),
                email=str(entry.get("email") or ""),
                domain=str(entry.get("domain") or ""),
                allow_file_discovery=entry.get("allow_file_discovery"),
            )
            role = _format_role(str(entry.get("role") or ""))
            return f"{target} -- {principal} ({role})" if target else f"{principal} ({role})"

        counts: list[str] = []
        if isinstance(add, list) and add:
            counts.append(f"+{len(add)}")
        if isinstance(update, list) and update:
            counts.append(f"~{len(update)}")
        if isinstance(remove, list) and remove:
            counts.append(f"-{len(remove)}")
        if has_settings:
            counts.append("settings")
        if counts and target:
            return f"{target} -- {', '.join(counts)}"
        return target

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        file_id = params.get("file_id")
        if file_id is None or not isinstance(file_id, str):
            raise ValueError("Missing required parameter: file_id")
        file_id = file_id.strip()
        if not file_id:
            raise ValueError("file_id must be a non-empty string")
        if not _ID_RE.match(file_id):
            raise ValueError(
                "file_id must be a bare Google Drive file ID (not a full URL)."
            )

        validated: dict = {"file_id": file_id}
        has_user_or_group_add = False
        seen_add_keys: set[tuple[str, str]] = set()
        seen_update_ids: set[str] = set()
        seen_remove_ids: set[str] = set()

        # --- add ---
        raw_add = params.get("add")
        if raw_add is not None:
            if not isinstance(raw_add, list) or not raw_add:
                raise ValueError("add must be a non-empty list of permission objects")
            cleaned_add: list[dict] = []
            for idx, item in enumerate(raw_add):
                label = f"add[{idx}]"
                if not isinstance(item, dict):
                    raise ValueError(f"{label} must be an object")
                reject_unknown_params(label, item, _ADD_ENTRY_ALLOWED, path=label)

                perm_type = item.get("type")
                if not isinstance(perm_type, str) or perm_type.strip() not in _VALID_TYPES:
                    allowed = ", ".join(_VALID_TYPES)
                    raise ValueError(f"{label}.type must be one of: {allowed}")
                perm_type = perm_type.strip()

                role = _validate_role(item.get("role"), label=f"{label}.role")
                entry: dict = {"type": perm_type, "role": role}

                if perm_type in ("user", "group"):
                    if item.get("domain") is not None:
                        raise ValueError(
                            f"{label}.domain is not allowed when type is '{perm_type}'"
                        )
                    if item.get("allow_file_discovery") is not None:
                        raise ValueError(
                            f"{label}.allow_file_discovery is only allowed when "
                            "type is 'domain' or 'anyone'"
                        )
                    email = item.get("email")
                    if not isinstance(email, str) or not email.strip():
                        raise ValueError(
                            f"{label}.email is required when type is '{perm_type}'"
                        )
                    email = email.strip()
                    if not _EMAIL_RE.match(email):
                        raise ValueError(f"{label}.email is not a valid email address: {email!r}")
                    entry["email"] = email
                    has_user_or_group_add = True
                    dedup_key = _principal_key(perm_type, email=email)
                elif perm_type == "domain":
                    if item.get("email") is not None:
                        raise ValueError(f"{label}.email is not allowed when type is 'domain'")
                    domain = item.get("domain")
                    if not isinstance(domain, str) or not domain.strip():
                        raise ValueError(f"{label}.domain is required when type is 'domain'")
                    domain = domain.strip().lower()
                    if not _DOMAIN_RE.match(domain):
                        raise ValueError(f"{label}.domain is not a valid domain: {domain!r}")
                    entry["domain"] = domain
                    if "allow_file_discovery" in item and item["allow_file_discovery"] is not None:
                        if not isinstance(item["allow_file_discovery"], bool):
                            raise ValueError(f"{label}.allow_file_discovery must be a boolean")
                        entry["allow_file_discovery"] = item["allow_file_discovery"]
                    dedup_key = _principal_key("domain", domain=domain)
                else:  # anyone
                    if item.get("email") is not None:
                        raise ValueError(f"{label}.email is not allowed when type is 'anyone'")
                    if item.get("domain") is not None:
                        raise ValueError(f"{label}.domain is not allowed when type is 'anyone'")
                    discovery = item.get("allow_file_discovery")
                    if discovery is None:
                        entry["allow_file_discovery"] = False
                    elif isinstance(discovery, bool):
                        entry["allow_file_discovery"] = discovery
                    else:
                        raise ValueError(f"{label}.allow_file_discovery must be a boolean")
                    dedup_key = _principal_key("anyone")

                if dedup_key in seen_add_keys:
                    raise ValueError(f"Duplicate principal in add: {label}")
                seen_add_keys.add(dedup_key)
                cleaned_add.append(entry)
            validated["add"] = cleaned_add

        # --- update ---
        raw_update = params.get("update")
        if raw_update is not None:
            if not isinstance(raw_update, list) or not raw_update:
                raise ValueError("update must be a non-empty list of permission updates")
            cleaned_update: list[dict] = []
            for idx, item in enumerate(raw_update):
                label = f"update[{idx}]"
                if not isinstance(item, dict):
                    raise ValueError(f"{label} must be an object")
                reject_unknown_params(label, item, _UPDATE_ENTRY_ALLOWED, path=label)

                pid = item.get("permission_id")
                if not isinstance(pid, str) or not pid.strip():
                    raise ValueError(f"{label}.permission_id must be a non-empty string")
                pid = pid.strip()
                if not _ID_RE.match(pid):
                    raise ValueError(f"{label}.permission_id is not a valid permission ID: {pid!r}")
                if pid in seen_update_ids:
                    raise ValueError(f"Duplicate permission_id in update: {pid}")
                seen_update_ids.add(pid)

                role = _validate_role(item.get("role"), label=f"{label}.role")
                cleaned_update.append({"permission_id": pid, "role": role})
            validated["update"] = cleaned_update

        # --- remove ---
        raw_remove = params.get("remove")
        if raw_remove is not None:
            if not isinstance(raw_remove, list) or not raw_remove:
                raise ValueError("remove must be a non-empty list of permission IDs")
            cleaned_remove: list[str] = []
            for idx, pid in enumerate(raw_remove):
                label = f"remove[{idx}]"
                if not isinstance(pid, str) or not pid.strip():
                    raise ValueError(f"{label} must be a non-empty permission ID string")
                pid = pid.strip()
                if not _ID_RE.match(pid):
                    raise ValueError(f"{label} is not a valid permission ID: {pid!r}")
                if pid in seen_remove_ids:
                    raise ValueError(f"Duplicate permission_id in remove: {pid}")
                if pid in seen_update_ids:
                    raise ValueError(
                        f"permission_id '{pid}' cannot appear in both update and remove"
                    )
                seen_remove_ids.add(pid)
                cleaned_remove.append(pid)
            validated["remove"] = cleaned_remove

        total_ops = (
            len(validated.get("add", ()))
            + len(validated.get("update", ()))
            + len(validated.get("remove", ()))
        )
        if total_ops > _MAX_OPERATIONS_PER_REQUEST:
            raise ValueError(
                f"Too many permission changes in one request ({total_ops}); "
                f"maximum is {_MAX_OPERATIONS_PER_REQUEST}. Split into multiple requests."
            )

        # --- notification controls ---
        send_notif = params.get("send_notification_email")
        if send_notif is not None:
            if not isinstance(send_notif, bool):
                raise ValueError("send_notification_email must be a boolean")
            if not has_user_or_group_add:
                raise ValueError(
                    "send_notification_email is only valid when 'add' includes "
                    "at least one 'user' or 'group' permission"
                )
            validated["send_notification_email"] = send_notif

        email_message = params.get("email_message")
        if email_message is not None:
            if not isinstance(email_message, str):
                raise ValueError("email_message must be a string")
            email_message = email_message.strip()
            if not email_message:
                raise ValueError("email_message must be a non-empty string if provided")
            if len(email_message) > _MAX_EMAIL_MESSAGE_LENGTH:
                raise ValueError(
                    f"email_message exceeds the {_MAX_EMAIL_MESSAGE_LENGTH}-character limit"
                )
            if not has_user_or_group_add:
                raise ValueError(
                    "email_message is only valid when 'add' includes at least one "
                    "'user' or 'group' permission"
                )
            if validated.get("send_notification_email") is False:
                raise ValueError(
                    "email_message cannot be set when send_notification_email is false"
                )
            validated["email_message"] = email_message

        # --- file-level sharing flags ---
        for flag in ("copy_requires_writer_permission", "writers_can_share"):
            val = params.get(flag)
            if val is not None:
                if not isinstance(val, bool):
                    raise ValueError(f"{flag} must be a boolean")
                validated[flag] = val

        has_settings = (
            "copy_requires_writer_permission" in validated
            or "writers_can_share" in validated
        )
        if total_ops == 0 and not has_settings:
            raise ValueError(
                "No sharing changes specified. Provide at least one of: "
                "add, update, remove, copy_requires_writer_permission, writers_can_share."
            )

        return validated

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """Fetch live file metadata and permissions to catch errors same-turn
        and capture human-readable names/roles for the approval card.
        """
        google_services_oauth = (user or {}).get("google_services_oauth") or {}
        if not google_services_oauth.get("access_token"):
            return params

        file_id = params["file_id"]
        quoted_id = quote(file_id, safe="")
        meta_url = (
            f"{DRIVE_API_BASE}/files/{quoted_id}"
            "?fields=id,name,mimeType,webViewLink,"
            "copyRequiresWriterPermission,writersCanShare,"
            "capabilities(canShare)"
            "&supportsAllDrives=true"
        )

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                meta_resp = await make_authenticated_request(
                    client, user, "GET", meta_url,
                )
                if meta_resp.status_code == 404:
                    raise ValueError(f"Drive file not found: {file_id}")
                if meta_resp.status_code >= 400:
                    logger.warning(
                        "[drive_sharing] Metadata pre-check HTTP %s for %s; deferring to execute",
                        meta_resp.status_code,
                        file_id,
                    )
                    return params
                file_meta = meta_resp.json()

                # Fetch live permissions (paginated).
                live_permissions: list[dict] = []
                permissions_loaded = True
                page_token: str | None = None
                for _ in range(_MAX_PERMISSION_PAGES):
                    query: dict[str, str] = {
                        "fields": f"nextPageToken,permissions({_PERMISSION_FIELDS})",
                        "pageSize": "100",
                        "supportsAllDrives": "true",
                    }
                    if page_token:
                        query["pageToken"] = page_token
                    perm_url = f"{DRIVE_API_BASE}/files/{quoted_id}/permissions?{urlencode(query)}"
                    perm_resp = await make_authenticated_request(
                        client, user, "GET", perm_url,
                    )
                    if perm_resp.status_code >= 400:
                        logger.warning(
                            "[drive_sharing] Permissions pre-check HTTP %s for %s; deferring",
                            perm_resp.status_code,
                            file_id,
                        )
                        permissions_loaded = False
                        break
                    perm_body = perm_resp.json()
                    live_permissions.extend(perm_body.get("permissions") or [])
                    page_token = perm_body.get("nextPageToken")
                    if not page_token:
                        break
        except ValueError:
            raise
        except Exception:
            logger.warning(
                "[drive_sharing] Upstream pre-check failed for %s; deferring to execute",
                file_id,
                exc_info=True,
            )
            return params

        file_name = str(file_meta.get("name") or "").strip() or file_id
        capabilities = file_meta.get("capabilities") or {}
        if capabilities.get("canShare") is False:
            raise ValueError(
                f"You do not have permission to change sharing settings on '{file_name}'."
            )

        referenced_perms: dict[str, dict] = {}
        if permissions_loaded:
            live_by_id: dict[str, dict] = {}
            live_by_principal: dict[tuple[str, str], dict] = {}
            for perm in live_permissions:
                if not isinstance(perm, dict) or perm.get("deleted"):
                    continue
                pid = str(perm.get("id") or "")
                if pid:
                    live_by_id[pid] = perm
                key = _principal_key(
                    str(perm.get("type") or ""),
                    email=str(perm.get("emailAddress") or ""),
                    domain=str(perm.get("domain") or ""),
                )
                live_by_principal[key] = perm

            for entry in params.get("add") or []:
                key = _principal_key(
                    entry["type"],
                    email=entry.get("email", ""),
                    domain=entry.get("domain", ""),
                )
                existing = live_by_principal.get(key)
                if existing:
                    existing_role = str(existing.get("role") or "")
                    existing_id = str(existing.get("id") or "")
                    principal_label = _format_principal(
                        entry["type"],
                        email=entry.get("email", ""),
                        domain=entry.get("domain", ""),
                        allow_file_discovery=entry.get("allow_file_discovery"),
                    )
                    if existing_role == "owner":
                        raise ValueError(
                            f"{principal_label} is already the owner of '{file_name}'."
                        )
                    if existing_role == entry["role"]:
                        raise ValueError(
                            f"{principal_label} already has role '{entry['role']}' on "
                            f"'{file_name}' (permission_id={existing_id})."
                        )
                    raise ValueError(
                        f"{principal_label} already has access to '{file_name}' with role "
                        f"'{existing_role}' (permission_id={existing_id}). Use 'update' "
                        f"with permission_id='{existing_id}' to change their role to "
                        f"'{entry['role']}'."
                    )

            for entry in params.get("update") or []:
                pid = entry["permission_id"]
                existing = live_by_id.get(pid)
                if not existing:
                    raise ValueError(
                        f"Permission '{pid}' not found on '{file_name}'. Read "
                        f"/drive/v3/files/{file_id}/permissions first to get current "
                        "permission IDs."
                    )
                existing_role = str(existing.get("role") or "")
                if existing_role == "owner":
                    raise ValueError(
                        f"Cannot modify owner permission '{pid}'; ownership changes must "
                        "be made directly in Google Drive."
                    )
                if existing_role == entry["role"]:
                    principal_label = _format_principal(
                        str(existing.get("type") or ""),
                        email=str(existing.get("emailAddress") or ""),
                        domain=str(existing.get("domain") or ""),
                        display_name=str(existing.get("displayName") or ""),
                        allow_file_discovery=existing.get("allowFileDiscovery"),
                    )
                    raise ValueError(
                        f"Permission '{pid}' ({principal_label}) already has role "
                        f"'{entry['role']}'."
                    )
                referenced_perms[pid] = existing

            for pid in params.get("remove") or []:
                existing = live_by_id.get(pid)
                if not existing:
                    raise ValueError(
                        f"Permission '{pid}' not found on '{file_name}'. Read "
                        f"/drive/v3/files/{file_id}/permissions first to get current "
                        "permission IDs."
                    )
                if str(existing.get("role") or "") == "owner":
                    raise ValueError(
                        f"Cannot remove owner permission '{pid}'; ownership changes must "
                        "be made directly in Google Drive."
                    )
                referenced_perms[pid] = existing

        # Reject settings-only no-ops when the live values already match.
        has_perm_ops = bool(
            params.get("add") or params.get("update") or params.get("remove")
        )
        if not has_perm_ops:
            copy_val = params.get("copy_requires_writer_permission")
            writers_val = params.get("writers_can_share")
            copy_same = (
                copy_val is None
                or file_meta.get("copyRequiresWriterPermission") is copy_val
            )
            writers_same = (
                writers_val is None
                or file_meta.get("writersCanShare") is writers_val
            )
            if copy_same and writers_same:
                raise ValueError(
                    f"No changes to apply: '{file_name}' already has the requested "
                    "sharing settings."
                )

        snapshot = {
            "file_name": str(file_meta.get("name") or ""),
            "mime_type": str(file_meta.get("mimeType") or ""),
            "web_view_link": str(file_meta.get("webViewLink") or ""),
            "copy_requires_writer_permission": file_meta.get("copyRequiresWriterPermission"),
            "writers_can_share": file_meta.get("writersCanShare"),
            "permissions_by_id": {
                pid: {
                    "type": str(p.get("type") or ""),
                    "role": str(p.get("role") or ""),
                    "email": str(p.get("emailAddress") or ""),
                    "domain": str(p.get("domain") or ""),
                    "display_name": str(p.get("displayName") or ""),
                    "allow_file_discovery": p.get("allowFileDiscovery"),
                }
                for pid, p in referenced_perms.items()
            },
        }
        return {**params, "current_sharing": snapshot}

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        snapshot = params.get("current_sharing")
        if not isinstance(snapshot, dict):
            snapshot = {}

        file_name = str(snapshot.get("file_name") or "").strip()
        mime_type = str(snapshot.get("mime_type") or "").strip()
        kind = _MIME_TYPE_LABELS.get(mime_type, "")
        if file_name and kind:
            file_value = f"{file_name} ({kind})"
        elif file_name:
            file_value = file_name
        else:
            file_value = str(params.get("file_id") or "")

        fields: list[dict] = [{"key": "File", "value": file_value}]
        perms_by_id = snapshot.get("permissions_by_id")
        if not isinstance(perms_by_id, dict):
            perms_by_id = {}

        add_entries = params.get("add") or []
        has_user_or_group = False
        for idx, entry in enumerate(add_entries, start=1):
            if not isinstance(entry, dict):
                continue
            perm_type = str(entry.get("type") or "")
            if perm_type in ("user", "group"):
                has_user_or_group = True
            principal = _format_principal(
                perm_type,
                email=str(entry.get("email") or ""),
                domain=str(entry.get("domain") or ""),
                allow_file_discovery=entry.get("allow_file_discovery"),
            )
            role = _format_role(str(entry.get("role") or ""))
            key = "Add access" if len(add_entries) == 1 else f"Add access {idx}"
            fields.append({"key": key, "value": f"{principal} — {role}"})

        update_entries = params.get("update") or []
        for idx, entry in enumerate(update_entries, start=1):
            if not isinstance(entry, dict):
                continue
            pid = str(entry.get("permission_id") or "")
            new_role = _format_role(str(entry.get("role") or ""))
            live = perms_by_id.get(pid)
            if isinstance(live, dict):
                principal = _format_principal(
                    str(live.get("type") or ""),
                    email=str(live.get("email") or ""),
                    domain=str(live.get("domain") or ""),
                    display_name=str(live.get("display_name") or ""),
                    allow_file_discovery=live.get("allow_file_discovery"),
                )
                old_role = _format_role(str(live.get("role") or ""))
                value = f"{principal}: {old_role} → {new_role}"
            else:
                value = f"{pid} → {new_role}"
            key = "Change role" if len(update_entries) == 1 else f"Change role {idx}"
            fields.append({"key": key, "value": value})

        remove_entries = params.get("remove") or []
        for idx, pid in enumerate(remove_entries, start=1):
            pid_str = str(pid)
            live = perms_by_id.get(pid_str)
            if isinstance(live, dict):
                principal = _format_principal(
                    str(live.get("type") or ""),
                    email=str(live.get("email") or ""),
                    domain=str(live.get("domain") or ""),
                    display_name=str(live.get("display_name") or ""),
                    allow_file_discovery=live.get("allow_file_discovery"),
                )
                old_role = _format_role(str(live.get("role") or ""))
                value = f"{principal} ({old_role})"
            else:
                value = pid_str
            key = "Remove access" if len(remove_entries) == 1 else f"Remove access {idx}"
            fields.append({"key": key, "value": value})

        if has_user_or_group:
            send_notif = params.get("send_notification_email", True)
            if send_notif:
                msg = params.get("email_message")
                if msg:
                    fields.append({"key": "Notify", "value": f'Send email — "{msg}"'})
                else:
                    fields.append({"key": "Notify", "value": "Send email"})
            else:
                fields.append({"key": "Notify", "value": "No (silent)"})

        copy_flag = params.get("copy_requires_writer_permission")
        if copy_flag is not None:
            new_label = "Disabled" if copy_flag else "Allowed"
            old_flag = snapshot.get("copy_requires_writer_permission")
            if isinstance(old_flag, bool) and old_flag != copy_flag:
                old_label = "Disabled" if old_flag else "Allowed"
                fields.append({
                    "key": "Viewer download/copy/print",
                    "value": f"{old_label} → {new_label}",
                })
            else:
                fields.append({"key": "Viewer download/copy/print", "value": new_label})

        writers_flag = params.get("writers_can_share")
        if writers_flag is not None:
            new_label = "Allowed" if writers_flag else "Disabled"
            old_flag = snapshot.get("writers_can_share")
            if isinstance(old_flag, bool) and old_flag != writers_flag:
                old_label = "Allowed" if old_flag else "Disabled"
                fields.append({
                    "key": "Editors can share",
                    "value": f"{old_label} → {new_label}",
                })
            else:
                fields.append({"key": "Editors can share", "value": new_label})

        return fields

    async def _drive_call(
        self,
        client: httpx.AsyncClient,
        user: dict,
        method: str,
        url: str,
        *,
        json_body: dict | None = None,
    ) -> dict | None:
        try:
            kwargs: dict = {}
            if json_body is not None:
                kwargs["json"] = json_body
            response = await make_authenticated_request(
                client, user, method, url, **kwargs,
            )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_drive_sharing_reauth_message()) from exc
            raise

        if _is_scope_error(response):
            raise RuntimeError(_drive_sharing_reauth_message())

        if response.status_code >= 400:
            raise RuntimeError(
                f"Google Drive API error: {_extract_google_api_error(response)}"
            )

        if response.status_code == 204 or getattr(response, "content", None) == b"":
            return None
        return response.json()

    async def execute(
        self,
        params: dict,
        user: dict,
        *,
        conversation_id: str | None = None,
        project_id: str | None = None,
    ) -> dict:
        require_google_scope(user, _DRIVE_SCOPE, _drive_sharing_reauth_message())

        file_id = params["file_id"]
        quoted_id = quote(file_id, safe="")
        snapshot = params.get("current_sharing")
        if not isinstance(snapshot, dict):
            snapshot = {}
        file_name = str(snapshot.get("file_name") or "")
        file_url = (
            str(snapshot.get("web_view_link") or "")
            or f"https://drive.google.com/file/d/{file_id}/view"
        )

        added: list[dict] = []
        updated: list[dict] = []
        removed: list[str] = []
        settings_updated: dict = {}

        send_notif = params.get("send_notification_email", True)
        email_message = params.get("email_message")

        async with httpx.AsyncClient(timeout=60.0) as client:
            # 1. Grant new permissions
            for entry in params.get("add") or []:
                perm_type = entry["type"]
                body: dict = {"type": perm_type, "role": entry["role"]}
                query: dict[str, str] = {
                    "supportsAllDrives": "true",
                    "fields": _PERMISSION_FIELDS,
                }
                if perm_type in ("user", "group"):
                    body["emailAddress"] = entry["email"]
                    query["sendNotificationEmail"] = "true" if send_notif else "false"
                    if send_notif and email_message:
                        query["emailMessage"] = email_message
                elif perm_type == "domain":
                    body["domain"] = entry["domain"]
                    if "allow_file_discovery" in entry:
                        body["allowFileDiscovery"] = entry["allow_file_discovery"]
                else:  # anyone
                    body["allowFileDiscovery"] = bool(entry.get("allow_file_discovery", False))

                url = f"{DRIVE_API_BASE}/files/{quoted_id}/permissions?{urlencode(query)}"
                try:
                    payload = await self._drive_call(client, user, "POST", url, json_body=body)
                except RuntimeError as exc:
                    completed = _format_completed_summary(added, updated, removed, settings_updated)
                    if completed:
                        raise RuntimeError(
                            f"{exc} Partial changes were already applied ({completed}); "
                            "propose a new request with only the remaining changes."
                        ) from exc
                    raise

                payload = payload or {}
                added.append({
                    "permission_id": payload.get("id", ""),
                    "type": payload.get("type", perm_type),
                    "role": payload.get("role", entry["role"]),
                    **({"email": payload.get("emailAddress", entry["email"])}
                       if perm_type in ("user", "group") else {}),
                    **({"domain": payload.get("domain", entry["domain"])}
                       if perm_type == "domain" else {}),
                    **({"allow_file_discovery": payload.get(
                        "allowFileDiscovery", entry.get("allow_file_discovery"),
                    )} if perm_type in ("domain", "anyone")
                       and "allow_file_discovery" in entry else {}),
                })

            # 2. Update existing permissions
            for entry in params.get("update") or []:
                pid = entry["permission_id"]
                quoted_pid = quote(pid, safe="")
                url = (
                    f"{DRIVE_API_BASE}/files/{quoted_id}/permissions/{quoted_pid}"
                    f"?supportsAllDrives=true&fields={_PERMISSION_FIELDS}"
                )
                try:
                    payload = await self._drive_call(
                        client, user, "PATCH", url, json_body={"role": entry["role"]},
                    )
                except RuntimeError as exc:
                    completed = _format_completed_summary(added, updated, removed, settings_updated)
                    if completed:
                        raise RuntimeError(
                            f"{exc} Partial changes were already applied ({completed}); "
                            "propose a new request with only the remaining changes."
                        ) from exc
                    raise

                payload = payload or {}
                updated.append({
                    "permission_id": payload.get("id", pid),
                    "type": payload.get("type", ""),
                    "role": payload.get("role", entry["role"]),
                    **({"email": payload["emailAddress"]} if payload.get("emailAddress") else {}),
                    **({"domain": payload["domain"]} if payload.get("domain") else {}),
                })

            # 3. Remove existing permissions
            for pid in params.get("remove") or []:
                quoted_pid = quote(pid, safe="")
                url = (
                    f"{DRIVE_API_BASE}/files/{quoted_id}/permissions/{quoted_pid}"
                    "?supportsAllDrives=true"
                )
                try:
                    await self._drive_call(client, user, "DELETE", url)
                except RuntimeError as exc:
                    completed = _format_completed_summary(added, updated, removed, settings_updated)
                    if completed:
                        raise RuntimeError(
                            f"{exc} Partial changes were already applied ({completed}); "
                            "propose a new request with only the remaining changes."
                        ) from exc
                    raise
                removed.append(pid)

            # 4. File-level sharing flags
            patch_body: dict = {}
            if params.get("copy_requires_writer_permission") is not None:
                patch_body["copyRequiresWriterPermission"] = params[
                    "copy_requires_writer_permission"
                ]
            if params.get("writers_can_share") is not None:
                patch_body["writersCanShare"] = params["writers_can_share"]

            if patch_body:
                url = (
                    f"{DRIVE_API_BASE}/files/{quoted_id}"
                    "?supportsAllDrives=true"
                    "&fields=id,name,webViewLink,copyRequiresWriterPermission,writersCanShare"
                )
                try:
                    payload = await self._drive_call(
                        client, user, "PATCH", url, json_body=patch_body,
                    )
                except RuntimeError as exc:
                    completed = _format_completed_summary(added, updated, removed, settings_updated)
                    if completed:
                        raise RuntimeError(
                            f"{exc} Partial changes were already applied ({completed}); "
                            "propose a new request with only the remaining changes."
                        ) from exc
                    raise

                payload = payload or {}
                if payload.get("name"):
                    file_name = str(payload["name"])
                if payload.get("webViewLink"):
                    file_url = str(payload["webViewLink"])
                if "copyRequiresWriterPermission" in patch_body:
                    settings_updated["copy_requires_writer_permission"] = payload.get(
                        "copyRequiresWriterPermission",
                        patch_body["copyRequiresWriterPermission"],
                    )
                if "writersCanShare" in patch_body:
                    settings_updated["writers_can_share"] = payload.get(
                        "writersCanShare",
                        patch_body["writersCanShare"],
                    )

        return {
            "success": True,
            "file_id": file_id,
            "file_name": file_name,
            "url": file_url,
            "added": added,
            "updated": updated,
            "removed": removed,
            "settings_updated": settings_updated,
        }
