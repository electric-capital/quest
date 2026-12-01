"""Per-tool handler functions for the conversation loop's dispatch chain.

``run_conversation_turn`` (chat/gemini_api/conversation.py) streams model turns
and dispatches each tool call. The tools the loop itself must handle --
sub-agent spawners, the blocking action-request / Slack-reply / wait
arms, and the origin-specific finish tools -- live here as
``async def _handle_x(ctx, call, turn) -> str`` functions registered in
:data:`TURN_TOOL_HANDLERS`. Everything else falls through to the shared
``_dispatch_tool_call``.

Handler calling convention:

* ``ctx`` is the run's :class:`~chat.gemini_api.run_context.RunContext`.
* ``call`` is the per-call :class:`ToolCall` bundle (name, registry key,
  resolved tool_id, provider-native raw_tool_id, args).
* ``turn`` is the per-turn :class:`TurnState` (mutable bookkeeping shared
  by all calls of one model turn, e.g. the agent_task per-turn cap).
* A handler returns the tool-result string, or raises one of the suspend
  sentinels defined below (:class:`SuspendForWaitHandles`,
  :class:`SuspendForSlackReply`, :class:`SuspendForActionRequest`,
  :class:`SuspendForServiceConnection`, :class:`SuspendForAutoProjectQuestion`,
  :class:`FinishInferenceResponse`, :class:`FinishAutoProjectRun`) -- those are
  control flow, not errors, and must propagate to the loop unchanged.

The loop calls ``_log_large_tool_result`` once per handled call, so no
handler logs its own result.
"""

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from chat.storage import utc_timestamp
from db import tool_wait_handle_store
from db.models import ActionRequestType, ToolWaitHandleStatus
from chat.gemini_api.constants import (
    _DEPRECATED_MODELS,
    MAX_AGENT_TASKS_PER_TURN,
    SUB_AGENT_DISALLOWED_MODELS,
)
from chat.gemini_api.run_context import RunContext
from chat.gemini_api.sub_agent import (
    _run_sub_agent,
    _run_parallel_sub_agents,
    _run_parallel_sub_agents_template,
)
from chat.llm.config import get_provider_for_model, get_provider_instance, model_instance_id
from chat.llm.tool_schemas import PUBLIC_ACTION_REQUEST_TYPES

logger = logging.getLogger(__name__)

# Registry key for the wait_for_handles arm, which rides on the generic
# ``tool_call`` router tool instead of having its own top-level schema.
WAIT_FOR_HANDLES_KEY = "tool_call:wait_for_handles"

# request_service_connection rides on tool_call too (chat/connect_requests.py):
# the inline "Connect <service>" card that blocks on a service_connection
# wait handle.
REQUEST_SERVICE_CONNECTION_KEY = "tool_call:request_service_connection"

# routine_completed HAS its own top-level schema, but weaker models routed
# it through ``tool_call(tool_name="routine_completed")`` anyway in live
# runs (the prompt teaches that form for every dynamic tool). Both spellings
# are accepted; this is the key for the tool_call-riding one.
ROUTINE_COMPLETED_KEY = "routine_completed"
ROUTINE_COMPLETED_VIA_TOOL_CALL_KEY = "tool_call:routine_completed"

# The three loop tools of a run of an AutoProject (AUTOPROJECT_RUN_TOOLS). Like
# routine_completed they have their own top-level schemas and are accepted
# through ``tool_call`` too, since weaker models route loop tools that way.
COMPLETE_AUTOPROJECT_RUN_KEY = "complete_autoproject_run"
COMPLETE_AUTOPROJECT_RUN_VIA_TOOL_CALL_KEY = "tool_call:complete_autoproject_run"
ASK_AUTOPROJECT_QUESTION_KEY = "ask_autoproject_question"
ASK_AUTOPROJECT_QUESTION_VIA_TOOL_CALL_KEY = "tool_call:ask_autoproject_question"
UPDATE_AUTOPROJECT_AGENT_BRIEF_KEY = "update_autoproject_agent_brief"
UPDATE_AUTOPROJECT_AGENT_BRIEF_VIA_TOOL_CALL_KEY = "tool_call:update_autoproject_agent_brief"

# Loop-handled tool arms hard-rejected in public-project conversations
# (defense in depth beside the trimmed PUBLIC_TOOLS schema): sub-agent
# spawners, wait_for_handles, and the origin-specific finish/reply tools.
# Keyed by registry key, so the tool_call-riding wait_for_handles arm is
# listed under WAIT_FOR_HANDLES_KEY. ``routine_completed`` (both keys) is
# deliberately absent: it is a pure completion signal (no reads, no writes)
# and routine runs in public projects need it (PUBLIC_ROUTINE_TOOLS).
# ``create_action_request`` is absent too: its arm admits only the
# public-safe request types there (PUBLIC_ACTION_REQUEST_TYPES, the Quest
# Docs and Quest Tables cards) and rejects every other type itself. The
# AutoProject-run tools are listed although an AutoProject run is never public (its
# arms also refuse outside an AutoProject run): defense in depth.
_PUBLIC_BLOCKED_LOOP_TOOLS = frozenset({
    "agent_task",
    "agent_task_parallel",
    "agent_task_parallel_template",
    "send_slack_reply_and_get_response",
    "return_to_caller",
    "return_final_response",
    WAIT_FOR_HANDLES_KEY,
    REQUEST_SERVICE_CONNECTION_KEY,
    COMPLETE_AUTOPROJECT_RUN_KEY,
    COMPLETE_AUTOPROJECT_RUN_VIA_TOOL_CALL_KEY,
    ASK_AUTOPROJECT_QUESTION_KEY,
    ASK_AUTOPROJECT_QUESTION_VIA_TOOL_CALL_KEY,
    UPDATE_AUTOPROJECT_AGENT_BRIEF_KEY,
    UPDATE_AUTOPROJECT_AGENT_BRIEF_VIA_TOOL_CALL_KEY,
})


# Hard caps mirroring the wait_for_handles tool description so the resume
# path applies the same validation it would have in the live arm.
#
# The default timeout is set to the maximum (~14 days) so that human-in-the-
# loop scenarios -- the user reviewing a memory suggestion later in the day,
# or a peer responding to a routed action request days from now -- work
# without per-call tuning. The model is encouraged to omit `timeout_seconds`
# entirely; it should only set a smaller cap when it deliberately wants to
# stop blocking sooner (e.g., "give the user 5 minutes, otherwise move on").
_WAIT_FOR_HANDLES_MAX_IDS = 8
_WAIT_FOR_HANDLES_MIN_TIMEOUT = 1
_WAIT_FOR_HANDLES_MAX_TIMEOUT = 14 * 24 * 60 * 60  # 1_209_600 s, ~14 days
_WAIT_FOR_HANDLES_DEFAULT_TIMEOUT = _WAIT_FOR_HANDLES_MAX_TIMEOUT
# Cap how long a model-supplied wait reason can be before truncation. The
# reason is shown directly in the chat UI, so we never reject on length --
# we only clip to a sensible upper bound.
_WAIT_FOR_HANDLES_MAX_REASON_LEN = 200


class SuspendForWaitHandles(Exception):
    """Raised by ``_await_wait_for_handles`` when the conversation must
    suspend until a wait handle is resolved.

    The exception unwinds the dispatch loop without emitting a
    ``tool_result`` event; the dangling ``wait_for_handles`` ``tool_use``
    on disk is closed by the resume bucket on the next run. Inherits from
    ``Exception`` (not ``BaseException``) so it never masks
    ``CancelledError``.
    """

    def __init__(
        self,
        handle_ids: list[str],
        tool_id: str,
        reason: str,
    ) -> None:
        super().__init__(
            f"wait_for_handles suspended (tool_id={tool_id}, "
            f"handle_ids={handle_ids})"
        )
        self.handle_ids = handle_ids
        self.tool_id = tool_id
        self.reason = reason


class SuspendForSlackReply(Exception):
    """Raised by the ``send_slack_reply_and_get_response`` arm when the
    conversation must suspend until the user replies in Slack.

    Mirrors :class:`SuspendForWaitHandles`: the dispatch loop unwinds
    without emitting a ``tool_result``; the dangling
    ``send_slack_reply_and_get_response`` ``tool_use`` is closed by the
    resume bucket on the next run, using the matching slack_reply
    wait-handle row.
    """

    def __init__(
        self,
        handle_id: str,
        tool_id: str,
        channel: str,
        thread_ts: str,
    ) -> None:
        super().__init__(
            f"send_slack_reply_and_get_response suspended "
            f"(tool_id={tool_id}, handle_id={handle_id}, "
            f"channel={channel}, thread_ts={thread_ts})"
        )
        self.handle_id = handle_id
        self.tool_id = tool_id
        self.channel = channel
        self.thread_ts = thread_ts


