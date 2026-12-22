"""Admin operation endpoints."""

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from chat.auth import require_admin
from auth.config import COOKIE_NAME, is_password_login
from auth.session import get_user_from_cookie, set_impersonation_cookie, set_session_cookie
from chat.compaction import compaction_count
from chat.storage import ChatStorage
from db.autoproject_store import list_latest_active_autoprojects
from db.conversation_store import (
    get_conversations_with_users,
    group_conversation_ids_query,
    list_conversation_activity_rows,
    list_group_conversation_rows,
    list_latest_active_conversations,
)
from db.llm_call_store import (
    get_daily_usage_buckets,
    get_latest_context_tokens_for_conversations,
    get_most_expensive_conversations,
    get_usage_by_conversation_group,
    get_usage_by_model,
    get_usage_by_model_for_conversations,
    get_usage_by_provider,
    get_usage_by_user,
)
from db.doc_memory_store import list_all_doc_memory_rows
from db.doc_note_suggestion_store import (
    list_all_suggestion_rows as list_all_doc_suggestion_rows,
)
from db.doc_store import list_all_doc_rows
from db.dream_run_store import list_all_run_rows as list_all_dream_run_rows
from db.memory_store import list_all_memory_rows
from db.memory_suggestion_store import list_all_suggestion_rows
from db.project_memory_store import list_all_project_memory_rows
from db.project_memory_suggestion_store import (
    list_all_suggestion_rows as list_all_project_suggestion_rows,
)
from db.table_store import list_all_table_rows
from db.project_store import list_latest_active_projects
from db.routine_store import get_routine_labels
from db.skill_store import list_skill_labels
from db.user_store import get_user_by_id, list_all_users, list_user_signup_dates
from chat.feature_usage_report import (
    build_docs_report,
    build_memories_report,
    build_tables_report,
)
from chat.usage_report import build_usage_report
from analytics.backfill import (
    SKILL_READS_BACKFILL,
    TOOL_CALLS_BACKFILL,
    USER_MESSAGES_BACKFILL,
)
from analytics.reports import (
    build_skills_report,
    build_tool_calls_report,
    query_backfill,
    query_daily_user_messages,
    query_skill_usage,
    query_tool_calls,
    query_user_message_counts_by_conversation,
    query_user_message_counts_by_user,
)
from analytics.store import get_store as get_analytics_store

from chat.routes import admin_router, router

logger = logging.getLogger(__name__)


class ImpersonateRequest(BaseModel):
    user_id: int


@admin_router.post("/shutdown")
async def admin_shutdown(
    request: Request,
    user: dict = Depends(require_admin),
):
    """Trigger a graceful server shutdown.

    Only accessible to admin users (emails in server_config.json admin_emails).
    Sets the shutdown event which triggers SIGTERM after a brief delay to allow
    the HTTP response to be delivered.
    """
    logger.info("[admin] Shutdown requested by %s", user["email"])
    request.app.state.shutdown_event.set()
    return {"status": "shutting_down", "message": "Server shutdown initiated"}


@admin_router.get("/users")
async def admin_list_users(
    include_self: bool = False,
    user: dict = Depends(require_admin),
):
    """List all users for admin pickers.

    The impersonation picker uses the default (requesting admin filtered
    out -- you cannot impersonate yourself); the feature-gate access picker
    passes ``include_self=true`` so admins can grant themselves access.
    Only accessible to admin users.
    """
    users = await list_all_users()
    if not include_self:
        users = [u for u in users if u["id"] != user["id"]]
    return {"users": users}


@admin_router.post("/impersonate")
async def admin_impersonate(
    body: ImpersonateRequest,
    user: dict = Depends(require_admin),
):
    """Start impersonating another user.

    Only accessible to admin users (and refused while impersonating via
    ``admin_router``'s ``forbid_impersonation`` dependency). Sets a new
    session cookie with both the target user's ID and the admin's ID.
    """
    # Validate target user exists
    target_user = await get_user_by_id(body.user_id)
    if not target_user:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "user_not_found",
                "message": "Target user not found.",
            }
        )

    logger.info("[admin] %s started impersonating %s", user["email"], target_user["email"])

    # Impersonation cookie: one hour, bound to both accounts' sessions
    response = JSONResponse({
        "success": True,
        "impersonating": {
            "id": target_user["id"],
            "email": target_user["email"],
            "name": target_user.get("name", ""),
        },
    })
    return set_impersonation_cookie(response, target_user, user)


@admin_router.get("/system-monitor/latest-active-conversations")
async def admin_latest_active_conversations(
    limit: int = 20,
    include_routines: bool = True,
    user: dict = Depends(require_admin),
):
    """Return the most recently active conversations across all users.

    "Active" is keyed off ``conversations.last_message_at``, which the
    storage layer bumps for user input, model output, and tool-call
    completion -- the three signals the operator dashboard cares about.
    ``include_routines=false`` filters out routine-created conversations
    (``routine_id`` set) server-side so the list stays full-length.
    """
    # Cap at 100 so a crafted query string can't fan out into a giant scan.
    if limit < 1:
        limit = 1
    elif limit > 100:
        limit = 100

    rows = await list_latest_active_conversations(
        limit=limit, include_routines=include_routines
    )

    # One grouped query per raw provider table for the whole displayed batch
    # (avoids N+1): per-conversation, per-model native token sums plus a
    # coarse conversation total, and the latest top-level call's context size.
    conversation_ids = [row["id"] for row in rows]
    usage_by_conversation = await get_usage_by_model_for_conversations(
        conversation_ids
    )
    context_by_conversation = await get_latest_context_tokens_for_conversations(
        conversation_ids
    )

    def _build_rows() -> list[dict]:
        msg_counts, backfill_done = _query_conversation_message_counts(conversation_ids)
        return [
            _admin_conversation_view(
                row["id"], row,
                usage_by_conversation.get(row["id"], _EMPTY_USAGE),
                context_by_conversation.get(row["id"]),
                user_message_count=_resolve_conversation_message_count(
                    row["id"], msg_counts, backfill_done,
                    origin=row.get("origin"),
                    routine_id=row.get("routine_id"),
                ),
            )
            for row in rows
        ]

    # The per-row view reads each conversation's chat_history.json
    # (active-day count, legacy title fallback): a synchronous parse of
    # potentially large files that must not stall the event loop -- the
    # persistent WebSocket's heartbeats and every in-flight model run
    # share it, and a stall long enough to trip the socket watchdog drops
    # live streams. Run the file-bound loop in a worker thread.
    conversations = await asyncio.to_thread(_build_rows)
    return {"conversations": conversations}


_EMPTY_USAGE = {
    "models": [],
    "total": {
        "call_count": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "cost_source": None,
    },
}


def _query_conversation_message_counts(
    conversation_ids: list[str],
) -> tuple[Optional[dict[str, int]], bool]:
    """Read per-conversation user message counts from DuckDB (blocking; run off-thread).

    Returns ``(counts, backfill_done)``, or ``(None, False)`` when the
    analytics store is not open.
    """
    store = get_analytics_store()
    if store is None or not conversation_ids:
        return (None if store is None else {}), False
    with store.cursor() as cur:
        counts = query_user_message_counts_by_conversation(cur, conversation_ids)
        backfill_done = query_backfill(cur, USER_MESSAGES_BACKFILL) is not None
    return counts, backfill_done


def _resolve_conversation_message_count(
    conversation_id: str,
    counts: Optional[dict[str, int]],
    backfill_done: bool,
    *,
    origin: Optional[str] = None,
    routine_id: Optional[str] = None,
    autoproject_id: Optional[str] = None,
) -> int:
    """Per-conversation human message count: DuckDB when available, else transcript."""
    if counts is not None and (conversation_id in counts or backfill_done):
        return counts.get(conversation_id, 0)
    return ChatStorage.count_transcript_user_messages(
        conversation_id, origin=origin, routine_id=routine_id,
        autoproject_id=autoproject_id,
    )


def _admin_conversation_view(
    conversation_id: str,
    row: Optional[dict],
    usage: dict,
    latest_context_tokens: Optional[int],
    owner: Optional[dict] = None,
    user_message_count: Optional[int] = None,
) -> dict:
    """Assemble one system-reports conversation row for the JSON response.

    Shared by the latest-active and most-expensive endpoints so both tables
    render the same shape. ``row`` is the conversation+user join row, or
    None when the conversation has been deleted (cost analytics outlives
    deletion) -- the title becomes a placeholder and identity comes from
    ``owner`` (a users-table row resolved from the call rows' user_id), when
    the caller could resolve one.
    """
    if row is not None:
        title = ChatStorage._resolve_list_title(conversation_id, row)
    else:
        title = "(deleted conversation)"
        if owner is not None:
            row = {
                "user_id": owner["id"],
                "user_email": owner["email"],
                "user_name": owner.get("name") or "",
            }
    row = row or {}
    if user_message_count is None:
        user_message_count = ChatStorage.count_transcript_user_messages(
            conversation_id,
            origin=row.get("origin"),
            routine_id=row.get("routine_id"),
            autoproject_id=row.get("autoproject_id"),
        )
    return {
        "id": conversation_id,
        "title": title,
        "user_id": row.get("user_id"),
        "user_email": row.get("user_email", ""),
        "user_name": row.get("user_name", ""),
        "project_id": row.get("project_id"),
        "routine_id": row.get("routine_id"),
        "last_message_at": row.get("last_message_at"),
        "origin": row.get("origin"),
        "last_model": row.get("last_model"),
        "usage_by_model": usage["models"],
        "usage_total": usage["total"],
        "latest_context_tokens": latest_context_tokens,
        # Messages a person actually sent over the whole conversation lifetime
        # (from the user_messages ledger when open, else chat_history.json).
        "user_message_count": user_message_count,
        # Distinct UTC days with at least one user message, over the whole
        # conversation lifetime (not clipped to a query window).
        "active_days": ChatStorage.count_user_message_active_days(conversation_id),
        # Lifetime compaction count from the compaction_meta.json sidecar.
        "compaction_count": compaction_count(conversation_id),
    }


def _clamp_latest_limit(limit: int) -> int:
    """Cap at 100 so a crafted query string can't fan out into a giant scan."""
    return max(1, min(limit, 100))


@admin_router.get("/system-monitor/latest-active-projects")
async def admin_latest_active_projects(
    limit: int = 20,
    user: dict = Depends(require_admin),
):
    """Return the most recently active projects across all users.

    The project-level twin of the latest-active-conversations endpoint: one
    row per project, ordered by the newest ``last_message_at`` among its
    conversations, with the token usage and cost of ALL the project's
    surviving conversations (routine runs included, whole lifetime) merged
    per model. ``active_days`` is the union of distinct UTC user-message
    days across the project's non-routine conversations.
    """
    rows = await list_latest_active_projects(limit=_clamp_latest_limit(limit))
    project_ids = [row["id"] for row in rows]
    conv_rows = await list_group_conversation_rows(project_ids=project_ids)
    usage_by_project = (
        await get_usage_by_conversation_group(
            group_conversation_ids_query(project_ids=project_ids),
            {row["id"]: row["group_id"] for row in conv_rows},
        )
        if project_ids else {}
    )

    def _collect_project_activity() -> tuple[dict[str, set], dict[str, int]]:
        conv_ids = [conv["id"] for conv in conv_rows]
        msg_counts, backfill_done = _query_conversation_message_counts(conv_ids)
        by_project_days: dict[str, set] = {}
        by_project_messages: dict[str, int] = {}
        for conv in conv_rows:
            group_id = conv["group_id"]
            count = _resolve_conversation_message_count(
                conv["id"], msg_counts, backfill_done, routine_id=conv["routine_id"],
            )
            if count:
                by_project_messages[group_id] = by_project_messages.get(group_id, 0) + count
            if conv["routine_id"]:
                continue
            days = ChatStorage.user_message_active_days(conv["id"])
            if days:
                by_project_days.setdefault(group_id, set()).update(days)
        return by_project_days, by_project_messages

    # One chat_history.json parse per non-routine conversation of the
    # displayed projects (plus the DuckDB message-count query): off the event
    # loop, like the other report handlers.
    active_days_by_project, messages_by_project = await asyncio.to_thread(
        _collect_project_activity
    )

    projects = []
    for row in rows:
        usage = usage_by_project.get(row["id"], _EMPTY_USAGE)
        projects.append({
            **row,
            "user_message_count": messages_by_project.get(row["id"], 0),
            "active_days": len(active_days_by_project.get(row["id"], ())),
            "usage_by_model": usage["models"],
            "usage_total": usage["total"],
        })
    return {"projects": projects}


