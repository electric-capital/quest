"""One-shot imports of history that predates a ledger.

A backfill reads the filesystem and can take minutes, so it is not a
migration: it runs as a lifespan background task after the store is open,
in a worker thread, and records itself in the ``_backfills`` marker table
when done. Each import runs in a single transaction together with its
marker row, so a crash mid-way leaves nothing behind and the next boot
simply runs it again; a present marker means "never again". The reports
show partial data until a backfill finishes and carry its status.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Callable, Iterable, Optional

from analytics.ledger import (
    SKILL_LOADS_COLUMNS,
    TOOL_CALLS_COLUMNS,
    USER_MESSAGES_COLUMNS,
    effective_tool_name,
    effective_tool_service,
)
from analytics.store import AnalyticsStore, get_store, utcnow

logger = logging.getLogger(__name__)

SKILL_READS_BACKFILL = "skill_reads"
TOOL_CALLS_BACKFILL = "tool_calls_transcripts"
TOOL_CALLS_AUTHED_SERVICE_BACKFILL = "tool_calls_authed_service"
USER_MESSAGES_BACKFILL = "user_messages_transcripts"


def is_backfill_done(cur, name: str) -> bool:
    return cur.execute(
        "SELECT 1 FROM _backfills WHERE name = ? LIMIT 1", [name],
    ).fetchone() is not None


def backfill_skill_reads(
    store: AnalyticsStore,
    conversations: Iterable[dict],
    read_ids: Callable[[str], list[str]],
) -> Optional[int]:
    """Import every conversation's ``skill_reads.json`` into ``skill_loads``.

    ``conversations`` are the surviving conversation rows (``id``,
    ``user_id``, ``project_id``, ``routine_id``, ``created_at``);
    ``read_ids`` returns the sidecar's skill ids for a conversation id
    (``ChatStorage.get_skill_read_ids``). The sidecar is a set without
    timestamps or provenance, so every id becomes one row with
    ``source = 'backfill'`` stamped at the conversation's ``created_at``.
    Returns the rows written, or None when the marker says it already ran.
    """
    with store.cursor() as cur:
        if is_backfill_done(cur, SKILL_READS_BACKFILL):
            return None
        rows: list[tuple] = []
        for conv in conversations:
            ids = read_ids(conv["id"])
            if not ids:
                continue
            created = conv.get("created_at") or utcnow()
            if isinstance(created, datetime) and created.tzinfo is not None:
                created = (created - created.utcoffset()).replace(tzinfo=None)
            rows.extend(
                (created, conv["id"], int(conv["user_id"]), sid, "backfill",
                 conv.get("project_id"), conv.get("routine_id"))
                for sid in ids if sid
            )
        placeholders = ", ".join("?" for _ in SKILL_LOADS_COLUMNS)
        cur.execute("BEGIN TRANSACTION")
        try:
            if rows:
                cur.executemany(
                    f"INSERT INTO skill_loads ({', '.join(SKILL_LOADS_COLUMNS)}) "
                    f"VALUES ({placeholders})",
                    rows,
                )
            cur.execute(
                "INSERT INTO _backfills (name, completed_at, row_count) VALUES (?, ?, ?)",
                [SKILL_READS_BACKFILL, utcnow(), len(rows)],
            )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return len(rows)


def _parse_transcript_timestamp(value) -> Optional[datetime]:
    """The ``Z``-suffixed ISO stamps chat_history.json carries, as naive UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] if value.endswith("Z") else value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = (parsed - parsed.utcoffset()).replace(tzinfo=None)
    return parsed


