"""Runtime for cross-user subagent runs (run_user_subagent action requests).

When user A approves a ``run_user_subagent`` action request, a new
conversation with ``origin="user_subagent"`` is created in target user B's
account and driven headlessly through ``run_conversation_turn`` by this module
(mirroring ``chat/wait_handles/resume.py``). The subagent runs with B's
credentials and a restricted toolset (no action requests, no sub-agent
spawning) plus one extra tool, ``return_to_caller``, whose dispatch arm
creates a ``subagent_return`` action-request card for B to approve.

Lifecycle transitions live on the ``user_subagent_runs`` row
(db/user_subagent_run_store.py):

* ``running``          -- this module is (or will be) driving the loop
* ``awaiting_return``  -- suspended on a subagent_return card
* ``returned``         -- B approved; response + files delivered to A
* ``denied``           -- B hard-denied the return call (no feedback)
* ``failed``           -- exception, or the model never called
                          return_to_caller despite a nudge

The caller side blocks on a ``user_subagent`` wait handle in A's
conversation (via ``wait_for_handles``); :func:`resolve_caller_handle`
flips it and kicks a headless resume of A's conversation.
"""

import asyncio
import logging
from typing import Optional

from chat.run_harness import (
    RunHarness,
    drive_completion_nudge_loop,
    resolve_user_timezone,
)
from chat.run_manager import ActiveRun, run_manager
from db.models import ToolWaitHandleStatus, UserSubagentRunStatus

logger = logging.getLogger(__name__)

# App reference set at startup (quest.py lifespan) so handler execute()
# paths and this module's background tasks can kick headless resumes.
# Mirrors chat/slack_driven_runtime.py.
_app_ref = None

# How many times to remind the model to call return_to_caller when a loop
# ends without either a suspend or a terminal status.
_MAX_RETURN_NUDGES = 1

_NUDGE_MESSAGE = (
    "You ended your turn without calling return_to_caller. You MUST finish "
    "this subagent run by calling return_to_caller(response=..., files=[...]) "
    "with your findings (files are optional). If you cannot complete the "
    "task, call return_to_caller with a response explaining why."
)


def set_app_ref(app) -> None:
    """Install the FastAPI app reference for headless run/resume kicks."""
    global _app_ref
    _app_ref = app


def start_run(run: dict) -> Optional[asyncio.Task]:
    """Spawn the background task driving a freshly-created subagent run.

    Called from RunUserSubagentHandler.execute() right after the run row,
    conversation, and caller-side wait handle exist. Returns the task, or
    None when one is already in flight for this run id.
    """
    return _spawn(run, run["prompt"])


def resume_run_after_revise(run: dict) -> Optional[asyncio.Task]:
    """Continue a run after the target user clicked Revise on its card.

    The action_request_routes deny branch has already resolved the
    B-side handle with the feedback; driving ``run_conversation_turn`` with an
    empty message lets the resume bucket close the dangling
    ``return_to_caller`` tool_use with that verdict, so the model sees
    the feedback and can propose another return call. Driven here (with
    the generic resume kick suppressed) so the ended-without-return
    nudge/fail lifecycle applies to revised loops too.
    """
    return _spawn(run, None)


def _spawn(run: dict, message: Optional[str]) -> Optional[asyncio.Task]:
    conversation_id = run["subagent_conversation_id"]
    entry = run_manager.reserve(
        conversation_id,
        origin="user_subagent",
        user_id=run.get("target_user_id"),
        streaming=False,
        meta={"run_id": run["id"]},
    )
    if entry is None:
        return None
    task = asyncio.create_task(_drive_run(run, message, run_entry=entry))
    run_manager.attach_task(entry, task, streaming=False)
    return task


async def resolve_caller_handle(
    run: dict, new_status: str, response: dict,
) -> Optional[dict]:
    """Flip the caller-side ``user_subagent`` wait handle and wake user A.

    Resolves the handle row (first write wins), publishes
    ``wait_handle_resolved`` on the caller's per-user channel so their
    composer unlocks, and kicks a headless resume of the caller
    conversation so a suspended ``wait_for_handles`` closes with this
    response. Returns the updated handle row, or None when it was already
    resolved (timed out / cancelled) -- callers decide what that means.
    """
    from chat.wait_handles import resume as wait_resume
    from chat.wait_handles.publish import publish_wait_handle_resolved
    from db import tool_wait_handle_store
    from db.user_store import get_user_by_id

    updated = await tool_wait_handle_store.resolve_handle(
        run["wait_handle_id"],
        new_status=new_status,
        response=response,
        correlation_kind="user_subagent_run",
        correlation_id=run["id"],
        user_id=run["caller_user_id"],
    )
    if updated is None:
        logger.info(
            "[user-subagent] Caller handle %s for run %s was already "
            "resolved; not delivering %s",
            run["wait_handle_id"], run["id"], response.get("status"),
        )
        return None

    publish_wait_handle_resolved(
        run["caller_user_id"], updated,
        response=response, default_kind="user_subagent",
        conversation_id=run["caller_conversation_id"],
    )

    caller = await get_user_by_id(run["caller_user_id"])
    if caller is None:
        logger.warning(
            "[user-subagent] Caller user %s not found; cannot kick resume "
            "for conversation %s",
            run["caller_user_id"], run["caller_conversation_id"],
        )
        return updated
    try:
        wait_resume.maybe_kick_resume(
            _app_ref, caller, run["caller_conversation_id"],
        )
    except Exception:
        logger.exception(
            "[user-subagent] Failed to kick caller resume (run=%s, "
            "conversation=%s)", run["id"], run["caller_conversation_id"],
        )
    return updated


