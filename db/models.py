"""SQLAlchemy ORM models for user data."""

import uuid
from datetime import datetime, timezone
from enum import StrEnum
from typing import Optional

import sqlalchemy as sa
from sqlalchemy import String, Text, DateTime, JSON
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    column_property,
    mapped_column,
    validates,
)

from config.encryption import hash_api_key
from config.password_hashing import password_fingerprint
from db.encrypted_types import EncryptedJSON, EncryptedText


class ApiCallType(StrEnum):
    """Discriminator for the type of Gemini API call."""
    TOP_LEVEL = "top_level"
    SUB_AGENT = "sub_agent"


class ActionRequestType(StrEnum):
    """Known CORE action request types.

    This enum is deliberately NOT the full universe of valid request types:
    the ``action_requests.request_type`` column is a plain string, and
    plugin-registered types (``<plugin id>_``-prefixed strings admitted via
    chat.action_request_types.registry / chat.llm.tool_schemas.
    register_action_request_type) are equally valid at runtime -- e.g. the
    grandfathered ``send_twitter_dm`` (Twitter/X),
    ``send_slack_message`` / ``send_slack_dm`` (Slack), and
    ``send_telegram_message`` (Telegram) names.
    Keep core types here; never validate a
    request type against this enum alone -- the handler registry is the
    source of truth.
    """
    CREATE_CALENDAR_INVITE = "create_calendar_invite"
    EDIT_CALENDAR_EVENT = "edit_calendar_event"
    RESPOND_TO_CALENDAR_EVENT = "respond_to_calendar_event"
    DELETE_CALENDAR_EVENT = "delete_calendar_event"
    CREATE_MEMORY = "create_memory"
    ARCHIVE_MEMORY = "archive_memory"
    UPLOAD_TO_DRIVE = "upload_to_drive"
    CREATE_DRIVE_FOLDER = "create_drive_folder"
    UPDATE_DRIVE_SHARING = "update_drive_sharing"
    COPY_DRIVE_FILE = "copy_drive_file"
    ORGANIZE_DRIVE_FILES = "organize_drive_files"
    COMMENT_ON_DRIVE_FILE = "comment_on_drive_file"
    CREATE_SKILL = "create_skill"
    EDIT_SKILL = "edit_skill"
    CREATE_ROUTINE = "create_routine"
    EDIT_ROUTINE = "edit_routine"
    EDIT_GOOGLE_SPREADSHEET = "edit_google_spreadsheet"
    APPEND_GOOGLE_SPREADSHEET_ROWS = "append_google_spreadsheet_rows"
    CREATE_GOOGLE_SPREADSHEET = "create_google_spreadsheet"
    MANAGE_GOOGLE_SPREADSHEET_TABS = "manage_google_spreadsheet_tabs"
    EDIT_GOOGLE_SPREADSHEET_STRUCTURE = "edit_google_spreadsheet_structure"
    RESET_GCP_INSTANCE = "reset_gcp_instance"
    RUN_USER_SUBAGENT = "run_user_subagent"
    SUBAGENT_RETURN = "subagent_return"
    WRITE_DOC = "write_doc"
    CREATE_TABLE = "create_table"
    CHANGE_TABLE_SCHEMA = "change_table_schema"
    WRITE_TABLE_ROWS = "write_table_rows"
    FORWARD_GMAIL_MESSAGE = "forward_gmail_message"
    SEND_GMAIL_MESSAGE = "send_gmail_message"
    RENAME_AUTOPROJECT = "rename_autoproject"


class ActionRequestStatus(StrEnum):
    """Status of an action request."""
    OPEN = "open"
    # Revise (deny + feedback) -- and the legacy bare deny -- resume the
    # model right away with the verdict.
    DENIED = "denied"
    EXECUTED = "executed"
    # Stop: the user halted the conversation loop instead of deciding. The
    # request is discarded, the dangling create_action_request tool_use
    # stays open, and it is closed with a ``stopped`` verdict only when the
    # user's next message arrives (see chat/action_request_routes.py).
    STOPPED = "stopped"


class ToolWaitHandleKind(StrEnum):
    """Discriminator values for tool_wait_handles.kind."""
    # Slack threaded-reply suspends; payload carries (channel, thread_ts,
    # posted_text, posted_ts), response carries {"user_reply": "..."}
    # filled in by the Socket Mode handler when the user replies.
    SLACK_REPLY = "slack_reply"
    # Action-request approve/revise/stop suspends; payload carries
    # (request_id, request_type, params); response carries
    # {"verdict": "executed"|"denied"|"stopped", "request_id", "result": {...}}.
    # correlation_kind / correlation_id are populated at create time
    # (request_id is known up front).
    ACTION_REQUEST = "action_request"
    # Inline "Connect <service>" card opened by the request_service_connection
    # tool (chat/connect_requests.py); payload carries (service, label, kind,
    # reason), response carries {"status": "connected"|"declined", ...}
    # written by the connect-request resolve endpoint.
    SERVICE_CONNECTION = "service_connection"
    # Cross-user subagent run: created on the caller's side when an approved
    # run_user_subagent action request launches a subagent conversation in the
    # target user's account. The caller's model blocks on it via
    # wait_for_handles; it resolves when the target user approves or denies
    # the subagent's return call. payload carries (run_id,
    # subagent_conversation_id, target_user_email); response carries
    # {"status": "returned"|"denied"|"failed", "response", "files": [...]}.
    USER_SUBAGENT = "user_subagent"
    # Question a run of an AutoProject asks the user on the AutoProject page
    # (ask_autoproject_question, chat/autoprojects/questions.py); payload
    # carries (question, options), response carries {"answer": "..."} written
    # by chat/autoprojects/service.py answer_question. correlation_kind
    # "autoproject_run" / correlation_id = the run id are populated at create
    # time. No expiry.
    AUTOPROJECT_QUESTION = "autoproject_question"


class ToolWaitHandleStatus(StrEnum):
    """Lifecycle status of a tool wait handle."""
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    # Action-request Stop: the row is terminal (the composer unlocks, the
    # Requests inbox no longer lists it) but the resume machinery treats
    # it as "wait for the user's next message" rather than a wake-up.
    STOPPED = "stopped"


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    # Primary key: auto-incrementing integer
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    # Email address (unique, indexed for fast lookup)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)

    # Profile
    name: Mapped[str] = mapped_column(String(255), default="")

    # Google account subject identifier (the OAuth `sub` claim; the v2
    # userinfo endpoint's `id` field). Captured at login and used by
    # integrations that need a stable Google identity for user
    # resolution. NULL until the user's next Google login.
    google_sub: Mapped[Optional[str]] = mapped_column(
        String(64), unique=True, index=True, nullable=True, default=None
    )

    # API key for Bearer token auth. Encrypted at rest (it is injected in
    # plaintext as QUEST_API_KEY into sandbox containers, so it cannot be
    # hash-only); lookups go through ``api_key_hash``. The unique index
    # predates encryption -- random-nonce ciphertexts are unique anyway.
    api_key: Mapped[str] = mapped_column(
        EncryptedText("users.api_key", length=64), unique=True, index=True
    )

    # SHA-256 hex digest of api_key -- the lookup key for Bearer auth
    # (config.encryption.hash_api_key). Maintained by the validator below
    # whenever api_key is set. Nullable only for the migration window.
    api_key_hash: Mapped[Optional[str]] = mapped_column(
        String(64), unique=True, index=True, nullable=True
    )

    @validates("api_key")
    def _sync_api_key_hash(self, _key: str, value: Optional[str]) -> Optional[str]:
        self.api_key_hash = hash_api_key(value) if value else None
        return value

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )

    # User settings (JSON blob of per-user preferences, e.g. {"theme": "..."})
    settings: Mapped[Optional[dict]] = mapped_column(JSON, default=dict)

    # Google OAuth (login) - JSON blob, encrypted at rest
    google_oauth: Mapped[Optional[dict]] = mapped_column(
        EncryptedJSON("users.google_oauth"), nullable=True
    )

    # Google Services OAuth (Gmail, Calendar, etc.) - JSON blob, encrypted at rest
    google_services_oauth: Mapped[Optional[dict]] = mapped_column(
        EncryptedJSON("users.google_services_oauth"), nullable=True
    )

    # Slack OAuth moved to a user_service_credentials row (service="slack",
    # oauth_blob) when Slack became the in-tree plugin -- see migration
    # f3a9c5d81b42. The Telegram Telethon session followed the same path
    # (service="telegram", oauth_blob {"session": ...}) -- migration
    # d7a1f3c9e2b4.

    # Airtable Personal Access Token, encrypted at rest
    airtable_token: Mapped[Optional[str]] = mapped_column(
        EncryptedText("users.airtable_token", length=255), nullable=True
    )

    # Ramp OAuth 2.0 - JSON blob (access_token, refresh_token, expires_at,
    # etc.), encrypted at rest
    ramp_oauth: Mapped[Optional[dict]] = mapped_column(
        EncryptedJSON("users.ramp_oauth"), nullable=True
    )

    # Email/password sign-in (login_method "password"): scrypt hash string
    # from config/password_hashing.py. NULL for accounts that never set a
    # password (Google sign-in, dev logins, pending invites). Kept when the
    # deployment switches to Google sign-in -- password logins are refused
    # by the login_method check, not by clearing hashes.
    password_hash: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, default=None
    )

    # Session generation. Every session cookie carries the value it was
    # issued under and stops verifying once this moves on, so bumping it
    # (sign-out, password change; bump_session_epoch() in db/user_store.py)
    # ends every session of the account server-side.
    session_epoch: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )

    def to_dict(self) -> dict:
        """Convert to dictionary matching the current user dict format.

        This ensures backward compatibility with all code that currently
        receives user dicts from load_users()/get_user_by_*().
        """
        d = {
            "id": self.id,
            "email": self.email,
            "name": self.name or "",
            "api_key": self.api_key,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "settings": self.settings or {},
            "session_epoch": self.session_epoch or 0,
        }
        if self.google_sub is not None:
            d["google_sub"] = self.google_sub
        if self.google_oauth is not None:
            d["google_oauth"] = self.google_oauth
        if self.google_services_oauth is not None:
            d["google_services_oauth"] = self.google_services_oauth
        if self.airtable_token is not None:
            d["airtable_token"] = self.airtable_token
        if self.ramp_oauth is not None:
            d["ramp_oauth"] = self.ramp_oauth
        if self.password_hash is not None:
            # Only the fingerprint rides on the user dict (session-cookie
            # binding); the hash itself never leaves db/password_store.py.
            d["password_fp"] = password_fingerprint(self.password_hash)
        return d