class SuspendForActionRequest(Exception):
    """Raised by the ``create_action_request`` arm when the conversation
    must suspend until the user resolves the request via Approve / Revise
    / Deny on the inline card.

    Mirrors :class:`SuspendForSlackReply`: the dispatch loop unwinds
    without emitting a ``tool_result``; the dangling
    ``create_action_request`` ``tool_use`` is closed by the resume bucket
    on the next run, using the matching action_request wait-handle row's
    ``response`` payload.
    """

    def __init__(
        self,
        handle_id: str,
        tool_id: str,
        request_id: int,
    ) -> None:
        super().__init__(
            f"create_action_request suspended "
            f"(tool_id={tool_id}, handle_id={handle_id}, "
            f"request_id={request_id})"
        )
        self.handle_id = handle_id
        # Wait-handle ids of OTHER create_action_request calls suspended in
        # the same parallel tool-call batch (the dispatch loop keeps
        # dispatching after the first suspend and re-raises the first
        # sentinel with its siblings attached). Logging only -- every card
        # has its own row, and the resume gate reads the DB, not this.
        self.sibling_handle_ids: list[str] = []
        self.tool_id = tool_id
        self.request_id = request_id


class SuspendForServiceConnection(Exception):
    """Raised by the ``request_service_connection`` arm when the conversation
    must suspend until the user connects the service or declines on the
    inline connect card.

    Mirrors :class:`SuspendForActionRequest`: the dispatch loop records it
    per call (siblings in the same batch keep running), unwinds without a
    ``tool_result``, and the resume bucket closes the dangling tool_use
    with the ``service_connection`` wait-handle row's ``response``.
    """

    def __init__(self, handle_id: str, tool_id: str, service: str) -> None:
        super().__init__(
            f"request_service_connection suspended "
            f"(tool_id={tool_id}, handle_id={handle_id}, service={service})"
        )
        self.handle_id = handle_id
        self.tool_id = tool_id
        self.service = service
        # Same logging-only role as SuspendForActionRequest.sibling_handle_ids.
        self.sibling_handle_ids: list[str] = []


class SuspendForAutoProjectQuestion(Exception):
    """Raised by the ``ask_autoproject_question`` arm when a run of an
    AutoProject must suspend until the user answers its question on the
    AutoProject page (chat/autoprojects/questions.py).

    Mirrors :class:`SuspendForServiceConnection`: the dispatch loop records
    it per call (siblings in the same batch keep running), unwinds without
    a ``tool_result``, and the resume bucket closes the dangling tool_use
    with the ``autoproject_question`` wait-handle row's ``response``. The
    AutoProject run driver sets the run ``waiting`` when the turn ends this
    way.
    """

    def __init__(self, handle_id: str, tool_id: str, run_id: str) -> None:
        super().__init__(
            f"ask_autoproject_question suspended "
            f"(tool_id={tool_id}, handle_id={handle_id}, run_id={run_id})"
        )
        self.handle_id = handle_id
        self.tool_id = tool_id
        self.run_id = run_id
        # Same logging-only role as SuspendForActionRequest.sibling_handle_ids.
        self.sibling_handle_ids: list[str] = []


class FinishInferenceResponse(Exception):
    """Raised by the ``return_final_response`` arm when a one-shot
    inference API run (origin="inference_api") has delivered its final
    answer and the loop must end.

    Unlike the suspend sentinels the run is genuinely finished: the
    matching ``tool_result`` structured message is appended BEFORE the
    raise so the read-only transcript closes cleanly, and the driver
    (chat/inference_api.py) extracts the response text from the persisted
    ``return_final_response`` tool_use in ``messages_out``. Inherits from
    ``Exception`` (not ``BaseException``) so it never masks
    ``CancelledError``.
    """

    def __init__(self, tool_id: str) -> None:
        super().__init__(
            f"return_final_response delivered (tool_id={tool_id})"
        )
        self.tool_id = tool_id


class FinishAutoProjectRun(Exception):
    """Raised by the ``complete_autoproject_run`` arm when a run of an
    AutoProject has been completed and the loop must end with no further model
    call.

    Same shape as :class:`FinishInferenceResponse`: the run is genuinely
    finished (its row is ``completed``, written by chat/autoprojects/runs.py), and
    the matching ``tool_result`` is appended BEFORE the raise so the
    transcript closes cleanly. The run driver (``drive_autoproject_run``) reads the
    run row, not this exception. Inherits from ``Exception`` (not
    ``BaseException``) so it never masks ``CancelledError``.
    """

    def __init__(self, tool_id: str) -> None:
        super().__init__(f"complete_autoproject_run accepted (tool_id={tool_id})")
        self.tool_id = tool_id


@dataclass(frozen=True)
class ToolCall:
    """One tool call as the dispatch loop hands it to a handler.

    ``tool_id`` is the loop-resolved id (falling back to a generated
    ``<name>_<hex>`` when the provider sent none) and is what the durable
    ``tool_use``/``tool_result`` messages carry. ``raw_tool_id`` is the
    provider-native id verbatim -- the ``create_action_request`` arm uses
    it for the wait handle + suspend sentinel (preserved pre-extraction
    behavior; see the dev plan's invariants).
    """

    name: str
    key: str
    tool_id: str
    raw_tool_id: str | None
    args: dict[str, Any]


@dataclass
class TurnState:
    """Mutable per-turn bookkeeping shared by all tool calls of one turn.

    A fresh instance is created for every model turn (one batch of
    function calls); handlers that enforce per-turn limits count here.
    """

    agent_task_calls: int = 0


TurnToolHandler = Callable[
    [RunContext, ToolCall, TurnState], Awaitable[str],
]


def registry_key_for(tool_name: str, args: dict[str, Any]) -> str:
    """Map a provider tool call onto its :data:`TURN_TOOL_HANDLERS` key.

    ``wait_for_handles`` rides on the generic ``tool_call`` router, so it
    is keyed as :data:`WAIT_FOR_HANDLES_KEY`; every other loop-handled
    tool is keyed by its own name. Names without a registry entry fall
    through to the shared ``_dispatch_tool_call``.
    """
    if tool_name == "tool_call":
        inner = args.get("tool_name")
        if inner == "wait_for_handles":
            return WAIT_FOR_HANDLES_KEY
        if inner == "request_service_connection":
            return REQUEST_SERVICE_CONNECTION_KEY
        if inner == ROUTINE_COMPLETED_KEY:
            return ROUTINE_COMPLETED_VIA_TOOL_CALL_KEY
        if inner == COMPLETE_AUTOPROJECT_RUN_KEY:
            return COMPLETE_AUTOPROJECT_RUN_VIA_TOOL_CALL_KEY
        if inner == ASK_AUTOPROJECT_QUESTION_KEY:
            return ASK_AUTOPROJECT_QUESTION_VIA_TOOL_CALL_KEY
        if inner == UPDATE_AUTOPROJECT_AGENT_BRIEF_KEY:
            return UPDATE_AUTOPROJECT_AGENT_BRIEF_VIA_TOOL_CALL_KEY
    return tool_name


def public_blocked_result(key: str) -> str:
    """Error result for a loop-handled arm rejected in a public project.

    PUBLIC_TOOLS never advertises these tools, but prompt/schema trimming
    is not a security boundary -- this reject is.
    """
    blocked_name = key.removeprefix("tool_call:")
    return json.dumps({
        "error": (
            f"'{blocked_name}' is not available in "
            "public-project conversations."
        ),
    })


async def _emit_durable(
    ctx: RunContext,
    event: dict,
    *,
    durable_extra: dict | None = None,
) -> None:
    """Persist ``event`` as a structured message, then emit it.

    The structured copy (plus ``durable_extra`` fields and a timestamp)
    is appended to ``ctx.structured_messages`` BEFORE ``ctx.on_event`` is
    awaited, so an on_event callback that flushes messages_out to disk
    always sees the message it is flushing. This makes the
    persist-before-emit invariant structural instead of comment-enforced
    at each site.
    """
    ctx.structured_messages.append({
        **event,
        **(durable_extra or {}),
        "timestamp": utc_timestamp(),
    })
    await ctx.on_event(event)