async def fail_run(run: dict, error: str) -> None:
    """Mark a run failed and deliver the failure to the caller."""
    from db.user_subagent_run_store import update_run_status

    logger.warning(
        "[user-subagent] Run %s failed: %s", run["id"], error,
    )
    await update_run_status(
        run["id"], UserSubagentRunStatus.FAILED, error=error,
    )
    await resolve_caller_handle(
        run,
        ToolWaitHandleStatus.REJECTED,
        {"status": "failed", "error": error},
    )


async def finalize_denied_return(run: dict) -> None:
    """Handle a hard deny (no feedback) of a subagent_return card.

    Ends the run immediately: the subagent conversation is NOT resumed
    (the action_request_routes deny branch suppresses its resume kick),
    and the caller learns the target user denied the return call.
    """
    from db.user_subagent_run_store import update_run_status

    await update_run_status(run["id"], UserSubagentRunStatus.DENIED)
    await resolve_caller_handle(
        run,
        ToolWaitHandleStatus.REJECTED,
        {
            "status": "denied",
            "note": (
                "The target user denied the subagent's return call. "
                "No response or files were shared."
            ),
        },
    )


async def on_return_revised(run: dict) -> None:
    """Handle a revise (deny + feedback) of a subagent_return card.

    Flips the run back to ``running`` and restarts the loop via
    :func:`resume_run_after_revise` so the model reads the feedback off
    the closed ``return_to_caller`` tool_use and can try again.
    """
    from db.user_subagent_run_store import update_run_status

    updated = await update_run_status(
        run["id"], UserSubagentRunStatus.RUNNING,
    )
    if updated is not None:
        resume_run_after_revise(updated)


async def _drive_run(
    run: dict,
    initial_message: Optional[str],
    *,
    run_entry: Optional[ActiveRun] = None,
) -> None:
    """Drive the subagent conversation loop until it suspends or ends.

    ``initial_message`` is the approved prompt for a fresh run, or None
    for a post-revise continuation (empty message -- the resume bucket
    closes the dangling ``return_to_caller`` tool_use with the revise
    feedback).
    """
    from chat.gemini_api import run_conversation_turn
    from chat.storage import ChatStorage, utc_timestamp
    from db.conversation_store import get_conversation_meta
    from db.user_store import get_user_by_id
    from db.user_subagent_run_store import get_run

    conversation_id = run["subagent_conversation_id"]

    target = await get_user_by_id(run["target_user_id"])
    if target is None:
        await fail_run(run, "Target user no longer exists.")
        return

    awaiting_return = False

    async def _drive(messages_out: list[dict], on_event) -> None:
        nonlocal awaiting_return

        meta = await get_conversation_meta(target["id"], conversation_id)
        model = (meta or {}).get("model")
        user_tz = resolve_user_timezone(target)

        # Headless runs are driven with a blank ``api_key``, the same way
        # chat/inference_api.py drives its runs: in-process tools
        # authenticate from the user dict itself, and run_script/run_python
        # containers get a per-run sandbox token minted from ``user["id"]``.
        run_user = {**target, "api_key": ""}

        async def run_turn(message: str) -> None:
            await run_conversation_turn(
                app=_app_ref,
                user=run_user,
                message=message,
                conversation_id=conversation_id,
                timezone=user_tz,
                model=model,
                on_event=on_event,
                messages_out=messages_out,
                origin="user_subagent",
            )

        async def _check_done(_attempt: int, _idx: int) -> bool:
            nonlocal awaiting_return
            current = await get_run(run["id"])
            status = (current or {}).get("status")
            if status == UserSubagentRunStatus.AWAITING_RETURN:
                awaiting_return = True
                return True
            return status != UserSubagentRunStatus.RUNNING

        async def _prepare_nudge(attempt: int) -> str:
            logger.info(
                "[user-subagent] Run %s ended its loop without a "
                "return call; nudging (attempt %d)",
                run["id"], attempt,
            )
            try:
                await ChatStorage.append_message(
                    conversation_id, "user", _NUDGE_MESSAGE,
                    timestamp=utc_timestamp(),
                )
            except Exception:
                logger.debug(
                    "[user-subagent] persisting nudge message failed "
                    "(run=%s)", run["id"], exc_info=True,
                )
            return _NUDGE_MESSAGE

        completed = await drive_completion_nudge_loop(
            run_turn,
            initial_message=initial_message if initial_message is not None else "",
            max_nudges=_MAX_RETURN_NUDGES,
            check_done=_check_done,
            prepare_nudge=_prepare_nudge,
        )
        if not completed:
            await fail_run(
                run,
                "The subagent ended without calling return_to_caller, so "
                "there is no response to deliver.",
            )

    async def _on_cancel(_messages_out: list[dict], _is_shutdown: bool) -> None:
        await fail_run(run, "Subagent run was cancelled.")

    async def _on_error(exc: Exception, _messages_out: list[dict]) -> None:
        await fail_run(run, f"Subagent run failed: {type(exc).__name__}: {exc}")

    harness = RunHarness(
        conversation_id=conversation_id,
        user_id=target["id"],
        log_prefix="[user-subagent]",
        run_entry=run_entry,
        publish_started=True,
        publish_finished=True,
        mirror_transient=True,
        mark_unread=False,
        cancel_wait_handles=True,
        evict_session=lambda: not awaiting_return,
        re_raise_cancel=True,
        re_raise_error=False,
        on_cancel=_on_cancel,
        on_error=_on_error,
    )
    await harness.run(_drive)