def backfill_tool_calls(
    store: AnalyticsStore,
    conversations: Iterable[dict],
    read_calls: Callable[[str], list[dict]],
    cutoff: Optional[datetime] = None,
) -> Optional[int]:
    """Import every conversation's transcript tool calls into ``tool_calls``.

    ``conversations`` are the surviving conversation rows (``id``,
    ``user_id``, ``project_id``, ``routine_id``, ``created_at``);
    ``read_calls`` returns a transcript's calls for a conversation id
    (``ChatStorage.list_transcript_tool_calls``). Each becomes one row with
    ``source = 'backfill'`` stamped at the message's own timestamp (a call
    without one takes the conversation's ``created_at``); calls stamped at
    or after ``cutoff`` -- the moment the live ledger started recording --
    are skipped so a conversation active across the deploy is not counted
    twice. Returns the rows written, or None when the marker says it
    already ran.
    """
    with store.cursor() as cur:
        if is_backfill_done(cur, TOOL_CALLS_BACKFILL):
            return None
        rows: list[tuple] = []
        for conv in conversations:
            calls = read_calls(conv["id"])
            if not calls:
                continue
            created = conv.get("created_at") or utcnow()
            if isinstance(created, datetime) and created.tzinfo is not None:
                created = (created - created.utcoffset()).replace(tzinfo=None)
            for call in calls:
                stamp = _parse_transcript_timestamp(call.get("timestamp")) or created
                if cutoff is not None and stamp >= cutoff:
                    continue
                name, dynamic = effective_tool_name(call["tool_name"], call.get("tool_input"))
                service = effective_tool_service(call["tool_name"], call.get("tool_input"))
                rows.append((
                    stamp, conv["id"], int(conv["user_id"]), name, dynamic,
                    call["call_type"], "backfill", call.get("tool_id"),
                    call.get("agent_name"), call.get("sub_agent_level"),
                    call.get("parent_tool_id"), conv.get("project_id"),
                    conv.get("routine_id"), service,
                ))
        placeholders = ", ".join("?" for _ in TOOL_CALLS_COLUMNS)
        cur.execute("BEGIN TRANSACTION")
        try:
            if rows:
                cur.executemany(
                    f"INSERT INTO tool_calls ({', '.join(TOOL_CALLS_COLUMNS)}) "
                    f"VALUES ({placeholders})",
                    rows,
                )
            cur.execute(
                "INSERT INTO _backfills (name, completed_at, row_count) VALUES (?, ?, ?)",
                [TOOL_CALLS_BACKFILL, utcnow(), len(rows)],
            )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return len(rows)


def backfill_tool_calls_authed_service(
    store: AnalyticsStore,
    read_calls: Callable[[str], list[dict]],
) -> Optional[int]:
    """Populate ``tool_calls.service`` on pre-existing ``authed_get`` and
    ``authed_post`` rows from surviving transcripts.

    Only scans conversations that actually have unattributed ``authed_get`` /
    ``authed_post`` rows (``service IS NULL``). Matches transcript calls back
    to ledger rows by ``(conversation_id, tool_id)`` -- emitting both the
    persisted ``sub_<id>`` and raw ``<id>`` for sub-agent events so both
    backfilled and live pre-migration rows match. Writes all updates and the
    ``_backfills`` marker in one transaction. Returns the rows updated, or
    None when the marker says it already ran.
    """
    with store.cursor() as cur:
        if is_backfill_done(cur, TOOL_CALLS_AUTHED_SERVICE_BACKFILL):
            return None
        conv_ids = [
            row[0]
            for row in cur.execute(
                "SELECT DISTINCT conversation_id FROM tool_calls "
                "WHERE tool_name IN ('authed_get', 'authed_post') "
                "  AND service IS NULL "
                "  AND conversation_id IS NOT NULL"
            ).fetchall()
        ]
        mappings: list[tuple[str, str, str]] = []
        for cid in conv_ids:
            for call in read_calls(cid):
                service = effective_tool_service(
                    call["tool_name"], call.get("tool_input"),
                )
                if not service:
                    continue
                tid = call.get("tool_id")
                if not isinstance(tid, str) or not tid:
                    continue
                mappings.append((cid, tid, service))
                if (
                    call.get("call_type") == "sub_agent"
                    and tid.startswith("sub_")
                    and len(tid) > 4
                ):
                    mappings.append((cid, tid[4:], service))

        cur.execute("BEGIN TRANSACTION")
        try:
            updated = 0
            if mappings:
                cur.execute(
                    "CREATE TEMP TABLE _authed_service_map ("
                    "conversation_id VARCHAR, tool_id VARCHAR, service VARCHAR)"
                )
                cur.executemany(
                    "INSERT INTO _authed_service_map VALUES (?, ?, ?)",
                    mappings,
                )
                updated_row = cur.execute(
                    """
                    UPDATE tool_calls AS tc
                    SET service = m.service
                    FROM (
                        SELECT conversation_id, tool_id, ANY_VALUE(service) AS service
                        FROM _authed_service_map
                        GROUP BY conversation_id, tool_id
                    ) AS m
                    WHERE tc.conversation_id = m.conversation_id
                      AND tc.tool_id = m.tool_id
                      AND tc.tool_name IN ('authed_get', 'authed_post')
                      AND tc.service IS NULL
                    """
                ).fetchone()
                updated = int(updated_row[0]) if updated_row else 0
                cur.execute("DROP TABLE _authed_service_map")
            cur.execute(
                "INSERT INTO _backfills (name, completed_at, row_count) VALUES (?, ?, ?)",
                [TOOL_CALLS_AUTHED_SERVICE_BACKFILL, utcnow(), updated],
            )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return updated


