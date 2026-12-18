"""Action request data access layer."""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import and_, delete, func, or_, select, update

from db.engine import AsyncSessionLocal
from db.models import (
    ActionRequest, ActionRequestStatus, Conversation, Routine, Project, AutoProject,
)


async def create_action_request(
    user_id: int,
    conversation_id: str,
    request_type: str,
    params: dict,
    reasoning: str,
) -> dict:
    """Create a new action request. Returns dict with the new auto-increment id."""
    async with AsyncSessionLocal() as db:
        req = ActionRequest(
            user_id=user_id,
            conversation_id=conversation_id,
            request_type=request_type,
            params=params,
            reasoning=reasoning,
        )
        db.add(req)
        await db.commit()
        await db.refresh(req)
        return _request_to_dict(req)


async def get_action_request(user_id: int, request_id: int) -> Optional[dict]:
    """Get a specific action request by ID, scoped to user."""
    async with AsyncSessionLocal() as db:
        req = await db.get(ActionRequest, request_id)
        if req and req.user_id == user_id:
            return _request_to_dict(req)
        return None


async def get_action_request_owners(request_ids) -> dict[int, int]:
    """``{request_id: user_id}`` for each existing request id, ANY user.

    Not user-scoped on purpose: Quest Docs attributes a write recorded as
    ``action_request:<id>`` to whoever proposed and approved that card (the
    doc owner, or a write-share recipient). Returns ids only, never request
    content. One query per 500 ids; unknown ids are simply absent.
    """
    ids = sorted({
        rid for rid in request_ids
        if isinstance(rid, int) and not isinstance(rid, bool)
    })
    owners: dict[int, int] = {}
    if not ids:
        return owners
    async with AsyncSessionLocal() as db:
        for i in range(0, len(ids), 500):
            result = await db.execute(
                select(ActionRequest.id, ActionRequest.user_id)
                .where(ActionRequest.id.in_(ids[i:i + 500]))
            )
            for rid, uid in result.all():
                owners[rid] = uid
    return owners


async def get_action_request_conversations(user_id: int, request_ids) -> dict[int, str]:
    """``{request_id: conversation_id}`` for ``user_id``'s own requests among
    ``request_ids``.

    Quest Docs links an approved card's write (``action_request:<id>``) to
    the conversation that proposed it, for the owner of that conversation
    only: other users' cards and unknown ids are simply absent. One query
    per 500 ids.
    """
    ids = sorted({
        rid for rid in request_ids
        if isinstance(rid, int) and not isinstance(rid, bool)
    })
    conversations: dict[int, str] = {}
    if not ids:
        return conversations
    async with AsyncSessionLocal() as db:
        for i in range(0, len(ids), 500):
            result = await db.execute(
                select(ActionRequest.id, ActionRequest.conversation_id)
                .where(
                    ActionRequest.user_id == user_id,
                    ActionRequest.id.in_(ids[i:i + 500]),
                )
            )
            for rid, conversation_id in result.all():
                if conversation_id:
                    conversations[rid] = conversation_id
    return conversations


