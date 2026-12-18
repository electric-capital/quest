"""Conversation metadata data access layer.

Provides async CRUD operations for the conversations table, which stores
user-to-conversation ownership and per-conversation timestamps.  The
actual conversation content (chat_history.json, sdk_history.json,
workspace files) lives on disk at data/chats/{conversation_id}/.

This module follows the same async pattern as db/memory_store.py and
db/skill_store.py: each function opens a fresh AsyncSessionLocal() session.
"""

from datetime import datetime
from typing import Optional

from sqlalchemy import Select, and_, delete, func, or_, select

from db.engine import AsyncSessionLocal
from db.models import Conversation, Project, AutoProjectRun, User


async def create_conversation(
    user_id: int,
    conversation_id: str,
    created_at: datetime,
    project_id: Optional[str] = None,
    routine_id: Optional[str] = None,
    model: Optional[str] = None,
    origin: Optional[str] = None,
    custom_name: Optional[str] = None,
    autoproject_id: Optional[str] = None,
) -> dict:
    """Insert a new conversations row, optionally linked to a project.

    Args:
        user_id: Owner's integer user ID (FK to users.id).
        conversation_id: UUID string matching the on-disk directory name.
        created_at: Conversation creation timestamp (UTC).
        project_id: Optional project UUID to link this conversation to.
        routine_id: Optional routine UUID that created this conversation.
        model: Optional LLM model ID used for this conversation.
        origin: Optional origin discriminator ("web" or "slack"). NULL means
            the conversation came from the web UI.
        custom_name: Optional sidebar title to set at creation time (routine
            runs are named after their routine). Truncated to
            ``MAX_CONVERSATION_NAME_LENGTH``; None leaves the auto-title path
            in charge.
        autoproject_id: Optional AutoProject id when the conversation is one run of
            that AutoProject (origin ``"autoproject"``). Such a row never has a
            ``project_id``.

    Returns:
        The newly created row as a dict.
    """
    if custom_name is not None:
        custom_name = custom_name.strip()[:MAX_CONVERSATION_NAME_LENGTH] or None
    async with AsyncSessionLocal() as db:
        conv = Conversation(
            id=conversation_id,
            user_id=user_id,
            project_id=project_id,
            routine_id=routine_id,
            model=model,
            origin=origin,
            custom_name=custom_name,
            autoproject_id=autoproject_id,
            created_at=created_at,
            last_message_at=created_at,  # initialised to created_at; updated on first message
        )
        # Mirror the SQL server defaults locally so the dict we return is
        # complete without a second SELECT. The schema has ``archived``
        # default false and ``last_message_seq`` server default '0'; setting
        # the Python attrs explicitly means we can skip ``db.refresh(conv)``
        # and save a round trip on every conversation create.
        if conv.archived is None:
            conv.archived = False
        if conv.last_message_seq is None:
            conv.last_message_seq = 0
        db.add(conv)
        await db.commit()
        return _conversation_to_dict(conv)


