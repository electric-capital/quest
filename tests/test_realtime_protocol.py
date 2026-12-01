"""Tests for single-writer WS framing, overflow recovery, ReplayBuffer byte
budget, and end-to-end Python <-> TypeScript WebSocket protocol parity (#271).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
import sys
import types

import pytest

from chat.realtime import events as realtime_events
from chat.realtime import protocol as realtime_protocol
from chat.realtime import socket as socket_mod
from chat.realtime.bus import Bus, SubscriberQueue
from chat.realtime.replay_buffer import ReplayBuffer


class _SlowFakeWebSocket:
    """Fake WebSocket whose ``send_json`` yields to the event loop and asserts
    that no two coroutines ever invoke ``send_json`` concurrently.
    """

    def __init__(self, *, on_first_send=None) -> None:
        self.sent: list[dict] = []
        self.closed_code: int | None = None
        self.cookies: dict[str, str] = {}
        self.in_flight = 0
        self.max_in_flight = 0
        self._on_first_send = on_first_send
        self._first_triggered = False

    async def send_json(self, payload: dict) -> None:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if not self._first_triggered and self._on_first_send is not None:
                self._first_triggered = True
                self._on_first_send(payload)
            # Yield across multiple ticks so any racing writer task gets a chance
            # to run while this frame is in flight.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.sent.append(payload)
        finally:
            self.in_flight -= 1

    async def close(self, code: int = 1000) -> None:
        self.closed_code = code


def _patch_meta(monkeypatch: pytest.MonkeyPatch, *, last_seq: int = 0) -> None:
    async def _meta(_user_id: int, _conv_id: str) -> dict:
        return {"last_message_seq": last_seq, "unread_seq": 0, "read_seq": 0}

    monkeypatch.setitem(
        sys.modules,
        "db.conversation_store",
        types.SimpleNamespace(get_conversation_meta=_meta),
    )


def test_single_writer_serializes_concurrent_sends(monkeypatch):
    """Concurrent calls to ``_send_to_client`` from multiple coroutines never
    invoke ``websocket.send_json`` concurrently.
    """
    ws = _SlowFakeWebSocket()
    conn = socket_mod._Connection(ws, {"id": 1, "email": "a@example.com"})

    async def scenario() -> None:
        await asyncio.gather(
            *(
                socket_mod._send_to_client(
                    conn, realtime_events.make_ping(),
                )
                for _ in range(12)
            )
        )

    asyncio.run(scenario())
    assert len(ws.sent) == 12
    assert ws.max_in_flight == 1


def test_subscribed_ack_always_precedes_live_events(monkeypatch):
    """Even when a live ``text_delta`` and ``message_appended`` are published
    while the ``subscribed`` ack is mid-send and ``_writer_loop`` is running,
    the ``subscribed`` ack strictly precedes every subsequent live event.
    """
    _patch_meta(monkeypatch, last_seq=1)
    test_bus = Bus()
    monkeypatch.setattr(socket_mod, "bus", test_bus, raising=True)
    monkeypatch.setattr(socket_mod, "replay_buffer", ReplayBuffer(), raising=True)

    def publish_during_ack(payload: dict) -> None:
        if payload.get("type") == "subscribed":
            test_bus.publish_to_conversation(
                "conv-1", realtime_events.make_text_delta("conv-1", "hello"),
            )
            test_bus.publish_to_conversation(
                "conv-1", realtime_events.make_message_appended("conv-1", 2),
            )

    ws = _SlowFakeWebSocket(on_first_send=publish_during_ack)
    conn = socket_mod._Connection(ws, {"id": 1, "email": "a@example.com"})

    async def scenario() -> None:
        writer = asyncio.create_task(socket_mod._writer_loop(conn))
        try:
            await socket_mod._handle_subscribe(
                conn, {"conversation_id": "conv-1", "last_seq": 1},
            )
            # Let the writer loop drain the live events published during the ack.
            for _ in range(20):
                if len(ws.sent) >= 3:
                    break
                await asyncio.sleep(0)
        finally:
            conn.shutdown.set()
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)

    asyncio.run(scenario())

    assert ws.max_in_flight == 1
    assert [m["type"] for m in ws.sent[:3]] == [
        "subscribed",
        "text_delta",
        "message_appended",
    ]


def test_simultaneous_user_and_conversation_overflow_closes_4503():
    """When BOTH a user-channel global and a conversation-channel event
    overflow before ``_writer_loop`` wakes, user-channel recovery (4503) wins
    and global updates are never silently dropped.
    """
    test_bus = Bus()
    ws = _SlowFakeWebSocket()
    conn = socket_mod._Connection(ws, {"id": 7, "email": "u@example.com"})
    conn.queue = SubscriberQueue(maxsize=2)
    test_bus.subscribe_user(7, conn.queue)
    test_bus.subscribe_conversation("conv-1", conn.queue)

    # Fill the queue (2 items), then overflow BOTH channels.
    test_bus.publish_to_conversation("conv-1", realtime_events.make_text_delta("conv-1", "a"))
    test_bus.publish_to_conversation("conv-1", realtime_events.make_text_delta("conv-1", "b"))
    test_bus.publish_to_conversation("conv-1", realtime_events.make_text_delta("conv-1", "c"))
    test_bus.publish_to_user(7, realtime_events.make_doc_list_changed())

    assert conn.queue.user_overflowed is True
    assert "conv-1" in conn.queue.overflowed_conversations

    asyncio.run(socket_mod._writer_loop(conn))

    assert ws.closed_code == socket_mod.CLOSE_QUEUE_OVERFLOW
    assert conn.shutdown.is_set()
    assert ws.sent == [
        {
            "channel": "global",
            "type": "error",
            "code": socket_mod.CLOSE_QUEUE_OVERFLOW,
            "error": "queue_overflow",
        },
    ]


def test_conversation_overflow_purges_stale_frames_before_resync():
    """Per-conversation overflow purges every queued stale frame for the
    overflowed conversation (including the already-popped head) BEFORE
    emitting ``resync``, while preserving globals and other conversations.
    """
    test_bus = Bus()
    ws = _SlowFakeWebSocket()
    conn = socket_mod._Connection(ws, {"id": 7, "email": "u@example.com"})
    conn.queue = SubscriberQueue(maxsize=4)
    test_bus.subscribe_user(7, conn.queue)
    test_bus.subscribe_conversation("conv-a", conn.queue)
    test_bus.subscribe_conversation("conv-b", conn.queue)

    # Enqueue: stale conv-a, global, stale conv-a, conv-b -> full (4/4).
    test_bus.publish_to_conversation("conv-a", realtime_events.make_text_delta("conv-a", "stale-1"))
    test_bus.publish_to_user(7, realtime_events.make_doc_list_changed())
    test_bus.publish_to_conversation("conv-a", realtime_events.make_text_delta("conv-a", "stale-2"))
    test_bus.publish_to_conversation("conv-b", realtime_events.make_text_delta("conv-b", "keep-b"))
    # Overflow conv-a ONLY.
    test_bus.publish_to_conversation("conv-a", realtime_events.make_text_delta("conv-a", "dropped"))

    assert conn.queue.user_overflowed is False
    assert conn.queue.overflowed_conversations == {"conv-a"}

    async def scenario() -> None:
        writer = asyncio.create_task(socket_mod._writer_loop(conn))
        try:
            for _ in range(30):
                if len(ws.sent) >= 3:
                    break
                await asyncio.sleep(0)
        finally:
            conn.shutdown.set()
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)

    asyncio.run(scenario())

    assert ws.closed_code is None
    # No stale conv-a frames delivered at all; resync precedes preserved frames.
    assert [m["type"] for m in ws.sent] == ["resync", "doc_list_changed", "text_delta"]
    assert ws.sent[0] == {
        "channel": "conversation",
        "type": "resync",
        "conversation_id": "conv-a",
        "reason": "queue_overflow",
    }
    assert ws.sent[2]["conversation_id"] == "conv-b"
    assert ws.sent[2]["content"] == "keep-b"


def test_replay_buffer_enforces_byte_budget_and_contiguity():
    """``ReplayBuffer`` evicts oldest entries when the byte budget is exceeded,
    preserving seq contiguity and returning ``None`` for evicted ranges.
    """
    buf = ReplayBuffer(maxlen=100, max_bytes=200)
    # Each message is ~60 bytes in compact JSON; 5 messages exceed 200 bytes.
    for seq in range(1, 6):
        buf.append("conv-1", seq, {"role": "assistant", "content": "x" * 30, "seq": seq})

    assert buf.buffer_bytes("conv-1") <= 200
    assert buf.latest_seq("conv-1") == 5
    # Asking for seq=0 (evicted) forces resync (returns None).
    assert buf.slice("conv-1", 0) is None
    # Contiguous slice for the newest buffered window succeeds.
    tail = buf.contiguous_slice("conv-1", 3, 5)
    assert tail is not None
    assert [m["seq"] for m in tail] == [4, 5]

    # A single message larger than max_bytes clears the conversation buffer
    # rather than exceeding memory or leaving a seq hole.
    buf.append("conv-1", 6, {"role": "assistant", "content": "y" * 500, "seq": 6})
    assert buf.buffer_bytes("conv-1") == 0
    assert buf.latest_seq("conv-1") is None
    assert buf.contiguous_slice("conv-1", 5, 6) is None


def test_all_event_builders_validate_against_protocol_schema():
    """Every wire envelope produced via the bus (``publish_to_user`` /
    ``publish_to_conversation``) or direct socket control helpers carries an
    explicit ``channel`` discriminator and validates against ``ServerWsEvent``.
    """
    test_bus = Bus()
    q = SubscriberQueue(maxsize=64)
    test_bus.subscribe_user(1, q)
    test_bus.subscribe_conversation("c1", q)

    user_events = [
        realtime_events.make_request_count_changed({"open": 1, "all": 2}),
        realtime_events.make_conversation_list_changed("c1", "created"),
        realtime_events.make_conversation_unread_changed("c1", 3, 1, "p1"),
        realtime_events.make_file_list_changed("c1", "p1", "conversation"),
        realtime_events.make_file_list_changed(None, None, "autoproject", autoproject_id="ap1"),
        realtime_events.make_routine_list_changed("p1"),
        realtime_events.make_doc_list_changed(),
        realtime_events.make_doc_changed("d1", "2026-01-01T00:00:00Z"),
        realtime_events.make_doc_notes_changed("d1", 1, 2),
        realtime_events.make_table_list_changed(),
        realtime_events.make_table_changed("t1", "2026-01-01T00:00:00Z", 1),
        realtime_events.make_autoproject_list_changed(),
        realtime_events.make_autoproject_changed("ap1", 1, 1, None, agent_brief_version=2),
        realtime_events.make_memory_suggestions_changed("c1", 1, 3),
        realtime_events.make_project_memory_suggestions_changed("c1", 1, 2),
        realtime_events.make_doc_note_suggestions_changed("c1", 1, 1),
        realtime_events.make_notifications_changed(4),
        realtime_events.make_wait_handle_resolved("c1", "h1", "action_request", "accepted", request_id=9),
    ]
    for ev in user_events:
        test_bus.publish_to_user(1, ev)
        wire = q.get_nowait()
        assert wire["channel"] == "global"
        parsed = realtime_protocol.server_ws_event_adapter.validate_python(wire)
        assert parsed.channel == "global"

    conv_events = [
        realtime_events.make_message_appended("c1", 5),
        realtime_events.make_resume_started("c1"),
        realtime_events.make_send_message_finished("c1", interrupted=False, error=False),
        realtime_events.make_text_delta("c1", "hi"),
    ]
    for ev in conv_events:
        test_bus.publish_to_conversation("c1", ev)
        wire = q.get_nowait()
        assert wire["channel"] == "conversation"
        parsed = realtime_protocol.server_ws_event_adapter.validate_python(wire)
        assert parsed.channel == "conversation"

    direct_frames = [
        realtime_events.make_subscribed(
            "c1", current_seq=5, run_active=False, unread_seq=5, read_seq=5, mode="up_to_date",
        ),
        realtime_events.make_unsubscribed("c1"),
        realtime_events.make_subscription_expired("c1"),
        realtime_events.make_resync("c1", "queue_overflow"),
        realtime_events.make_send_message_accepted("c1", 5, client_send_id="s1"),
        realtime_events.make_send_message_rejected("c1", "read_only_conversation"),
        realtime_events.make_stop_acknowledged("c1"),
        realtime_events.make_ping(),
        realtime_events.make_pong(),
        realtime_events.make_ws_error(code=4400, error="unknown_op", message="bad"),
        realtime_events.make_ws_error(code=4404, error="conversation_not_found", conversation_id="c1"),
    ]
    for envelope in direct_frames:
        assert envelope["channel"] in ("global", "conversation")
        parsed = realtime_protocol.server_ws_event_adapter.validate_python(envelope)
        assert parsed.channel in ("global", "conversation")


def test_python_and_typescript_ws_protocol_parity():
    """Ensure ``chat/realtime/protocol.py`` and ``frontend/src/api/wsTypes.ts``
    define the exact same set of global events, conversation events, control
    events, and client ops so the wire contract cannot silently drift.
    """
    repo_root = Path(__file__).resolve().parent.parent
    ts_text = (repo_root / "frontend" / "src" / "api" / "wsTypes.ts").read_text("utf-8")

    ts_ops = set(re.findall(r"\bop:\s*'([a-z_]+)'", ts_text))
    ts_types = set(re.findall(r"\btype:\s*'([a-z_]+)'", ts_text))

    py_all_types = (
        realtime_protocol.GLOBAL_EVENT_TYPES
        | realtime_protocol.CONVERSATION_EVENT_TYPES
        | realtime_protocol.CONTROL_EVENT_TYPES
    )

    assert ts_ops == set(realtime_protocol.CLIENT_OP_TYPES)
    assert ts_types == set(py_all_types)


def test_every_frontend_global_event_subscriber_reconciles_on_reconnect():
    """Every non-test frontend module that subscribes directly to
    ``persistentWebSocket.onGlobalEvent`` must also subscribe to
    ``persistentWebSocket.onReconnect`` (most modules go through
    ``useGlobalRealtimeSync`` which pairs them automatically).
    """
    repo_root = Path(__file__).resolve().parent.parent
    src_root = repo_root / "frontend" / "src"
    missing: list[str] = []
    for path in sorted(src_root.rglob("*.ts*")):
        if ".test." in path.name or path.name == "PersistentWebSocket.ts":
            continue
        text = path.read_text("utf-8")
        if "persistentWebSocket.onGlobalEvent(" in text and "persistentWebSocket.onReconnect" not in text:
            missing.append(str(path.relative_to(repo_root)))
    assert missing == [], f"Missing onReconnect reconciliation in: {missing}"
