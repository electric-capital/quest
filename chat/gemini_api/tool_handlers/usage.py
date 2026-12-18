"""User-scoped self-usage statistics and action-request history handlers.

Every handler binds ``user_id`` strictly from the authenticated tool-dispatch
context (never from tool arguments), runs DuckDB reads inside
``asyncio.to_thread`` on a per-call cursor, and shapes action-request payloads
so counting/auditing workflows (e.g. Drive uploads, file renames, sends) stay
fast and bounded.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import os
from typing import Any, Optional

from analytics.backfill import (
    SKILL_READS_BACKFILL,
    TOOL_CALLS_BACKFILL,
    USER_MESSAGES_BACKFILL,
)
from analytics.reports import (
    TOOL_CALL_GROUP_BY_CHOICES,
    query_backfill,
    query_user_activity_summary,
    query_user_tool_calls_grouped,
)
from analytics.store import get_store as get_analytics_store
from db.action_request_store import (
    query_action_requests_for_user,
    summarize_action_requests_for_user,
)
from db.conversation_store import (
    get_conversations_meta,
    summarize_conversations_for_user,
)
from db.models import ActionRequestStatus
from db.project_store import list_projects
from db.routine_store import get_routine_labels
from db.skill_store import get_accessible_skills_by_ids


_VALID_ACTION_REQUEST_STATUSES = frozenset(s.value for s in ActionRequestStatus)
_DEFAULT_ACTION_REQUEST_LIMIT = 50
_MAX_ACTION_REQUEST_LIMIT = 100
_MAX_ACTION_REQUEST_DETAIL_LIMIT = 25
_DEFAULT_TOOL_CALL_LIMIT = 100
_MAX_TOOL_CALL_LIMIT = 500
_REASONING_SUMMARY_MAX_CHARS = 300
_DETAIL_STR_MAX_CHARS = 2000
_DETAIL_LIST_MAX_ITEMS = 50
_DETAIL_MAX_DEPTH = 4

# Keys that frequently hold large text/row blobs and are omitted from generic
# compact summaries (still accessible via include_details=True with truncation).
_BULKY_SUMMARY_KEYS = frozenset({
    "content",
    "body",
    "body_md",
    "html",
    "message",
    "old_string",
    "new_string",
    "content_diff",
    "edits",
    "rows",
    "updates",
    "prompt",
    "current_event",
    "current_sharing",
    "organize_context",
    "copy_context",
    "comment_context",
    "thread_context",
    "files_preview",
})


def _parse_bound(raw: Any, *, is_end: bool, field_name: str) -> Optional[datetime]:
    """Parse an optional UTC date ('YYYY-MM-DD') or ISO-8601 timestamp into
    naive UTC.

    A bare date for ``end_date`` is inclusive of that whole UTC day, so it
    advances by one day to form a half-open ``[start_dt, end_dt)`` bound.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be an ISO date or timestamp string.")
    text = raw.strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            parsed_date = date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(
                f"Invalid {field_name} {raw!r}; expected YYYY-MM-DD or ISO-8601 timestamp."
            ) from exc
        dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day)
        if is_end:
            dt = dt + timedelta(days=1)
        return dt

    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(
            f"Invalid {field_name} {raw!r}; expected YYYY-MM-DD or ISO-8601 timestamp."
        ) from exc
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _parse_date_window(
    start_date: Any, end_date: Any,
) -> tuple[Optional[datetime], Optional[datetime]]:
    start_dt = _parse_bound(start_date, is_end=False, field_name="start_date")
    end_dt = _parse_bound(end_date, is_end=True, field_name="end_date")
    if start_dt is not None and end_dt is not None and start_dt >= end_dt:
        raise ValueError("start_date must be before end_date.")
    return start_dt, end_dt


def _parse_ar_cursor(cursor: Any) -> Optional[tuple[datetime, int]]:
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor.strip():
        raise ValueError("cursor must be a non-empty string returned by a previous call.")
    ts_part, sep, id_part = cursor.strip().partition("|")
    if not sep or not id_part:
        raise ValueError("Malformed cursor; pass next_cursor verbatim.")
    try:
        dt = datetime.fromisoformat(ts_part)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        req_id = int(id_part)
    except ValueError as exc:
        raise ValueError("Malformed cursor; pass next_cursor verbatim.") from exc
    return dt, req_id