async def get_conversation_meta(user_id: int, conversation_id: str) -> Optional[dict]:
    """Return the conversations row for (user_id, conversation_id), or None.

    Used for ownership verification: returns None if the conversation does
    not exist or belongs to a different user.

    Args:
        user_id: The requesting user's integer ID.
        conversation_id: UUID of the conversation.

    Returns:
        Dict with conversation metadata, or None.
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv and conv.user_id == user_id:
            return _conversation_to_dict(conv)
        return None


# Chunk size for ``IN (...)`` lookups, well under SQLite's bound-parameter cap.
_IN_CHUNK = 500


async def get_conversations_meta(user_id: int, conversation_ids) -> dict[str, dict]:
    """Batch :func:`get_conversation_meta`: ``{conversation_id: meta}`` for
    the ids among ``conversation_ids`` that exist AND belong to ``user_id``.

    Missing ids and other users' conversations are simply absent (same
    ownership rule as the single lookup). Non-string ids are ignored and
    duplicates collapse. One session, one ``WHERE user_id = ? AND id IN
    (...)`` query per 500 ids.

    Args:
        user_id: The requesting user's integer ID.
        conversation_ids: Any iterable of conversation UUID strings.

    Returns:
        Dict of conversation id -> the same metadata dict
        :func:`get_conversation_meta` returns.
    """
    ids = sorted({cid for cid in conversation_ids if isinstance(cid, str) and cid})
    found: dict[str, dict] = {}
    if not ids:
        return found
    async with AsyncSessionLocal() as db:
        for i in range(0, len(ids), _IN_CHUNK):
            result = await db.execute(
                select(Conversation).where(
                    Conversation.user_id == user_id,
                    Conversation.id.in_(ids[i:i + _IN_CHUNK]),
                )
            )
            for conv in result.scalars().all():
                found[conv.id] = _conversation_to_dict(conv)
    return found


async def list_conversations_meta(
    user_id: int,
    include_archived: bool = False,
    *,
    exclude_projects: bool = False,
    include_slack: bool = True,
    include_inference: bool = True,
    include_routines: bool = True,
    include_autoproject_runs: bool = False,
    limit: Optional[int] = None,
    before: Optional[tuple[datetime, str]] = None,
) -> list[dict]:
    """Return conversations for a user, ordered by last_message_at DESC.

    Defaults return the user's full list (legacy behavior). The keyword-only
    params let the sidebar list endpoint filter server-side and page with a
    keyset cursor instead of shipping every row on each refresh.

    Args:
        user_id: The user's integer ID.
        include_archived: If True, include archived conversations in results.
        exclude_projects: If True, drop project-linked conversations
            (project_id set) -- the top-level sidebar never renders them.
        include_slack: If False, drop origin="slack" rows.
        include_inference: If False, drop origin="inference_api" rows.
        include_routines: If False, drop conversations a routine created
            (``routine_id`` set). Runs whose routine was since deleted
            have ``routine_id`` nulled and are kept.
        include_autoproject_runs: If True, keep the run conversations of
            AutoProjects (``autoproject_id`` set). Off by default: a run is
            shown on its AutoProject page and never appears in the
            Conversations sidebar or search. Account delete passes True so
            their directories are swept too.
        limit: Optional row cap (already-validated by the caller).
        before: Optional keyset cursor as ``(last_message_at, id)`` -- return
            only rows strictly older than this pair under the
            ``(last_message_at DESC, id DESC)`` sort. Keyset (not OFFSET) so
            newly prepended conversations can't shift the page window.

    Returns:
        List of conversation metadata dicts, most recently active first.
    """
    async with AsyncSessionLocal() as db:
        stmt = select(Conversation).where(Conversation.user_id == user_id)
        if not include_archived:
            stmt = stmt.where(Conversation.archived == False)
        if exclude_projects:
            stmt = stmt.where(Conversation.project_id.is_(None))
        # origin is NULL for legacy web conversations; a bare ``origin != x``
        # would silently drop those NULL rows, hence the explicit is_(None).
        if not include_slack:
            stmt = stmt.where(
                or_(Conversation.origin.is_(None), Conversation.origin != "slack")
            )
        if not include_inference:
            stmt = stmt.where(
                or_(
                    Conversation.origin.is_(None),
                    Conversation.origin != "inference_api",
                )
            )
        if not include_routines:
            stmt = stmt.where(Conversation.routine_id.is_(None))
        if not include_autoproject_runs:
            stmt = stmt.where(Conversation.autoproject_id.is_(None))
        if before is not None:
            before_ts, before_id = before
            stmt = stmt.where(
                or_(
                    Conversation.last_message_at < before_ts,
                    and_(
                        Conversation.last_message_at == before_ts,
                        Conversation.id < before_id,
                    ),
                )
            )
        stmt = stmt.order_by(
            Conversation.last_message_at.desc(), Conversation.id.desc()
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await db.execute(stmt)
        conversations = result.scalars().all()
        return [_conversation_to_dict(c) for c in conversations]


async def update_last_message_at(conversation_id: str, ts: datetime) -> None:
    """Set last_message_at for the given conversation.

    Called after every message append so the sidebar sort order stays
    current without scanning message arrays.  No-op if not found.

    Args:
        conversation_id: UUID of the conversation.
        ts: The timestamp of the latest message (UTC).
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None:
            return
        conv.last_message_at = ts
        await db.commit()


