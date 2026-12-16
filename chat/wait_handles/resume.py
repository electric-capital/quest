"""Headless resume of a conversation suspended on a wait sentinel.

When a wait handle is resolved by an HTTP caller (or the Slack socket
worker) after the suspended dispatch arm is gone, this module kicks off
a fresh ``run_conversation_turn`` task that picks up the dangling tool_use and
closes it via the resume path's DB re-query.

These suspend sentinels feed into here:
* ``wait_for_handles`` (web confirm-action / generic wait flow)
* ``send_slack_reply_and_get_response`` (Slack-driven thread suspend)
* ``create_action_request`` (web action-request Approve / Revise; a Stop
  resolves the handle but deliberately kicks NO resume -- see
  ``_stopped_handle_ids``)
* ``request_service_connection`` (web inline connect card)
* ``ask_autoproject_question`` (an AutoProject run's question, answered from
  the AutoProject page)

For Slack-origin conversations the resume reads the conversation's
stored ``origin`` and the matching ``slack_conversations`` row so the
restarted ``run_conversation_turn`` boots with the right tools and
``slack_context``; otherwise the model would re-enter web mode and have
no way to reply to the user in Slack.
"""

import asyncio
import logging
from typing import Optional

from chat._flush_helper import make_flush_callback
from chat.run_harness import RunHarness, resolve_user_timezone
from chat.run_manager import ActiveRun, run_manager

logger = logging.getLogger(__name__)


def get_active_resume(conversation_id: str) -> Optional[asyncio.Task]:
    """Return the in-flight resume task for a conversation, if any.

    Delegates to :data:`chat.run_manager.run_manager`.
    """
    entry = run_manager.get_run(conversation_id)
    if (
        entry is not None
        and entry.origin == "resume"
        and entry.task is not None
        and not entry.task.done()
    ):
        return entry.task
    return None


def is_resuming(conversation_id: str) -> bool:
    """Return True if a resume task for this conversation is in flight."""
    return get_active_resume(conversation_id) is not None


def is_resume_streaming(conversation_id: str) -> bool:
    """True while a resume run is streaming on this conversation (between
    its ``resume_started`` and ``send_message_finished`` publishes)."""
    entry = run_manager.get_run(conversation_id)
    return (
        entry is not None
        and entry.origin == "resume"
        and entry.is_streaming_live()
    )


def _pending_tool_uses(conversation_id: str) -> list[tuple[str, str, dict]]:
    """Return the dangling ``(tool_id, name, args)`` tool_uses at the end of
    the conversation's ``sdk_history.json``.

    Delegates to the provider for inspecting the saved transcript so the
    quirks of each SDK's serialization (e.g. Gemini splitting one
    assistant turn across multiple Content entries) live in one place.
    Returns ``[]`` if the file is missing, the provider is unknown, or the
    check raises -- callers treat an empty list as "nothing to drive."
    """
    from chat.gemini_api.history import _load_sdk_history
    from chat.llm.config import get_provider_instance

    try:
        loaded = _load_sdk_history(conversation_id)
    except Exception:
        logger.debug(
            "[wait-resume] sdk_history load failed for %s",
            conversation_id, exc_info=True,
        )
        return []
    if loaded is None:
        return []
    history, provider_name = loaded
    if not history:
        return []

    try:
        provider = get_provider_instance(provider_name)
    except Exception:
        logger.debug(
            "[wait-resume] unknown provider %r for conversation %s",
            provider_name, conversation_id, exc_info=True,
        )
        return []

    try:
        return list(provider.get_pending_tool_use_args_from_history(history))
    except Exception:
        logger.debug(
            "[wait-resume] pending tool_use inspection failed for %s",
            conversation_id, exc_info=True,
        )
        return []


def _conversation_has_dangling_wait(conversation_id: str) -> bool:
    """Heuristic check: does sdk_history.json end on a suspendable tool use?

    Recognises every suspend-by-sentinel case:
    * ``wait_for_handles`` (web confirm-action / generic wait flow)
    * ``send_slack_reply_and_get_response`` (Slack-driven thread suspend)
    * ``create_action_request`` (web action-request Approve / Revise / Stop)
    * ``request_service_connection`` (web inline connect card)
    * ``ask_autoproject_question`` (an AutoProject run's question; top-level or
      through ``tool_call``)

    Returns False if the file is missing, the provider is unknown, or the
    check raises -- the caller treats False as "no resume needed."
    """
    pending = _pending_tool_uses(conversation_id)
    for _tid, name, args in pending:
        if name in (
            "wait_for_handles",
            "send_slack_reply_and_get_response",
            "create_action_request",
            "return_to_caller",
            "ask_autoproject_question",
        ):
            return True
        if name == "tool_call" and (args or {}).get("tool_name") in (
            "wait_for_handles", "request_service_connection",
            "ask_autoproject_question",
        ):
            return True
    return False