def _handle_response_for_model(handle: dict) -> dict:
    """Project a wait-handle row dict into the shape returned to the model."""
    return {
        "id": handle["id"],
        "kind": handle.get("kind"),
        "status": handle.get("status"),
        "tool_id": handle.get("tool_id"),
        "response": handle.get("response"),
    }


def _normalize_wait_reason(raw: Any) -> str:
    """Trim and cap a model-supplied wait reason for end-user display.

    Returns an empty string when the input is missing or non-string; callers
    in the live dispatch path treat empty as a validation error, but the
    resume path tolerates it because the wait already happened.
    """
    if not isinstance(raw, str):
        return ""
    stripped = raw.strip()
    if len(stripped) > _WAIT_FOR_HANDLES_MAX_REASON_LEN:
        stripped = stripped[:_WAIT_FOR_HANDLES_MAX_REASON_LEN]
    return stripped


async def _await_wait_for_handles(
    ctx: RunContext,
    inner_args: dict,
    tool_id: str = "",
) -> str:
    """Validate args, short-circuit if all handles are already resolved, or
    raise :class:`SuspendForWaitHandles` to suspend the conversation.

    The DB row is the source of truth -- there is no in-process future
    registry. When at least one handle is still pending this function
    raises the sentinel; the top-level loop unwinds and the dangling
    ``wait_for_handles`` ``tool_use`` left on disk is closed by the
    resume bucket on the next run (whether triggered by a wait-handle
    resolve via REST, a fresh user message, or a server restart).

    Returns a JSON string for two cases only:
    * argument-validation errors (string starts with ``{"error": ...}``);
    * all handles already in a terminal state at call time.
    """
    # Validate inputs.
    raw_ids = inner_args.get("handle_ids", [])
    if not isinstance(raw_ids, list) or not raw_ids:
        return json.dumps({
            "error": "handle_ids must be a non-empty list of strings.",
        })
    handle_ids: list[str] = []
    for h in raw_ids:
        if not isinstance(h, str) or not h:
            return json.dumps({
                "error": "handle_ids must be a non-empty list of strings.",
            })
        handle_ids.append(h)
    if len(handle_ids) > _WAIT_FOR_HANDLES_MAX_IDS:
        return json.dumps({
            "error": (
                f"handle_ids accepts at most {_WAIT_FOR_HANDLES_MAX_IDS} ids "
                "per call."
            ),
        })

    # The reason is shown verbatim in the chat UI so end users do not see
    # the raw tool name. Reject missing / empty so the model retries; cap
    # length silently.
    raw_reason = inner_args.get("reason")
    if raw_reason is None:
        return json.dumps({
            "error": (
                "reason is required: provide a short human-readable string "
                "describing what you are waiting for (shown to the user)."
            ),
        })
    if not isinstance(raw_reason, str):
        return json.dumps({
            "error": "reason must be a string.",
        })
    reason = _normalize_wait_reason(raw_reason)
    if not reason:
        return json.dumps({
            "error": (
                "reason must be a non-empty string describing what you "
                "are waiting for."
            ),
        })

    raw_timeout = inner_args.get("timeout_seconds", _WAIT_FOR_HANDLES_DEFAULT_TIMEOUT)
    try:
        timeout_seconds = int(raw_timeout)
    except (TypeError, ValueError):
        timeout_seconds = _WAIT_FOR_HANDLES_DEFAULT_TIMEOUT
    if timeout_seconds < _WAIT_FOR_HANDLES_MIN_TIMEOUT:
        timeout_seconds = _WAIT_FOR_HANDLES_MIN_TIMEOUT
    if timeout_seconds > _WAIT_FOR_HANDLES_MAX_TIMEOUT:
        timeout_seconds = _WAIT_FOR_HANDLES_MAX_TIMEOUT

    # Authoritative read from the DB up front. Already-resolved handles
    # short-circuit; unknown / not-owned ids surface as an error.
    rows = await tool_wait_handle_store.bulk_get_handles_by_ids(
        ctx.user["id"], handle_ids,
    )
    by_id = {r["id"]: r for r in rows}
    missing = [h for h in handle_ids if h not in by_id]
    if missing:
        return json.dumps({
            "error": (
                "Some handle ids are unknown or not owned by you: "
                f"{missing}"
            ),
        })

    from chat.wait_handles import wait_timer

    pending_ids = [
        hid for hid in handle_ids
        if by_id[hid].get("status") == ToolWaitHandleStatus.PENDING
    ]
    if any(by_id[hid].get("expires_at") for hid in pending_ids):
        # A pending row whose persisted deadline has already passed is timed
        # out here rather than suspended on until the next sweep pass.
        expired = await wait_timer.expire_overdue_handles(
            ctx.app, ctx.user, pending_ids,
            current_conversation_id=ctx.conversation_id,
        )
        expired_ids = {row["id"] for row in expired}
        pending_ids = [hid for hid in pending_ids if hid not in expired_ids]
    if not pending_ids:
        # Nothing left pending (resolved earlier, or just timed out) --
        # return immediately.
        result = await _build_wait_for_handles_result(ctx.user["id"], handle_ids)
        return json.dumps(result)

    # Persist the deadline so the expiry sweep enforces it if this process
    # restarts before it elapses, then schedule the per-handle in-memory
    # timers that fire on time while the process lives. Either one marks
    # the still-pending rows ``timed_out`` and kicks a resume so the
    # suspended conversation wakes up.
    deadline = datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)
    try:
        await tool_wait_handle_store.set_expires_at(
            pending_ids, ctx.user["id"], deadline,
        )
    except Exception:
        logger.exception(
            "[wait_for_handles] Failed to persist expires_at for handles %s; "
            "only the in-memory timer enforces this timeout", pending_ids,
        )
    wait_timer.schedule_timeout_for_handles(
        user_id=ctx.user["id"],
        conversation_id=ctx.conversation_id,
        handle_ids=pending_ids,
        timeout_seconds=timeout_seconds,
        app=ctx.app,
        user=ctx.user,
    )

    raise SuspendForWaitHandles(
        handle_ids=pending_ids,
        tool_id=tool_id,
        reason=reason,
    )


async def _build_wait_for_handles_result(
    user_id: int, handle_ids: list[str],
) -> dict:
    """Build the JSON payload returned by ``wait_for_handles`` from the DB.

    Used both by the live dispatch arm (after waking up) and by the resume
    path that closes a dangling ``wait_for_handles`` tool_use after a
    restart. Unknown / not-owned ids appear under ``unknown``.

    A pure read: deadlines are enforced by ``chat.wait_handles.wait_timer``
    (the in-memory timers, the ``wait_for_handles`` arm, and the
    ``expires_at`` sweep at startup and every
    ``EXPIRY_SWEEP_INTERVAL_SECONDS``), which flip overdue rows to
    ``timed_out`` and kick the resume that rebuilds this payload.
    """
    rows = await tool_wait_handle_store.bulk_get_handles_by_ids(
        user_id, handle_ids,
    )
    by_id = {r["id"]: r for r in rows}
    resolved: list[dict] = []
    still_pending: list[str] = []
    unknown: list[str] = []
    for hid in handle_ids:
        row = by_id.get(hid)
        if row is None:
            unknown.append(hid)
            continue
        if row.get("status") == ToolWaitHandleStatus.PENDING:
            still_pending.append(hid)
        else:
            resolved.append(_handle_response_for_model(row))
    payload: dict[str, Any] = {
        "resolved": resolved,
        "still_pending": still_pending,
    }
    if unknown:
        payload["unknown"] = unknown
    return payload