@admin_router.get("/system-monitor/latest-active-autoprojects")
async def admin_latest_active_autoprojects(
    limit: int = 20,
    user: dict = Depends(require_admin),
):
    """Return the most recently active AutoProjects across all users.

    One row per AutoProject, ordered by ``last_activity_at``, with the token
    usage and cost of all its surviving run conversations (whole lifetime)
    merged per model, and the run figures from
    ``list_latest_active_autoprojects`` (runs, failed runs, distinct UTC days
    with a run started).
    """
    rows = await list_latest_active_autoprojects(limit=_clamp_latest_limit(limit))
    autoproject_ids = [row["id"] for row in rows]
    conv_rows = await list_group_conversation_rows(autoproject_ids=autoproject_ids)
    usage_by_autoproject = (
        await get_usage_by_conversation_group(
            group_conversation_ids_query(autoproject_ids=autoproject_ids),
            {row["id"]: row["group_id"] for row in conv_rows},
        )
        if autoproject_ids else {}
    )

    autoprojects = []
    for row in rows:
        usage = usage_by_autoproject.get(row["id"], _EMPTY_USAGE)
        autoprojects.append({
            **row,
            "usage_by_model": usage["models"],
            "usage_total": usage["total"],
        })
    return {"autoprojects": autoprojects}


def _parse_range_date(value: Optional[str], param: str) -> Optional[date]:
    if value is None or value == "":
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_params",
                "message": f"{param} must be an ISO date (YYYY-MM-DD).",
            }
        )


def _resolve_range_window(
    start: Optional[str], end: Optional[str]
) -> tuple[Optional[date], Optional[date], Optional[datetime], Optional[datetime]]:
    """Parse the shared start/end query params of the ranged report endpoints.

    ``start``/``end`` are inclusive ISO dates interpreted in UTC (the
    timezone the ``llm_calls_*`` rows are stamped in); either may be omitted
    for an open-ended range. Returns the parsed dates plus the half-open
    ``[start_dt, end_dt)`` datetime window for the call-row queries (the
    inclusive end date becomes an exclusive bound at the next midnight).
    Raises 400 on malformed or reversed dates.
    """
    start_date = _parse_range_date(start, "start")
    end_date = _parse_range_date(end, "end")
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_params",
                "message": "start must not be after end.",
            }
        )
    start_dt = (
        datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc)
        if start_date else None
    )
    end_dt = (
        datetime.combine(end_date + timedelta(days=1), datetime.min.time(),
                         tzinfo=timezone.utc)
        if end_date else None
    )
    return start_date, end_date, start_dt, end_dt


@admin_router.get("/system-monitor/most-expensive-conversations")
async def admin_most_expensive_conversations(
    start: Optional[str] = None,
    end: Optional[str] = None,
    limit: int = 30,
    user: dict = Depends(require_admin),
):
    """Return the conversations with the highest estimated cost in a date range.

    ``start``/``end`` are inclusive ISO dates interpreted in UTC (the
    timezone the ``llm_calls_*`` rows are stamped in); either may be
    omitted for an open-ended range. Ranking sums each conversation's
    priced per-model estimates over calls inside the range
    (db/llm_call_store.py get_most_expensive_conversations); conversations
    deleted since are still listed, attributed via the call rows' user_id.
    """
    _start_date, _end_date, start_dt, end_dt = _resolve_range_window(start, end)

    # Cap at 100, same guard as the latest-active endpoint.
    if limit < 1:
        limit = 1
    elif limit > 100:
        limit = 100

    ranked = await get_most_expensive_conversations(
        start=start_dt, end=end_dt, limit=limit
    )
    conversation_ids = [entry["conversation_id"] for entry in ranked]
    rows_by_id = await get_conversations_with_users(conversation_ids)
    context_by_conversation = await get_latest_context_tokens_for_conversations(
        conversation_ids
    )

    # Owner fallback for deleted conversations: the call rows still carry
    # user_id, so spend stays attributed. One lookup per distinct missing
    # owner (rare).
    fallback_users: dict[int, Optional[dict]] = {}
    owner_by_conversation: dict[str, Optional[dict]] = {}
    for entry in ranked:
        conv_id = entry["conversation_id"]
        owner = None
        if rows_by_id.get(conv_id) is None and entry["user_id"] is not None:
            owner_id = entry["user_id"]
            if owner_id not in fallback_users:
                fallback_users[owner_id] = await get_user_by_id(owner_id)
            owner = fallback_users[owner_id]
        owner_by_conversation[conv_id] = owner

    def _build_rows() -> list[dict]:
        msg_counts, backfill_done = _query_conversation_message_counts(conversation_ids)
        return [
            _admin_conversation_view(
                entry["conversation_id"],
                rows_by_id.get(entry["conversation_id"]),
                {"models": entry["models"], "total": entry["total"]},
                context_by_conversation.get(entry["conversation_id"]),
                owner=owner_by_conversation.get(entry["conversation_id"]),
                user_message_count=_resolve_conversation_message_count(
                    entry["conversation_id"],
                    msg_counts,
                    backfill_done,
                    origin=(rows_by_id.get(entry["conversation_id"]) or {}).get("origin"),
                    routine_id=(rows_by_id.get(entry["conversation_id"]) or {}).get("routine_id"),
                ),
            )
            for entry in ranked
        ]

    # Same chat_history.json reads as the latest-active endpoint: keep
    # them off the event loop.
    conversations = await asyncio.to_thread(_build_rows)
    return {"conversations": conversations}


# Zero-activity placeholder so every user in the roster gets a full row.
_EMPTY_USER_USAGE = {
    "models": [],
    "total": {
        "call_count": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "cost_source": None,
    },
    "conversation_count": 0,
    "project_conversation_count": 0,
    "autoproject_conversation_count": 0,
    "routine_conversation_count": 0,
    "cost_excluding_routines_usd": 0.0,
    "cost_excluding_routines_source": None,
    "cost_projects_usd": 0.0,
    "cost_projects_source": None,
    "cost_autoprojects_usd": 0.0,
    "cost_autoprojects_source": None,
    "cost_routines_usd": 0.0,
    "cost_routines_source": None,
    "known_cost_usd": 0.0,
    "routines": [],
}


def _routine_cost_view(routine_usage: dict, label: Optional[dict]) -> dict:
    """Project one per-routine cost entry of the user report.

    ``label`` is the routine's name/project lookup (``get_routine_labels``);
    None only if the routine vanished between the conversation scan and the
    label query (routine deletes SET NULL the conversations' ``routine_id``,
    so a missing label is a race, not a steady state) -- such a row keeps
    its spend under a placeholder name.
    """
    return {
        "routine_id": routine_usage["routine_id"],
        "routine_name": label["name"] if label else "(deleted routine)",
        "project_id": label["project_id"] if label else None,
        "project_name": label["project_name"] if label else None,
        "conversation_count": routine_usage["conversation_count"],
        "cost_usd": routine_usage["cost_usd"],
        "cost_source": routine_usage["cost_source"],
    }


@admin_router.get("/system-monitor/user-report")
async def admin_user_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user: dict = Depends(require_admin),
):
    """Return per-user activity and cost aggregates for a date range.

    One row per user (the whole roster -- zero-activity users keep their
    row), sorted by known in-range cost. Token/cost aggregation windows on
    the ``llm_calls_*`` rows' ``created_at`` like the most-expensive
    endpoint; the routine/non-routine split comes from the surviving
    conversation rows' ``routine_id`` (calls of deleted conversations count
    as non-routine -- routine provenance dies with the row), the non-routine
    conversation count and cost are further broken out by project and
    AutoProject membership (from surviving rows' ``project_id`` /
    ``autoproject_id``), and the routine half is additionally broken out per
    routine (``routine_costs``, labeled with the routine + project names,
    most expensive first) so the priciest routines stand out. ``active_days``
    is the union of distinct UTC user-message days across the user's
    non-routine conversations, clipped to the range (read from
    chat_history.json, so deleted conversations contribute none).
    """
    start_date, end_date, start_dt, end_dt = _resolve_range_window(start, end)

    conv_rows = await list_conversation_activity_rows()
    routine_by_conv = {
        row["id"]: row["routine_id"] for row in conv_rows if row["routine_id"]
    }
    project_convs = {
        row["id"] for row in conv_rows if row["project_id"] and not row["routine_id"]
    }
    autoproject_convs = {
        row["id"] for row in conv_rows if row["autoproject_id"] and not row["routine_id"]
    }
    usage_by_user = await get_usage_by_user(
        start=start_dt,
        end=end_dt,
        routine_id_by_conversation=routine_by_conv,
        project_conversations=project_convs,
        autoproject_conversations=autoproject_convs,
    )
    # One batched label lookup for every routine that appears in any
    # user's breakdown (routine name + owning project name).
    seen_routine_ids = {
        r["routine_id"]
        for usage in usage_by_user.values()
        for r in usage["routines"]
    }
    routine_labels = await get_routine_labels(seen_routine_ids)

    # Range-clipped active days, unioned per user across non-routine
    # conversations so a day spent in three chats counts once. The
    # created_at/last_message_at bounds prune chat-history reads that
    # cannot overlap the window.
    start_day = start_date.isoformat() if start_date else None
    end_day = end_date.isoformat() if end_date else None

    def _collect_user_activity() -> tuple[dict[int, set], dict[int, dict]]:
        by_user_days: dict[int, set] = {}
        store = get_analytics_store()
        by_user_messages: dict[int, dict]
        if store is not None:
            with store.cursor() as cur:
                by_user_messages = query_user_message_counts_by_user(cur, start_dt, end_dt)
        else:
            by_user_messages = {}

        for row in conv_rows:
            created, last = row["created_at"], row["last_message_at"]
            if end_day and created is not None and created.date().isoformat() > end_day:
                continue
            if start_day and last is not None and last.date().isoformat() < start_day:
                continue
            if store is None:
                transcript = ChatStorage.read_transcript_user_messages(row["id"])
                channel, timestamps, _, _ = ChatStorage.filter_human_user_messages(
                    transcript,
                    origin=row.get("origin"),
                    routine_id=row.get("routine_id"),
                    autoproject_id=row.get("autoproject_id"),
                )
                in_range = 0
                for ts in timestamps:
                    if start_day is None and end_day is None:
                        in_range += 1
                    elif isinstance(ts, str) and len(ts) >= 10:
                        day = ts[:10]
                        if (start_day is None or day >= start_day) and (
                            end_day is None or day <= end_day
                        ):
                            in_range += 1
                if in_range:
                    entry = by_user_messages.setdefault(
                        row["user_id"],
                        {"count": 0, "web": 0, "slack": 0, "autoproject": 0, "project": 0},
                    )
                    entry["count"] += in_range
                    entry[channel] = entry.get(channel, 0) + in_range
                    if row.get("project_id"):
                        entry["project"] += in_range
            if row["routine_id"]:
                continue
            days = ChatStorage.user_message_active_days(row["id"], start_day, end_day)
            if days:
                by_user_days.setdefault(row["user_id"], set()).update(days)
        return by_user_days, by_user_messages

    # This walks and parses chat_history.json for every non-routine
    # conversation in range -- seconds to tens of seconds on a busy
    # install. Done on the event loop it would freeze the persistent
    # WebSocket (heartbeats, live streams) for the duration, so it runs
    # in a worker thread (along with the DuckDB message-count query).
    active_days_by_user, messages_by_user = await asyncio.to_thread(_collect_user_activity)

    users_by_id = {u["id"]: u for u in await list_all_users()}
    # Call and message rows outlive user deletion; keep such activity visible
    # on a placeholder row rather than dropping it.
    report_user_ids = (
        set(users_by_id) | set(usage_by_user) | set(active_days_by_user) | set(messages_by_user)
    )

    _empty_messages = {"count": 0, "web": 0, "slack": 0, "autoproject": 0, "project": 0}
    rows = []
    for user_id in report_user_ids:
        info = users_by_id.get(user_id)
        usage = usage_by_user.get(user_id, _EMPTY_USER_USAGE)
        msg_info = messages_by_user.get(user_id, _empty_messages)
        rows.append({
            "user_id": user_id,
            "user_email": info["email"] if info else "",
            "user_name": (info.get("name") or "") if info else "(unknown user)",
            "active_days": len(active_days_by_user.get(user_id, ())),
            "user_message_count": msg_info["count"],
            "project_user_message_count": msg_info["project"],
            "autoproject_user_message_count": msg_info["autoproject"],
            "user_message_channels": {
                "web": msg_info["web"],
                "slack": msg_info["slack"],
                "autoproject": msg_info["autoproject"],
            },
            "conversation_count": usage["conversation_count"],
            "project_conversation_count": usage["project_conversation_count"],
            "autoproject_conversation_count": usage["autoproject_conversation_count"],
            "routine_conversation_count": usage["routine_conversation_count"],
            "cost_excluding_routines_usd": usage["cost_excluding_routines_usd"],
            "cost_excluding_routines_source": usage["cost_excluding_routines_source"],
            "cost_projects_usd": usage["cost_projects_usd"],
            "cost_projects_source": usage["cost_projects_source"],
            "cost_autoprojects_usd": usage["cost_autoprojects_usd"],
            "cost_autoprojects_source": usage["cost_autoprojects_source"],
            "cost_routines_usd": usage["cost_routines_usd"],
            "cost_routines_source": usage["cost_routines_source"],
            "routine_costs": [
                _routine_cost_view(r, routine_labels.get(r["routine_id"]))
                for r in usage["routines"]
            ],
            "usage_by_model": usage["models"],
            "usage_total": usage["total"],
            "_known_cost": usage["known_cost_usd"],
        })
    rows.sort(key=lambda r: (
        -r["_known_cost"],
        -r["usage_total"]["total_tokens"],
        -r["active_days"],
        -r["user_message_count"],
        r["user_email"],
    ))
    for row in rows:
        del row["_known_cost"]
    return {"users": rows}