def _conversation_has_dangling_slack_reply(conversation_id: str) -> bool:
    """Like :func:`_conversation_has_dangling_wait`, but specifically for
    ``send_slack_reply_and_get_response`` -- used by Slack dispatch /
    resume tasks to decide whether the model is still in a user-wait
    suspend (in which case Slack already cleared the typing indicator)
    versus actually finished (in which case we must clear the indicator
    to avoid a stale "Quest is working..." sticking after the run).
    """
    return any(
        name == "send_slack_reply_and_get_response"
        for _tid, name, _args in _pending_tool_uses(conversation_id)
    )


# Wait-handle kinds whose row is created BY the dangling tool_use itself
# (row.tool_id == tool_use id), so a still-pending row means that
# specific tool_use has nothing to be closed with yet. ``wait_for_handles``
# is deliberately absent: its rows belong to other tools and its contract
# is "return when ANY resolves."
_ONE_ROW_PER_TOOL_USE_KINDS = frozenset({
    "action_request", "slack_reply", "service_connection", "autoproject_question",
})


async def _unresolved_blocking_handle_ids(
    user_id: int, conversation_id: str,
) -> list[str]:
    """Ids of still-pending wait handles that a resume would have to close
    with a ``still_waiting`` marker.

    A parallel tool-call batch can leave SEVERAL dangling card tool_uses
    on disk (``create_action_request``, ``request_service_connection``,
    ``ask_autoproject_question``), one card each -- e.g. an AutoProject run's question and
    an approval card pending at once. Resolving the first card must NOT
    resume the conversation -- the resume bucket would close the other
    cards' tool_uses with ``still_waiting`` and the model would carry on
    without their verdicts. This returns the pending rows of the
    :data:`_ONE_ROW_PER_TOOL_USE_KINDS` kinds whose ``tool_id`` is one of
    the dangling tool_uses; the resume proceeds only when it is empty.
    Scoping by dangling tool_id keeps a stale row from a long-gone turn
    from wedging the conversation.
    """
    from db import tool_wait_handle_store

    pending_rows = await tool_wait_handle_store.list_pending_for_conversation(
        user_id, conversation_id,
    )
    if not pending_rows:
        return []
    dangling_ids = {
        tid for tid, _name, _args in _pending_tool_uses(conversation_id) if tid
    }
    if not dangling_ids:
        return []
    return [
        row["id"] for row in pending_rows
        if row.get("kind") in _ONE_ROW_PER_TOOL_USE_KINDS
        and row.get("tool_id") in dangling_ids
    ]


async def _stopped_handle_ids(
    user_id: int, conversation_id: str,
) -> list[str]:
    """Ids of ``stopped`` wait handles whose tool_use is still dangling.

    Stop (the action-request card's third button) halts the conversation
    loop: the handle is terminal so the composer unlocks, but the model
    must NOT wake up headlessly -- its dangling ``create_action_request``
    tool_use is closed only by the user's next message, with that message
    appended in the same turn (see the resume bucket in
    ``run_conversation_turn``). A stray resume kick (e.g. the deferred
    re-kick after an earlier sibling approval) would otherwise resume the
    model with no user input. Scoped by dangling tool_id like
    :func:`_unresolved_blocking_handle_ids`.
    """
    from db import tool_wait_handle_store
    from db.models import ToolWaitHandleStatus

    dangling_ids = [
        tid for tid, _name, _args in _pending_tool_uses(conversation_id) if tid
    ]
    stopped: list[str] = []
    for tool_id in dangling_ids:
        row = await tool_wait_handle_store.get_handle_by_tool_id(
            user_id, conversation_id, tool_id,
        )
        if row is not None and row.get("status") == ToolWaitHandleStatus.STOPPED:
            stopped.append(row["id"])
    return stopped


def _routine_already_completed(conversation_id: str) -> bool:
    """True if the conversation's saved transcript already contains a
    ``routine_completed`` tool call (so a resumed card belongs to a later
    user follow-up rather than the initial routine run)."""
    from chat.routine_runs import routine_completed_called
    from chat.storage import ChatStorage

    try:
        data = ChatStorage.get_conversation(conversation_id) or {}
        messages = data.get("messages") or []
    except Exception:
        return False
    return isinstance(messages, list) and routine_completed_called(messages)