class UserServiceCredential(Base):
    """A per-user credential for a plugin-contributed service.

    Core integrations store per-user credentials in dedicated ``users``
    columns (``ramp_oauth``, ``airtable_token``, ...); plugins cannot
    add columns, so their per-user connections live here -- one row per
    (user, service). ``secret`` holds an API key (the ``api_key``
    connection kind); ``oauth_blob`` holds token JSON for the ``oauth``
    kind (e.g. the GitHub plugin's access token). Both are encrypted at
    rest (db/encrypted_types.py), like the per-user credential columns.

    A (user, service) may hold several rows -- one per connection, told
    apart by ``account`` (stored lower-cased, unique per (user, service);
    legacy single-connection rows carry ``''``). Exactly one row per
    (user, service) is the default (``is_default``), guarded by a partial
    unique index and maintained by db/user_service_credential_store.py.
    """

    __tablename__ = "user_service_credentials"
    __table_args__ = (
        sa.Index("ix_user_service_credentials_user_id", "user_id"),
        sa.Index(
            "ix_user_service_credentials_user_service_account",
            "user_id", "service", "account", unique=True,
        ),
        sa.Index(
            "ix_user_service_credentials_user_service_default",
            "user_id", "service", unique=True,
            sqlite_where=sa.text("is_default"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    # The owning user (FK to users.id with CASCADE)
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # The service key -- a plugin id (e.g. "acme_tracker")
    service: Mapped[str] = mapped_column(String(64), nullable=False)

    # API key / token for the "api_key" connection kind, encrypted at rest
    secret: Mapped[Optional[str]] = mapped_column(
        EncryptedText("user_service_credentials.secret"), nullable=True
    )

    # OAuth token JSON for the "oauth" connection kind, encrypted at rest.
    # Opaque ciphertext in SQL: lookups into the blob (e.g. the Slack
    # user_id reverse lookup) must decrypt in Python, not json_extract.
    oauth_blob: Mapped[Optional[dict]] = mapped_column(
        EncryptedJSON("user_service_credentials.oauth_blob"), nullable=True
    )

    # The connection's account address or user-chosen name, stored
    # lower-cased; '' on legacy rows of single-connection services.
    account: Mapped[str] = mapped_column(
        String(320), nullable=False, default="", server_default=""
    )

    # Optional user-written description (context for the model, <= 200 chars)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Default-connection marker: exactly one row per (user, service)
    is_default: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=True, server_default="1"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "service": self.service,
            "account": self.account or "",
            "description": self.description,
            "is_default": bool(self.is_default),
            "secret": self.secret,
            "oauth_blob": self.oauth_blob,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class InferenceApiKey(Base):
    """A named bearer token for the one-shot Inference API endpoint.

    Users mint these in Settings > Inference API. The raw token is shown
    exactly once at creation and only its SHA-256 hex digest is stored;
    ``token_hint`` (the last few characters) lets the UI identify a key
    without revealing it. POST /api/inference authenticates callers by
    hashing the presented bearer token and looking it up here.
    """

    __tablename__ = "inference_api_keys"
    __table_args__ = (
        sa.Index("ix_inference_api_keys_user_id", "user_id"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # User-chosen display name (e.g. "dashboard-service").
    name: Mapped[str] = mapped_column(String(100), nullable=False)

    # SHA-256 hex digest of the raw token. The raw token is never stored.
    token_hash: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False
    )

    # Last few characters of the raw token, for display ("...abcd").
    token_hint: Mapped[str] = mapped_column(String(12), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )

    last_used_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class PasswordToken(Base):
    """A one-time link for setting a password (invite, sign-up or reset).

    Keyed by email rather than user id: invites and self-service sign-ups
    are issued before the account exists, and the account is created when
    the link is used. Only the SHA-256 of the raw token is stored; the raw
    token travels in the link's URL fragment.
    """

    __tablename__ = "password_tokens"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    # Lowercased email the link sets the password for.
    email: Mapped[str] = mapped_column(String(255), index=True, nullable=False)

    # SHA-256 hex digest of the raw token.
    token_hash: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False
    )

    # "invite" (admin-issued, also used for resets an admin hands out) or
    # "reset" (self-service email link, incl. first-time sign-up).
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class Memory(Base):
    """A user-saved memory: a markdown text blob (up to 4KB).

    Memories are immutable -- to edit, delete and re-create.
    Full-text search is provided via an FTS5 virtual table kept
    in sync by database triggers (see the Alembic migration).
    """

    __tablename__ = "memories"
    __table_args__ = (
        sa.Index("ix_memories_user_id_archived", "user_id", "archived"),
    )

    # Primary key: UUID string (matches conversation ID pattern in chat/storage.py)
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # Owner (integer FK to users.id)
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )

    # Memory content (markdown text, max 4KB enforced at application layer)
    content: Mapped[str] = mapped_column(Text, nullable=False)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )
    # Soft-delete / archive flag
    archived: Mapped[bool] = mapped_column(
        default=False, server_default="0"
    )

    # Why the memory was archived: set by the archive_memory action request,
    # cleared on unarchive, NULL for every other archive path.
    archive_reason: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, default=None
    )


class MemorySuggestionStatus(StrEnum):
    """Lifecycle of a model-proposed memory (see chat/memory_suggestions.py)."""
    PENDING = "pending"
    ACCEPTED = "accepted"
    DISMISSED = "dismissed"


class MemorySuggestionSource(StrEnum):
    """Where a memory suggestion came from (``memory_suggestions.source``)."""
    # The ``suggest_memory`` tool, mid-conversation (chat/memory_suggestions.py).
    CONVERSATION = "conversation"
    # A dream: the offline review of the user's memory store (chat/dreaming.py).
    DREAM = "dream"