def _clean_optional_str(value: Any, field_name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    stripped = value.strip()
    return stripped or None


def _coerce_int(
    value: Any, *, default: int, minimum: int, maximum: int, field_name: str,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer.")
    if value < minimum or value > maximum:
        raise ValueError(f"{field_name} must be between {minimum} and {maximum}.")
    return value


def _truncate_str(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len] + "...[truncated]"


def _truncate_payload(value: Any, *, depth: int = 0) -> Any:
    """Safely cap nested dict/list/string payloads for ``include_details=True``."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _truncate_str(value, _DETAIL_STR_MAX_CHARS)
    if depth >= _DETAIL_MAX_DEPTH:
        return "...[max depth]"
    if isinstance(value, list):
        out = [_truncate_payload(v, depth=depth + 1) for v in value[:_DETAIL_LIST_MAX_ITEMS]]
        if len(value) > _DETAIL_LIST_MAX_ITEMS:
            out.append(f"...[{len(value) - _DETAIL_LIST_MAX_ITEMS} more items]")
        return out
    if isinstance(value, dict):
        return {
            str(k): _truncate_payload(v, depth=depth + 1)
            for k, v in value.items()
        }
    return _truncate_str(str(value), _DETAIL_STR_MAX_CHARS)


def _summarize_upload_to_drive(params: dict, result: Optional[dict]) -> dict:
    raw_files = params.get("files")
    if isinstance(raw_files, list) and raw_files:
        entries = [e for e in raw_files if isinstance(e, dict)]
    elif params.get("path"):
        entry = {"path": params["path"]}
        if params.get("filename"):
            entry["filename"] = params["filename"]
        if params.get("convert_to"):
            entry["convert_to"] = params["convert_to"]
        entries = [entry]
    else:
        entries = []

    uploaded_list: list[dict] = []
    if isinstance(result, dict):
        if isinstance(result.get("files"), list):
            uploaded_list = [f for f in result["files"] if isinstance(f, dict)]
        elif result.get("file_id"):
            uploaded_list = [{
                "file_id": result.get("file_id"),
                "name": result.get("name"),
                "url": result.get("url"),
            }]

    files_summary: list[dict] = []
    for idx, entry in enumerate(entries):
        path = entry.get("path")
        target_name = entry.get("filename") or (os.path.basename(path) if isinstance(path, str) else None)
        item: dict[str, Any] = {
            "path": path,
            "target_name": target_name,
        }
        if entry.get("convert_to"):
            item["convert_to"] = entry["convert_to"]
        if idx < len(uploaded_list):
            up = uploaded_list[idx]
            if up.get("name"):
                item["uploaded_name"] = up["name"]
            if up.get("file_id"):
                item["file_id"] = up["file_id"]
            if up.get("url"):
                item["url"] = up["url"]
        files_summary.append(item)

    folder_id = (
        (result.get("folder_id") if isinstance(result, dict) else None)
        or params.get("folder_id")
    )
    folder_name = (
        (result.get("folder_name") if isinstance(result, dict) else None)
        or params.get("folder_name")
        or params.get("new_folder_name")
    )
    summary: dict[str, Any] = {
        "file_count": len(entries),
        "uploaded_count": len(uploaded_list) if uploaded_list else 0,
        "folder_id": folder_id,
        "folder_name": folder_name,
        "files": files_summary,
    }
    if params.get("new_folder_name"):
        summary["created_folder"] = True
    return summary


def _summarize_organize_drive_files(params: dict, result: Optional[dict]) -> dict:
    raw_ops = params.get("operations")
    ops = [o for o in raw_ops if isinstance(o, dict)] if isinstance(raw_ops, list) else []
    ctx = params.get("organize_context")
    ctx_by_id = {}
    if isinstance(ctx, list):
        for entry in ctx:
            if isinstance(entry, dict) and entry.get("file_id"):
                ctx_by_id[entry["file_id"]] = entry

    items = []
    for op in ops:
        fid = op.get("file_id")
        item: dict[str, Any] = {"file_id": fid}
        ctx_entry = ctx_by_id.get(fid)
        if isinstance(ctx_entry, dict) and ctx_entry.get("current_name"):
            item["current_name"] = ctx_entry["current_name"]
        for key in ("name", "move_to_folder_id", "trashed"):
            if key in op and op[key] is not None:
                item[key] = op[key]
        items.append(item)
    return {
        "operation_count": len(ops),
        "operations": items,
        "success": bool(result.get("success")) if isinstance(result, dict) else None,
    }


def _summarize_action_request(req: dict) -> dict:
    """Build a compact, type-aware summary of one action request row."""
    req_type = req.get("request_type", "")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}
    result = req.get("result") if isinstance(req.get("result"), dict) else None

    if req_type == "upload_to_drive":
        return _summarize_upload_to_drive(params, result)

    if req_type == "organize_drive_files":
        return _summarize_organize_drive_files(params, result)

    if req_type == "create_drive_folder":
        return {
            "name": params.get("name"),
            "parent_folder_id": params.get("parent_folder_id"),
            "folder_id": result.get("folder_id") if result else None,
            "url": result.get("url") if result else None,
        }

    if req_type == "copy_drive_file":
        return {
            "source_file_id": params.get("file_id"),
            "name": (result.get("name") if result else None) or params.get("name"),
            "folder_id": (result.get("folder_id") if result else None) or params.get("folder_id"),
            "folder_name": (result.get("folder_name") if result else None) or params.get("folder_name") or params.get("new_folder_name"),
            "file_id": result.get("file_id") if result else None,
            "url": result.get("url") if result else None,
        }

    if req_type in ("send_gmail_message", "forward_gmail_message"):
        attachments = params.get("attachments")
        return {
            "to": params.get("to"),
            "cc": params.get("cc"),
            "subject": params.get("subject"),
            "attachment_count": len(attachments) if isinstance(attachments, list) else 0,
            "message_id": result.get("message_id") if result else None,
        }

    if req_type in ("send_slack_message", "send_slack_dm"):
        return {
            "channel_id": params.get("channel_id") or params.get("user_id"),
            "channel_name": params.get("channel_name"),
            "thread_ts": params.get("thread_ts"),
        }

    if req_type == "send_telegram_message":
        return {
            "dialog_id": params.get("dialog_id"),
            "dialog_name": params.get("dialog_name"),
        }

    if req_type in (
        "create_calendar_invite",
        "edit_calendar_event",
        "respond_to_calendar_event",
        "delete_calendar_event",
    ):
        attendees = params.get("attendees")
        return {
            "summary": params.get("summary") or (
                params.get("current_event", {}).get("summary")
                if isinstance(params.get("current_event"), dict) else None
            ),
            "calendar_name": params.get("calendar_name"),
            "start": params.get("start"),
            "end": params.get("end"),
            "attendee_count": len(attendees) if isinstance(attendees, list) else None,
            "response_status": params.get("response_status"),
        }

    # Generic compact fallback: shallow non-bulky params + basic result metadata.
    compact_params: dict[str, Any] = {}
    for k, v in params.items():
        if k in _BULKY_SUMMARY_KEYS:
            continue
        if isinstance(v, str):
            compact_params[k] = _truncate_str(v, 200)
        elif isinstance(v, (bool, int, float)) or v is None:
            compact_params[k] = v
        elif isinstance(v, list):
            compact_params[f"{k}_count"] = len(v)
    out: dict[str, Any] = {"params": compact_params}
    if result is not None:
        compact_result = {}
        for k, v in result.items():
            if k in _BULKY_SUMMARY_KEYS:
                continue
            if isinstance(v, (bool, int, float)) or v is None:
                compact_result[k] = v
            elif isinstance(v, str):
                compact_result[k] = _truncate_str(v, 200)
            elif isinstance(v, list):
                compact_result[f"{k}_count"] = len(v)
        if compact_result:
            out["result"] = compact_result
    return out


def _query_duckdb_summary_sync(
    user_id: int,
    start_dt: Optional[datetime],
    end_dt: Optional[datetime],
    project_id: Optional[str],
    routine_id: Optional[str],
) -> Optional[dict]:
    store = get_analytics_store()
    if store is None:
        return None
    with closing(store.cursor()) as cur:
        data = query_user_activity_summary(
            cur,
            user_id,
            start_dt=start_dt,
            end_dt=end_dt,
            project_id=project_id,
            routine_id=routine_id,
        )
        data["backfill"] = {
            "tool_calls": query_backfill(cur, TOOL_CALLS_BACKFILL),
            "skill_loads": query_backfill(cur, SKILL_READS_BACKFILL),
            "user_messages": query_backfill(cur, USER_MESSAGES_BACKFILL),
        }
        return data


def _query_duckdb_tool_calls_sync(
    user_id: int,
    start_dt: Optional[datetime],
    end_dt: Optional[datetime],
    tool_name: Optional[str],
    service: Optional[str],
    project_id: Optional[str],
    routine_id: Optional[str],
    group_by: str,
    limit: int,
) -> Optional[dict]:
    store = get_analytics_store()
    if store is None:
        return None
    with closing(store.cursor()) as cur:
        data = query_user_tool_calls_grouped(
            cur,
            user_id,
            start_dt=start_dt,
            end_dt=end_dt,
            tool_name=tool_name,
            service=service,
            project_id=project_id,
            routine_id=routine_id,
            group_by=group_by,
            limit=limit,
        )
        data["backfill"] = query_backfill(cur, TOOL_CALLS_BACKFILL)
        return data


async def _handle_get_my_usage_summary(
    user_id: int,
    *,
    start_date: Any = None,
    end_date: Any = None,
    project_id: Any = None,
    routine_id: Any = None,
) -> str:
    """Summarize ``user_id``'s own Quest usage across SQLite and DuckDB."""
    try:
        start_dt, end_dt = _parse_date_window(start_date, end_date)
        proj_id = _clean_optional_str(project_id, "project_id")
        rout_id = _clean_optional_str(routine_id, "routine_id")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})

    duckdb_data, conv_summary, ar_summary = await asyncio.gather(
        asyncio.to_thread(
            _query_duckdb_summary_sync,
            user_id, start_dt, end_dt, proj_id, rout_id,
        ),
        summarize_conversations_for_user(
            user_id,
            start_dt=start_dt,
            end_dt=end_dt,
            project_id=proj_id,
            routine_id=rout_id,
        ),
        summarize_action_requests_for_user(
            user_id,
            start_dt=start_dt,
            end_dt=end_dt,
            project_id=proj_id,
            routine_id=rout_id,
        ),
    )

    # Resolve labels for top_skills strictly within what this user can access
    # plus hardcoded system:* catalog names.
    if duckdb_data is not None:
        top_skills = duckdb_data["skills"]["top_skills"]
        db_skill_ids = [
            s["skill_id"] for s in top_skills
            if not str(s["skill_id"]).startswith("system:")
        ]
        accessible_map: dict[str, dict] = {}
        if db_skill_ids:
            accessible = await get_accessible_skills_by_ids(user_id, db_skill_ids)
            accessible_map = {s["id"]: s for s in accessible}
        from chat.system_skills.catalog import CATALOG

        for entry in top_skills:
            sid = entry["skill_id"]
            if sid.startswith("system:"):
                skill_obj = CATALOG.get(sid)
                entry["name"] = skill_obj.name if skill_obj else sid
                entry["kind"] = "system"
            elif sid in accessible_map:
                entry["name"] = accessible_map[sid]["name"]
                entry["kind"] = accessible_map[sid]["visibility"]
            else:
                entry["name"] = sid
                entry["kind"] = "unavailable_or_deleted"

    # Roll up action requests by request_type as well as per-status breakdown.
    ar_total = sum(r["count"] for r in ar_summary)
    ar_executed = sum(r["count"] for r in ar_summary if r["status"] == ActionRequestStatus.EXECUTED.value)

    payload: dict[str, Any] = {
        "period": {
            "start_utc": start_dt.isoformat() if start_dt else None,
            "end_utc_exclusive": end_dt.isoformat() if end_dt else None,
            "project_id": proj_id,
            "routine_id": rout_id,
        },
        "analytics_available": duckdb_data is not None,
        "conversations": conv_summary,
        "action_requests": {
            "total": ar_total,
            "executed": ar_executed,
            "by_type_and_status": ar_summary,
        },
    }
    if duckdb_data is not None:
        payload["messages"] = duckdb_data["messages"]
        payload["tool_calls"] = duckdb_data["tool_calls"]
        payload["skills"] = duckdb_data["skills"]
        payload["backfill"] = duckdb_data["backfill"]
    else:
        payload["messages"] = None
        payload["tool_calls"] = None
        payload["skills"] = None
        payload["note"] = (
            "Analytics ledger store is unavailable; conversation and "
            "action_request counts are still included."
        )
    return json.dumps(payload)


