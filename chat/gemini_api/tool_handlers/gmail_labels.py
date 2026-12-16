"""Gmail label and inbox triage handlers (async httpx).

Covers:
- ``archive_gmail_message`` (1-100 messages in one batchModify call, plus
  optional Quest-managed ``add_labels``)
- ``unarchive_gmail_message`` (1-100 messages: restore INBOX, remove
  ``[Quest]/archived``)
- ``triage_gmail_messages`` (1-100 messages: mark read/unread and/or
  starred/unstarred via Gmail's ``UNREAD`` and ``STARRED`` system labels)
- ``list_gmail_quest_labels`` and ``modify_gmail_labels`` (user-configured
  ``[Quest]/<name>`` labels)

All Gmail API calls use async ``httpx.AsyncClient`` +
``make_authenticated_request`` so label/triage operations never block the
uvicorn event loop.
"""

from __future__ import annotations

import json
import logging

import httpx

from api.gmail.constants import GMAIL_API_BASE
from auth.google_credentials import (
    get_valid_service_credentials,
    make_authenticated_request,
)

logger = logging.getLogger(__name__)

# Per-request timeout for Gmail HTTP calls (matches api/gmail/simple_endpoints.py).
_GMAIL_HTTP_TIMEOUT = 30.0

# Hard cap on message IDs per batchModify tool call. Gmail's batchModify
# accepts up to 1000 ids; keep the tools bounded well below that.
_MAX_LABEL_MODIFY_MESSAGE_IDS = 100

# Per-user cache of the Gmail label ID for "[Quest]/archived".
# Cleared on server restart. Label IDs are stable once created.
_quest_archived_label_cache: dict[str, str] = {}

_QUEST_PARENT_LABEL_NAME = "[Quest]"
_QUEST_ARCHIVED_LABEL_NAME = "[Quest]/archived"

_INSUFFICIENT_SCOPE_ERROR = {
    "error": "insufficient_scope",
    "message": (
        "Gmail modify permission not granted. The user needs to "
        "disconnect and reconnect Google Services via Settings > "
        "Data Connections to grant the updated permissions."
    ),
}

_AUTH_REQUIRED_ERROR = {
    "error": "google_services_auth_required",
    "message": (
        "Google Services authorization required. Please connect Google "
        "Services via Settings > Data Connections."
    ),
}