async def _run_resume(
    app,
    user: dict,
    conversation_id: str,
    *,
    run_entry: Optional[ActiveRun] = None,
) -> None:
    """Drive one ``run_conversation_turn`` continuation with no fresh user input.

    Picks up the conversation's stored ``origin``, ``thinking_effort``,
    routine/AutoProject drivers, and the user's configured timezone so a
    resumed turn preserves the original run's full configuration.
    """
    from chat.gemini_api import run_conversation_turn
    from db.conversation_store import get_conversation_meta

    # Multi-card gate: hold the continuation while any sibling card of a
    # parallel card batch (approval, connect, AutoProject question) is still
    # pending. Best-effort -- a failing check falls through to the
    # pre-gate behavior. Runs BEFORE RunHarness so a held resume publishes
    # nothing and the composer stays locked on the remaining handles.
    try:
        still_pending = await _unresolved_blocking_handle_ids(
            user["id"], conversation_id,
        )
    except Exception:
        logger.debug(
            "[wait-resume] pending-handle gate failed (conversation=%s)",
            conversation_id, exc_info=True,
        )
        still_pending = []
    if still_pending:
        logger.info(
            "[wait-resume] Holding resume for conversation %s: %d "
            "dangling tool_use(s) still have pending wait handles (%s)",
            conversation_id, len(still_pending), still_pending,
        )
        return

    # Stop gate: a stopped card means "wait for the user's next message",
    # never a headless wake-up. Best-effort like the gate above.
    try:
        stopped = await _stopped_handle_ids(user["id"], conversation_id)
    except Exception:
        logger.debug(
            "[wait-resume] stopped-handle gate failed (conversation=%s)",
            conversation_id, exc_info=True,
        )
        stopped = []
    if stopped:
        logger.info(
            "[wait-resume] Holding resume for conversation %s: %d "
            "dangling tool_use(s) were stopped by the user (%s); waiting "
            "for the next user message", conversation_id, len(stopped), stopped,
        )
        return

    origin = "web"
    slack_context: Optional[dict] = None
    suspended_for_slack_reply = False
    final_autoproject_run: Optional[dict] = None

    def _should_evict_session() -> bool:
        if final_autoproject_run is None:
            return False
        from chat.autoprojects.constants import AUTOPROJECT_RUN_FINISHED_STATUSES
        return final_autoproject_run.get("status") in AUTOPROJECT_RUN_FINISHED_STATUSES

    async def _drive(messages_out: list[dict], on_event) -> None:
        nonlocal origin, slack_context, suspended_for_slack_reply, final_autoproject_run

        meta = await get_conversation_meta(user["id"], conversation_id)
        if meta is None:
            # Deleted while the resume was being scheduled. Without the row
            # its project and AutoProject are unknown, and a public
            # conversation must never resume as a private one.
            logger.warning(
                "[wait-resume] conversation %s no longer exists; not resuming",
                conversation_id,
            )
            return
        model = meta.get("model")
        thinking_effort = meta.get("thinking_effort")
        project_id = meta.get("project_id")
        routine_id = meta.get("routine_id")
        autoproject_id = meta.get("autoproject_id")
        origin = meta.get("origin") or "web"
        user_tz = resolve_user_timezone(user)

        if origin == "slack":
            try:
                from chat.slack_conversation_store import (
                    get_slack_conversation_by_id,
                )
                slack_row = await get_slack_conversation_by_id(conversation_id)
            except Exception:
                logger.exception(
                    "[wait-resume] Failed to look up slack_conversations row "
                    "for conversation %s; falling back to web-mode resume",
                    conversation_id,
                )
                slack_row = None
            if slack_row is not None:
                slack_context = {
                    "channel_id": slack_row.get("slack_channel_id", ""),
                    "thread_ts": slack_row.get("slack_thread_ts", ""),
                }
            else:
                logger.error(
                    "[wait-resume] origin=slack but no slack_conversations row "
                    "found for conversation %s; cannot dispatch Slack resume",
                    conversation_id,
                )
                return

            from chat import slack_driven_runtime
            if slack_context is not None:
                try:
                    await slack_driven_runtime.set_typing(
                        slack_context.get("channel_id", ""),
                        slack_context.get("thread_ts", ""),
                        "Quest is working...",
                    )
                except Exception:
                    logger.debug(
                        "[wait-resume] set_typing on resume start failed",
                        exc_info=True,
                    )

        # Load per-conversation flags so a resumed turn honors the same opt-in
        # behaviors (e.g. nested_subagents) as the original turn. Best-effort.
        from db.conversation_store import get_conversation_flags
        try:
            resumed_flags = await get_conversation_flags(conversation_id)
        except Exception:
            logger.debug(
                "[wait-resume] get_conversation_flags failed (conversation=%s)",
                conversation_id, exc_info=True,
            )
            resumed_flags = []

        async def run_turn(message: str) -> None:
            await run_conversation_turn(
                app=app,
                user=user,
                message=message,
                conversation_id=conversation_id,
                timezone=user_tz,
                model=model,
                on_event=on_event,
                messages_out=messages_out,
                project_id=project_id,
                routine_id=routine_id,
                origin=origin,
                slack_context=slack_context,
                flags=resumed_flags or None,
                thinking_effort=thinking_effort,
                autoproject_id=autoproject_id,
            )

        autoproject_run: Optional[dict] = None
        if autoproject_id:
            from db.autoproject_store import get_run_by_conversation
            autoproject_run = await get_run_by_conversation(conversation_id)
            if autoproject_run is None:
                logger.warning(
                    "[wait-resume] AutoProject conversation %s has no run row; "
                    "resuming without the AutoProject run driver", conversation_id,
                )

        if autoproject_run is not None:
            from chat.autoprojects.runs import drive_autoproject_run
            final_autoproject_run = await drive_autoproject_run(
                run_turn,
                run=autoproject_run,
                prompt=None,
                messages_out=messages_out,
                on_event=on_event,
                log_prefix="[wait-resume]",
                user=user,
            )
        elif routine_id and not await asyncio.to_thread(
            _routine_already_completed, conversation_id,
        ):
            from chat.routine_runs import drive_routine_run
            await drive_routine_run(
                run_turn,
                prompt="",
                messages_out=messages_out,
                on_event=on_event,
                conversation_id=conversation_id,
                log_prefix="[wait-resume]",
            )
        else:
            await run_turn("")

        if origin == "slack":
            try:
                suspended_for_slack_reply = (
                    _conversation_has_dangling_slack_reply(conversation_id)
                )
            except Exception:
                suspended_for_slack_reply = False

    async def _on_finally(_interrupted: bool, _run_failed: bool) -> None:
        if origin == "slack" and not suspended_for_slack_reply and slack_context is not None:
            try:
                from chat import slack_driven_runtime
                await slack_driven_runtime.set_typing(
                    slack_context.get("channel_id", ""),
                    slack_context.get("thread_ts", ""),
                    "",
                )
            except Exception:
                logger.debug(
                    "[wait-resume] set_typing clear on resume end failed",
                    exc_info=True,
                )

    harness = RunHarness(
        conversation_id=conversation_id,
        user_id=user["id"],
        log_prefix="[wait-resume]",
        run_entry=run_entry,
        publish_started=True,
        publish_finished=True,
        mirror_transient=True,
        mark_unread=True,
        user_started=False,
        cancel_wait_handles=True,
        evict_session=_should_evict_session,
        re_raise_cancel=True,
        re_raise_error=False,
        on_finally=_on_finally,
        make_flush=make_flush_callback,
    )
    await harness.run(_drive)


