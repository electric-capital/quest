"""The user_messages ledger write path (analytics/ledger.py), transcript
reader / filter (chat/storage.py), chat_history.json backfill
(analytics/backfill.py), grouped report queries (analytics/reports.py),
and System Reports endpoint integration (chat/routes/admin.py)."""

import asyncio
import json
import uuid
from datetime import datetime, timezone

import pytest

from analytics import ledger as ledger_mod
from analytics import store as store_mod
from analytics.backfill import (
    SKILL_READS_BACKFILL,
    TOOL_CALLS_BACKFILL,
    USER_MESSAGES_BACKFILL,
    backfill_user_messages,
    is_backfill_done,
)
from analytics.ledger import (
    USER_MESSAGE_CHANNELS,
    USER_MESSAGE_SOURCES,
    Ledger,
    record_user_message,
)
from analytics.reports import (
    query_daily_user_messages,
    query_user_message_counts_by_conversation,
    query_user_message_counts_by_user,
)
from analytics.store import AnalyticsStore


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def mem_store():
    store = AnalyticsStore(":memory:").open()
    yield store
    store.close()


@pytest.fixture()
def installed_ledger(mem_store, monkeypatch):
    ledger = Ledger(mem_store)
    monkeypatch.setattr(ledger_mod, "_current", ledger)
    return ledger


COLS = "conversation_id, user_id, channel, source, project_id, routine_id, autoproject_id"


def _rows(store, cols=COLS, order="created_at, conversation_id"):
    with store.cursor() as cur:
        return cur.execute(f"SELECT {cols} FROM user_messages ORDER BY {order}").fetchall()


# ---------------------------------------------------------------------------
# Ledger write path
# ---------------------------------------------------------------------------

def test_record_and_flush_writes_one_row_per_message(mem_store):
    ledger = Ledger(mem_store)
    ledger.record_user_message(
        conversation_id="c1", user_id=7, channel="web", project_id="p1",
        created_at=datetime(2026, 3, 1, 10, 0),
    )
    ledger.record_user_message(
        conversation_id="c2", user_id=7, channel="slack",
        created_at=datetime(2026, 3, 1, 10, 1),
    )
    ledger.record_user_message(
        conversation_id="c3", user_id=8, channel="autoproject", autoproject_id="ap1",
        created_at=datetime(2026, 3, 1, 10, 2),
    )
    ledger.record_user_message(
        conversation_id="c4", user_id=8, channel="web", project_id="p1", routine_id="r1",
        created_at=datetime(2026, 3, 1, 10, 3),
    )
    assert ledger.pending == 4
    assert ledger.flush() == 4
    assert _rows(mem_store) == [
        ("c1", 7, "web", "live", "p1", None, None),
        ("c2", 7, "slack", "live", None, None, None),
        ("c3", 8, "autoproject", "live", None, None, "ap1"),
        ("c4", 8, "web", "live", "p1", "r1", None),
    ]
    stamps = _rows(mem_store, "created_at")
    assert all(isinstance(s[0], datetime) and s[0].tzinfo is None for s in stamps)


def test_record_rejects_bad_calls(mem_store):
    ledger = Ledger(mem_store)
    with pytest.raises(ValueError, match="unknown user message channel"):
        ledger.record_user_message(conversation_id="c", user_id=1, channel="email")
    with pytest.raises(ValueError, match="unknown user message source"):
        ledger.record_user_message(
            conversation_id="c", user_id=1, channel="web", source="disk",
        )
    with pytest.raises(ValueError):
        ledger.record_user_message(conversation_id="", user_id=1, channel="web")
    with pytest.raises(ValueError):
        ledger.record_user_message(conversation_id="c", user_id=None, channel="web")
    assert ledger.pending == 0


def test_every_discriminator_is_a_plain_string_the_schema_accepts(mem_store):
    ledger = Ledger(mem_store)
    for channel in USER_MESSAGE_CHANNELS:
        for source in USER_MESSAGE_SOURCES:
            ledger.record_user_message(
                conversation_id="c", user_id=1, channel=channel, source=source,
            )
    assert ledger.flush() == len(USER_MESSAGE_CHANNELS) * len(USER_MESSAGE_SOURCES)