async def list_action_requests(
    user_id: int,
    status: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> list[dict]:
    """List action requests for a user, optionally filtered by status/conversation."""
    async with AsyncSessionLocal() as db:
        stmt = select(ActionRequest).where(ActionRequest.user_id == user_id)
        if status:
            stmt = stmt.where(ActionRequest.status == status)
        if conversation_id:
            stmt = stmt.where(ActionRequest.conversation_id == conversation_id)
        stmt = stmt.order_by(ActionRequest.created_at.desc())
        result = await db.execute(stmt)
        requests = result.scalars().all()
        return [_request_to_dict(r) for r in requests]


async def resolve_action_request(
    user_id: int,
    request_id: int,
    new_status: str,
    result: Optional[dict] = None,
) -> Optional[dict]:
    """Atomically claim an OPEN action request for one terminal outcome.

    The transition is a single conditional ``UPDATE ... WHERE status =
    'open'`` so two racing resolutions (double-click, two tabs, deny vs
    approve) can never both win: exactly one caller gets the updated dict,
    every other caller gets ``None`` and must skip its side effects.
    """
    async with AsyncSessionLocal() as db:
        stmt = (
            update(ActionRequest)
            .where(
                ActionRequest.id == request_id,
                ActionRequest.user_id == user_id,
                ActionRequest.status == ActionRequestStatus.OPEN,
            )
            .values(
                status=new_status,
                result=result,
                resolved_at=datetime.now(timezone.utc),
            )
        )
        rows = await db.execute(stmt)
        if rows.rowcount != 1:
            await db.rollback()
            return None
        await db.commit()
        req = await db.get(ActionRequest, request_id)
        return _request_to_dict(req)


async def stop_open_action_requests_for_conversations(
    user_id: int,
    conversation_ids,
    *,
    reason: str = "autoproject_run_deleted",
) -> list[int]:
    """Close every OPEN request of ``user_id`` in ``conversation_ids`` as
    ``stopped`` with ``result = {"stopped": True, "reason": reason}``.

    For conversations about to be deleted (an AutoProject or one of its runs):
    ``action_requests`` has no foreign key on ``conversation_id``, so their
    open cards would otherwise stay in the inbox, and approving one later
    would execute the write with no conversation behind it. One conditional
    ``UPDATE ... WHERE status = 'open'`` per 500 conversations, so a card
    resolved concurrently keeps its outcome.

    Returns:
        The ids of the requests this call closed.
    """
    ids = list(dict.fromkeys(cid for cid in conversation_ids if cid))
    if not ids:
        return []
    now = datetime.now(timezone.utc)
    closed: list[int] = []
    async with AsyncSessionLocal() as db:
        for i in range(0, len(ids), 500):
            rows = await db.execute(
                update(ActionRequest)
                .where(
                    ActionRequest.user_id == user_id,
                    ActionRequest.conversation_id.in_(ids[i:i + 500]),
                    ActionRequest.status == ActionRequestStatus.OPEN,
                )
                .values(
                    status=ActionRequestStatus.STOPPED,
                    result={"stopped": True, "reason": reason},
                    resolved_at=now,
                )
                .returning(ActionRequest.id)
                .execution_options(synchronize_session=False)
            )
            closed.extend(rows.scalars().all())
        await db.commit()
    return sorted(closed)


async def delete_all_user_action_requests(user_id: int) -> int:
    """Delete all action requests for a user (account deletion)."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            delete(ActionRequest).where(ActionRequest.user_id == user_id)
        )
        await db.commit()
        return result.rowcount


async def count_action_requests(user_id: int, status: Optional[str] = None) -> int:
    """Count action requests for a user, optionally filtered by status."""
    async with AsyncSessionLocal() as db:
        stmt = select(func.count(ActionRequest.id)).where(
            ActionRequest.user_id == user_id
        )
        if status:
            stmt = stmt.where(ActionRequest.status == status)
        result = await db.execute(stmt)
        return result.scalar() or 0


async def list_open_request_summaries() -> list[dict]:
    """One row per user that has open action requests, across all users.

    Returns ``[{"user_id", "open_count", "oldest_created_at"}]``. Used by
    the Slack pending-request notifier (chat/slack_notifier.py) to find who
    to remind; rides the ix_action_requests_user_id_status index.
    ``oldest_created_at`` is naive UTC as stored (SQLite DateTime).
    """
    async with AsyncSessionLocal() as db:
        stmt = (
            select(
                ActionRequest.user_id,
                func.count(ActionRequest.id),
                func.min(ActionRequest.created_at),
            )
            .where(ActionRequest.status == ActionRequestStatus.OPEN)
            .group_by(ActionRequest.user_id)
        )
        result = await db.execute(stmt)
        return [
            {
                "user_id": user_id,
                "open_count": count,
                "oldest_created_at": oldest,
            }
            for user_id, count, oldest in result.all()
        ]


async def count_action_requests_by_status(user_id: int) -> dict[str, int]:
    """Count action requests for a user grouped by status.

    Returns a dict with keys 'open', 'executed', 'denied', 'stopped', and 'all',
    each mapped to the corresponding count. Missing statuses default to 0.
    """
    async with AsyncSessionLocal() as db:
        stmt = (
            select(ActionRequest.status, func.count(ActionRequest.id))
            .where(ActionRequest.user_id == user_id)
            .group_by(ActionRequest.status)
        )
        result = await db.execute(stmt)
        rows = result.all()

        counts: dict[str, int] = {
            "open": 0, "executed": 0, "denied": 0, "stopped": 0,
        }
        for status_val, cnt in rows:
            if status_val in counts:
                counts[status_val] = cnt
        counts["all"] = sum(counts.values())
        return counts


async def _enrich_action_request_rows(db, requests: list[ActionRequest]) -> list[dict]:
    """Attach conversation/project/routine/AutoProject context to rows in batch."""
    if not requests:
        return []

    conversation_ids = list({r.conversation_id for r in requests if r.conversation_id})
    conv_map: dict[str, Conversation] = {}
    for i in range(0, len(conversation_ids), 500):
        result = await db.execute(
            select(Conversation).where(Conversation.id.in_(conversation_ids[i:i + 500]))
        )
        for c in result.scalars().all():
            conv_map[c.id] = c

    routine_ids = list({
        c.routine_id for c in conv_map.values() if c.routine_id is not None
    })
    project_ids = list({
        c.project_id for c in conv_map.values() if c.project_id is not None
    })
    autoproject_ids = list({
        c.autoproject_id for c in conv_map.values() if c.autoproject_id is not None
    })

    routine_map: dict[str, str] = {}
    if routine_ids:
        result = await db.execute(
            select(Routine.id, Routine.name).where(Routine.id.in_(routine_ids))
        )
        routine_map = {r.id: r.name for r in result.all()}

    project_map: dict[str, str] = {}
    if project_ids:
        result = await db.execute(
            select(Project.id, Project.name).where(Project.id.in_(project_ids))
        )
        project_map = {p.id: p.name for p in result.all()}

    autoproject_map: dict[str, str] = {}
    if autoproject_ids:
        result = await db.execute(
            select(AutoProject.id, AutoProject.title)
            .where(AutoProject.id.in_(autoproject_ids))
        )
        autoproject_map = {t.id: t.title for t in result.all()}

    enriched = []
    for req in requests:
        d = _request_to_dict(req)
        conv = conv_map.get(req.conversation_id)
        if conv:
            d["conversation_title"] = conv.custom_name or conv.auto_title or None
            d["routine_id"] = conv.routine_id
            d["routine_name"] = routine_map.get(conv.routine_id) if conv.routine_id else None
            d["project_name"] = project_map.get(conv.project_id) if conv.project_id else None
            d["project_id"] = conv.project_id
            d["autoproject_id"] = (
                conv.autoproject_id if conv.autoproject_id in autoproject_map else None
            )
            d["autoproject_title"] = (
                autoproject_map.get(conv.autoproject_id) if conv.autoproject_id else None
            )
        else:
            d["conversation_title"] = None
            d["routine_id"] = None
            d["routine_name"] = None
            d["project_name"] = None
            d["project_id"] = None
            d["autoproject_id"] = None
            d["autoproject_title"] = None
        enriched.append(d)

    return enriched


def _naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize tz-aware datetimes to naive UTC to match SQLite DateTime."""
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


async def list_action_requests_enriched(
    user_id: int,
    status: Optional[str] = None,
) -> list[dict]:
    """List all action requests for a user with conversation/routine/project context.

    Returns enriched dicts that include routine_name, project_name, project_id,
    autoproject_id and autoproject_title (an AutoProject run's request: the
    inbox links it to the AutoProject page) in addition to the standard action
    request fields. Uses batch loading to avoid N+1 queries.
    """
    async with AsyncSessionLocal() as db:
        stmt = select(ActionRequest).where(ActionRequest.user_id == user_id)
        if status:
            stmt = stmt.where(ActionRequest.status == status)
        stmt = stmt.order_by(ActionRequest.created_at.desc())
        result = await db.execute(stmt)
        requests = list(result.scalars().all())
        return await _enrich_action_request_rows(db, requests)


async def summarize_action_requests_for_user(
    user_id: int,
    *,
    start_dt: Optional[datetime] = None,
    end_dt: Optional[datetime] = None,
    project_id: Optional[str] = None,
    routine_id: Optional[str] = None,
) -> list[dict]:
    """Count a user's action requests grouped by ``(request_type, status)``
    in the half-open ``[start_dt, end_dt)`` UTC window.

    When ``project_id`` or ``routine_id`` is given, joins ``conversations``
    (scoped to the same ``user_id``); requests whose conversation row was
    deleted drop out of project/routine-filtered views since those links
    live on ``conversations``.
    """
    async with AsyncSessionLocal() as db:
        stmt = (
            select(
                ActionRequest.request_type,
                ActionRequest.status,
                func.count(ActionRequest.id),
                func.max(ActionRequest.created_at),
            )
            .where(ActionRequest.user_id == user_id)
        )
        if project_id is not None or routine_id is not None:
            stmt = stmt.join(
                Conversation,
                and_(
                    Conversation.id == ActionRequest.conversation_id,
                    Conversation.user_id == user_id,
                ),
            )
            if project_id is not None:
                stmt = stmt.where(Conversation.project_id == project_id)
            if routine_id is not None:
                stmt = stmt.where(Conversation.routine_id == routine_id)
        if start_dt is not None:
            stmt = stmt.where(ActionRequest.created_at >= _naive_utc(start_dt))
        if end_dt is not None:
            stmt = stmt.where(ActionRequest.created_at < _naive_utc(end_dt))
        stmt = stmt.group_by(ActionRequest.request_type, ActionRequest.status)
        rows = (await db.execute(stmt)).all()
    out = [
        {
            "request_type": req_type,
            "status": status_val,
            "count": int(cnt),
            "last_created_at": last_at.isoformat() if last_at else None,
        }
        for req_type, status_val, cnt, last_at in rows
    ]
    out.sort(key=lambda r: (-r["count"], r["request_type"], r["status"]))
    return out


async def query_action_requests_for_user(
    user_id: int,
    *,
    request_type: Optional[str] = None,
    status: Optional[str] = None,
    start_dt: Optional[datetime] = None,
    end_dt: Optional[datetime] = None,
    project_id: Optional[str] = None,
    routine_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    limit: int = 50,
    cursor: Optional[tuple[datetime, int]] = None,
) -> tuple[list[dict], bool]:
    """Paged, filtered action-request history strictly scoped to ``user_id``.

    Orders by ``(created_at DESC, id DESC)`` with keyset cursor pagination.
    Returns ``(enriched_rows, has_more)``.
    """
    clamped = max(1, min(int(limit), 100))
    async with AsyncSessionLocal() as db:
        stmt = select(ActionRequest).where(ActionRequest.user_id == user_id)
        if request_type:
            stmt = stmt.where(ActionRequest.request_type == request_type)
        if status:
            stmt = stmt.where(ActionRequest.status == status)
        if conversation_id:
            stmt = stmt.where(ActionRequest.conversation_id == conversation_id)
        if project_id is not None or routine_id is not None:
            stmt = stmt.join(
                Conversation,
                and_(
                    Conversation.id == ActionRequest.conversation_id,
                    Conversation.user_id == user_id,
                ),
            )
            if project_id is not None:
                stmt = stmt.where(Conversation.project_id == project_id)
            if routine_id is not None:
                stmt = stmt.where(Conversation.routine_id == routine_id)
        if start_dt is not None:
            stmt = stmt.where(ActionRequest.created_at >= _naive_utc(start_dt))
        if end_dt is not None:
            stmt = stmt.where(ActionRequest.created_at < _naive_utc(end_dt))
        if cursor is not None:
            cur_ts, cur_id = _naive_utc(cursor[0]), int(cursor[1])
            stmt = stmt.where(
                or_(
                    ActionRequest.created_at < cur_ts,
                    and_(
                        ActionRequest.created_at == cur_ts,
                        ActionRequest.id < cur_id,
                    ),
                )
            )
        stmt = stmt.order_by(
            ActionRequest.created_at.desc(), ActionRequest.id.desc(),
        ).limit(clamped + 1)
        requests = list((await db.execute(stmt)).scalars().all())
        has_more = len(requests) > clamped
        page = requests[:clamped]
        enriched = await _enrich_action_request_rows(db, page)
        return enriched, has_more


def _request_to_dict(req: ActionRequest) -> dict:
    return {
        "id": req.id,
        "user_id": req.user_id,
        "conversation_id": req.conversation_id,
        "request_type": req.request_type,
        "params": req.params,
        "reasoning": req.reasoning,
        "status": req.status,
        "result": req.result,
        "created_at": req.created_at.isoformat() if req.created_at else None,
        "resolved_at": req.resolved_at.isoformat() if req.resolved_at else None,
    }