async def record_messages_appended(
    conversation_id: str,
    *,
    last_message_at: Optional[datetime] = None,
    last_message_seq: Optional[int] = None,
    auto_title: Optional[str] = None,
) -> None:
    """Record a ``chat_history.json`` append on the row, in one session.

    Called by ``ChatStorage.append_message`` / ``append_structured_messages``
    after each append:

    * ``last_message_at`` is set as given (sidebar sort order);
    * ``last_message_seq`` is advanced only if higher than the stored value
      (idempotent), keeping the DB cache aligned with the file's high-water
      mark;
    * ``auto_title`` is set only if the row has none yet, so the sidebar
      list derives titles without opening chat_history.json.

    ``None`` leaves a field alone. A missing row is a no-op -- the on-disk
    file remains the source of truth and the next append re-attempts.
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None:
            return
        if last_message_at is not None:
            conv.last_message_at = last_message_at
        if last_message_seq is not None and (
            conv.last_message_seq is None or last_message_seq > conv.last_message_seq
        ):
            conv.last_message_seq = last_message_seq
        if auto_title and conv.auto_title is None:
            conv.auto_title = auto_title
        await db.commit()


# Origins whose conversations take unread state: the ones the owner reads and
# answers in the web UI. Slack, inference API and cross-user subagent
# conversations are driven and read elsewhere (their web view is read-only),
# so a dot on them would never clear in normal use. AutoProject runs (origin
# "autoproject") are left out too: unread is tracked on the AutoProject, not on
# each run's conversation, and the unread queries below also skip
# ``autoproject_id`` rows.
UNREAD_ORIGINS = (None, "web")


async def mark_conversation_unread(
    conversation_id: str, *, user_started: bool,
) -> Optional[dict]:
    """Advance ``unread_seq`` to the conversation's high-water message seq.

    Called when a run ends (see ``chat/unread.py``). The row becomes unread
    when that seq is beyond ``read_seq``, i.e. the run appended something no
    focused client has acknowledged.

    Args:
        conversation_id: The conversation whose run ended.
        user_started: Whether a message the user sent themselves started the
            run. False for a routine's own run and for a wait-handle resume,
            which continues whichever run suspended. Only matters on a
            routine's conversation.

    Returns:
        The updated row as a dict when ``unread_seq`` moved; None when the
        conversation is missing, takes no unread state (``UNREAD_ORIGINS``,
        archived, a routine's own run), or nothing was appended since the
        last call.
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None or conv.origin not in UNREAD_ORIGINS or conv.archived:
            return None
        # A routine's conversation stays read through the routine's own run
        # and takes unread state once the user has sent a message of their
        # own. ``unread_seq`` doubles as the record of that: only a
        # user-started run moves it off zero here, so a resume is marked
        # exactly when it follows one.
        if conv.routine_id is not None and not user_started and not conv.unread_seq:
            return None
        seq = conv.last_message_seq or 0
        if seq <= (conv.unread_seq or 0):
            return None
        conv.unread_seq = seq
        updated = _conversation_to_dict(conv)
        await db.commit()
        return updated


async def mark_conversation_read(
    user_id: int, conversation_id: str, seq: int,
) -> Optional[tuple[dict, bool]]:
    """Advance ``read_seq`` to ``seq``: the owner has seen the conversation
    up to that message.

    ``seq`` is clamped to the row's ``last_message_seq`` and never lowers
    the stored value, so a late or repeated acknowledgement is harmless and
    one that predates newer output leaves the conversation unread.

    Returns:
        ``(row dict, changed)``, or None if the conversation does not exist
        or belongs to another user. ``changed`` is False when ``read_seq``
        was already at or beyond ``seq``.
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None or conv.user_id != user_id:
            return None
        seq = min(seq, conv.last_message_seq or 0)
        if seq <= (conv.read_seq or 0):
            return _conversation_to_dict(conv), False
        conv.read_seq = seq
        updated = _conversation_to_dict(conv)
        await db.commit()
        return updated, True


async def get_last_message_seq(conversation_id: str) -> int:
    """Return the cached high-water seq for a conversation, or 0 if missing."""
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None:
            return 0
        return conv.last_message_seq or 0


def _is_unread():
    """SQL predicate: the conversation is unread."""
    return Conversation.unread_seq > Conversation.read_seq


def _outside_archived_projects():
    """SQL predicate for a query outer-joined to ``Project``: the
    conversation is standalone or its project is not archived."""
    return or_(Project.id.is_(None), Project.archived == False)  # noqa: E712


async def list_project_unread_conversations(user_id: int) -> dict[str, list[dict]]:
    """A user's unread project conversations, grouped by project.

    Returns:
        ``{project_id: [{"id", "unread_seq", "read_seq"}, ...]}`` holding
        only projects with at least one unread conversation.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(
                Conversation.project_id, Conversation.id,
                Conversation.unread_seq, Conversation.read_seq,
            ).where(
                Conversation.user_id == user_id,
                Conversation.project_id.isnot(None),
                _is_unread(),
            )
        )
        by_project: dict[str, list[dict]] = {}
        for project_id, conv_id, unread_seq, read_seq in result.all():
            by_project.setdefault(project_id, []).append({
                "id": conv_id, "unread_seq": unread_seq, "read_seq": read_seq,
            })
        return by_project