def _model_user_view(user_usage: dict, info: Optional[dict]) -> dict:
    """Project one top-user entry of the models report.

    ``info`` is the users-table row (``list_all_users`` shape); None when the
    call rows reference a user that has since been deleted -- the spend
    stays visible under a placeholder identity, as in the user report.
    """
    return {
        "user_id": user_usage["user_id"],
        "user_email": info["email"] if info else "",
        "user_name": (info.get("name") or "") if info else "(unknown user)",
        "call_count": user_usage["call_count"],
        "cost_usd": user_usage["cost_usd"],
        "cost_source": user_usage["cost_source"],
    }


@admin_router.get("/system-monitor/model-report")
async def admin_model_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user: dict = Depends(require_admin),
):
    """Return per-model usage, cost and audience aggregates for a date range.

    One row per model id with at least one recorded call in the range,
    sorted by known in-range cost. Token/cost aggregation windows on the
    ``llm_calls_*`` rows' ``created_at`` like the other ranged reports; the
    routine share comes from the surviving conversation rows' ``routine_id``
    (calls of deleted conversations count as non-routine) and the sub-agent
    share from the call rows' own ``call_type``. ``top_users`` lists the ten
    most expensive users of each model.
    """
    _start_date, _end_date, start_dt, end_dt = _resolve_range_window(start, end)

    conv_rows = await list_conversation_activity_rows()
    routine_by_conv = {
        row["id"]: row["routine_id"] for row in conv_rows if row["routine_id"]
    }
    usage_by_model = await get_usage_by_model(
        start=start_dt, end=end_dt, routine_id_by_conversation=routine_by_conv
    )
    users_by_id = {u["id"]: u for u in await list_all_users()}

    rows = [
        {
            "model": entry["model"],
            "provider": entry["provider"],
            "user_count": entry["user_count"],
            "conversation_count": entry["conversation_count"],
            "cost_routines_usd": entry["cost_routines_usd"],
            "cost_routines_source": entry["cost_routines_source"],
            "cost_subagents_usd": entry["cost_subagents_usd"],
            "cost_subagents_source": entry["cost_subagents_source"],
            "top_users": [
                _model_user_view(u, users_by_id.get(u["user_id"]))
                for u in entry["users"]
            ],
            # Same shapes as the conversation rows so the FE reuses the
            # per-model token cell: exactly one model entry per row.
            "usage_by_model": [entry["usage"]],
            "usage_total": {
                "call_count": entry["usage"]["call_count"],
                "total_tokens": entry["usage"]["total_tokens"],
                "estimated_cost_usd": entry["usage"]["estimated_cost_usd"],
                "cost_source": entry["usage"]["cost_source"],
            },
        }
        for entry in usage_by_model
    ]
    return {"models": rows}


def _provider_report_view(
    entry: dict,
    instances_by_id: dict[str, dict],
    configured_instance_ids: set[str],
    vertex_configured: bool,
) -> dict:
    """Project one per-inference-provider entry for the Providers report.

    Resolves display label, provider kind, and configuration status against
    the current inference-provider configuration (Vertex AI environment plus
    ``inference_providers.json`` instances), keeping historical ``genapi``
    rows and deleted instances visible with explicit status labels.
    """
    from config.inference_providers import INSTANCE_KINDS

    provider_type = entry["provider_type"]
    raw_id = entry["provider_id"]
    if provider_type == "vertex":
        provider_id = "vertex"
        label = "Vertex AI"
        kind = "vertex"
        kind_label = "Vertex AI"
        status = "configured" if vertex_configured else "unconfigured"
    elif provider_type == "genapi":
        provider_id = "genapi"
        label = "Google Gemini (legacy)"
        kind = "genapi"
        kind_label = "Legacy Gemini API"
        status = "legacy"
    else:
        inst = instances_by_id.get(raw_id)
        # Disambiguate an instance id that collides with the built-in keys.
        provider_id = f"instance:{raw_id}" if raw_id in ("vertex", "genapi") else raw_id
        if inst is not None:
            kind = inst["kind"]
            kind_label = INSTANCE_KINDS[kind]["label"]
            label = inst["label"]
            status = "configured" if raw_id in configured_instance_ids else "unconfigured"
        else:
            kind = entry["inferred_kind"]
            kind_label = (
                INSTANCE_KINDS[kind]["label"] if kind in INSTANCE_KINDS else kind
            )
            label = raw_id
            status = "deleted"

    return {
        "provider_id": provider_id,
        "label": label,
        "kind": kind,
        "kind_label": kind_label,
        "status": status,
        "model_count": entry["model_count"],
        "user_count": entry["user_count"],
        "conversation_count": entry["conversation_count"],
        "routine_conversation_count": entry["routine_conversation_count"],
        "known_cost_usd": entry["known_cost_usd"],
        "known_cost_source": entry["known_cost_source"],
        "cost_routines_usd": entry["cost_routines_usd"],
        "cost_routines_source": entry["cost_routines_source"],
        "cost_subagents_usd": entry["cost_subagents_usd"],
        "cost_subagents_source": entry["cost_subagents_source"],
        "avg_duration_ms": entry["avg_duration_ms"],
        "timed_call_count": entry["timed_call_count"],
        "usage_by_model": entry["models"],
        "usage_total": entry["total"],
    }


@admin_router.get("/system-monitor/provider-report")
async def admin_provider_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user: dict = Depends(require_admin),
):
    """Return per-inference-provider usage, cost, audience and latency
    aggregates for a date range.

    One row per inference provider with at least one recorded call in the
    range (Vertex AI combining Gemini + Claude on Vertex, each configured
    or deleted provider instance, and legacy ``genapi`` rows when present),
    sorted by known in-range cost.
    """
    from config.inference_providers import (
        instance_configured,
        list_instances,
        vertex_environment_status,
    )

    _start_date, _end_date, start_dt, end_dt = _resolve_range_window(start, end)

    conv_rows = await list_conversation_activity_rows()
    routine_by_conv = {
        row["id"]: row["routine_id"] for row in conv_rows if row["routine_id"]
    }
    usage_by_provider = await get_usage_by_provider(
        start=start_dt, end=end_dt, routine_id_by_conversation=routine_by_conv
    )

    instances = list_instances()
    instances_by_id = {inst["id"]: inst for inst in instances}
    configured_instance_ids = {
        inst["id"] for inst in instances if instance_configured(inst)
    }
    vertex_configured = bool(vertex_environment_status()["configured"])

    rows = [
        _provider_report_view(
            entry, instances_by_id, configured_instance_ids, vertex_configured
        )
        for entry in usage_by_provider
    ]
    return {"providers": rows}


@admin_router.get("/system-monitor/usage-report")
async def admin_usage_report(
    user: dict = Depends(require_admin),
):
    """Return instance-wide usage totals, period comparisons and time series.

    No parameters: the report always covers the fixed rolling windows
    (today, last 7 / 30 / 90 / 365 days -- each next to the preceding
    period of the same length), the lifetime total, and the daily / weekly
    / monthly series behind the charts. Metric definitions and the
    response shape are documented on ``build_usage_report`` in
    chat/usage_report.py; the per-day buckets come from
    ``get_daily_usage_buckets()`` over every recorded call.
    """
    buckets = await get_daily_usage_buckets()
    conv_rows = await list_conversation_activity_rows()
    routine_conversation_ids = {row["id"] for row in conv_rows if row["routine_id"]}
    signup_dates = await list_user_signup_dates()

    # Pure Python over one bucket per (day, conversation, model) -- small
    # per row, but unbounded in rows on a busy install, so keep the fold
    # (and the DuckDB user_messages query) off the event loop like the other
    # report handlers.
    def _build_usage() -> dict:
        store = get_analytics_store()
        if store is not None:
            with store.cursor() as cur:
                user_message_buckets = query_daily_user_messages(cur)
                user_messages_backfill = query_backfill(cur, USER_MESSAGES_BACKFILL)
        else:
            user_message_buckets = None
            user_messages_backfill = None
        return build_usage_report(
            buckets, routine_conversation_ids, signup_dates,
            user_message_buckets=user_message_buckets,
            user_messages_backfill=user_messages_backfill,
        )

    return await asyncio.to_thread(_build_usage)


