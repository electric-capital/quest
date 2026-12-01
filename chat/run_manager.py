"""Single-source-of-truth registry for active conversation runs.

Every entrypoint that drives ``run_conversation_turn`` -- persistent-WS
``send_message``, headless wait-handle resumes, Slack Socket Mode runs,
scheduled routine runs, cross-user subagent runs, and one-shot inference API
runs -- reserves its ``conversation_id`` here before crossing any ``await``.

One registry keyed by ``conversation_id`` gives the whole runtime:

* **Atomic per-conversation mutual exclusion**: ``reserve()`` checks and
  claims ``conversation_id`` synchronously with zero ``await``s in between,
  closing the WS send TOCTOU race and cross-origin collisions (e.g. a user
  send colliding with a scheduled routine or wait-handle resume).
* **Unified liveness reporting**: ``is_run_active(conv_id)`` drives the WS
  ``subscribed`` ack ``run_active`` reconciliation across every run kind,
  counting a run only while it is actively streaming (between its start and
  ``send_message_finished``). ``has_active_run(conv_id)`` includes reserved
  and held-resume entries for mutual exclusion and compaction guards.
* **Unified cancellation**: ``cancel_run(conv_id)`` stops any in-flight run
  on that conversation regardless of which entrypoint spawned it.
* **Complete shutdown draining**: ``shutdown_all(timeout=...)`` cancels and
  awaits every active conversation run (plus pre-conversation pending tasks
  such as freshly spawned scheduler tasks) during FastAPI lifespan teardown.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

# Default bounded wait when draining all active runs at server shutdown.
DEFAULT_SHUTDOWN_TIMEOUT_SECONDS = 10.0


@dataclass
class ActiveRun:
    """Bookkeeping for one reserved or running conversation turn."""

    conversation_id: str
    origin: str
    user_id: Optional[int] = None
    task: Optional[asyncio.Task] = None
    streaming: bool = False
    cancel_reason: Optional[str] = None
    meta: dict[str, Any] = field(default_factory=dict)
    done_callbacks: list[Callable[[], None]] = field(default_factory=list)

    def is_live(self) -> bool:
        """True while the reservation is held or its task has not finished."""
        return self.task is None or not self.task.done()

    def is_streaming_live(self) -> bool:
        """True while the run is actively streaming to observers."""
        return self.streaming and self.task is not None and not self.task.done()


class ConversationRunManager:
    """Per-process coordinator for active conversation runs."""

    def __init__(self) -> None:
        self._runs: dict[str, ActiveRun] = {}
        # Tasks that have been spawned but have not yet allocated a
        # conversation_id (e.g. a scheduler task still fetching the user or
        # creating its conversation row). Tracked so shutdown_all() cancels
        # them too.
        self._pending_tasks: set[asyncio.Task] = set()

    def _reap_if_done(self, conversation_id: str) -> Optional[ActiveRun]:
        """Return the active entry if still live; reap and fire callbacks if done."""
        entry = self._runs.get(conversation_id)
        if entry is None:
            return None
        if not entry.is_live():
            self.release(conversation_id, entry)
            return None
        return entry

    def reserve(
        self,
        conversation_id: str,
        *,
        origin: str,
        user_id: Optional[int] = None,
        task: Optional[asyncio.Task] = None,
        streaming: bool = False,
        meta: Optional[dict[str, Any]] = None,
    ) -> Optional[ActiveRun]:
        """Atomically claim ``conversation_id`` if no live run holds it.

        Synchronous by design: callers must invoke this before any ``await``
        that mutates conversation state or spawns a run task. Returns the
        new :class:`ActiveRun` on success, or ``None`` if another live run
        already owns ``conversation_id``.
        """
        if self._reap_if_done(conversation_id) is not None:
            return None
        entry = ActiveRun(
            conversation_id=conversation_id,
            origin=origin,
            user_id=user_id,
            task=task,
            streaming=streaming,
            meta=dict(meta) if meta else {},
        )
        self._runs[conversation_id] = entry
        if task is not None:
            self._wire_task_release(entry, task)
        return entry

    def attach_task(
        self,
        entry: ActiveRun,
        task: asyncio.Task,
        *,
        streaming: Optional[bool] = None,
    ) -> None:
        """Bind a spawned ``asyncio.Task`` to an existing reservation."""
        if self._runs.get(entry.conversation_id) is not entry:
            return
        entry.task = task
        if streaming is not None:
            entry.streaming = streaming
        self._wire_task_release(entry, task)

    def _wire_task_release(self, entry: ActiveRun, task: asyncio.Task) -> None:
        def _on_done(_t: asyncio.Task, cid: str = entry.conversation_id, e: ActiveRun = entry) -> None:
            self.release(cid, e)

        task.add_done_callback(_on_done)

    def set_streaming(
        self,
        conversation_id: str,
        streaming: bool,
        *,
        entry: Optional[ActiveRun] = None,
    ) -> None:
        """Toggle whether the active run is currently streaming to clients."""
        current = self._runs.get(conversation_id)
        if current is None:
            return
        if entry is not None and current is not entry:
            return
        current.streaming = streaming

    def release(
        self,
        conversation_id: str,
        entry: Optional[ActiveRun] = None,
    ) -> None:
        """Release the active reservation and invoke any registered callbacks."""
        current = self._runs.get(conversation_id)
        if current is None:
            return
        if entry is not None and current is not entry:
            return
        self._runs.pop(conversation_id, None)
        current.streaming = False
        callbacks = current.done_callbacks[:]
        current.done_callbacks.clear()
        for cb in callbacks:
            try:
                cb()
            except Exception:
                logger.exception(
                    "[run-manager] done callback failed (conversation=%s)",
                    conversation_id,
                )

    def get_run(self, conversation_id: str) -> Optional[ActiveRun]:
        """Return the live :class:`ActiveRun` for ``conversation_id``, if any."""
        return self._reap_if_done(conversation_id)

    def has_active_run(self, conversation_id: str) -> bool:
        """True if any live run or pre-spawn reservation holds ``conversation_id``."""
        return self._reap_if_done(conversation_id) is not None

    def is_run_active(self, conversation_id: str) -> bool:
        """True while a run is actively streaming on ``conversation_id``.

        Used by the persistent-WS ``subscribed`` ack so reconnecting tabs
        reconcile their streaming/stop state. Pre-spawn reservations and held
        wait-handle resumes (which have not published ``resume_started``)
        return ``False``.
        """
        entry = self._reap_if_done(conversation_id)
        return entry is not None and entry.is_streaming_live()

    def add_done_callback(
        self,
        conversation_id: str,
        callback: Callable[[], None],
    ) -> bool:
        """Register ``callback`` to fire when the current run releases.

        Works both during the pre-task reservation window and after a task
        is attached. Returns ``True`` if a live run was found and the
        callback registered, ``False`` if ``conversation_id`` is idle.
        """
        entry = self._reap_if_done(conversation_id)
        if entry is None:
            return False
        entry.done_callbacks.append(callback)
        return True

    def track_pending_task(self, task: asyncio.Task) -> None:
        """Track a pre-conversation task so shutdown drains it too."""
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    def cancel_run(
        self,
        conversation_id: str,
        *,
        reason: str = "user_stop",
    ) -> list[asyncio.Task]:
        """Cancel the in-flight run for ``conversation_id``, if any.

        Returns the list of cancelled asyncio tasks (0 or 1) so callers
        about to delete the conversation can await them.
        """
        entry = self._reap_if_done(conversation_id)
        if entry is None:
            return []
        entry.cancel_reason = reason
        task = entry.task
        if task is not None and not task.done():
            task.cancel()
            return [task]
        return []

    async def shutdown_all(
        self,
        *,
        timeout: float = DEFAULT_SHUTDOWN_TIMEOUT_SECONDS,
        origins: Optional[Iterable[str]] = None,
    ) -> int:
        """Cancel and drain active runs (optionally filtered by ``origins``).

        Sets ``cancel_reason = "shutdown"`` on every cancelled entry so run
        handlers know not to cancel durable wait handles that should survive
        a restart. Waits up to ``timeout`` seconds for tasks to finish their
        interrupted-save and final-flush cleanup.
        """
        origin_filter = set(origins) if origins is not None else None
        tasks: list[asyncio.Task] = []
        seen_tasks: set[asyncio.Task] = set()

        for cid, entry in list(self._runs.items()):
            if origin_filter is not None and entry.origin not in origin_filter:
                continue
            if not entry.is_live():
                self.release(cid, entry)
                continue
            entry.cancel_reason = "shutdown"
            task = entry.task
            if task is not None and not task.done() and task not in seen_tasks:
                task.cancel()
                tasks.append(task)
                seen_tasks.add(task)

        # Include pre-conversation pending tasks on full shutdown or when
        # draining scheduler runs.
        if origin_filter is None or "scheduler" in origin_filter:
            for task in list(self._pending_tasks):
                if not task.done() and task not in seen_tasks:
                    task.cancel()
                    tasks.append(task)
                    seen_tasks.add(task)

        if not tasks:
            return 0

        logger.info(
            "[run-manager] Shutting down %d active run task(s) (origins=%s)",
            len(tasks), sorted(origin_filter) if origin_filter else "all",
        )
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            logger.warning(
                "[run-manager] %d run task(s) did not finish within %.1fs during shutdown",
                len(pending), timeout,
            )
        else:
            logger.info(
                "[run-manager] Shutdown drained %d run task(s) cleanly",
                len(done),
            )
        return len(tasks)

    def active_count(self) -> int:
        """Number of currently live conversation runs (for diagnostics/tests)."""
        for cid in list(self._runs.keys()):
            self._reap_if_done(cid)
        return len(self._runs)

    def clear(self) -> None:
        """Reset all tracked runs and pending tasks (for test isolation)."""
        self._runs.clear()
        self._pending_tasks.clear()


# Module-level singleton shared across all run entrypoints.
run_manager = ConversationRunManager()