async def list_unread_summaries() -> list[dict]:
    """One row per user who has unread conversations, for the Slack
    reminder (``chat/slack_notifier.py``).

    Conversations in an archived project are left out: the project is
    hidden, so the reminder should not send the user there. AutoProject run
    conversations are left out as well; their unread state lives on the AutoProject.

    Returns:
        ``[{"user_id", "unread_count", "oldest_unread_at"}, ...]``.
        ``oldest_unread_at`` is the earliest ``last_message_at`` among the
        user's unread conversations, i.e. when the longest-unread run ended.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(
                Conversation.user_id,
                func.count(Conversation.id),
                func.min(Conversation.last_message_at),
            )
            .outerjoin(Project, Conversation.project_id == Project.id)
            .where(
                _is_unread(),
                _outside_archived_projects(),
                Conversation.autoproject_id.is_(None),
            )
            .group_by(Conversation.user_id)
        )
        return [
            {"user_id": user_id, "unread_count": count, "oldest_unread_at": oldest}
            for user_id, count, oldest in result.all()
        ]


async def list_unread_conversations(user_id: int, limit: int) -> list[dict]:
    """A user's unread conversations, most recently active first, under the
    same rule as :func:`list_unread_summaries`.

    Returns:
        Up to ``limit`` rows of ``{"id", "project_id", "project_name",
        "title"}``; ``title`` is the custom name, else the cached auto
        title, else None.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Conversation, Project.name)
            .outerjoin(Project, Conversation.project_id == Project.id)
            .where(
                Conversation.user_id == user_id,
                _is_unread(),
                _outside_archived_projects(),
                Conversation.autoproject_id.is_(None),
            )
            .order_by(Conversation.last_message_at.desc(), Conversation.id.desc())
            .limit(limit)
        )
        return [
            {
                "id": conv.id,
                "project_id": conv.project_id,
                "project_name": project_name,
                "title": conv.custom_name or conv.auto_title,
            }
            for conv, project_name in result.all()
        ]


async def list_project_conversations_meta(project_id: str, include_archived: bool = False) -> list[dict]:
    """Return all conversations for a project, ordered by last_message_at DESC.

    Args:
        project_id: The project's UUID string.
        include_archived: If True, include archived conversations in results.

    Returns:
        List of conversation metadata dicts.
    """
    async with AsyncSessionLocal() as db:
        stmt = select(Conversation).where(Conversation.project_id == project_id)
        if not include_archived:
            stmt = stmt.where(Conversation.archived == False)
        stmt = stmt.order_by(Conversation.last_message_at.desc())
        result = await db.execute(stmt)
        conversations = result.scalars().all()
        return [_conversation_to_dict(c) for c in conversations]


async def set_conversation_project(
    user_id: int, conversation_id: str, project_id: str
) -> Optional[dict]:
    """Attach a standalone conversation to a project.

    Only standalone conversations can be moved -- a conversation that already
    belongs to a project is left untouched (its workspace files live in the
    old project's shared workspace, so re-pointing the row alone would be
    wrong). An AutoProject run (``autoproject_id`` set) is refused too: an AutoProject run
    never belongs to a project.

    Args:
        user_id: Owner's integer user ID.
        conversation_id: UUID of the conversation.
        project_id: UUID of the destination project.

    Returns:
        Updated conversation dict, or None if not found / not owned /
        already in a project / an AutoProject run.
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if (
            conv is None
            or conv.user_id != user_id
            or conv.project_id is not None
            or conv.autoproject_id is not None
        ):
            return None
        conv.project_id = project_id
        await db.commit()
        await db.refresh(conv)
        return _conversation_to_dict(conv)


async def archive_conversation(user_id: int, conversation_id: str) -> Optional[dict]:
    """Set archived=True on a conversation. Returns updated dict or None if not found.

    Archiving also marks the conversation read: the user has put it away,
    and an archived row is hidden from the lists that show unread state.
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None or conv.user_id != user_id:
            return None
        conv.archived = True
        conv.read_seq = max(conv.read_seq or 0, conv.unread_seq or 0)
        await db.commit()
        await db.refresh(conv)
        return _conversation_to_dict(conv)


async def unarchive_conversation(user_id: int, conversation_id: str) -> Optional[dict]:
    """Set archived=False on a conversation. Returns updated dict or None if not found."""
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None or conv.user_id != user_id:
            return None
        conv.archived = False
        await db.commit()
        await db.refresh(conv)
        return _conversation_to_dict(conv)


MAX_CONVERSATION_NAME_LENGTH = 100