class MemorySuggestion(Base):
    """A memory change proposed for the user's review.

    Mid-conversation, the ``suggest_memory`` tool registers one on the side
    and the turn keeps going (unlike the blocking ``create_memory`` action
    request); the user reviews the conversation's pending suggestions in
    the composer's suggestions panel. A dream (chat/dreaming.py) registers
    them without a conversation, reviewed from the inbox only. Accepting
    creates a ``memories`` row from ``content`` and archives
    ``replaces_memory_id``; a row with no ``content`` is an archive-only
    proposal (a dream saying a memory is stale or merged elsewhere) and
    accepting it just archives ``replaces_memory_id``.
    """

    __tablename__ = "memory_suggestions"
    __table_args__ = (
        sa.Index(
            "ix_memory_suggestions_conversation_status",
            "conversation_id", "status",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    # The proposing conversation; NULL for a dream's suggestions, which
    # belong to no conversation and are reviewed from the inbox.
    conversation_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=True,
    )
    source: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=MemorySuggestionSource.CONVERSATION,
        server_default=MemorySuggestionSource.CONVERSATION.value,
    )
    # The dream run that proposed this row (``source == "dream"`` only);
    # nulled by the DB when the run row is deleted.
    dream_run_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("dream_runs.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    # Proposed memory text (same cap as memories.content: MAX_MEMORY_SIZE).
    # NULL = archive-only: accepting creates no memory, only archives
    # ``replaces_memory_id`` (which such a row always has).
    content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The model's one-line justification, shown under the suggestion.
    reasoning: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    # Optional existing memory this suggestion supersedes; archived when the
    # suggestion is accepted. Nulled by the DB when that memory is deleted.
    replaces_memory_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("memories.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=MemorySuggestionStatus.PENDING,
        server_default=MemorySuggestionStatus.PENDING.value,
    )
    # The memory created on accept (NULL while pending / when dismissed).
    memory_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("memories.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class DreamRunStatus(StrEnum):
    """Lifecycle of one dream (see chat/dreaming.py)."""
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class DreamRun(Base):
    """One dream: an offline review of a user's memory store.

    A dream reads the user's active memories, asks the dreaming model for
    hygiene proposals (merge duplicates, archive stale or contradicted
    facts, absolutise relative dates, shorten over-long entries) and
    registers each as a ``memory_suggestions`` row (``source == "dream"``,
    ``dream_run_id`` pointing here) for the user to accept or dismiss. The
    row is the run's ledger entry: when it ran, on which model, what it
    read and produced, what it cost, and why it failed if it did. The
    latest completed row of a user gates their next dream.
    """

    __tablename__ = "dream_runs"
    __table_args__ = (
        sa.Index("ix_dream_runs_user_started", "user_id", "started_at"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    # "scheduled" (the daemon) or "manual" (an admin's run-now request).
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=DreamRunStatus.RUNNING,
    )
    # The stored model id the dream ran on (None when it failed before
    # resolving one) and the thinking level it was asked for.
    model: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    thinking_effort: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # Active memories the dream read, suggestions it registered.
    memories_read: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    suggestions_created: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    # Provider-reported token counts of the one model call (the Anthropic /
    # Gemini conventions of ``UsageStats`` in chat/llm/base.py) and their
    # list-price estimate; NULL when the call never happened or the model
    # has no pricing entry.
    input_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    output_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    cached_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    estimated_cost_usd: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    # One line on a failed run (provider error, unparseable output, ...).
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class UserNotification(Base):
    """A system notification for one user, shown in the inbox's Other tab.

    Something the system did on the user's behalf that they should know
    about but need not approve (see chat/notifications.py): a one-way
    message with a ``kind``, a title and a plain-text body, open until the
    user dismisses it. ``data`` carries the kind's structured details for
    the UI (ids to link to); the title and body always stand on their own.
    """

    __tablename__ = "user_notifications"
    __table_args__ = (
        sa.Index("ix_user_notifications_user_created", "user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    # What the notification is about (chat/notifications.py NOTIFICATION_KINDS).
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Kind-specific details for the UI; None when the kind has none.
    data: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    # When the user dismissed it; NULL while it is open.
    dismissed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class ProjectMemory(Base):
    """A memory attached to a project rather than to the user.

    The project-scoped twin of ``Memory``: same 4KB markdown text, archive
    flag and FTS5 search (``project_memories_fts``, kept in sync by the
    triggers in the Alembic migration), read by the model only in that
    project's conversations (chat/project_memories.py). Rows cascade with
    their project.
    """

    __tablename__ = "project_memories"
    __table_args__ = (
        sa.Index(
            "ix_project_memories_project_id_archived", "project_id", "archived",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    project_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Memory content (markdown text, max MAX_MEMORY_SIZE enforced in the store)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )
    archived: Mapped[bool] = mapped_column(
        default=False, server_default="0"
    )

    # Why the memory was archived: set by the archive_memory action request,
    # cleared on unarchive, NULL for every other archive path.
    archive_reason: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, default=None
    )


class ProjectMemorySuggestion(Base):
    """A project memory the model proposed via ``suggest_project_memory``.

    Same lifecycle as ``MemorySuggestion`` (pending -> accepted / dismissed,
    reviewed from the composer's project-memory bubble), but accepting
    creates a ``project_memories`` row of ``project_id``.
    """

    __tablename__ = "project_memory_suggestions"
    __table_args__ = (
        sa.Index(
            "ix_project_memory_suggestions_conversation_status",
            "conversation_id", "status",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    project_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    reasoning: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    # Optional project memory this suggestion supersedes; archived on accept.
    replaces_memory_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("project_memories.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=MemorySuggestionStatus.PENDING,
        server_default=MemorySuggestionStatus.PENDING.value,
    )
    # The project memory created on accept.
    memory_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("project_memories.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class Project(Base):
    """A user project that groups related conversations with a shared workspace."""

    __tablename__ = "projects"
    __table_args__ = (
        sa.Index("ix_projects_user_id_name", "user_id", "name", unique=True),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # Owner (integer FK to users.id)
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )

    # Project display name (max 100 chars enforced at application layer)
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    # Optional project guide (custom instructions for all conversations in this project)
    guide: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # Public mode: chosen at creation time and immutable afterwards.
    # Conversations in a public project run with internet-enabled sandboxing
    # and are cut off from internal resources (skills, memories, connectors,
    # action requests) so a public project can never become a
    # data-exfiltration path. Public projects cannot have project skills;
    # their routines carry no skill auto-loads.
    public: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )

    # Soft-hide flag (the project-level twin of ``conversations.archived``):
    # an archived project is dropped from the default project list and its
    # scheduled routines are passed over, but rows, workspace and
    # conversations are all kept. Unarchiving restores it exactly.
    archived: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class ProjectDocSource(Base):
    """A private project's read access to the docs of one public project.

    One row per (project, source) pair: conversations of ``project_id`` may
    read -- never write -- the Quest Docs of the public project
    ``source_project_id`` (see chat/docs/access.py rule 2). Both sides are
    owned by the same user; the routes refuse a public ``project_id`` and a
    private ``source_project_id``. Cascade-deletes with either project.
    """

    __tablename__ = "project_doc_sources"
    __table_args__ = (
        sa.Index("ix_project_doc_sources_source_project_id", "source_project_id"),
    )

    project_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        primary_key=True,
    )

    source_project_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        primary_key=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class ProjectAutoProjectSource(Base):
    """A private project's read access to the docs and tables of one public
    AutoProject: the AutoProject half of Project Access, beside
    :class:`ProjectDocSource` and with the same rules (read-only, same owner
    on both sides, private ``project_id``, public source). Cascade-deletes
    with either side.
    """

    __tablename__ = "project_autoproject_sources"
    __table_args__ = (
        sa.Index(
            "ix_project_autoproject_sources_source_autoproject_id",
            "source_autoproject_id",
        ),
    )

    project_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        primary_key=True,
    )

    source_autoproject_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("autoprojects.id", ondelete="CASCADE"),
        primary_key=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class Routine(Base):
    """A canned prompt attached to a project that can be run in one click.

    Routines combine a prompt and an optional model, and are scoped to a project.
    Running a routine creates a new conversation in the project with the
    prompt automatically sent as the first message.
    """

    __tablename__ = "routines"
    __table_args__ = (
        sa.Index("ix_routines_project_id", "project_id"),
        sa.Index("ix_routines_project_id_name", "project_id", "name", unique=True),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # Project this routine belongs to (FK to projects.id with CASCADE)
    project_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Owner (integer FK to users.id -- denormalized for fast per-user queries)
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )

    # Routine display name (max 100 chars enforced at application layer)
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    # The prompt text to send as the first message
    prompt: Mapped[str] = mapped_column(Text, nullable=False)

    # Optional model to use for conversations started by this routine
    # NULL means use the user's current model selection (manual) or config default (scheduled)
    model: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
        default=None,
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class RoutineSchedule(Base):
    """A schedule attached to a routine for automatic execution.

    Each routine can have at most one schedule. The schedule_type determines
    which configuration columns are relevant:
    - 'daily': uses daily_time_utc, daily_time_local, timezone
    - 'weekly': uses weekly_days plus daily_time_utc, daily_time_local, timezone
    - 'hourly': uses hourly_minute
    - 'every_n_minutes': uses interval_minutes

    Anchored types (daily / weekly / hourly) keep their next occurrence in
    next_due_at; see db/schedule_timing.py.
    """

    __tablename__ = "routine_schedules"
    __table_args__ = (
        sa.Index("ix_routine_schedules_routine_id", "routine_id", unique=True),
        sa.Index("ix_routine_schedules_enabled_type", "is_enabled", "schedule_type"),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # One-to-one relationship: each routine has at most one schedule
    # Uniqueness enforced by ix_routine_schedules_routine_id unique index in __table_args__
    routine_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("routines.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Denormalized for fast per-user queries and scheduler queries
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )

    # Schedule type discriminator: 'daily', 'weekly', 'hourly', 'every_n_minutes'
    schedule_type: Mapped[str] = mapped_column(
        String(20), nullable=False
    )

    # --- Daily schedule fields ---
    # Time in UTC for efficient querying (derived from daily_time_local + timezone)
    daily_time_utc: Mapped[Optional[str]] = mapped_column(
        String(5), nullable=True
    )  # "HH:MM" in UTC

    # Time as entered by user in their local timezone
    daily_time_local: Mapped[Optional[str]] = mapped_column(
        String(5), nullable=True
    )  # "HH:MM" in local time

    # IANA timezone string (e.g., "America/New_York")
    timezone: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )

    # --- Weekly schedule fields ---
    # Comma-separated weekday numbers, Mon=0 .. Sun=6 (e.g. "0,2,4"). The
    # time of day reuses daily_time_local / timezone / daily_time_utc.
    weekly_days: Mapped[Optional[str]] = mapped_column(
        String(20), nullable=True
    )

    # --- Hourly schedule fields ---
    # Minute offset from the top of each hour (0-59)
    hourly_minute: Mapped[Optional[int]] = mapped_column(
        sa.Integer, nullable=True
    )

    # --- Interval schedule fields ---
    # Run every N minutes
    interval_minutes: Mapped[Optional[int]] = mapped_column(
        sa.Integer, nullable=True
    )

    # --- Scheduling state ---
    # Whether this schedule is active (can be paused by user)
    is_enabled: Mapped[bool] = mapped_column(
        default=True, server_default="1"
    )

    # Last time the scheduler started a run for this schedule
    last_run_started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )

    # Last time a run completed successfully
    last_run_completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )

    # Next occurrence (UTC) of an anchored schedule. The scheduler fires once
    # the clock passes it and advances it on claim, so a late poll (e.g. after
    # a restart) still catches the run. NULL for every_n_minutes, and NULL
    # means "recompute from now" for anchored types.
    next_due_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )

    # Whether a run is currently in progress (for skip-if-running logic)
    is_running: Mapped[bool] = mapped_column(
        default=False, server_default="0"
    )

    # Last run's conversation ID (for linking to the most recent scheduled run)
    last_conversation_id: Mapped[Optional[str]] = mapped_column(
        String(36), nullable=True, default=None
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class RoutineScheduleRun(Base):
    """One scheduled occurrence of a routine schedule: the run ledger.

    ``occurrence_at`` is the nominal scheduled instant (the claim time for
    every_n_minutes). The unique (schedule_id, occurrence_at) index makes a
    double fire of the same occurrence impossible. ``status`` is one of
    running / completed / failed / interrupted / missed. An interrupted run
    (server shutdown or crash mid-run) is retried within the schedule type's
    catch-up grace; ``attempt`` counts starts.
    """

    __tablename__ = "routine_schedule_runs"
    __table_args__ = (
        sa.Index(
            "ix_routine_schedule_runs_schedule_occurrence",
            "schedule_id", "occurrence_at", unique=True,
        ),
        sa.Index("ix_routine_schedule_runs_status", "status"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    schedule_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("routine_schedules.id", ondelete="CASCADE"),
        nullable=False,
    )
    occurrence_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    attempt: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    conversation_id: Mapped[Optional[str]] = mapped_column(
        String(36), nullable=True, default=None
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class AutoProjectFolder(Base):
    """A folder that organizes a user's AutoProjects in an arbitrary-depth tree.

    Keyed by a UUID primary key so renaming or moving a folder never changes its
    permalink (``/autoprojects/folders/<id>``). ``parent_id`` is NULL for root
    folders and references another ``autoproject_folders`` row for nested
    folders (cycles are refused in db/autoproject_store.py). ``pinned`` pins
    the folder as a shortcut in the sidebar AutoProjects section, ordered by
    ``pinned_at``. Private and owned by one user; cascade-deleted with the
    user. Deleting a folder reparents its direct subfolders and AutoProjects to
    its parent (``ON DELETE SET NULL`` as a DB-level safety net).
    """

    __tablename__ = "autoproject_folders"
    __table_args__ = (
        sa.Index("ix_autoproject_folders_user_id_parent_id", "user_id", "parent_id"),
        sa.Index("ix_autoproject_folders_user_id_pinned", "user_id", "pinned"),
    )

    # UUID string primary key (stable permalink across renames and moves)
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # Owner (integer FK to users.id); cascade-deleted with the user
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Display name (max AUTOPROJECT_FOLDER_NAME_MAX_CHARS, enforced in app layer)
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    # Optional parent folder (NULL = root); arbitrary nesting depth allowed
    parent_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("autoproject_folders.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )

    # Pinned to the sidebar AutoProjects section as a navigational shortcut
    pinned: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    pinned_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class AutoProject(Base):
    """An AutoProject: a long-lived unit of work the owner keeps prompting into.

    Every prompt is answered by a run (``autoproject_runs``) that starts from a
    fresh model context; what carries over between runs lives on this row
    (the ``brief``, kept by the runs and editable by the user), in the
    runs' log entries and in the AutoProject workspace on disk
    (``AUTOPROJECTS_DIR/<id>/workspace``). Owned by one user, never shared; every
    write goes through db/autoproject_store.py, and the caps come from
    chat/autoprojects/constants.py (enforced at the application layer).
    """

    __tablename__ = "autoprojects"
    __table_args__ = (
        sa.Index(
            "ix_autoprojects_user_id_archived_last_activity",
            "user_id", "archived", "last_activity_at",
        ),
        sa.Index("ix_autoprojects_user_id_folder_id", "user_id", "folder_id"),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # Owner (integer FK to users.id); cascade-deleted with the user
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Optional containing folder (NULL = root); SET NULL if folder is deleted
    folder_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("autoproject_folders.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )

    # Display title (max AUTOPROJECT_TITLE_MAX_CHARS, enforced at application layer)
    title: Mapped[str] = mapped_column(String(255), nullable=False)

    # True while ``title`` is still the text cut from the first prompt. Only
    # then may a run name the AutoProject (complete_autoproject_run
    # ``autoproject_title``); a rename by the user or the run's naming clears it
    # for good.
    title_is_default: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=True, server_default=sa.true()
    )

    # Public mode, the AutoProject counterpart of ``Project.public``: runs get
    # the internet-enabled sandbox and no internal resource. Immutable: set
    # at creation, never updated (docs/architecture/public-projects.md).
    public: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )

    # The current user-facing state of the work (markdown), rewritten by runs
    # and editable by the user. ``brief_version`` is its concurrency token and
    # counts writes (0 = never written); each write also stores an
    # ``autoproject_brief_versions`` row.
    brief: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    brief_version: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    brief_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )

    # Internal agent-facing notes and technical documentation (markdown) for
    # future runs (entity IDs, folder paths, schemas, conventions), updated via
    # ``update_autoproject_agent_brief`` and editable by the user. Versioned in
    # ``autoproject_agent_brief_versions``.
    agent_brief: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    agent_brief_version: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    agent_brief_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )

    # Default model and thinking level for new runs; NULL = the user's default
    model: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True, default=None
    )
    thinking_effort: Mapped[Optional[str]] = mapped_column(
        String(20), nullable=True, default=None
    )

    # Archived AutoProjects leave the sidebar and refuse new runs; the
    # AutoProject page stays readable. Unarchived AutoProjects count against
    # MAX_ACTIVE_AUTOPROJECTS_PER_USER.
    archived: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )

    # The ``seq`` the next run gets. Only ever incremented, so run numbers
    # are never reused, even after a run is deleted.
    next_run_seq: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=1, server_default="1"
    )

    # Bumped on every change to what the AutoProject page shows (run start,
    # status, entry, delete, brief, question) and on AutoProject edits. Unread
    # state is the conversation-unread scheme over this counter: the AutoProject
    # is unread while ``unread_seq > read_seq``; both only move forward.
    event_seq: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    unread_seq: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    read_seq: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )

    # Timestamps. ``last_activity_at`` orders the sidebar: it moves on
    # create and on every run write.
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    last_activity_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class AutoProjectRun(Base):
    """One run of an AutoProject: a prompt answered in its own conversation.

    The run's conversation carries ``conversations.autoproject_id`` and origin
    ``"autoproject"``; the row is created when the conversation's one user message
    is accepted (db/autoproject_store.py ``allocate_run``) and cascades with both
    the AutoProject and the conversation, so deleting a run's conversation deletes
    its log entry. ``seq`` numbers the runs of an AutoProject from 1 and is never
    reused. ``status`` is one of chat/autoprojects/constants.py
    ``AUTOPROJECT_RUN_STATUSES``; ``running`` and ``waiting`` are active, and at
    most one run per AutoProject is active (checked in ``allocate_run``). The log
    entry (``summary``, ``result``, ``notes``) is written by
    ``complete_autoproject_run``. ``context`` and ``context_brief_version`` freeze
    the run's starting ``## AutoProject`` block on its first turn
    (``freeze_run_context``), so every later turn, after a restart too,
    rebuilds the same system prompt.
    """

    __tablename__ = "autoproject_runs"
    __table_args__ = (
        sa.Index("ix_autoproject_runs_autoproject_id_seq", "autoproject_id", "seq", unique=True),
        sa.Index("ix_autoproject_runs_autoproject_id_status", "autoproject_id", "status"),
        sa.Index("ix_autoproject_runs_conversation_id", "conversation_id", unique=True),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    autoproject_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("autoprojects.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Run number within the AutoProject, from 1 (allocated from autoprojects.next_run_seq)
    seq: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    # The run's conversation (one per run; unique)
    conversation_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The user's message, verbatim
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    # running | waiting | completed | failed | stopped
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    # The log entry: one line for the index, the reply shown to the user,
    # and the handoff for later runs. NULL until the run completes.
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    result: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    # The run finished without calling complete_autoproject_run (even after the
    # nudge); its entry was filled from its final text.
    handoff_missing: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    # Why a failed run failed
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    # The model the run used
    model: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True, default=None
    )
    # The rendered ## AutoProject block the run's system prompt was built with
    # (up to AUTOPROJECT_CONTEXT_MAX_CHARS), written once on the run's first
    # turn; NULL until then. Deferred: only get_run_context /
    # freeze_run_context read it.
    context: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, default=None, deferred=True
    )
    # The autoprojects.brief_version that context shows (complete_autoproject_run's
    # expected_version); NULL until the context is frozen.
    context_brief_version: Mapped[Optional[int]] = mapped_column(
        sa.Integer, nullable=True, default=None
    )
    # The brief_version a brief_conflict result handed the run (the current
    # brief it must merge into); the only expected_brief_version its next
    # complete_autoproject_run may pass. NULL until a conflict.
    brief_conflict_version: Mapped[Optional[int]] = mapped_column(
        sa.Integer, nullable=True, default=None
    )
    # The autoprojects.agent_brief_version that context shows (the base
    # version for update_autoproject_agent_brief); NULL until context is frozen.
    context_agent_brief_version: Mapped[Optional[int]] = mapped_column(
        sa.Integer, nullable=True, default=None
    )
    # The agent_brief_version an agent_brief_conflict result handed the run;
    # the only expected_agent_brief_version its retry may pass. NULL until a
    # conflict (or cleared after a successful write).
    agent_brief_conflict_version: Mapped[Optional[int]] = mapped_column(
        sa.Integer, nullable=True, default=None
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class AutoProjectBriefVersion(Base):
    """One stored version of an AutoProject's brief.

    Each brief write stores the text it wrote under the ``brief_version`` it
    produced, so the newest row is always the current brief and ``source``
    names who wrote that version: ``run:<run_id>``, ``ui`` or
    ``restore:<version>``. The empty version 0 has no row. At most
    AUTOPROJECT_BRIEF_MAX_VERSIONS rows per AutoProject are kept (the oldest are pruned in
    the writing transaction); cascades with the AutoProject.
    """

    __tablename__ = "autoproject_brief_versions"
    __table_args__ = (
        sa.Index(
            "ix_autoproject_brief_versions_autoproject_id_version",
            "autoproject_id", "version", unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    autoproject_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("autoprojects.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The autoprojects.brief_version this text had
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # run:<run_id> | ui | restore:<version>
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class AutoProjectAgentBriefVersion(Base):
    """One stored version of an AutoProject's agent-facing brief.

    Mirrors :class:`AutoProjectBriefVersion`: each write stores its text under
    the ``agent_brief_version`` it produced with ``source`` (``run:<run_id>``,
    ``ui`` or ``restore:<version>``). Empty version 0 has no row; at most
    AUTOPROJECT_BRIEF_MAX_VERSIONS rows per AutoProject are kept; cascades
    with the AutoProject.
    """

    __tablename__ = "autoproject_agent_brief_versions"
    __table_args__ = (
        sa.Index(
            "ix_autoproject_agent_brief_versions_autoproject_id_version",
            "autoproject_id", "version", unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    autoproject_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("autoprojects.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The autoprojects.agent_brief_version this text had
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # run:<run_id> | ui | restore:<version>
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class Conversation(Base):
    """Per-conversation metadata stored in SQLite.

    The actual conversation content (chat_history.json, sdk_history.json,
    workspace files) lives on disk at data/chats/{id}/.  This table stores
    only the metadata needed for ownership checks and sidebar ordering:

    - id          — matches the UUID directory name under data/chats/
    - user_id     — FK to users.id (determines ownership)
    - project_id  — optional FK to projects.id (NULL for standalone conversations)
    - created_at  — shown in UI; never requires a file read
    - last_message_at — used for sidebar sort; updated on every append
    """

    __tablename__ = "conversations"
    __table_args__ = (
        sa.Index("ix_conversations_user_id", "user_id"),
        sa.Index("ix_conversations_user_id_last_message", "user_id", "last_message_at"),
    )

    # UUID string — same as the conversation directory name
    id: Mapped[str] = mapped_column(String(36), primary_key=True)

    # Owner (integer FK to users.id); cascade-deleted when the user is removed
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Optional project association
    project_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # Optional routine that created this conversation (NULL for non-routine conversations)
    routine_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("routines.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # The AutoProject this conversation is a run of (NULL for every other
    # conversation). Set at creation with origin "autoproject"; cascade-deleted
    # with the AutoProject. A run conversation never has a project_id.
    autoproject_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("autoprojects.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_message_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    # Soft-delete / archive flag
    archived: Mapped[bool] = mapped_column(
        default=False, server_default="0"
    )

    # LLM model used for this conversation (e.g. "claude-sonnet-4-6", "gemini-3.5-flash-lite")
    # NULL means no model has been set yet (new conversation before first message)
    model: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True, default=None
    )

    # Thinking level the user picked for ``model`` in the composer's model
    # menu (one of the model spec's ``thinking_efforts``, "none" = thinking
    # off). NULL means the model's default level. Set and overwritten
    # together with ``model``.
    thinking_effort: Mapped[Optional[str]] = mapped_column(
        String(20), nullable=True, default=None
    )

    # Optional custom display name (overrides auto-generated title from first message)
    custom_name: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True, default=None
    )

    # Cached auto-derived title (slice of the first user message). Filled in
    # by ChatStorage.append_message / append_structured_messages on the first
    # user message and read by the sidebar list query so it doesn't have to
    # open chat_history.json per row. ``custom_name`` still wins when set.
    auto_title: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True, default=None
    )

    # Discriminator for where the conversation was created. Known values:
    # "web" (default), "slack", "user_subagent" (a cross-user subagent run
    # created by another user's approved run_user_subagent action request; the
    # owner can view but not send), and "inference_api" (a one-shot headless
    # run driven by POST /api/inference; also read-only for the owner), and
    # "autoproject" (one run of an AutoProject, ``autoproject_id`` set; it takes
    # exactly one user message, stays out of the Conversations list and is
    # read-only when opened; unread state is tracked on the AutoProject). NULL
    # is treated as "web" by application code.
    origin: Mapped[Optional[str]] = mapped_column(
        String(20), nullable=True, default=None
    )

    # Cache of the highest per-conversation message ``seq`` written to
    # chat_history.json. Read by the persistent WS subscribe handler to
    # answer up_to_date / catchup / resync without scanning the JSON file
    # on every subscribe. Source of truth remains the JSON file; this column
    # is updated atomically alongside append_structured_messages.
    last_message_seq: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0", default=0,
    )

    # Unread state, as two monotonic message seqs: the conversation is unread
    # while ``unread_seq > read_seq``. ``unread_seq`` is the high-water seq at
    # the end of the latest run that left something for the user to look at
    # (the model finished, or suspended on an action request); ``read_seq`` is
    # the highest seq a focused client showing the conversation has
    # acknowledged. Both only move forward, so a late or repeated
    # acknowledgement can never hide newer output. See
    # docs/architecture/conversation-unread.md.
    unread_seq: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0", default=0,
    )
    read_seq: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0", default=0,
    )

    # Per-conversation flags set at the start of the conversation (parsed from a
    # magic ``%%flags[...]`` first line). Stored as a JSON array of enabled flag
    # name strings, e.g. ``["nested_subagents"]``. NULL is treated as "no flags"
    # (empty set) by application code. See chat/conversation_flags.py.
    flags: Mapped[Optional[list]] = mapped_column(
        sa.JSON, nullable=True, default=None
    )


class SlackConversation(Base):
    """Maps a (slack_channel_id, slack_thread_ts) pair to a Quest conversation.

    Populated when a user sends a top-level DM to the bot; subsequent
    threaded replies to the same ts are routed into the existing
    conversation.
    """

    __tablename__ = "slack_conversations"
    __table_args__ = (
        sa.Index(
            "ix_slack_conversations_channel_thread",
            "slack_channel_id", "slack_thread_ts",
            unique=True,
        ),
        sa.Index("ix_slack_conversations_user_id", "user_id"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    conversation_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )

    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    slack_channel_id: Mapped[str] = mapped_column(String(32), nullable=False)
    slack_thread_ts: Mapped[str] = mapped_column(String(32), nullable=False)
    slack_user_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class LlmCallGemini(Base):
    """Records a single Gemini API call with the provider's NATIVE usage fields.

    One row per ``send_message_stream()`` call (one streaming turn) from
    either the top-level agent or a sub-agent. Multiple rows per conversation
    message are expected when the model makes tool calls (each tool-call turn
    is a separate API call) or spawns sub-agents.

    Raw provider-native numbers only -- no normalization, no coalescing. All
    interpretation (billing buckets, dashboard display, $ math) happens in
    read-side queries (db/llm_call_store.py). Native usage columns are
    nullable: NULL means "the SDK did not populate the field" (faithful to
    ``raw_usage``, which omits unset keys); read queries COALESCE to 0.

    Gemini field semantics (Google GenAI):
    - ``prompt_token_count`` INCLUDES cached tokens
      (``cached_content_token_count`` is the cache-hit subset of it).
    - ``candidates_token_count`` EXCLUDES ``thoughts_token_count``
      (reasoning tokens, billed at the output rate).
    - ``total_token_count = prompt + candidates + thoughts + tool_use_prompt``.
    - Context-tier pricing (Pro-tier 200k threshold) keys on
      ``prompt_token_count`` per row -- derive tiers per row at
      cost-computation time; never from aggregated sums.

    ``raw_usage`` (JSON) remains the lossless catch-all carrying the provider
    usage fields verbatim -- insurance for future provider fields that predate
    their own column.

    Rows are never cascade-deleted when the parent conversation or user is
    removed -- this table is an append-only analytics log.
    """

    __tablename__ = "llm_calls_gemini"
    __table_args__ = (
        sa.Index("ix_llm_calls_gemini_conversation_id", "conversation_id"),
        sa.Index("ix_llm_calls_gemini_user_id", "user_id"),
        sa.Index("ix_llm_calls_gemini_created_at", "created_at"),
    )

    # Auto-incrementing integer primary key
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    # The conversation this call belongs to (no FK cascade -- kept for analytics)
    conversation_id: Mapped[str] = mapped_column(String(36), nullable=False)

    # The user who owns this conversation (no FK cascade -- kept for analytics)
    user_id: Mapped[int] = mapped_column(sa.Integer, nullable=False)

    # The model id used for this call (e.g. "gemini-3-pro-preview")
    model: Mapped[str] = mapped_column(String(100), nullable=False)

    # Whether this is a top-level agent call or a sub-agent call
    # Values: ApiCallType.TOP_LEVEL or ApiCallType.SUB_AGENT
    call_type: Mapped[str] = mapped_column(String(20), nullable=False)

    # Optional sub-agent name (NULL for top-level calls)
    agent_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # SDK transport backend: "genapi" / "vertex". Nullable for legacy rows /
    # unknown models. The same logical model can bill differently per backend.
    backend: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    # Sub-agent nesting depth: 1 = top-level agent or 1st-level sub-agent,
    # 2 = nested (2nd-level) sub-agent. Combined with call_type this attributes
    # cost across the three execution tiers.
    level: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1, server_default="1")

    # --- Native Gemini usage fields, verbatim (see class docstring) ---
    # Total prompt tokens for this call; INCLUDES cached_content_token_count.
    prompt_token_count: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # Response tokens; EXCLUDES thoughts_token_count.
    candidates_token_count: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # Cache-hit subset of prompt_token_count (billed at the reduced rate).
    cached_content_token_count: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # Reasoning tokens, billed at the output rate.
    thoughts_token_count: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # Tokens consumed by tool-use prompting.
    tool_use_prompt_token_count: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # prompt + candidates + thoughts + tool_use_prompt (provider-reported).
    total_token_count: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)

    # Lossless provider usage fields verbatim (catch-all; the native columns
    # above are its queryable projection). NULL when the provider returned no
    # usage object; also NULL-total-fields for backfilled pre-raw_usage rows.
    raw_usage: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, default=None)

    # Duration of this specific API call in milliseconds
    duration_ms: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)

    # Timestamp of when this call was made
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class LlmCallAnthropic(Base):
    """Records a single Anthropic API call with the provider's NATIVE usage fields.

    One row per ``send_message_stream()`` call (one streaming turn) from
    either the top-level agent or a sub-agent -- same granularity and
    append-only semantics as LlmCallGemini (see its docstring); raw numbers
    only, all interpretation in read-side queries (db/llm_call_store.py).

    Anthropic field semantics:
    - ``input_tokens`` EXCLUDES cache reads and cache creation (uncached only).
    - ``cache_read_input_tokens`` / ``cache_creation_input_tokens`` are the
      differently-priced cache buckets (read ~0.1x, creation 1.25x/2x).
    - ``cache_creation_5m_input_tokens`` / ``cache_creation_1h_input_tokens``
      split cache creation by TTL (the API's ``usage.cache_creation``
      ephemeral_5m/1h fields; 5m writes bill 1.25x, 1h writes 2x). NULL for
      backfilled history (never captured before) and when the SDK omits them.
    - No provider-reported total field exists.
    - Context-tier pricing (if a long-context premium returns) keys on
      ``input_tokens + cache_read_input_tokens + cache_creation_input_tokens``
      per row -- derive tiers per row at cost-computation time; never from
      aggregated sums.
    """

    __tablename__ = "llm_calls_anthropic"
    __table_args__ = (
        sa.Index("ix_llm_calls_anthropic_conversation_id", "conversation_id"),
        sa.Index("ix_llm_calls_anthropic_user_id", "user_id"),
        sa.Index("ix_llm_calls_anthropic_created_at", "created_at"),
    )

    # Auto-incrementing integer primary key
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    # The conversation this call belongs to (no FK cascade -- kept for analytics)
    conversation_id: Mapped[str] = mapped_column(String(36), nullable=False)

    # The user who owns this conversation (no FK cascade -- kept for analytics)
    user_id: Mapped[int] = mapped_column(sa.Integer, nullable=False)

    # The Anthropic model used for this call (e.g., "claude-opus-4-8")
    model: Mapped[str] = mapped_column(String(100), nullable=False)

    # Whether this is a top-level agent call or a sub-agent call
    # Values: ApiCallType.TOP_LEVEL or ApiCallType.SUB_AGENT
    call_type: Mapped[str] = mapped_column(String(20), nullable=False)

    # Optional sub-agent name (NULL for top-level calls)
    agent_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # SDK transport backend ("vertex" today). Nullable for legacy rows.
    backend: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    # Sub-agent nesting depth: 1 = top-level agent or 1st-level sub-agent,
    # 2 = nested (2nd-level) sub-agent. Combined with call_type this attributes
    # cost across the three execution tiers.
    level: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1, server_default="1")

    # --- Native Anthropic usage fields, verbatim (see class docstring) ---
    # Uncached input tokens only (EXCLUDES cache read/creation).
    input_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    output_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # Input tokens served from cache (billed ~0.1x input rate).
    cache_read_input_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # Input tokens written to cache (billed above the input rate).
    cache_creation_input_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # TTL split of cache_creation_input_tokens: 5m writes bill 1.25x, 1h 2x.
    cache_creation_5m_input_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    cache_creation_1h_input_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)

    # Lossless provider usage fields verbatim (catch-all; the native columns
    # above are its queryable projection). NULL when the provider returned no
    # usage object; also NULL-split-fields for backfilled pre-raw_usage rows.
    raw_usage: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, default=None)

    # Duration of this specific API call in milliseconds
    duration_ms: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)

    # Timestamp of when this call was made
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class LlmCallOpenRouter(Base):
    """Records a single OpenRouter API call with the provider's NATIVE usage fields.

    One row per ``send_message_stream()`` call (one streaming turn) from
    either the top-level agent or a sub-agent -- same granularity and
    append-only semantics as LlmCallGemini (see its docstring); raw numbers
    only, all interpretation in read-side queries (db/llm_call_store.py).

    OpenRouter field semantics (OpenAI-compatible usage object, with the two
    nested detail objects flattened at capture time by the provider):
    - ``prompt_tokens`` INCLUDES cached tokens (``cached_prompt_tokens`` --
      the API's ``prompt_tokens_details.cached_tokens`` -- is the cache-hit
      subset of it), the Gemini-style convention.
    - ``completion_tokens`` INCLUDES ``reasoning_tokens`` (the API's
      ``completion_tokens_details.reasoning_tokens``).
    - ``total_tokens = prompt_tokens + completion_tokens``.
    - ``cost`` / ``upstream_inference_cost`` / ``is_byok`` are the accounting
      fields OpenRouter reported for the request (see the column comments);
      read queries prefer ``cost`` (plus ``upstream_inference_cost`` on
      BYOK rows) over the list-price estimate when present.
    - Context-tier pricing (should a tiered OpenRouter model ever be added)
      keys on ``prompt_tokens`` per row.
    """

    __tablename__ = "llm_calls_openrouter"
    __table_args__ = (
        sa.Index("ix_llm_calls_openrouter_conversation_id", "conversation_id"),
        sa.Index("ix_llm_calls_openrouter_user_id", "user_id"),
        sa.Index("ix_llm_calls_openrouter_created_at", "created_at"),
    )

    # Auto-incrementing integer primary key
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    # The conversation this call belongs to (no FK cascade -- kept for analytics)
    conversation_id: Mapped[str] = mapped_column(String(36), nullable=False)

    # The user who owns this conversation (no FK cascade -- kept for analytics)
    user_id: Mapped[int] = mapped_column(sa.Integer, nullable=False)

    # The OpenRouter model used (e.g., "deepseek/deepseek-v4-flash-0731")
    model: Mapped[str] = mapped_column(String(100), nullable=False)

    # Whether this is a top-level agent call or a sub-agent call
    # Values: ApiCallType.TOP_LEVEL or ApiCallType.SUB_AGENT
    call_type: Mapped[str] = mapped_column(String(20), nullable=False)

    # Optional sub-agent name (NULL for top-level calls)
    agent_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # SDK transport backend ("openrouter" today). Nullable to match siblings.
    backend: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    # Sub-agent nesting depth: 1 = top-level agent or 1st-level sub-agent,
    # 2 = nested (2nd-level) sub-agent. Combined with call_type this attributes
    # cost across the three execution tiers.
    level: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1, server_default="1")

    # --- Native OpenRouter usage fields (see class docstring) ---
    # Total prompt tokens; INCLUDES cached_prompt_tokens.
    prompt_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # Response tokens; INCLUDES reasoning_tokens.
    completion_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # Cache-hit subset of prompt_tokens (prompt_tokens_details.cached_tokens).
    cached_prompt_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # Reasoning subset of completion_tokens
    # (completion_tokens_details.reasoning_tokens).
    reasoning_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # prompt_tokens + completion_tokens (provider-reported).
    total_tokens: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    # USD OpenRouter reported charging the account for this request (the
    # usage object's ``cost``, present because the provider opts in with
    # ``usage: {"include": true}``). NULL for rows recorded before capture
    # existed or when the provider omitted it -- those stay list-price
    # estimated in the read queries. On a bring-your-own-key request this
    # is only OpenRouter's fee; the upstream provider's charge (billed to
    # the user's own key) is the next column.
    cost: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    # ``cost_details.upstream_inference_cost``: the upstream provider's
    # charge. Observed populated (equal to ``cost``) on non-BYOK requests
    # too, so read queries add it to ``cost`` ONLY when ``is_byok`` is true.
    upstream_inference_cost: Mapped[Optional[float]] = mapped_column(
        sa.Float, nullable=True
    )
    # Whether the request ran on a bring-your-own-key upstream (the usage
    # object's ``is_byok``); NULL when not reported.
    is_byok: Mapped[Optional[bool]] = mapped_column(sa.Boolean, nullable=True)

    # Lossless provider usage fields verbatim (catch-all; the native columns
    # above are its queryable projection). NULL when the provider returned no
    # usage object.
    raw_usage: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, default=None)

    # Duration of this specific API call in milliseconds
    duration_ms: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)

    # Timestamp of when this call was made
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class ActionRequest(Base):
    """An action request proposed by the LLM agent.

    Action requests are actions the agent wants to perform on external
    systems (Slack, email, etc.) that require user approval. Each
    request has a type, JSON parameters, and a lifecycle status.
    """

    __tablename__ = "action_requests"
    __table_args__ = (
        sa.Index("ix_action_requests_user_id", "user_id"),
        sa.Index("ix_action_requests_conversation_id", "conversation_id"),
        sa.Index("ix_action_requests_user_id_status", "user_id", "status"),
        sa.Index(
            "ix_action_requests_user_status_created",
            "user_id", "status", "created_at",
        ),
        sa.Index(
            "ix_action_requests_user_type_created",
            "user_id", "request_type", "created_at",
        ),
    )

    # Auto-incrementing integer PK (matches the LlmCall* pattern)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    # Owner (integer FK to users.id with cascade)
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Conversation this request was made in (no FK -- same pattern as gemini_api_calls)
    conversation_id: Mapped[str] = mapped_column(String(36), nullable=False)

    # Request type discriminator (ActionRequestType enum value)
    request_type: Mapped[str] = mapped_column(String(50), nullable=False)

    # Type-specific parameters as JSON
    params: Mapped[dict] = mapped_column(JSON, nullable=False)

    # LLM-provided reasoning for the request
    reasoning: Mapped[str] = mapped_column(Text, nullable=False)

    # Lifecycle status (ActionRequestStatus enum value)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ActionRequestStatus.OPEN, server_default="open"
    )

    # Execution result (NULL until resolved)
    result: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, default=None)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class SkillVisibility(StrEnum):
    """Visibility levels for skills in the skill library."""
    PRIVATE = "private"
    SHARED = "shared"
    PUBLIC = "public"
    PROJECT = "project"