def test_module_helper_is_inert_without_a_ledger_and_never_raises(
    installed_ledger, mem_store, monkeypatch, caplog,
):
    record_user_message(conversation_id="c1", user_id=3, channel="web")
    installed_ledger.flush()
    assert len(_rows(mem_store)) == 1

    record_user_message(conversation_id="c1", user_id=3, channel="bogus")
    assert installed_ledger.pending == 0
    assert "failed to record user message" in caplog.text

    record_user_message(conversation_id=None, user_id=3, channel="web")
    record_user_message(conversation_id="c1", user_id=None, channel="web")
    assert installed_ledger.pending == 0

    monkeypatch.setattr(ledger_mod, "_current", None)
    record_user_message(conversation_id="c1", user_id=3, channel="web")


# ---------------------------------------------------------------------------
# Transcript reader and human-message filter
# ---------------------------------------------------------------------------

@pytest.fixture()
def conv_dirs(monkeypatch, tmp_path):
    from chat.storage import ChatStorage
    dirs = {}
    monkeypatch.setattr(
        ChatStorage, "get_conversation_dir",
        staticmethod(lambda cid: dirs.setdefault(cid, tmp_path / cid)),
    )
    return dirs


def _write_history(conv_dir, messages, **top_level):
    conv_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": conv_dir.name, "user_id": 1, "created_at": "2026-01-01T00:00:00Z",
        "messages": messages, **top_level,
    }
    (conv_dir / "chat_history.json").write_text(json.dumps(payload))


def test_transcript_reader_and_filter_distinguish_human_vs_automated(conv_dirs, tmp_path):
    from chat.storage import ChatStorage

    # Regular web chat: counts plain user messages, skips assistant/tool/system.
    _write_history(tmp_path / "web", [
        {"role": "user", "content": "hello", "timestamp": "2026-03-01T10:00:00Z"},
        {"type": "tool_use", "role": "assistant", "tool_name": "x", "timestamp": "2026-03-01T10:00:01Z"},
        {"role": "assistant", "content": "hi", "timestamp": "2026-03-01T10:00:02Z"},
        {"role": "user", "content": "follow up", "timestamp": "2026-03-02T11:00:00Z"},
        {"type": "stats", "stats": {}},
    ])
    t = ChatStorage.read_transcript_user_messages("web")
    assert ChatStorage.filter_human_user_messages(t) == (
        "web", ["2026-03-01T10:00:00Z", "2026-03-02T11:00:00Z"], None, None,
    )
    assert ChatStorage.count_transcript_user_messages("web") == 2
    assert ChatStorage.count_transcript_user_messages(
        "web", start_day="2026-03-02", end_day="2026-03-02",
    ) == 1

    # Routine conversation: first user message is the canned prompt (skipped);
    # later user messages are human follow-ups (kept). Works even if the
    # routine was deleted from SQLite because chat_history.json keeps routine_id.
    _write_history(tmp_path / "routine", [
        {"role": "user", "content": "canned routine prompt", "timestamp": "2026-03-01T08:00:00Z"},
        {"role": "system", "type": "routine_nudge", "content": "nudge", "timestamp": "2026-03-01T08:01:00Z"},
        {"role": "assistant", "content": "done", "timestamp": "2026-03-01T08:02:00Z"},
        {"role": "user", "content": "human follow up", "timestamp": "2026-03-01T09:00:00Z"},
    ], routine_id="rtn-deleted")
    t_rtn = ChatStorage.read_transcript_user_messages("routine")
    assert ChatStorage.filter_human_user_messages(t_rtn) == (
        "web", ["2026-03-01T09:00:00Z"], "rtn-deleted", None,
    )
    assert ChatStorage.count_transcript_user_messages("routine") == 1

    # Routine with only the kickoff prompt: 0 human messages.
    _write_history(tmp_path / "routine_only", [
        {"role": "user", "content": "canned", "timestamp": "2026-03-01T08:00:00Z"},
    ], routine_id="rtn-1")
    assert ChatStorage.count_transcript_user_messages("routine_only") == 0

    # Slack conversation: all user messages kept under channel="slack".
    _write_history(tmp_path / "slack", [
        {"role": "user", "content": "dm 1", "timestamp": "2026-03-01T10:00:00Z"},
        {"role": "user", "content": "thread reply", "timestamp": "2026-03-01T10:05:00Z"},
    ], origin="slack")
    assert ChatStorage.filter_human_user_messages(
        ChatStorage.read_transcript_user_messages("slack")
    ) == ("slack", ["2026-03-01T10:00:00Z", "2026-03-01T10:05:00Z"], None, None)

    # AutoProject run: its prompt counts under channel="autoproject".
    _write_history(tmp_path / "ap", [
        {"role": "user", "content": "run prompt", "timestamp": "2026-03-01T12:00:00Z"},
    ], origin="autoproject", autoproject_id="ap-1")
    assert ChatStorage.filter_human_user_messages(
        ChatStorage.read_transcript_user_messages("ap")
    ) == ("autoproject", ["2026-03-01T12:00:00Z"], None, "ap-1")

    # Inference API and cross-user subagent conversations: 0 human messages.
    for origin in ("inference_api", "user_subagent"):
        _write_history(tmp_path / origin, [
            {"role": "user", "content": "prompt", "timestamp": "2026-03-01T10:00:00Z"},
            {"role": "user", "content": "nudge", "timestamp": "2026-03-01T10:01:00Z"},
        ], origin=origin)
        assert ChatStorage.count_transcript_user_messages(origin) == 0

    # Missing or corrupt file: safe empty result.
    assert ChatStorage.read_transcript_user_messages("missing") is None
    assert ChatStorage.count_transcript_user_messages("missing") == 0
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "chat_history.json").write_text("{not json")
    assert ChatStorage.read_transcript_user_messages("bad") is None


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------