@admin_router.get("/system-monitor/docs-report")
async def admin_docs_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user: dict = Depends(require_admin),
):
    """Return per-user Quest Docs adoption and activity for a date range.

    One row per user who owns at least one doc (``total_users`` carries the
    roster size for the "N of M users" summary): what they own now (docs,
    the user/project and public splits, shared docs, docs whose latest
    body write came from a model, total body bytes and images) next to
    the docs created and updated inside the inclusive UTC ``start``/``end``
    range (the ``_resolve_range_window`` semantics of the other ranged
    reports). Only the ``docs`` metadata rows are read -- no body, title
    or description leaves the store. Row shape and sort order are on
    ``build_docs_report`` in chat/feature_usage_report.py.
    """
    start_date, end_date, _, _ = _resolve_range_window(start, end)
    rows = await list_all_doc_rows()
    users = await list_all_users()
    return await asyncio.to_thread(build_docs_report, rows, users, start_date, end_date)


@admin_router.get("/system-monitor/tables-report")
async def admin_tables_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user: dict = Depends(require_admin),
):
    """Return per-user Quest Tables adoption and activity for a date range.

    The tables twin of the docs report: one row per user who owns a table,
    with the owned-now figures (tables, user/project and public splits,
    shared tables, tables last written by a model, cached row and column
    totals) and the tables created / updated in range. Reads the
    ``data_tables`` metadata rows only; no ``table.db`` is opened. Row shape
    and sort order are on ``build_tables_report`` in
    chat/feature_usage_report.py.
    """
    start_date, end_date, _, _ = _resolve_range_window(start, end)
    rows = await list_all_table_rows()
    users = await list_all_users()
    return await asyncio.to_thread(build_tables_report, rows, users, start_date, end_date)


@admin_router.get("/system-monitor/memories-report")
async def admin_memories_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user: dict = Depends(require_admin),
):
    """Return per-user memory adoption and the suggestion funnel for a date
    range.

    One row per user with any personal memory, memory suggestion, dream
    run, project memory (in a project they own), project memory
    suggestion (raised in their conversation), doc memory (on a doc they
    own) or doc note suggestion (raised in their conversation): memory
    counts (active and archived for personal and project memories; doc
    memories have no archive), the characters stored (personal memories
    only), memories created in range, the suggestions created in range
    split by their current status (accepted / dismissed / pending), each
    for personal (conversation-raised), dream, project and doc memories,
    and the dreams run in range with their failures and cost. Memory and
    suggestion text and dream error text are never returned. Row shape
    and sort order are on ``build_memories_report`` in
    chat/feature_usage_report.py.
    """
    start_date, end_date, _, _ = _resolve_range_window(start, end)
    memory_rows = await list_all_memory_rows()
    suggestion_rows = await list_all_suggestion_rows()
    dream_run_rows = await list_all_dream_run_rows()
    project_memory_rows = await list_all_project_memory_rows()
    project_suggestion_rows = await list_all_project_suggestion_rows()
    doc_memory_rows = await list_all_doc_memory_rows()
    doc_suggestion_rows = await list_all_doc_suggestion_rows()
    users = await list_all_users()
    return await asyncio.to_thread(
        build_memories_report,
        memory_rows, suggestion_rows, project_memory_rows, project_suggestion_rows,
        doc_memory_rows, doc_suggestion_rows,
        users, start_date, end_date,
        dream_run_rows,
    )


@admin_router.get("/system-monitor/skills-report")
async def admin_skills_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user: dict = Depends(require_admin),
):
    """Return per-skill usage for a date range, from the ``skill_loads`` ledger.

    One row per skill whose body was put in front of the model inside the
    range (any path: user / project / routine auto-loads and subagent-run
    skills, composer loads, ``load_skills`` / ``get_skill``,
    ``create_skill``, plus the pre-ledger rows the ``skill_reads.json``
    backfill imported): distinct conversations (with the routine share),
    distinct users, loads split by source family, newest load. Names and
    kinds come from the ``skills`` table (any owner) and the system skill
    catalog; an id with neither is reported as deleted. Skill content is
    never returned. ``backfill`` carries the sidecar import's status (null
    until it has run). 503 while the analytics store is not open. Row
    shape and sort order are on ``build_skills_report`` in
    analytics/reports.py.
    """
    _, _, start_dt, end_dt = _resolve_range_window(start, end)
    store = _analytics_store_or_503()

    def _query():
        with store.cursor() as cur:
            return (
                query_skill_usage(cur, start_dt, end_dt),
                query_backfill(cur, SKILL_READS_BACKFILL),
            )

    usage_rows, backfill = await asyncio.to_thread(_query)
    seen_ids = {row["skill_id"] for row in usage_rows}
    labels = await list_skill_labels(sorted(seen_ids))
    from chat.system_skills.loader import list_system_skills
    system_names = {
        skill.id: skill.name
        for skill in list_system_skills(
            connected_services=None, has_project=True, is_autoproject_run=True,
        )
        if skill.id in seen_ids
    }
    routine_conversations = {
        conv["id"] for conv in await list_conversation_activity_rows() if conv["routine_id"]
    }
    return build_skills_report(
        usage_rows, labels, system_names, routine_conversations, backfill,
    )


def _analytics_store_or_503():
    store = get_analytics_store()
    if store is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "analytics_unavailable",
                "message": "The analytics store is not open.",
            }
        )
    return store


@admin_router.get("/system-monitor/tool-calls-report")
async def admin_tool_calls_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    user: dict = Depends(require_admin),
):
    """Return per-tool call counts for a date range, from the ``tool_calls``
    ledger.

    One row per effective tool (a call through the ``tool_call`` meta-tool
    counts under the tool it routed to, and ``authed_get`` / ``authed_post``
    calls are broken out by the plugin or module that registered the matching
    endpoint pattern) with at least one call inside the
    range: calls with their routine, sub-agent, script, dynamic and
    imported splits, distinct conversations and users, newest call. Names
    and counts only -- arguments and outputs are never stored, let alone
    returned. ``backfill`` carries the transcript import's status (null
    until it has run). 503 while the analytics store is not open. Row shape
    and sort order are on ``build_tool_calls_report`` in
    analytics/reports.py.
    """
    _, _, start_dt, end_dt = _resolve_range_window(start, end)
    store = _analytics_store_or_503()

    def _query():
        with store.cursor() as cur:
            return (
                query_tool_calls(cur, start_dt, end_dt),
                query_backfill(cur, TOOL_CALLS_BACKFILL),
            )

    usage_rows, backfill = await asyncio.to_thread(_query)
    routine_conversations = {
        conv["id"] for conv in await list_conversation_activity_rows() if conv["routine_id"]
    }
    return build_tool_calls_report(usage_rows, routine_conversations, backfill)


# ---------------------------------------------------------------------------
# Service credentials (server-level upstream API credentials)
# ---------------------------------------------------------------------------

def _effective_service_credentials(service: str) -> tuple[dict | None, str | None]:
    """Return (credentials, source) with the per-service store preferred.

    source is "store", "legacy", or None when the service is unconfigured.
    """
    from config.service_credentials import (
        read_legacy_service_credentials,
        read_service_credentials,
    )

    stored = read_service_credentials(service)
    if stored:
        return stored, "store"
    legacy = read_legacy_service_credentials(service)
    if legacy:
        return legacy, "legacy"
    return None, None


def _service_credential_detail(service: str) -> dict:
    """Schema-driven admin payload for one service (core or plugin).

    ``fields`` is the CredentialField schema the frontend renders the card
    from; ``credentials`` is the masked form view (secrets only appear as
    ``<key>_set`` booleans). Raises 404 for services no spec describes.
    """
    from config.service_specs import fields_view, form_view, get_service_spec

    spec = get_service_spec(service)
    if spec is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "unknown_service",
                "message": f"Unknown service: {service}",
            },
        )
    config, source = _effective_service_credentials(service)
    return {
        "service": service,
        "label": spec.label,
        "configured": config is not None and bool(spec.is_configured(config)),
        "source": source,
        "fields": fields_view(spec),
        "credentials": form_view(spec, config),
    }


@admin_router.get("/service-credentials")
async def admin_list_service_credentials(
    user: dict = Depends(require_admin),
):
    """List every credential service (core + plugins) with schema and form view.

    The frontend renders one generic card per entry from this single
    response; there are no per-service endpoints or components.
    """
    from config.service_specs import all_service_specs

    return {
        "services": [
            _service_credential_detail(spec.service) for spec in all_service_specs()
        ]
    }


@admin_router.get("/service-credentials/{service}")
async def admin_get_service_credentials(
    service: str,
    user: dict = Depends(require_admin),
):
    """Return one service's credential schema and form values (secrets masked)."""
    return _service_credential_detail(service)


@admin_router.put("/service-credentials/{service}")
async def admin_update_service_credentials(
    service: str,
    body: dict,
    user: dict = Depends(require_admin),
):
    """Generic schema-validated save for any credential service.

    The body is a flat ``{field key: value}`` object validated against the
    service's CredentialField schema (unknown keys rejected, ``required``/
    ``required_if`` enforced, empty secret keeps the stored one). Starts
    from the currently effective config (store first, then the legacy
    location) so unrecognized stored keys survive a save.

    An optional ``clear`` list of field keys removes those optional
    secrets from the stored config; it is not a credential field and is
    split off the body before validation.
    """
    from config.service_credentials import write_service_credentials
    from config.service_specs import get_service_spec, resolve_update

    spec = get_service_spec(service)
    if spec is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "unknown_service",
                "message": f"Unknown service: {service}",
            },
        )
    existing, _source = _effective_service_credentials(service)
    values = dict(body)
    clear = values.pop("clear", None)
    try:
        stored = resolve_update(spec, values, existing, clear=clear)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_params", "message": str(exc)},
        )
    write_service_credentials(service, stored)
    logger.info("[admin] %s updated %s service credentials", user["email"], service)
    return _service_credential_detail(service)


# ---------------------------------------------------------------------------
# Feature gates (server-global on/off switches for optional features)
# ---------------------------------------------------------------------------


class FeatureGateUpdate(BaseModel):
    enabled: bool
    # Per-user access list (features in PER_USER_ACCESS_FEATURES only):
    # a list restricts the enabled feature to those user emails, an explicit
    # null opens it to all users, and omitting the field keeps the stored
    # list unchanged (so plain on/off toggles never wipe the selection).
    allowed_users: Optional[list[str]] = None


def _feature_availability(feature: str) -> tuple[bool, Optional[str]]:
    """Whether ``feature`` can be turned on here: ``(available, reason)``.

    Most gates are pure switches and are always available. A gate whose
    feature depends on server configuration (voice input needs a Gemini
    Vertex model) reports False with a human reason while that
    configuration is missing; the PUT endpoint then refuses to enable it
    and the Settings toggle shows the reason. Turning a gate OFF is always
    allowed.
    """
    from config.feature_gates import (
        FEATURE_BROWSER, FEATURE_VIDEO_RENDERING, FEATURE_VOICE_INPUT,
    )

    if feature == FEATURE_VOICE_INPUT:
        from chat.transcription import transcription_availability

        return transcription_availability()
    # Video rendering runs on the browser sidecar image.
    if feature in (FEATURE_BROWSER, FEATURE_VIDEO_RENDERING):
        from chat.browser_sessions import browser_availability

        return browser_availability()
    return True, None