async def rename_conversation(
    user_id: int, conversation_id: str, custom_name: Optional[str]
) -> Optional[dict]:
    """Set or clear the custom_name on a conversation.

    Args:
        user_id: Owner's integer user ID.
        conversation_id: UUID of the conversation.
        custom_name: New name string, or None to clear (revert to auto-title).

    Returns:
        Updated conversation dict, or None if not found / not owned.
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None or conv.user_id != user_id:
            return None
        conv.custom_name = custom_name
        await db.commit()
        await db.refresh(conv)
        return _conversation_to_dict(conv)


async def update_conversation_model(
    conversation_id: str,
    model: str,
    thinking_effort: Optional[str] = None,
    *,
    replace_retired: bool = False,
) -> None:
    """Set the model (and its thinking level) on a conversation, only if
    no model is set yet (or, when ``replace_retired`` is True, if the stored
    model is retired and resolves to ``model``).

    This is called after model resolution to persist the effective model
    on the conversation record.  No-op if the conversation already has a
    non-retired model set, or if the conversation is not found.

    Args:
        conversation_id: UUID of the conversation.
        model: LLM model ID string (e.g. "claude-sonnet-4-6").
        thinking_effort: The level the turn runs at, None for the
            model's default.
        replace_retired: When True, also overwrite an existing ``conv.model``
            that resolves via retirement replacement to ``model`` (so a
            revived conversation whose first turn runs on its replacement
            permanently records the replacement model).
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None:
            return
        if conv.model is not None:
            if not replace_retired or conv.model == model:
                return  # Already set; do not overwrite
            from config.model_selection import resolve_model_replacement
            if resolve_model_replacement(conv.model) != model:
                return
        conv.model = model
        conv.thinking_effort = thinking_effort
        await db.commit()