def _conv(
    cid, user_id, created, *, project_id=None, routine_id=None,
    autoproject_id=None, origin=None,
):
    return {
        "id": cid, "user_id": user_id, "project_id": project_id,
        "routine_id": routine_id, "autoproject_id": autoproject_id,
        "origin": origin, "created_at": created,
    }


def test_backfill_imports_human_messages_once_and_honours_cutoff(mem_store):
    transcripts = {
        "c_web": {
            "origin": None, "routine_id": None, "autoproject_id": None,
            "timestamps": [
                "2026-03-01T10:00:00Z",
                None,                     # falls back to created_at
                "2026-09-01T00:00:00Z",   # at/after cutoff -> skipped
            ],
        },
        "c_slack": {
            "origin": "slack", "routine_id": None, "autoproject_id": None,
            "timestamps": ["2026-03-02T12:00:00Z"],
        },
        "c_ap": {
            "origin": "autoproject", "routine_id": None, "autoproject_id": "ap-1",
            "timestamps": ["2026-03-03T12:00:00Z"],
        },
        "c_routine": {
            "origin": None, "routine_id": "r-1", "autoproject_id": None,
            "timestamps": [
                "2026-03-04T08:00:00Z",   # routine kickoff -> skipped
                "2026-03-04T09:00:00Z",   # human follow-up -> kept
            ],
        },
        "c_inf": {
            "origin": "inference_api", "routine_id": None, "autoproject_id": None,
            "timestamps": ["2026-03-05T08:00:00Z"],
        },
        "c_sub": {
            "origin": "user_subagent", "routine_id": None, "autoproject_id": None,
            "timestamps": ["2026-03-05T09:00:00Z"],
        },
    }
    convs = [
        _conv("c_web", 1, datetime(2026, 3, 1, 9, 0), project_id="p-1"),
        _conv("c_slack", 1, datetime(2026, 3, 2, 12, 0), origin="slack"),
        _conv("c_ap", 2, datetime(2026, 3, 3, 12, 0), origin="autoproject", autoproject_id="ap-1"),
        _conv("c_routine", 2, datetime(2026, 3, 4, 8, 0), project_id="p-2", routine_id="r-1"),
        _conv("c_inf", 1, datetime(2026, 3, 5, 8, 0), origin="inference_api"),
        _conv("c_sub", 2, datetime(2026, 3, 5, 9, 0), origin="user_subagent"),
    ]
    written = backfill_user_messages(
        mem_store, convs, lambda cid: transcripts.get(cid), cutoff=datetime(2026, 6, 1),
    )
    assert written == 5
    assert _rows(mem_store, COLS + ", created_at", "created_at, conversation_id") == [
        ("c_web", 1, "web", "backfill", "p-1", None, None, datetime(2026, 3, 1, 9, 0)),
        ("c_web", 1, "web", "backfill", "p-1", None, None, datetime(2026, 3, 1, 10, 0)),
        ("c_slack", 1, "slack", "backfill", None, None, None, datetime(2026, 3, 2, 12, 0)),
        ("c_ap", 2, "autoproject", "backfill", None, None, "ap-1", datetime(2026, 3, 3, 12, 0)),
        ("c_routine", 2, "web", "backfill", "p-2", "r-1", None, datetime(2026, 3, 4, 9, 0)),
    ]
    with mem_store.cursor() as cur:
        assert is_backfill_done(cur, USER_MESSAGES_BACKFILL)
        assert cur.execute(
            "SELECT row_count FROM _backfills WHERE name = ?", [USER_MESSAGES_BACKFILL],
        ).fetchone() == (5,)
    # Second run is a no-op because the marker is present.
    assert backfill_user_messages(mem_store, convs, lambda cid: transcripts.get(cid)) is None
    assert len(_rows(mem_store)) == 5