def _feature_gate_view(feature: str, gates: dict[str, dict]) -> dict:
    from config.feature_gates import FEATURE_LABELS, PER_USER_ACCESS_FEATURES

    labels = FEATURE_LABELS.get(feature, {})
    gate = gates.get(feature) or {"enabled": False, "allowed_users": None}
    available, unavailable_reason = _feature_availability(feature)
    return {
        "feature": feature,
        "label": labels.get("label", feature),
        "description": labels.get("description", ""),
        "enabled": gate["enabled"],
        # None = every user has access while the gate is on.
        "allowed_users": gate["allowed_users"],
        "supports_user_access": feature in PER_USER_ACCESS_FEATURES,
        # False = the server lacks something the feature needs; the gate
        # cannot be turned on until it is fixed (reason says what).
        "available": available,
        "unavailable_reason": unavailable_reason,
    }


@admin_router.get("/feature-gates")
async def admin_list_feature_gates(
    user: dict = Depends(require_admin),
):
    """List all gateable features with their server-global on/off state."""
    from config.feature_gates import KNOWN_FEATURES, read_feature_gates

    gates = read_feature_gates()
    return {
        "features": [
            _feature_gate_view(feature, gates) for feature in KNOWN_FEATURES
        ]
    }


@admin_router.put("/feature-gates/{feature}")
async def admin_update_feature_gate(
    feature: str,
    body: FeatureGateUpdate,
    user: dict = Depends(require_admin),
):
    """Update one feature gate (persisted in data/feature_gates.json).

    ``enabled`` flips the gate; ``allowed_users`` (only for features that
    support per-user access) restricts it to specific user emails, with an
    explicit null meaning all users and an omitted field keeping the stored
    list unchanged.
    """
    from config.feature_gates import (
        KNOWN_FEATURES,
        PER_USER_ACCESS_FEATURES,
        set_feature_allowed_users,
        set_feature_enabled,
    )

    if feature not in KNOWN_FEATURES:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "unknown_feature",
                "message": f"Unknown feature: {feature}",
            },
        )
    allowed_users_provided = "allowed_users" in body.model_fields_set
    if allowed_users_provided and body.allowed_users is not None:
        if feature not in PER_USER_ACCESS_FEATURES:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_params",
                    "message": (
                        f"Feature '{feature}' does not support per-user access"
                    ),
                },
            )
        bad = [e for e in body.allowed_users if "@" not in str(e).strip()]
        if bad:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_params",
                    "message": f"Not an email address: {bad[0]!r}",
                },
            )
    if body.enabled:
        available, reason = _feature_availability(feature)
        if not available:
            raise HTTPException(
                status_code=400,
                detail={"error": "feature_unavailable", "message": reason},
            )
    gates = set_feature_enabled(feature, body.enabled)
    if allowed_users_provided:
        gates = set_feature_allowed_users(feature, body.allowed_users)
    logger.info(
        "[admin] %s turned feature gate '%s' %s (access: %s)",
        user["email"], feature, "on" if body.enabled else "off",
        "all users" if gates[feature]["allowed_users"] is None
        else f"{len(gates[feature]['allowed_users'])} user(s)",
    )
    return _feature_gate_view(feature, gates)


# ---------------------------------------------------------------------------
# Limits (Settings > Limits)
# ---------------------------------------------------------------------------


def _limits_view(limits: dict) -> dict:
    from config.limits import (
        DEFAULT_MAX_UPLOAD_MB,
        MAX_MAX_UPLOAD_MB,
        MIN_MAX_UPLOAD_MB,
    )

    return {
        "max_upload_mb": limits["max_upload_mb"],
        "max_upload_mb_default": DEFAULT_MAX_UPLOAD_MB,
        "max_upload_mb_min": MIN_MAX_UPLOAD_MB,
        "max_upload_mb_max": MAX_MAX_UPLOAD_MB,
    }


@admin_router.get("/limits")
async def admin_get_limits(
    user: dict = Depends(require_admin),
):
    """The admin-configurable server limits with their defaults and bounds."""
    from config.limits import read_limits

    return _limits_view(read_limits())


class LimitsUpdate(BaseModel):
    max_upload_mb: int


@admin_router.put("/limits")
async def admin_update_limits(
    body: LimitsUpdate,
    user: dict = Depends(require_admin),
):
    """Update the server limits (persisted in data/limits.json).

    ``max_upload_mb`` outside the allowed range is 400 ``invalid_params``.
    Takes effect on the next upload; clients pick the new cap up from the
    next GET /app/api/config fetch.
    """
    from config.limits import set_max_upload_mb

    try:
        limits = set_max_upload_mb(body.max_upload_mb)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_params", "message": str(exc)},
        )
    logger.info(
        "[admin] %s set the workspace upload limit to %d MB",
        user["email"], limits["max_upload_mb"],
    )
    return _limits_view(limits)


# ---------------------------------------------------------------------------
# Model selection (Settings > Model Selection)
# ---------------------------------------------------------------------------


def _retired_model_reason(spec) -> str:
    """Why a model appears in the Retired models section of Model Selection."""
    if spec is None or not spec.listed:
        return "removed"
    if spec.discontinued_on and spec.deprecated:
        return "discontinued"
    if spec.deprecated:
        return "deprecated"
    if not spec.enabled:
        return "disabled"
    return "retired"


async def _list_referenced_models_safe() -> set[str]:
    """Read DB model references for auto-surfacing in-use discontinued models.

    Returns an empty set if the database is not initialized (e.g. unit tests
    calling the route without a DB fixture).
    """
    from db.conversation_store import list_referenced_model_ids

    try:
        return await list_referenced_model_ids()
    except Exception:
        logger.debug("Could not query referenced model ids for Model Selection", exc_info=True)
        return set()


async def _model_selection_view() -> dict:
    """The Model Selection view: active curatable rows plus retired / in-use
    discontinued models.

    Active rows are enabled, non-deprecated, non-retired models in
    ``list_model_specs()`` order. Retired rows combine every admin-retired
    entry from ``model_selection.json`` with any deprecated, discontinued,
    disabled, or removed model currently referenced in this deployment's DB
    (conversations, routines, AutoProjects, user defaults, dreaming pin), so
    an older install automatically sees models like a discontinued Gemini
    ready for a replacement while a fresh install sees none.
    """
    from chat.llm.config import (
        get_available_models,
        get_configured_models,
        list_model_specs,
        resolve_model,
        resolve_thinking_effort,
        session_state_group,
    )
    from config.model_selection import (
        MAX_DESCRIPTOR_LENGTH,
        MAX_TOP_LEVEL_SLOTS,
        is_model_retired,
        read_model_selection,
        read_retired_models,
        selection_for,
    )

    selection = read_model_selection()
    retired = read_retired_models()
    referenced = await _list_referenced_models_safe()
    configured = set(get_configured_models())
    available = set(get_available_models())

    active_rows = []
    active_ids: set[str] = set()
    specs_by_id = {}
    for spec in list_model_specs():
        specs_by_id[spec.id] = spec
        if spec.deprecated or not spec.enabled or is_model_retired(spec.id, retired):
            continue
        active_ids.add(spec.id)
        if spec.id in available:
            unavailable_reason = None
        elif spec.id in configured:
            unavailable_reason = "failing"
        else:
            unavailable_reason = "not_configured"
        entry = selection_for(spec.id, selection)
        active_rows.append({
            "id": spec.id,
            "wire_id": spec.wire_id,
            "display_name": spec.display_name,
            "provider_label": spec.provider_label,
            "instance_id": spec.instance_id,
            "session_compat_group": session_state_group(spec),
            "available": unavailable_reason is None,
            "unavailable_reason": unavailable_reason,
            # The levels the slot-effort dropdown offers (empty = the model
            # has no thinking sublevel) and the one marked as the default.
            "thinking_efforts": list(spec.thinking_efforts),
            "default_thinking_effort": spec.thinking_effort,
            **entry,
            # A stored level the model no longer lists reads as unset.
            "slot_effort": resolve_thinking_effort(spec, entry["slot_effort"]),
        })

    # Order retired models: known specs in registry/instance order first, then
    # any unknown/unlisted ids alphabetically so the table stays deterministic.
    retired_ids_set: set[str] = set(retired.keys()) | (referenced - active_ids)
    ordered_retired_ids: list[str] = [
        spec_id for spec_id in specs_by_id if spec_id in retired_ids_set
    ]
    remaining = sorted(retired_ids_set - set(ordered_retired_ids))
    ordered_retired_ids.extend(remaining)

    retired_rows = []
    for mid in ordered_retired_ids:
        spec = specs_by_id.get(mid) or resolve_model(mid)
        replacement = retired.get(mid)
        # Drop a stored replacement if its target is no longer an active row
        # (e.g. was later discontinued or disabled in Inference Providers).
        if replacement is not None and replacement not in active_ids:
            replacement = None
        retired_rows.append({
            "id": mid,
            "wire_id": spec.wire_id if spec else mid,
            "display_name": spec.display_name if spec else mid,
            "provider_label": spec.provider_label if spec else "Unknown provider",
            "instance_id": spec.instance_id if spec else None,
            "session_compat_group": session_state_group(spec) if spec else None,
            "replacement": replacement,
            "reason": _retired_model_reason(spec),
            "can_unretire": bool(
                spec is not None and spec.enabled and not spec.deprecated and spec.listed
            ),
            "in_use": mid in referenced,
        })

    return {
        "max_slots": MAX_TOP_LEVEL_SLOTS,
        "max_descriptor_length": MAX_DESCRIPTOR_LENGTH,
        "models": active_rows,
        "retired": retired_rows,
    }


@admin_router.get("/model-selection")
async def admin_get_model_selection(
    user: dict = Depends(require_admin),
):
    """The per-model selection settings (private/public top-level slots,
    descriptor, private/public usage flags) and retired models."""
    return await _model_selection_view()


class ModelSelectionEntry(BaseModel):
    id: str
    slot: Optional[int] = None
    public_slot: Optional[int] = None
    descriptor: str = ""
    # Thinking level the slotted pick is fixed to; None = the model's default.
    slot_effort: Optional[str] = None
    allow_private: bool = True
    allow_public: bool = True


class RetiredModelEntry(BaseModel):
    id: str
    replacement: Optional[str] = None


class ModelSelectionUpdate(BaseModel):
    # Full replacement: every listed active model gets exactly these settings,
    # unlisted active models are reset to unset, and ``retired`` replaces the
    # persisted retired-model map.
    models: list[ModelSelectionEntry]
    retired: list[RetiredModelEntry] = []


