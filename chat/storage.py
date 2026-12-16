"""Chat storage management for conversation persistence.

Conversation metadata (user ownership, timestamps) is stored in SQLite via
db/conversation_store.py.  The actual conversation content lives on disk:

    data/chats/{conversation_id}/
        chat_history.json   — message history + per-conversation notice flags
                              (see get_conversation_flags)
        sdk_history.json    — Gemini SDK session history (API mode only)
        workspace/          — the conversation workspace: files uploaded by the
                              user or written by the agent, for standalone AND
                              project conversations
                              (``ChatStorage.get_conversation_workspace_root``)

    data/projects/{project_id}/
        project.db          — per-project SQLite database
        workspace/
            workspace/      — the project workspace shared by every conversation
                              of the project
                              (``ChatStorage.get_project_workspace_root``)

User subdirectories (data/chats/{user_id}/) are no longer used after the
b3f9a1c2d4e5 Alembic migration.

chat_history.json write path: every writer replaces the file atomically
with compact JSON (``write_json_atomic``), and every read-modify-write
holds the conversation's file lock (``_transcript_file_lock``). Message appends run
their read-modify-write in a worker thread, one at a time per
conversation in call order (``_transcript_append_lock``); async callers of
the other writers (notice flags, action-request / connect-request /
autoproject-question status) use the ``*_async`` wrappers so they also
acquire the file lock off the event loop, never interleaving with a
threaded append or stalling the loop on mutex contention.
"""

import asyncio
import contextlib
import json
import logging
import os
import threading
import uuid
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, List, Dict, Optional, TypeVar

from config.paths import CHATS_DIR, DOCS_DIR, PROJECTS_DIR, TABLES_DIR, AUTOPROJECTS_DIR

if TYPE_CHECKING:
    from chat.docs.notes import NotesSeen

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


# Server-set, persisted-once booleans at the top level of chat_history.json
# (see ChatStorage.get_conversation_flags). ``legacy_shared_workspace``: a
# project conversation whose earlier files live in the shared project
# workspace; ``converted_from_standalone``: turned into a project's first
# conversation by POST /projects/from-conversation, files left in place;
# ``own_workspace``: the explicit post-cutover marker -- set when a project
# conversation is created (create_project_conversation) or converted
# (from-conversation), i.e. the conversation has always had its own
# conversation workspace.
#
# Legacy detection (run_conversation_turn, via
# chat.gemini_api.conversation._resolve_workspace_notice_flags): on a project
# conversation's first turn without ``own_workspace``, a history with at least
# one ``role: "assistant"`` message marks it a legacy project conversation --
# its earlier files live in the shared project workspace -- and sets
# ``legacy_shared_workspace``; either way ``own_workspace`` is then set, so
# the check runs once per conversation. Standalone conversations are never
# touched. The presence of ``chats/{cid}/workspace/`` must NOT be used for
# this: file_storage.validate_path and the tool handlers'
# conversation_workspace_dir mkdir that dir as a side effect of merely
# opening the conversation or running any tool.
CONVERSATION_NOTICE_FLAGS = (
    "legacy_shared_workspace", "converted_from_standalone", "own_workspace",
)


def utc_timestamp() -> str:
    """Return current UTC time as ISO 8601 string with Z suffix."""
    return datetime.utcnow().isoformat() + "Z"


def _parse_datetime(ts: str) -> datetime:
    """Parse an ISO 8601 timestamp string into a datetime (UTC-aware).

    Handles strings with a trailing 'Z' (produced by utc_timestamp()) as
    well as plain '+00:00' offset strings.
    """
    ts = ts.strip()
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        # Fall back: treat as naive UTC
        return datetime.fromisoformat(ts.split("+")[0]).replace(tzinfo=timezone.utc)


def _compute_auto_title(content: str) -> str:
    """Derive the cached sidebar title from a user message body.

    Mirrors the slicing rule that ``list_conversations`` previously applied
    inline: first 50 chars, with a trailing ``...`` ellipsis if the message
    is longer. Empty / non-string content yields ``""`` so the caller can
    skip persisting (no useful title to cache).
    """
    if not isinstance(content, str) or not content:
        return ""
    if len(content) > 50:
        return content[:50] + "..."
    return content[:50]


def _publish_appended_to_bus(
    conversation_id: str,
    appended: list[tuple[int, dict]],
) -> None:
    """Best-effort fan-out of newly-appended messages to persistent-WS
    subscribers.

    Mirrors the publish step in ``chat/_flush_helper.py:make_flush_callback``
    so callers that go through the single-message ``append_message`` path
    (the realtime socket's user-message append, the Slack socket-mode
    user-message append, the routine scheduler) ALSO push their bubbles
    to onlooker tabs. Without this, a second tab viewing the same
    conversation never learned about the user message and only saw the
    assistant's reply.

    Failures here never roll back the disk write -- the publish is purely
    a UI-liveness optimisation.
    """
    if not appended:
        return
    try:
        from chat.realtime.bus import bus
        from chat.realtime.events import make_message_appended
        from chat.realtime.replay_buffer import replay_buffer
    except Exception:
        # Realtime package not importable (shouldn't happen in normal
        # runtime). Silently skip; the next durable event recovers the tab.
        return

    for seq, msg in appended:
        try:
            replay_buffer.append(conversation_id, seq, msg)
        except Exception:
            logger.debug(
                "[storage] replay_buffer.append failed "
                "(conversation=%s, seq=%s)",
                conversation_id, seq, exc_info=True,
            )
        try:
            bus.publish_to_conversation(
                conversation_id,
                make_message_appended(conversation_id, seq),
            )
        except Exception:
            logger.debug(
                "[storage] bus.publish_to_conversation failed "
                "(conversation=%s, seq=%s)",
                conversation_id, seq, exc_info=True,
            )


# ----------------------------------------------------------------------
# chat_history.json write path (see the module docstring)
# ----------------------------------------------------------------------

# Per-conversation locks, held only while in use (weak values), so the
# registries do not grow with every conversation the process touches.
_transcript_file_locks: "weakref.WeakValueDictionary[str, Any]" = (
    weakref.WeakValueDictionary()
)
_transcript_file_locks_guard = threading.Lock()
_transcript_append_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


def _transcript_file_lock(conversation_id: str) -> Any:
    """Return the ``threading.Lock`` guarding this conversation's chat_history.json.

    Every read-modify-write of the file holds it, whether it runs in a
    worker thread (message appends) or on the event loop (the synchronous
    writers). An event-loop writer can therefore block for at most one
    in-flight append write.
    """
    with _transcript_file_locks_guard:
        lock = _transcript_file_locks.get(conversation_id)
        if lock is None:
            lock = threading.Lock()
            _transcript_file_locks[conversation_id] = lock
        return lock


def _transcript_append_lock(conversation_id: str) -> asyncio.Lock:
    """Return the ``asyncio.Lock`` that orders this conversation's appends.

    ``asyncio.Lock`` wakes waiters FIFO, so appends to one conversation
    land (and get their seqs) in call order and never overlap, while
    appends to other conversations proceed in parallel. Only touched from
    the event loop, so the registry needs no guard.
    """
    lock = _transcript_append_locks.get(conversation_id)
    if lock is None:
        lock = asyncio.Lock()
        _transcript_append_locks[conversation_id] = lock
    return lock


def write_json_atomic(path: Path, data: Any) -> None:
    """Replace ``path`` with ``data`` as compact JSON.

    Serializes with the C encoder in one call, writes a sibling temp file
    and ``os.replace``s it over ``path``, so a concurrent reader (on the
    loop or in a thread) sees either the old or the new file, never a
    partial one, and a process dying mid-write leaves the old file. No
    fsync (the files are rewritten on every flushed event): surviving a
    power loss is left to the OS, as with a plain in-place write.
    """
    payload = json.dumps(data, separators=(",", ":"))
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w") as f:
            f.write(payload)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _seq_high_water_from(chat_data: Any) -> int:
    """Highest ``seq`` in an already-parsed chat_history.json.

    Pre-migration files have no ``seq`` field on any message; in that
    case the high water is ``len(messages)`` so the next append starts
    numbering from one past the existing message count.
    """
    messages = (chat_data.get("messages") if isinstance(chat_data, dict) else None) or []
    max_seq = 0
    any_seq = False
    for msg in messages:
        if isinstance(msg, dict) and isinstance(msg.get("seq"), int):
            any_seq = True
            if msg["seq"] > max_seq:
                max_seq = msg["seq"]
    if any_seq:
        return max_seq
    return len(messages)


def _retrieve_task_result(task: "asyncio.Future") -> None:
    """Mark a finished task's outcome as retrieved, logging a failure."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning(
            "[storage] work finished after its caller was cancelled, with an error",
            exc_info=exc,
        )


async def run_to_completion(awaitable: Awaitable[_T]) -> _T:
    """Await ``awaitable`` so that cancelling the caller cannot abandon it midway.

    The work runs as its own task. When the caller is cancelled while it is
    in flight, the caller keeps waiting for it to finish and then re-raises
    the cancellation. A transcript write and its bookkeeping (DB cache,
    flush counter, bus publish) therefore either have not started or have
    fully finished by the time the caller's cancel handlers run -- a
    half-recorded write would otherwise be re-appended by the final flush.
    A second cancel stops the waiting; the work still finishes on its own.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            try:
                await asyncio.wait([task])
            except asyncio.CancelledError:
                task.add_done_callback(_retrieve_task_result)
                raise
        _retrieve_task_result(task)
        raise


class InvalidStorageIdError(ValueError):
    """A conversation, project, doc, table or AutoProject id cannot be turned into an on-disk path.

    Raised by the central path resolvers on ``ChatStorage`` for ids that are
    not a single canonical path segment (empty, ``.``, ``..``, containing a
    separator, absolute) or whose resolved directory would not live under
    ``CHATS_DIR`` / ``PROJECTS_DIR`` / ``DOCS_DIR`` / ``TABLES_DIR`` /
    ``AUTOPROJECTS_DIR`` (e.g. a planted symlink). Subclasses ``ValueError``
    so callers that already treat a bad id as a cache miss or a 4xx keep
    working.
    """


def _validate_id_segment(value, label: str) -> str:
    """Return ``value`` if it is a single canonical path segment, else raise.

    ``Path(value).name != value`` rejects everything that could steer a join
    away from ``root / value``: empty strings, ``.``/``..``, embedded
    separators (``<id>/workspace/cache`` -- security finding #279217) and
    absolute paths. Ids are otherwise opaque (UUIDs in production, short
    fixture names in tests), so no format beyond that is enforced.
    """
    if not isinstance(value, str) or not value or Path(value).name != value:
        raise InvalidStorageIdError(f"Invalid {label} ID")
    return value