class _GmailApiError(Exception):
    """Structured error raised by async Gmail label helpers."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


# ---------------------------------------------------------------------------
# Async Gmail REST helpers
# ---------------------------------------------------------------------------


async def _list_labels_async(client: httpx.AsyncClient, user: dict) -> list[dict]:
    """List all Gmail labels for ``user`` asynchronously."""
    url = f"{GMAIL_API_BASE}/users/me/labels"
    response = await make_authenticated_request(client, user, "GET", url)
    if not response.is_success:
        raise _GmailApiError(response.status_code, response.text or f"HTTP {response.status_code}")
    return (response.json() or {}).get("labels", [])


async def _find_or_create_label_async(
    client: httpx.AsyncClient,
    user: dict,
    label_name: str,
    labels: list[dict],
) -> tuple[str, bool]:
    """Find a label by name in ``labels`` or create it asynchronously.

    Returns ``(label_id, created_now)``. Handles 409 already-exists races by
    re-listing labels.
    """
    for label in labels:
        if label.get("name") == label_name:
            return label["id"], False

    url = f"{GMAIL_API_BASE}/users/me/labels"
    body = {
        "name": label_name,
        "labelListVisibility": "labelShow",
        "messageListVisibility": "show",
    }
    response = await make_authenticated_request(client, user, "POST", url, json=body)
    if response.is_success:
        return (response.json() or {})["id"], True

    if response.status_code == 409 or "already exists" in (response.text or "").lower():
        refreshed = await _list_labels_async(client, user)
        for label in refreshed:
            if label.get("name") == label_name:
                return label["id"], False

    raise _GmailApiError(response.status_code, response.text or f"HTTP {response.status_code}")


async def _ensure_quest_archived_label_async(
    client: httpx.AsyncClient,
    user: dict,
) -> str:
    """Get or create the '[Quest]/archived' Gmail label, returning its ID."""
    user_email = user["email"]
    cached = _quest_archived_label_cache.get(user_email)
    if cached:
        return cached

    labels = await _list_labels_async(client, user)
    _, parent_created = await _find_or_create_label_async(
        client, user, _QUEST_PARENT_LABEL_NAME, labels,
    )
    if parent_created:
        labels = await _list_labels_async(client, user)

    label_id, _ = await _find_or_create_label_async(
        client, user, _QUEST_ARCHIVED_LABEL_NAME, labels,
    )
    _quest_archived_label_cache[user_email] = label_id
    return label_id


async def _find_quest_archived_label_id_async(
    client: httpx.AsyncClient,
    user: dict,
) -> str | None:
    """Return the '[Quest]/archived' label ID if it exists (never creates it)."""
    user_email = user["email"]
    cached = _quest_archived_label_cache.get(user_email)
    if cached:
        return cached

    labels = await _list_labels_async(client, user)
    for label in labels:
        if label.get("name") == _QUEST_ARCHIVED_LABEL_NAME:
            label_id = label["id"]
            _quest_archived_label_cache[user_email] = label_id
            return label_id
    return None


async def _batch_modify_messages_async(
    client: httpx.AsyncClient,
    user: dict,
    ids: list[str],
    add_label_ids: list[str] | None = None,
    remove_label_ids: list[str] | None = None,
) -> httpx.Response:
    """Apply label additions/removals to 1-100 messages in one batchModify call."""
    url = f"{GMAIL_API_BASE}/users/me/messages/batchModify"
    body: dict = {"ids": ids}
    if add_label_ids:
        body["addLabelIds"] = add_label_ids
    if remove_label_ids:
        body["removeLabelIds"] = remove_label_ids
    return await make_authenticated_request(client, user, "POST", url, json=body)


def _normalize_message_ids(
    message_ids: list | None,
    *,
    single_message_id: str | None = None,
    allow_single_alias: bool = False,
) -> list[str] | str:
    """Validate and deduplicate 1-100 Gmail message IDs.

    Returns the deduplicated ID list or an error string.
    """
    if allow_single_alias:
        has_list = message_ids is not None
        has_single = single_message_id is not None and single_message_id != ""
        if has_list and has_single:
            return "Provide either message_ids or message_id, not both."
        if not has_list and has_single:
            if not isinstance(single_message_id, str) or not single_message_id.strip():
                return "message_id must be a non-empty Gmail message ID."
            return [single_message_id.strip()]
        if not has_list and not has_single:
            return "message_ids (or message_id) is required."

    if not isinstance(message_ids, list) or not message_ids:
        return "message_ids must be a non-empty list of Gmail message IDs."
    if len(message_ids) > _MAX_LABEL_MODIFY_MESSAGE_IDS:
        return (
            f"Too many message IDs ({len(message_ids)}). At most "
            f"{_MAX_LABEL_MODIFY_MESSAGE_IDS} per call; split into multiple calls."
        )
    ids: list[str] = []
    for item in message_ids:
        if not isinstance(item, str) or not item.strip():
            return "message_ids must contain non-empty string IDs."
        cleaned = item.strip()
        if cleaned not in ids:
            ids.append(cleaned)
    return ids


def _format_api_error_response(status_code: int, text: str, action: str) -> str:
    if status_code == 403 or "insufficient" in (text or "").lower():
        return json.dumps(_INSUFFICIENT_SCOPE_ERROR)
    if status_code == 404:
        return json.dumps({
            "error": "message_not_found",
            "message": (
                "One or more message IDs were not found; no labels were "
                "changed. Verify the IDs and retry."
            ),
        })
    return json.dumps({"error": f"Failed to {action}: {text or f'HTTP {status_code}'}"})


# ---------------------------------------------------------------------------
# Gmail archive / unarchive handlers
# ---------------------------------------------------------------------------


async def _handle_archive_gmail_message(
    user: dict,
    message_id: str | None = None,
    add_labels: list | None = None,
    message_ids: list | None = None,
) -> str:
    """Archive 1-100 Gmail messages by applying [Quest]/archived and removing INBOX.

    Accepts ``message_ids`` (1-100) or the single-message ``message_id`` alias.
    Optionally applies user-configured Quest labels (Settings > Gmail) in the
    same ``messages.batchModify`` call. If the modify call fails with HTTP 400
    due to a stale cached ``[Quest]/archived`` label ID, the cache is evicted
    and retried once.
    """
    from api.gmail.quest_labels import full_quest_label_name

    ids = _normalize_message_ids(
        message_ids, single_message_id=message_id, allow_single_alias=True,
    )
    if isinstance(ids, str):
        return json.dumps({"error": ids})

    add_labels = add_labels or []
    if not isinstance(add_labels, list):
        return json.dumps({"error": "add_labels must be a list of label names."})
    add_names: list[str] = []
    if add_labels:
        configured = await _get_fresh_configured_gmail_labels(user["email"])
        resolved = _resolve_quest_label_names(add_labels, configured, "add_labels")
        if isinstance(resolved, str):
            return json.dumps({"error": resolved})
        add_names = resolved

    credentials = await get_valid_service_credentials(user)
    if not credentials:
        return json.dumps(_AUTH_REQUIRED_ERROR)

    user_email = user["email"]

    async with httpx.AsyncClient(timeout=_GMAIL_HTTP_TIMEOUT) as client:
        for attempt in range(2):
            try:
                label_id = await _ensure_quest_archived_label_async(client, user)
            except _GmailApiError as e:
                if e.status_code == 403 or "insufficient" in e.message.lower():
                    return json.dumps(_INSUFFICIENT_SCOPE_ERROR)
                return json.dumps({"error": f"Failed to ensure [Quest]/archived label: {e.message}"})
            except Exception as e:
                return json.dumps({"error": f"Failed to ensure [Quest]/archived label: {e}"})

            extra_label_ids: list[str] = []
            if add_names:
                try:
                    labels = await _list_labels_async(client, user)
                    _, parent_created = await _find_or_create_label_async(
                        client, user, _QUEST_PARENT_LABEL_NAME, labels,
                    )
                    if parent_created:
                        labels = await _list_labels_async(client, user)
                    for name in add_names:
                        extra_id, _ = await _find_or_create_label_async(
                            client, user, full_quest_label_name(name), labels,
                        )
                        extra_label_ids.append(extra_id)
                except _GmailApiError as e:
                    if e.status_code == 403 or "insufficient" in e.message.lower():
                        return json.dumps(_INSUFFICIENT_SCOPE_ERROR)
                    return json.dumps({"error": f"Failed to resolve Quest labels: {e.message}"})
                except Exception as e:
                    return json.dumps({"error": f"Failed to resolve Quest labels: {e}"})

            try:
                response = await _batch_modify_messages_async(
                    client,
                    user,
                    ids,
                    add_label_ids=[label_id] + extra_label_ids,
                    remove_label_ids=["INBOX"],
                )
            except Exception as e:
                return json.dumps({"error": f"Failed to archive message(s): {e}"})

            if response.is_success:
                if len(ids) == 1:
                    success_message = (
                        f"Message {ids[0]} has been archived. "
                        f"The '[Quest]/archived' label has been applied and the message "
                        f"has been removed from the inbox."
                    )
                else:
                    success_message = (
                        f"Archived {len(ids)} message(s). "
                        f"The '[Quest]/archived' label has been applied and they "
                        f"have been removed from the inbox."
                    )
                if add_names:
                    applied = ", ".join(f"'{full_quest_label_name(n)}'" for n in add_names)
                    success_message += f" Also applied label(s): {applied}."
                result: dict = {
                    "status": "success",
                    "archived_count": len(ids),
                    "message_ids": ids,
                    "message": success_message,
                }
                if len(ids) == 1:
                    result["message_id"] = ids[0]
                if add_names:
                    result["added_labels"] = [full_quest_label_name(n) for n in add_names]
                return json.dumps(result)

            if attempt == 0 and response.status_code == 400:
                logger.warning(
                    "[archive_gmail_message] batchModify returned 400 (possibly stale label ID), "
                    "evicting cache and retrying. user=%s, count=%d, body=%s",
                    user_email, len(ids), response.text,
                )
                _quest_archived_label_cache.pop(user_email, None)
                continue

            return _format_api_error_response(
                response.status_code, response.text, "archive message(s)",
            )

    return json.dumps({"error": "Failed to archive message(s) after retry."})


async def _handle_unarchive_gmail_message(
    user: dict,
    message_ids: list | None = None,
    message_id: str | None = None,
) -> str:
    """Unarchive 1-100 Gmail messages: restore INBOX and remove [Quest]/archived."""
    ids = _normalize_message_ids(
        message_ids, single_message_id=message_id, allow_single_alias=True,
    )
    if isinstance(ids, str):
        return json.dumps({"error": ids})

    credentials = await get_valid_service_credentials(user)
    if not credentials:
        return json.dumps(_AUTH_REQUIRED_ERROR)

    user_email = user["email"]

    async with httpx.AsyncClient(timeout=_GMAIL_HTTP_TIMEOUT) as client:
        for attempt in range(2):
            try:
                archived_label_id = await _find_quest_archived_label_id_async(client, user)
            except _GmailApiError as e:
                if e.status_code == 403 or "insufficient" in e.message.lower():
                    return json.dumps(_INSUFFICIENT_SCOPE_ERROR)
                return json.dumps({"error": f"Failed to look up [Quest]/archived label: {e.message}"})
            except Exception as e:
                return json.dumps({"error": f"Failed to look up [Quest]/archived label: {e}"})

            remove_ids = [archived_label_id] if archived_label_id else None
            try:
                response = await _batch_modify_messages_async(
                    client,
                    user,
                    ids,
                    add_label_ids=["INBOX"],
                    remove_label_ids=remove_ids,
                )
            except Exception as e:
                return json.dumps({"error": f"Failed to unarchive message(s): {e}"})

            if response.is_success:
                if len(ids) == 1:
                    msg = f"Message {ids[0]} has been moved back to the inbox."
                else:
                    msg = f"Moved {len(ids)} message(s) back to the inbox."
                if archived_label_id:
                    msg += " Removed the '[Quest]/archived' label."
                result: dict = {
                    "status": "success",
                    "unarchived_count": len(ids),
                    "message_ids": ids,
                    "removed_archived_label": bool(archived_label_id),
                    "message": msg,
                }
                if len(ids) == 1:
                    result["message_id"] = ids[0]
                return json.dumps(result)

            if attempt == 0 and response.status_code == 400 and archived_label_id:
                logger.warning(
                    "[unarchive_gmail_message] batchModify returned 400 (possibly stale label ID), "
                    "evicting cache and retrying. user=%s, count=%d, body=%s",
                    user_email, len(ids), response.text,
                )
                _quest_archived_label_cache.pop(user_email, None)
                continue

            return _format_api_error_response(
                response.status_code, response.text, "unarchive message(s)",
            )

    return json.dumps({"error": "Failed to unarchive message(s) after retry."})


# ---------------------------------------------------------------------------
# Inbox triage handler (UNREAD / STARRED system labels only)
# ---------------------------------------------------------------------------


async def _handle_triage_gmail_messages(
    user: dict,
    message_ids: list,
    read=None,
    starred=None,
) -> str:
    """Toggle read/unread and/or starred/unstarred state on 1-100 Gmail messages.

    Only ever modifies Gmail's ``UNREAD`` and ``STARRED`` system labels; never
    touches ``INBOX``, ``TRASH``, ``SPAM``, or user/Quest labels.
    """
    ids = _normalize_message_ids(message_ids)
    if isinstance(ids, str):
        return json.dumps({"error": ids})

    if read is None and starred is None:
        return json.dumps({
            "error": "Provide at least one of 'read' (boolean) or 'starred' (boolean).",
        })
    if read is not None and not isinstance(read, bool):
        return json.dumps({"error": "'read' must be a boolean (true or false)."})
    if starred is not None and not isinstance(starred, bool):
        return json.dumps({"error": "'starred' must be a boolean (true or false)."})

    add_system: list[str] = []
    remove_system: list[str] = []
    changes: list[str] = []
    if read is True:
        remove_system.append("UNREAD")
        changes.append("marked read")
    elif read is False:
        add_system.append("UNREAD")
        changes.append("marked unread")

    if starred is True:
        add_system.append("STARRED")
        changes.append("starred")
    elif starred is False:
        remove_system.append("STARRED")
        changes.append("unstarred")

    credentials = await get_valid_service_credentials(user)
    if not credentials:
        return json.dumps(_AUTH_REQUIRED_ERROR)

    async with httpx.AsyncClient(timeout=_GMAIL_HTTP_TIMEOUT) as client:
        try:
            response = await _batch_modify_messages_async(
                client,
                user,
                ids,
                add_label_ids=add_system or None,
                remove_label_ids=remove_system or None,
            )
        except Exception as e:
            return json.dumps({"error": f"Failed to triage message(s): {e}"})

    if not response.is_success:
        return _format_api_error_response(
            response.status_code, response.text, "triage message(s)",
        )

    return json.dumps({
        "status": "success",
        "modified_count": len(ids),
        "message_ids": ids,
        "added_system_labels": add_system,
        "removed_system_labels": remove_system,
        "message": f"Updated {len(ids)} message(s): {', '.join(changes)}.",
    })


# ---------------------------------------------------------------------------
# Gmail Quest label handlers (user-configured labels via Settings > Gmail)
# ---------------------------------------------------------------------------


async def _get_fresh_configured_gmail_labels(user_email: str) -> list[str]:
    """Re-read the user's configured Quest label names from the DB.

    Read fresh (not from the per-turn user snapshot) so Settings edits made
    mid-conversation take effect on the next tool call.
    """
    from db.user_store import get_user_by_email
    from api.gmail.quest_labels import get_configured_gmail_labels

    fresh = await get_user_by_email(user_email)
    return get_configured_gmail_labels((fresh or {}).get("settings"))


async def _handle_list_gmail_quest_labels(user: dict) -> str:
    """List the Gmail labels Quest is allowed to add/remove on messages.

    Reads the user-configured label list (Settings > Gmail) and returns each
    name with its full Gmail label name. No Gmail API call is made -- this
    reflects configuration, not which labels currently exist in Gmail
    (missing ones are created on first use by modify_gmail_labels).
    """
    from api.gmail.quest_labels import full_quest_label_name

    names = await _get_fresh_configured_gmail_labels(user["email"])
    result: dict = {
        "labels": [
            {"name": name, "gmail_label": full_quest_label_name(name)}
            for name in names
        ],
        "archive_label": _QUEST_ARCHIVED_LABEL_NAME,
        "message": (
            "Labels listed here can be added/removed on messages via the "
            "modify_gmail_labels tool (pass the short 'name' values). "
            "Archiving via archive_gmail_message is always available."
        ),
    }
    if not names:
        result["message"] = (
            "No Quest-managed Gmail labels are configured. The user can add "
            "label names under Settings > Gmail. Archiving via "
            "archive_gmail_message is still available."
        )
    return json.dumps(result)


def _resolve_quest_label_names(
    requested: list, configured: list[str], param_name: str,
) -> list[str] | str:
    """Resolve requested label names against the configured list.

    Matching is case-insensitive; the configured casing wins. Returns the
    resolved canonical names, or an error string if any name is unknown or
    the list is malformed.
    """
    by_lower = {name.lower(): name for name in configured}
    resolved: list[str] = []
    for item in requested:
        if not isinstance(item, str) or not item.strip():
            return f"{param_name} must contain non-empty label name strings."
        name = item.strip()
        canonical = by_lower.get(name.lower())
        if canonical is None:
            allowed = ", ".join(f"'{n}'" for n in configured) or "(none configured)"
            return (
                f"Label '{name}' is not in the user's configured Quest label "
                f"list. Allowed labels: {allowed}. The user can change this "
                f"list under Settings > Gmail."
            )
        if canonical not in resolved:
            resolved.append(canonical)
    return resolved


async def _handle_modify_gmail_labels(
    user: dict,
    message_ids: list,
    add_labels: list,
    remove_labels: list,
) -> str:
    """Add/remove user-configured Quest labels on 1-100 Gmail messages.

    Only label names present in the user's configured list (Settings > Gmail)
    may be used; each maps to the nested Gmail label '[Quest]/<name>'. Labels
    being added are created in Gmail on demand (under the '[Quest]' parent);
    labels being removed that don't exist in Gmail are skipped as no-ops.
    All message IDs are modified in a single Gmail batchModify call.
    """
    from api.gmail.quest_labels import full_quest_label_name

    ids = _normalize_message_ids(message_ids)
    if isinstance(ids, str):
        return json.dumps({"error": ids})

    add_labels = add_labels or []
    remove_labels = remove_labels or []
    if not isinstance(add_labels, list) or not isinstance(remove_labels, list):
        return json.dumps({"error": "add_labels and remove_labels must be lists of label names."})
    if not add_labels and not remove_labels:
        return json.dumps({"error": "Provide at least one label in add_labels or remove_labels."})

    configured = await _get_fresh_configured_gmail_labels(user["email"])
    add_names = _resolve_quest_label_names(add_labels, configured, "add_labels")
    if isinstance(add_names, str):
        return json.dumps({"error": add_names})
    remove_names = _resolve_quest_label_names(remove_labels, configured, "remove_labels")
    if isinstance(remove_names, str):
        return json.dumps({"error": remove_names})
    overlap = set(n.lower() for n in add_names) & set(n.lower() for n in remove_names)
    if overlap:
        return json.dumps({"error": f"Labels cannot be both added and removed: {sorted(overlap)}."})

    credentials = await get_valid_service_credentials(user)
    if not credentials:
        return json.dumps(_AUTH_REQUIRED_ERROR)

    async with httpx.AsyncClient(timeout=_GMAIL_HTTP_TIMEOUT) as client:
        # Labels are listed fresh on every call (no per-user cache like the
        # archive handler): one extra round trip buys immunity to stale IDs
        # across an arbitrary user-configured label set.
        try:
            labels = await _list_labels_async(client, user)

            add_label_ids: list[str] = []
            if add_names:
                _, parent_created = await _find_or_create_label_async(
                    client, user, _QUEST_PARENT_LABEL_NAME, labels,
                )
                if parent_created:
                    labels = await _list_labels_async(client, user)
                for name in add_names:
                    label_id, _ = await _find_or_create_label_async(
                        client, user, full_quest_label_name(name), labels,
                    )
                    add_label_ids.append(label_id)

            remove_label_ids: list[str] = []
            skipped_remove: list[str] = []
            existing_by_name = {label.get("name"): label["id"] for label in labels}
            for name in remove_names:
                label_id = existing_by_name.get(full_quest_label_name(name))
                if label_id is None:
                    skipped_remove.append(name)
                else:
                    remove_label_ids.append(label_id)
        except _GmailApiError as e:
            if e.status_code == 403 or "insufficient" in e.message.lower():
                return json.dumps(_INSUFFICIENT_SCOPE_ERROR)
            return json.dumps({"error": f"Failed to resolve Gmail labels: {e.message}"})
        except Exception as e:
            return json.dumps({"error": f"Failed to resolve Gmail labels: {e}"})

        if not add_label_ids and not remove_label_ids:
            return json.dumps({
                "status": "success",
                "modified_count": 0,
                "skipped_remove_labels": skipped_remove,
                "message": "None of the requested remove-labels exist in Gmail; nothing to do.",
            })

        try:
            response = await _batch_modify_messages_async(
                client,
                user,
                ids,
                add_label_ids=add_label_ids or None,
                remove_label_ids=remove_label_ids or None,
            )
        except Exception as e:
            return json.dumps({"error": f"Failed to modify message labels: {e}"})

    if not response.is_success:
        return _format_api_error_response(
            response.status_code, response.text, "modify message labels",
        )

    result: dict = {
        "status": "success",
        "modified_count": len(ids),
        "added_labels": [full_quest_label_name(n) for n in add_names],
        "removed_labels": [full_quest_label_name(n) for n in remove_names if n not in skipped_remove],
        "message": f"Labels updated on {len(ids)} message(s).",
    }
    if skipped_remove:
        result["skipped_remove_labels"] = skipped_remove
        result["message"] += (
            " Some remove-labels did not exist in Gmail and were skipped: "
            + ", ".join(skipped_remove) + "."
        )
    return json.dumps(result)