def maybe_kick_resume(
    app, user: dict, conversation_id: str,
) -> Optional[asyncio.Task]:
    """Start a headless resume task if one is not already running.

    Returns the task (newly created or pre-existing resume task), or None
    when deferred behind another active run or when no resume is
    appropriate (e.g. saved history has no dangling wait_for_handles).

    Safe to call from any HTTP handler: the heavy work runs on the asyncio
    loop after the request returns.
    """
    existing = run_manager.get_run(conversation_id)
    if existing is not None:
        # Defer until the active run (whether another resume, a WS send, a
        # scheduled routine, or a Slack turn) finishes, then re-check so a
        # resolution arriving mid-unwind is never dropped.
        run_manager.add_done_callback(
            conversation_id,
            lambda: maybe_kick_resume(app, user, conversation_id),
        )
        if existing.origin == "resume":
            return existing.task
        logger.info(
            "[wait-resume] Run (%s) active for conversation %s; deferring "
            "resume until it completes",
            existing.origin, conversation_id,
        )
        return None

    if not _conversation_has_dangling_wait(conversation_id):
        return None

    entry = run_manager.reserve(
        conversation_id, origin="resume", user_id=user["id"], streaming=False,
    )
    if entry is None:
        return None

    task = asyncio.create_task(
        _run_resume(app, user, conversation_id, run_entry=entry)
    )
    run_manager.attach_task(entry, task, streaming=False)
    logger.info(
        "[wait-resume] Kicked headless resume for conversation %s",
        conversation_id,
    )
    return task