async def set_conversation_model(
    conversation_id: str, model: str, thinking_effort: Optional[str] = None,
) -> None:
    """Unconditionally set the model and its thinking level on a conversation.

    Unlike update_conversation_model(), this always overwrites the existing
    values.  Used by the PATCH endpoint when the user explicitly changes
    the model or its level.

    Args:
        conversation_id: UUID of the conversation.
        model: LLM model ID string.
        thinking_effort: The picked level, None for the model's default.
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None:
            return
        conv.model = model
        conv.thinking_effort = thinking_effort
        await db.commit()


async def set_conversation_flags(conversation_id: str, flags: list[str]) -> None:
    """Set the per-conversation ``flags`` array, only if not already set.

    Flags are start-of-conversation only (parsed from the magic ``%%flags[...]``
    first line), so this mirrors ``update_conversation_model`` and the auto
    title in ``record_messages_appended``: it is a no-op once any flags are present, or
    if the conversation is not found. An empty ``flags`` list is also a no-op
    (nothing to persist).

    Args:
        conversation_id: UUID of the conversation.
        flags: List of enabled flag-name strings (e.g. ["nested_subagents"]).
    """
    if not flags:
        return
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None:
            return
        if conv.flags:
            return  # Already set; do not overwrite (start-of-conversation only)
        conv.flags = list(flags)
        await db.commit()


async def get_conversation_flags(conversation_id: str) -> list[str]:
    """Return the conversation's enabled flags, or [] if none / not found.

    NULL/missing is treated as "no flags" (empty list), mirroring how
    application code treats an unset flag set. The loop normally reads flags off
    the ``meta`` dict already loaded by the send handler; this helper exists for
    callers that don't have ``meta`` in hand.
    """
    async with AsyncSessionLocal() as db:
        conv = await db.get(Conversation, conversation_id)
        if conv is None:
            return []
        return list(conv.flags or [])


def _conversation_to_dict(conv: Conversation) -> dict:
    """Convert a Conversation ORM instance to a plain dict."""
    return {
        "id": conv.id,
        "user_id": conv.user_id,
        "project_id": conv.project_id,
        "routine_id": conv.routine_id,
        "model": conv.model,
        "thinking_effort": conv.thinking_effort,
        "created_at": conv.created_at.isoformat() if conv.created_at else None,
        "last_message_at": conv.last_message_at.isoformat() if conv.last_message_at else None,
        "last_message_seq": conv.last_message_seq or 0,
        "unread_seq": conv.unread_seq or 0,
        "read_seq": conv.read_seq or 0,
        "archived": conv.archived,
        "custom_name": conv.custom_name,
        "auto_title": conv.auto_title,
        "origin": conv.origin,
        "flags": conv.flags or [],
        "autoproject_id": conv.autoproject_id,
    }


async def delete_abandoned_autoproject_conversations(
    created_before: datetime, *, autoproject_id: Optional[str] = None,
) -> list[str]:
    """Delete AutoProject conversations that never got a run row.

    ``POST /autoprojects/{id}/runs`` creates the run's conversation before the
    first message allocates its ``autoproject_runs`` row; a start the user never
    followed with a message leaves an empty conversation behind. The startup
    sweep calls this to drop those rows once they are older than
    ``created_before``; creating a run conversation calls it with
    ``autoproject_id`` to drop that AutoProject's earlier unsent ones, so they
    cannot pile up between restarts (then a conversation with any message
    is kept too).

    One ``DELETE ... RETURNING`` statement both picks and removes the rows,
    with the no-run-row check inside it, so a run allocated concurrently
    either commits first (and its conversation is kept) or waits for the
    delete's write lock (and then fails to find its conversation, which
    ``allocate_run`` already refuses).

    Args:
        created_before: Only conversations created strictly before this
            (UTC) are deleted.
        autoproject_id: Only this AutoProject's conversations, and only
            those with no message.

    Returns:
        The deleted conversation ids. The caller removes their
        ``CHATS_DIR`` directories; no filesystem work happens here.
    """
    no_run = ~select(AutoProjectRun.id).where(
        AutoProjectRun.conversation_id == Conversation.id
    ).exists()
    conditions = [
        Conversation.autoproject_id.isnot(None),
        Conversation.created_at < created_before,
        no_run,
    ]
    if autoproject_id is not None:
        conditions += [
            Conversation.autoproject_id == autoproject_id,
            func.coalesce(Conversation.last_message_seq, 0) == 0,
        ]
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            delete(Conversation)
            .where(*conditions)
            .returning(Conversation.id)
            .execution_options(synchronize_session=False)
        )
        deleted = [row[0] for row in result.all()]
        await db.commit()
    return deleted


async def list_latest_active_conversations(
    limit: int = 20, include_routines: bool = True
) -> list[dict]:
    """Return the most recently active conversations across all users.

    Admin-only callers use this for system monitoring. Sorted by
    ``last_message_at DESC`` and joined to ``users`` so the caller can
    render owner identity without a second query. With
    ``include_routines=False``, conversations created by a routine
    (``routine_id`` set -- scheduled or one-click runs) are filtered out
    in SQL so the list stays ``limit`` rows long.

    Each returned dict carries the row fields needed by
    ``ChatStorage._resolve_list_title`` (``custom_name``, ``auto_title``,
    ``last_message_seq``) plus the owner's ``email`` and ``name``. The
    route handler resolves the displayed title so the store stays
    oblivious to display logic.
    """
    async with AsyncSessionLocal() as db:
        stmt = (
            select(Conversation, User.email, User.name)
            .join(User, Conversation.user_id == User.id)
            .order_by(Conversation.last_message_at.desc())
            .limit(limit)
        )
        if not include_routines:
            stmt = stmt.where(Conversation.routine_id.is_(None))
        result = await db.execute(stmt)
        return [
            _admin_conversation_row(conv, email, name)
            for conv, email, name in result.all()
        ]


async def get_conversations_with_users(
    conversation_ids: list[str],
) -> dict[str, dict]:
    """Return conversation rows joined to users, keyed by conversation id.

    Batch companion to ``list_latest_active_conversations`` for admin views
    that already know which conversations they want (e.g. the Top
    Conversations ranking). Same row shape; ids without a surviving conversation row are
    simply absent (the ``llm_calls_*`` tables outlive deleted conversations).
    """
    if not conversation_ids:
        return {}
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Conversation, User.email, User.name)
            .join(User, Conversation.user_id == User.id)
            .where(Conversation.id.in_(conversation_ids))
        )
        return {
            conv.id: _admin_conversation_row(conv, email, name)
            for conv, email, name in result.all()
        }


def routine_conversation_ids_query(routine_id: str) -> Select:
    """Single-column ``SELECT id`` of every conversation a routine created.

    Built for ``IN (subquery)`` use by the raw-usage aggregation queries
    (``get_usage_by_model_for_conversation_query``): a long-running hourly
    routine owns thousands of conversations, so the id set stays inside
    SQL instead of round-tripping as a bind-parameter list. Rows keep
    their ``routine_id`` only while the routine exists (SET NULL on routine
    delete) and disappear with the conversation itself, so a deleted run's
    calls are no longer attributable to the routine.
    """
    return select(Conversation.id).where(Conversation.routine_id == routine_id)


async def list_routine_conversation_rows(routine_id: str) -> list[dict]:
    """Return every conversation a routine created, newest first.

    Companion to ``routine_conversation_ids_query`` for the per-routine
    cost report: a narrow projection (no users join -- the caller already
    owns the routine) carrying the ``ChatStorage._resolve_list_title``
    inputs, the run start (``created_at``) the report buckets costs by,
    and ``model`` as the run's model proxy. Ordered by ``created_at DESC``
    with ``id`` as the tiebreak so same-instant runs page stably.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(
                Conversation.id,
                Conversation.created_at,
                Conversation.custom_name,
                Conversation.auto_title,
                Conversation.last_message_seq,
                Conversation.model,
            )
            .where(Conversation.routine_id == routine_id)
            .order_by(Conversation.created_at.desc(), Conversation.id.desc())
        )
        return [
            {
                "id": conv_id,
                "created_at": created_at,
                "custom_name": custom_name,
                "auto_title": auto_title,
                "last_message_seq": last_message_seq or 0,
                "model": model,
            }
            for conv_id, created_at, custom_name, auto_title, last_message_seq, model
            in result.all()
        ]


