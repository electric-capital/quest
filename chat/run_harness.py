"""Shared execution harness for every entrypoint that drives ``run_conversation_turn``.

Centralizes the lifecycle plumbing that was previously duplicated (and drifting)
across ``chat/realtime/socket.py``, ``chat/wait_handles/resume.py``,
``chat/slack_socket_mode.py``, ``chat/scheduler.py``, ``chat/user_subagent.py``,
and ``chat/inference_api.py``:

* Incremental durable flush (``make_flush_callback``) on ``FLUSH_EVENT_TYPES``
  and optional transient event mirroring (``_publish_transient_event``) onto
  the per-conversation realtime bus.
* Paired ``resume_started`` / ``send_message_finished`` lifecycle envelopes
  and ``run_manager.set_streaming(...)`` toggles (with zero ``await``s between
  the terminal publish and clearing the streaming flag).
* Uniform ``asyncio.CancelledError`` cleanup: saving interrupted SDK history,
  evicting the in-memory chat session, cancelling pending wait handles on
  non-shutdown cancellations (preserving pending handles across server
  restarts), persisting the durable ``"interrupted"`` marker, and final flush.
* Automatic session eviction for terminal one-shot runs (``inference_api``,
  ``user_subagent``, ``scheduler``, finished ``autoproject``).
* Shared completion-nudge loop helper (:func:`drive_completion_nudge_loop`).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Optional, TypeVar

from chat._flush_helper import FLUSH_EVENT_TYPES, make_flush_callback
from chat.run_manager import ActiveRun, run_manager
from chat.storage import utc_timestamp

logger = logging.getLogger(__name__)

T = TypeVar("T")
EventSink = Callable[[dict], Awaitable[None]]
RunTurn = Callable[[str], Awaitable[None]]


def resolve_user_timezone(user: Optional[dict], fallback: str = "UTC") -> str:
    """Resolve the user's configured IANA timezone, falling back to ``fallback``."""
    tz = ((user or {}).get("settings") or {}).get("timezone")
    if isinstance(tz, str) and tz.strip():
        return tz.strip()
    return fallback


async def drive_completion_nudge_loop(
    run_turn: RunTurn,
    *,
    initial_message: str,
    max_nudges: int,
    check_done: Callable[[int, int], Awaitable[bool]],
    prepare_nudge: Callable[[int], Awaitable[str]],
) -> bool:
    """Run an initial turn and nudge up to ``max_nudges`` times until done.

    Args:
        run_turn: Runs one ``run_conversation_turn`` with the given message.
        initial_message: Input for the first turn (``""`` for a resume turn).
        max_nudges: Maximum number of follow-up nudge turns.
        check_done: Async predicate ``(attempt, turn_start_idx) -> bool``.
            Called after each turn; returning ``True`` stops the loop
            (whether completed or cleanly suspended). ``attempt`` is 0 for
            the initial turn, 1..max_nudges for nudge turns.
        prepare_nudge: Async hook ``(attempt) -> nudge_message`` called
            before nudge ``attempt`` (1-indexed) to log/persist the nudge
            notice and return the message text for the next ``run_turn``.

    Returns:
        ``True`` if ``check_done`` returned ``True`` on the initial or a
        nudge turn; ``False`` if all nudges were exhausted without finishing.
    """
    await run_turn(initial_message)
    if await check_done(0, 0):
        return True

    for attempt in range(1, max_nudges + 1):
        nudge_message = await prepare_nudge(attempt)
        await run_turn(nudge_message)
        if await check_done(attempt, attempt):
            return True

    return False