async def _handle_query_my_tool_calls(
    user_id: int,
    *,
    start_date: Any = None,
    end_date: Any = None,
    tool_name: Any = None,
    service: Any = None,
    project_id: Any = None,
    routine_id: Any = None,
    group_by: Any = "tool_service",
    limit: Any = _DEFAULT_TOOL_CALL_LIMIT,
) -> str:
    """Query grouped counts from DuckDB ``tool_calls`` strictly for ``user_id``."""
    try:
        start_dt, end_dt = _parse_date_window(start_date, end_date)
        t_name = _clean_optional_str(tool_name, "tool_name")
        svc = _clean_optional_str(service, "service")
        proj_id = _clean_optional_str(project_id, "project_id")
        rout_id = _clean_optional_str(routine_id, "routine_id")
        grp = (group_by if isinstance(group_by, str) and group_by.strip() else "tool_service").strip()
        if grp not in TOOL_CALL_GROUP_BY_CHOICES:
            raise ValueError(
                f"Invalid group_by {group_by!r}. Must be one of: "
                + ", ".join(TOOL_CALL_GROUP_BY_CHOICES)
                + "."
            )
        lim = _coerce_int(
            limit,
            default=_DEFAULT_TOOL_CALL_LIMIT,
            minimum=1,
            maximum=_MAX_TOOL_CALL_LIMIT,
            field_name="limit",
        )
    except ValueError as exc:
        return json.dumps({"error": str(exc)})

    data = await asyncio.to_thread(
        _query_duckdb_tool_calls_sync,
        user_id, start_dt, end_dt, t_name, svc, proj_id, rout_id, grp, lim,
    )
    if data is None:
        return json.dumps({
            "error": "analytics_unavailable",
            "message": "Quest's analytics ledger store is not open on this instance.",
        })

    # Attach user-scoped labels for project / routine / conversation groupings.
    groups = data["groups"]
    if grp == "project" and groups:
        projects = await list_projects(user_id, include_archived=True)
        proj_map = {p["id"]: p["name"] for p in projects}
        for g in groups:
            pid = g.get("project_id")
            g["project_name"] = proj_map.get(pid) if pid else None
    elif grp == "routine" and groups:
        rids = {g["routine_id"] for g in groups if g.get("routine_id")}
        labels = await get_routine_labels(rids, user_id=user_id) if rids else {}
        for g in groups:
            rid = g.get("routine_id")
            info = labels.get(rid) if rid else None
            g["routine_name"] = info["name"] if info else None
            g["project_name"] = info["project_name"] if info else None
    elif grp == "conversation" and groups:
        cids = [g["conversation_id"] for g in groups if g.get("conversation_id")]
        conv_meta = await get_conversations_meta(user_id, cids) if cids else {}
        projects = await list_projects(user_id, include_archived=True)
        proj_map = {p["id"]: p["name"] for p in projects}
        for g in groups:
            cid = g.get("conversation_id")
            meta = conv_meta.get(cid) if cid else None
            g["conversation_title"] = (
                (meta.get("custom_name") or meta.get("auto_title"))
                if meta else None
            )
            pid = g.get("project_id") or (meta.get("project_id") if meta else None)
            g["project_name"] = proj_map.get(pid) if pid else None

    data["filters"] = {
        "start_utc": start_dt.isoformat() if start_dt else None,
        "end_utc_exclusive": end_dt.isoformat() if end_dt else None,
        "tool_name": t_name,
        "service": svc,
        "project_id": proj_id,
        "routine_id": rout_id,
    }
    return json.dumps(data)