async def _open_action_request_card(
    ctx: RunContext,
    *,
    request_type: str,
    validated_params: dict,
    reasoning: str,
    card_reasoning: str,
    handler: Any,
    tool_id: str,
) -> tuple[int, str]:
    """Create an action-request row + linked wait handle and emit the card.

    Shared tail of the ``return_to_caller`` and ``create_action_request``
    arms. Returns ``(request_id, wait_handle_id)``; the caller performs
    any arm-specific side effects (e.g. subagent-run status updates and
    the request-count publish) and then raises
    :class:`SuspendForActionRequest` itself.

    The wait handle is linked to the action request via the correlation
    columns (populated at create time because the request_id is known up
    front); the resume bucket on the next run reads the row's response to
    close the dangling tool_use. The structured card message is appended
    BEFORE the event is emitted (via ``_emit_durable``) so the on_event
    flush persists it to chat_history.json; sdk_history.json already
    ends on the dangling tool_use (saved before dispatch), so both are
    on disk before the caller raises the suspend sentinel.

    ``reasoning`` is stored on the action-request row; ``card_reasoning``
    is what the inline card displays (``return_to_caller`` stores the
    model's reasoning but shows an empty string).
    """
    from chat.action_request_types import get_summary_snippet
    from db.action_request_store import create_action_request

    req_data = await create_action_request(
        user_id=ctx.user["id"],
        conversation_id=ctx.conversation_id,
        request_type=request_type,
        params=validated_params,
        reasoning=reasoning,
    )
    request_id = req_data["id"]

    preview_fields = await handler.render_preview(validated_params, ctx.user)

    wait_handle = await tool_wait_handle_store.create_handle(
        user_id=ctx.user["id"],
        conversation_id=ctx.conversation_id,
        kind="action_request",
        tool_id=tool_id,
        payload={
            "request_id": request_id,
            "request_type": request_type,
            "params": validated_params,
        },
        correlation_kind="action_request",
        correlation_id=str(request_id),
    )
    wait_handle_id = wait_handle["id"]

    await _emit_durable(ctx, {
        "type": "action_request",
        "request_id": request_id,
        "request_type": request_type,
        "params": validated_params,
        "reasoning": card_reasoning,
        "status": "open",
        "display_name": handler.display_name,
        "preview_fields": preview_fields,
        "approve_label": handler.approve_label,
        "resolved_label": handler.resolved_label,
        "summary_snippet": get_summary_snippet(request_type, validated_params),
        "wait_handle_id": wait_handle_id,
    })

    return request_id, wait_handle_id


async def _load_spawn_autoproject_context(ctx: RunContext) -> str:
    """The read-only ``## AutoProject`` block for the sub-agents of one spawn
    call, or ``""`` outside a run of an AutoProject.

    Loaded fresh per spawn call (once for a whole parallel batch), so a
    sub-agent sees the brief as it is now. Called inside the spawn arm's
    runner: a store error, or an AutoProject deleted under the run, becomes the
    spawn's tool error through :func:`_run_spawn_arm`.
    """
    if not ctx.autoproject_id:
        return ""
    from chat.autoprojects.context import load_autoproject_subagent_context

    text = await load_autoproject_subagent_context(ctx.autoproject_id)
    if text is None:
        raise RuntimeError("this run's AutoProject no longer exists")
    return text


async def _run_spawn_arm(
    ctx: RunContext,
    *,
    arm: str,
    spawn_desc: str,
    failure_prefix: str,
    runner: Callable[[dict], Awaitable[str]],
    error_event: dict | None = None,
) -> str:
    """Shared scaffolding for the three sub-agent spawn arms.

    Handles the spawn/completion/failure logging, wall-clock timing, the
    per-arm usage dict, and the merge into ``ctx.usage_acc``. ``runner``
    receives the empty usage dict and returns the tool-result string; any
    exception it raises becomes a ``{"error": "<failure_prefix>: ..."}``
    result (after emitting ``error_event``, the single-agent arm's
    ``sub_agent_finished`` error notification, when one is supplied).
    """
    logger.info(
        "[%s] Spawning %s (conversation=%s, user=%s)",
        arm, spawn_desc, ctx.conversation_id, ctx.user["email"],
    )
    start = time.time()
    usage: dict = {}
    try:
        result = await runner(usage)
    except Exception as e:
        duration_ms = int((time.time() - start) * 1000)
        logger.exception(
            "[%s] %s failed after %dms (conversation=%s, user=%s)",
            arm, spawn_desc, duration_ms, ctx.conversation_id,
            ctx.user["email"],
        )
        if error_event is not None:
            # Emit sub_agent_finished(error) so the UI flips from RUNNING
            # to ERRORED; the runner raised before it could emit its own
            # success event.
            try:
                await ctx.on_event({**error_event, "error": str(e)})
            except Exception:
                logger.debug(
                    "Failed to emit sub_agent_finished (error) event",
                    exc_info=True,
                )
        return json.dumps({"error": f"{failure_prefix}: {e}"})
    duration_ms = int((time.time() - start) * 1000)
    logger.info(
        "[%s] %s completed in %dms (conversation=%s, user=%s, response_length=%d)",
        arm, spawn_desc, duration_ms, ctx.conversation_id,
        ctx.user["email"], len(result),
    )
    ctx.usage_acc.add_sub_agent(usage)
    return result


def _spawn_unavailable_result(ctx: RunContext, tool_name: str) -> str | None:
    """Error result for a sub-agent spawner in a run kind that has none.

    The ``agent_task*`` tools are not part of cross-user subagent and
    inference API runs (USER_SUBAGENT_TOOLS / INFERENCE_API_TOOLS). The
    handlers answer with a structured error there, like the other
    run-kind guards in this module. ``None`` for every other run.
    """
    if not (ctx.is_user_subagent or ctx.is_inference_api):
        return None
    run_label = (
        "cross-user subagent" if ctx.is_user_subagent else "inference API"
    )
    logger.warning(
        "[%s] Not available in %s runs "
        "(conversation=%s, user=%s)",
        tool_name, run_label, ctx.conversation_id, ctx.user["email"],
    )
    return json.dumps({
        "error": (
            f"'{tool_name}' is not available in {run_label} runs. "
            "Do the work in this run instead."
        ),
    })


