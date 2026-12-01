"""Per-conversation ring buffer of recently-flushed durable messages.

Filled by ``chat.storage._publish_appended_to_bus`` right after each
``chat_history.json`` append, alongside the ``message_appended`` publish.
Two consumers read it:

* The persistent WS subscribe handler fulfils ``catchup`` responses when a
  client reconnects with a stale ``last_seq`` that is still inside the
  buffer's window. If the requested ``after_seq`` is below the buffer's
  earliest seq, :meth:`ReplayBuffer.slice` returns ``None`` to signal that
  the caller must fall back to ``resync`` (REST-fetch the full conversation).
* ``GET /conversations/{id}/tail`` (``chat/routes/conversations.py``) serves
  the tail every open tab fetches on each ``message_appended`` from
  :meth:`ReplayBuffer.contiguous_slice`, which answers only when the buffer
  provably holds every requested message; otherwise the route reads the
  file.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import time
from typing import Optional

from chat.realtime.bus import bus

logger = logging.getLogger(__name__)


# Per-conversation buffer size. An active turn rarely emits more than ~50
# structured messages between flush boundaries; 200 absorbs a brief tab
# disconnect across even an aggressive turn before forcing a resync.
DEFAULT_BUFFER_MAXLEN = 200

# Per-conversation byte budget. Caps memory for conversations with large
# tool outputs alongside the message-count bound above; older entries are
# evicted from the left so the remaining seq range stays contiguous.
DEFAULT_BUFFER_MAX_BYTES = 4 * 1024 * 1024

# Idle-eviction sweep cadence and per-conversation idle threshold. Buffers
# with no subscribers and no appends for the threshold get dropped to keep
# memory bounded across many long-lived but inactive conversations.
EVICTION_SWEEP_INTERVAL_SECONDS = 300
IDLE_EVICTION_SECONDS = 1800


class ReplayBuffer:
    """In-memory ring buffer keyed by ``conversation_id``."""

    def __init__(
        self,
        maxlen: int = DEFAULT_BUFFER_MAXLEN,
        max_bytes: int = DEFAULT_BUFFER_MAX_BYTES,
    ) -> None:
        self._maxlen = maxlen
        self._max_bytes = max_bytes
        # Each value is a deque of (seq, message_dict, size_bytes) tuples in
        # append order.
        self._buffers: dict[str, collections.deque[tuple[int, dict, int]]] = {}
        # Tracked UTF-8 JSON byte size per conversation buffer.
        self._buffer_bytes: dict[str, int] = {}
        # Last-append monotonic timestamp per conversation, used by the idle
        # sweep to evict dormant buffers without subscribers.
        self._last_append_at: dict[str, float] = {}

    # ------------------------------------------------------------------
    # Append / slice
    # ------------------------------------------------------------------

    def append(self, conversation_id: str, seq: int, message: dict) -> None:
        """Record one freshly-flushed message at the given seq.

        Stores a JSON round-trip copy of ``message``: exactly the row a
        read of ``chat_history.json`` returns, so a caller that keeps
        mutating its dict after the flush (the turn loop's shared
        ``messages_out`` list outlives it) or a value JSON does not
        preserve (a tuple, an int key) cannot make the buffered row differ
        from the durable one.

        Enforces both ``_maxlen`` (entry count) and ``_max_bytes`` (UTF-8
        JSON byte budget). If a single message exceeds ``_max_bytes``, the
        conversation's buffer is cleared so catchup / tail reads fall back
        cleanly to REST / disk without breaking seq contiguity.
        """
        serialized = json.dumps(message, separators=(",", ":"))
        size_bytes = len(serialized.encode("utf-8"))
        self._last_append_at[conversation_id] = time.monotonic()

        if size_bytes > self._max_bytes:
            self._buffers.pop(conversation_id, None)
            self._buffer_bytes.pop(conversation_id, None)
            return

        snapshot = json.loads(serialized)
        buf = self._buffers.get(conversation_id)
        if buf is None:
            buf = collections.deque()
            self._buffers[conversation_id] = buf
            self._buffer_bytes[conversation_id] = 0

        buf.append((seq, snapshot, size_bytes))
        total_bytes = self._buffer_bytes[conversation_id] + size_bytes

        while len(buf) > self._maxlen or total_bytes > self._max_bytes:
            _old_seq, _old_msg, old_size = buf.popleft()
            total_bytes -= old_size

        self._buffer_bytes[conversation_id] = total_bytes

    def buffer_bytes(self, conversation_id: str) -> int:
        """Current tracked JSON byte size for a conversation's replay buffer."""
        return self._buffer_bytes.get(conversation_id, 0)

    def slice(
        self, conversation_id: str, after_seq: int,
    ) -> Optional[list[tuple[int, dict]]]:
        """Return ``[(seq, message), ...]`` with ``seq > after_seq``.

        Returns:
            * ``[]`` -- nothing newer than ``after_seq`` in the buffer (caller
              should respond ``up_to_date``).
            * non-empty list -- the catchup window.
            * ``None`` -- ``after_seq`` is older than the buffer's earliest
              seq, so the caller must respond ``resync`` instead.
        """
        buf = self._buffers.get(conversation_id)
        if buf is None or not buf:
            return []

        earliest_seq = buf[0][0]
        if after_seq + 1 < earliest_seq:
            # Gap is bigger than what we have buffered -- caller must resync.
            return None

        return [(seq, msg) for (seq, msg, _size) in buf if seq > after_seq]

    def contiguous_slice(
        self, conversation_id: str, after_seq: int, through_seq: int,
    ) -> Optional[list[dict]]:
        """Return every message with ``seq > after_seq``, or ``None``.

        ``through_seq`` is the durable high-water mark (the conversation
        row's ``last_message_seq``). The messages come back in seq order
        only when the buffer provably holds all of them: its seqs run
        without a hole from ``after_seq + 1`` and reach ``through_seq``.
        ``None`` covers everything else -- no buffer (cold start, idle
        eviction), ``after_seq`` older than the buffer, a seq missing from
        the buffer (an append that wrote the file without publishing), or
        durable messages newer than the buffer -- and the caller reads the
        file instead.

        Unlike :meth:`slice`, which answers a catchup from whatever is
        buffered (``[]`` for no buffer at all), this returns ``[]`` only
        when the buffer proves nothing is newer than ``after_seq``. The
        returned dicts are the buffer's own copies; callers must not
        mutate them.
        """
        buf = self._buffers.get(conversation_id)
        if not buf or buf[-1][0] < through_seq:
            return None
        window: list[dict] = []
        expected_seq = after_seq + 1
        for seq, msg, _size in buf:
            if seq <= after_seq:
                continue
            if seq != expected_seq:
                return None
            window.append(msg)
            expected_seq += 1
        return window

    def latest_seq(self, conversation_id: str) -> Optional[int]:
        buf = self._buffers.get(conversation_id)
        if not buf:
            return None
        return buf[-1][0]

    # ------------------------------------------------------------------
    # Idle eviction
    # ------------------------------------------------------------------

    def evict_idle(
        self,
        idle_seconds: float = IDLE_EVICTION_SECONDS,
        now: Optional[float] = None,
    ) -> int:
        """Drop buffers with no subscribers and no recent appends.

        Returns the number of conversations evicted (used by tests).
        """
        ts_now = now if now is not None else time.monotonic()
        evicted = 0
        for conv_id in list(self._buffers.keys()):
            last_append = self._last_append_at.get(conv_id, 0.0)
            if ts_now - last_append < idle_seconds:
                continue
            if bus.conversation_subscriber_count(conv_id) > 0:
                continue
            self._buffers.pop(conv_id, None)
            self._buffer_bytes.pop(conv_id, None)
            self._last_append_at.pop(conv_id, None)
            evicted += 1
        if evicted:
            logger.debug(
                "[replay-buffer] Evicted %d idle conversation(s)", evicted,
            )
        return evicted


# Module-level singleton.
replay_buffer = ReplayBuffer()


async def eviction_loop(
    interval_seconds: float = EVICTION_SWEEP_INTERVAL_SECONDS,
) -> None:
    """Background task that periodically calls :meth:`ReplayBuffer.evict_idle`.

    Spawned from the FastAPI lifespan so the buffer never grows unbounded
    when a conversation is created and then never re-opened.
    """
    while True:
        try:
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            return
        try:
            replay_buffer.evict_idle()
        except Exception:
            logger.exception("[replay-buffer] Idle eviction sweep failed")