class Skill(Base):
    """A reusable skill definition in the skill library.

    Skills are instructions/prompts that can be shared across users.
    Skills use SET NULL on creator deletion (not CASCADE) so they persist
    for the other users they are shared with.
    """

    __tablename__ = "skills"
    __table_args__ = (
        sa.Index("ix_skills_creator_id_name", "creator_id", "name", unique=True),
        sa.Index("ix_skills_visibility", "visibility"),
        sa.Index("ix_skills_project_id", "project_id"),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # Creator (integer FK to users.id with SET NULL -- skills persist when creator is deleted)
    creator_id: Mapped[Optional[int]] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )

    # Project (nullable -- NULL means user-level skill, non-NULL means project-level skill)
    project_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id"),
        nullable=True,
        default=None,
    )

    # Skill display name (max 100 chars enforced at application layer)
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    # Short description of the skill (max 500 chars enforced at application layer)
    description: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    # Full skill instructions (max 64KB enforced at application layer)
    content: Mapped[str] = mapped_column(Text, nullable=False)

    # Visibility level: "private", "shared", "public"
    visibility: Mapped[str] = mapped_column(
        String(20), nullable=False, default=SkillVisibility.PRIVATE
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class SkillShare(Base):
    """Junction table for sharing skills with specific users.

    When a skill has visibility="shared", this table tracks which users
    have access. Cascade-deletes when the skill or user is removed.
    """

    __tablename__ = "skill_shares"
    __table_args__ = (
        sa.Index("ix_skill_shares_skill_id", "skill_id"),
        sa.Index("ix_skill_shares_user_id", "user_id"),
        sa.Index("ix_skill_shares_skill_id_user_id", "skill_id", "user_id", unique=True),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # The shared skill (FK to skills.id with CASCADE)
    skill_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("skills.id", ondelete="CASCADE"),
        nullable=False,
    )

    # The user the skill is shared with (FK to users.id with CASCADE)
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class Doc(Base):
    """A Quest Doc: metadata row for a markdown document on disk.

    The body, embedded images and revision snapshots live under
    ``<data_dir>/docs/<id>/`` (resolved only via ``ChatStorage.get_doc_dir``;
    see chat/docs/files.py). Rows are read and written through
    db/doc_store.py, which also enforces case-insensitive title uniqueness
    per ``(owner_id, project_id, autoproject_id, mode)`` -- a plain unique
    index cannot, because the NULL ids (user doc) case never collides in
    SQLite; the per-mode scope keeps a public conversation's create_doc
    from revealing private titles through the collision error.
    """

    __tablename__ = "docs"
    __table_args__ = (
        sa.Index("ix_docs_owner_id", "owner_id"),
        sa.Index("ix_docs_project_id", "project_id"),
        sa.Index("ix_docs_autoproject_id", "autoproject_id"),
        sa.Index("ix_docs_updated_at", "updated_at"),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # Owner (project docs are owned by the project owner)
    owner_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Non-NULL = project doc (deleted with the project). A user doc has
    # neither project_id nor autoproject_id.
    project_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
        default=None,
    )

    # Non-NULL = AutoProject doc (deleted with the AutoProject); never set
    # together with project_id (enforced in db/doc_store.py).
    autoproject_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("autoprojects.id", ondelete="CASCADE"),
        nullable=True,
        default=None,
    )

    # 1..200 chars, 0..500 chars (enforced in db/doc_store.py)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )

    # "private" | "public" (chat/docs/constants.py DOC_MODES). Project and
    # AutoProject docs copy the immutable ``public`` flag of their project
    # or AutoProject at creation; user docs (neither id) are always
    # "private".
    mode: Mapped[str] = mapped_column(String(16), nullable=False)

    # Cached bytes of doc.md and file count of assets/, for list views.
    content_size: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    asset_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )

    # "conversation:<id>" | "ui" | "action_request:<id>"
    last_write_source: Mapped[Optional[str]] = mapped_column(
        String(80), nullable=True, default=None
    )

    # Owner's switch: every model-initiated write needs a write_doc approval
    # card, even where the access matrix would allow a free write (the
    # owner's unshared private doc). Human UI edits are unaffected. See
    # chat/docs/access.py rule 7.
    require_approval: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )

    # Doc notes (docs/architecture/doc-notes.md): the owner's instructions
    # field and the version counters of the instructions and of the doc's
    # ``doc_memories`` rows. Written only through db/doc_store.py and
    # db/doc_memory_store.py, and never bump ``updated_at`` (the body's
    # concurrency token) or ``last_write_source``.
    #
    # ``instructions`` is deferred with raiseload: no ``select(Doc)`` or
    # ``db.get(Doc, ...)`` loads up to DOC_INSTRUCTIONS_MAX_CHARS per row,
    # and touching the attribute on such a row raises instead of
    # lazy-loading. Read the text with ``select(Doc.instructions)`` or
    # ``select(Doc).options(undefer(Doc.instructions))`` (``db.get`` ignores
    # the option for a row already in the session, and ``db.refresh``
    # defers it again). ``has_instructions`` is None before the first flush
    # and expires when the row is flushed with changes, so read it only
    # after ``db.refresh``; the counters below are changed with SQL-side
    # ``UPDATE`` expressions, never read-modify-write on a loaded row.
    instructions: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default="",
        deferred=True, deferred_raiseload=True,
    )
    # ``instructions != ''`` in every ``select(Doc)``: list rows learn
    # whether the doc has instructions without loading the text. Not
    # ``length(instructions) > 0``: SQLite's ``length()`` stops at the first
    # NUL, so a text starting with one would read as empty (the stores also
    # refuse NUL).
    has_instructions: Mapped[bool] = column_property(instructions != "")
    # Bumped on every instructions change; also the UI save's
    # optimistic-concurrency token.
    instructions_version: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    instructions_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )
    instructions_updated_by: Mapped[Optional[int]] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    # Both change in the same transaction as any doc_memories write
    # (db/doc_memory_store.py); memory_count is cached for list rows and
    # the delivery fast path.
    memories_version: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    memory_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )

    # Timestamps; updated_at doubles as the optimistic-concurrency token.
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class DocShare(Base):
    """A read or write grant on a doc to one user, or to everyone.

    ``user_id`` NULL means everyone on the install. SQLite treats NULLs as
    distinct in the unique ``(doc_id, user_id)`` index, so db/doc_store.py
    enforces "at most one everyone row per doc" itself. Cascade-deletes
    with the doc or the recipient user.
    """

    __tablename__ = "doc_shares"
    __table_args__ = (
        sa.Index("ix_doc_shares_doc_id_user_id", "doc_id", "user_id", unique=True),
        sa.Index("ix_doc_shares_user_id", "user_id"),
        # At most one "everyone" (user_id IS NULL) row per doc; SQLite treats
        # NULLs as distinct in the composite unique index above.
        sa.Index(
            "ix_doc_shares_everyone", "doc_id", unique=True,
            sqlite_where=sa.text("user_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    doc_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("docs.id", ondelete="CASCADE"),
        nullable=False,
    )

    # NULL = everyone on the install
    user_id: Mapped[Optional[int]] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
    )

    # "read" | "write" (chat/docs/constants.py DOC_SHARE_PERMISSIONS)
    permission: Mapped[str] = mapped_column(String(8), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class DocMemory(Base):
    """One memory of a Quest Doc: a short plain-text fact about the doc.

    Part of the doc's notes (docs/architecture/doc-notes.md), outside the
    body and its revisions. People add and edit memories in the doc's Notes
    panel (owner and write-share recipients), or by accepting a
    ``DocNoteSuggestion``. db/doc_memory_store.py owns every write and
    bumps ``docs.memories_version`` / ``docs.memory_count`` in the same
    transaction. Rows cascade with the doc; listed newest first.
    """

    __tablename__ = "doc_memories"
    __table_args__ = (
        sa.Index("ix_doc_memories_doc_id_created_at", "doc_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    doc_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("docs.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Plain text, stripped, 1..DOC_MEMORY_MAX_CHARS (enforced in the store).
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # "ui:<user_id>" | "suggestion:<suggestion_id>"
    source: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[Optional[int]] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    updated_by: Mapped[Optional[int]] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class DocNoteSuggestion(Base):
    """A doc note change a model proposed via ``suggest_doc_note``.

    The doc-notes twin of ``ProjectMemorySuggestion``: registered on the
    side while the turn keeps going, then accepted or dismissed by
    ``user_id`` (the proposing conversation's user) from the composer
    bubble, the inbox or the doc's Notes panel. ``kind`` is "memory" (one
    fact; accepting adds a ``doc_memories`` row, replacing
    ``replaces_memory_id`` when set) or "instructions" (the complete
    proposed text of ``docs.instructions``, written against
    ``base_instructions_version``). Rows cascade with the reviewer, the doc
    and the conversation; written by db/doc_note_suggestion_store.py.
    """

    __tablename__ = "doc_note_suggestions"
    __table_args__ = (
        sa.Index(
            "ix_doc_note_suggestions_conversation_status",
            "conversation_id", "status",
        ),
        sa.Index("ix_doc_note_suggestions_doc_status", "doc_id", "status"),
        sa.Index("ix_doc_note_suggestions_user_status", "user_id", "status"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    # The reviewer: the proposing conversation's user.
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    doc_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("docs.id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    # "instructions" | "memory"
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    # memory: the fact; instructions: the complete proposed text.
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # The model's one-line justification, shown under the suggestion.
    reasoning: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    # instructions kind: the docs.instructions_version the proposal was
    # written against. NULL for memory suggestions.
    base_instructions_version: Mapped[Optional[int]] = mapped_column(
        sa.Integer, nullable=True, default=None
    )
    # memory kind: the memory this suggestion replaces on accept. Nulled by
    # the DB when that memory is deleted.
    replaces_memory_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("doc_memories.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=MemorySuggestionStatus.PENDING,
        server_default=MemorySuggestionStatus.PENDING.value,
    )
    # The memory created on a memory accept (NULL otherwise).
    memory_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("doc_memories.id", ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class DataTable(Base):
    """A Quest Table: metadata row for a typed table stored on disk.

    This row holds the table's metadata only and is read and written
    through db/table_store.py; the table's data rows and change log live in
    ``<data_dir>/tables/<id>/table.db`` (resolved only via
    ``ChatStorage.get_table_dir``). The store also enforces case-insensitive
    title uniqueness per ``(owner_id, project_id, autoproject_id, mode)``
    exactly as for :class:`Doc` (a plain unique index cannot, because the
    NULL ids case never collides in SQLite). The SQL table is
    ``data_tables`` because ``tables`` reads badly next to SQLAlchemy
    metadata.
    """

    __tablename__ = "data_tables"
    __table_args__ = (
        sa.Index("ix_data_tables_owner_id", "owner_id"),
        sa.Index("ix_data_tables_project_id", "project_id"),
        sa.Index("ix_data_tables_autoproject_id", "autoproject_id"),
        sa.Index("ix_data_tables_updated_at", "updated_at"),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # Owner (project tables are owned by the project owner)
    owner_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Non-NULL = project table (deleted with the project). A user table has
    # neither project_id nor autoproject_id.
    project_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
        default=None,
    )

    # Non-NULL = AutoProject table (deleted with the AutoProject); never set
    # together with project_id (enforced in db/table_store.py).
    autoproject_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        sa.ForeignKey("autoprojects.id", ondelete="CASCADE"),
        nullable=True,
        default=None,
    )

    # 1..200 chars, 0..500 chars (enforced in db/table_store.py)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )

    # "private" | "public" (chat/tables/constants.py TABLE_MODES). Project
    # and AutoProject tables copy the immutable ``public`` flag of their
    # project or AutoProject at creation; user tables (neither id) are
    # always "private".
    mode: Mapped[str] = mapped_column(String(16), nullable=False)

    # Ordered column list (DB column ``schema``; the attribute is renamed so
    # it never reads as a SQL schema name). ``schema_version`` is bumped on
    # every schema change and is the concurrency token for schema edits.
    # In-place mutation of the list is NOT tracked by the ORM (plain JSON,
    # no MutableList): always assign a new list.
    table_schema: Mapped[list] = mapped_column("schema", JSON, nullable=False)
    schema_version: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=1, server_default="1"
    )

    # Cached row count of table.db, maintained on every row write.
    row_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )

    # Owner's switch, as docs.require_approval.
    require_approval: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )

    # "conversation:<id>" | "ui:<user_id>" | "action_request:<id>" |
    # "revert:<change_id>"
    last_write_source: Mapped[Optional[str]] = mapped_column(
        String(80), nullable=True, default=None
    )

    # Timestamps; updated_at doubles as the metadata concurrency token.
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class DataTableShare(Base):
    """A read or write grant on a Quest Table to one user, or to everyone.

    ``user_id`` NULL means everyone on the install; the partial unique
    index plus db/table_store.py keep at most one everyone row per table
    (same rule as :class:`DocShare`). Cascade-deletes with the table or the
    recipient user.
    """

    __tablename__ = "data_table_shares"
    __table_args__ = (
        sa.Index(
            "ix_data_table_shares_table_id_user_id", "table_id", "user_id",
            unique=True,
        ),
        sa.Index("ix_data_table_shares_user_id", "user_id"),
        # At most one "everyone" (user_id IS NULL) row per table; SQLite
        # treats NULLs as distinct in the composite unique index above.
        sa.Index(
            "ix_data_table_shares_everyone", "table_id", unique=True,
            sqlite_where=sa.text("user_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    table_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("data_tables.id", ondelete="CASCADE"),
        nullable=False,
    )

    # NULL = everyone on the install
    user_id: Mapped[Optional[int]] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
    )

    # "read" | "write" (chat/tables/constants.py TABLE_SHARE_PERMISSIONS)
    permission: Mapped[str] = mapped_column(String(8), nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class UserSkillAutoload(Base):
    """Junction table tracking which skills a user has auto-loaded.

    Auto-loaded skills are automatically included in every conversation.
    """

    __tablename__ = "user_skill_autoloads"
    __table_args__ = (
        sa.Index("ix_user_skill_autoloads_user_id", "user_id"),
        sa.Index("ix_user_skill_autoloads_skill_id", "skill_id"),
        sa.Index("ix_user_skill_autoloads_user_id_skill_id", "user_id", "skill_id", unique=True),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # The user who auto-loaded the skill (FK to users.id with CASCADE)
    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # The auto-loaded skill (FK to skills.id with CASCADE)
    skill_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("skills.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class ProjectSkillAutoload(Base):
    """Junction table tracking which skills a project has auto-loaded.

    Project auto-loaded skills are automatically included in every
    conversation within that project, in addition to user auto-loads.
    """

    __tablename__ = "project_skill_autoloads"
    __table_args__ = (
        sa.Index("ix_project_skill_autoloads_project_id", "project_id"),
        sa.Index("ix_project_skill_autoloads_skill_id", "skill_id"),
        sa.Index("ix_project_skill_autoloads_project_id_skill_id", "project_id", "skill_id", unique=True),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # The project (FK to projects.id with CASCADE)
    project_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )

    # The auto-loaded skill (FK to skills.id with CASCADE)
    skill_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("skills.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class RoutineSkillAutoload(Base):
    """Junction table tracking which skills a routine has auto-loaded.

    Routine auto-loaded skills are automatically included in every
    conversation created by that routine (manual play or scheduled run),
    in addition to user and project auto-loads.
    """

    __tablename__ = "routine_skill_autoloads"
    __table_args__ = (
        sa.Index("ix_routine_skill_autoloads_routine_id", "routine_id"),
        sa.Index("ix_routine_skill_autoloads_skill_id", "skill_id"),
        sa.Index("ix_routine_skill_autoloads_routine_id_skill_id", "routine_id", "skill_id", unique=True),
    )

    # UUID string primary key
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # The routine (FK to routines.id with CASCADE)
    routine_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("routines.id", ondelete="CASCADE"),
        nullable=False,
    )

    # The auto-loaded skill (FK to skills.id with CASCADE)
    skill_id: Mapped[str] = mapped_column(
        String(36),
        sa.ForeignKey("skills.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )


class ToolWaitHandle(Base):
    """A durable handle for a tool that is awaiting human resolution.

    Tools that need user input (e.g. create_action_request's approve/deny
    or send_slack_reply_and_get_response's user-reply wait) insert a row
    here and either suspend directly or return its id to the model so it
    can call ``wait_for_handles``. The row is the source of truth --
    in-process futures are only fast-path wake-up signals, so the same
    conversation can resume across a server restart.
    """

    __tablename__ = "tool_wait_handles"
    __table_args__ = (
        sa.Index("ix_tool_wait_handles_user_id", "user_id"),
        sa.Index("ix_tool_wait_handles_conversation_id", "conversation_id"),
        sa.Index("ix_tool_wait_handles_user_id_status", "user_id", "status"),
        sa.Index("ix_tool_wait_handles_tool_id", "tool_id"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    user_id: Mapped[int] = mapped_column(
        sa.Integer,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # No FK on conversation_id so analytics/audit rows survive deletion of
    # the conversation, mirroring action_requests.
    conversation_id: Mapped[str] = mapped_column(String(36), nullable=False)

    kind: Mapped[str] = mapped_column(String(50), nullable=False)

    # The LLM tool_use id of the tool call that registered this handle. The
    # dispatch resume bucket walks dangling tool_uses by this id and
    # closes them with the row's response.
    tool_id: Mapped[str] = mapped_column(String(64), nullable=False)

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=ToolWaitHandleStatus.PENDING,
        server_default=ToolWaitHandleStatus.PENDING.value,
    )

    payload: Mapped[dict] = mapped_column(JSON, nullable=False)

    response: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, default=None)

    # Optional discriminator + id pointing at a related entity (e.g. the
    # memory created when the user accepted, or an action_request wrapped
    # by this handle). Both are nullable; populated on resolve.
    correlation_kind: Mapped[Optional[str]] = mapped_column(
        String(50), nullable=True, default=None
    )
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, default=None
    )

    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )


class UserSubagentRunStatus(StrEnum):
    """Lifecycle status of a cross-user subagent run."""
    # Launched; the subagent conversation loop is (or will be) running.
    RUNNING = "running"
    # The subagent proposed a return call; awaiting the target user's
    # approve / revise / deny on the subagent_return card.
    AWAITING_RETURN = "awaiting_return"
    # Target user approved the return; response + files delivered to the
    # caller conversation.
    RETURNED = "returned"
    # Target user hard-denied the return call; the run ended without
    # delivering a response.
    DENIED = "denied"
    # The run failed (exception, or the model ended without a return call
    # despite nudging).
    FAILED = "failed"


class UserSubagentRun(Base):
    """A cross-user subagent run created by a run_user_subagent action request.

    Links the caller's conversation (where the approved action request
    originated and where the caller-side ``user_subagent`` wait handle
    lives) to the subagent conversation created in the target user's
    account. The row is the durable source of truth for the run's
    lifecycle; chat/user_subagent.py drives the transitions.
    """

    __tablename__ = "user_subagent_runs"
    __table_args__ = (
        sa.Index(
            "ix_user_subagent_runs_subagent_conversation_id",
            "subagent_conversation_id",
        ),
        # Cost-attribution rollups query "all runs launched from
        # conversation C" (join llm_calls_* on subagent_conversation_id),
        # so the caller conversation is indexed too.
        sa.Index(
            "ix_user_subagent_runs_caller_conversation_id",
            "caller_conversation_id",
        ),
        sa.Index("ix_user_subagent_runs_caller_user_id", "caller_user_id"),
        sa.Index("ix_user_subagent_runs_target_user_id", "target_user_id"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )

    # Plain integers with no FK, mirroring the llm_calls_* analytics
    # tables: run rows are the cost-attribution linkage between a caller
    # conversation and its subagent conversation's llm_calls_* rows, and
    # must survive deletion of either user just like the call rows do.
    caller_user_id: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    target_user_id: Mapped[int] = mapped_column(sa.Integer, nullable=False)

    # No FK on conversation ids so run rows survive conversation deletion,
    # mirroring action_requests / tool_wait_handles.
    caller_conversation_id: Mapped[str] = mapped_column(
        String(36), nullable=False
    )
    subagent_conversation_id: Mapped[str] = mapped_column(
        String(36), nullable=False
    )

    # The caller-side wait handle (kind "user_subagent") resolved when the
    # target user approves or denies the subagent's return call.
    wait_handle_id: Mapped[str] = mapped_column(String(36), nullable=False)

    # The exact prompt the caller approved (also seeded as the subagent
    # conversation's first user message).
    prompt: Mapped[str] = mapped_column(Text, nullable=False)

    # Skill ids autoloaded into the subagent's system prompt (validated
    # against the target user's visibility at proposal and execute time).
    skill_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=UserSubagentRunStatus.RUNNING,
        server_default=UserSubagentRunStatus.RUNNING.value,
    )

    # Human-readable failure detail when status is "failed".
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, default=None
    )