async def run_backfills() -> None:
    """Lifespan task: run every pending one-shot import, in order, each
    guarded so one failure does not block the next (see module doc)."""
    cutoff = utcnow()
    await run_skill_reads_backfill()
    await run_tool_calls_backfill(cutoff)
    await run_tool_calls_authed_service_backfill()
    await run_user_messages_backfill(cutoff)


def backfill_user_messages(
    store: AnalyticsStore,
    conversations: Iterable[dict],
    read_messages: Callable[[str], Optional[dict]],
    cutoff: Optional[datetime] = None,
) -> Optional[int]:
    """Import every conversation's human-sent messages into ``user_messages``.

    ``conversations`` are the surviving conversation rows (``id``,
    ``user_id``, ``project_id``, ``routine_id``, ``autoproject_id``,
    ``origin``, ``created_at``); ``read_messages`` returns the transcript
    metadata and user-role timestamps for a conversation id
    (``ChatStorage.read_transcript_user_messages``). Programmatic /
    model-driven origins (``inference_api``, ``user_subagent``) are skipped,
    and routine conversations drop their first user message (the canned
    routine prompt) while keeping any later human follow-ups. Messages
    stamped at or after ``cutoff`` are skipped so a conversation active
    across the deploy is not counted twice. Returns the rows written, or
    None when the marker says it already ran.
    """
    from chat.storage import ChatStorage

    with store.cursor() as cur:
        if is_backfill_done(cur, USER_MESSAGES_BACKFILL):
            return None
        rows: list[tuple] = []
        for conv in conversations:
            transcript = read_messages(conv["id"])
            channel, timestamps, routine_id, autoproject_id = (
                ChatStorage.filter_human_user_messages(
                    transcript,
                    origin=conv.get("origin"),
                    routine_id=conv.get("routine_id"),
                    autoproject_id=conv.get("autoproject_id"),
                )
            )
            if not timestamps:
                continue
            created = conv.get("created_at") or utcnow()
            if isinstance(created, datetime) and created.tzinfo is not None:
                created = (created - created.utcoffset()).replace(tzinfo=None)
            for ts in timestamps:
                stamp = _parse_transcript_timestamp(ts) or created
                if cutoff is not None and stamp >= cutoff:
                    continue
                rows.append((
                    stamp, conv["id"], int(conv["user_id"]), channel,
                    "backfill", conv.get("project_id"), routine_id,
                    autoproject_id,
                ))
        placeholders = ", ".join("?" for _ in USER_MESSAGES_COLUMNS)
        cur.execute("BEGIN TRANSACTION")
        try:
            if rows:
                cur.executemany(
                    f"INSERT INTO user_messages ({', '.join(USER_MESSAGES_COLUMNS)}) "
                    f"VALUES ({placeholders})",
                    rows,
                )
            cur.execute(
                "INSERT INTO _backfills (name, completed_at, row_count) VALUES (?, ?, ?)",
                [USER_MESSAGES_BACKFILL, utcnow(), len(rows)],
            )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return len(rows)