def _resolve_contained_dir(root: Path, segment: str) -> Path:
    """Return ``root / segment`` after confirming it resolves under ``root``.

    The canonical-segment check makes a lexical escape impossible; this
    guards the remaining physical one, a ``root/<segment>`` entry that is a
    symlink pointing outside the tree. The returned path is the plain join
    (not the resolved one) so callers and tests can keep reasoning about
    ``CHATS_DIR / id``.
    """
    candidate = root / segment
    root_resolved = root.resolve()
    try:
        candidate.resolve().relative_to(root_resolved)
    except ValueError as exc:
        raise InvalidStorageIdError(f"Invalid ID: {segment!r} escapes {root}") from exc
    return candidate


def _check_contained(root: Path, candidate: Path) -> Path:
    """Return ``candidate`` unchanged if it resolves under ``root``, else raise.

    Used by the workspace-root resolvers for the fixed segments they append
    below an already-validated id dir. ``root`` is that id dir itself (e.g.
    ``CHATS_DIR / cid``), not the data root, so a symlinked ``workspace``
    entry can point neither outside the data tree nor at another
    conversation's or project's workspace (``chats/A/workspace ->
    chats/B/workspace``). The id dir was already containment-checked against
    its data root by ``_resolve_contained_dir``, so "under the resolved id
    dir" implies "under the data root".
    """
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise InvalidStorageIdError(f"Invalid path: {candidate} escapes {root}") from exc
    return candidate