@admin_router.put("/model-selection")
async def admin_update_model_selection(
    body: ModelSelectionUpdate,
    user: dict = Depends(require_admin),
):
    """Replace the whole model selection (persisted in data/model_selection.json).

    Rejects unknown model ids, slots outside ``1..max_slots``, descriptors
    over the length cap, a slot effort the model does not list, duplicate
    slots within a menu, and invalid or session-incompatible retirement
    replacements (400). A slot for a visibility the model is not allowed in
    is cleared, not rejected. Takes effect on the next GET /app/api/config
    fetch and the next conversation turn.
    """
    from chat.llm.config import (
        are_models_session_compatible,
        resolve_model,
        resolve_thinking_effort,
    )
    from config.model_selection import (
        MAX_DESCRIPTOR_LENGTH,
        MAX_TOP_LEVEL_SLOTS,
        read_retired_models,
        save_model_selection,
    )

    def _bad(message: str) -> HTTPException:
        return HTTPException(
            status_code=400, detail={"error": "invalid_params", "message": message},
        )

    entries: dict[str, dict] = {}
    for entry in body.models:
        if entry.id in entries:
            raise _bad(f"Model listed twice: {entry.id}")
        spec = resolve_model(entry.id)
        if spec is None:
            raise HTTPException(
                status_code=400,
                detail={"error": "unknown_model", "message": f"Unknown model: {entry.id}"},
            )
        for slot in (entry.slot, entry.public_slot):
            if slot is not None and not 1 <= slot <= MAX_TOP_LEVEL_SLOTS:
                raise _bad(f"Slot must be between 1 and {MAX_TOP_LEVEL_SLOTS}: {entry.id}")
        if len(entry.descriptor.strip()) > MAX_DESCRIPTOR_LENGTH:
            raise _bad(
                f"Descriptor longer than {MAX_DESCRIPTOR_LENGTH} characters: {entry.id}"
            )
        slot_effort = (entry.slot_effort or "").strip().lower() or None
        if slot_effort is not None and resolve_thinking_effort(spec, slot_effort) is None:
            raise _bad(f"Thinking level {slot_effort!r} is not offered by {entry.id}")
        entries[entry.id] = {
            "slot": entry.slot,
            "public_slot": entry.public_slot,
            "descriptor": entry.descriptor,
            "slot_effort": slot_effort,
            "allow_private": entry.allow_private,
            "allow_public": entry.allow_public,
        }

    retired_seen: set[str] = set()
    for r in body.retired:
        if not r.id or not r.id.strip():
            raise _bad("Retired model id cannot be empty")
        if r.id in retired_seen:
            raise _bad(f"Retired model listed twice: {r.id}")
        if r.id in entries:
            raise _bad(f"Model cannot be both active and retired: {r.id}")
        retired_seen.add(r.id)

    referenced = await _list_referenced_models_safe()
    existing_retired = read_retired_models()
    retired_map: dict[str, str | None] = {}
    for r in body.retired:
        spec = resolve_model(r.id)
        repl_raw = (r.replacement or "").strip() or None
        if spec is None:
            if repl_raw is not None:
                raise _bad(
                    f"Cannot verify API session compatibility for unknown model: {r.id}"
                )
            if r.id not in referenced and r.id not in existing_retired:
                raise HTTPException(
                    status_code=400,
                    detail={"error": "unknown_model", "message": f"Unknown model: {r.id}"},
                )
            continue

        if repl_raw is not None:
            if repl_raw == r.id:
                raise _bad(f"Model {r.id} cannot replace itself")
            if repl_raw in retired_seen:
                raise _bad(
                    f"Replacement {repl_raw} for retired model {r.id} is itself retired"
                )
            repl_spec = resolve_model(repl_raw)
            if repl_spec is None:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "unknown_model",
                        "message": f"Unknown replacement model: {repl_raw}",
                    },
                )
            if repl_spec.deprecated or not repl_spec.enabled:
                raise _bad(
                    f"Replacement model must be an active enabled model: {repl_raw}"
                )
            if not are_models_session_compatible(r.id, repl_spec.id):
                raise _bad(
                    f"Replacement model {repl_spec.display_name} is not API "
                    f"session-state compatible with {spec.display_name}"
                )
            retired_map[r.id] = repl_spec.id
        else:
            # Active models explicitly retired by the admin are stored even
            # without a replacement; already-deprecated/disabled models only
            # need a persisted entry once a replacement is chosen.
            if spec.enabled and not spec.deprecated and spec.listed:
                retired_map[r.id] = None

    try:
        stored = save_model_selection(entries, retired=retired_map)
    except ValueError as exc:
        raise _bad(str(exc))
    logger.info(
        "[admin] %s updated model selection: %d slotted, %d restricted, %d retired",
        user["email"],
        sum(1 for e in stored.values() if e["slot"] is not None or e["public_slot"] is not None),
        sum(1 for e in stored.values() if not (e["allow_private"] and e["allow_public"])),
        len(retired_map),
    )
    return await _model_selection_view()


# ---------------------------------------------------------------------------
# Inference providers (Settings > Inference Providers)
# ---------------------------------------------------------------------------


def _model_view(spec, statuses: dict) -> dict:
    """One model row for the admin cards.

    ``id`` is the stored (qualified) id, ``wire_id`` the string sent to the
    API -- the UI shows ``wire_id`` as the primary label. ``status`` is the
    latest model-health verdict from the store (populated by the startup
    sweep and admin rechecks), or None when the model was never checked.
    ``discontinued_on`` is the provider's announced shutdown date (registry
    metadata, Vertex only); past that date the model is deprecated and
    no longer listed here at all. ``tee`` is the NEAR AI catalog's
    enclave / proxy label from the model's snapshot (None elsewhere).
    """
    return {
        "id": spec.id,
        "wire_id": spec.wire_id,
        "display_name": spec.display_name,
        "family": spec.family,
        "enabled": spec.enabled,
        "max_input_tokens": spec.max_input_tokens,
        "discontinued_on": spec.discontinued_on,
        "tee": spec.tee,
        "status": statuses.get(spec.id),
    }


def _vertex_status() -> dict:
    """The Vertex card: detected environment + the fixed catalog with the
    admin's enabled/disabled state (deprecated models omitted)."""
    from chat.llm.config import list_model_specs
    from chat.llm.health import get_model_health_store
    from config.inference_providers import vertex_environment_status

    statuses = get_model_health_store().get_all()
    vertex = vertex_environment_status()
    return {
        "provider": "vertex",
        "label": "Google Vertex AI",
        "kind": "detected",
        "configured": vertex["configured"],
        "detail": vertex,
        "models": [
            _model_view(spec, statuses)
            for spec in list_model_specs()
            if spec.instance_id is None and not spec.deprecated
        ],
    }


def _instance_status(instance: dict) -> dict:
    """One provider-instance card (key masked)."""
    from chat.llm.config import list_model_specs
    from chat.llm.health import get_model_health_store
    from config.inference_providers import (
        INSTANCE_KINDS,
        effective_api_key,
        instance_configured,
        is_region_kind,
    )

    statuses = get_model_health_store().get_all()
    kind = INSTANCE_KINDS[instance["kind"]]
    api_key, source = effective_api_key(instance["id"])
    return {
        "id": instance["id"],
        "kind": instance["kind"],
        "kind_label": kind["label"],
        "label": instance["label"],
        "configured": instance_configured(instance),
        "source": source,
        "credentials": {"api_key_set": api_key is not None},
        "hint": kind["hint"],
        "key_required": kind["key_required"],
        # Self-hosted endpoints only; null for fixed-upstream kinds
        "base_url": instance.get("base_url") if kind["endpoint"] else None,
        "api_type": instance.get("api_type") if kind["endpoint"] else None,
        # Regional cloud providers only (Amazon Bedrock); null elsewhere
        "region": instance.get("region") if is_region_kind(instance["kind"]) else None,
        "project_id": instance.get("project_id") if is_region_kind(instance["kind"]) else None,
        "models": [
            _model_view(spec, statuses)
            for spec in list_model_specs()
            if spec.instance_id == instance["id"]
        ],
    }


def _instance_or_404(instance_id: str) -> dict:
    from config.inference_providers import get_instance, is_valid_instance_id

    instance = get_instance(instance_id) if is_valid_instance_id(instance_id) else None
    if instance is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "unknown_instance",
                "message": f"Unknown inference provider instance: {instance_id}",
            },
        )
    return instance


@admin_router.get("/inference-providers")
async def admin_list_inference_providers(
    user: dict = Depends(require_admin),
):
    """List inference providers: the detected Vertex environment with its
    fixed model catalog, plus every configured provider instance.

    The Vertex entry's credentials are display-only (detected from the
    environment and server_config.json); its per-model enabled flags are
    editable via PUT /admin/inference-providers/vertex. Instance entries
    never include the key itself.
    """
    from chat.llm.model_setup import provider_kind_views
    from config.inference_providers import list_instances

    kinds, api_types = provider_kind_views()
    return {
        "vertex": _vertex_status(),
        "instances": [_instance_status(inst) for inst in list_instances()],
        # The kind roster for the composer's model setup card
        # (ModelSetupCard.tsx) and the API types a self-hosted instance can
        # speak; see provider_kind_views().
        "kinds": kinds,
        "api_types": api_types,
    }


class VertexModelsUpdate(BaseModel):
    # Full replacement of the disabled set (Vertex registry ids).
    disabled_models: list[str]


@admin_router.put("/inference-providers/vertex")
async def admin_update_vertex_models(
    body: VertexModelsUpdate,
    user: dict = Depends(require_admin),
):
    """Replace the set of Vertex models an admin has disabled.

    Disabled models vanish from the picker and are skipped by every health
    sweep; existing conversations keep running on them. Models that just
    became enabled are rechecked in the background so a stale failing
    verdict cannot keep them hidden.
    """
    from chat.llm.config import MODEL_REGISTRY
    from chat.llm.health import schedule_model_rechecks
    from config.inference_providers import (
        set_vertex_disabled_models,
        vertex_disabled_models,
    )

    unknown = sorted(set(body.disabled_models) - set(MODEL_REGISTRY))
    if unknown:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "unknown_model",
                "message": f"Not Vertex registry models: {unknown}",
            },
        )
    previously_disabled = vertex_disabled_models()
    disabled = set(set_vertex_disabled_models(body.disabled_models))
    re_enabled = [m for m in MODEL_REGISTRY if m in previously_disabled and m not in disabled]
    if re_enabled:
        from chat.llm.config import get_configured_models

        configured = set(get_configured_models())
        schedule_model_rechecks([m for m in re_enabled if m in configured])
    logger.info(
        "[admin] %s set Vertex disabled models to %s", user["email"], sorted(disabled),
    )
    return _vertex_status()


class InstanceCreate(BaseModel):
    kind: str = "openrouter"
    label: str = ""


@admin_router.post("/inference-providers/instances")
async def admin_create_inference_instance(
    body: InstanceCreate,
    user: dict = Depends(require_admin),
):
    """Add an empty provider instance (no key/endpoint, no models yet).

    The id is server-generated (``openrouter``, ``openrouter-2``, ...,
    ``local``, ``local-2``, ...); the admin then saves a key or server URL
    and picks models via the PUT endpoint.
    """
    from config.inference_providers import INSTANCE_KINDS, new_instance_id, upsert_instance

    if body.kind not in INSTANCE_KINDS:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "unknown_kind",
                "message": f"Unknown inference provider kind: {body.kind}",
            },
        )
    instance = upsert_instance({
        "id": new_instance_id(body.kind),
        "kind": body.kind,
        "label": body.label,
        "models": [],
    })
    logger.info("[admin] %s created inference instance %s", user["email"], instance["id"])
    return _instance_status(instance)


class InstanceModelUpdate(BaseModel):
    id: str
    enabled: bool = True
    # Optional per-model overrides (self-hosted models, whose servers
    # publish no friendly name): omitted = keep the stored snapshot.
    name: Optional[str] = None
    context_length: Optional[int] = None


class InstanceUpdate(BaseModel):
    # Every field is optional: omitted = keep. An empty api_key also keeps
    # the currently stored key so the masked read endpoint round-trips
    # without ever sending the key back out.
    label: Optional[str] = None
    api_key: Optional[str] = None
    # Self-hosted endpoints only (400 on other kinds).
    base_url: Optional[str] = None
    api_type: Optional[str] = None
    # Regional cloud providers only (Amazon Bedrock; 400 on other kinds).
    region: Optional[str] = None
    project_id: Optional[str] = None
    # Full replacement of the model list, in display order.
    models: Optional[list[InstanceModelUpdate]] = None