async def run_user_messages_backfill(cutoff: Optional[datetime] = None) -> None:
    """Lifespan task: import pre-ledger human user messages once."""
    store = get_store()
    if store is None:
        return
    from chat.storage import ChatStorage
    from db.conversation_store import list_conversation_activity_rows

    try:
        with store.cursor() as cur:
            if is_backfill_done(cur, USER_MESSAGES_BACKFILL):
                return
        conversations = await list_conversation_activity_rows()
        written = await asyncio.to_thread(
            backfill_user_messages, store, conversations,
            ChatStorage.read_transcript_user_messages, cutoff,
        )
        if written is not None:
            logger.info(
                "Backfilled user_messages from chat_history.json: %d row(s) across "
                "%d conversation(s) scanned", written, len(conversations),
            )
    except Exception:
        logger.exception("user_messages backfill failed; will retry next boot")


async def run_tool_calls_backfill(cutoff: Optional[datetime] = None) -> None:
    """Lifespan task: import the pre-ledger transcript tool calls once."""
    store = get_store()
    if store is None:
        return
    from chat.storage import ChatStorage
    from db.conversation_store import list_conversation_activity_rows

    try:
        with store.cursor() as cur:
            if is_backfill_done(cur, TOOL_CALLS_BACKFILL):
                return
        conversations = await list_conversation_activity_rows()
        written = await asyncio.to_thread(
            backfill_tool_calls, store, conversations,
            ChatStorage.list_transcript_tool_calls, cutoff,
        )
        if written is not None:
            logger.info(
                "Backfilled tool_calls from chat_history.json: %d row(s) across "
                "%d conversation(s) scanned", written, len(conversations),
            )
    except Exception:
        logger.exception("tool_calls backfill failed; will retry next boot")


async def run_tool_calls_authed_service_backfill() -> None:
    """Lifespan task: attribute pre-migration authed_get/authed_post rows once."""
    store = get_store()
    if store is None:
        return
    from chat.storage import ChatStorage

    try:
        with store.cursor() as cur:
            if is_backfill_done(cur, TOOL_CALLS_AUTHED_SERVICE_BACKFILL):
                return
        updated = await asyncio.to_thread(
            backfill_tool_calls_authed_service,
            store,
            ChatStorage.list_transcript_tool_calls,
        )
        if updated is not None:
            logger.info(
                "Backfilled tool_calls.service from chat_history.json: %d row(s) updated",
                updated,
            )
    except Exception:
        logger.exception("tool_calls authed_service backfill failed; will retry next boot")


async def run_skill_reads_backfill() -> None:
    """Lifespan task: import the pre-ledger sidecars once (see module doc)."""
    store = get_store()
    if store is None:
        return
    from chat.storage import ChatStorage
    from db.conversation_store import list_conversation_activity_rows

    try:
        with store.cursor() as cur:
            if is_backfill_done(cur, SKILL_READS_BACKFILL):
                return
        conversations = await list_conversation_activity_rows()
        written = await asyncio.to_thread(
            backfill_skill_reads, store, conversations, ChatStorage.get_skill_read_ids,
        )
        if written is not None:
            logger.info(
                "Backfilled skill_loads from skill_reads.json: %d row(s) across "
                "%d conversation(s) scanned", written, len(conversations),
            )
    except Exception:
        logger.exception("skill_reads backfill failed; will retry next boot")
