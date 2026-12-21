"""Main conversation loop for the LLM integration.

Contains the run_conversation_turn() entry point called from the WebSocket handler.
Uses the LLMProvider interface so any backend (Gemini, Anthropic) can be used.
"""

import asyncio
import json
import time
import traceback
import logging
import uuid
from datetime import datetime, timezone as dt_timezone
from typing import Any, Callable, Awaitable
from zoneinfo import ZoneInfo, available_timezones

from chat.storage import utc_timestamp, ChatStorage, run_to_completion
from config.server_config import load_server_config
from db.llm_call_store import record_api_call
from db.models import ApiCallType, ToolWaitHandleStatus
from db import tool_wait_handle_store
from chat.gemini_api.constants import _DEPRECATED_MODELS, get_proxy_base_url
from chat.gemini_api.session import (
    get_or_create_chat,
    _active_chats,
)
from chat.gemini_api.history import (
    _save_sdk_history,
    _load_sdk_history,
)
from chat.gemini_api.system_prompt import get_system_prompt
from chat.gemini_api.tool_dispatch import (
    _dispatch_tool_call,
    _log_large_tool_result,
    invalid_tool_arguments_result,
)
from chat.gemini_api.run_context import RunContext
from chat.gemini_api.turn_core import (
    canonicalize_model,
    check_model_policy,
    execute_model_turn,
    flush_partial_text as _flush_partial_text,
    stream_model_turn,
    wrap_message_with_metadata as _wrap_message_with_metadata,
)
from chat.gemini_api.turn_tools import (
    _WAIT_FOR_HANDLES_MAX_IDS,
    TURN_TOOL_HANDLERS,
    ASK_AUTOPROJECT_QUESTION_KEY,
    ASK_AUTOPROJECT_QUESTION_VIA_TOOL_CALL_KEY,
    FinishInferenceResponse,
    FinishAutoProjectRun,
    REQUEST_SERVICE_CONNECTION_KEY,
    SuspendForActionRequest,
    SuspendForServiceConnection,
    SuspendForSlackReply,
    SuspendForAutoProjectQuestion,
    SuspendForWaitHandles,
    ToolCall,
    TurnState,
    _build_wait_for_handles_result,
    _emit_durable,
    public_blocked_result,
    public_loop_tool_blocked,
    registry_key_for,
)
from chat.gemini_api.usage import UsageAccumulator
from chat.llm.config import (
    get_provider_for_model,
    get_provider_instance,
    get_backend_for_model,
    get_model_display_name,
    model_instance_id,
)

logger = logging.getLogger(__name__)


async def _build_user_message_with_attachments(
    provider,
    wrapped_message: str,
    attachment_specs: list[dict],
    workspace_root,
    model: str = "",
) -> Any:
    """Build a provider-appropriate multimodal user-turn payload.

    For each attachment spec ``{workspace_path, mime_type, filename, ...}``:
    1. Resolve the absolute file path under ``workspace_root`` (the
       conversation workspace root, where composer attachments are stored).
    2. Call ``provider.upload_file`` to obtain a provider-specific ref.
    3. Convert that ref into a provider-native content part via
       ``provider.make_file_part``.

    Anthropic's path is sync (the ref is already the content block dict);
    Gemini's path waits for the File API to mark the upload ACTIVE.

    When ``upload_file`` returns None (image too large for Anthropic, or
    Gemini File API failure), the failed part is replaced by a text note
    so the model knows the user intended to attach an image and where to
    find it in the workspace.

    Returns a list suitable for ``send_message_stream``: for Anthropic, a
    list of content-block dicts (text + image blocks); for Gemini, a list
    of ``types.Part`` parts (text + file parts).
    """
    parts: list[Any] = [provider.make_text_part(wrapped_message)]
    for spec in attachment_specs:
        rel = spec.get("workspace_path") or ""
        mime_type = spec.get("mime_type") or ""
        filename = spec.get("filename") or rel.rsplit("/", 1)[-1]
        abs_path = (workspace_root / rel).resolve()
        try:
            abs_path.relative_to(workspace_root.resolve())
        except ValueError:
            # Path escape attempt -- skip with a text note and continue.
            parts.append(provider.make_text_part(
                f"Pasted image '{filename}' could not be attached "
                f"(invalid path)."
            ))
            continue
        if not abs_path.exists() or not abs_path.is_file():
            parts.append(provider.make_text_part(
                f"Pasted image '{filename}' could not be attached "
                f"(file not found at /{rel})."
            ))
            continue
        try:
            file_ref = await provider.upload_file(
                file_path=str(abs_path),
                mime_type=mime_type,
                display_name=filename,
                model=model,
            )
        except Exception:
            logger.warning(
                "Composer attachment upload raised (path=%s, mime=%s)",
                abs_path, mime_type, exc_info=True,
            )
            file_ref = None
        if file_ref is None:
            parts.append(provider.make_text_part(
                f"Pasted image '{filename}' could not be attached for "
                f"inline analysis. The file is still available in the "
                f"workspace at /{rel}."
            ))
            continue
        try:
            parts.append(provider.make_file_part(file_ref))
        except Exception:
            logger.warning(
                "Composer attachment make_file_part raised (mime=%s)",
                mime_type, exc_info=True,
            )
            parts.append(provider.make_text_part(
                f"Pasted image '{filename}' could not be attached for "
                f"inline analysis. The file is still available in the "
                f"workspace at /{rel}."
            ))
    return parts


async def _stream_turn(
    ctx: RunContext,
    current_message: Any,
) -> tuple[list[str], list[Any]]:
    """Stream one model turn, forwarding text deltas and fallback notices to ``ctx.on_event``.

    Delegates to :func:`chat.gemini_api.turn_core.stream_model_turn`.
    """
    async def _on_text(chunk: str) -> None:
        await ctx.on_event({"type": "text", "content": chunk})

    async def _on_fallback(data: dict, _text_parts: list[str]) -> None:
        await ctx.on_event({"type": "model_fallback", **data})

    return await stream_model_turn(
        ctx.provider,
        ctx.chat,
        current_message,
        on_text_delta=_on_text,
        on_model_fallback=_on_fallback,
        structured_messages=ctx.structured_messages,
    )


async def _persist_sdk_history(conversation_id: str, chat: Any, provider: Any) -> None:
    """Save the session to sdk_history.json in a worker thread.

    The mid-turn save point of ``run_conversation_turn``: called once per
    model response that requested tools, before any of them is dispatched,
    so the file ends on the dangling tool_use(s) that a suspend, a Stop or
    a restart mid-tool resumes from. Nothing else touches the session
    while the run awaits this, so serializing it off the loop is safe. The
    write runs to completion even if the run is cancelled meanwhile, so a
    cancel handler that amends the file never races it.
    ``_save_sdk_history`` logs and swallows its own failures.
    """
    try:
        await run_to_completion(
            asyncio.to_thread(_save_sdk_history, conversation_id, chat, provider),
        )
    except Exception:
        logger.warning(
            "SDK history save failed (conversation=%s)",
            conversation_id, exc_info=True,
        )


def _load_persisted_tool_results(conversation_id: str) -> dict[str, str]:
    """Map ``tool_id`` -> ``tool_output`` for every ``tool_result`` row in
    the conversation's ``chat_history.json``.

    Used by the resume bucket to close dangling tool_uses whose handler
    DID run but whose result never reached the SDK session: when a batch
    of parallel tool calls contains a ``create_action_request`` suspend,
    the loop still dispatches the batch's other calls and persists their
    ``tool_result`` messages, then unwinds before ``format_tool_results``
    -- so on resume those results live only in chat_history.json. Later
    rows win on duplicate ids. Best-effort: any read failure yields ``{}``
    and the caller falls back to the ``interrupted`` marker.
    """
    try:
        data = ChatStorage.get_conversation(conversation_id) or {}
        messages = data.get("messages") or []
    except Exception:
        logger.debug(
            "Failed to load persisted tool results (conversation=%s)",
            conversation_id, exc_info=True,
        )
        return {}
    out: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("type") != "tool_result":
            continue
        tid = msg.get("tool_id")
        output = msg.get("tool_output")
        if isinstance(tid, str) and tid and isinstance(output, str):
            out[tid] = output
    return out