def group_conversation_ids_query(
    *, project_ids: Optional[list[str]] = None,
    autoproject_ids: Optional[list[str]] = None,
) -> Select:
    """Single-column ``SELECT id`` of every conversation of the given
    projects or AutoProjects (pass exactly one of the two lists).

    The ``IN (subquery)`` companion of ``list_group_conversation_rows`` for
    the grouped usage aggregation
    (``get_usage_by_conversation_group`` in db/llm_call_store.py), for the
    reason given at ``routine_conversation_ids_query``.
    """
    if project_ids is not None:
        return select(Conversation.id).where(Conversation.project_id.in_(project_ids))
    return select(Conversation.id).where(
        Conversation.autoproject_id.in_(autoproject_ids or [])
    )


async def list_group_conversation_rows(
    *, project_ids: Optional[list[str]] = None,
    autoproject_ids: Optional[list[str]] = None,
) -> list[dict]:
    """Return ``{id, group_id, routine_id}`` for every conversation of the
    given projects or AutoProjects (pass exactly one of the two lists).

    Admin System Reports companion to ``group_conversation_ids_query``:
    ``group_id`` is the conversation's ``project_id`` or ``autoproject_id``,
    which is what folds per-conversation usage into per-project rows, and
    ``routine_id`` tells routine runs apart from conversations a person
    held. Not owner-scoped.
    """
    group_col = (
        Conversation.project_id if project_ids is not None
        else Conversation.autoproject_id
    )
    ids = project_ids if project_ids is not None else (autoproject_ids or [])
    if not ids:
        return []
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Conversation.id, group_col, Conversation.routine_id)
            .where(group_col.in_(ids))
        )
        return [
            {"id": conv_id, "group_id": group_id, "routine_id": routine_id}
            for conv_id, group_id, routine_id in result.all()
        ]


async def list_conversation_activity_rows() -> list[dict]:
    """Return a minimal owner/routine/activity projection of ALL conversations.

    Admin user-report companion to the per-conversation admin queries: the
    report needs, for every surviving conversation, who owns it, whether a
    routine created it (cost split + exclusions), and the created/last-active
    bounds so the per-range active-days scan can skip chat-history files that
    cannot overlap the requested window. One narrow full-table query --
    deliberately no users join, the caller already holds the user roster.
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(
                Conversation.id,
                Conversation.user_id,
                Conversation.project_id,
                Conversation.routine_id,
                Conversation.autoproject_id,
                Conversation.origin,
                Conversation.created_at,
                Conversation.last_message_at,
            )
        )
        return [
            {
                "id": conv_id,
                "user_id": user_id,
                "project_id": project_id,
                "routine_id": routine_id,
                "autoproject_id": autoproject_id,
                "origin": origin,
                "created_at": created_at,
                "last_message_at": last_message_at,
            }
            for (
                conv_id, user_id, project_id, routine_id, autoproject_id,
                origin, created_at, last_message_at,
            )
            in result.all()
        ]


def _admin_conversation_row(conv: Conversation, email: str, name: str | None) -> dict:
    """Project a (Conversation, user email, user name) join row for admin views."""
    return {
        "id": conv.id,
        "user_id": conv.user_id,
        "user_email": email,
        "user_name": name or "",
        "project_id": conv.project_id,
        "routine_id": conv.routine_id,
        "last_message_at": conv.last_message_at.isoformat() if conv.last_message_at else None,
        "last_message_seq": conv.last_message_seq or 0,
        "custom_name": conv.custom_name,
        "auto_title": conv.auto_title,
        "origin": conv.origin,
        # ``model`` is set by ``update_conversation_model`` on first
        # turn and only overwritten by the explicit PATCH; per-message
        # model is not tracked, so this is our closest proxy for
        # "model used by the most recent model output".
        "last_model": conv.model,
    }


async def get_conversation_autoproject_id(conversation_id: Optional[str]) -> Optional[str]:
    """The AutoProject whose run this conversation is
    (``conversations.autoproject_id``), or None for any other conversation,
    an unknown id or no id. What an approval card's pre-card and execute
    steps use to rebuild the proposing run's artifact caller."""
    if not conversation_id:
        return None
    async with AsyncSessionLocal() as db:
        return (await db.execute(
            select(Conversation.autoproject_id).where(Conversation.id == conversation_id)
        )).scalar_one_or_none()