class ChatStorage:
    """Manages chat conversation storage and retrieval.

    Path helpers no longer accept user_id — the flat layout
    (data/chats/{conversation_id}/) makes the user dimension unnecessary.
    Ownership is authoritative in the conversations SQLite table.

    ``get_conversation_dir`` / ``get_project_dir`` / ``get_doc_dir`` /
    ``get_table_dir`` / ``get_autoproject_dir`` (and the helpers built on
    them) are the ONLY places that turn an id into a filesystem path. They
    validate the id and containment-check the result, so every caller is safe
    by construction; production code must not join ``CHATS_DIR`` /
    ``PROJECTS_DIR`` / ``DOCS_DIR`` / ``TABLES_DIR`` / ``AUTOPROJECTS_DIR``
    with an id itself. Ownership is
    deliberately NOT checked here -- schedulers, migrations and cross-user subagents resolve
    paths without a "current user"; HTTP routes go through
    ``chat.conversation_access`` which adds the DB ownership lookup.
    """

    # ------------------------------------------------------------------
    # Path resolvers (validated, containment-checked)
    # ------------------------------------------------------------------

    @staticmethod
    def get_conversation_dir(conversation_id: str) -> Path:
        """Return ``CHATS_DIR / conversation_id`` for a canonical, contained id.

        The directory is NOT created here; callers that need it to exist
        should call mkdir() themselves (only create_conversation does that).

        Raises:
            InvalidStorageIdError: non-canonical id or path outside CHATS_DIR.
        """
        _validate_id_segment(conversation_id, "conversation")
        return _resolve_contained_dir(CHATS_DIR, conversation_id)

    # Historical private name; same validated resolver.
    _get_conversation_dir = get_conversation_dir

    @staticmethod
    def get_project_dir(project_id: str) -> Path:
        """Return ``PROJECTS_DIR / project_id`` for a canonical, contained id.

        Raises:
            InvalidStorageIdError: non-canonical id or path outside PROJECTS_DIR.
        """
        _validate_id_segment(project_id, "project")
        return _resolve_contained_dir(PROJECTS_DIR, project_id)

    @staticmethod
    def get_project_db_path(project_id: str) -> Path:
        """Return the per-project SQLite database file path."""
        return ChatStorage.get_project_dir(project_id) / "project.db"

    @staticmethod
    def get_conversation_workspace_root(conversation_id: str) -> Path:
        """Return the conversation workspace root ``CHATS_DIR / id / "workspace"``.

        This is the browsable root itself (what the user sees as ``/``) for
        every conversation, standalone or in a project; callers must not
        append ``"workspace"`` to it. Inherits the canonical-id and
        containment checks of ``get_conversation_dir`` and additionally
        refuses a ``workspace`` entry that resolves outside this
        conversation's own dir (a planted symlink, incl. one into another
        conversation's workspace). The directory is NOT created here.

        Raises:
            InvalidStorageIdError: non-canonical id or path outside the
            conversation dir.
        """
        conversation_dir = ChatStorage.get_conversation_dir(conversation_id)
        return _check_contained(conversation_dir, conversation_dir / "workspace")

    @staticmethod
    def get_project_workspace_root(project_id: str) -> Path:
        """Return the project workspace root ``PROJECTS_DIR / id / "workspace" / "workspace"``.

        The browsable root shared by all conversations of the project. The
        doubled ``workspace/workspace`` is the historical on-disk layout;
        only this resolver knows about it. Inherits the canonical-id and
        containment checks of ``get_project_dir`` and additionally refuses
        a root that resolves outside this project's own dir (a planted
        symlink at either ``workspace`` level, incl. one into another
        project). The directory is NOT created here.

        Raises:
            InvalidStorageIdError: non-canonical id or path outside the
            project dir.
        """
        project_dir = ChatStorage.get_project_dir(project_id)
        return _check_contained(project_dir, project_dir / "workspace" / "workspace")

    @staticmethod
    def get_doc_dir(doc_id: str) -> Path:
        """Return ``DOCS_DIR / doc_id`` for a canonical, contained id.

        The sole id-to-path resolver for Quest Docs (``doc.md``, ``assets/``
        and ``revisions/`` live under it; see chat/docs/files.py). The
        directory is NOT created here.

        Raises:
            InvalidStorageIdError: non-canonical id or path outside DOCS_DIR.
        """
        _validate_id_segment(doc_id, "doc")
        return _resolve_contained_dir(DOCS_DIR, doc_id)

    @staticmethod
    def get_table_dir(table_id: str) -> Path:
        """Return ``TABLES_DIR / table_id`` for a canonical, contained id.

        The sole id-to-path resolver for Quest Tables (``table.db`` lives
        under it). The directory is NOT created here.

        Raises:
            InvalidStorageIdError: non-canonical id or path outside TABLES_DIR.
        """
        _validate_id_segment(table_id, "table")
        return _resolve_contained_dir(TABLES_DIR, table_id)

    @staticmethod
    def get_autoproject_dir(autoproject_id: str) -> Path:
        """Return ``AUTOPROJECTS_DIR / autoproject_id`` for a canonical, contained id.

        The sole id-to-path resolver for AutoProjects; the AutoProject workspace
        lives under it (:meth:`get_autoproject_workspace_root`). The directory is
        NOT created here.

        Raises:
            InvalidStorageIdError: non-canonical id or path outside AUTOPROJECTS_DIR.
        """
        _validate_id_segment(autoproject_id, "autoproject")
        return _resolve_contained_dir(AUTOPROJECTS_DIR, autoproject_id)

    @staticmethod
    def get_autoproject_workspace_root(autoproject_id: str) -> Path:
        """Return the AutoProject workspace root ``AUTOPROJECTS_DIR / id / "workspace"``.

        The browsable root shared by every run of the AutoProject
        (``autoproject://`` for the file tools, ``/autoproject`` in the
        sandbox). Inherits the canonical-id and containment checks of
        :meth:`get_autoproject_dir` and additionally refuses a ``workspace``
        entry that resolves outside this AutoProject's own dir (a planted
        symlink, incl. one into another AutoProject). The directory is NOT
        created here.

        Raises:
            InvalidStorageIdError: non-canonical id or path outside the
            AutoProject dir.
        """
        autoproject_dir = ChatStorage.get_autoproject_dir(autoproject_id)
        return _check_contained(autoproject_dir, autoproject_dir / "workspace")

    @staticmethod
    def _get_chat_history_file(conversation_id: str) -> Path:
        """Return the path to chat_history.json for a conversation."""
        return ChatStorage.get_conversation_dir(conversation_id) / "chat_history.json"

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @staticmethod
    async def create_conversation(user_id: int) -> tuple[str, str]:
        """Create a new conversation for a user.

        Creates the conversation directory, writes chat_history.json, and
        inserts a row into the conversations table via conversation_store.

        Args:
            user_id: User's integer ID.

        Returns:
            ``(conversation_id, created_at_iso)`` -- the route uses both to
            answer the create response without re-reading the JSON file we
            just wrote.
        """
        from db.conversation_store import create_conversation as db_create_conversation

        conversation_id = str(uuid.uuid4())
        conversation_dir = ChatStorage._get_conversation_dir(conversation_id)
        conversation_dir.mkdir(parents=True, exist_ok=True)

        created_at_str = utc_timestamp()

        # Write chat_history.json using the newer user_id (integer) format
        chat_data = {
            "id": conversation_id,
            "user_id": user_id,
            "created_at": created_at_str,
            "messages": []
        }

        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        write_json_atomic(chat_file, chat_data)

        # Insert metadata row into SQLite
        created_at_dt = _parse_datetime(created_at_str)
        await db_create_conversation(user_id, conversation_id, created_at_dt)

        return conversation_id, created_at_str

    @staticmethod
    async def create_slack_conversation(
        user_id: int,
        slack_channel_id: str,
        slack_thread_ts: str,
        slack_user_id: Optional[str] = None,
        model: Optional[str] = None,
    ) -> str:
        """Create a new Slack-originated conversation.

        Mirrors create_conversation() but marks origin="slack" and links
        the conversation to a (slack_channel_id, slack_thread_ts) pair via
        the slack_conversations table.

        Args:
            user_id: User's integer ID.
            slack_channel_id: Slack DM channel id (``D...``).
            slack_thread_ts: Slack ``ts`` of the top-level user DM.
            slack_user_id: Optional Slack user id of the DM partner.
            model: Optional LLM model ID to set on the conversation.

        Returns:
            conversation_id: UUID string for the new conversation.
        """
        from db.conversation_store import create_conversation as db_create_conversation
        from chat.slack_conversation_store import create_slack_conversation as db_create_slack

        conversation_id = str(uuid.uuid4())
        conversation_dir = ChatStorage._get_conversation_dir(conversation_id)
        conversation_dir.mkdir(parents=True, exist_ok=True)

        created_at_str = utc_timestamp()

        chat_data = {
            "id": conversation_id,
            "user_id": user_id,
            "created_at": created_at_str,
            "origin": "slack",
            "slack_channel_id": slack_channel_id,
            "slack_thread_ts": slack_thread_ts,
            "messages": [],
        }

        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        write_json_atomic(chat_file, chat_data)

        created_at_dt = _parse_datetime(created_at_str)
        await db_create_conversation(
            user_id, conversation_id, created_at_dt,
            model=model, origin="slack",
        )
        await db_create_slack(
            conversation_id=conversation_id,
            user_id=user_id,
            slack_channel_id=slack_channel_id,
            slack_thread_ts=slack_thread_ts,
            slack_user_id=slack_user_id,
        )

        return conversation_id

    @staticmethod
    async def create_user_subagent_conversation(
        user_id: int,
        model: Optional[str] = None,
        custom_name: Optional[str] = None,
    ) -> str:
        """Create a cross-user subagent conversation (origin="user_subagent").

        Mirrors create_conversation() but marks the origin so the web UI
        renders it read-only and run_conversation_turn picks the restricted
        subagent toolset. ``user_id`` is the TARGET user (the account the
        subagent runs in); the caller linkage lives on the
        user_subagent_runs row.

        Returns:
            conversation_id: UUID string for the new conversation.
        """
        from db.conversation_store import create_conversation as db_create_conversation
        from db.conversation_store import rename_conversation

        conversation_id = str(uuid.uuid4())
        conversation_dir = ChatStorage._get_conversation_dir(conversation_id)
        conversation_dir.mkdir(parents=True, exist_ok=True)

        created_at_str = utc_timestamp()

        chat_data = {
            "id": conversation_id,
            "user_id": user_id,
            "created_at": created_at_str,
            "origin": "user_subagent",
            "messages": [],
        }

        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        write_json_atomic(chat_file, chat_data)

        created_at_dt = _parse_datetime(created_at_str)
        await db_create_conversation(
            user_id, conversation_id, created_at_dt,
            model=model, origin="user_subagent",
        )
        if custom_name:
            try:
                await rename_conversation(
                    user_id, conversation_id, custom_name[:100],
                )
            except Exception:
                pass  # Non-fatal; the auto-title fallback still works

        return conversation_id

    @staticmethod
    async def create_inference_api_conversation(
        user_id: int,
        model: Optional[str] = None,
    ) -> str:
        """Create a one-shot inference API conversation (origin="inference_api").

        Mirrors create_user_subagent_conversation(): the origin marks the
        conversation read-only in the web UI and makes run_conversation_turn pick
        the restricted inference toolset + headless system prompt. The run
        is driven by chat/inference_api.py on behalf of ``user_id`` (the
        owner of the bearer token that authenticated the API call).

        Returns:
            conversation_id: UUID string for the new conversation.
        """
        from db.conversation_store import create_conversation as db_create_conversation

        conversation_id = str(uuid.uuid4())
        conversation_dir = ChatStorage._get_conversation_dir(conversation_id)
        conversation_dir.mkdir(parents=True, exist_ok=True)

        created_at_str = utc_timestamp()

        chat_data = {
            "id": conversation_id,
            "user_id": user_id,
            "created_at": created_at_str,
            "origin": "inference_api",
            "messages": [],
        }

        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        write_json_atomic(chat_file, chat_data)

        created_at_dt = _parse_datetime(created_at_str)
        await db_create_conversation(
            user_id, conversation_id, created_at_dt,
            model=model, origin="inference_api",
        )

        return conversation_id

    @staticmethod
    async def create_autoproject_run_conversation(
        user_id: int,
        autoproject_id: str,
        *,
        model: Optional[str] = None,
    ) -> str:
        """Create the conversation for one run of an AutoProject (origin="autoproject").

        Mirrors create_inference_api_conversation(): ``chat_history.json``
        and the row both carry ``origin="autoproject"`` and ``autoproject_id``. The row
        never has a ``project_id`` (an AutoProject run never belongs to a
        project; its mode is ``autoprojects.public``), takes no unread state of its own (unread lives on the
        AutoProject) and stays out of the Conversations sidebar and search
        (``list_conversations_meta(include_autoproject_runs=False)``).

        No access checks happen here: the AutoProject service checks the feature
        gate, ownership, the archive flag and the one-active-run rule before
        calling this. The ``autoproject_runs`` row is allocated later, when the
        run's single user message arrives.

        Args:
            user_id: The AutoProject owner's integer ID.
            autoproject_id: The AutoProject this run belongs to.
            model: Optional LLM model ID to set on the conversation.

        Returns:
            conversation_id: UUID string for the new conversation.
        """
        from chat.autoprojects.constants import AUTOPROJECT_CONVERSATION_ORIGIN
        from db.conversation_store import create_conversation as db_create_conversation

        conversation_id = str(uuid.uuid4())
        conversation_dir = ChatStorage._get_conversation_dir(conversation_id)
        conversation_dir.mkdir(parents=True, exist_ok=True)

        created_at_str = utc_timestamp()

        chat_data = {
            "id": conversation_id,
            "user_id": user_id,
            "created_at": created_at_str,
            "origin": AUTOPROJECT_CONVERSATION_ORIGIN,
            "autoproject_id": autoproject_id,
            "messages": [],
        }

        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        write_json_atomic(chat_file, chat_data)

        created_at_dt = _parse_datetime(created_at_str)
        await db_create_conversation(
            user_id, conversation_id, created_at_dt,
            model=model, origin=AUTOPROJECT_CONVERSATION_ORIGIN, autoproject_id=autoproject_id,
        )

        return conversation_id

    @staticmethod
    def get_conversation(conversation_id: str) -> Optional[Dict]:
        """Get conversation history from disk.

        This reads the chat_history.json file for the given conversation_id.
        It does NOT perform an ownership check — callers that need to verify
        ownership should call db.conversation_store.get_conversation_meta()
        first.

        Args:
            conversation_id: Conversation UUID.

        Returns:
            Dictionary with conversation data, or None if the file does not exist.
        """
        chat_file = ChatStorage._get_chat_history_file(conversation_id)

        if not chat_file.exists():
            return None

        with open(chat_file, "r") as f:
            return json.load(f)

    @staticmethod
    async def list_conversations(
        user_id: int,
        include_archived: bool = False,
        *,
        exclude_projects: bool = False,
        include_slack: bool = True,
        include_inference: bool = True,
        limit: Optional[int] = None,
        before: Optional[tuple] = None,
    ) -> List[Dict]:
        """List conversations for a user, ordered by most recently active.

        Defaults return the full list; the keyword-only filter/paging params
        are passed straight through to ``list_conversations_meta`` (see its
        docstring for cursor semantics).

        Resolves each row's display title without opening chat_history.json:
        ``custom_name`` wins, otherwise the cached ``auto_title`` (filled in
        on the first user-message append). Falls back to a one-shot file
        read only for legacy rows that were created before the auto_title
        cache existed and have not been rewritten since (the lifespan
        backfill closes this gap on startup; this fallback covers boots
        between deploy and backfill).

        Args:
            user_id: User's integer ID.
            include_archived: If True, include archived conversations in results.

        Returns:
            List of conversation metadata dicts, most recent first.
        """
        from db.conversation_store import list_conversations_meta

        meta_rows = await list_conversations_meta(
            user_id,
            include_archived=include_archived,
            exclude_projects=exclude_projects,
            include_slack=include_slack,
            include_inference=include_inference,
            limit=limit,
            before=before,
        )

        conversations = []
        for meta in meta_rows:
            conv_id = meta["id"]
            title = ChatStorage._resolve_list_title(conv_id, meta)

            conversations.append({
                "id": conv_id,
                "title": title,
                "created_at": meta["created_at"],
                "last_message_at": meta["last_message_at"],
                "project_id": meta.get("project_id"),
                "routine_id": meta.get("routine_id"),
                "model": meta.get("model"),
                "archived": meta.get("archived", False),
                "custom_name": meta.get("custom_name"),
                "origin": meta.get("origin"),
                "unread_seq": meta.get("unread_seq") or 0,
                "read_seq": meta.get("read_seq") or 0,
            })

        return conversations

    @staticmethod
    def _title_from_loaded_conversation(meta: Dict, chat_data: Optional[Dict]) -> str:
        """Pick the sidebar title from DB metadata plus an already-loaded transcript.

        Pure in-memory counterpart to :meth:`_resolve_list_title` for callers
        that have already read ``chat_history.json`` off disk.
        """
        custom = meta.get("custom_name")
        if custom:
            return custom
        auto = meta.get("auto_title")
        if auto:
            return auto
        if not meta.get("last_message_seq") or not isinstance(chat_data, dict):
            return "New Chat"
        messages = chat_data.get("messages") or []
        for msg in messages:
            if msg.get("role") == "user":
                content = msg.get("content") or ""
                if len(content) > 50:
                    return content[:50] + "..."
                return content[:50] or "New Chat"
        return "New Chat"

    @staticmethod
    def _resolve_list_title(conversation_id: str, meta: Dict) -> str:
        """Pick the sidebar title for a conversation row.

        ``custom_name`` wins when set; otherwise the cached ``auto_title``
        (populated by ``append_message`` on first user message). Legacy rows
        where ``auto_title`` is NULL but ``last_message_seq > 0`` fall back
        to a file read so titles remain correct across the rollout window.
        Rows with no on-disk file (corrupted) and no cached title display
        the placeholder ``"New Chat"``.
        """
        custom = meta.get("custom_name")
        if custom:
            return custom
        auto = meta.get("auto_title")
        if auto:
            return auto
        # Legacy fallback: pre-cache rows that already have user messages.
        # The lifespan backfill repairs this lazily; this branch only fires
        # when the backfill hasn't run yet (boot window) or for a brand-new
        # row that hasn't received its first user message.
        if not meta.get("last_message_seq"):
            return "New Chat"
        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        try:
            with open(chat_file, "r") as f:
                chat_data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, KeyError):
            return "New Chat"
        messages = chat_data.get("messages") or []
        for msg in messages:
            if msg.get("role") == "user":
                content = msg.get("content") or ""
                if len(content) > 50:
                    return content[:50] + "..."
                return content[:50] or "New Chat"
        return "New Chat"

    @staticmethod
    def count_user_message_active_days(conversation_id: str) -> int:
        """Number of distinct UTC days on which the user sent a message.

        Whole-lifetime variant of :meth:`user_message_active_days` (see there
        for the read semantics). Missing or unreadable history counts as 0 --
        deleted conversations still appear in the admin cost analytics, just
        without an activity profile.
        """
        return len(ChatStorage.user_message_active_days(conversation_id))

    @staticmethod
    def user_message_active_days(
        conversation_id: str,
        start_day: Optional[str] = None,
        end_day: Optional[str] = None,
    ) -> set:
        """Distinct UTC days ("YYYY-MM-DD") on which the user sent a message.

        Reads chat_history.json and collects unique dates among user-role
        message timestamps (ISO-8601 UTC strings, so the date is the first
        10 characters), optionally clipped to the inclusive
        ``[start_day, end_day]`` ISO-date window (the admin user report
        aggregates per-range). Returns the day set (not a count) so callers
        can union days across conversations without double-counting. Missing
        or unreadable history yields an empty set.
        """
        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        try:
            with open(chat_file, "r") as f:
                chat_data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return set()
        return {
            day
            for msg in chat_data.get("messages") or []
            if isinstance(msg, dict)
            and msg.get("role") == "user"
            and isinstance(msg.get("timestamp"), str)
            and (day := msg["timestamp"][:10])
            and (start_day is None or day >= start_day)
            and (end_day is None or day <= end_day)
        }

    @staticmethod
    def _read_seq_high_water(conversation_id: str) -> int:
        """Compute the highest ``seq`` already on disk for a conversation.

        Pre-migration files have no ``seq`` field on any message; in that
        case we fall back to ``len(messages)`` so the next append starts
        numbering from one past the existing message count. This is
        idempotent across restarts: the JSON file remains the source of
        truth, and the migration backfill plus this read keep the DB
        ``last_message_seq`` aligned. The appends do not call this: they
        compute the same value (``_seq_high_water_from``) from the
        transcript they already parsed.
        """
        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        if not chat_file.exists():
            return 0
        try:
            with open(chat_file, "r") as f:
                chat_data = json.load(f)
        except Exception:
            return 0
        return _seq_high_water_from(chat_data)

    @staticmethod
    def _append_messages_to_file(
        conversation_id: str, messages: List[Dict],
    ) -> list[tuple[int, Dict]]:
        """Stamp ``messages`` with seqs and append them to chat_history.json.

        The blocking half of an append, run in a worker thread under the
        conversation's file lock: one read and parse of the transcript, the
        seq high water taken from that same parse, one atomic compact
        rewrite. Returns ``[(seq, message), ...]``; the dicts are stamped
        in place.

        Raises:
            FileNotFoundError: the conversation has no chat_history.json.
        """
        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        with _transcript_file_lock(conversation_id):
            if not chat_file.exists():
                raise FileNotFoundError(f"Conversation {conversation_id} not found")
            if not messages:
                return []
            with open(chat_file, "r") as f:
                chat_data = json.load(f)
            next_seq = _seq_high_water_from(chat_data)
            appended: list[tuple[int, Dict]] = []
            for message in messages:
                next_seq += 1
                message["seq"] = next_seq
                chat_data["messages"].append(message)
                appended.append((next_seq, message))
            write_json_atomic(chat_file, chat_data)
        return appended

    @staticmethod
    async def _append_to_transcript(
        conversation_id: str,
        messages: List[Dict],
        *,
        latest_ts: Optional[str],
        auto_title: Optional[str],
    ) -> list[tuple[int, Dict]]:
        """Shared core of ``append_message`` / ``append_structured_messages``.

        Under the conversation's append lock: the file write in a worker
        thread (``_append_messages_to_file``), then ONE DB session for the
        sidebar timestamp, the ``last_message_seq`` cache and the auto
        title (``record_messages_appended``; failures are logged and
        non-fatal, the file stays the source of truth). The whole append
        runs to completion even if the caller is cancelled meanwhile.
        """
        from db.conversation_store import record_messages_appended

        async def _commit() -> list[tuple[int, Dict]]:
            async with _transcript_append_lock(conversation_id):
                appended = await asyncio.to_thread(
                    ChatStorage._append_messages_to_file, conversation_id, messages,
                )
                if appended:
                    try:
                        await record_messages_appended(
                            conversation_id,
                            last_message_at=_parse_datetime(latest_ts) if latest_ts else None,
                            last_message_seq=appended[-1][0],
                            auto_title=auto_title or None,
                        )
                    except Exception:
                        # Non-fatal: the messages are on disk; the next
                        # append (or the startup backfill) realigns the DB.
                        logger.warning(
                            "[storage] conversation metadata update failed "
                            "(conversation=%s)", conversation_id, exc_info=True,
                        )
                return appended

        return await run_to_completion(_commit())

    @staticmethod
    def _auto_title_for(content: Any) -> str:
        """Sidebar title for a user message, ignoring a leading flags line.

        The ``%%flags[...]`` magic line stays in the persisted message (the
        visible bubble keeps it so it survives copy-paste); only the title
        is derived from a flags-stripped copy. ``parse_flags_line`` is a
        no-op for a message without that line.
        """
        from chat.conversation_flags import parse_flags_line
        _, title_source = parse_flags_line(content)
        return _compute_auto_title(title_source)

    @staticmethod
    async def append_message(
        conversation_id: str,
        role: str,
        content: str,
        timestamp: Optional[str] = None,
        attachments: Optional[List[Dict]] = None,
    ) -> tuple[int, dict]:
        """Append a message to conversation history.

        After writing the file, updates last_message_at, last_message_seq
        (and, for a user message, the cached auto title) in the DB so the
        sidebar sort order and the WS subscribe handler both stay current.
        The file write runs off the event loop; see ``_append_to_transcript``.

        Args:
            conversation_id: Conversation UUID.
            role: Message role ('user' or 'assistant').
            content: Message content.
            timestamp: Optional ISO timestamp (defaults to current UTC time).
            attachments: Optional list of attachment ref dicts (e.g., pasted
                image refs from the composer). When non-empty, the list is
                persisted on the message row as ``attachments`` so the
                transcript can render thumbnails after a reload.

        Returns:
            ``(seq, message)`` tuple for the freshly-appended message. The
            persistent-WS flush callback uses the seq to publish a
            ``message_appended`` event after the disk write.
        """
        ts = timestamp or utc_timestamp()
        message: dict = {
            "role": role,
            "content": content,
            "timestamp": ts,
        }
        if attachments:
            message["attachments"] = attachments

        # The first user message's flags-stripped body becomes the cached
        # sidebar title (the store only fills it in once).
        auto_title = ChatStorage._auto_title_for(content) if role == "user" else None
        ((new_seq, message),) = await ChatStorage._append_to_transcript(
            conversation_id, [message], latest_ts=ts, auto_title=auto_title,
        )

        # Publish ``message_appended`` for this message so persistent-WS
        # subscribers (other tabs / the web UI watching a Slack-driven
        # conversation) see the user bubble immediately. ``append_message``
        # is the single-message path used at turn-start; the flush callback
        # in ``_flush_helper.py`` covers ``append_structured_messages`` for
        # the assistant side.
        _publish_appended_to_bus(conversation_id, [(new_seq, message)])

        return new_seq, message

    @staticmethod
    async def append_structured_messages(
        conversation_id: str,
        messages: List[Dict]
    ) -> list[tuple[int, Dict]]:
        """Append structured messages to conversation history.

        Messages can have different types:
        - type: "text"        — regular text with role and content
        - type: "tool_use"    — tool invocation with tool_name, tool_input, tool_id
        - type: "tool_result" — tool output with tool_id, tool_output

        Each appended message is stamped with a per-conversation monotonic
        ``seq``. The new high-water seq is mirrored into the DB cache so the
        persistent-WS subscribe handler can answer up_to_date / catchup /
        resync without re-reading the file.

        After writing the file, updates last_message_at in the DB to the
        timestamp of the last message in the batch. The file write runs off
        the event loop; see ``_append_to_transcript``.

        Args:
            conversation_id: Conversation UUID.
            messages: List of message dicts, each with a 'type' field.

        Returns:
            ``[(seq, message), ...]`` for each newly appended message, in
            append order. Callers (the shared flush callback) use the seq
            values to publish ``message_appended`` events on the persistent
            WS bus after the disk write succeeds.
        """
        latest_ts: Optional[str] = None
        first_user_content: Optional[str] = None
        for message in messages:
            if "timestamp" not in message:
                message["timestamp"] = utc_timestamp()
            latest_ts = message["timestamp"]
            if (
                first_user_content is None
                and message.get("role") == "user"
                and isinstance(message.get("content"), str)
            ):
                first_user_content = message["content"]

        # The first user message in the batch supplies the cached sidebar
        # title (idempotent across batches; flags line stripped).
        auto_title = (
            ChatStorage._auto_title_for(first_user_content)
            if first_user_content is not None else None
        )
        return await ChatStorage._append_to_transcript(
            conversation_id, messages, latest_ts=latest_ts, auto_title=auto_title,
        )

    @staticmethod
    def update_connect_request_message(
        conversation_id: str,
        wait_handle_id: str,
        status: str,
    ) -> None:
        """Update the persisted ``connect_request`` card entry in place.

        The connect-request resolve endpoint writes the outcome
        (``connected`` / ``declined``) into the card keyed by its
        ``wait_handle_id`` so a reload shows the same collapsed state the
        live UI shows. Best-effort like
        :meth:`update_action_request_message`.
        """
        ChatStorage._rewrite_message_in_place(
            conversation_id,
            lambda msg: (
                msg.get("type") == "connect_request"
                and msg.get("wait_handle_id") == wait_handle_id
            ),
            {"status": status},
        )

    @staticmethod
    async def update_connect_request_message_async(
        conversation_id: str,
        wait_handle_id: str,
        status: str,
    ) -> None:
        """Async wrapper around :meth:`update_connect_request_message`.

        Runs the ``_transcript_file_lock`` acquisition and file rewrite in a
        worker thread so it never stalls the asyncio event loop.
        """
        await asyncio.to_thread(
            ChatStorage.update_connect_request_message,
            conversation_id=conversation_id,
            wait_handle_id=wait_handle_id,
            status=status,
        )

    @staticmethod
    def update_autoproject_question_message(
        conversation_id: str,
        wait_handle_id: str,
        fields: Dict,
    ) -> None:
        """Merge *fields* into the persisted ``autoproject_question`` entry in place.

        Answering an AutoProject run's question (``answered`` plus the
        ``answer``) or cancelling it (``cancelled``) writes the outcome into
        the entry keyed by its ``wait_handle_id``, so the run view shows the
        same state the AutoProject page shows (chat/autoprojects/questions.py).
        Best-effort like :meth:`update_connect_request_message`.
        """
        ChatStorage._rewrite_message_in_place(
            conversation_id,
            lambda msg: (
                msg.get("type") == "autoproject_question"
                and msg.get("wait_handle_id") == wait_handle_id
            ),
            fields,
        )

    @staticmethod
    async def update_autoproject_question_message_async(
        conversation_id: str,
        wait_handle_id: str,
        fields: Dict,
    ) -> None:
        """Async wrapper around :meth:`update_autoproject_question_message`."""
        await asyncio.to_thread(
            ChatStorage.update_autoproject_question_message,
            conversation_id,
            wait_handle_id,
            fields,
        )

    @staticmethod
    def _rewrite_message_in_place(
        conversation_id: str,
        matches,
        fields: Dict,
    ) -> None:
        """Merge *fields* into the first chat-history entry *matches*
        accepts. Silent no-op on a missing file or entry; holds the
        conversation's file lock."""
        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        with _transcript_file_lock(conversation_id):
            if not chat_file.exists():
                return
            try:
                with open(chat_file, "r") as f:
                    chat_data = json.load(f)
            except Exception:
                return
            changed = False
            for msg in chat_data.get("messages") or []:
                if isinstance(msg, dict) and matches(msg):
                    msg.update(fields)
                    changed = True
                    break
            if not changed:
                return
            try:
                write_json_atomic(chat_file, chat_data)
            except Exception:
                # Best-effort: a failed disk write must not break the resolve.
                pass

    @staticmethod
    def update_action_request_message(
        conversation_id: str,
        request_id: int,
        status: str,
        result: Optional[Dict] = None,
        feedback: Optional[str] = None,
    ) -> None:
        """Update the persisted ``action_request`` chat-history entry in place.

        Locates the matching ``{"type": "action_request", "request_id": N}``
        entry in chat_history.json and rewrites its ``status`` (and adds
        ``result`` / ``feedback`` fields when provided) so a page reload
        or replay shows the same outcome the live UI shows. Best-effort:
        a missing file or missing entry is a silent no-op. Holds the
        conversation's file lock (see the module docstring).
        """
        fields: Dict = {"status": status}
        if result is not None:
            fields["result"] = result
        if feedback is not None:
            fields["feedback"] = feedback
        ChatStorage._rewrite_message_in_place(
            conversation_id,
            lambda msg: (
                msg.get("type") == "action_request"
                and msg.get("request_id") == request_id
            ),
            fields,
        )

    @staticmethod
    async def update_action_request_message_async(
        conversation_id: str,
        request_id: int,
        status: str,
        result: Optional[Dict] = None,
        feedback: Optional[str] = None,
    ) -> None:
        """Async wrapper around :meth:`update_action_request_message`.

        Runs the ``_transcript_file_lock`` acquisition and file rewrite in a
        worker thread so it never stalls the asyncio event loop.
        """
        await asyncio.to_thread(
            ChatStorage.update_action_request_message,
            conversation_id=conversation_id,
            request_id=request_id,
            status=status,
            result=result,
            feedback=feedback,
        )

    # ------------------------------------------------------------------
    # Per-conversation notice flags (chat_history.json top level)
    # ------------------------------------------------------------------

    @staticmethod
    def conversation_flags_from(chat_data: Optional[Dict]) -> Dict[str, bool]:
        """Extract the notice flags from an already-parsed chat_history.json.

        Returns the ``CONVERSATION_NOTICE_FLAGS`` keys present at the top
        level, as booleans; ``{}`` for None or a non-object.
        """
        if not isinstance(chat_data, dict):
            return {}
        return {
            name: bool(chat_data[name])
            for name in CONVERSATION_NOTICE_FLAGS
            if name in chat_data
        }

    @staticmethod
    def get_conversation_flags(conversation_id: str) -> Dict[str, bool]:
        """Return the notice flags set on a conversation.

        Reads the top-level ``CONVERSATION_NOTICE_FLAGS`` keys of
        chat_history.json and returns those that are present, as booleans.
        A missing or unreadable chat_history.json yields ``{}``.

        These are NOT the user-chosen ``conversations.flags`` opt-in
        behaviors (chat/conversation_flags.py); they are server-set,
        persisted-once markers read by the system prompt builder. See the
        ``CONVERSATION_NOTICE_FLAGS`` comment for the legacy-conversation
        rule built on ``own_workspace``.
        """
        try:
            chat_data = ChatStorage.get_conversation(conversation_id)
        except Exception:
            return {}
        return ChatStorage.conversation_flags_from(chat_data)

    @staticmethod
    def set_conversation_flag(conversation_id: str, name: str, value: bool) -> None:
        """Set one notice flag; see ``set_conversation_flags``.

        Raises:
            ValueError: ``name`` is not one of ``CONVERSATION_NOTICE_FLAGS``.
        """
        ChatStorage.set_conversation_flags(conversation_id, {name: value})

    @staticmethod
    def set_conversation_flags(
        conversation_id: str,
        flags: Dict[str, bool],
        only_if_unset: Optional[str] = None,
    ) -> bool:
        """Set several notice flags at the top level of chat_history.json.

        ``only_if_unset`` makes it a compare-and-set: the file is re-read
        and nothing is written when that flag is already truthy there
        (e.g. legacy detection's ``own_workspace`` guard, which must lose to
        a concurrent from-conversation that set it after the turn-start
        read). Returns True iff the file was rewritten.

        One read-modify-write for all of ``flags``, rewriting the file the
        same way ``append_message`` does and leaving ``messages`` and every
        other key untouched. Skips the write when every stored value already
        matches. A missing chat_history.json is a logged no-op: the file is
        only ever created by the ``create_*`` methods, and a flag on a
        conversation without history has nothing to annotate. An unreadable
        or non-object chat_history.json is also a logged no-op (nothing is
        written), mirroring ``get_conversation_flags``.

        Concurrency note: the read-modify-write holds the conversation's
        file lock, the same lock a threaded message append holds, so the
        two can never interleave (see the module docstring).

        Raises:
            ValueError: a key is not one of ``CONVERSATION_NOTICE_FLAGS``
                (checked before anything is read or written).
        """
        for name in list(flags) + ([only_if_unset] if only_if_unset else []):
            if name not in CONVERSATION_NOTICE_FLAGS:
                raise ValueError(f"Unknown conversation flag: {name!r}")
        names = ", ".join(flags)
        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        with _transcript_file_lock(conversation_id):
            if not chat_file.exists():
                logger.warning(
                    "set_conversation_flags(%s, %s): no chat_history.json; skipped",
                    conversation_id, names,
                )
                return False
            try:
                with open(chat_file, "r") as f:
                    chat_data = json.load(f)
            except Exception:
                logger.warning(
                    "set_conversation_flags(%s, %s): unreadable chat_history.json; skipped",
                    conversation_id, names, exc_info=True,
                )
                return False
            if not isinstance(chat_data, dict):
                logger.warning(
                    "set_conversation_flags(%s, %s): chat_history.json is not an object; skipped",
                    conversation_id, names,
                )
                return False
            if only_if_unset and chat_data.get(only_if_unset):
                return False
            changed = False
            for name, value in flags.items():
                value = bool(value)
                if chat_data.get(name) is not value:
                    chat_data[name] = value
                    changed = True
            if not changed:
                return False
            write_json_atomic(chat_file, chat_data)
            return True

    @staticmethod
    async def set_conversation_flags_async(
        conversation_id: str,
        flags: Dict[str, bool],
        only_if_unset: Optional[str] = None,
    ) -> bool:
        """Async wrapper around :meth:`set_conversation_flags`.

        Runs the ``_transcript_file_lock`` acquisition and read-modify-write in
        a worker thread so it never stalls the asyncio event loop.
        """
        return await asyncio.to_thread(
            ChatStorage.set_conversation_flags,
            conversation_id,
            flags,
            only_if_unset=only_if_unset,
        )

    # ------------------------------------------------------------------
    # Loaded skills (per-conversation, manually loaded by user)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_loaded_skills_file(conversation_id: str) -> Path:
        """Return the path to loaded_skills.json for a conversation."""
        return ChatStorage._get_conversation_dir(conversation_id) / "loaded_skills.json"

    @staticmethod
    def get_loaded_skill_ids(conversation_id: str) -> list[str]:
        """Read the list of manually loaded skill IDs for a conversation.

        Returns an empty list if the file does not exist (no skills loaded yet).

        Args:
            conversation_id: Conversation UUID.

        Returns:
            List of skill ID strings.
        """
        skills_file = ChatStorage._get_loaded_skills_file(conversation_id)
        if not skills_file.exists():
            return []

        try:
            with open(skills_file, "r") as f:
                data = json.load(f)
            return data.get("skill_ids", [])
        except (json.JSONDecodeError, KeyError):
            return []

    @staticmethod
    def add_loaded_skill_ids(conversation_id: str, skill_ids: list[str]) -> None:
        """Append skill IDs to the loaded skills file, deduplicating.

        Creates the file if it does not exist. Existing IDs are preserved;
        new IDs are appended (order-preserving dedup).

        Args:
            conversation_id: Conversation UUID.
            skill_ids: List of skill ID strings to add.
        """
        if not skill_ids:
            return

        existing = ChatStorage.get_loaded_skill_ids(conversation_id)
        existing_set = set(existing)
        merged = existing + [sid for sid in skill_ids if sid not in existing_set]

        skills_file = ChatStorage._get_loaded_skills_file(conversation_id)
        with open(skills_file, "w") as f:
            json.dump({"skill_ids": merged}, f, indent=2)

    # ------------------------------------------------------------------
    # Skill reads (per-conversation skills whose full content the model
    # has seen; gates edit_skill content edits)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_skill_reads_file(conversation_id: str) -> Path:
        """Return the path to skill_reads.json for a conversation."""
        return ChatStorage._get_conversation_dir(conversation_id) / "skill_reads.json"

    @staticmethod
    def list_transcript_tool_calls(conversation_id: str) -> list[dict]:
        """Every tool call a conversation's transcript records, for the
        ``tool_calls`` ledger backfill (analytics/backfill.py).

        Reads chat_history.json once. One entry per top-level ``tool_use``
        message (``call_type = "top_level"``) and one per
        ``sub_agent_tool_use`` event persisted on an ``agent_task*``
        ``tool_result`` under ``sub_agent_tool_calls`` (``call_type =
        "sub_agent"``, with the agent name, the parent tool id and the
        level -- 2 when the event carries ``nested_parent_id``). Entries
        keep the provider-visible ``tool_name`` and ``tool_input`` so the
        caller can resolve the effective name; ``timestamp`` is the
        message's own (sub-agent events have none and take their parent
        result's), or None. A missing or unreadable file yields ``[]``.
        """
        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        try:
            with open(chat_file, "r") as f:
                chat_data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return []
        calls: list[dict] = []
        for msg in (chat_data.get("messages") if isinstance(chat_data, dict) else None) or []:
            if not isinstance(msg, dict):
                continue
            ts = msg.get("timestamp") if isinstance(msg.get("timestamp"), str) else None
            if msg.get("type") == "tool_use":
                name = msg.get("tool_name")
                if isinstance(name, str) and name:
                    calls.append({
                        "call_type": "top_level", "tool_name": name,
                        "tool_input": msg.get("tool_input"), "tool_id": msg.get("tool_id"),
                        "timestamp": ts, "agent_name": None, "sub_agent_level": None,
                        "parent_tool_id": None,
                    })
                continue
            if msg.get("type") != "tool_result":
                continue
            for event in msg.get("sub_agent_tool_calls") or []:
                if not isinstance(event, dict) or event.get("type") != "sub_agent_tool_use":
                    continue
                name = event.get("tool_name")
                if not isinstance(name, str) or not name:
                    continue
                calls.append({
                    "call_type": "sub_agent", "tool_name": name,
                    "tool_input": event.get("tool_input"), "tool_id": event.get("tool_id"),
                    "timestamp": ts, "agent_name": event.get("agent_name"),
                    "sub_agent_level": 2 if event.get("nested_parent_id") else 1,
                    "parent_tool_id": event.get("parent_tool_id"),
                })
        return calls

    @staticmethod
    def read_transcript_user_messages(conversation_id: str) -> Optional[dict]:
        """Read a conversation's transcript metadata and user-role message
        timestamps, for the ``user_messages`` ledger backfill and the
        no-analytics fallback.

        Reads chat_history.json once and returns::

            {
                "origin": Optional[str],
                "routine_id": Optional[str],
                "autoproject_id": Optional[str],
                "timestamps": list[Optional[str]],
            }

        ``timestamps`` preserves transcript order (so callers can drop the
        first user message of a routine conversation, which is always the
        canned routine prompt) and includes only plain user messages
        (``role == "user"`` and ``type`` absent or ``"text"``). Returns None
        when the file is missing, unreadable or not a JSON object.
        """
        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        try:
            with open(chat_file, "r") as f:
                chat_data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None
        if not isinstance(chat_data, dict):
            return None
        timestamps: list[Optional[str]] = []
        for msg in chat_data.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") != "user":
                continue
            if msg.get("type") not in (None, "text"):
                continue
            ts = msg.get("timestamp")
            timestamps.append(ts if isinstance(ts, str) else None)
        origin = chat_data.get("origin")
        routine_id = chat_data.get("routine_id")
        autoproject_id = chat_data.get("autoproject_id")
        return {
            "origin": origin if isinstance(origin, str) and origin else None,
            "routine_id": routine_id if isinstance(routine_id, str) and routine_id else None,
            "autoproject_id": (
                autoproject_id if isinstance(autoproject_id, str) and autoproject_id else None
            ),
            "timestamps": timestamps,
        }

    @staticmethod
    def filter_human_user_messages(
        transcript: Optional[dict],
        *,
        origin: Optional[str] = None,
        routine_id: Optional[str] = None,
        autoproject_id: Optional[str] = None,
    ) -> tuple[str, list[Optional[str]], Optional[str], Optional[str]]:
        """Extract the human-sent messages from :meth:`read_transcript_user_messages`.

        Returns ``(channel, timestamps, effective_routine_id,
        effective_autoproject_id)``:

        - Programmatic / model-driven origins (``inference_api``,
          ``user_subagent``) yield no human messages.
        - Routine conversations (``routine_id`` set on the DB row or in
          chat_history.json -- the JSON copy survives routine deletion) drop
          their first user message (always the scheduled or one-click routine
          prompt) and keep any subsequent human follow-up messages.
        - ``channel`` is ``"slack"``, ``"autoproject"`` or ``"web"``.
        """
        if not transcript or not transcript.get("timestamps"):
            return "web", [], None, None
        eff_origin = origin or transcript.get("origin")
        if eff_origin in ("inference_api", "user_subagent"):
            return "web", [], None, None
        eff_routine_id = routine_id or transcript.get("routine_id")
        eff_autoproject_id = autoproject_id or transcript.get("autoproject_id")
        if eff_origin == "slack":
            channel = "slack"
        elif eff_origin == "autoproject" or eff_autoproject_id:
            channel = "autoproject"
        else:
            channel = "web"
        timestamps = list(transcript["timestamps"])
        if eff_routine_id:
            timestamps = timestamps[1:]
        return channel, timestamps, eff_routine_id, eff_autoproject_id

    @staticmethod
    def count_transcript_user_messages(
        conversation_id: str,
        *,
        origin: Optional[str] = None,
        routine_id: Optional[str] = None,
        autoproject_id: Optional[str] = None,
        start_day: Optional[str] = None,
        end_day: Optional[str] = None,
    ) -> int:
        """Count human-sent messages in a conversation's transcript, optionally
        clipped to the inclusive ``[start_day, end_day]`` UTC ISO-date window.

        Used as the fallback when the DuckDB analytics store is not open.
        """
        transcript = ChatStorage.read_transcript_user_messages(conversation_id)
        _, timestamps, _, _ = ChatStorage.filter_human_user_messages(
            transcript, origin=origin, routine_id=routine_id, autoproject_id=autoproject_id,
        )
        if start_day is None and end_day is None:
            return len(timestamps)
        count = 0
        for ts in timestamps:
            if not isinstance(ts, str) or len(ts) < 10:
                continue
            day = ts[:10]
            if start_day is not None and day < start_day:
                continue
            if end_day is not None and day > end_day:
                continue
            count += 1
        return count

    @staticmethod
    def get_skill_read_ids(conversation_id: str) -> list[str]:
        """Read the list of skill IDs whose content the model has seen.

        Populated by every path that puts a skill's full body in front of
        the model: system-prompt auto-loads, composer-loaded skills, the
        load_skills / get_skill tools, and create_skill (the model
        authored the content). Returns an empty list if the file does not
        exist (nothing read yet).

        Args:
            conversation_id: Conversation UUID.

        Returns:
            List of skill ID strings.
        """
        reads_file = ChatStorage._get_skill_reads_file(conversation_id)
        if not reads_file.exists():
            return []

        try:
            with open(reads_file, "r") as f:
                data = json.load(f)
            return data.get("skill_ids", [])
        except (json.JSONDecodeError, KeyError):
            return []

    @staticmethod
    def add_skill_read_ids(conversation_id: str, skill_ids: list[str]) -> None:
        """Append skill IDs to the skill reads file, deduplicating.

        Creates the file if it does not exist. Existing IDs are preserved;
        new IDs are appended (order-preserving dedup). Skips the write
        entirely when every ID is already recorded (this runs on every
        system-prompt build).

        Concurrency note: same single-event-loop guarantee as
        ``add_workspace_read_paths`` below -- this method must stay fully
        synchronous.

        Args:
            conversation_id: Conversation UUID.
            skill_ids: List of skill ID strings to add.
        """
        if not skill_ids:
            return

        existing = ChatStorage.get_skill_read_ids(conversation_id)
        existing_set = set(existing)
        new_ids: list[str] = []
        for sid in skill_ids:
            if sid not in existing_set:
                existing_set.add(sid)
                new_ids.append(sid)
        if not new_ids:
            return

        reads_file = ChatStorage._get_skill_reads_file(conversation_id)
        with open(reads_file, "w") as f:
            json.dump({"skill_ids": existing + new_ids}, f, indent=2)

    # ------------------------------------------------------------------
    # Workspace reads (per-conversation files the model has read/written;
    # gates edit_workspace_file)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_workspace_reads_file(conversation_id: str) -> Path:
        """Return the path to workspace_reads.json for a conversation."""
        return ChatStorage._get_conversation_dir(conversation_id) / "workspace_reads.json"

    @staticmethod
    def get_workspace_read_paths(conversation_id: str) -> list[str]:
        """Read the list of workspace file paths the model has read or written.

        Paths are canonical workspace-relative strings. Returns an empty
        list if the file does not exist (nothing read yet).

        Args:
            conversation_id: Conversation UUID.

        Returns:
            List of workspace-relative path strings.
        """
        reads_file = ChatStorage._get_workspace_reads_file(conversation_id)
        if not reads_file.exists():
            return []

        try:
            with open(reads_file, "r") as f:
                data = json.load(f)
            return data.get("paths", [])
        except (json.JSONDecodeError, KeyError):
            return []

    @staticmethod
    def add_workspace_read_paths(conversation_id: str, paths: list[str]) -> None:
        """Append workspace-relative paths to the workspace reads file, deduplicating.

        Creates the file if it does not exist. Existing paths are preserved;
        new paths are appended (order-preserving dedup).

        Concurrency note: parallel sub-agents are asyncio coroutines on the
        single server event loop (no threads, no extra processes), so this
        synchronous read-modify-write cannot be interleaved by another tool
        call and needs no lock. That only holds while this method stays
        fully synchronous -- do NOT make it async or add awaits/thread
        offloads between the read and the write below.

        Args:
            conversation_id: Conversation UUID.
            paths: List of canonical workspace-relative path strings to add.
        """
        if not paths:
            return

        existing = ChatStorage.get_workspace_read_paths(conversation_id)
        existing_set = set(existing)
        merged = existing + [p for p in paths if p not in existing_set]

        reads_file = ChatStorage._get_workspace_reads_file(conversation_id)
        with open(reads_file, "w") as f:
            json.dump({"paths": merged}, f, indent=2)

    # ------------------------------------------------------------------
    # Doc reads (per-conversation Quest Docs whose body the model has
    # read or authored; gates edit_doc, tool and action request alike)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_doc_reads_file(conversation_id: str) -> Path:
        """Return the path to doc_reads.json for a conversation."""
        return ChatStorage._get_conversation_dir(conversation_id) / "doc_reads.json"

    @staticmethod
    def get_doc_read_ids(conversation_id: str) -> list[str]:
        """Read the list of doc IDs whose body the model has seen.

        Populated by ``read_doc`` and ``create_doc`` (the model authored the
        content); ``search_docs`` snippets do not count. Returns an empty
        list if the file does not exist (nothing read yet).

        Args:
            conversation_id: Conversation UUID.

        Returns:
            List of doc ID strings.
        """
        reads_file = ChatStorage._get_doc_reads_file(conversation_id)
        if not reads_file.exists():
            return []

        try:
            with open(reads_file, "r") as f:
                data = json.load(f)
            return data.get("doc_ids", [])
        except (json.JSONDecodeError, KeyError, AttributeError):
            return []

    @staticmethod
    def add_doc_read_ids(conversation_id: str, doc_ids: list[str]) -> None:
        """Append doc IDs to the doc reads file, deduplicating.

        Creates the file if it does not exist. Existing IDs are preserved;
        new IDs are appended (order-preserving dedup). Skips the write
        entirely when every ID is already recorded.

        Concurrency note: same single-event-loop guarantee as
        ``add_workspace_read_paths`` above -- this method must stay fully
        synchronous.

        Args:
            conversation_id: Conversation UUID.
            doc_ids: List of doc ID strings to add.
        """
        if not doc_ids:
            return

        existing = ChatStorage.get_doc_read_ids(conversation_id)
        existing_set = set(existing)
        new_ids: list[str] = []
        for did in doc_ids:
            if did not in existing_set:
                existing_set.add(did)
                new_ids.append(did)
        if not new_ids:
            return

        reads_file = ChatStorage._get_doc_reads_file(conversation_id)
        with open(reads_file, "w") as f:
            json.dump({"doc_ids": existing + new_ids}, f, indent=2)

    # ------------------------------------------------------------------
    # Doc notes seen (per conversation and doc, the instructions and
    # memories versions the model was last shown; gates notes delivery)
    # ------------------------------------------------------------------
    #
    # CHATS_DIR/<conversation_id>/doc_notes_seen.json:
    #     {"docs": {"<doc_id>": {"instructions": 3, "memories": 7}}}
    # Written on the event loop under the same single-event-loop guarantee
    # as doc_reads.json; deleted by ``clear_doc_notes_seen``.

    @staticmethod
    def _get_doc_notes_seen_file(conversation_id: str) -> Path:
        """Return the path to doc_notes_seen.json for a conversation."""
        return ChatStorage._get_conversation_dir(conversation_id) / "doc_notes_seen.json"

    @staticmethod
    def _load_doc_notes_seen(conversation_id: str) -> dict[str, tuple[int, int]]:
        """Read doc_notes_seen.json as ``{doc_id: (instructions, memories)}``.

        Never raises for what is on disk. A missing file or conversation
        directory, an unreadable file (any ``OSError``), bytes that are not
        UTF-8 JSON, or a top level that is not ``{"docs": {...}}`` all read
        as no record for any doc. A malformed entry (not an object, a field
        missing, a field that is not a non-negative ``int``, a ``bool``, an
        empty doc id) reads as no record for that doc only. Anything other
        than a missing file is logged at warning; the next
        ``record_doc_notes_seen`` that changes the record rewrites the file
        without the bad parts.

        Raises:
            InvalidStorageIdError: invalid conversation id.
        """
        seen_file = ChatStorage._get_doc_notes_seen_file(conversation_id)
        try:
            raw = seen_file.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError:
            logger.warning(
                "[storage] cannot read doc_notes_seen.json (conversation=%s); "
                "treating it as empty",
                conversation_id, exc_info=True,
            )
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            data = None
        docs = data.get("docs") if isinstance(data, dict) else None
        if not isinstance(docs, dict):
            logger.warning(
                "[storage] doc_notes_seen.json is not {\"docs\": {...}} "
                "(conversation=%s); treating it as empty",
                conversation_id,
            )
            return {}

        entries: dict[str, tuple[int, int]] = {}
        dropped = 0
        for doc_id, entry in docs.items():
            fields = (
                (entry.get("instructions"), entry.get("memories"))
                if isinstance(entry, dict) else (None, None)
            )
            if doc_id and all(
                isinstance(v, int) and not isinstance(v, bool) and v >= 0
                for v in fields
            ):
                entries[doc_id] = fields
            else:
                dropped += 1
        if dropped:
            logger.warning(
                "[storage] doc_notes_seen.json: ignoring %d malformed "
                "entries (conversation=%s)",
                dropped, conversation_id,
            )
        return entries

    @staticmethod
    def get_doc_notes_seen(conversation_id: str, doc_id: str) -> "NotesSeen | None":
        """Return the doc notes versions this conversation was last shown.

        Args:
            conversation_id: Conversation UUID.
            doc_id: Doc UUID.

        Returns:
            ``NotesSeen(instructions, memories)`` for the doc, or ``None``
            when the conversation has no valid record for it (never shown,
            the file missing or unreadable, or the entry malformed).

        Raises:
            InvalidStorageIdError: invalid conversation id.
        """
        from chat.docs.notes import NotesSeen

        entry = ChatStorage._load_doc_notes_seen(conversation_id).get(doc_id)
        if entry is None:
            return None
        return NotesSeen(instructions=entry[0], memories=entry[1])

    @staticmethod
    def record_doc_notes_seen(
        conversation_id: str,
        doc_id: str,
        instructions_version: int,
        memories_version: int,
    ) -> None:
        """Record that this conversation was shown a doc's notes at these versions.

        The stored entry becomes the per-field maximum of the existing valid
        entry (if any) and the new versions, so the record never moves
        backwards. Versions only grow, and every recorded value was really
        delivered into this conversation's model context (the file is
        wiped whenever that context is rebuilt), so the maximum is still a
        version the model has seen. A plain overwrite would let two
        interleaved deliveries of the same doc (parallel tool calls awaiting
        DB reads in between) move the record backwards and cost an extra
        delivery or refusal. Recording ``(0, 0)`` marks a doc this
        conversation created: no notes can predate the conversation that
        made the doc.

        Malformed entries and a corrupt file are dropped: the write keeps
        the valid entries plus this one. Skips the write entirely when the
        stored entry would not change. A failed write (any ``OSError``,
        including a missing conversation directory, which is never created
        here) is logged and swallowed. The record then stays as it was, so
        the doc's notes are delivered again (and a refused write is refused
        again) until a write lands: one extra delivery or refusal for a
        passing failure, the fail-closed direction for a lasting one.

        Concurrency note: same single-event-loop guarantee as
        ``add_workspace_read_paths`` -- this method must stay fully
        synchronous.

        Args:
            conversation_id: Conversation UUID.
            doc_id: Doc UUID (non-empty string).
            instructions_version: The doc's instructions version that was
                shown (non-negative int).
            memories_version: The doc's memories version that was shown
                (non-negative int).

        Raises:
            ValueError: ``doc_id`` is not a non-empty string, or a version
                is not a non-negative ``int`` (``bool`` refused).
            InvalidStorageIdError: invalid conversation id.
        """
        if not isinstance(doc_id, str) or not doc_id:
            raise ValueError(f"doc_id must be a non-empty string, got {doc_id!r}")
        for name, value in (
            ("instructions_version", instructions_version),
            ("memories_version", memories_version),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative int, got {value!r}")

        seen_file = ChatStorage._get_doc_notes_seen_file(conversation_id)
        entries = ChatStorage._load_doc_notes_seen(conversation_id)
        old = entries.get(doc_id)
        new = (instructions_version, memories_version)
        if old is not None:
            new = (max(old[0], new[0]), max(old[1], new[1]))
            if new == old:
                return
        entries[doc_id] = new

        payload = {
            "docs": {
                did: {"instructions": instructions, "memories": memories}
                for did, (instructions, memories) in entries.items()
            }
        }
        try:
            write_json_atomic(seen_file, payload)
        except OSError:
            logger.warning(
                "[storage] failed to write doc_notes_seen.json "
                "(conversation=%s, doc=%s); the doc's notes may be delivered "
                "or refused once more",
                conversation_id, doc_id, exc_info=True,
            )

    @staticmethod
    def clear_doc_notes_seen(conversation_id: str) -> bool:
        """Delete this conversation's doc notes seen record.

        Called whenever the model-facing history is rebuilt from less than
        the full sdk_history.json: ``compact_conversation()``
        (chat/compaction.py), just before the compacted history is
        written, since its summary may drop a delivered notes block; and
        ``get_or_create_chat()`` (chat/gemini_api/session.py) whenever it
        creates a session with no history (a cross-provider switch with no
        compatible disk copy, also after a restart, or a failed
        ``save_history`` with none). A thinking-effort or same-provider
        rebuild, and a session seeded from compatible disk history, carry
        the history over and keep the record. Touches no other file
        (doc_reads.json survives both).

        A missing file is a no-op. A record that survives would vouch for
        blocks the model no longer has and let writes skip the notes, so
        when the delete fails (``OSError``) the file is emptied in place
        instead (``{"docs": {}}``, which needs no directory write); when
        that fails too, the error is logged and swallowed.

        Args:
            conversation_id: Conversation UUID.

        Returns:
            True when a record was removed (deleted or emptied), False when
            there was none or it could not be removed.

        Raises:
            InvalidStorageIdError: invalid conversation id.
        """
        seen_file = ChatStorage._get_doc_notes_seen_file(conversation_id)
        try:
            seen_file.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            logger.warning(
                "[storage] failed to delete doc_notes_seen.json (conversation=%s); "
                "emptying it in place",
                conversation_id, exc_info=True,
            )
        try:
            with open(seen_file, "w") as f:
                json.dump({"docs": {}}, f)
            return True
        except OSError:
            logger.error(
                "[storage] failed to empty doc_notes_seen.json (conversation=%s); "
                "a stale doc notes record may let writes skip the notes",
                conversation_id, exc_info=True,
            )
            return False

    # ------------------------------------------------------------------
    # System prompt (persisted per-conversation)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_system_prompt_file(conversation_id: str) -> Path:
        """Return the path to system_prompt.txt for a conversation."""
        return ChatStorage._get_conversation_dir(conversation_id) / "system_prompt.txt"

    @staticmethod
    def set_system_prompt(conversation_id: str, system_prompt: str) -> None:
        """Write the system prompt text to disk.

        Overwrites any existing file so the saved copy always reflects
        the latest prompt that would be used for a new session.

        Args:
            conversation_id: Conversation UUID.
            system_prompt: Full system prompt text.
        """
        prompt_file = ChatStorage._get_system_prompt_file(conversation_id)
        with open(prompt_file, "w") as f:
            f.write(system_prompt)

    @staticmethod
    def get_system_prompt_text(conversation_id: str) -> str | None:
        """Read and return the saved system prompt text.

        Returns None if the file does not exist (no messages sent yet).

        Args:
            conversation_id: Conversation UUID.

        Returns:
            The system prompt text, or None.
        """
        prompt_file = ChatStorage._get_system_prompt_file(conversation_id)
        if not prompt_file.exists():
            return None
        with open(prompt_file, "r") as f:
            return f.read()

    # ------------------------------------------------------------------
    # Project support
    # ------------------------------------------------------------------

    @staticmethod
    def _scan_conversations_for_query(
        meta_rows: List[Dict],
        query: str,
        max_results: int,
        max_per_conversation: int,
    ) -> Dict:
        """Synchronous transcript scan backing :meth:`search_conversations`.

        Runs in a worker thread via ``asyncio.to_thread`` so scanning a user's
        full ``chat_history.json`` corpus never blocks the asyncio event loop.
        """
        import html as html_module

        query_lower = query.lower()
        all_results = []
        total_matches = 0

        # Roles whose content is searchable plain text
        searchable_roles = {"user", "assistant"}
        # Message types to exclude (structured data, not user-facing text)
        excluded_types = {
            "tool_use", "tool_result",
            "action_request", "stats", "error", "interrupted",
        }

        for meta in meta_rows:
            conv_id = meta["id"]
            chat_file = ChatStorage._get_chat_history_file(conv_id)

            try:
                with open(chat_file, "r") as f:
                    chat_data = json.load(f)
            except (FileNotFoundError, json.JSONDecodeError, KeyError):
                continue

            messages = chat_data.get("messages", [])

            # Derive conversation title: custom_name or first user message
            title = meta.get("custom_name") or "New Chat"
            if meta.get("custom_name") is None:
                for msg in messages:
                    if msg.get("role") == "user":
                        content = msg.get("content", "")
                        title = content[:50]
                        if len(content) > 50:
                            title += "..."
                        break

            conv_matches = 0
            for msg_index, msg in enumerate(messages):
                msg_type = msg.get("type")
                msg_role = msg.get("role", "")

                # Skip non-searchable message types
                if msg_type in excluded_types:
                    continue
                if msg_role not in searchable_roles:
                    continue

                content = msg.get("content", "")
                if not isinstance(content, str) or not content:
                    continue

                content_lower = content.lower()
                match_pos = content_lower.find(query_lower)
                if match_pos == -1:
                    continue

                total_matches += 1
                conv_matches += 1

                if conv_matches <= max_per_conversation and len(all_results) < max_results:
                    # Build snippet: ~200 chars centered around match
                    snippet_half = 100
                    start = max(0, match_pos - snippet_half)
                    end = min(len(content), match_pos + len(query) + snippet_half)
                    raw_snippet = content[start:end]

                    # Add ellipsis if truncated
                    if start > 0:
                        raw_snippet = "..." + raw_snippet
                    if end < len(content):
                        raw_snippet = raw_snippet + "..."

                    # HTML-escape the snippet, then wrap matches in <mark>
                    escaped = html_module.escape(raw_snippet)
                    query_escaped = html_module.escape(query)
                    # Case-insensitive replacement for highlighting
                    highlighted = escaped
                    idx = highlighted.lower().find(query_escaped.lower())
                    if idx != -1:
                        original_match = highlighted[idx:idx + len(query_escaped)]
                        highlighted = (
                            highlighted[:idx]
                            + "<mark>" + original_match + "</mark>"
                            + highlighted[idx + len(query_escaped):]
                        )

                    all_results.append({
                        "conversation_id": conv_id,
                        "conversation_title": title,
                        "project_id": meta.get("project_id"),
                        "message_index": msg_index,
                        "message_role": msg_role,
                        "snippet": highlighted,
                        "timestamp": msg.get("timestamp", meta.get("last_message_at", "")),
                        "archived": meta.get("archived", False),
                        "routine_id": meta.get("routine_id"),
                    })

            # Early exit if we have enough results
            if len(all_results) >= max_results:
                break

        return {
            "results": all_results,
            "total_matches": total_matches,
            "query": query,
        }

    @staticmethod
    async def search_conversations(
        user_id: int,
        query: str,
        max_results: int = 50,
        max_per_conversation: int = 3,
        include_routines: bool = False,
    ) -> Dict:
        """Search across all conversations for a user by substring match.

        Scans chat_history.json files for messages containing the query
        (case-insensitive) in a worker thread. Returns matching snippets with
        metadata.

        Args:
            user_id: User's integer ID.
            query: Search query string (minimum 2 characters).
            max_results: Maximum total results to return.
            max_per_conversation: Maximum matches per conversation.
            include_routines: Whether to scan conversations a routine
                created (``routine_id`` set). Off by default so a routine
                that runs daily does not fill the results with
                near-identical hits. AutoProject run conversations are
                never scanned (``list_conversations_meta`` default): a run
                is read on its AutoProject's page.

        Returns:
            Dict with 'results', 'total_matches', and 'query' keys.
        """
        from db.conversation_store import list_conversations_meta

        meta_rows = await list_conversations_meta(
            user_id, include_archived=True, include_routines=include_routines,
        )
        return await asyncio.to_thread(
            ChatStorage._scan_conversations_for_query,
            meta_rows,
            query,
            max_results,
            max_per_conversation,
        )

    @staticmethod
    async def create_project_conversation(
        user_id: int,
        project_id: str,
        routine_id: Optional[str] = None,
        model: Optional[str] = None,
    ) -> tuple[str, str]:
        """Create a new conversation within a project.

        Creates the conversation directory, its (empty) conversation
        workspace and chat_history.json, and inserts a row into the
        conversations table linked to the project.

        Args:
            user_id: User's integer ID.
            project_id: Project UUID string.
            routine_id: Optional routine UUID that created this conversation.
            model: Optional LLM model ID to set on the conversation.

        Returns:
            ``(conversation_id, created_at_iso)``.
        """
        from db.conversation_store import create_conversation as db_create_conversation

        conversation_id = str(uuid.uuid4())
        conversation_dir = ChatStorage._get_conversation_dir(conversation_id)
        conversation_dir.mkdir(parents=True, exist_ok=True)
        # The conversation workspace exists from the start. Its presence is
        # NOT the post-cutover marker (opening any conversation mkdirs it);
        # the explicit ``own_workspace`` flag below is -- see
        # CONVERSATION_NOTICE_FLAGS.
        ChatStorage.get_conversation_workspace_root(conversation_id).mkdir(exist_ok=True)

        created_at_str = utc_timestamp()

        chat_data = {
            "id": conversation_id,
            "user_id": user_id,
            "project_id": project_id,
            "routine_id": routine_id,
            "created_at": created_at_str,
            "own_workspace": True,
            "messages": []
        }

        chat_file = ChatStorage._get_chat_history_file(conversation_id)
        write_json_atomic(chat_file, chat_data)

        # Routine runs are named after their routine (the prompt is the same
        # for every run, and the sidebar groups them under the routine
        # anyway), so the model is not asked to set a conversation name on
        # routine runs -- see ``is_routine`` in get_system_prompt().
        custom_name: Optional[str] = None
        if routine_id:
            from db.routine_store import get_routine
            routine = await get_routine(user_id, routine_id)
            if routine and routine.get("name"):
                custom_name = routine["name"]

        created_at_dt = _parse_datetime(created_at_str)
        await db_create_conversation(
            user_id, conversation_id, created_at_dt,
            project_id=project_id, routine_id=routine_id, model=model,
            custom_name=custom_name,
        )

        return conversation_id, created_at_str

    @staticmethod
    def create_project_workspace(project_id: str) -> Path:
        """Create the project workspace root (and its parents) for a project.

        Args:
            project_id: Project UUID.

        Returns:
            The project workspace root, data/projects/{project_id}/workspace/workspace/
            (``get_project_workspace_root``).
        """
        root = ChatStorage.get_project_workspace_root(project_id)
        root.mkdir(parents=True, exist_ok=True)
        return root

    @staticmethod
    async def copy_workspace_files(src_root: Path, dst_root: Path) -> None:
        """Copy the contents of one workspace root into another.

        Both arguments are browsable roots as returned by
        ``get_conversation_workspace_root`` / ``get_project_workspace_root``;
        nothing is appended to them. ``dst_root`` is created if missing and
        existing entries there are merged into (``dirs_exist_ok``). A missing
        ``src_root`` is a no-op.

        Skipped entries:

        * the hidden ``.responses/`` dir at the source root: it holds
          authed_get/authed_post response bodies tied to the source
          conversation's tool calls, which the destination can't interpret;
        * symlinks at any depth: they are banned from workspaces (see
          chat/workspace_symlinks.py) and copytree would otherwise
          dereference them and copy their host target;
        * special files (FIFOs, sockets, devices) at any depth: copying a
          writer-less FIFO would block forever.

        Args:
            src_root: Workspace root to copy from.
            dst_root: Workspace root to copy into.
        """
        import asyncio
        import shutil

        if not src_root.is_dir():
            return

        def _ignore(dir_path, names):
            ignored = set()
            for name in names:
                entry = Path(dir_path) / name
                if entry.is_symlink():
                    ignored.add(name)
                elif not (entry.is_dir() or entry.is_file()):
                    ignored.add(name)
            if Path(dir_path) == src_root:
                ignored.update({".responses"} & set(names))
            return ignored

        # Off-thread: workspaces can hold hundreds of MB of files.
        await asyncio.to_thread(
            shutil.copytree, src_root, dst_root, ignore=_ignore, dirs_exist_ok=True
        )

    @staticmethod
    def delete_project_workspace(project_id: str) -> None:
        """Delete the workspace directory for a project.

        Args:
            project_id: Project UUID.
        """
        import shutil
        project_dir = ChatStorage.get_project_dir(project_id)
        if project_dir.exists():
            shutil.rmtree(project_dir)

    @staticmethod
    async def delete_project_workspace_async(project_id: str) -> None:
        """Async wrapper around :meth:`delete_project_workspace`.

        Runs recursive ``shutil.rmtree`` in a worker thread so deleting a large
        project workspace never stalls the asyncio event loop.
        """
        await asyncio.to_thread(ChatStorage.delete_project_workspace, project_id)

    @staticmethod
    def delete_project_workspaces(project_ids: List[str]) -> None:
        """Delete the workspace directories for multiple projects."""
        for project_id in project_ids:
            ChatStorage.delete_project_workspace(project_id)

    @staticmethod
    async def delete_project_workspaces_async(project_ids: List[str]) -> None:
        """Delete multiple project workspace directories in a worker thread."""
        if not project_ids:
            return
        await asyncio.to_thread(ChatStorage.delete_project_workspaces, project_ids)

    @staticmethod
    def delete_conversation_dirs(conversation_ids: List[str]) -> None:
        """Delete the on-disk chat directories for multiple conversations."""
        import shutil
        for conversation_id in conversation_ids:
            conv_dir = ChatStorage.get_conversation_dir(conversation_id)
            if conv_dir.exists():
                shutil.rmtree(conv_dir)

    @staticmethod
    async def delete_conversation_dirs_async(conversation_ids: List[str]) -> None:
        """Delete multiple conversation directories in a worker thread."""
        if not conversation_ids:
            return
        await asyncio.to_thread(ChatStorage.delete_conversation_dirs, conversation_ids)

    @staticmethod
    async def list_project_conversations(project_id: str, include_archived: bool = False) -> List[Dict]:
        """List all conversations for a project, ordered by most recently active.

        Queries the conversations table for the list and sort order, then
        reads each chat_history.json to extract the conversation title.

        Args:
            project_id: Project UUID string.
            include_archived: If True, include archived conversations in results.

        Returns:
            List of conversation metadata dicts, most recent first.
        """
        from db.conversation_store import list_project_conversations_meta

        meta_rows = await list_project_conversations_meta(project_id, include_archived=include_archived)

        conversations = []
        for meta in meta_rows:
            conv_id = meta["id"]
            title = ChatStorage._resolve_list_title(conv_id, meta)

            conversations.append({
                "id": conv_id,
                "title": title,
                "created_at": meta["created_at"],
                "last_message_at": meta["last_message_at"],
                "project_id": meta.get("project_id"),
                "routine_id": meta.get("routine_id"),
                "model": meta.get("model"),
                "archived": meta.get("archived", False),
                "custom_name": meta.get("custom_name"),
                "origin": meta.get("origin"),
                "unread_seq": meta.get("unread_seq") or 0,
                "read_seq": meta.get("read_seq") or 0,
            })

        return conversations


async def read_conversation_with_retry(conversation_id: str) -> Optional[dict]:
    """Read and parse a conversation's chat_history.json in a worker thread.

    A failed threaded read (e.g. a parse error from catching a concurrent
    writer mid-write) is retried once synchronously on the event loop; a
    genuinely unreadable file raises from there. None when the
    conversation has no transcript.
    """
    try:
        return await asyncio.to_thread(ChatStorage.get_conversation, conversation_id)
    except Exception:
        logger.debug(
            "Threaded chat_history.json read failed for %s; retrying on the loop",
            conversation_id, exc_info=True,
        )
        return ChatStorage.get_conversation(conversation_id)