_STOPPED_NOTE_WITH_INPUT = (
    "The user pressed Stop on this request instead of approving it, so it "
    "was NOT executed and the conversation was halted. They have now sent "
    "a new message, which follows in this turn -- treat it as the current "
    "instruction. Do not re-issue the stopped request unless the new "
    "message asks for it."
)
_STOPPED_NOTE_NO_INPUT = (
    "The user pressed Stop on this request instead of approving it, so it "
    "was NOT executed and the conversation was halted. No new user message "
    "has arrived yet; end your turn without re-issuing the request."
)


def _stopped_action_request_result(response: dict, message: str) -> dict:
    """Tool result for a ``create_action_request`` tool_use whose card the
    user stopped.

    ``response`` is the wait-handle row's ``{"verdict": "stopped", ...}``
    dict written by the resolve endpoint; ``message`` is this run's user
    input (empty on a headless resume, which the resume gate normally
    prevents for stopped rows). The verdict stays ``stopped`` either way;
    only the explanatory ``note`` changes.
    """
    out = dict(response)
    out.setdefault("verdict", "stopped")
    out["note"] = _STOPPED_NOTE_WITH_INPUT if message else _STOPPED_NOTE_NO_INPUT
    return out


async def _read_chat_history(conversation_id: str) -> dict | None:
    """Read and parse chat_history.json once for the turn-start lookups.

    The read + parse runs in a worker thread (the file grows with the
    transcript). Writers replace the file atomically, so a read never sees
    a partial write; a failed threaded read is still retried once
    synchronously on the event loop, and a genuinely corrupt file raises
    from there, as a direct read always did.
    """
    try:
        return await asyncio.to_thread(ChatStorage.get_conversation, conversation_id)
    except Exception:
        logger.debug(
            "Threaded chat_history.json read failed for %s; retrying on the loop",
            conversation_id, exc_info=True,
        )
        return ChatStorage.get_conversation(conversation_id)


def _resolve_workspace_notice_flags_disk(
    conversation_id: str,
    project_id: str | None,
    chat_data: dict | None,
) -> tuple[dict[str, bool], bool]:
    """Disk portion of workspace notice-flag detection.

    Safe to run in a worker thread: returns ``(flags, newly_flagged_legacy)``
    without touching the event-loop-owned session cache.
    """
    if not project_id:
        return {}, False
    flags: dict[str, bool] = {}
    newly_flagged_legacy = False
    try:
        ChatStorage.get_conversation_workspace_root(conversation_id).mkdir(
            parents=True, exist_ok=True,
        )
        flags = ChatStorage.conversation_flags_from(chat_data)
        if flags.get("own_workspace"):
            return flags, False
        messages = chat_data.get("messages") if isinstance(chat_data, dict) else None
        updates = {"own_workspace": True}
        if any(
            isinstance(m, dict) and m.get("role") == "assistant"
            for m in (messages or [])
        ):
            updates["legacy_shared_workspace"] = True
        # Compare-and-set against a fresh read: a from-conversation (or a
        # concurrent turn) that set own_workspace after the turn-start read
        # wins, so a converted chat is never flagged legacy.
        wrote = ChatStorage.set_conversation_flags(
            conversation_id, updates, only_if_unset="own_workspace",
        )
        if not wrote:
            # Lost the race (or nothing to annotate): report what is on disk
            # now, e.g. a just-set converted_from_standalone.
            return ChatStorage.get_conversation_flags(conversation_id), False
        flags.update(updates)
        newly_flagged_legacy = bool(updates.get("legacy_shared_workspace"))
    except Exception:
        logger.warning(
            "Workspace notice-flag detection failed for conversation %s",
            conversation_id, exc_info=True,
        )
    return flags, newly_flagged_legacy


def _apply_legacy_workspace_invalidation(
    user_id: int,
    conversation_id: str,
) -> None:
    """Drop the cached SDK session when a conversation is newly flagged legacy."""
    from chat.gemini_api.session import remove_chat_session
    remove_chat_session(user_id, conversation_id)
    logger.info(
        "Conversation %s detected as a legacy project conversation "
        "(earlier files in the shared project workspace)", conversation_id,
    )


def _resolve_workspace_notice_flags(
    user_id: int,
    conversation_id: str,
    project_id: str | None,
    chat_data: dict | None,
) -> dict[str, bool]:
    """Run legacy-workspace detection and return the conversation's notice flags.

    ``chat_data`` is the turn's already-parsed chat_history.json
    (``_read_chat_history``), so detection costs no extra read.

    Standalone conversations (``project_id`` None) are never touched and
    get ``{}``. For a project conversation this:

    * makes sure the conversation workspace dir exists;
    * on the first turn without the ``own_workspace`` marker, decides once
      whether the conversation is a legacy project conversation -- one with
      at least one assistant message, whose earlier files may therefore
      live in the shared project workspace -- and if so sets
      ``legacy_shared_workspace``; either way ``own_workspace`` is then set
      (one compare-and-set ``set_conversation_flags`` rewrite, skipped when a
      fresh read already shows ``own_workspace``) so the check never runs
      again (see ``chat.storage.CONVERSATION_NOTICE_FLAGS`` for why the
      workspace dir's presence is not the signal);
    * returns the flags (``legacy_shared_workspace`` /
      ``converted_from_standalone`` / ``own_workspace``) for the prompt
      builders.

    A turn that newly sets ``legacy_shared_workspace`` also drops the
    in-memory chat session, which still carries the previous system
    prompt; the session is rebuilt from sdk_history.json with the new one.

    Never raises: the flags are advisory, so any failure is logged and the
    flags read so far (possibly ``{}``) are returned.
    """
    flags, newly_flagged_legacy = _resolve_workspace_notice_flags_disk(
        conversation_id, project_id, chat_data,
    )
    if newly_flagged_legacy:
        _apply_legacy_workspace_invalidation(user_id, conversation_id)
    return flags


async def _resolve_workspace_notice_flags_async(
    user_id: int,
    conversation_id: str,
    project_id: str | None,
    chat_data: dict | None,
) -> dict[str, bool]:
    """Async counterpart to :func:`_resolve_workspace_notice_flags`.

    Offloads the directory creation and ``set_conversation_flags`` file lock +
    read-modify-write to a worker thread while keeping in-memory session
    invalidation on the event loop.
    """
    if not project_id:
        return {}
    flags, newly_flagged_legacy = await asyncio.to_thread(
        _resolve_workspace_notice_flags_disk,
        conversation_id,
        project_id,
        chat_data,
    )
    if newly_flagged_legacy:
        _apply_legacy_workspace_invalidation(user_id, conversation_id)
    return flags