async def list_referenced_model_ids() -> set[str]:
    """Distinct model ids currently referenced by live deployment state.

    Covers conversations, routines, AutoProjects, per-user defaults
    (``default_model``, ``public_default_model``, ``slack_default_model``) and
    the dreaming pin. Historical LLM-call analytics tables are deliberately
    excluded: past calls are not re-run. Bare legacy OpenRouter ids are
    canonicalized so they match their qualified ``openrouter:`` form.
    """
    from config.dreaming import read_dreaming_settings
    from config.inference_providers import canonical_model_id
    from db.models import AutoProject, Routine, User

    refs: set[str] = set()

    def _add(raw: Optional[str]) -> None:
        if isinstance(raw, str) and raw.strip():
            refs.add(canonical_model_id(raw.strip()))

    async with AsyncSessionLocal() as db:
        for col in (Conversation.model, Routine.model, AutoProject.model):
            rows = await db.execute(
                select(col).where(col.is_not(None)).distinct()
            )
            for (value,) in rows.all():
                _add(value)
        user_rows = await db.execute(
            select(User.settings).where(User.settings.is_not(None))
        )
        for (settings,) in user_rows.all():
            if not isinstance(settings, dict):
                continue
            for key in ("default_model", "public_default_model", "slack_default_model"):
                _add(settings.get(key))

    dream_model = read_dreaming_settings().get("model")
    _add(dream_model)
    return refs


async def summarize_conversations_for_user(
    user_id: int,
    *,
    start_dt: Optional[datetime] = None,
    end_dt: Optional[datetime] = None,
    project_id: Optional[str] = None,
    routine_id: Optional[str] = None,
) -> dict:
    """Count surviving conversations for ``user_id`` overlapping
    ``[start_dt, end_dt)`` (UTC).

    Excludes ``inference_api`` and ``user_subagent`` automated runs so the
    breakdown reflects the user's own chats, projects, routines, and
    AutoProjects. A conversation overlaps the window when its
    ``last_message_at >= start_dt`` and ``created_at < end_dt``; also
    reports how many were created inside the window.
    """
    from datetime import timezone as _tz

    def _naive(dt: Optional[datetime]) -> Optional[datetime]:
        if dt is None or dt.tzinfo is None:
            return dt
        return dt.astimezone(_tz.utc).replace(tzinfo=None)

    start_naive = _naive(start_dt)
    end_naive = _naive(end_dt)

    async with AsyncSessionLocal() as db:
        stmt = select(
            Conversation.project_id,
            Conversation.routine_id,
            Conversation.autoproject_id,
            Conversation.origin,
            Conversation.created_at,
        ).where(
            Conversation.user_id == user_id,
            or_(
                Conversation.origin.is_(None),
                Conversation.origin.notin_(("inference_api", "user_subagent")),
            ),
        )
        if project_id is not None:
            stmt = stmt.where(Conversation.project_id == project_id)
        if routine_id is not None:
            stmt = stmt.where(Conversation.routine_id == routine_id)
        if start_naive is not None:
            stmt = stmt.where(Conversation.last_message_at >= start_naive)
        if end_naive is not None:
            stmt = stmt.where(Conversation.created_at < end_naive)
        rows = (await db.execute(stmt)).all()

    total = len(rows)
    created_in_range = 0
    standalone = project = routine = autoproject = slack = 0
    for proj_id, rout_id, ap_id, origin, created_at in rows:
        if (
            (start_naive is None or (created_at is not None and created_at >= start_naive))
            and (end_naive is None or (created_at is not None and created_at < end_naive))
        ):
            created_in_range += 1
        if origin == "slack":
            slack += 1
        if rout_id is not None:
            routine += 1
        elif ap_id is not None:
            autoproject += 1
        elif proj_id is not None:
            project += 1
        else:
            standalone += 1

    return {
        "total": total,
        "created_in_range": created_in_range,
        "standalone": standalone,
        "project": project,
        "routine": routine,
        "autoproject": autoproject,
        "slack": slack,
    }