async def _handle_list_my_action_requests(
    user_id: int,
    *,
    request_type: Any = None,
    status: Any = None,
    start_date: Any = None,
    end_date: Any = None,
    project_id: Any = None,
    routine_id: Any = None,
    conversation_id: Any = None,
    include_details: Any = False,
    limit: Any = _DEFAULT_ACTION_REQUEST_LIMIT,
    cursor: Any = None,
) -> str:
    """List paged action requests strictly owned by ``user_id``."""
    try:
        start_dt, end_dt = _parse_date_window(start_date, end_date)
        req_type = _clean_optional_str(request_type, "request_type")
        stat = _clean_optional_str(status, "status")
        if stat is not None and stat not in _VALID_ACTION_REQUEST_STATUSES:
            raise ValueError(
                f"Invalid status {stat!r}. Must be one of: "
                + ", ".join(sorted(_VALID_ACTION_REQUEST_STATUSES))
                + "."
            )
        proj_id = _clean_optional_str(project_id, "project_id")
        rout_id = _clean_optional_str(routine_id, "routine_id")
        conv_id = _clean_optional_str(conversation_id, "conversation_id")
        details = bool(include_details) if isinstance(include_details, bool) else (
            isinstance(include_details, str) and include_details.lower() == "true"
        )
        max_lim = _MAX_ACTION_REQUEST_DETAIL_LIMIT if details else _MAX_ACTION_REQUEST_LIMIT
        default_lim = min(_DEFAULT_ACTION_REQUEST_LIMIT, max_lim)
        lim = _coerce_int(
            limit,
            default=default_lim,
            minimum=1,
            maximum=_MAX_ACTION_REQUEST_LIMIT,
            field_name="limit",
        )
        if details and lim > _MAX_ACTION_REQUEST_DETAIL_LIMIT:
            lim = _MAX_ACTION_REQUEST_DETAIL_LIMIT
        parsed_cursor = _parse_ar_cursor(cursor)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})

    rows, has_more = await query_action_requests_for_user(
        user_id,
        request_type=req_type,
        status=stat,
        start_dt=start_dt,
        end_dt=end_dt,
        project_id=proj_id,
        routine_id=rout_id,
        conversation_id=conv_id,
        limit=lim,
        cursor=parsed_cursor,
    )

    items: list[dict] = []
    for row in rows:
        reasoning = row.get("reasoning") or ""
        entry: dict[str, Any] = {
            "id": row["id"],
            "request_type": row["request_type"],
            "status": row["status"],
            "created_at": row["created_at"],
            "resolved_at": row["resolved_at"],
            "conversation_id": row["conversation_id"],
            "conversation_title": row.get("conversation_title"),
            "project_id": row.get("project_id"),
            "project_name": row.get("project_name"),
            "routine_id": row.get("routine_id"),
            "routine_name": row.get("routine_name"),
            "autoproject_id": row.get("autoproject_id"),
            "autoproject_title": row.get("autoproject_title"),
            "reasoning": (
                _truncate_str(reasoning, _DETAIL_STR_MAX_CHARS)
                if details else _truncate_str(reasoning, _REASONING_SUMMARY_MAX_CHARS)
            ),
            "summary": _summarize_action_request(row),
        }
        if details:
            entry["params"] = _truncate_payload(row.get("params"))
            entry["result"] = _truncate_payload(row.get("result"))
        items.append(entry)

    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        if last.get("created_at") is not None:
            next_cursor = f"{last['created_at']}|{last['id']}"

    return json.dumps({
        "action_requests": items,
        "count": len(items),
        "has_more": has_more,
        "next_cursor": next_cursor,
    })