async def run_conversation_turn(
    app,
    user: dict[str, Any],
    message: str,
    conversation_id: str,
    timezone: str,
    model: str | None,
    on_event: Callable[[dict], Awaitable[None]],
    messages_out: list[dict] | None = None,
    project_id: str | None = None,
    routine_id: str | None = None,
    skill_ids: list[str] | None = None,
    origin: str = "web",
    slack_context: dict | None = None,
    attachments: list[dict] | None = None,
    flags: list[str] | None = None,
    attached_filenames: list[str] | None = None,
    thinking_effort: str | None = None,
    autoproject_id: str | None = None,
) -> list[dict]:
    """Run an LLM conversation turn with streaming and tool execution.

    This is the main entry point called from the WebSocket handler.
    It streams the model's response, executes any tool calls via internal
    route dispatch, and returns structured messages for storage.

    Supports multiple LLM providers via the provider abstraction layer.

    Args:
        app: FastAPI app instance (for route dispatch).
        user: Authenticated user dict (has 'email', 'api_key').
        message: User's message text.
        conversation_id: Conversation ID string.
        timezone: User's timezone string.
        model: Model name string, or None to use config default.
        on_event: Async callback to send events to the WebSocket.
        messages_out: Optional shared list the caller passes in. Every
            structured message is appended here as the model produces them,
            so the caller can recover partial results after a
            ``CancelledError`` or one of the suspend sentinels (in either
            case the function unwinds without returning normally).
            Required for any caller that wants to flush ``chat_history.json``
            incrementally or persist a partial transcript on cancel.
        project_id: Optional project ID. Set for a project conversation: it
            gets the project-only tools, the project workspace next to its own
            conversation workspace, and legacy-workspace detection (see
            ``_resolve_workspace_notice_flags``).
        flags: Optional per-conversation flags (e.g. ["nested_subagents"]) read
            from the conversation row by the caller. NULL/empty means no flags.
            The ``nested_subagents`` flag enables 1st-level sub-agents to spawn
            one tier of 2nd-level sub-agents (see chat/conversation_flags.py).
        thinking_effort: The thinking level the user picked in the composer's
            model menu, or None for the model's default. A level the model's
            spec does not list (``thinking_efforts``) is ignored, not an
            error -- the catalog may have changed since the pick was made.
        autoproject_id: The conversation's ``conversations.autoproject_id``, set by the WS
            send path and the wait-handle resume. Marks an AutoProject run: the
            conversation's ``autoproject_runs`` row is resolved up front and both ids
            reach every top-level tool call (``ToolContext.autoproject_id`` /
            ``autoproject_run_id``). The run's AutoProject context (frozen on the run row
            on its first turn, chat.autoprojects.context.load_run_autoproject_context)
            becomes the system prompt's ``## AutoProject`` section, the
            session gets ``AUTOPROJECT_RUN_TOOLS``, and ``flags`` are ignored.
            An AutoProject run never belongs to a project; it is public exactly
            when its AutoProject is (the public-project posture, with
            ``PUBLIC_AUTOPROJECT_RUN_TOOLS``). Raises RuntimeError when
            the run row or the AutoProject is missing.

    Returns:
        List of structured message dicts for storage.
    """
    structured_messages = [] if messages_out is None else messages_out
    start_time = time.time()
    tool_call_count = 0
    turn_count = 0
    # Accumulates top-level and sub-agent usage across all turns in the
    # while loop, so the final stats reflect the total across all
    # tool-call turns, not just the last turn.
    usage_acc = UsageAccumulator()

    # Collect sub-agent tool use/result events for persistence.
    # Keyed by parent_tool_id -> list of event dicts.
    # The wrapper below intercepts sub_agent_* events, stores them here,
    # and still forwards them to the real on_event for live streaming.
    _sub_agent_events: dict[str, list[dict]] = {}

    _original_on_event = on_event

    async def _capturing_on_event(event: dict) -> None:
        """Wrapper around on_event that captures sub-agent events for persistence."""
        event_type = event.get("type", "")
        # sub_agent_finished is also captured so the COMPLETED / ERRORED per-row
        # badge can be reconstructed when the conversation is reloaded.
        if event_type in ("sub_agent_tool_use", "sub_agent_tool_result", "sub_agent_finished"):
            parent_id = event.get("parent_tool_id", "")
            if parent_id:
                _sub_agent_events.setdefault(parent_id, []).append(event)
        await _original_on_event(event)

    on_event = _capturing_on_event

    # Bound once the session exists; the error path saves it if so.
    chat = None
    provider = None

    try:
        # Load config and resolve model (applying deprecated aliases and
        # admin-configured retirement replacements)
        config = load_server_config()
        raw_model = model or config["gemini"]["model"]
        model = canonicalize_model(raw_model)

        # The requested thinking level only counts when the model lists it.
        from chat.llm.config import resolve_model, resolve_thinking_effort
        resolved_effort = resolve_thinking_effort(resolve_model(model), thinking_effort)
        if thinking_effort and resolved_effort is None:
            logger.warning(
                "Ignoring thinking effort %r for model %s on conversation %s: "
                "not one of the model's levels",
                thinking_effort, model, conversation_id,
            )
        thinking_effort = resolved_effort

        # Persist the effective model (and the level it was picked with) to
        # the conversation record. When a retirement replacement occurred
        # (either server-side here or already hydrated by the UI), overwrite
        # the retired model on the row so subsequent opens stay on the
        # replacement.
        from db.conversation_store import set_conversation_model, update_conversation_model
        try:
            if model != raw_model:
                await set_conversation_model(conversation_id, model, thinking_effort)
            else:
                await update_conversation_model(
                    conversation_id, model, thinking_effort, replace_retired=True,
                )
        except Exception:
            pass  # Non-fatal; model metadata is best-effort

        # Resolve the LLM provider for this model
        provider_name = get_provider_for_model(model)
        provider = get_provider_instance(provider_name, model_instance_id(model))

        # Resolve per-conversation flags. ``nested_subagents`` lets 1st-level
        # sub-agents spawn one tier of 2nd-level sub-agents (Haiku / Flash-Lite
        # only). NULL/empty flags mean no opt-in behaviors are active. An
        # AutoProject run takes no flags, whatever a caller passed.
        if autoproject_id:
            flags = None
        from chat.conversation_flags import (
            is_flag_enabled, FLAG_NESTED_SUBAGENTS, FLAG_USER_SUBAGENTS,
        )
        nested_subagents = is_flag_enabled(flags, FLAG_NESTED_SUBAGENTS)
        # Gates the CALLER side of cross-user subagents: proposing
        # run_user_subagent requires the flag on this conversation AND the
        # server-global admin feature gate (config/feature_gates.py) --
        # the gate covers conversations whose flag was persisted before an
        # admin turned the feature off. The launched subagent conversation
        # itself needs no flag.
        from config.feature_gates import FEATURE_USER_SUBAGENTS, is_feature_enabled
        user_subagents_gate_open = is_feature_enabled(FEATURE_USER_SUBAGENTS)
        user_subagents_enabled = (
            user_subagents_gate_open and is_flag_enabled(flags, FLAG_USER_SUBAGENTS)
        )

        # Cross-user subagent conversations (origin="user_subagent") run as
        # the TARGET user with a restricted toolset and a dedicated system
        # prompt. Resolve the linking run row + caller identity up front;
        # both the prompt builder and the return_to_caller arm need them.
        is_user_subagent = origin == "user_subagent"
        # One-shot inference API conversations (origin="inference_api") run
        # headlessly behind POST /api/inference with a restricted toolset
        # and a dedicated no-intermediate-output system prompt; the final
        # answer travels through the return_final_response arm below.
        is_inference_api = origin == "inference_api"
        subagent_run = None
        subagent_caller = None
        if is_user_subagent:
            from db.user_subagent_run_store import get_run_by_subagent_conversation
            from db.user_store import get_user_by_id as _get_user_by_id
            subagent_run = await get_run_by_subagent_conversation(conversation_id)
            if subagent_run is None:
                raise RuntimeError(
                    f"Conversation {conversation_id} has origin="
                    "user_subagent but no user_subagent_runs row"
                )
            subagent_caller = await _get_user_by_id(subagent_run["caller_user_id"])

        # AutoProject runs (conversations.autoproject_id set,
        # origin="autoproject") are conversations outside any project with
        # one autoproject_runs row each; the run-scoped AutoProject tools
        # act on that row.
        autoproject_run = None
        if autoproject_id:
            if project_id:
                raise RuntimeError(
                    f"Conversation {conversation_id} is an AutoProject run and "
                    "cannot belong to a project"
                )
            from db.autoproject_store import get_run_by_conversation
            autoproject_run = await get_run_by_conversation(conversation_id)
            if autoproject_run is None or autoproject_run["autoproject_id"] != autoproject_id:
                raise RuntimeError(
                    f"Conversation {conversation_id} has autoproject_id={autoproject_id} "
                    "but no autoproject_runs row"
                )

        # chat_history.json is read ONCE here; the workspace notice flags
        # (below) are derived from it.
        chat_history_data = await _read_chat_history(conversation_id)

        # Load project guide if this conversation belongs to a project
        resolved_project_guide = ""
        project_data = None
        if project_id:
            from db.project_store import get_project
            project_data = await get_project(user["id"], project_id)
            if project_data is None:
                # Fail closed: the project's mode is unknown.
                raise RuntimeError(
                    f"Conversation {conversation_id} belongs to project "
                    f"{project_id}, which no longer exists"
                )
            resolved_project_guide = project_data.get("guide", "")
        # An AutoProject run has no project (checked above); in its place it gets
        # its AutoProject context: the system prompt's ## AutoProject section. It is
        # frozen on the run row on the first turn, so a resume or a restart
        # rebuilds the identical prompt with the same brief_version.
        run_autoproject_context = None
        autoproject_data = None
        if autoproject_run is not None:
            from chat.autoprojects.context import load_run_autoproject_context
            from db.autoproject_store import get_autoproject_by_id
            autoproject_data = await get_autoproject_by_id(autoproject_id)
            run_autoproject_context = await load_run_autoproject_context(autoproject_run)
            if autoproject_data is None or run_autoproject_context is None:
                raise RuntimeError(
                    f"Conversation {conversation_id} is a run of AutoProject "
                    f"{autoproject_id}, which no longer exists"
                )

        # Conversations of a public project and runs of a public AutoProject
        # get an internet-enabled sandbox and are cut off from every internal
        # resource (skills, memories, connectors, action requests). The flag
        # is read from the project's or the AutoProject's row (both fetched
        # above) on every turn, never from the conversation, and is enforced
        # at the tool tier, the dispatch allowlist, and the loop arms below.
        if autoproject_data is not None:
            is_public = autoproject_data["public"]
        else:
            is_public = bool(project_data and project_data.get("public"))

        # Admin Model Selection usage rules (config/model_selection.py):
        # enforced uniformly via turn_core.check_model_policy.
        policy_error = check_model_policy(model, public=is_public)
        if policy_error is not None:
            raise RuntimeError(policy_error)

        # Resolve auto-loaded skills from the autoloads table. Cross-user
        # subagent conversations skip every autoload tier and instead load
        # ONLY the skills the caller specified (and the caller-side
        # validation confirmed the target can see) -- the target user's
        # personal autoloads must not shape a run they are not driving.
        resolved_skills_content = ""
        from db.skill_store import get_user_autoloaded_skills
        from analytics.ledger import record_skill_load, record_tool_call
        skill_parts = []
        included_skill_ids = set()
        # (source, skill ids) per tier, for the skill_loads ledger.
        tier_loads: list[tuple[str, list[str]]] = []
        if is_public:
            # Public conversations get NO skills of any tier: skill bodies
            # are internal data that must not reach an internet-enabled
            # context.
            pass
        elif is_user_subagent:
            run_skill_ids = subagent_run.get("skill_ids") or []
            if run_skill_ids:
                from db.skill_store import get_accessible_skills_by_ids as _get_by_ids
                run_skills = await _get_by_ids(user["id"], run_skill_ids)
                for skill in run_skills:
                    skill_parts.append(f"### {skill['name']}\n{skill['content']}")
                    included_skill_ids.add(skill["id"])
                tier_loads.append(("subagent_run", [s["id"] for s in run_skills]))
        else:
            autoloaded_skills = await get_user_autoloaded_skills(user["id"])
            if autoloaded_skills:
                for skill in autoloaded_skills:
                    skill_parts.append(f"### {skill['name']}\n{skill['content']}")
                    included_skill_ids.add(skill["id"])
                tier_loads.append(("autoload_user", [s["id"] for s in autoloaded_skills]))

        # Resolve project auto-loaded skills (deduplicated against user auto-loads)
        if project_id and not is_public:
            from db.skill_store import get_project_autoloaded_skills
            project_autoloaded = await get_project_autoloaded_skills(project_id)
            project_new: list[str] = []
            for skill in project_autoloaded:
                if skill["id"] not in included_skill_ids:
                    skill_parts.append(f"### {skill['name']}\n{skill['content']}")
                    included_skill_ids.add(skill["id"])
                    project_new.append(skill["id"])
            tier_loads.append(("autoload_project", project_new))

        # Resolve routine auto-loaded skills (deduplicated against user + project auto-loads)
        if routine_id and not is_public:
            from db.skill_store import get_routine_autoloaded_skills
            routine_autoloaded = await get_routine_autoloaded_skills(
                routine_id, user["id"], project_id,
            )
            routine_new: list[str] = []
            for skill in routine_autoloaded:
                if skill["id"] not in included_skill_ids:
                    skill_parts.append(f"### {skill['name']}\n{skill['content']}")
                    included_skill_ids.add(skill["id"])
                    routine_new.append(skill["id"])
            tier_loads.append(("autoload_routine", routine_new))

        if skill_parts:
            resolved_skills_content = "\n\n".join(skill_parts)

        # Auto-loaded skill bodies land in the system prompt, so the model
        # has read them -- record that for the edit_skill content-edit gate.
        if included_skill_ids:
            ChatStorage.add_skill_read_ids(
                conversation_id, sorted(included_skill_ids)
            )
        # One skill_loads row per skill per tier per system-prompt build
        # (best-effort; see analytics/ledger.py).
        for tier_source, tier_ids in tier_loads:
            record_skill_load(
                conversation_id=conversation_id, user_id=user["id"],
                skill_ids=tier_ids, source=tier_source,
                project_id=project_id, routine_id=routine_id,
            )

        # Resolve conversation-loaded skills (manually loaded via the Skill button)
        loaded_skills_content = ""
        if skill_ids and not is_public:
            from db.skill_store import get_accessible_skills_by_ids
            loaded_skills = await get_accessible_skills_by_ids(user["id"], skill_ids)
            if loaded_skills:
                loaded_skill_parts = []
                for skill in loaded_skills:
                    loaded_skill_parts.append(f"### {skill['name']}\n{skill['content']}")
                loaded_skills_content = "\n\n".join(loaded_skill_parts)
                ChatStorage.add_skill_read_ids(
                    conversation_id, [s["id"] for s in loaded_skills]
                )
                record_skill_load(
                    conversation_id=conversation_id, user_id=user["id"],
                    skill_ids=[s["id"] for s in loaded_skills], source="composer",
                    project_id=project_id, routine_id=routine_id,
                )

        # Project conversations only: legacy-workspace detection plus the
        # notice flags the prompt builders render (never raises).
        notice_flags = await _resolve_workspace_notice_flags_async(
            user["id"], conversation_id, project_id, chat_history_data,
        )
        del chat_history_data  # don't hold the parsed transcript all turn
        legacy_shared_workspace = bool(notice_flags.get("legacy_shared_workspace"))
        converted_from_standalone = bool(notice_flags.get("converted_from_standalone"))

        # The user's saved memories go into the standard prompt only: a
        # public run must not see internal data, a cross-user
        # subagent runs in the target's account for a caller who must not
        # read their memories, and an inference run is headless.
        memories_content = ""
        if not (is_public or is_user_subagent or is_inference_api):
            from chat.memory_prompt import load_memories_content
            memories_content = await load_memories_content(user["id"])
        # The project's own memories go into every project conversation's
        # prompt, public ones included (they are the project's, readable
        # there anyway through the project_memory_* tools).
        project_memories_content = ""
        if project_id and not (is_user_subagent or is_inference_api):
            from chat.memory_prompt import load_project_memories_content
            project_memories_content = await load_project_memories_content(project_id)

        from api.instructions import get_user_connected_services
        from chat.project_db import PROJECT_DB_SERVICE_KEY, with_project_db_service_async
        from config.user_connections import build_connected_accounts_paragraph
        connected_services = await with_project_db_service_async(
            get_user_connected_services(user), project_id,
        )
        from chat.video_renders import VIDEO_SERVICE_KEY
        if is_user_subagent or is_inference_api:
            # Refused at dispatch too (RunProfile.allow_video_rendering).
            connected_services[VIDEO_SERVICE_KEY] = False
        # Never rendered into the public prompt (spec 11.5).
        connected_accounts = (
            "" if is_public else build_connected_accounts_paragraph(user)
        )
        is_slack_origin = origin == "slack"
        if is_user_subagent:
            from chat.gemini_api.system_prompt import get_user_subagent_system_prompt
            system_prompt = get_user_subagent_system_prompt(
                user["api_key"],
                base_url=get_proxy_base_url(),
                connected_services=connected_services,
                target_user_name=user.get("name", ""),
                target_user_email=user["email"],
                caller_name=(subagent_caller or {}).get("name", ""),
                caller_email=(subagent_caller or {}).get("email", ""),
                skills_content=resolved_skills_content,
                connected_accounts=connected_accounts,
            )
        elif is_inference_api:
            from chat.gemini_api.system_prompt import (
                get_inference_api_system_prompt,
            )
            system_prompt = get_inference_api_system_prompt(
                user["api_key"],
                base_url=get_proxy_base_url(),
                connected_services=connected_services,
                user_name=user.get("name", ""),
                user_email=user["email"],
                skills_content=resolved_skills_content,
                connected_accounts=connected_accounts,
            )
        elif is_public:
            # Public prompt: NO proxy preamble (it embeds the
            # user's real API key), no skills, no memory instructions, no
            # system-skills enumeration, no connector docs.
            from chat.autoprojects.constants import AUTOPROJECTS_SERVICE_KEY
            from chat.browser_sessions import BROWSER_SERVICE_KEY
            from chat.gemini_api.system_prompt import (
                get_public_project_system_prompt,
            )
            from config.feature_gates import browser_enabled_for
            browser_enabled = browser_enabled_for(user["email"])
            project_db_enabled = connected_services[PROJECT_DB_SERVICE_KEY]
            video_enabled = connected_services.get(VIDEO_SERVICE_KEY, False)
            system_prompt = get_public_project_system_prompt(
                user_name=user.get("name", ""),
                user_email=user["email"],
                project_guide=resolved_project_guide,
                is_routine=bool(routine_id),
                browser_enabled=browser_enabled,
                video_enabled=video_enabled,
                project_db_enabled=project_db_enabled,
                legacy_shared_workspace=legacy_shared_workspace,
                converted_from_standalone=converted_from_standalone,
                project_memories_content=project_memories_content,
                autoproject_context=(
                    run_autoproject_context.text if run_autoproject_context else ""
                ),
            )
            connected_services = {
                PROJECT_DB_SERVICE_KEY: project_db_enabled,
                BROWSER_SERVICE_KEY: browser_enabled,
                VIDEO_SERVICE_KEY: video_enabled,
                AUTOPROJECTS_SERVICE_KEY: autoproject_run is not None,
            }
        else:
            system_prompt = get_system_prompt(
                user["api_key"],
                base_url=get_proxy_base_url(),
                connected_services=connected_services,
                user_name=user.get("name", ""),
                user_email=user["email"],
                project_guide=resolved_project_guide,
                skills_content=resolved_skills_content,
                has_project=bool(project_id),
                is_slack=is_slack_origin,
                nested_subagents=nested_subagents,
                is_routine=bool(routine_id),
                legacy_shared_workspace=legacy_shared_workspace,
                converted_from_standalone=converted_from_standalone,
                connected_accounts=connected_accounts,
                memories_content=memories_content,
                project_memories_content=project_memories_content,
                autoproject_context=(
                    run_autoproject_context.text if run_autoproject_context else ""
                ),
            )
        ChatStorage.set_system_prompt(conversation_id, system_prompt)
        # Always load saved SDK history from disk so it's available as a
        # fallback when the in-memory session is discarded (e.g., model change).
        key = (user["id"], conversation_id)
        history = None
        disk_history = None
        disk_provider = None
        disk_result = _load_sdk_history(conversation_id)
        if disk_result is not None:
            disk_history, disk_provider = disk_result
        if key not in _active_chats:
            # Only use disk history when its provider format matches the
            # target model's provider.  Without this check, Gemini-format
            # history (role:"model", parts:[...]) could be fed into an
            # Anthropic session (which expects role:"assistant",
            # content:[...]), causing the model to receive 30K tokens of
            # data it cannot interpret as conversation turns.
            if disk_history and disk_provider == provider_name:
                history = disk_history
            elif disk_history:
                logger.info(
                    "Disk history provider (%s) does not match target "
                    "provider (%s) for conversation %s; discarding "
                    "incompatible history.",
                    disk_provider, provider_name, conversation_id,
                )

        from chat.llm.run_profiles import WEB_PROFILE, resolve_run_profile
        from chat.llm.tool_schemas import provider_tools_for_profile

        run_profile = resolve_run_profile(
            origin=origin,
            is_public=is_public,
            is_routine=bool(routine_id),
            is_autoproject=autoproject_run is not None,
            is_slack=is_slack_origin,
            is_user_subagent=is_user_subagent,
            is_inference_api=is_inference_api,
        )
        # Keep session_tools=None for standard web runs so get_or_create_chat
        # uses chat.llm.tool_schemas.TOP_LEVEL_TOOLS by default.
        session_tools = (
            None if run_profile is WEB_PROFILE
            else provider_tools_for_profile(run_profile)
        )

        chat = get_or_create_chat(
            provider, user["id"], conversation_id, model, system_prompt,
            history=history, disk_history=disk_history, disk_provider=disk_provider,
            tools=session_tools, thinking_effort=thinking_effort,
        )

        # Self-heal histories corrupted by formerly-unserialized concurrent
        # runs (an orphaned mid-history tool_use otherwise 400s every API
        # call for this conversation, permanently). No-op on healthy
        # histories and on providers without strict pairing rules.
        repaired_blocks = provider.repair_session_history(chat)
        if repaired_blocks:
            logger.warning(
                "Repaired %d orphaned tool block(s) / malformed tool argument(s) in conversation %s "
                "history before running",
                repaired_blocks, conversation_id,
            )

        # All per-run state is now resolved -- bundle it so helpers (and,
        # incrementally, the tool arms) take one ctx argument instead of
        # long parameter lists. on_event is already the capturing wrapper.
        ctx = RunContext(
            app=app,
            user=user,
            conversation_id=conversation_id,
            timezone=timezone,
            model=model,
            origin=origin,
            project_id=project_id,
            routine_id=routine_id,
            slack_context=slack_context,
            provider=provider,
            provider_name=provider_name,
            chat=chat,
            is_slack_origin=is_slack_origin,
            is_user_subagent=is_user_subagent,
            is_inference_api=is_inference_api,
            is_public=is_public,
            nested_subagents=nested_subagents,
            user_subagents_enabled=user_subagents_enabled,
            user_subagents_gate_open=user_subagents_gate_open,
            subagent_run=subagent_run,
            subagent_caller=subagent_caller,
            resolved_project_guide=resolved_project_guide,
            resolved_skills_content=resolved_skills_content,
            on_event=on_event,
            structured_messages=structured_messages,
            usage_acc=usage_acc,
            workspace_notice_flags=notice_flags,
            autoproject_id=autoproject_id,
            autoproject_run_id=autoproject_run["id"] if autoproject_run else None,
        )

        wrapped_message = _wrap_message_with_metadata(
            message, timezone, loaded_skills_content=loaded_skills_content,
            attached_filenames=attached_filenames,
        )

        # Dangling tool_use recovery. The loaded session may end on an
        # assistant turn whose tool_use has no matching tool_result, in
        # two cases:
        #   1. The dispatch arm raised one of the suspend sentinels
        #      (SuspendForWaitHandles, SuspendForSlackReply): the matching
        #      tool_wait_handles row holds the resolution. We close the
        #      tool_use using the row's response.
        #   2. The tool call was cancelled before a tool_result landed
        #      (server restart mid-tool, hard cancel, etc.): no
        #      wait-handle row exists. We close with a synthetic
        #      "interrupted" marker so the model can recover cleanly.
        # Sending a plain user message in either state would leave the
        # tool_use unanswered and Anthropic rejects the next API call.
        pending_tool_uses_with_args = provider.get_pending_tool_use_args(chat)
        # Resolve each dangling tool_use against the wait-handle table by
        # tool_id. Rows with kind="slack_reply" indicate a
        # send_slack_reply_and_get_response suspend; kind="action_request"
        # a create_action_request suspend; kind="service_connection" a
        # request_service_connection suspend; kind="autoproject_question" an
        # ask_autoproject_question suspend.
        wait_handle_by_tool_id: dict[str, dict] = {}
        if pending_tool_uses_with_args:
            for tool_id, _tname, _args in pending_tool_uses_with_args:
                row = await tool_wait_handle_store.get_handle_by_tool_id(
                    user["id"], conversation_id, tool_id,
                )
                if row is not None:
                    wait_handle_by_tool_id[tool_id] = row

        slack_reply_pending_present = any(
            row.get("kind") == "slack_reply"
            for row in wait_handle_by_tool_id.values()
        )

        if pending_tool_uses_with_args:
            logger.info(
                "Resuming conversation %s with %d pending tool_use(s); "
                "wait-handle rows matched=%d",
                conversation_id,
                len(pending_tool_uses_with_args),
                len(wait_handle_by_tool_id),
            )
            tool_results_for_resume: list[dict[str, Any]] = []
            # Lazily loaded: only a dangling tool_use with no wait-handle
            # row (a sibling of a parallel create_action_request suspend,
            # or a mid-tool restart) needs chat_history.json consulted.
            persisted_results: dict[str, str] | None = None
            for tool_id, tool_name, args in pending_tool_uses_with_args:
                row = wait_handle_by_tool_id.get(tool_id)
                if row is not None and row.get("kind") == "slack_reply":
                    response = row.get("response") or {}
                    payload_dict = row.get("payload") or {}
                    if row.get("status") == ToolWaitHandleStatus.PENDING:
                        # Should be rare: the resume kicked before the
                        # debounce flush completed. Close with a still-
                        # waiting marker so the model knows nothing came
                        # in yet (it can re-issue the tool if it wants).
                        result_str = json.dumps({
                            "status": "still_waiting",
                            "note": "User has not replied yet.",
                        })
                    else:
                        result_str = json.dumps({
                            "user_reply": response.get("user_reply", ""),
                            "posted_ts": payload_dict.get("posted_ts", ""),
                        })
                    tool_results_for_resume.append({
                        "name": tool_name,
                        "result": result_str,
                        "tool_id": tool_id,
                        "extra_parts": [],
                    })
                elif row is not None and row.get("kind") == "action_request":
                    # create_action_request suspends: close the dangling
                    # tool_use with the wait-handle row's response, which
                    # was set verbatim by the action_request_routes
                    # resolve endpoint:
                    #   {"verdict": "executed", "request_id": N, "result": {...}}
                    #   {"verdict": "denied",   "request_id": N, "result": {"denied": true}}
                    #   {"verdict": "denied",   "request_id": N,
                    #    "feedback": "<user text>",
                    #    "result": {"denied": true, "feedback": "<user text>"}}
                    #   {"verdict": "stopped",  "request_id": N,
                    #    "result": {"stopped": true}}
                    # Match this branch BEFORE the wait_for_handles
                    # catch-all so an action_request row never funnels
                    # through the wait_for_handles result-builder.
                    response = row.get("response") or {}
                    if row.get("status") == ToolWaitHandleStatus.PENDING:
                        # Race: the resume kicked before the resolve
                        # endpoint finished updating the row. Close with a
                        # still-waiting marker so the model can decide
                        # what to do (it may re-issue or apologise).
                        result_str = json.dumps({
                            "status": "still_waiting",
                            "note": (
                                "User has not resolved the action request yet."
                            ),
                        })
                    elif row.get("status") == ToolWaitHandleStatus.STOPPED:
                        # Stop: the user halted the loop instead of
                        # deciding, and this run is (normally) their next
                        # message. Say so explicitly -- the tool_use may be
                        # hours or days old by now -- so the model treats
                        # the appended message as the new instruction
                        # rather than re-proposing the stopped action.
                        result_str = json.dumps(
                            _stopped_action_request_result(response, message),
                        )
                    else:
                        result_str = json.dumps(response)
                    tool_results_for_resume.append({
                        "name": tool_name,
                        "result": result_str,
                        "tool_id": tool_id,
                        "extra_parts": [],
                    })
                elif row is not None and row.get("kind") == "service_connection":
                    # request_service_connection suspends: close with the
                    # row's response from the connect-request resolve
                    # endpoint ({"status": "connected"|"declined", ...}).
                    # A row the WS stop handler cancelled (or the sweep
                    # timed out) reads as cancelled so the model treats
                    # the service as not connected.
                    response = row.get("response") or {}
                    payload_dict = row.get("payload") or {}
                    if row.get("status") == ToolWaitHandleStatus.PENDING:
                        result_str = json.dumps({
                            "status": "still_waiting",
                            "note": "User has not acted on the connect card yet.",
                        })
                    elif not response:
                        result_str = json.dumps({
                            "status": "cancelled",
                            "service": payload_dict.get("service"),
                            "note": (
                                "The connect card was dismissed without a "
                                "decision (the conversation was stopped). "
                                "Treat the service as not connected; if the "
                                "user sent a new message it follows in this "
                                "turn."
                            ),
                        })
                    else:
                        result_str = json.dumps(response)
                    tool_results_for_resume.append({
                        "name": tool_name,
                        "result": result_str,
                        "tool_id": tool_id,
                        "extra_parts": [],
                    })
                elif row is not None and row.get("kind") == "autoproject_question":
                    # ask_autoproject_question suspends (an AutoProject run of an
                    # AutoProject): close with the user's answer from
                    # chat.autoprojects.service.answer_question. Any other terminal
                    # status (a Stop, a completion cancelling open handles)
                    # reads as cancelled.
                    response = row.get("response") or {}
                    if row.get("status") == ToolWaitHandleStatus.PENDING:
                        result_str = json.dumps({
                            "status": "still_waiting",
                            "note": "The user has not answered the question yet.",
                        })
                    elif row.get("status") == ToolWaitHandleStatus.ACCEPTED:
                        result_str = json.dumps({
                            "answer": response.get("answer", ""),
                        })
                    else:
                        result_str = json.dumps({"status": "cancelled"})
                    tool_results_for_resume.append({
                        "name": tool_name,
                        "result": result_str,
                        "tool_id": tool_id,
                        "extra_parts": [],
                    })
                elif (
                    tool_name == "wait_for_handles"
                    or (tool_name == "tool_call"
                        and args.get("tool_name") == "wait_for_handles")
                ):
                    # wait_for_handles suspends: close with the
                    # DB-derived payload covering all handle ids the model
                    # was waiting on.
                    inner_args = args.get("arguments", args) if tool_name == "tool_call" else args
                    if not isinstance(inner_args, dict):
                        inner_args = {}
                    handle_ids = inner_args.get("handle_ids", [])
                    if not isinstance(handle_ids, list):
                        handle_ids = []
                    handle_ids = [
                        str(h) for h in handle_ids if isinstance(h, str)
                    ][:_WAIT_FOR_HANDLES_MAX_IDS]
                    payload = await _build_wait_for_handles_result(
                        user["id"], handle_ids,
                    )
                    tool_results_for_resume.append({
                        "name": tool_name,
                        "result": json.dumps(payload),
                        "tool_id": tool_id,
                        "extra_parts": [],
                    })
                else:
                    # No wait-handle row. Two cases:
                    #   a) The call DID run and its tool_result is
                    #      persisted in chat_history.json -- a sibling of
                    #      a parallel create_action_request suspend (the
                    #      loop dispatched the whole batch before
                    #      unwinding). Replay that output verbatim.
                    #   b) Cancellation / restart in the middle of a
                    #      regular tool call: close with the interrupted
                    #      marker.
                    if persisted_results is None:
                        persisted_results = await asyncio.to_thread(
                            _load_persisted_tool_results,
                            conversation_id,
                        )
                    replayed = persisted_results.get(tool_id)
                    if replayed is not None:
                        result_str = replayed
                    else:
                        result_str = json.dumps({
                            "status": "interrupted",
                            "note": (
                                "The previous tool call was interrupted "
                                "before completing. Retry if needed."
                            ),
                        })
                    tool_results_for_resume.append({
                        "name": tool_name,
                        "result": result_str,
                        "tool_id": tool_id,
                        "extra_parts": [],
                    })
            current_message: Any = provider.format_tool_results(
                chat, tool_results_for_resume,
            )
            # If no Slack reply tool was pending, the user's wrapped message
            # still needs to reach the model as ordinary input on this turn.
            # Append it alongside the tool_result blocks in the user turn --
            # except when ``message`` is empty, which signals an auto-resume
            # kicked off by a wait-handle resolve (no fresh user input to
            # carry, just close the dangling tool_use).
            if (
                not slack_reply_pending_present
                and isinstance(current_message, list)
                and message
            ):
                provider.append_user_text(current_message, wrapped_message)
        else:
            if not message and not attachments:
                # Auto-resume kicked off by a wait-handle resolve, but the
                # saved session has no dangling tool_use (e.g. the suspended
                # arm completed before the process died, or the user pressed
                # Accept on a card whose model loop already moved past it).
                # Nothing to do -- bail before invoking the model with an
                # empty user turn that would just confuse it.
                logger.info(
                    "Skipping empty-message run for conversation %s: "
                    "no dangling tool_use to resume.",
                    conversation_id,
                )
                return structured_messages
            if attachments:
                # Multimodal user turn: build a provider-appropriate
                # composite (text + image parts/blocks) so the model sees
                # the pasted images alongside the text.
                current_message = await _build_user_message_with_attachments(
                    provider, wrapped_message, attachments,
                    ChatStorage.get_conversation_workspace_root(conversation_id),
                    model=model,
                )
            else:
                current_message = wrapped_message

        # Persist loaded skill IDs to disk so they survive page reloads
        if skill_ids:
            ChatStorage.add_loaded_skill_ids(conversation_id, skill_ids)

        async def _on_text_delta(chunk: str) -> None:
            await ctx.on_event({"type": "text", "content": chunk})

        async def _on_model_fallback(data: dict, _text_parts: list[str]) -> None:
            await ctx.on_event({"type": "model_fallback", **data})

        while True:
            turn_count += 1

            # Execute one model turn via the shared turn core (streaming,
            # refusal-fallback notice persistence, Gemini MIME-type recovery,
            # and per-turn usage recording).
            turn_result = await execute_model_turn(
                provider=provider,
                session=chat,
                current_message=current_message,
                conversation_id=conversation_id,
                user=user,
                model=model,
                call_type=ApiCallType.TOP_LEVEL,
                level=1,
                provider_name=provider_name,
                on_text_delta=_on_text_delta,
                on_model_fallback=_on_model_fallback,
                structured_messages=ctx.structured_messages,
                record_api_call_fn=record_api_call,
            )
            text_parts = turn_result.text_parts
            function_calls = turn_result.function_calls
            usage_acc.add_turn(turn_result.usage, provider_name)

            # Save accumulated text as a structured message
            if text_parts:
                full_text = "".join(text_parts)
                if full_text.strip():
                    structured_messages.append({
                        "type": "text",
                        "role": "assistant",
                        "content": full_text,
                        "timestamp": utc_timestamp(),
                    })

            # If no function calls, the turn is complete
            if not function_calls:
                break

            # Save the session now that it ends on this response's
            # tool_use(s): the state a suspend, a Stop (the cancel handlers
            # amend this file, then rebuild the session from it) or a
            # restart mid-tool resumes from. Tool dispatch never touches
            # the session, so this one save covers the whole batch and any
            # suspend or inference finish raised from it.
            await _persist_sdk_history(conversation_id, chat, provider)

            # Execute each function call and collect responses
            tool_results = []
            turn_state = TurnState()
            # Card suspends collected across this batch (create_action_request,
            # request_service_connection, ask_autoproject_question). A model may
            # emit several of them in ONE turn (parallel tool calls); each
            # opens its own card + wait handle, and the loop keeps
            # dispatching the rest of the batch instead of unwinding on the
            # first suspend (which would leave the later tool_uses
            # undispatched and closed with the "interrupted" marker on
            # resume). The batch-wide suspend is raised after the loop; the
            # resume gate in chat/wait_handles/resume.py holds the
            # continuation until every card is resolved.
            batch_suspends: list[
                SuspendForActionRequest
                | SuspendForServiceConnection
                | SuspendForAutoProjectQuestion
            ] = []
            for fc_event in function_calls:
                tool_call_count += 1
                tool_id = fc_event.tool_id or f"{fc_event.tool_name}_{uuid.uuid4().hex[:8]}"
                args = dict(fc_event.tool_args) if fc_event.tool_args else {}

                # Extract intent_message before passing args to tool execution
                intent_message = args.pop("intent_message", "")
                if intent_message and len(intent_message) > 50:
                    intent_message = intent_message[:50]

                # _emit_durable appends to structured_messages BEFORE
                # emitting the event so any on_event callback that flushes
                # messages_out to disk (e.g. the Slack dispatcher's
                # incremental flush) sees this tool_use. Without this
                # ordering a long-running tool such as
                # send_slack_reply_and_get_response could suspend for minutes
                # or hours before the matching tool_result triggers a flush,
                # leaving the conversation view blank on refresh.
                await _emit_durable(ctx, {
                    "type": "tool_use",
                    "tool_name": fc_event.tool_name,
                    "tool_input": args,
                    "tool_id": tool_id,
                    "intent_message": intent_message,
                }, durable_extra={"role": "assistant"})
                # One tool_calls ledger row per call, at dispatch time so a
                # call that suspends the turn still counts (best-effort;
                # see analytics/ledger.py).
                record_tool_call(
                    user_id=user["id"], tool_name=fc_event.tool_name, args=args,
                    call_type="top_level", conversation_id=conversation_id,
                    tool_id=tool_id, project_id=project_id, routine_id=routine_id,
                )

                # Execute: loop-handled arms (sub-agent spawners, blocking
                # action-request / Slack-reply / wait arms, origin-specific
                # finish tools) via the TURN_TOOL_HANDLERS registry;
                # everything else via shared dispatch. Handlers raise the
                # suspend sentinels; those unwind past this loop unchanged.
                extra_parts = []  # Additional content parts (e.g., uploaded file references)
                registry_key = registry_key_for(fc_event.tool_name, args)
                arm_handler = TURN_TOOL_HANDLERS.get(registry_key)

                if fc_event.tool_args_error:
                    # The provider could not parse the model's arguments
                    # (malformed JSON from a weaker model). Nothing to
                    # dispatch: hand the parse error back as the tool
                    # result so the model can retry, rather than letting
                    # the call run on empty arguments.
                    result = invalid_tool_arguments_result(
                        fc_event.tool_name, fc_event.tool_args_error,
                    )
                    _log_large_tool_result(
                        fc_event.tool_name, args, result, model, False,
                        user_email=user.get("email"), conversation_id=conversation_id,
                    )
                elif public_loop_tool_blocked(ctx.profile, registry_key):
                    # Public hard reject for the loop-handled arms. The
                    # public tiers never advertise these, but prompt/schema
                    # trimming is not a security boundary -- this is. Logged
                    # under the provider-visible tool name ("tool_call" for
                    # the wait_for_handles reject).
                    result = public_blocked_result(registry_key, ctx.profile)
                    _log_large_tool_result(
                        fc_event.tool_name, args, result, model, False,
                        user_email=user.get("email"), conversation_id=conversation_id,
                    )
                elif arm_handler is not None:
                    try:
                        result = await arm_handler(
                            ctx,
                            ToolCall(
                                name=fc_event.tool_name,
                                key=registry_key,
                                tool_id=tool_id,
                                raw_tool_id=fc_event.tool_id,
                                args=args,
                            ),
                            turn_state,
                        )
                    except (
                        SuspendForActionRequest, SuspendForServiceConnection,
                        SuspendForAutoProjectQuestion,
                    ) as suspend_exc:
                        if registry_key not in (
                            "create_action_request",
                            REQUEST_SERVICE_CONNECTION_KEY,
                            ASK_AUTOPROJECT_QUESTION_KEY,
                            ASK_AUTOPROJECT_QUESTION_VIA_TOOL_CALL_KEY,
                        ):
                            # return_to_caller keeps its immediate unwind:
                            # a subagent run has exactly one return.
                            raise
                        # Card + wait handle are already durable (the arm
                        # emitted the action_request / connect_request /
                        # autoproject_question event before raising). No
                        # tool_result for this call -- the resume bucket
                        # closes it with the row's verdict. Keep
                        # dispatching the rest of the batch.
                        batch_suspends.append(suspend_exc)
                        continue
                    _log_large_tool_result(
                        registry_key, args, result, model, False,
                        user_email=user.get("email"), conversation_id=conversation_id,
                    )
                else:
                    # Shared tool dispatch (local tools + HTTP tools)
                    result, extra_parts = await _dispatch_tool_call(
                        app, provider, user, conversation_id, timezone,
                        fc_event.tool_name, args, project_id=project_id,
                        model=model, is_sub_agent=False, is_public=is_public,
                        is_inference_api=ctx.is_inference_api,
                        is_user_subagent=ctx.is_user_subagent,
                        is_slack=ctx.is_slack_origin,
                        # Routine runs keep run_kind "top_level" but may not
                        # suggest doc notes (the suggest_doc_note backstop).
                        is_routine=bool(ctx.routine_id),
                        autoproject_id=ctx.autoproject_id,
                        autoproject_run_id=ctx.autoproject_run_id,
                        connected_services=connected_services,
                    )

                    # Emit conversation_updated event when the name was set
                    if (fc_event.tool_name == "tool_call"
                            and args.get("tool_name") == "set_conversation_name"):
                        try:
                            parsed = json.loads(result)
                            if parsed.get("name_set"):
                                await on_event({
                                    "type": "conversation_updated",
                                    "conversation_id": conversation_id,
                                    "custom_name": parsed["name"],
                                })
                        except Exception:
                            pass  # Don't break the conversation loop

                # _emit_durable appends to structured_messages BEFORE
                # emitting the event so incremental-flush on_event callbacks
                # (see above note on tool_use) can persist the tool_result
                # reliably.
                durable_extra: dict = {"role": "assistant"}
                # Attach sub-agent tool call history for persistence (display-only).
                # This allows the frontend to reconstruct the sub-agent tree
                # when the conversation is loaded from storage.
                if fc_event.tool_name in ("agent_task", "agent_task_parallel", "agent_task_parallel_template"):
                    captured = _sub_agent_events.pop(tool_id, [])
                    if captured:
                        durable_extra["sub_agent_tool_calls"] = captured
                await _emit_durable(ctx, {
                    "type": "tool_result",
                    "tool_id": tool_id,
                    "tool_output": result,
                }, durable_extra=durable_extra)

                # Collect tool result for provider formatting
                tool_results.append({
                    "name": fc_event.tool_name,
                    "result": result,
                    "tool_id": tool_id,
                    "extra_parts": extra_parts,
                })

            if batch_suspends:
                # Every non-suspending call in the batch has run and its
                # tool_result is persisted in chat_history.json (the resume
                # bucket recovers those via _load_persisted_tool_results).
                # Unwind now on the first suspend, carrying the sibling
                # handle ids for logging.
                first = batch_suspends[0]
                first.sibling_handle_ids = [
                    s.handle_id for s in batch_suspends[1:]
                ]
                raise first

            # Send function responses back to the model as the next turn
            current_message = provider.format_tool_results(chat, tool_results)

        # Emit stats using accumulated totals across all turns
        duration_ms = int((time.time() - start_time) * 1000)
        stats = usage_acc.build_stats(
            duration_ms=duration_ms,
            tool_calls=tool_call_count,
            turns=turn_count,
            provider_name=provider_name,
            model=model,
        )
        await _emit_durable(ctx, {"type": "stats", "stats": stats})
        # Turn-end save, synchronous and after the last await of the turn:
        # a Stop that lands earlier finds the previous save on disk (the
        # cancel handlers amend that), and none can land between this save
        # and the return -- a Stop there would make the cancel handler
        # append this turn's text to a history that already holds it.
        _save_sdk_history(conversation_id, chat, provider)

    except SuspendForWaitHandles as exc:
        # Conversation suspended on a wait_for_handles tool_use. The dangling
        # tool_use is already in sdk_history.json (saved right after the
        # model response that requested it, before dispatch) -- nothing
        # else to do here.
        # The resume bucket on the next run reads the (then-resolved) DB row
        # and closes the tool_use cleanly. Do NOT emit error/stats events;
        # this is a successful suspend, not a turn-end.
        logger.info(
            "[wait-suspend] Conversation %s suspended on wait_for_handles "
            "(tool_id=%s, handle_ids=%s, user=%s)",
            conversation_id, exc.tool_id, exc.handle_ids, user["email"],
        )
        return structured_messages
    except SuspendForSlackReply as exc:
        # Same shape as SuspendForWaitHandles: the dangling
        # send_slack_reply_and_get_response tool_use is already on disk and
        # will be closed by the resume bucket once the user replies in
        # Slack (via the slack_reply wait-handle row).
        logger.info(
            "[wait-suspend] Conversation %s suspended on slack_reply "
            "(tool_id=%s, handle_id=%s, channel=%s, thread_ts=%s, user=%s)",
            conversation_id, exc.tool_id, exc.handle_id,
            exc.channel, exc.thread_ts, user["email"],
        )
        return structured_messages
    except SuspendForActionRequest as exc:
        # Same shape as SuspendForSlackReply: the dangling
        # create_action_request tool_use is already on disk and will be
        # closed by the resume bucket once the user clicks Approve /
        # Revise / Deny on the inline card (via the action_request
        # wait-handle row resolved by the action_request_routes resolve
        # endpoint).
        logger.info(
            "[wait-suspend] Conversation %s suspended on action_request "
            "(tool_id=%s, handle_id=%s, request_id=%s, "
            "sibling_handle_ids=%s, user=%s)",
            conversation_id, exc.tool_id, exc.handle_id,
            exc.request_id, exc.sibling_handle_ids, user["email"],
        )
        return structured_messages
    except SuspendForServiceConnection as exc:
        # Same shape as SuspendForActionRequest: the dangling
        # request_service_connection tool_use is on disk and the resume
        # bucket closes it once the connect-request resolve endpoint
        # (chat/connect_request_routes.py) writes the service_connection
        # wait-handle row.
        logger.info(
            "[wait-suspend] Conversation %s suspended on service_connection "
            "(tool_id=%s, handle_id=%s, service=%s, "
            "sibling_handle_ids=%s, user=%s)",
            conversation_id, exc.tool_id, exc.handle_id,
            exc.service, exc.sibling_handle_ids, user["email"],
        )
        return structured_messages
    except SuspendForAutoProjectQuestion as exc:
        # Same shape as SuspendForServiceConnection: the dangling
        # ask_autoproject_question tool_use is on disk and the resume bucket closes
        # it once chat.autoprojects.service.answer_question writes the
        # autoproject_question wait-handle row (or a Stop cancels it). The AutoProject run
        # driver sets the run ``waiting``.
        logger.info(
            "[wait-suspend] Conversation %s suspended on autoproject_question "
            "(tool_id=%s, handle_id=%s, run_id=%s, "
            "sibling_handle_ids=%s, user=%s)",
            conversation_id, exc.tool_id, exc.handle_id,
            exc.run_id, exc.sibling_handle_ids, user["email"],
        )
        return structured_messages
    except FinishInferenceResponse as exc:
        # One-shot inference API run delivered its final answer. This is a
        # successful completion, not a suspend: the tool_use/tool_result
        # pair is already in structured_messages (and flushed to
        # chat_history.json). Do NOT emit error/stats events.
        logger.info(
            "[inference-api] Conversation %s finished via "
            "return_final_response (tool_id=%s, user=%s)",
            conversation_id, exc.tool_id, user["email"],
        )
        return structured_messages
    except FinishAutoProjectRun as exc:
        # A run of an AutoProject was completed by complete_autoproject_run
        # (the run row is already ``completed`` and the closing tool_result
        # is in structured_messages). The run ends here with no further
        # model call; unlike an inference finish it keeps the turn's stats
        # (the run view's cost line) and the turn-end SDK history save.
        # Tool calls after complete_autoproject_run in the same batch are never
        # dispatched.
        logger.info(
            "[autoproject-run] Conversation %s finished via complete_autoproject_run "
            "(tool_id=%s, user=%s)",
            conversation_id, exc.tool_id, user["email"],
        )
        stats = usage_acc.build_stats(
            duration_ms=int((time.time() - start_time) * 1000),
            tool_calls=tool_call_count,
            turns=turn_count,
            provider_name=provider_name,
            model=model,
        )
        await _emit_durable(ctx, {"type": "stats", "stats": stats})
        # Same rule as the turn-end save: after the last await.
        _save_sdk_history(conversation_id, chat, provider)
        return structured_messages
    except Exception as exc:
        logger.exception("Error in run_conversation_turn (user=%s, conversation=%s)", user["email"], conversation_id)
        # Persist the error as a durable structured message BEFORE emitting
        # the event: "error" is in FLUSH_EVENT_TYPES, so the on_event flush
        # writes it to chat_history.json and fans out ``message_appended``.
        # Without this the error only ever existed as a transient WS event
        # -- any tab that was disconnected, expired, or reloaded saw the
        # conversation simply stop with no explanation.
        error_summary = f"{type(exc).__name__}: {exc}"
        structured_messages.append({
            "type": "error",
            "error": error_summary,
            "stacktrace": traceback.format_exc(),
            "timestamp": utc_timestamp(),
        })
        await on_event({
            "type": "error",
            "error": error_summary,
            "stacktrace": traceback.format_exc(),
        })
        # Same rule as the turn-end save: after the error flush, with no
        # await before the raise.
        if chat is not None:
            _save_sdk_history(conversation_id, chat, provider)
        raise

    return structured_messages