class RunHarness:
    """Unified runtime harness wrapping a conversation run's execution lifecycle."""

    def __init__(
        self,
        *,
        conversation_id: str,
        user_id: int,
        log_prefix: str,
        run_entry: Optional[ActiveRun] = None,
        publish_started: bool = True,
        publish_finished: bool = True,
        mirror_transient: bool = True,
        mark_unread: bool = False,
        user_started: bool = False,
        cancel_wait_handles: bool | Callable[[bool], bool] = True,
        append_interrupted_marker: bool | Callable[[bool], bool] = True,
        evict_session: bool | Callable[[], bool] = False,
        re_raise_cancel: bool = True,
        re_raise_error: bool = False,
        on_cancel: Optional[Callable[[list[dict], bool], Awaitable[None]]] = None,
        on_error: Optional[Callable[[Exception, list[dict]], Awaitable[None]]] = None,
        on_finally: Optional[Callable[[bool, bool], Awaitable[None]]] = None,
        make_flush: Optional[Callable[..., Any]] = None,
        bus_obj: Optional[Any] = None,
        save_interrupted_fn: Optional[Callable[..., Any]] = None,
        remove_session_fn: Optional[Callable[..., Any]] = None,
        cancel_wait_handles_fn: Optional[Callable[..., Awaitable[Any]]] = None,
    ) -> None:
        self.conversation_id = conversation_id
        self.user_id = user_id
        self.log_prefix = log_prefix
        self.run_entry = run_entry
        self.publish_started = publish_started
        self.publish_finished = publish_finished
        self.mirror_transient = mirror_transient
        self.mark_unread = mark_unread
        self.user_started = user_started
        self.cancel_wait_handles = cancel_wait_handles
        self.append_interrupted_marker = append_interrupted_marker
        self.evict_session = evict_session
        self.re_raise_cancel = re_raise_cancel
        self.re_raise_error = re_raise_error
        self.on_cancel = on_cancel
        self.on_error = on_error
        self.on_finally = on_finally
        self._make_flush = make_flush
        self._bus_obj = bus_obj
        self._save_interrupted_fn = save_interrupted_fn
        self._remove_session_fn = remove_session_fn
        self._cancel_wait_handles_fn = cancel_wait_handles_fn

    def _is_shutdown_cancel(self) -> bool:
        entry = self.run_entry or run_manager.get_run(self.conversation_id)
        return entry is not None and entry.cancel_reason == "shutdown"

    def _get_bus(self):
        if self._bus_obj is not None:
            return self._bus_obj
        from chat.realtime.bus import bus
        return bus

    def _save_interrupted(self, messages_out: list[dict]) -> None:
        fn = self._save_interrupted_fn
        if fn is None:
            from chat.routes._helpers import _save_interrupted_sdk_history
            fn = _save_interrupted_sdk_history
        fn(self.user_id, self.conversation_id, messages_out)

    def _remove_session(self) -> None:
        fn = self._remove_session_fn
        if fn is None:
            from chat.gemini_api.session import remove_chat_session
            fn = remove_chat_session
        fn(self.user_id, self.conversation_id)

    async def _cancel_wait_handles(self) -> None:
        fn = self._cancel_wait_handles_fn
        if fn is None:
            from chat.gemini_api.session import (
                cancel_pending_wait_handles_for_conversation,
            )
            fn = cancel_pending_wait_handles_for_conversation
        await fn(self.user_id, self.conversation_id)

    async def run(
        self,
        drive: Callable[[list[dict], EventSink], Awaitable[T]],
    ) -> Optional[T]:
        """Execute ``drive(messages_out, on_event)`` under unified lifecycle handling."""
        from chat.realtime.socket import _publish_transient_event

        conv_id = self.conversation_id
        messages_out: list[dict] = []
        make_flush_fn = self._make_flush or make_flush_callback
        flush, _ = make_flush_fn(
            conv_id, messages_out, log_prefix=self.log_prefix,
        )

        async def on_event(event: dict) -> None:
            if event.get("type") in FLUSH_EVENT_TYPES:
                await flush()
            if self.mirror_transient:
                try:
                    _publish_transient_event(conv_id, event)
                except Exception:
                    logger.debug(
                        "%s publish_transient_event failed "
                        "(conversation=%s, type=%s)",
                        self.log_prefix, conv_id, event.get("type"),
                        exc_info=True,
                    )

        bus = self._get_bus()

        # Mark streaming BEFORE publishing ``resume_started`` so a subscribe
        # ack computed right after observes ``run_active: true``.
        run_manager.set_streaming(conv_id, True, entry=self.run_entry)
        if self.publish_started:
            from chat.realtime import events as realtime_events
            try:
                bus.publish_to_conversation(
                    conv_id, realtime_events.make_resume_started(conv_id),
                )
            except Exception:
                logger.debug(
                    "%s publish resume_started failed (conversation=%s)",
                    self.log_prefix, conv_id, exc_info=True,
                )

        interrupted = False
        run_failed = False
        is_shutdown = False
        result: Optional[T] = None

        try:
            result = await drive(messages_out, on_event)
        except asyncio.CancelledError:
            interrupted = True
            is_shutdown = self._is_shutdown_cancel()
            logger.info(
                "%s Run cancelled (conversation=%s, shutdown=%s)",
                self.log_prefix, conv_id, is_shutdown,
            )
            try:
                self._save_interrupted(messages_out)
                self._remove_session()
                # Preserve pending wait handles across server shutdowns so
                # suspended conversations resume after restart.
                should_cancel_handles = (
                    self.cancel_wait_handles(is_shutdown)
                    if callable(self.cancel_wait_handles)
                    else (bool(self.cancel_wait_handles) and not is_shutdown)
                )
                if should_cancel_handles:
                    await self._cancel_wait_handles()
            except Exception:
                logger.exception(
                    "%s Interrupted-cancel cleanup failed (conversation=%s)",
                    self.log_prefix, conv_id,
                )
            if self.on_cancel is not None:
                try:
                    await self.on_cancel(messages_out, is_shutdown)
                except Exception:
                    logger.exception(
                        "%s on_cancel hook failed (conversation=%s)",
                        self.log_prefix, conv_id,
                    )
            if self.re_raise_cancel:
                raise
        except Exception as exc:
            run_failed = True
            logger.exception(
                "%s Run failed (conversation=%s)",
                self.log_prefix, conv_id,
            )
            if self.on_error is not None:
                try:
                    await self.on_error(exc, messages_out)
                except Exception:
                    logger.exception(
                        "%s on_error hook failed (conversation=%s)",
                        self.log_prefix, conv_id,
                    )
            if self.re_raise_error:
                raise
        finally:
            if interrupted:
                should_append = (
                    self.append_interrupted_marker(is_shutdown)
                    if callable(self.append_interrupted_marker)
                    else bool(self.append_interrupted_marker)
                )
                if should_append:
                    messages_out.append({
                        "type": "interrupted",
                        "timestamp": utc_timestamp(),
                    })
            try:
                await flush()
            except Exception:
                logger.exception(
                    "%s Final flush failed (conversation=%s)",
                    self.log_prefix, conv_id,
                )

            should_evict = (
                self.evict_session()
                if callable(self.evict_session)
                else bool(self.evict_session)
            )
            if should_evict and not interrupted:
                try:
                    self._remove_session()
                except Exception:
                    logger.debug(
                        "%s Session eviction failed (conversation=%s)",
                        self.log_prefix, conv_id, exc_info=True,
                    )

            if self.mark_unread and not interrupted:
                from chat.unread import mark_unread_after_run
                await mark_unread_after_run(
                    conv_id, user_started=self.user_started,
                )

            if self.on_finally is not None:
                try:
                    await self.on_finally(interrupted, run_failed)
                except Exception:
                    logger.debug(
                        "%s on_finally hook failed (conversation=%s)",
                        self.log_prefix, conv_id, exc_info=True,
                    )

            # Terminal lifecycle publish + clearing the streaming flag MUST
            # happen in the same event-loop step (no ``await`` in between)
            # so a subscribe ack never sees a finished run as live.
            if self.publish_finished:
                from chat.realtime import events as realtime_events
                try:
                    bus.publish_to_conversation(
                        conv_id,
                        realtime_events.make_send_message_finished(
                            conv_id,
                            interrupted=interrupted,
                            error=run_failed,
                        ),
                    )
                except Exception:
                    logger.debug(
                        "%s publish send_message_finished failed "
                        "(conversation=%s)",
                        self.log_prefix, conv_id, exc_info=True,
                    )
            run_manager.set_streaming(conv_id, False, entry=self.run_entry)

        return result
