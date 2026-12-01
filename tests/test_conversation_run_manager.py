"""Regression tests for ConversationRunManager, RunHarness, bounded session cache,
and unified sub-agent turn core (issue #269).
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from chat.gemini_api import session as session_mod
from chat.llm.base import StreamEvent, UsageStats
from chat.realtime import socket as socket_mod
from chat.realtime.bus import Bus
from chat.run_manager import run_manager


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.cookies: dict[str, str] = {}
        self.app = SimpleNamespace()
        self.closed = False

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    async def close(self, code: int = 1000) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_run_manager_and_sessions():
    run_manager.clear()
    saved_chats = dict(session_mod._active_chats)
    saved_meta = dict(session_mod._chat_meta)
    session_mod._active_chats.clear()
    session_mod._chat_meta.clear()
    yield
    run_manager.clear()
    session_mod._active_chats.clear()
    session_mod._active_chats.update(saved_chats)
    session_mod._chat_meta.clear()
    session_mod._chat_meta.update(saved_meta)


# ---------------------------------------------------------------------------
# 1. Atomic WS send reservation (TOCTOU fix) & Slack read-only guard
# ---------------------------------------------------------------------------


def test_concurrent_ws_sends_from_two_tabs_cannot_overlap(monkeypatch):
    """Two racing send_message frames for the same conversation cross awaits
    before task spawn; only the first acquires the reservation and runs."""
    user = {"id": 7, "email": "alice@example.com", "settings": {}}
    ws1, ws2 = _FakeWebSocket(), _FakeWebSocket()
    conn1 = socket_mod._Connection(ws1, dict(user))
    conn2 = socket_mod._Connection(ws2, dict(user))

    gate = asyncio.Event()
    entered_append = asyncio.Event()
    appended_calls = 0
    started_runs = 0

    async def _meta(_uid: int, _cid: str) -> dict:
        return {"last_message_seq": 0, "origin": "web"}

    async def _append_message(**_kwargs):
        nonlocal appended_calls
        appended_calls += 1
        entered_append.set()
        await gate.wait()
        return appended_calls, {"role": "user", "seq": appended_calls}

    async def _get_user(_uid: int):
        return dict(user)

    async def _fake_run_send_message(**_kwargs):
        nonlocal started_runs
        started_runs += 1

    monkeypatch.setitem(
        sys.modules, "db.conversation_store",
        types.SimpleNamespace(get_conversation_meta=_meta, set_conversation_flags=None),
    )
    monkeypatch.setattr(socket_mod.ChatStorage, "append_message", staticmethod(_append_message))
    monkeypatch.setattr(socket_mod, "get_user_by_id", _get_user)
    monkeypatch.setattr(socket_mod, "check_user_allowed", lambda _e: True)
    monkeypatch.setattr(socket_mod, "_run_send_message", _fake_run_send_message)

    async def scenario():
        t1 = asyncio.create_task(socket_mod._handle_send_message(
            conn1, {"conversation_id": "conv-race", "message": "first"},
        ))
        await entered_append.wait()
        # While t1 is paused inside await ChatStorage.append_message (BEFORE
        # spawning its run task), tab 2 sends for the same conversation.
        await socket_mod._handle_send_message(
            conn2, {"conversation_id": "conv-race", "message": "second"},
        )
        gate.set()
        await t1
        run_task = socket_mod.get_active_send_run("conv-race")
        if run_task is not None:
            await run_task

    asyncio.run(scenario())

    assert appended_calls == 1
    assert started_runs == 1
    assert any(
        m.get("type") == "send_message_rejected" and m.get("reason") == "already_running"
        for m in ws2.sent
    )
    assert not run_manager.has_active_run("conv-race")


def test_failed_preflight_releases_reservation(monkeypatch):
    """If a send is rejected after reservation (e.g. append failure), the
    reservation is released so a subsequent send succeeds."""
    user = {"id": 7, "email": "alice@example.com", "settings": {}}
    ws = _FakeWebSocket()
    conn = socket_mod._Connection(ws, dict(user))

    async def _meta(_uid: int, _cid: str) -> dict:
        return {"last_message_seq": 0, "origin": "web"}

    async def _boom(**_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setitem(
        sys.modules, "db.conversation_store",
        types.SimpleNamespace(get_conversation_meta=_meta, set_conversation_flags=None),
    )
    monkeypatch.setattr(socket_mod.ChatStorage, "append_message", staticmethod(_boom))

    asyncio.run(socket_mod._handle_send_message(
        conn, {"conversation_id": "conv-fail", "message": "hello"},
    ))
    assert not run_manager.has_active_run("conv-fail")


def test_ws_send_to_slack_conversation_rejected_as_read_only(monkeypatch):
    """WS sends to origin='slack' conversations must be rejected with
    read_only_conversation."""
    user = {"id": 7, "email": "alice@example.com", "settings": {}}
    ws = _FakeWebSocket()
    conn = socket_mod._Connection(ws, dict(user))

    async def _meta(_uid: int, _cid: str) -> dict:
        return {"last_message_seq": 1, "origin": "slack"}

    monkeypatch.setitem(
        sys.modules, "db.conversation_store",
        types.SimpleNamespace(get_conversation_meta=_meta),
    )

    asyncio.run(socket_mod._handle_send_message(
        conn, {"conversation_id": "conv-slack", "message": "hi"},
    ))
    assert ws.sent == [{
        "channel": "conversation",
        "type": "send_message_rejected",
        "conversation_id": "conv-slack",
        "reason": "read_only_conversation",
    }]
    assert not run_manager.has_active_run("conv-slack")


# ---------------------------------------------------------------------------
# 2. Unified is_run_active, stop, scheduler live streaming, user_subagent,
#    and inference_api cancellation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "origin",
    ["web", "resume", "scheduler", "slack", "user_subagent", "inference_api"],
)
def test_is_run_active_and_cancel_consistent_across_all_origins(origin):
    async def scenario():
        gate = asyncio.Event()

        async def _work():
            await gate.wait()

        task = asyncio.create_task(_work())
        run_manager.reserve("conv-x", origin=origin, user_id=1, task=task, streaming=True)
        assert socket_mod.is_run_active("conv-x") is True
        assert run_manager.has_active_run("conv-x") is True

        cancelled = socket_mod.cancel_conversation_runs("conv-x")
        assert cancelled == [task]
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        assert socket_mod.is_run_active("conv-x") is False
        assert run_manager.has_active_run("conv-x") is False

    asyncio.run(scenario())


def test_scheduled_run_is_visible_live_and_stoppable(monkeypatch):
    """A running scheduled routine registers in ConversationRunManager,
    reports is_run_active == True, emits live transient/lifecycle events,
    blocks concurrent WS sends, can be cancelled via stop, and evicts its
    session on terminal completion."""
    import chat.gemini_api as gemini_mod
    import chat.scheduler as scheduler_mod
    import db.schedule_store as schedule_store
    import db.user_store as user_store
    from chat.realtime.bus import bus as live_bus
    from chat.storage import ChatStorage

    bus_events: list[dict] = []
    monkeypatch.setattr(
        live_bus, "publish_to_conversation",
        lambda cid, ev: bus_events.append({"cid": cid, **ev}),
    )

    async def _get_user(uid):
        return {"id": uid, "email": "alice@example.com", "settings": {"timezone": "America/Chicago"}}

    async def _create_conv(*a, **k):
        return "conv-sched-1", None

    async def _set_run_conv(*a, **k):
        return None

    finished_statuses: list[str] = []

    async def _finish_run(_sid, _rid, status):
        finished_statuses.append(status)

    async def _append_message(**_k):
        return 1, {}

    async def _append_structured(conversation_id, messages):
        return [(i + 1, m) for i, m in enumerate(messages)]

    started = asyncio.Event()
    proceed = asyncio.Event()
    saw_active = False

    async def _fake_turn(**kwargs):
        nonlocal saw_active
        saw_active = socket_mod.is_run_active("conv-sched-1")
        session_mod._active_chats[(1, "conv-sched-1")] = ("claude-sonnet-5", object())
        await kwargs["on_event"]({"type": "text", "content": "working..."})
        kwargs["messages_out"].append({
            "type": "tool_use",
            "tool_name": "routine_completed",
            "tool_id": "t1",
            "tool_input": {"summary": "all done"},
        })
        kwargs["messages_out"].append({
            "type": "tool_result",
            "tool_id": "t1",
            "tool_output": "{}",
        })
        started.set()
        await proceed.wait()

    monkeypatch.setattr(user_store, "get_user_by_id", _get_user)
    monkeypatch.setattr(ChatStorage, "create_project_conversation", staticmethod(_create_conv))
    monkeypatch.setattr(ChatStorage, "append_message", staticmethod(_append_message))
    monkeypatch.setattr(ChatStorage, "append_structured_messages", staticmethod(_append_structured))
    monkeypatch.setattr(schedule_store, "set_run_conversation", _set_run_conv)
    monkeypatch.setattr(schedule_store, "finish_run", _finish_run)
    monkeypatch.setattr(gemini_mod, "run_conversation_turn", _fake_turn)

    schedule = {"id": "sched-1", "schedule_type": "daily", "timezone": "America/Chicago"}
    routine = {
        "id": "rout-1", "name": "Digest", "project_id": "proj-1",
        "user_id": 1, "prompt": "do digest", "model": "claude-sonnet-5",
    }

    async def scenario():
        task = asyncio.create_task(
            scheduler_mod._execute_scheduled_run(None, schedule, routine, "run-1"),
        )
        await started.wait()
        assert saw_active is True
        assert socket_mod.is_run_active("conv-sched-1") is True
        proceed.set()
        await task

    asyncio.run(scenario())

    assert finished_statuses == ["completed"]
    assert socket_mod.is_run_active("conv-sched-1") is False
    # One-shot scheduled run evicted its cached session on completion.
    assert (1, "conv-sched-1") not in session_mod._active_chats
    types_emitted = [e["type"] for e in bus_events]
    assert types_emitted[0] == "resume_started"
    assert "text_delta" in types_emitted
    assert types_emitted[-1] == "send_message_finished"


def test_user_subagent_reconnect_liveness_and_cancel_cleanup(monkeypatch):
    """Cross-user subagent runs report is_run_active(conv_id) == True on
    reconnect, and cancellation calls fail_run + emits interrupted=True."""
    import chat.gemini_api as gemini_mod
    import chat.gemini_api.session as sess_mod
    import chat.routes._helpers as helpers_mod
    import chat.user_subagent as subagent_mod
    import db.conversation_store as conv_store
    import db.user_store as user_store
    from chat.realtime.bus import bus as live_bus

    bus_events: list[dict] = []
    monkeypatch.setattr(
        live_bus, "publish_to_conversation",
        lambda cid, ev: bus_events.append(ev),
    )

    failed_calls: list[tuple[str, str]] = []

    async def _fail_run(run, error):
        failed_calls.append((run["id"], error))

    async def _get_user(uid):
        return {"id": uid, "email": "bob@example.com", "name": "Bob", "api_key": "k", "settings": {}}

    async def _get_meta(uid, cid):
        return {"model": "claude-sonnet-5"}

    async def _noop_cancel(*a, **k):
        return None

    started = asyncio.Event()

    async def _hang(**kwargs):
        started.set()
        await asyncio.Event().wait()

    import chat.run_harness as harness_mod

    def _noop_flush(*a, **k):
        async def _f():
            return None
        return _f, asyncio.Lock()

    monkeypatch.setattr(subagent_mod, "fail_run", _fail_run)
    monkeypatch.setattr(user_store, "get_user_by_id", _get_user)
    monkeypatch.setattr(conv_store, "get_conversation_meta", _get_meta)
    monkeypatch.setattr(gemini_mod, "run_conversation_turn", _hang)
    monkeypatch.setattr(harness_mod, "make_flush_callback", _noop_flush)
    monkeypatch.setattr(helpers_mod, "_save_interrupted_sdk_history", lambda *a, **k: None)
    monkeypatch.setattr(sess_mod, "remove_chat_session", lambda *a, **k: None)
    monkeypatch.setattr(sess_mod, "cancel_pending_wait_handles_for_conversation", _noop_cancel)

    run = {
        "id": "subrun-1",
        "target_user_id": 2,
        "caller_user_id": 1,
        "subagent_conversation_id": "conv-sub-1",
        "prompt": "check calendar",
    }

    async def scenario():
        task = subagent_mod.start_run(run)
        assert task is not None
        await started.wait()
        # Keyed by conversation_id so reconnect sees it live.
        assert socket_mod.is_run_active("conv-sub-1") is True

        socket_mod.cancel_conversation_runs("conv-sub-1")
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert len(failed_calls) == 1
    assert failed_calls[0][0] == "subrun-1"
    finished = [e for e in bus_events if e.get("type") == "send_message_finished"]
    assert len(finished) == 1
    assert finished[0]["interrupted"] is True
    assert socket_mod.is_run_active("conv-sub-1") is False


def test_inference_api_timeout_runs_cancelled_cleanup_and_evicts_session(monkeypatch):
    """A timed-out inference API run executes uniform CancelledError cleanup
    (interrupted SDK history save, session eviction, interrupted marker,
    send_message_finished(interrupted=True)) and propagates TimeoutError."""
    import chat.gemini_api as gemini_mod
    import chat.inference_api as inference_mod
    import chat.routes._helpers as helpers_mod
    import chat.run_harness as harness_mod
    from chat.realtime.bus import bus as live_bus
    from chat.storage import ChatStorage

    bus_events: list[dict] = []
    monkeypatch.setattr(
        live_bus, "publish_to_conversation",
        lambda cid, ev: bus_events.append(ev),
    )

    saved_interrupted: list[str] = []
    flushed_msgs: list[dict] = []

    async def _create_conv(uid, model=None):
        return "conv-inf-timeout"

    async def _append_msg(*a, **k):
        return 1, {}

    def _capture_flush(cid, messages_out, *, log_prefix):
        async def _f():
            flushed_msgs[:] = list(messages_out)
        return _f, asyncio.Lock()

    async def _noop_cancel(*a, **k):
        return None

    async def _hang(**kwargs):
        session_mod._active_chats[(1, "conv-inf-timeout")] = ("claude-sonnet-5", object())
        await asyncio.sleep(60)

    monkeypatch.setattr(ChatStorage, "create_inference_api_conversation", staticmethod(_create_conv))
    monkeypatch.setattr(ChatStorage, "append_message", staticmethod(_append_msg))
    monkeypatch.setattr(harness_mod, "make_flush_callback", _capture_flush)
    monkeypatch.setattr(gemini_mod, "run_conversation_turn", _hang)
    monkeypatch.setattr(
        helpers_mod, "_save_interrupted_sdk_history",
        lambda uid, cid, msgs: saved_interrupted.append(cid),
    )
    monkeypatch.setattr(
        session_mod, "cancel_pending_wait_handles_for_conversation", _noop_cancel,
    )

    owner = {"id": 1, "email": "alice@example.com", "api_key": "secret", "settings": {}}

    async def scenario():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                inference_mod.run_inference(None, owner, "hello", None),
                timeout=0.05,
            )

    asyncio.run(scenario())

    assert saved_interrupted == ["conv-inf-timeout"]
    assert (1, "conv-inf-timeout") not in session_mod._active_chats
    assert any(m.get("type") == "interrupted" for m in flushed_msgs)
    assert any(
        e.get("type") == "send_message_finished" and e.get("interrupted") is True
        for e in bus_events
    )
    assert not run_manager.has_active_run("conv-inf-timeout")


# ---------------------------------------------------------------------------
# 3. Wait-handle resume preserves thinking_effort, timezone, and routine nudge
# ---------------------------------------------------------------------------


def test_wait_handle_resume_preserves_thinking_effort_timezone_and_routine_nudge(monkeypatch):
    import chat.gemini_api as gemini_mod
    import chat.unread as unread_mod
    from chat.realtime.bus import bus as live_bus
    from chat.storage import ChatStorage
    from chat.wait_handles import resume as resume_mod
    import db.conversation_store as conv_store

    calls: list[dict] = []

    async def _fake_turn(**kwargs):
        calls.append({
            "message": kwargs["message"],
            "thinking_effort": kwargs.get("thinking_effort"),
            "timezone": kwargs.get("timezone"),
            "routine_id": kwargs.get("routine_id"),
        })
        if len(calls) == 2:
            kwargs["messages_out"].append({
                "type": "tool_use",
                "tool_name": "routine_completed",
                "tool_id": "rc-1",
                "tool_input": {"summary": "done"},
            })

    async def _meta(_uid, _cid):
        return {
            "origin": "web",
            "model": "claude-opus-5-5",
            "thinking_effort": "high",
            "routine_id": "routine-42",
        }

    async def _flags(_cid):
        return []

    async def _no_handles(_uid, _cid):
        return []

    async def _noop_unread(*a, **k):
        return None

    def _noop_flush(*a, **k):
        async def _f():
            return None
        return _f, asyncio.Lock()

    monkeypatch.setattr(resume_mod, "_unresolved_blocking_handle_ids", _no_handles)
    monkeypatch.setattr(resume_mod, "_stopped_handle_ids", _no_handles)
    monkeypatch.setattr(resume_mod, "make_flush_callback", _noop_flush)
    monkeypatch.setattr(conv_store, "get_conversation_meta", _meta)
    monkeypatch.setattr(conv_store, "get_conversation_flags", _flags)
    monkeypatch.setattr(gemini_mod, "run_conversation_turn", _fake_turn)
    monkeypatch.setattr(unread_mod, "mark_unread_after_run", _noop_unread)
    monkeypatch.setattr(ChatStorage, "get_conversation", staticmethod(lambda _cid: {"messages": []}))
    monkeypatch.setattr(live_bus, "publish_to_conversation", lambda *a, **k: None)

    user = {"id": 1, "email": "alice@example.com", "settings": {"timezone": "America/New_York"}}
    asyncio.run(resume_mod._run_resume(None, user, "conv-rout-resume"))

    assert len(calls) == 2
    assert calls[0]["message"] == ""
    assert calls[0]["thinking_effort"] == "high"
    assert calls[0]["timezone"] == "America/New_York"
    assert calls[0]["routine_id"] == "routine-42"
    # Second turn was the routine completion nudge!
    assert "routine_completed" in calls[1]["message"]
    assert calls[1]["thinking_effort"] == "high"
    assert calls[1]["timezone"] == "America/New_York"


# ---------------------------------------------------------------------------
# 4. Shutdown draining across all run origins + async_engine.dispose()
# ---------------------------------------------------------------------------


def test_shutdown_all_drains_all_origins_and_preserves_wait_handles(monkeypatch):
    """shutdown_all() cancels and drains every active run origin plus pending
    tasks, sets cancel_reason='shutdown', and skips cancelling durable wait
    handles on shutdown."""
    import chat.routes._helpers as helpers_mod
    import chat.run_harness as harness_mod
    from chat.realtime.bus import bus as live_bus
    from chat.run_harness import RunHarness

    monkeypatch.setattr(live_bus, "publish_to_conversation", lambda *a, **k: None)
    monkeypatch.setattr(helpers_mod, "_save_interrupted_sdk_history", lambda *a, **k: None)

    cancel_handles_called = False

    async def _cancel_handles(*a, **k):
        nonlocal cancel_handles_called
        cancel_handles_called = True

    monkeypatch.setattr(
        session_mod, "cancel_pending_wait_handles_for_conversation", _cancel_handles,
    )

    def _noop_flush(*a, **k):
        async def _f():
            return None
        return _f, asyncio.Lock()

    monkeypatch.setattr(harness_mod, "make_flush_callback", _noop_flush)

    async def scenario():
        origins = ["web", "resume", "scheduler", "slack", "user_subagent", "inference_api"]
        started_events = []
        tasks = []

        for origin in origins:
            ev = asyncio.Event()
            started_events.append(ev)
            cid = f"conv-{origin}"
            entry = run_manager.reserve(cid, origin=origin, user_id=1, streaming=False)
            assert entry is not None

            async def _run_one(e=entry, started=ev, conv_id=cid):
                async def _drive(_msgs, _on_event):
                    started.set()
                    await asyncio.sleep(60)

                await RunHarness(
                    conversation_id=conv_id,
                    user_id=1,
                    log_prefix=f"[{e.origin}]",
                    run_entry=e,
                    cancel_wait_handles=True,
                ).run(_drive)

            t = asyncio.create_task(_run_one())
            run_manager.attach_task(entry, t, streaming=False)
            tasks.append(t)

        # Also track a pre-conversation pending task.
        pending_started = asyncio.Event()

        async def _pending():
            pending_started.set()
            await asyncio.sleep(60)

        pending_task = asyncio.create_task(_pending())
        run_manager.track_pending_task(pending_task)

        for ev in started_events:
            await ev.wait()
        await pending_started.wait()

        count = await run_manager.shutdown_all(timeout=5.0)
        assert count == len(origins) + 1
        assert all(t.done() for t in tasks)
        assert pending_task.done()
        assert run_manager.active_count() == 0
        # Durable wait handles must NOT be cancelled during server shutdown.
        assert cancel_handles_called is False

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5. Bounded, fingerprinted session cache (LRU, TTL, prompt/tools hash)
# ---------------------------------------------------------------------------


def _mock_provider():
    provider = MagicMock()
    provider.create_session.side_effect = (
        lambda model, system_prompt, tools, history=None, thinking_effort=None: {
            "model": model,
            "prompt": system_prompt,
            "tools": tools,
            "history": history,
            "thinking_effort": thinking_effort,
        }
    )
    provider.set_thinking_effort.return_value = False
    provider.save_history.return_value = [{"role": "user", "content": "saved"}]
    provider.load_history.side_effect = lambda data: data
    return provider


def test_session_cache_lru_cap_evicts_oldest_idle_sessions(monkeypatch):
    provider = _mock_provider()
    monkeypatch.setattr(session_mod, "MAX_ACTIVE_CHATS", 3)

    with patch("chat.llm.tool_schemas.TOP_LEVEL_TOOLS", []):
        session_mod.get_or_create_chat(provider, 1, "c1", "claude-sonnet-5", "p")
        session_mod.get_or_create_chat(provider, 1, "c2", "claude-sonnet-5", "p")
        session_mod.get_or_create_chat(provider, 1, "c3", "claude-sonnet-5", "p")
        # Touch c1 so c2 becomes the least-recently-used entry.
        session_mod.get_or_create_chat(provider, 1, "c1", "claude-sonnet-5", "p")
        session_mod.get_or_create_chat(provider, 1, "c4", "claude-sonnet-5", "p")

    assert len(session_mod._active_chats) == 3
    assert (1, "c2") not in session_mod._active_chats
    assert {(1, "c1"), (1, "c3"), (1, "c4")} == set(session_mod._active_chats.keys())


def test_session_cache_ttl_eviction_recovers_from_disk_history(monkeypatch):
    provider = _mock_provider()
    monkeypatch.setattr(session_mod, "SESSION_TTL_SECONDS", 10.0)
    clock = [100.0]
    monkeypatch.setattr(session_mod.time, "monotonic", lambda: clock[0])

    with patch("chat.llm.tool_schemas.TOP_LEVEL_TOOLS", []):
        s1 = session_mod.get_or_create_chat(provider, 1, "c1", "claude-sonnet-5", "p")
        clock[0] = 120.0  # past TTL
        disk_hist = [{"role": "user", "content": "from disk"}]
        s2 = session_mod.get_or_create_chat(
            provider, 1, "c1", "claude-sonnet-5", "p",
            disk_history=disk_hist, disk_provider="anthropic",
        )

    assert s2 is not s1
    assert s2["history"] == disk_hist


def test_session_cache_rebuilds_on_prompt_or_tools_fingerprint_change():
    provider = _mock_provider()

    with patch("chat.llm.tool_schemas.TOP_LEVEL_TOOLS", [{"name": "a"}]):
        s1 = session_mod.get_or_create_chat(
            provider, 1, "c1", "claude-sonnet-5", "prompt v1", tools=[{"name": "a"}],
        )
        # Same fingerprint -> cache hit.
        s1_hit = session_mod.get_or_create_chat(
            provider, 1, "c1", "claude-sonnet-5", "prompt v1", tools=[{"name": "a"}],
        )
        assert s1_hit is s1

        # Changed system prompt -> rebuild preserving history.
        s2 = session_mod.get_or_create_chat(
            provider, 1, "c1", "claude-sonnet-5", "prompt v2", tools=[{"name": "a"}],
        )
        assert s2 is not s1
        assert s2["history"] == [{"role": "user", "content": "saved"}]

        # Changed tools -> rebuild preserving history.
        s3 = session_mod.get_or_create_chat(
            provider, 1, "c1", "claude-sonnet-5", "prompt v2", tools=[{"name": "a"}, {"name": "b"}],
        )
        assert s3 is not s2
        assert s3["history"] == [{"role": "user", "content": "saved"}]


# ---------------------------------------------------------------------------
# 6. Shared turn core & sub-agent model policy / metadata / fallback alignment
# ---------------------------------------------------------------------------


def test_sub_agent_enforces_admin_model_selection_policy(monkeypatch):
    """Sub-agents (single, parallel, template batch, nested) must all enforce
    config.model_selection.is_model_allowed."""
    from config import model_selection
    from chat.gemini_api.sub_agent import (
        _run_sub_agent,
        _run_parallel_sub_agents,
        _run_parallel_sub_agents_template,
    )

    monkeypatch.setattr(
        model_selection, "is_model_allowed",
        lambda m, *, public=False: m != "claude-haiku-4.5",
    )
    user = {"id": 1, "email": "alice@example.com", "name": "Alice", "api_key": "k", "settings": {}}
    provider = MagicMock()
    provider.create_session.side_effect = AssertionError("must not create session for disabled model")

    # Single sub-agent
    res = asyncio.run(_run_sub_agent(
        app=MagicMock(), provider=provider, user=user,
        conversation_id="c1", timezone="UTC",
        model="claude-haiku-4.5", agent_name="A", prompt="hi",
    ))
    assert "not allowed" in res.lower()

    # Parallel sub-agent
    raw_par = asyncio.run(_run_parallel_sub_agents(
        app=MagicMock(), provider=provider, user=user,
        conversation_id="c1", timezone="UTC",
        parent_model="claude-sonnet-5",
        tasks=[{"id": "t1", "name": "A", "prompt": "hi", "model": "claude-haiku-4.5"}],
    ))
    par_results = json.loads(raw_par)["results"]
    assert par_results["t1"]["status"] == "error"
    assert "not allowed" in par_results["t1"]["error"].lower()

    # Template batch
    raw_tpl = asyncio.run(_run_parallel_sub_agents_template(
        app=MagicMock(), provider=provider, user=user,
        conversation_id="c1", timezone="UTC",
        prompt_template="Check {x}",
        model="claude-haiku-4.5",
        agents=[{"name": "a1", "x": "1"}],
    ))
    assert "not allowed" in json.loads(raw_tpl)["error"].lower()


def test_template_batch_remaps_deprecated_models(monkeypatch):
    """_run_parallel_sub_agents_template remaps _DEPRECATED_MODELS before
    checking TEMPLATE_BATCH_ALLOWED_MODELS."""
    from chat.gemini_api import turn_core
    from chat.gemini_api.sub_agent import _run_parallel_sub_agents_template

    monkeypatch.setitem(turn_core._DEPRECATED_MODELS, "legacy-flash-alias", "gemini-3.8-flash")
    seen_models: list[str] = []

    async def _fake_parallel(**kwargs):
        seen_models.append(kwargs["parent_model"])
        return json.dumps({"results": {}})

    user = {"id": 1, "email": "alice@example.com", "name": "Alice", "api_key": "k", "settings": {}}
    with patch("chat.gemini_api.sub_agent._run_parallel_sub_agents", side_effect=_fake_parallel):
        raw = asyncio.run(_run_parallel_sub_agents_template(
            app=MagicMock(), provider=MagicMock(), user=user,
            conversation_id="c1", timezone="UTC",
            prompt_template="Check {x}",
            model="legacy-flash-alias",
            agents=[{"name": "a1", "x": "1"}],
        ))
    assert "error" not in json.loads(raw)
    assert seen_models == ["gemini-3.8-flash"]


def test_sub_agent_wraps_prompt_with_metadata_and_handles_model_fallback():
    """_run_sub_agent sends <message_metadata>-wrapped prompt and handles
    model_fallback events instead of ignoring them."""
    from chat.gemini_api.sub_agent import _run_sub_agent

    sent_messages: list[str] = []
    emitted_events: list[dict] = []

    provider = MagicMock()
    provider.create_session.return_value = MagicMock()
    provider.get_usage.return_value = UsageStats()

    async def _stream(_session, message):
        sent_messages.append(message)
        yield StreamEvent(type="text", text="partial before refusal")
        yield StreamEvent(
            type="model_fallback",
            data={"from_model": "claude-sonnet-5", "to_model": "gemini-3.5-flash", "reason": "refusal"},
        )
        yield StreamEvent(type="text", text="final fallback answer")

    provider.send_message_stream.side_effect = _stream

    async def _on_event(ev: dict):
        emitted_events.append(ev)

    user = {"id": 1, "email": "alice@example.com", "name": "Alice", "api_key": "k", "settings": {}}
    with patch("chat.gemini_api.sub_agent.record_api_call", new=AsyncMock()), \
         patch("api.instructions.get_user_connected_services", return_value={}), \
         patch("chat.gemini_api.sub_agent.compute_new_input_tokens", return_value=0), \
         patch("chat.gemini_api.sub_agent.compute_total_context_tokens", return_value=0):
        result = asyncio.run(_run_sub_agent(
            app=MagicMock(),
            provider=provider,
            user=user,
            conversation_id="c1",
            timezone="America/New_York",
            model="claude-sonnet-5",
            agent_name="Researcher",
            prompt="Find the Q4 numbers",
            on_event=_on_event,
            parent_tool_id="pt-1",
        ))

    assert len(sent_messages) == 1
    assert "<message_metadata>" in sent_messages[0]
    assert "America/New_York" in sent_messages[0]
    assert "<message>\nFind the Q4 numbers\n</message>" in sent_messages[0]
    assert "partial before refusal" in result
    assert "final fallback answer" in result
    fallback_events = [e for e in emitted_events if e.get("type") == "model_fallback"]
    assert len(fallback_events) == 1
    assert fallback_events[0]["to_model"] == "gemini-3.5-flash"
    assert fallback_events[0]["parent_tool_id"] == "pt-1"