def test_backfill_failure_leaves_no_rows_and_no_marker(mem_store):
    def boom(cid):
        if cid == "c2":
            raise OSError("disk")
        return {"origin": None, "routine_id": None, "autoproject_id": None,
                "timestamps": ["2026-01-01T00:00:00Z"]}
    convs = [_conv("c1", 1, datetime(2026, 1, 1)), _conv("c2", 1, datetime(2026, 1, 2))]
    with pytest.raises(OSError):
        backfill_user_messages(mem_store, convs, boom)
    assert _rows(mem_store) == []
    with mem_store.cursor() as cur:
        assert not is_backfill_done(cur, USER_MESSAGES_BACKFILL)


def test_run_backfills_populates_user_messages_end_to_end(
    isolated_db, mem_store, conv_dirs, tmp_path, monkeypatch,
):
    from analytics.backfill import run_backfills
    from db.conversation_store import create_conversation
    from db.models import User

    monkeypatch.setattr(store_mod, "_current", mem_store)

    async def _seed():
        async with isolated_db.AsyncSessionLocal() as db:
            u = User(email="a@example.com", api_key="k", name="A")
            db.add(u)
            await db.commit()
            await db.refresh(u)
        await create_conversation(u.id, "conv-web", datetime(2026, 2, 1, tzinfo=timezone.utc))
        await create_conversation(
            u.id, "conv-inf", datetime(2026, 2, 2, tzinfo=timezone.utc), origin="inference_api",
        )
        return u.id

    uid = _run(_seed())
    _write_history(tmp_path / "conv-web", [
        {"role": "user", "content": "hi", "timestamp": "2026-02-01T10:00:00Z"},
        {"role": "assistant", "content": "hello", "timestamp": "2026-02-01T10:00:05Z"},
        {"role": "user", "content": "second", "timestamp": "2026-02-01T10:05:00Z"},
    ])
    _write_history(tmp_path / "conv-inf", [
        {"role": "user", "content": "api prompt", "timestamp": "2026-02-02T10:00:00Z"},
    ], origin="inference_api")

    _run(run_backfills())
    assert _rows(mem_store, "conversation_id, user_id, channel, source, created_at") == [
        ("conv-web", uid, "web", "backfill", datetime(2026, 2, 1, 10, 0)),
        ("conv-web", uid, "web", "backfill", datetime(2026, 2, 1, 10, 5)),
    ]
    with mem_store.cursor() as cur:
        assert is_backfill_done(cur, SKILL_READS_BACKFILL)
        assert is_backfill_done(cur, TOOL_CALLS_BACKFILL)
        assert is_backfill_done(cur, USER_MESSAGES_BACKFILL)


# ---------------------------------------------------------------------------
# Report queries
# ---------------------------------------------------------------------------

def test_user_message_report_queries(mem_store):
    ledger = Ledger(mem_store)
    ledger.record_user_message(
        conversation_id="c1", user_id=1, channel="web", project_id="p1",
        created_at=datetime(2026, 4, 1, 10, 0),
    )
    ledger.record_user_message(
        conversation_id="c1", user_id=1, channel="web",
        created_at=datetime(2026, 4, 1, 11, 0),
    )
    ledger.record_user_message(
        conversation_id="c2", user_id=1, channel="slack",
        created_at=datetime(2026, 4, 2, 9, 0),
    )
    ledger.record_user_message(
        conversation_id="c4", user_id=1, channel="web", project_id="p1", routine_id="r1",
        created_at=datetime(2026, 4, 2, 10, 0),
    )
    ledger.record_user_message(
        conversation_id="c3", user_id=2, channel="autoproject", autoproject_id="ap1",
        created_at=datetime(2026, 4, 2, 15, 0),
    )
    ledger.flush()

    with mem_store.cursor() as cur:
        daily = {r["day"]: r for r in query_daily_user_messages(cur)}
        assert daily == {
            "2026-04-01": {
                "day": "2026-04-01", "message_count": 2,
                "web_count": 2, "slack_count": 0, "autoproject_count": 0,
            },
            "2026-04-02": {
                "day": "2026-04-02", "message_count": 3,
                "web_count": 1, "slack_count": 1, "autoproject_count": 1,
            },
        }
        # Half-open window [2026-04-02, 2026-04-03) excludes April 1.
        by_user = query_user_message_counts_by_user(
            cur,
            start_dt=datetime(2026, 4, 2, tzinfo=timezone.utc),
            end_dt=datetime(2026, 4, 3, tzinfo=timezone.utc),
        )
        assert by_user == {
            1: {"count": 2, "web": 1, "slack": 1, "autoproject": 0, "project": 1},
            2: {"count": 1, "web": 0, "slack": 0, "autoproject": 1, "project": 0},
        }
        assert query_user_message_counts_by_conversation(cur, ["c1", "c3", "missing"]) == {
            "c1": 2, "c3": 1,
        }
        assert query_user_message_counts_by_conversation(cur, []) == {}