@admin_router.put("/inference-providers/instances/{instance_id}")
async def admin_update_inference_instance(
    instance_id: str,
    body: InstanceUpdate,
    user: dict = Depends(require_admin),
):
    """Update an instance's label, API key, endpoint and/or model list.

    Models new to the instance get their metadata (name, context/output
    limits, pricing) snapshotted from the cached OpenRouter catalog, the
    cached Fireworks catalog (fetched with the instance's key) or, for a
    self-hosted instance, from what its server reports right now; entries
    no catalog lists are kept as custom ids with conservative defaults.
    Models already on the instance keep their stored snapshot except for
    ``pricing``, which is refreshed from the cached catalog when it lists
    the model with a price (self-hosted instances are not asked -- their
    pricing is a fixed zero); a changed price retires the old snapshot into
    the model's ``pricing_history`` (``upsert_instance``) so earlier calls
    stay priced at it. Per-model ``name`` / ``context_length`` overrides in the
    list replace the stored snapshot values (self-hosted servers publish
    no friendly names, and the Ollama context length is what the provider
    requests per call). A key or endpoint change drops cached SDK clients
    -- and, since the API type picks the provider class, the cached
    provider object -- so the next session uses the new settings, and
    every enabled model of the instance is rechecked in the background (a
    failing verdict recorded under the old settings or before the model
    existed would otherwise keep it hidden from the picker).

    Models new to the instance also start out **not allowed in private
    conversations**: their Model Selection entry is written with
    ``allow_private`` off (``restrict_new_models``), so a provider added
    for public-project use cannot receive private conversations' data
    until an admin allows the model in Settings > Model Selection.
    """
    from chat.llm.config import drop_provider_instance, reset_provider_client_caches
    from chat.llm.health import get_model_health_store, schedule_model_rechecks
    from config.inference_providers import (
        INSTANCE_KINDS,
        LOCAL_API_TYPES,
        effective_api_key,
        is_region_kind,
        normalize_aws_region,
        normalize_base_url,
        normalize_bedrock_project_id,
        qualify_model_id,
        read_inference_credentials,
        upsert_instance,
        write_inference_credentials,
    )
    from config.model_selection import restrict_new_models

    instance = _instance_or_404(instance_id)
    kind = INSTANCE_KINDS[instance["kind"]]
    key_changed = False
    endpoint_changed = False

    if body.label is not None:
        instance["label"] = body.label

    if body.region is not None:
        if not is_region_kind(instance["kind"]):
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_params",
                    "message": f"{kind['label']} instances do not use a region.",
                },
            )
        region = normalize_aws_region(body.region)
        if region is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_params",
                    "message": f"Invalid AWS region: {body.region!r} (expected e.g. us-east-1).",
                },
            )
        endpoint_changed = endpoint_changed or region != instance.get("region")
        instance["region"] = region

    if body.project_id is not None:
        if not is_region_kind(instance["kind"]):
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_params",
                    "message": f"{kind['label']} instances do not use a project identifier.",
                },
            )
        raw_project = body.project_id.strip()
        if raw_project:
            project_id = normalize_bedrock_project_id(raw_project)
            if project_id is None:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "invalid_params",
                        "message": f"Invalid Bedrock project identifier: {raw_project!r}.",
                    },
                )
        else:
            project_id = None
        endpoint_changed = endpoint_changed or project_id != instance.get("project_id")
        instance["project_id"] = project_id

    if body.base_url is not None or body.api_type is not None:
        if not kind["endpoint"]:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_params",
                    "message": f"{kind['label']} instances have a fixed endpoint.",
                },
            )
        if body.base_url is not None:
            base_url = normalize_base_url(body.base_url)
            if base_url is None:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "invalid_params",
                        "message": "base_url must be an http:// or https:// server URL.",
                    },
                )
            endpoint_changed = endpoint_changed or base_url != instance.get("base_url")
            instance["base_url"] = base_url
        if body.api_type is not None:
            if body.api_type not in LOCAL_API_TYPES:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "invalid_params",
                        "message": f"Unknown api_type: {body.api_type} "
                                   f"(one of {sorted(LOCAL_API_TYPES)}).",
                    },
                )
            endpoint_changed = endpoint_changed or body.api_type != instance.get("api_type")
            instance["api_type"] = body.api_type

    if body.api_key is not None:
        api_key = body.api_key.strip()
        if api_key:
            config = dict(read_inference_credentials(instance_id) or {})
            config["api_key"] = api_key
            write_inference_credentials(instance_id, config)
            key_changed = True
        elif (
            kind["key_required"]
            and not effective_api_key(instance_id)[0]
            and body.models is None and body.label is None
            and body.region is None and body.project_id is None
        ):
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "invalid_params",
                    "message": "api_key is required (no stored key to keep).",
                },
            )

    removed_ids: list[str] = []
    added_ids: list[str] = []
    models_recheck_needed = False
    if body.models is not None:
        existing = {m["id"]: m for m in instance["models"]}
        wanted: list[dict] = []
        seen: set[str] = set()
        requested = [m.id.strip() for m in body.models if m.id.strip()]
        new_wire_ids = [wire_id for wire_id in requested if wire_id not in existing]
        # Existing models re-read only their price (the catalog is cached,
        # so this never costs a network round trip); a self-hosted server
        # is not probed for models it already lists.
        refresh_wire_ids = (
            [wire_id for wire_id in requested if wire_id in existing]
            if kind["catalog"] != "server" else []
        )
        snapshots = await _catalog_snapshots(instance, new_wire_ids + refresh_wire_ids)
        for item in body.models:
            wire_id = item.id.strip()
            if not wire_id or wire_id in seen:
                continue
            seen.add(wire_id)
            if wire_id in existing:
                base = dict(existing[wire_id])
                refreshed = (snapshots.get(wire_id) or {}).get("pricing")
                if refreshed is not None:
                    base["pricing"] = refreshed
            else:
                base = {"id": wire_id, **(snapshots.get(wire_id) or {})}
            entry = {**base, "enabled": item.enabled}
            if item.name is not None and item.name.strip():
                entry["name"] = item.name.strip()
            if item.context_length is not None:
                if item.context_length <= 0:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "error": "invalid_params",
                            "message": "context_length must be a positive token count.",
                        },
                    )
                entry["context_length"] = item.context_length
            if wire_id not in existing:
                if entry["enabled"]:
                    models_recheck_needed = True
            else:
                was_enabled = existing[wire_id].get("enabled", True)
                prev_context = existing[wire_id].get("context_length")
                if (not was_enabled and entry["enabled"]) or (
                    entry["enabled"] and entry.get("context_length") != prev_context
                ):
                    models_recheck_needed = True
            wanted.append(entry)
        removed_ids = [
            qualify_model_id(instance_id, wire_id)
            for wire_id in existing if wire_id not in seen
        ]
        added_ids = [
            qualify_model_id(instance_id, m["id"]) for m in wanted if m["id"] not in existing
        ]
        instance["models"] = wanted

    instance = upsert_instance(instance)

    if added_ids:
        restricted = restrict_new_models(added_ids)
        if restricted:
            logger.info(
                "[admin] new models of instance %s start private-disallowed: %s",
                instance_id, restricted,
            )
    if removed_ids:
        await get_model_health_store().forget(removed_ids)
    if key_changed or endpoint_changed:
        reset_provider_client_caches()
    if endpoint_changed:
        drop_provider_instance(kind["provider"], instance_id)
    if key_changed or endpoint_changed or models_recheck_needed:
        from chat.llm.config import get_configured_models

        prefix = f"{instance_id}:"
        schedule_model_rechecks([
            m for m in get_configured_models() if m.startswith(prefix)
        ])

    logger.info("[admin] %s updated inference instance %s", user["email"], instance_id)
    return _instance_status(instance)


async def _catalog_snapshots(instance: dict, wire_ids: list[str]) -> dict[str, dict]:
    """Catalog metadata for ``wire_ids`` (defaults per unlisted id).

    Cached catalogs (OpenRouter, Fireworks, NEAR AI, TrustedRouter and the
    direct-API vendor lists) are served without a refresh so a save never
    blocks on the network beyond the first fetch; self-hosted instances ask
    their server (a short live request). An unreachable catalog/server just
    means custom-id defaults -- for a self-hosted instance the zero pricing
    and, on Ollama, the default context. Dispatch:
    ``chat.llm.model_setup.fetch_instance_catalog``.
    """
    if not wire_ids:
        return {}
    import asyncio

    from chat.llm.model_setup import fetch_instance_catalog
    from chat.llm.openrouter_catalog import catalog_snapshot
    from config.inference_providers import DEFAULT_BEDROCK_REGION, INSTANCE_KINDS

    catalog = await fetch_instance_catalog(instance)
    source = INSTANCE_KINDS[instance["kind"]]["catalog"]
    if source == "server":
        from chat.llm.local_catalog import default_snapshot

        return {
            wire_id: catalog_snapshot(catalog["models"], wire_id) or default_snapshot(instance)
            for wire_id in wire_ids
        }
    if source == "bedrock":
        from chat.llm.bedrock_catalog import fallback_snapshot
        from chat.llm.bedrock_pricing import get_region_pricing, lookup_pricing

        region = instance.get("region") or DEFAULT_BEDROCK_REGION
        pricing_index = await asyncio.to_thread(get_region_pricing, region)
        out: dict[str, dict] = {}
        for wire_id in wire_ids:
            snap = catalog_snapshot(catalog["models"], wire_id)
            if snap is None:
                snap = fallback_snapshot(wire_id)
            else:
                snap = dict(snap)
            dynamic_pricing = lookup_pricing(
                pricing_index, wire_id, model_name=snap.get("name", ""),
            )
            if dynamic_pricing is not None:
                snap["pricing"] = dynamic_pricing
            out[wire_id] = snap
        return out
    return {
        wire_id: catalog_snapshot(catalog["models"], wire_id) or {}
        for wire_id in wire_ids
    }


@admin_router.get("/inference-providers/instances/{instance_id}/catalog")
async def admin_instance_catalog(
    instance_id: str,
    q: str = "",
    limit: int = 20,
    refresh: bool = False,
    user: dict = Depends(require_admin),
):
    """Typeahead candidates from an instance's OWN model catalog, filtered
    like the OpenRouter catalog search: ``{models, error}``.

    - Self-hosted instances: the models the server reports right now
      (``/v1/models`` or Ollama's ``/api/tags``). Not cached -- what a
      local box serves changes whenever a model is loaded or pulled.
      ``error`` is set (and ``models`` empty) when the server cannot be
      reached; an instance with no base URL yet answers the same way.
    - Fireworks, Anthropic, OpenAI and Gemini instances: the vendor's
      model list fetched with the instance's stored key (cached 24h,
      ``refresh=true`` re-fetches); a missing or rejected key sets
      ``error`` with the stale cache -- or an empty list -- so custom-id
      entry still works.
    - NEAR AI and TrustedRouter instances: the router's public model list
      (cached 24h, ``refresh=true`` re-fetches), served whether or not a
      key is saved yet; a failed fetch sets ``error`` with the stale cache
      or an empty list. NEAR AI rows carry their ``tee`` label.

    400 for kinds whose typeahead is the shared OpenRouter catalog
    (``GET /admin/inference-providers/openrouter/catalog``). Dispatch:
    ``chat.llm.model_setup.fetch_instance_catalog``.
    """
    from chat.llm.model_setup import fetch_instance_catalog
    from chat.llm.openrouter_catalog import search_catalog
    from config.inference_providers import INSTANCE_KINDS

    instance = _instance_or_404(instance_id)
    if INSTANCE_KINDS[instance["kind"]]["catalog"] == "openrouter":
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_params",
                "message": "This instance kind uses the shared OpenRouter catalog.",
            },
        )
    limit = max(1, min(limit, 100))
    result = await fetch_instance_catalog(instance, refresh)
    return {
        "models": search_catalog(result["models"], q, limit),
        "error": result["error"],
    }