async def _handle_agent_task(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Spawn one sub-agent (``agent_task``)."""
    rejected = _spawn_unavailable_result(ctx, "agent_task")
    if rejected is not None:
        return rejected
    turn.agent_task_calls += 1
    args = call.args
    agent_name = args.get("name", "Sub-Agent")
    agent_prompt = args.get("prompt", "")
    agent_model = args.get("model") or ctx.model  # Fall back to parent's model
    agent_model = _DEPRECATED_MODELS.get(agent_model, agent_model)

    if turn.agent_task_calls > MAX_AGENT_TASKS_PER_TURN:
        return json.dumps({
            "error": f"Too many agent_task calls in a single turn: {turn.agent_task_calls} (maximum is {MAX_AGENT_TASKS_PER_TURN}). Use agent_task_parallel instead."
        })
    if agent_model in SUB_AGENT_DISALLOWED_MODELS:
        # Gemini 3.1 Pro is not permitted for sub-agents (it is
        # reserved for top-level conversations). Return a clean,
        # model-readable error so the model can re-spawn with an
        # allowed model on the same turn. Runs after the
        # _DEPRECATED_MODELS remap so the deprecated alias is also
        # blocked, and before any spawn so no tokens are spent.
        logger.info(
            "[agent_task] Rejected disallowed sub-agent model '%s' for '%s' (conversation=%s, user=%s)",
            agent_model, agent_name, ctx.conversation_id, ctx.user["email"],
        )
        return json.dumps({
            "error": f"Model '{agent_model}' is not permitted for sub-agents. "
                     f"Specify a different `model` (e.g. a faster/cheaper model "
                     f"such as gemini-3.5-flash-lite, or another capable model like "
                     f"claude-opus-4-8)."
        })

    # Resolve sub-agent provider (may differ from parent)
    try:
        sub_provider_name = get_provider_for_model(agent_model)
        sub_provider = get_provider_instance(
            sub_provider_name, model_instance_id(agent_model),
        )
    except ValueError:
        sub_provider = ctx.provider

    async def _runner(usage: dict) -> str:
        autoproject_context = await _load_spawn_autoproject_context(ctx)
        return await _run_sub_agent(
            app=ctx.app,
            provider=sub_provider,
            user=ctx.user,
            conversation_id=ctx.conversation_id,
            timezone=ctx.timezone,
            model=agent_model,
            agent_name=agent_name,
            prompt=agent_prompt,
            project_id=ctx.project_id,
            project_guide=ctx.resolved_project_guide,
            skills_content=ctx.resolved_skills_content,
            usage_accumulator=usage,
            on_event=ctx.on_event,
            parent_tool_id=call.tool_id,
            nested_enabled=ctx.nested_subagents,
            workspace_notice_flags=ctx.workspace_notice_flags,
            level=1,
            autoproject_context=autoproject_context,
            autoproject_id=ctx.autoproject_id,
            autoproject_run_id=ctx.autoproject_run_id,
        )

    return await _run_spawn_arm(
        ctx,
        arm="agent_task",
        spawn_desc=f"sub-agent '{agent_name}' (model={agent_model})",
        failure_prefix=f"Sub-agent '{agent_name}' failed",
        runner=_runner,
        error_event={
            "type": "sub_agent_finished",
            "parent_tool_id": call.tool_id,
            "agent_name": agent_name,
            "status": "error",
        },
    )


async def _handle_agent_task_parallel(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Spawn a batch of parallel sub-agents (``agent_task_parallel``)."""
    rejected = _spawn_unavailable_result(ctx, "agent_task_parallel")
    if rejected is not None:
        return rejected
    tasks_list = call.args.get("tasks", [])
    task_names = [t.get("name", "Sub-Agent") for t in tasks_list]

    async def _runner(usage: dict) -> str:
        autoproject_context = await _load_spawn_autoproject_context(ctx)
        return await _run_parallel_sub_agents(
            app=ctx.app,
            provider=ctx.provider,
            user=ctx.user,
            conversation_id=ctx.conversation_id,
            timezone=ctx.timezone,
            parent_model=ctx.model,
            tasks=tasks_list,
            project_id=ctx.project_id,
            project_guide=ctx.resolved_project_guide,
            skills_content=ctx.resolved_skills_content,
            usage_accumulator=usage,
            on_event=ctx.on_event,
            parent_tool_id=call.tool_id,
            nested_enabled=ctx.nested_subagents,
            workspace_notice_flags=ctx.workspace_notice_flags,
            autoproject_context=autoproject_context,
            autoproject_id=ctx.autoproject_id,
            autoproject_run_id=ctx.autoproject_run_id,
        )

    return await _run_spawn_arm(
        ctx,
        arm="agent_task_parallel",
        spawn_desc=f"{len(tasks_list)} sub-agents: {task_names}",
        failure_prefix="Parallel sub-agents failed",
        runner=_runner,
    )


async def _handle_agent_task_parallel_template(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Spawn templated parallel sub-agents (``agent_task_parallel_template``)."""
    rejected = _spawn_unavailable_result(ctx, "agent_task_parallel_template")
    if rejected is not None:
        return rejected
    args = call.args
    template_prompt = args.get("prompt_template", "")
    template_model = args.get("model", "")
    template_agents = args.get("agents", [])
    agent_names = [a.get("name", "Sub-Agent") for a in template_agents]

    async def _runner(usage: dict) -> str:
        autoproject_context = await _load_spawn_autoproject_context(ctx)
        return await _run_parallel_sub_agents_template(
            app=ctx.app,
            provider=ctx.provider,
            user=ctx.user,
            conversation_id=ctx.conversation_id,
            timezone=ctx.timezone,
            prompt_template=template_prompt,
            model=template_model,
            agents=template_agents,
            project_id=ctx.project_id,
            project_guide=ctx.resolved_project_guide,
            skills_content=ctx.resolved_skills_content,
            usage_accumulator=usage,
            on_event=ctx.on_event,
            parent_tool_id=call.tool_id,
            nested_enabled=ctx.nested_subagents,
            workspace_notice_flags=ctx.workspace_notice_flags,
            autoproject_context=autoproject_context,
            autoproject_id=ctx.autoproject_id,
            autoproject_run_id=ctx.autoproject_run_id,
        )

    return await _run_spawn_arm(
        ctx,
        arm="agent_task_parallel_template",
        spawn_desc=(
            f"{len(template_agents)} sub-agents: {agent_names} "
            f"(model={template_model})"
        ),
        failure_prefix="Template parallel sub-agents failed",
        runner=_runner,
    )


async def _handle_send_slack_reply(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Post a Slack thread reply and suspend until the user answers
    (``send_slack_reply_and_get_response``)."""
    from chat import slack_driven_runtime

    text = call.args.get("text", "")
    if not isinstance(text, str) or not text.strip():
        return json.dumps({
            "error": "text is required and must be a non-empty string",
        })
    if not ctx.slack_context:
        return json.dumps({
            "error": "send_slack_reply_and_get_response is only available in Slack-driven conversations",
        })
    if len(text) > slack_driven_runtime.MAX_REPLY_CHARS:
        return json.dumps({
            "error": (
                f"text must be at most {slack_driven_runtime.MAX_REPLY_CHARS} "
                "characters; please retry with a shorter message"
            ),
        })

    channel = ctx.slack_context.get("channel_id", "")
    thread_ts = ctx.slack_context.get("thread_ts", "")
    try:
        post_ts = await slack_driven_runtime.post_thread_reply(
            channel, thread_ts, text,
        )
    except Exception as e:
        return json.dumps({
            "error": f"send_slack_reply_and_get_response failed: {e}",
        })

    # Register a slack_reply wait handle keyed implicitly by
    # (channel, thread_ts) via the row payload, then raise the suspend
    # sentinel. The Socket Mode handler resolves the row when the user
    # replies; the resume bucket on the next run closes the dangling
    # send_slack_reply_and_get_response tool_use using the row's
    # response.user_reply.
    handle = await tool_wait_handle_store.create_handle(
        user_id=ctx.user["id"],
        conversation_id=ctx.conversation_id,
        kind="slack_reply",
        tool_id=call.tool_id,
        payload={
            "channel": channel,
            "thread_ts": thread_ts,
            "posted_text": text,
            "posted_ts": post_ts,
        },
    )
    # Do NOT call set_typing("Quest is working...") here: the run is
    # about to SUSPEND awaiting the user's next reply, not actively
    # working. Slack auto-clears the assistant.threads.setStatus
    # indicator when the bot posts via chat.postMessage, so the indicator
    # is already off after post_thread_reply above. The resume bucket
    # re-sets "Quest is working..." when the user replies and processing
    # actually resumes.
    raise SuspendForSlackReply(
        handle_id=handle["id"],
        tool_id=call.tool_id,
        channel=channel,
        thread_ts=thread_ts,
    )


async def _handle_return_to_caller(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Cross-user subagent return call (``return_to_caller``): build a
    subagent_return action-request card for the TARGET user and suspend,
    mirroring the create_action_request arm."""
    from chat.action_request_types import get_handler as _get_ar_handler
    from chat.action_request_types.subagent_return import (
        prepare_return_params,
    )
    from db.user_subagent_run_store import (
        TERMINAL_STATUSES as _RUN_TERMINAL,
    )

    if not ctx.is_user_subagent or ctx.subagent_run is None:
        return json.dumps({
            "error": (
                "return_to_caller is only available inside "
                "cross-user subagent conversations."
            ),
        })
    if ctx.subagent_run.get("status") in _RUN_TERMINAL:
        return json.dumps({
            "error": (
                "This subagent run has already ended "
                f"(status: {ctx.subagent_run.get('status')}). "
                "Stop -- no further return calls are "
                "possible."
            ),
        })

    _return_handler = _get_ar_handler("subagent_return")
    try:
        validated_params = _return_handler.validate_params(call.args)
        validated_params = await prepare_return_params(
            validated_params, ctx.subagent_run, ctx.conversation_id,
        )
    except ValueError as e:
        return json.dumps({
            "error": f"Invalid parameters: {e}",
        })

    request_id, wait_handle_id = await _open_action_request_card(
        ctx,
        request_type="subagent_return",
        validated_params=validated_params,
        reasoning=call.args.get("reasoning", ""),
        card_reasoning="",
        handler=_return_handler,
        tool_id=call.tool_id,
    )

    from db.user_subagent_run_store import (
        update_run_status as _update_run_status,
    )
    from db.models import (
        UserSubagentRunStatus as _RunStatus,
    )
    await _update_run_status(
        ctx.subagent_run["id"],
        _RunStatus.AWAITING_RETURN,
    )

    # Imported here: chat.realtime imports this package.
    from chat.realtime.bus import publish_request_count_changed
    await publish_request_count_changed(ctx.user["id"])

    raise SuspendForActionRequest(
        handle_id=wait_handle_id,
        tool_id=call.tool_id,
        request_id=request_id,
    )


async def _handle_return_final_response(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """One-shot inference API return call (``return_final_response``).

    The response markdown stays in the persisted tool_use (appended by
    the loop before dispatch); append the closing tool_result for a clean
    read-only transcript, then end the run via the
    :class:`FinishInferenceResponse` sentinel. The driver
    (chat/inference_api.py) extracts the response from messages_out.
    """
    if not ctx.is_inference_api:
        return json.dumps({
            "error": (
                "return_final_response is only available "
                "inside inference API conversations."
            ),
        })
    if not str(call.args.get("response") or "").strip():
        return json.dumps({
            "error": (
                "Invalid parameters: response must be a "
                "non-empty markdown string."
            ),
        })

    delivered = json.dumps({"status": "delivered"})
    await _emit_durable(ctx, {
        "type": "tool_result",
        "tool_id": call.tool_id,
        "tool_output": delivered,
    }, durable_extra={"role": "assistant"})
    raise FinishInferenceResponse(tool_id=call.tool_id)


async def _handle_routine_completed(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Routine-run completion marker (``routine_completed``).

    A pure signal: the persisted ``tool_use`` is what the run drivers in
    chat/routine_runs.py look for to decide whether the run finished or
    needs a follow-up nudge turn. Nothing to execute here beyond
    acknowledging the call; the model's turn then ends naturally. Only
    meaningful in routine conversations (a ``routine_id`` on the row).

    Registered under both the top-level name and the ``tool_call``-riding
    key (see :data:`ROUTINE_COMPLETED_VIA_TOOL_CALL_KEY`); in the latter
    form the tool's own arguments sit under ``arguments``.
    """
    if not ctx.routine_id:
        return json.dumps({
            "error": (
                "routine_completed is only available inside routine "
                "conversations."
            ),
        })
    args = call.args
    if call.key == ROUTINE_COMPLETED_VIA_TOOL_CALL_KEY:
        inner = args.get("arguments")
        args = inner if isinstance(inner, dict) else {}
    summary = args.get("summary")
    result: dict[str, Any] = {"status": "completed"}
    if isinstance(summary, str) and summary.strip():
        result["summary"] = summary.strip()
    return json.dumps(result)


def _not_in_autoproject_run_result(tool_name: str) -> str:
    """The refusal for an AutoProject-run tool called outside a run of an
    AutoProject (``ctx.autoproject_run_id`` is None). The run is resolved
    server-side from the calling conversation, never from arguments."""
    return json.dumps({
        "error": (
            f"{tool_name} is only available inside AutoProject "
            "runs."
        ),
    })


async def _handle_complete_autoproject_run(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Finish the calling AutoProject run (``complete_autoproject_run``).

    The run is the calling conversation's own (``ctx.autoproject_id`` /
    ``ctx.autoproject_run_id``, never ids from the arguments); the work is
    ``chat.autoprojects.runs.complete_autoproject_run``. An accepted call
    appends the closing tool_result and ends the loop through the
    :class:`FinishAutoProjectRun` sentinel, with no further model call. A refusal (validation, a
    ``brief_conflict``, a finished run) is the tool result and the run
    continues so the model can retry.

    Registered under both the top-level name and the ``tool_call``-riding
    key (:data:`COMPLETE_AUTOPROJECT_RUN_VIA_TOOL_CALL_KEY`); in the latter
    form the tool's own arguments sit under ``arguments``. Sub-agents and
    scripts never reach this arm: shared dispatch refuses the name
    (``_dispatch_tool_call_inner``).
    """
    if ctx.autoproject_run_id is None or ctx.autoproject_id is None:
        return _not_in_autoproject_run_result("complete_autoproject_run")
    args = call.args
    if call.key == COMPLETE_AUTOPROJECT_RUN_VIA_TOOL_CALL_KEY:
        inner = args.get("arguments")
        args = inner if isinstance(inner, dict) else {}

    from chat.autoprojects.runs import complete_autoproject_run

    try:
        outcome = await complete_autoproject_run(
            autoproject_id=ctx.autoproject_id,
            run_id=ctx.autoproject_run_id,
            args=args,
        )
    except Exception:
        # A store hiccup must not kill the run: the model can call again.
        logger.exception(
            "complete_autoproject_run failed (conversation=%s, run=%s)",
            ctx.conversation_id, ctx.autoproject_run_id,
        )
        return json.dumps({
            "error": (
                "complete_autoproject_run failed because of a server error; the "
                "run's log entry was not saved. Try the call again."
            ),
            "code": "complete_autoproject_run_failed",
        })
    if not outcome.ended:
        return outcome.result

    await _emit_durable(ctx, {
        "type": "tool_result",
        "tool_id": call.tool_id,
        "tool_output": outcome.result,
    }, durable_extra={"role": "assistant"})
    raise FinishAutoProjectRun(tool_id=call.tool_id)


async def _handle_update_autoproject_agent_brief(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Replace the calling AutoProject's agent-facing brief
    (``update_autoproject_agent_brief``).

    Scoped to the calling run (``ctx.autoproject_id`` / ``ctx.autoproject_run_id``);
    never ends the run. Registered under both the top-level name and the
    ``tool_call``-riding key.
    """
    if ctx.autoproject_run_id is None or ctx.autoproject_id is None:
        return _not_in_autoproject_run_result("update_autoproject_agent_brief")
    args = call.args
    if call.key == UPDATE_AUTOPROJECT_AGENT_BRIEF_VIA_TOOL_CALL_KEY:
        inner = args.get("arguments")
        args = inner if isinstance(inner, dict) else {}

    from chat.autoprojects.runs import update_autoproject_agent_brief

    try:
        return await update_autoproject_agent_brief(
            autoproject_id=ctx.autoproject_id,
            run_id=ctx.autoproject_run_id,
            args=args,
        )
    except Exception:
        logger.exception(
            "update_autoproject_agent_brief failed (conversation=%s, run=%s)",
            ctx.conversation_id, ctx.autoproject_run_id,
        )
        return json.dumps({
            "error": (
                "update_autoproject_agent_brief failed because of a server "
                "error; the agent brief was not saved. Try the call again."
            ),
            "code": "update_autoproject_agent_brief_failed",
        })


async def _handle_ask_autoproject_question(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Ask the user a question on the AutoProject page and suspend
    (``ask_autoproject_question``).

    See chat/autoprojects/questions.py. The run is the calling conversation's
    own (``ctx.autoproject_id`` / ``ctx.autoproject_run_id``, never ids from
    the arguments). The arm validates the arguments, checks the run is still
    active, opens a pending ``autoproject_question`` wait handle, records the
    durable ``autoproject_question`` transcript message and raises
    :class:`SuspendForAutoProjectQuestion`; the resume bucket closes the
    tool_use with the answer. A refusal
    (validation, a finished run, a store failure) is the tool result
    ``{error, code, ...}`` and the run continues.

    The run's status is NOT set here: the AutoProject run driver
    (``drive_autoproject_run``) sets ``waiting``, marks the AutoProject unread
    and publishes when the turn ends on the dangling tool_use.

    Registered under both the top-level name and the ``tool_call``-riding
    key (:data:`ASK_AUTOPROJECT_QUESTION_VIA_TOOL_CALL_KEY`); in the latter
    form the tool's own arguments sit under ``arguments``. Sub-agents and
    scripts never reach this arm: shared dispatch refuses the name
    (``_dispatch_tool_call_inner``).
    """
    if ctx.autoproject_run_id is None or ctx.autoproject_id is None:
        return _not_in_autoproject_run_result("ask_autoproject_question")
    args = call.args
    if call.key == ASK_AUTOPROJECT_QUESTION_VIA_TOOL_CALL_KEY:
        inner = args.get("arguments")
        args = inner if isinstance(inner, dict) else {}

    # Lazy like the complete_autoproject_run arm: the chat.autoprojects modules stay off
    # this module's import graph (chat.autoprojects.events imports chat.realtime,
    # whose package init imports the socket module, which imports this
    # package).
    from chat.autoprojects import questions
    from chat.autoprojects.constants import AUTOPROJECT_RUN_ACTIVE_STATUSES
    from db import autoproject_store
    from db.autoproject_store import (
        AutoProjectRunFinishedError,
        AutoProjectRunNotFoundError,
        AutoProjectStoreError,
        AutoProjectValidationError,
    )

    def _store_error(exc: AutoProjectStoreError) -> str:
        return json.dumps({"error": exc.message, "code": exc.code, **exc.details})

    try:
        question, options = questions.validate_question(
            args.get("question"), args.get("options"),
        )
    except AutoProjectValidationError as exc:
        return _store_error(exc)

    # Provider-native id, like request_service_connection: the resume
    # bucket matches rows against the dangling tool_use's own id.
    tool_id = call.raw_tool_id or call.tool_id
    try:
        run = await autoproject_store.get_run(ctx.autoproject_run_id)
        if run is None or run["autoproject_id"] != ctx.autoproject_id:
            return _store_error(AutoProjectRunNotFoundError(ctx.autoproject_run_id))
        if run["status"] not in AUTOPROJECT_RUN_ACTIVE_STATUSES:
            return _store_error(AutoProjectRunFinishedError(ctx.autoproject_run_id, run["status"]))
        handle = await questions.post_question(
            user_id=ctx.user["id"],
            conversation_id=ctx.conversation_id,
            run_id=ctx.autoproject_run_id,
            tool_id=tool_id,
            question=question,
            options=options,
        )
    except Exception:
        # A store hiccup must not kill the run: the model can call again.
        logger.exception(
            "ask_autoproject_question failed (conversation=%s, run=%s)",
            ctx.conversation_id, ctx.autoproject_run_id,
        )
        return json.dumps({
            "error": (
                "ask_autoproject_question failed because of a server error; the "
                "question was not posted. Try the call again."
            ),
            "code": "ask_autoproject_question_failed",
        })

    await _emit_durable(ctx, questions.make_question_message(handle))
    raise SuspendForAutoProjectQuestion(
        handle_id=handle["id"], tool_id=tool_id, run_id=ctx.autoproject_run_id,
    )


async def _enrich_params_for_preview(
    req_type: str, validated_params: dict, user: dict,
) -> None:
    """Resolve human-readable names into ``validated_params`` (in place)
    for the approval card's preview display.

    Server-injected fields (not in the handlers' _ALLOWED_PARAMS), one
    ladder per request type. New handlers (and all plugin handlers) override the
    ``ActionRequestHandler.enrich_params_for_preview`` hook instead --
    called by ``_handle_create_action_request`` right after this ladder;
    the remaining arms here are slated to migrate onto that hook.
    """
    # (The send_slack_message and send_telegram_message arms moved onto
    # the plugin handlers' enrich_params_for_preview hooks --
    # plugins/slack/handlers.py and plugins/telegram/handlers.py.)

    if req_type == "create_calendar_invite":
        from chat.action_request_types import _resolve_calendar_name
        calendar_name = await _resolve_calendar_name(
            validated_params["calendar_id"], user,
        )
        if calendar_name:
            validated_params["calendar_name"] = calendar_name

    # Resolve Drive folder ids to human names for the preview cards.
    # Server-injected (not in _ALLOWED_PARAMS), parallel to calendar_name.
    if req_type == "upload_to_drive":
        from chat.action_request_types._drive import _resolve_folder_name
        if validated_params.get("folder_id"):
            folder_name = await _resolve_folder_name(
                validated_params["folder_id"], user,
            )
            if folder_name:
                validated_params["folder_name"] = folder_name
        if validated_params.get("new_folder_parent_id"):
            parent_name = await _resolve_folder_name(
                validated_params["new_folder_parent_id"], user,
            )
            if parent_name:
                validated_params["new_folder_parent_name"] = parent_name

    if req_type == "create_drive_folder" and validated_params.get("parent_folder_id"):
        from chat.action_request_types._drive import _resolve_folder_name
        parent_name = await _resolve_folder_name(
            validated_params["parent_folder_id"], user,
        )
        if parent_name:
            validated_params["parent_folder_name"] = parent_name


async def _handle_create_action_request(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Open an approval card and suspend (``create_action_request``)."""
    from chat.action_request_types import get_handler

    if ctx.is_slack_origin:
        # Slack-driven runs have no web UI to render the Approve / Revise
        # / Deny card, and the call now blocks on that resolution.
        # Short-circuit with a structured error instead of suspending
        # forever.
        return json.dumps({
            "error": (
                "create_action_request is not available in "
                "Slack-driven conversations. The approval "
                "UI lives in the Quest web app, which the "
                "user is not using for this conversation. "
                "Deliver your proposal as part of the Slack "
                "reply text instead."
            ),
        })
    if ctx.is_user_subagent:
        # Defense in depth: the tool is not in USER_SUBAGENT_TOOLS, but
        # never let a cross-user subagent propose writes to the target
        # user.
        return json.dumps({
            "error": (
                "create_action_request is not available in "
                "cross-user subagent conversations. Return "
                "your findings via return_to_caller instead."
            ),
        })
    if ctx.is_inference_api:
        # The tool is not in INFERENCE_API_TOOLS: nobody is watching an
        # inference run to resolve a card, so the blocking call would
        # only strand it.
        return json.dumps({
            "error": (
                "create_action_request is not available in inference API "
                "runs. Report what you could not do via "
                "return_final_response instead."
            ),
        })

    args = call.args
    req_type = args.get("request_type", "")
    req_params = args.get("params", {})
    req_reasoning = args.get("reasoning", "")

    if ctx.is_public and req_type not in PUBLIC_ACTION_REQUEST_TYPES:
        # Public-project hard reject, before the registry is consulted:
        # only the Quest Docs and Quest Tables cards exist there (the
        # public tool schema advertises exactly these, but schema trimming
        # is not a security boundary -- this is). Every other type reads
        # or writes internal data; plugin types are never listed.
        return json.dumps({
            "error": (
                f"Request type {req_type!r} is not available in "
                "public-project conversations: only this project's public "
                "docs and tables can be changed here, and writes to "
                "external services, memories, skills and routines need a "
                "regular (private) conversation."
            ),
            "supported_types": sorted(PUBLIC_ACTION_REQUEST_TYPES),
        })

    # Feature-flagged: only conversations started with the user_subagents
    # flag may launch cross-user subagent runs.
    flag_blocked = (
        req_type == "run_user_subagent"
        and not ctx.user_subagents_enabled
    )
    if req_type == "subagent_return" or flag_blocked:
        # subagent_return is created only by the return_to_caller arm
        # inside subagent conversations; the generic path must not mint
        # one.
        handler = None
    else:
        handler = get_handler(req_type)
    if flag_blocked:
        if not ctx.user_subagents_gate_open:
            blocked_error = (
                "Cross-user subagents are disabled "
                "server-wide. An admin can enable the "
                "feature in Settings > Features."
            )
        else:
            blocked_error = (
                "run_user_subagent requires the "
                "'user_subagents' conversation flag, "
                "which is not enabled here. Flags are "
                "set only on a conversation's FIRST "
                "message (the composer Flags popover, "
                "or a leading "
                "%%flags[user_subagents] line) -- tell "
                "the user to start a new conversation "
                "with the flag enabled."
            )
        return json.dumps({"error": blocked_error})
    if not handler:
        # Registry-derived (not the core enum) so plugin-registered types
        # are advertised too; subagent_return stays hidden.
        from chat.action_request_types import get_all_type_names
        supported = [
            name for name in get_all_type_names()
            if name != ActionRequestType.SUBAGENT_RETURN.value
        ]
        return json.dumps({
            "error": f"Unknown request type: {req_type}",
            "supported_types": supported,
        })

    try:
        validated_params = handler.validate_params(req_params)
        # Second-stage validation against the upstream service (e.g. a
        # plugin's upstream dry-run endpoint). Default no-op on the base
        # class. Network / 5xx fallthroughs are absorbed inside the
        # handlers as WARNINGs -- only ValueError reaches here.
        validated_params = await handler.validate_against_upstream(
            validated_params, ctx.user,
        )
        # Skill create/edit pre-card checks: name collision, project
        # access, and preview-name enrichment all run in the same async,
        # user-and-project_id-bearing place as the upstream dry-runs.
        # A rejection raises ValueError so it reuses the existing
        # "Invalid parameters" early-return below -- surfaced same-turn
        # BEFORE any card so the model can self-correct. The execute-time
        # guards in the handlers remain the authoritative TOCTOU close.
        if req_type in ("create_skill", "edit_skill"):
            from chat.action_request_types.skill_precard import (
                skill_precard_check,
            )
            await skill_precard_check(
                req_type, validated_params, ctx.user, ctx.project_id,
                conversation_id=ctx.conversation_id,
            )
        # archive_memory pre-card check: the memory must exist in the named
        # scope (personal, or the conversation's project) and still be
        # active; its text is snapshotted for the card preview.
        if req_type == "archive_memory":
            from chat.action_request_types.archive_memory import (
                archive_memory_precard_check,
            )
            await archive_memory_precard_check(
                validated_params, ctx.user, ctx.project_id,
            )
        # rename_autoproject pre-card check: only a run may ask, for its own
        # AutoProject, and only once the title is no longer the default one
        # (until then complete_autoproject_run's autoproject_title names it
        # without a card); the current title is snapshotted for the preview.
        if req_type == "rename_autoproject":
            from chat.action_request_types.rename_autoproject import (
                rename_autoproject_precard_check,
            )
            await rename_autoproject_precard_check(
                validated_params, ctx.user, ctx.autoproject_id,
            )
        # Routine create/edit pre-card checks: project scoping, routine
        # existence, name collision, and skill access, plus preview
        # enrichment (current name, skill names, prompt content_diff) and
        # the optimistic-concurrency token capture. Same contract as the
        # skill pre-card check above.
        if req_type in ("create_routine", "edit_routine"):
            from chat.action_request_types.routine_precard import (
                routine_precard_check,
            )
            await routine_precard_check(
                req_type, validated_params, ctx.user, ctx.project_id,
            )
        # Quest Docs write_doc pre-card check: the doc access rule must say
        # "approval" (a directly writable doc is refused -- call the tool;
        # hidden / denied / unread docs get the tool's own error), and the
        # operation is dry-run against the live body, plus preview
        # enrichment (title, mode, scope, share summary, content_diff,
        # image preview). Same contract as the skill pre-card check above.
        if req_type == "write_doc":
            from chat.action_request_types.doc_precard import (
                doc_precard_check,
            )
            await doc_precard_check(
                validated_params, ctx.user, ctx.project_id,
                ctx.conversation_id,
            )
        # Quest Tables pre-card checks (create_table / change_table_schema /
        # write_table_rows): gate, the access rule with the conversation's
        # context (is_public re-derived from the project row, so a public
        # conversation's card reaches only its own public tables), full
        # validation against the live table, and the server-only preview
        # keys. Same contract as the skill pre-card check above; Slack runs
        # are refused again there.
        from chat.action_request_types.table_precard import (
            TABLE_REQUEST_TYPES,
            table_precard_check,
        )
        if req_type in TABLE_REQUEST_TYPES:
            await table_precard_check(
                req_type, validated_params, ctx.user, ctx.project_id,
                ctx.conversation_id, is_slack_origin=ctx.is_slack_origin,
            )
    except ValueError as e:
        return json.dumps({
            "error": f"Invalid parameters: {e}",
        })

    await _enrich_params_for_preview(req_type, validated_params, ctx.user)
    await handler.enrich_params_for_preview(validated_params, ctx.user)

    # NOTE: the wait handle + sentinel deliberately use the
    # provider-native call.raw_tool_id, not the loop-resolved fallback id
    # (pre-extraction behavior, preserved as-is).
    request_id, wait_handle_id = await _open_action_request_card(
        ctx,
        request_type=req_type,
        validated_params=validated_params,
        reasoning=req_reasoning,
        card_reasoning=req_reasoning,
        handler=handler,
        tool_id=call.raw_tool_id,
    )

    # Imported here: chat.realtime imports this package.
    from chat.realtime.bus import publish_request_count_changed
    await publish_request_count_changed(ctx.user["id"])

    # Suspend the agent loop on the linked wait-handle row. The resume
    # bucket on the next run closes the dangling create_action_request
    # tool_use using the row's response, delivered to the model as the
    # verdict + optional feedback + result.
    raise SuspendForActionRequest(
        handle_id=wait_handle_id,
        tool_id=call.raw_tool_id,
        request_id=request_id,
    )


async def _handle_request_service_connection(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Open an inline connect card and suspend (``request_service_connection``).

    See chat/connect_requests.py. The card lives in the web app, so every
    run kind without a watching web user is refused up front (the same
    reasoning as ``create_action_request``); a routine run is refused too,
    because a scheduled run would sit suspended until someone opened the
    conversation.
    """
    from chat import connect_requests

    if ctx.is_slack_origin:
        return json.dumps({
            "error": (
                "request_service_connection is not available in "
                "Slack-driven conversations: the connect card lives in the "
                "Quest web app. Tell the user which service to connect in "
                "Settings > Data Connections instead."
            ),
        })
    if ctx.is_user_subagent or ctx.is_inference_api:
        return json.dumps({
            "error": (
                "request_service_connection is not available in this run: "
                "there is no user watching to connect a service. Report "
                "what you could not do in your response instead."
            ),
        })
    if ctx.routine_id:
        return json.dumps({
            "error": (
                "request_service_connection is not available in routine "
                "runs. Say which service the routine needs and that the user "
                "can connect it in Settings > Data Connections."
            ),
        })

    inner_args = call.args.get("arguments", {}) or {}
    if not isinstance(inner_args, dict):
        inner_args = {}
    service = str(inner_args.get("service") or "").strip().lower()
    reason = str(inner_args.get("reason") or "")

    row, error = connect_requests.find_connect_target(ctx.user, service)
    if error is not None:
        return json.dumps(error)
    assert row is not None

    fields = connect_requests.card_fields(row, reason)
    # Provider-native id, like create_action_request: the resume bucket
    # matches rows against the dangling tool_use's own id.
    tool_id = call.raw_tool_id or call.tool_id
    handle = await tool_wait_handle_store.create_handle(
        user_id=ctx.user["id"],
        conversation_id=ctx.conversation_id,
        kind=connect_requests.HANDLE_KIND,
        tool_id=tool_id,
        payload=dict(fields),
    )
    await _emit_durable(ctx, {
        "type": connect_requests.MESSAGE_TYPE,
        "wait_handle_id": handle["id"],
        "status": "open",
        **fields,
    })
    raise SuspendForServiceConnection(
        handle_id=handle["id"], tool_id=tool_id, service=fields["service"],
    )


async def _handle_wait_for_handles(
    ctx: RunContext, call: ToolCall, turn: TurnState,
) -> str:
    """Block on wait-handle rows (``tool_call`` riding ``wait_for_handles``)."""
    if ctx.is_slack_origin:
        return json.dumps({
            "error": "wait_for_handles is not available in Slack-driven conversations.",
        })
    inner_args = call.args.get("arguments", {}) or {}
    if isinstance(inner_args, dict):
        inner_args.pop("intent_message", None)
    else:
        inner_args = {}
    return await _await_wait_for_handles(
        ctx, inner_args, tool_id=call.tool_id,
    )


# Loop-handled tools, keyed by registry key (see registry_key_for). Any
# tool call whose key is absent here falls through to the shared
# _dispatch_tool_call in the conversation loop.
TURN_TOOL_HANDLERS: dict[str, TurnToolHandler] = {
    "agent_task": _handle_agent_task,
    "agent_task_parallel": _handle_agent_task_parallel,
    "agent_task_parallel_template": _handle_agent_task_parallel_template,
    "send_slack_reply_and_get_response": _handle_send_slack_reply,
    "return_to_caller": _handle_return_to_caller,
    "return_final_response": _handle_return_final_response,
    ROUTINE_COMPLETED_KEY: _handle_routine_completed,
    ROUTINE_COMPLETED_VIA_TOOL_CALL_KEY: _handle_routine_completed,
    COMPLETE_AUTOPROJECT_RUN_KEY: _handle_complete_autoproject_run,
    COMPLETE_AUTOPROJECT_RUN_VIA_TOOL_CALL_KEY: _handle_complete_autoproject_run,
    ASK_AUTOPROJECT_QUESTION_KEY: _handle_ask_autoproject_question,
    ASK_AUTOPROJECT_QUESTION_VIA_TOOL_CALL_KEY: _handle_ask_autoproject_question,
    UPDATE_AUTOPROJECT_AGENT_BRIEF_KEY: _handle_update_autoproject_agent_brief,
    UPDATE_AUTOPROJECT_AGENT_BRIEF_VIA_TOOL_CALL_KEY: _handle_update_autoproject_agent_brief,
    "create_action_request": _handle_create_action_request,
    WAIT_FOR_HANDLES_KEY: _handle_wait_for_handles,
    REQUEST_SERVICE_CONNECTION_KEY: _handle_request_service_connection,
}