# ---------------------------------------------------------------------------
# Admin System Reports endpoints integration
# ---------------------------------------------------------------------------

ADMIN = {"id": 1, "email": "admin@example.com"}


def test_admin_reports_thread_user_message_counts(isolated_db, mem_store, monkeypatch):
    """End-to-end check across Usage, Users, Latest/Top Conversations, and Projects."""
    import chat.routes.admin as admin_mod
    import db.conversation_store as conv_store
    import db.llm_call_store as llm_store
    import db.project_store as project_store
    import db.user_store as user_store

    monkeypatch.setattr(store_mod, "_current", mem_store)

    alice = _run(user_store.create_user("alice@example.com", "Alice", "key-a"))
    bob = _run(user_store.create_user("bob@example.com", "Bob", "key-b"))
    proj = _run(project_store.create_project(alice["id"], "Alpha"))

    conv_proj = str(uuid.uuid4())
    conv_deleted = str(uuid.uuid4())
    _run(conv_store.create_conversation(
        alice["id"], conv_proj, datetime(2026, 5, 1, tzinfo=timezone.utc),
        project_id=proj["id"],
    ))
    _run(conv_store.update_last_message_at(conv_proj, datetime(2026, 5, 2, 12, 0, tzinfo=timezone.utc)))

    # Record LLM calls for both surviving and deleted conversations.
    for cid, uid in ((conv_proj, alice["id"]), (conv_deleted, bob["id"])):
        _run(llm_store.record_api_call(
            conversation_id=cid, user_id=uid, model="claude-opus-4-8",
            call_type=isolated_db.models.ApiCallType.TOP_LEVEL,
            input_tokens=100, output_tokens=500, duration_ms=10,
            provider="anthropic",
            raw_usage={
                "input_tokens": 100, "output_tokens": 500,
                "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            },
        ))

    ledger = Ledger(mem_store)
    ledger.record_user_message(
        conversation_id=conv_proj, user_id=alice["id"], channel="web",
        project_id=proj["id"], created_at=datetime(2026, 5, 1, 10, 0),
    )
    ledger.record_user_message(
        conversation_id=conv_proj, user_id=alice["id"], channel="web",
        project_id=proj["id"], created_at=datetime(2026, 5, 2, 10, 0),
    )
    ledger.record_user_message(
        conversation_id=conv_deleted, user_id=bob["id"], channel="slack",
        created_at=datetime(2026, 5, 2, 11, 0),
    )
    ledger.flush()
    with mem_store.cursor() as cur:
        cur.execute(
            "INSERT INTO _backfills (name, completed_at, row_count) VALUES (?, ?, ?)",
            [USER_MESSAGES_BACKFILL, datetime(2026, 5, 2, 12, 0), 3],
        )

    # 1. Total Usage
    usage = _run(admin_mod.admin_usage_report(user=ADMIN))
    assert usage["lifetime"]["user_messages"] == 3
    assert usage["user_messages_backfill"]["row_count"] == 3

    # 2. Users report (includes deleted conversation's Slack message for Bob)
    users = {
        r["user_id"]: r
        for r in _run(admin_mod.admin_user_report(
            start="2026-05-01", end="2026-05-02", user=ADMIN,
        ))["users"]
    }
    assert users[alice["id"]]["user_message_count"] == 2
    assert users[alice["id"]]["project_user_message_count"] == 2
    assert users[alice["id"]]["autoproject_user_message_count"] == 0
    assert users[alice["id"]]["user_message_channels"] == {"web": 2, "slack": 0, "autoproject": 0}
    assert users[bob["id"]]["user_message_count"] == 1
    assert users[bob["id"]]["project_user_message_count"] == 0
    assert users[bob["id"]]["autoproject_user_message_count"] == 0
    assert users[bob["id"]]["user_message_channels"] == {"web": 0, "slack": 1, "autoproject": 0}

    # Range clipping on Users report excludes May 1 for Alice.
    users_day2 = {
        r["user_id"]: r
        for r in _run(admin_mod.admin_user_report(
            start="2026-05-02", end="2026-05-02", user=ADMIN,
        ))["users"]
    }
    assert users_day2[alice["id"]]["user_message_count"] == 1

    # 3. Latest Conversations
    latest = _run(admin_mod.admin_latest_active_conversations(limit=20, user=ADMIN))["conversations"]
    assert latest[0]["id"] == conv_proj
    assert latest[0]["user_message_count"] == 2

    # 4. Top Conversations (deleted conversation retains its ledger count!)
    top = {
        r["id"]: r
        for r in _run(admin_mod.admin_most_expensive_conversations(limit=30, user=ADMIN))["conversations"]
    }
    assert top[conv_proj]["user_message_count"] == 2
    assert top[conv_deleted]["user_message_count"] == 1

    # 5. Projects
    projects = _run(admin_mod.admin_latest_active_projects(limit=20, user=ADMIN))["projects"]
    assert projects[0]["id"] == proj["id"]
    assert projects[0]["user_message_count"] == 2

    # Degraded mode (analytics store closed): Total Usage returns None cleanly.
    monkeypatch.setattr(store_mod, "_current", None)
    degraded_usage = _run(admin_mod.admin_usage_report(user=ADMIN))
    assert degraded_usage["lifetime"]["user_messages"] is None
    assert degraded_usage["user_messages_backfill"] is None


def test_admin_user_report_project_and_autoproject_breakouts(
    isolated_db, mem_store, tmp_path, monkeypatch,
):
    """End-to-end check of project and AutoProject breakouts in the Users
    report (convos, messages, cost), including routine exclusion and degraded
    transcript-fallback mode."""
    import chat.routes.admin as admin_mod
    import chat.storage as storage_mod
    from config import paths
    import db.autoproject_store as ap_store
    import db.conversation_store as conv_store
    import db.llm_call_store as llm_store
    import db.project_store as project_store
    import db.routine_store as routine_store
    import db.user_store as user_store

    chats_dir = tmp_path / "chats"
    chats_dir.mkdir()
    monkeypatch.setattr(paths, "CHATS_DIR", chats_dir)
    monkeypatch.setattr(storage_mod, "CHATS_DIR", chats_dir)
    monkeypatch.setattr(store_mod, "_current", mem_store)

    alice = _run(user_store.create_user("alice@example.com", "Alice", "key-a"))
    proj = _run(project_store.create_project(alice["id"], "Research"))
    routine = _run(routine_store.create_routine(alice["id"], proj["id"], "Daily", "run"))
    ap = _run(ap_store.create_autoproject(alice["id"], title="Tracker"))

    t0 = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)
    conv_plain = str(uuid.uuid4())
    conv_proj = str(uuid.uuid4())
    conv_routine = str(uuid.uuid4())
    conv_ap = str(uuid.uuid4())

    _run(conv_store.create_conversation(alice["id"], conv_plain, t0))
    _run(conv_store.create_conversation(alice["id"], conv_proj, t0, project_id=proj["id"]))
    _run(conv_store.create_conversation(
        alice["id"], conv_routine, t0, project_id=proj["id"], routine_id=routine["id"],
    ))
    _run(conv_store.create_conversation(
        alice["id"], conv_ap, t0, autoproject_id=ap["id"], origin="autoproject",
    ))

    # Write minimal transcripts so degraded mode (store is None) also counts them.
    for cid, meta, msg_count in (
        (conv_plain, {}, 1),
        (conv_proj, {}, 2),
        # Routine: 1st message is canned kickoff (dropped), 2nd is human follow-up (kept).
        (conv_routine, {"routine_id": routine["id"]}, 2),
        (conv_ap, {"origin": "autoproject", "autoproject_id": ap["id"]}, 1),
    ):
        d = chats_dir / cid
        d.mkdir()
        (d / "chat_history.json").write_text(json.dumps({
            **meta,
            "messages": [
                {"role": "user", "content": f"m{i}", "timestamp": "2026-06-10T12:00:00Z"}
                for i in range(msg_count)
            ],
        }))

    # Record distinct output token counts per conversation so each split's cost is distinct.
    for cid, out_toks in (
        (conv_plain, 1_000),
        (conv_proj, 2_000),
        (conv_ap, 4_000),
        (conv_routine, 8_000),
    ):
        row = _run(llm_store.record_api_call(
            conversation_id=cid, user_id=alice["id"], model="claude-opus-4-8",
            call_type=isolated_db.models.ApiCallType.TOP_LEVEL,
            input_tokens=100, output_tokens=out_toks, duration_ms=10,
            provider="anthropic",
            raw_usage={
                "input_tokens": 100, "output_tokens": out_toks,
                "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            },
        ))
        async def _backdate(row_id=row["id"]):
            from sqlalchemy import update
            async with llm_store.AsyncSessionLocal() as db:
                await db.execute(
                    update(isolated_db.models.LlmCallAnthropic)
                    .where(isolated_db.models.LlmCallAnthropic.id == row_id)
                    .values(created_at=t0)
                )
                await db.commit()
        _run(_backdate())

    ledger = Ledger(mem_store)
    ledger.record_user_message(conversation_id=conv_plain, user_id=alice["id"], channel="web", created_at=t0)
    ledger.record_user_message(conversation_id=conv_proj, user_id=alice["id"], channel="web", project_id=proj["id"], created_at=t0)
    ledger.record_user_message(conversation_id=conv_proj, user_id=alice["id"], channel="web", project_id=proj["id"], created_at=t0)
    # Human follow-up inside the routine conversation (which belongs to proj).
    ledger.record_user_message(
        conversation_id=conv_routine, user_id=alice["id"], channel="web",
        project_id=proj["id"], routine_id=routine["id"], created_at=t0,
    )
    ledger.record_user_message(
        conversation_id=conv_ap, user_id=alice["id"], channel="autoproject",
        autoproject_id=ap["id"], created_at=t0,
    )
    ledger.flush()

    def opus_cost(calls, out_toks):
        return round(calls * 100 * 5 / 1_000_000 + out_toks * 25 / 1_000_000, 6)

    for degraded in (False, True):
        if degraded:
            monkeypatch.setattr(store_mod, "_current", None)
        report = _run(admin_mod.admin_user_report(
            start="2026-06-10", end="2026-06-10", user=ADMIN,
        ))
        row = next(r for r in report["users"] if r["user_id"] == alice["id"])
        assert row["conversation_count"] == 3
        assert row["project_conversation_count"] == 1
        assert row["autoproject_conversation_count"] == 1
        assert row["routine_conversation_count"] == 1
        assert row["user_message_count"] == 5
        assert row["project_user_message_count"] == 3
        assert row["autoproject_user_message_count"] == 1
        assert row["cost_excluding_routines_usd"] == pytest.approx(opus_cost(3, 7_000))
        assert row["cost_projects_usd"] == pytest.approx(opus_cost(1, 2_000))
        assert row["cost_projects_source"] == "estimated"
        assert row["cost_autoprojects_usd"] == pytest.approx(opus_cost(1, 4_000))
        assert row["cost_autoprojects_source"] == "estimated"
        assert row["cost_routines_usd"] == pytest.approx(opus_cost(1, 8_000))


# ---------------------------------------------------------------------------
# Live recording sites: Slack Socket Mode & WebSocket send_message
# ---------------------------------------------------------------------------

def test_slack_recording_sites_record_slack_channel(
    isolated_db, installed_ledger, mem_store, tmp_path, monkeypatch,
):
    from unittest.mock import patch
    from chat import slack_socket_mode
    import chat.storage as storage_mod
    from config import paths
    import db.user_store as user_store

    chats_dir = tmp_path / "chats"
    chats_dir.mkdir()
    monkeypatch.setattr(paths, "CHATS_DIR", chats_dir)
    monkeypatch.setattr(storage_mod, "CHATS_DIR", chats_dir)

    user = _run(user_store.create_user("slack@example.com", "Slack", "key-s"))

    async def _noop(*_a, **_kw):
        return None

    # 1. New DM
    with patch.object(slack_socket_mode, "_start_model_run", lambda **_kw: None), \
         patch.object(slack_socket_mode.slack_driven_runtime, "set_typing", side_effect=_noop):
        _run(slack_socket_mode._handle_top_level_dm(
            user=user, channel="D123", ts="1000.001", text="first dm", slack_user_id="U1",
        ))

    # 2. Threaded reply resolving pending handle
    async def _true(*_a, **_kw):
        return True

    with patch.object(slack_socket_mode.slack_driven_runtime, "enqueue_user_reply", side_effect=_true):
        _run(slack_socket_mode._handle_threaded_reply(
            user=user, channel="D123", ts="1000.002", thread_ts="1000.001",
            text="reply while waiting", slack_user_id="U1",
        ))

    # 3. Threaded reply starting a fresh turn
    async def _false(*_a, **_kw):
        return False

    with patch.object(slack_socket_mode.slack_driven_runtime, "enqueue_user_reply", side_effect=_false), \
         patch.object(slack_socket_mode.slack_driven_runtime, "is_run_active", return_value=False), \
         patch.object(slack_socket_mode.slack_driven_runtime, "set_typing", side_effect=_noop), \
         patch.object(slack_socket_mode, "_start_model_run", lambda **_kw: None):
        _run(slack_socket_mode._handle_threaded_reply(
            user=user, channel="D123", ts="1000.003", thread_ts="1000.001",
            text="follow up turn", slack_user_id="U1",
        ))

    installed_ledger.flush()
    rows = _rows(mem_store, "user_id, channel, source")
    assert rows == [
        (user["id"], "slack", "live"),
        (user["id"], "slack", "live"),
        (user["id"], "slack", "live"),
    ]


def test_websocket_send_message_records_human_and_skips_routine_kickoff(
    isolated_db, installed_ledger, mem_store, tmp_path, monkeypatch,
):
    """Web sends record channel='web'; routine opening messages are skipped
    while routine follow-ups ARE recorded."""
    from types import SimpleNamespace
    from chat.realtime import socket as sock_mod
    import chat.storage as storage_mod
    from config import paths
    import db.project_store as project_store
    import db.routine_store as routine_store
    import db.user_store as user_store

    chats_dir = tmp_path / "chats"
    chats_dir.mkdir()
    monkeypatch.setattr(paths, "CHATS_DIR", chats_dir)
    monkeypatch.setattr(storage_mod, "CHATS_DIR", chats_dir)

    user = _run(user_store.create_user("web@example.com", "Web", "key-w"))
    proj = _run(project_store.create_project(user["id"], "P"))
    rtn = _run(routine_store.create_routine(user["id"], proj["id"], "R", "canned prompt"))

    web_conv, _ = _run(storage_mod.ChatStorage.create_conversation(user["id"]))
    rtn_conv, _ = _run(storage_mod.ChatStorage.create_project_conversation(
        user["id"], proj["id"], routine_id=rtn["id"],
    ))

    async def _noop_send(_conn, _payload):
        return None

    async def _noop_run(**_kwargs):
        return None

    monkeypatch.setattr(sock_mod, "_send_to_client", _noop_send)
    monkeypatch.setattr(sock_mod, "_run_send_message", _noop_run)
    monkeypatch.setattr(sock_mod, "check_user_allowed", lambda _email: True)

    def _make_conn():
        return SimpleNamespace(
            user=user, user_id=user["id"],
            websocket=SimpleNamespace(app=None), send_tasks={},
        )

    async def _drive():
        conn = _make_conn()
        # 1. Ordinary web message -> recorded as web
        await sock_mod._handle_send_message(conn, {
            "conversation_id": web_conv, "message": "hello",
        })
        if web_conv in conn.send_tasks:
            await conn.send_tasks[web_conv]

        # 2. Routine first message (one-click kickoff) -> NOT recorded
        await sock_mod._handle_send_message(conn, {
            "conversation_id": rtn_conv, "message": "canned prompt",
        })
        if rtn_conv in conn.send_tasks:
            await conn.send_tasks[rtn_conv]

        # 3. Routine second message (human follow-up) -> recorded as web with routine_id
        await sock_mod._handle_send_message(conn, {
            "conversation_id": rtn_conv, "message": "can you expand on item 2?",
        })
        if rtn_conv in conn.send_tasks:
            await conn.send_tasks[rtn_conv]

    _run(_drive())
    installed_ledger.flush()
    assert _rows(mem_store, "conversation_id, user_id, channel, source, project_id, routine_id") == [
        (web_conv, user["id"], "web", "live", None, None),
        (rtn_conv, user["id"], "web", "live", proj["id"], rtn["id"]),
    ]