@admin_router.delete("/inference-providers/instances/{instance_id}")
async def admin_delete_inference_instance(
    instance_id: str,
    user: dict = Depends(require_admin),
):
    """Remove an instance: its config entry, its credential file, its
    cached provider object and its models' health verdicts.

    Conversations and routines that reference the instance's models keep
    their ids; a new turn on one fails at send time with a clear
    "not configured" error, the same as after a revoked key.
    """
    from chat.llm.config import drop_provider_instance
    from chat.llm.health import get_model_health_store
    from config.inference_providers import (
        INSTANCE_KINDS,
        delete_instance,
        qualify_model_id,
    )

    instance = _instance_or_404(instance_id)
    delete_instance(instance_id)
    drop_provider_instance(INSTANCE_KINDS[instance["kind"]]["provider"], instance_id)
    await get_model_health_store().forget([
        qualify_model_id(instance_id, m["id"]) for m in instance["models"]
    ])
    logger.info("[admin] %s deleted inference instance %s", user["email"], instance_id)
    return {"success": True}


@admin_router.get("/inference-providers/openrouter/catalog")
async def admin_openrouter_catalog(
    q: str = "",
    limit: int = 20,
    refresh: bool = False,
    user: dict = Depends(require_admin),
):
    """Typeahead candidates from the cached OpenRouter model catalog.

    Substring match on wire id and name (id-prefix hits first), at most
    ``limit`` rows. ``refresh=true`` forces a re-fetch. When the catalog
    cannot be fetched and nothing is cached, ``models`` is empty and
    ``error`` explains why -- the UI then offers custom-id entry only.
    """
    import asyncio

    from chat.llm.openrouter_catalog import get_catalog, search_catalog

    catalog = await asyncio.to_thread(get_catalog, refresh)
    limit = max(1, min(limit, 100))
    return {
        "models": search_catalog(catalog["models"], q, limit),
        "fetched_at": catalog["fetched_at"],
        "stale": catalog["stale"],
        "error": catalog["error"],
    }


class QuickSetupRequest(BaseModel):
    kind: str
    # Key-holding kinds
    api_key: Optional[str] = None
    # Self-hosted kind
    base_url: Optional[str] = None
    api_type: Optional[str] = None
    # Regional cloud providers (Amazon Bedrock)
    region: Optional[str] = None
    project_id: Optional[str] = None


@admin_router.post("/inference-providers/quick-setup")
async def admin_quick_setup_inference(
    body: QuickSetupRequest,
    user: dict = Depends(require_admin),
):
    """Connect a provider from one credential and make its models usable --
    the composer's first-run model setup card (shown to admins while no
    model is available). The work is ``quick_setup_provider()`` in
    chat/llm/model_setup.py, shared with the first-run setup screen.

    Returns ``{instance, added, check, catalog_error}``: the instance card
    payload, the qualified ids added, the first model's health verdict
    (None when the kind had nothing to suggest -- the card then sends the
    admin to Settings to pick models) and the catalog fetch error, if any.
    """
    from chat.llm.model_setup import QuickSetupError, quick_setup_provider

    try:
        result = await quick_setup_provider(
            body.kind, api_key=body.api_key or "", base_url=body.base_url or "",
            api_type=body.api_type or "", region=body.region or "",
            project_id=body.project_id or "",
        )
    except QuickSetupError as exc:
        raise HTTPException(status_code=400, detail={"error": exc.code, "message": str(exc)})
    check = result["check"]
    logger.info(
        "[admin] %s quick-set-up inference instance %s (%s): added %s, check %s",
        user["email"], result["instance"]["id"], body.kind, result["added"],
        "n/a" if check is None else ("ok" if check["ok"] else check["error"]),
    )
    return {**result, "instance": _instance_status(result["instance"])}


class InferenceModelTestRequest(BaseModel):
    model: str


@admin_router.post("/inference-providers/test-model")
async def admin_test_inference_model(
    body: InferenceModelTestRequest,
    user: dict = Depends(require_admin),
):
    """Re-run the live health check for one model and update the store.

    Backs the per-model recheck in Settings > Inference Providers: a model
    can look configured (credentials present, project set) yet still fail at
    send time -- most commonly a Claude model never enabled in Vertex Model
    Garden, or exhausted quota. The verdict is recorded in the server-global
    model-health store (the same one the startup sweep fills) and returned as
    ``{model, ok, error, checked_at}``; failures come back as data with the
    provider's explanation extracted, not as an HTTP error. Disabled models
    are never checked (400).
    """
    from chat.llm.config import resolve_model
    from chat.llm.health import get_model_health_store

    spec = resolve_model(body.model)
    if spec is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "unknown_model",
                "message": f"Unknown model: {body.model}",
            }
        )
    if not spec.enabled:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "model_disabled",
                "message": f"Model {body.model} is disabled; enable it to check it.",
            }
        )
    result = await get_model_health_store().run_check(spec.id)
    logger.info(
        "[admin] %s health-checked model %s: %s",
        user["email"], spec.id, "ok" if result["ok"] else result["error"],
    )
    return result


# Intentionally mounted on ``router`` (outside ``admin_router``): must stay
# outside both ``forbid_impersonation`` and ``require_admin`` so an admin can
# always exit impersonation regardless of the target user's role or admission.
@router.post("/admin/stop-impersonation")
async def admin_stop_impersonation(
    request: Request,
):
    """Stop impersonating and return to the admin's own session.

    Reads the current cookie to extract the impersonator's user ID,
    then sets a new cookie with just the admin's identity.
    """
    signed_cookie = request.cookies.get(COOKIE_NAME)
    if not signed_cookie:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "not_authenticated",
                "message": "No session cookie found.",
            }
        )

    # Leaving impersonation must work even if the target loses admission.
    user = await get_user_from_cookie(signed_cookie, require_admission=False)
    if not user:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "not_authenticated",
                "message": "Invalid session.",
            }
        )

    impersonator_uid = user.get("_impersonator_uid")
    if not impersonator_uid:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "not_impersonating",
                "message": "Not currently impersonating.",
            }
        )

    logger.info(
        "[admin] %s stopped impersonating %s",
        user.get("_impersonator_email", "unknown"),
        user["email"],
    )

    # Create a normal (non-impersonation) cookie for the admin, under the
    # admin's current session epoch. Under password sign-in it is bound to
    # the admin's password again, exactly like the cookie they signed in
    # with.
    admin_user = await get_user_by_id(impersonator_uid)
    if admin_user is None:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "not_authenticated",
                "message": "Invalid session.",
            }
        )
    from chat.auth import require_user_allowed
    require_user_allowed(admin_user)
    password_fp = admin_user.get("password_fp") if is_password_login() else None
    return set_session_cookie(JSONResponse({"success": True}), admin_user, password_fp)


# ---------------------------------------------------------------------------
# Sign-in method + email/password account management
# ---------------------------------------------------------------------------

@admin_router.get("/sign-in")
async def admin_get_sign_in(
    user: dict = Depends(require_admin),
):
    """Sign-in method status for the admin Settings > Sign-in section."""
    from auth.config import google_login_configured, login_method
    from auth.mailer import smtp_configured
    return {
        "login_method": login_method(),
        "google_oauth_configured": google_login_configured(),
        "smtp_configured": smtp_configured(),
    }


class LoginMethodUpdate(BaseModel):
    login_method: str


@admin_router.put("/sign-in/login-method")
async def admin_set_login_method(
    body: LoginMethodUpdate,
    user: dict = Depends(require_admin),
):
    """Switch the deployment from password sign-in to Google sign-in.

    One-way from the UI: accounts are keyed by email, so every user keeps
    their account and signs in with the Google account of the same address.
    Password-issued sessions end immediately (see get_user_from_cookie).
    Requires Google OAuth client credentials so the switch cannot lock
    everyone out; going back to password sign-in is a deliberate
    server_config.json edit (``"login_method": "password"``).
    """
    from auth.config import LOGIN_METHOD_GOOGLE, google_login_configured, login_method
    from config.server_config import update_server_config

    if body.login_method != LOGIN_METHOD_GOOGLE:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "unsupported_switch",
                "message": 'Only switching to Google sign-in is supported here. To go back '
                           'to password sign-in, set "login_method": "password" in '
                           'server_config.json.',
            },
        )
    if login_method() == LOGIN_METHOD_GOOGLE:
        return {"login_method": LOGIN_METHOD_GOOGLE}
    if not google_login_configured():
        raise HTTPException(
            status_code=400,
            detail={
                "error": "google_oauth_not_configured",
                "message": "Configure the Google OAuth client under Service Credentials first.",
            },
        )
    update_server_config({"login_method": LOGIN_METHOD_GOOGLE})
    logger.warning("[admin] %s switched the sign-in method to Google", user["email"])
    return {"login_method": LOGIN_METHOD_GOOGLE}


class PasswordLinkRequest(BaseModel):
    email: str
    send_email: bool = False


@admin_router.post("/sign-in/password-links")
async def admin_create_password_link(
    body: PasswordLinkRequest,
    request: Request,
    user: dict = Depends(require_admin),
):
    """Issue a set-password link: invites a new user or resets an existing
    user's password. The link is returned for the admin to hand over and,
    when asked and outgoing email is configured, also emailed.

    An address outside the admission policy is added to
    ``allowed_login_emails`` in server_config.json: inviting someone is how
    an admin grants them access on a password deployment.
    """
    from auth.config import allowed_login_emails
    from auth.mailer import MailerError, send_email, smtp_configured
    from auth.password_login import (
        invite_email_body,
        is_valid_email,
        issue_password_link,
        normalize_email,
    )
    from chat.auth import check_user_allowed
    from config.server_config import load_server_config, update_server_config
    from db.user_store import get_user_by_email

    if not is_password_login():
        raise HTTPException(
            status_code=400,
            detail={
                "error": "password_login_disabled",
                "message": "Password sign-in is not enabled on this deployment.",
            },
        )
    email = normalize_email(body.email)
    if not is_valid_email(email):
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_email", "message": "Enter a valid email address."},
        )

    added_to_allowed = False
    if not check_user_allowed(email):
        raw = load_server_config().get("allowed_login_emails")
        current = list(raw) if isinstance(raw, list) else []
        if email not in allowed_login_emails():
            update_server_config({"allowed_login_emails": current + [email]})
        added_to_allowed = True
        logger.info("[admin] %s added %s to allowed_login_emails", user["email"], email)

    account_exists = await get_user_by_email(email) is not None
    url, _ = await issue_password_link(request, email, "invite")
    logger.info(
        "[admin] %s issued a set-password link for %s (%s)",
        user["email"], email, "reset" if account_exists else "invite",
    )

    emailed = False
    email_error = None
    if body.send_email:
        if not smtp_configured():
            email_error = "Outgoing email (SMTP) is not configured."
        else:
            subject, text = invite_email_body(url, account_exists)
            try:
                await send_email(email, subject, text)
                emailed = True
            except MailerError as exc:
                email_error = str(exc)

    return {
        "email": email,
        "url": url,
        "account_exists": account_exists,
        "emailed": emailed,
        "email_error": email_error,
        "added_to_allowed_emails": added_to_allowed,
    }
