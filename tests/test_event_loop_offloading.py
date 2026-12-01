"""Tests verifying blocking filesystem, SQLite, lock, and OAuth calls run off the event loop.

Covers issue #273:
1. ``ChatStorage.search_conversations`` scans ``chat_history.json`` files in a worker thread.
2. Transcript rewrite / notice-flag async wrappers acquire ``_transcript_file_lock`` in a
   worker thread so contention with threaded appends never stalls the event loop.
3. Conversation GET routes (``chat/routes/conversations.py`` and ``chat/project_routes.py``)
   read ``chat_history.json`` off the event loop.
4. ``auth.google_credentials.get_valid_credentials`` and ``get_valid_service_credentials``
   offload ``creds.refresh(GoogleRequest())`` to a worker thread and coalesce concurrent
   refreshes per ``(email, field)``.
5. ``chat.project_db.project_has_legacy_db_async`` and its async callers run ``sqlite3.connect``
   off the event loop.
6. Project workspace and conversation directory deletion offload ``shutil.rmtree`` off the
   event loop.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

import auth.google_credentials as google_creds_mod
import chat.project_db as project_db_mod
import chat.storage as storage_mod


def _run(coro):
    return asyncio.run(coro)


async def _run_with_heartbeat(coro, *, expected_ticks: int = 2):
    """Run *coro* alongside a ticker coroutine and return ``(result, ticks)``.

    Proves the event loop stayed responsive while *coro* ran blocking work in
    a worker thread.
    """
    ticks = 0
    done = asyncio.Event()

    async def _ticker():
        nonlocal ticks
        while not done.is_set():
            ticks += 1
            await asyncio.sleep(0.005)

    ticker_task = asyncio.create_task(_ticker())
    try:
        result = await coro
    finally:
        done.set()
        await ticker_task
    assert ticks >= expected_ticks, f"event loop stalled (only {ticks} ticks)"
    return result, ticks


# ---------------------------------------------------------------------------
# 1. ChatStorage.search_conversations
# ---------------------------------------------------------------------------


def test_search_conversations_scans_in_worker_thread(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_mod, "CHATS_DIR", tmp_path / "chats", raising=True)
    conv_id = str(uuid.uuid4())
    conv_dir = storage_mod.ChatStorage.get_conversation_dir(conv_id)
    conv_dir.mkdir(parents=True)
    (conv_dir / "chat_history.json").write_text(json.dumps({
        "messages": [
            {"role": "user", "content": "find the needle please", "timestamp": "2026-08-01T00:00:00Z"},
        ],
    }))

    meta_rows = [{
        "id": conv_id,
        "custom_name": "Needle Chat",
        "project_id": None,
        "last_message_at": "2026-08-01T00:00:00Z",
        "archived": False,
        "routine_id": None,
    }]

    real_scan = storage_mod.ChatStorage._scan_conversations_for_query
    scan_threads: list[int] = []

    def _recording_scan(*args, **kwargs):
        scan_threads.append(threading.get_ident())
        time.sleep(0.03)
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(
        storage_mod.ChatStorage,
        "_scan_conversations_for_query",
        staticmethod(_recording_scan),
    )

    async def _go():
        loop_tid = threading.get_ident()
        with patch(
            "db.conversation_store.list_conversations_meta",
            new=AsyncMock(return_value=meta_rows),
        ):
            res, _ = await _run_with_heartbeat(
                storage_mod.ChatStorage.search_conversations(1, "needle"),
            )
        assert res["total_matches"] == 1
        assert res["results"][0]["conversation_id"] == conv_id
        assert scan_threads == [scan_threads[0]]
        assert scan_threads[0] != loop_tid

    _run(_go())


# ---------------------------------------------------------------------------
# 2. Transcript rewrites & notice flags (_transcript_file_lock contention)
# ---------------------------------------------------------------------------


def test_transcript_rewrites_and_flags_run_off_loop_and_survive_lock_contention(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(storage_mod, "CHATS_DIR", tmp_path / "chats", raising=True)
    conv_id = str(uuid.uuid4())
    conv_dir = storage_mod.ChatStorage.get_conversation_dir(conv_id)
    conv_dir.mkdir(parents=True)
    (conv_dir / "chat_history.json").write_text(json.dumps({
        "id": conv_id,
        "messages": [
            {"type": "action_request", "request_id": 42, "status": "open"},
            {"type": "connect_request", "wait_handle_id": "wh-1", "status": "pending"},
            {"type": "autoproject_question", "wait_handle_id": "wh-2", "status": "pending"},
        ],
    }))

    file_lock = storage_mod._transcript_file_lock(conv_id)
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_lock_on_worker():
        with file_lock:
            lock_acquired.set()
            release_lock.wait(timeout=2.0)

    holder = threading.Thread(target=_hold_lock_on_worker, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=1.0)

    async def _go():
        async def _release_soon():
            await asyncio.sleep(0.03)
            release_lock.set()

        releaser = asyncio.create_task(_release_soon())
        try:
            await _run_with_heartbeat(
                asyncio.gather(
                    storage_mod.ChatStorage.update_action_request_message_async(
                        conv_id, 42, "executed", result={"ok": True},
                    ),
                    storage_mod.ChatStorage.update_connect_request_message_async(
                        conv_id, "wh-1", "connected",
                    ),
                    storage_mod.ChatStorage.update_autoproject_question_message_async(
                        conv_id, "wh-2", {"status": "answered", "answer": "yes"},
                    ),
                    storage_mod.ChatStorage.set_conversation_flags_async(
                        conv_id, {"own_workspace": True},
                    ),
                ),
            )
        finally:
            await releaser

    try:
        _run(_go())
    finally:
        release_lock.set()
        holder.join(timeout=2.0)

    data = storage_mod.ChatStorage.get_conversation(conv_id)
    assert data["own_workspace"] is True
    by_type = {m["type"]: m for m in data["messages"]}
    assert by_type["action_request"]["status"] == "executed"
    assert by_type["connect_request"]["status"] == "connected"
    assert by_type["autoproject_question"]["status"] == "answered"
    assert by_type["autoproject_question"]["answer"] == "yes"


def test_resolve_workspace_notice_flags_async_offloads_disk_keeps_session_on_loop(
    tmp_path, monkeypatch,
):
    import chat.gemini_api.conversation as conv_mod
    import chat.gemini_api.session as session_mod

    monkeypatch.setattr(storage_mod, "CHATS_DIR", tmp_path / "chats", raising=True)
    conv_id = str(uuid.uuid4())
    conv_dir = storage_mod.ChatStorage.get_conversation_dir(conv_id)
    conv_dir.mkdir(parents=True)
    chat_data = {
        "id": conv_id,
        "messages": [{"role": "assistant", "content": "prior reply"}],
    }
    (conv_dir / "chat_history.json").write_text(json.dumps(chat_data))

    real_set_flags = storage_mod.ChatStorage.set_conversation_flags
    flag_threads: list[int] = []
    session_threads: list[int] = []

    def _recording_set_flags(*args, **kwargs):
        flag_threads.append(threading.get_ident())
        return real_set_flags(*args, **kwargs)

    def _recording_remove_session(uid, cid):
        session_threads.append(threading.get_ident())
        return True

    monkeypatch.setattr(
        storage_mod.ChatStorage,
        "set_conversation_flags",
        staticmethod(_recording_set_flags),
    )
    monkeypatch.setattr(session_mod, "remove_chat_session", _recording_remove_session)

    async def _go():
        loop_tid = threading.get_ident()
        flags = await conv_mod._resolve_workspace_notice_flags_async(
            1, conv_id, "proj-1", chat_data,
        )
        assert flags == {"own_workspace": True, "legacy_shared_workspace": True}
        assert len(flag_threads) == 1 and flag_threads[0] != loop_tid
        assert session_threads == [loop_tid]

    _run(_go())


# ---------------------------------------------------------------------------
# 3. Conversation GET routes read chat_history.json off the event loop
# ---------------------------------------------------------------------------


def test_conversation_get_routes_read_off_event_loop(isolated_db, tmp_path, monkeypatch):
    import chat.project_routes as project_routes
    import chat.routes.conversations as conv_routes

    monkeypatch.setattr(storage_mod, "CHATS_DIR", tmp_path / "chats", raising=True)
    conv_id = str(uuid.uuid4())
    conv_dir = storage_mod.ChatStorage.get_conversation_dir(conv_id)
    conv_dir.mkdir(parents=True)
    (conv_dir / "chat_history.json").write_text(json.dumps({
        "id": conv_id,
        "messages": [{"role": "user", "content": "hi"}],
    }))

    real_get = storage_mod.ChatStorage.get_conversation
    read_threads: list[int] = []

    def _recording_get(cid):
        read_threads.append(threading.get_ident())
        return real_get(cid)

    monkeypatch.setattr(
        storage_mod.ChatStorage,
        "get_conversation",
        staticmethod(_recording_get),
    )

    meta = {
        "id": conv_id,
        "project_id": "proj-1",
        "custom_name": "Title",
        "auto_title": None,
        "archived": False,
        "last_message_seq": 1,
        "unread_seq": 0,
        "read_seq": 0,
        "origin": "web",
        "flags": [],
    }
    user = {"id": 1, "email": "u@example.com"}

    async def _go():
        loop_tid = threading.get_ident()
        with (
            patch.object(conv_routes, "require_owned_conversation", AsyncMock(return_value=meta)),
            patch(
                "db.tool_wait_handle_store.list_pending_for_conversation",
                AsyncMock(return_value=[]),
            ),
        ):
            res1 = await conv_routes.get_conversation(conv_id, user=user)
        assert res1["id"] == conv_id

        with (
            patch.object(project_routes, "require_owned_project", AsyncMock(return_value={"id": "proj-1"})),
            patch.object(project_routes, "get_conversation_meta", AsyncMock(return_value=meta)),
        ):
            res2 = await project_routes.get_project_conversation_endpoint("proj-1", conv_id, user=user)
        assert res2["id"] == conv_id

        assert len(read_threads) == 2
        assert all(tid != loop_tid for tid in read_threads)

    _run(_go())


# ---------------------------------------------------------------------------
# 4. Google OAuth refresh offloaded and coalesced per (email, field)
# ---------------------------------------------------------------------------


def test_google_oauth_refresh_runs_in_worker_thread_and_coalesces(monkeypatch):
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(tzinfo=None)

    monkeypatch.setattr(
        google_creds_mod,
        "load_client_config",
        lambda: {"client_id": "cid", "client_secret": "csec"},
    )

    refresh_threads: list[int] = []
    refresh_calls = 0

    def _fake_refresh(self, request):
        nonlocal refresh_calls
        refresh_calls += 1
        refresh_threads.append(threading.get_ident())
        time.sleep(0.03)
        self.token = f"fresh-token-{refresh_calls}"
        self.expiry = future

    monkeypatch.setattr(google_creds_mod.Credentials, "refresh", _fake_refresh)

    db_updates: list[tuple[str, dict]] = []

    async def _fake_update_user_field(email, **kwargs):
        db_updates.append((email, kwargs))

    monkeypatch.setattr(google_creds_mod, "update_user_field", _fake_update_user_field)

    user = {
        "email": "u@example.com",
        "google_oauth": {
            "access_token": "expired-login",
            "refresh_token": "rt-login",
            "expiry": past,
        },
        "google_services_oauth": {
            "access_token": "expired-svc",
            "refresh_token": "rt-svc",
            "expiry": past,
        },
    }

    async def _go():
        loop_tid = threading.get_ident()

        # Two concurrent expired service-credential requests coalesce into one refresh.
        (c1, c2), _ = await _run_with_heartbeat(
            asyncio.gather(
                google_creds_mod.get_valid_service_credentials(user),
                google_creds_mod.get_valid_service_credentials(user),
            ),
        )
        assert c1 is not None and c2 is not None
        assert c1.token == c2.token == "fresh-token-1"
        assert refresh_calls == 1
        assert len(db_updates) == 1
        assert "google_services_oauth" in db_updates[0][1]

        # Concurrent force_refresh=True calls starting from the same token also coalesce.
        f1, f2 = await asyncio.gather(
            google_creds_mod.get_valid_service_credentials(user, force_refresh=True),
            google_creds_mod.get_valid_service_credentials(user, force_refresh=True),
        )
        assert f1 is not None and f2 is not None
        assert f1.token == f2.token == "fresh-token-2"
        assert refresh_calls == 2

        # Login credentials also offload refresh to a worker thread.
        login_creds, _ = await _run_with_heartbeat(
            google_creds_mod.get_valid_credentials(user),
        )
        assert login_creds is not None
        assert login_creds.token == "fresh-token-3"
        assert refresh_calls == 3

        assert all(tid != loop_tid for tid in refresh_threads)

    _run(_go())


# ---------------------------------------------------------------------------
# 5. project_has_legacy_db_async offloads sqlite3.connect
# ---------------------------------------------------------------------------


def test_project_has_legacy_db_async_runs_sqlite_off_event_loop(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    monkeypatch.setattr(storage_mod, "PROJECTS_DIR", projects, raising=True)
    db_path = projects / "legacy-proj" / "project.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    real_connect = project_db_mod.sqlite3.connect
    connect_threads: list[int] = []

    def _recording_connect(*args, **kwargs):
        connect_threads.append(threading.get_ident())
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(project_db_mod.sqlite3, "connect", _recording_connect)

    async def _go():
        loop_tid = threading.get_ident()
        assert await project_db_mod.project_has_legacy_db_async(None) is False
        assert connect_threads == []

        assert await project_db_mod.project_has_legacy_db_async("legacy-proj") is True
        assert len(connect_threads) >= 1
        assert all(tid != loop_tid for tid in connect_threads)

        services = await project_db_mod.with_project_db_service_async(
            {"gmail": True}, "legacy-proj",
        )
        assert services == {"gmail": True, project_db_mod.PROJECT_DB_SERVICE_KEY: True}
        assert len(connect_threads) == 2
        assert connect_threads[1] != loop_tid

    _run(_go())


def test_tool_dispatch_connected_services_runs_off_event_loop(monkeypatch):
    import chat.gemini_api.tool_dispatch as td

    seen_threads: list[int] = []

    def _recording_get_services(ctx):
        seen_threads.append(threading.get_ident())
        return {"project_db": False}

    monkeypatch.setattr(td, "_get_connected_services", _recording_get_services)
    monkeypatch.setattr(td, "_handle_list_skills", AsyncMock(return_value="[]"))

    ctx = td.ToolContext(
        app=None,
        provider=None,
        user={"id": 1, "email": "u@example.com", "api_key": "k"},
        conversation_id="c1",
        timezone="UTC",
        project_id="p1",
    )

    async def _go():
        loop_tid = threading.get_ident()
        res = await td._tool_list_skills(ctx, {})
        assert res == "[]"
        assert len(seen_threads) == 1
        assert seen_threads[0] != loop_tid

    _run(_go())


# ---------------------------------------------------------------------------
# 6. Project workspace and conversation directory deletion offloaded
# ---------------------------------------------------------------------------


def test_project_and_conversation_deletion_offload_rmtree(tmp_path, monkeypatch):
    import shutil

    monkeypatch.setattr(storage_mod, "PROJECTS_DIR", tmp_path / "projects", raising=True)
    monkeypatch.setattr(storage_mod, "CHATS_DIR", tmp_path / "chats", raising=True)

    proj_dir = storage_mod.ChatStorage.get_project_dir("proj-del")
    (proj_dir / "workspace").mkdir(parents=True)
    (proj_dir / "workspace" / "big.bin").write_bytes(b"x" * 64)

    conv_id = str(uuid.uuid4())
    conv_dir = storage_mod.ChatStorage.get_conversation_dir(conv_id)
    conv_dir.mkdir(parents=True)
    (conv_dir / "chat_history.json").write_text("{}")

    real_rmtree = shutil.rmtree
    rmtree_threads: list[int] = []

    def _recording_rmtree(path, *args, **kwargs):
        rmtree_threads.append(threading.get_ident())
        time.sleep(0.02)
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _recording_rmtree)

    async def _go():
        loop_tid = threading.get_ident()
        await _run_with_heartbeat(
            storage_mod.ChatStorage.delete_project_workspace_async("proj-del"),
        )
        await _run_with_heartbeat(
            storage_mod.ChatStorage.delete_conversation_dirs_async([conv_id]),
        )
        assert not proj_dir.exists()
        assert not conv_dir.exists()
        assert len(rmtree_threads) == 2
        assert all(tid != loop_tid for tid in rmtree_threads)

    _run(_go())


def test_delete_project_endpoint_offloads_workspace_and_conversation_rmtree(
    tmp_path, monkeypatch,
):
    import shutil
    import chat.project_routes as project_routes

    monkeypatch.setattr(storage_mod, "PROJECTS_DIR", tmp_path / "projects", raising=True)
    monkeypatch.setattr(storage_mod, "CHATS_DIR", tmp_path / "chats", raising=True)

    project_id = "proj-route-del"
    conv_id = str(uuid.uuid4())
    proj_dir = storage_mod.ChatStorage.get_project_dir(project_id)
    (proj_dir / "workspace").mkdir(parents=True)
    conv_dir = storage_mod.ChatStorage.get_conversation_dir(conv_id)
    conv_dir.mkdir(parents=True)
    (conv_dir / "chat_history.json").write_text("{}")

    real_rmtree = shutil.rmtree
    rmtree_threads: list[int] = []

    def _recording_rmtree(path, *args, **kwargs):
        rmtree_threads.append(threading.get_ident())
        time.sleep(0.02)
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _recording_rmtree)

    async def _go():
        loop_tid = threading.get_ident()
        with (
            patch.object(project_routes, "require_owned_project", AsyncMock(return_value={"id": project_id})),
            patch.object(project_routes, "list_project_conversations_meta", AsyncMock(return_value=[{"id": conv_id}])),
            patch.object(project_routes.doc_store, "list_docs_for_project", AsyncMock(return_value=[])),
            patch("chat.docs.note_suggestions.capture_pending_pairs", AsyncMock(return_value=[])),
            patch.object(project_routes, "_list_project_tables", AsyncMock(return_value=[])),
            patch.object(project_routes, "delete_project", AsyncMock(return_value=True)),
        ):
            res, _ = await _run_with_heartbeat(
                project_routes.delete_user_project(
                    project_id, user={"id": 1, "email": "u@example.com"},
                ),
            )
        assert res == {"success": True}
        assert not proj_dir.exists()
        assert not conv_dir.exists()
        assert len(rmtree_threads) == 2
        assert all(tid != loop_tid for tid in rmtree_threads)

    _run(_go())


def test_handle_project_db_query_offloads_legacy_gate_check(tmp_path, monkeypatch):
    from chat.gemini_api.tool_handlers.project_db import _handle_project_db_query

    projects = tmp_path / "projects"
    monkeypatch.setattr(storage_mod, "PROJECTS_DIR", projects, raising=True)
    db_path = projects / "legacy-q" / "project.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    real_connect = project_db_mod.sqlite3.connect
    connect_threads: list[int] = []

    def _recording_connect(*args, **kwargs):
        connect_threads.append(threading.get_ident())
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(project_db_mod.sqlite3, "connect", _recording_connect)

    async def _go():
        loop_tid = threading.get_ident()
        raw = await _handle_project_db_query("legacy-q", "SELECT 1")
        parsed = json.loads(raw)
        assert parsed["rows"] == [[1]]
        assert len(connect_threads) >= 1
        assert all(tid != loop_tid for tid in connect_threads)

    _run(_go())
