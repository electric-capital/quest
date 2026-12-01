"""Shared single-turn LLM execution engine for top-level conversations and sub-agents.

Centralizes the logic that both ``chat/gemini_api/conversation.py`` and
``chat/gemini_api/sub_agent.py`` rely on so model policy, deprecated-model
remapping, metadata wrapping, streaming, refusal-fallback handling, Gemini
MIME-type error recovery, and usage recording cannot drift between them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from typing import Any, Awaitable, Callable, Optional
from zoneinfo import ZoneInfo, available_timezones

from chat.gemini_api.constants import (
    NESTED_SUB_AGENT_ALLOWED_MODELS,
    SUB_AGENT_DISALLOWED_MODELS,
    TEMPLATE_BATCH_ALLOWED_MODELS,
    _DEPRECATED_MODELS,
)
from chat.llm.config import (
    get_backend_for_model,
    get_model_display_name,
    get_provider_for_model,
)
from chat.storage import utc_timestamp
from config import model_selection
from db.llm_call_store import record_api_call

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Model canonicalization & policy enforcement
# ---------------------------------------------------------------------------


def canonicalize_model(model: str) -> str:
    """Remap deprecated aliases and admin-retired models to their replacements."""
    resolved = _DEPRECATED_MODELS.get(model, model)
    return model_selection.resolve_model_replacement(resolved)


def check_model_policy(model: str, *, public: bool = False) -> Optional[str]:
    """Enforce admin Model Selection visibility rules (``config/model_selection.py``).

    Returns ``None`` if allowed, or a user/model-readable error message when
    the model is disabled for the target visibility (private or public).
    """
    if model_selection.is_model_allowed(model, public=public):
        return None
    visibility = "public" if public else "private"
    return (
        f"The model {get_model_display_name(model)} is not allowed in "
        f"{visibility} conversations. "
        "Pick another model from the model menu and send again."
    )


def validate_sub_agent_model(
    model: str,
    *,
    level: int = 1,
    template_batch: bool = False,
    public: bool = False,
) -> tuple[str, Optional[str]]:
    """Canonicalize and validate a model ID for sub-agent execution.

    Enforces ``_DEPRECATED_MODELS`` remapping, ``TEMPLATE_BATCH_ALLOWED_MODELS``,
    ``SUB_AGENT_DISALLOWED_MODELS``, ``NESTED_SUB_AGENT_ALLOWED_MODELS`` (for
    ``level == 2``), and ``config.model_selection.is_model_allowed``.

    Returns:
        ``(canonical_model, error_message)`` where ``error_message`` is ``None``
        if the model is permitted.
    """
    canonical = canonicalize_model(model)

    if template_batch and canonical not in TEMPLATE_BATCH_ALLOWED_MODELS:
        allowed = ", ".join(sorted(TEMPLATE_BATCH_ALLOWED_MODELS))
        return canonical, (
            f"Model '{canonical}' is not allowed for template batching. "
            f"Allowed models: {allowed}"
        )

    if canonical in SUB_AGENT_DISALLOWED_MODELS:
        return canonical, (
            f"Model '{canonical}' is not permitted for sub-agents. "
            "Specify a different `model`."
        )

    if level == 2 and canonical not in NESTED_SUB_AGENT_ALLOWED_MODELS:
        allowed = ", ".join(sorted(NESTED_SUB_AGENT_ALLOWED_MODELS))
        return canonical, (
            f"Model '{canonical}' is not permitted for 2nd-level sub-agents; "
            f"choose one of: {allowed}"
        )

    if not model_selection.is_model_allowed(canonical, public=public):
        visibility = "public" if public else "private"
        return canonical, (
            f"Model '{canonical}' ({get_model_display_name(canonical)}) is not "
            f"allowed in {visibility} conversations by admin model selection rules. "
            "Specify a different `model`."
        )

    return canonical, None


# ---------------------------------------------------------------------------
# Message metadata envelope
# ---------------------------------------------------------------------------


def wrap_message_with_metadata(
    message: str,
    user_timezone: str,
    loaded_skills_content: str = "",
    attached_filenames: list[str] | None = None,
) -> str:
    """Wrap a user or sub-agent prompt in an XML envelope with UTC and local time.

    The wrapped message is sent to the LLM so it has accurate time context.
    The original raw message is stored in chat history separately (by the caller).
    """
    now_utc = datetime.now(dt_timezone.utc)
    utc_readable = now_utc.strftime("%A, %B %d, %Y %H:%M:%S UTC")

    if user_timezone and user_timezone in available_timezones():
        tz = ZoneInfo(user_timezone)
        now_local = now_utc.astimezone(tz)
        local_readable = now_local.strftime("%A, %B %d, %Y %I:%M:%S %p %Z")
        local_line = f"User Local Time: {local_readable} ({user_timezone})"
    else:
        local_line = "User Local Time: (unknown timezone)"

    metadata_lines = [
        "<message_metadata>",
        f"UTC Time: {utc_readable}",
        local_line,
    ]
    if attached_filenames:
        clean_names = [n for n in attached_filenames if isinstance(n, str) and n]
        if clean_names:
            metadata_lines.append(
                "Files attached to this message (in this chat's workspace, "
                "readable via your file tools): " + ", ".join(clean_names)
            )
    metadata_lines.append("</message_metadata>")

    parts = [
        "\n".join(metadata_lines),
    ]

    if loaded_skills_content:
        parts.append(
            "<conversation_skills_loaded>\n"
            "The user has loaded the following skills into this conversation. "
            "These skills apply to the ENTIRE conversation from this point forward, "
            "not just this message. Treat them as persistent instructions for all "
            "subsequent messages.\n\n"
            f"{loaded_skills_content}\n"
            "</conversation_skills_loaded>"
        )

    parts.append(
        "<message>\n"
        f"{message}\n"
        "</message>"
    )

    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Streaming, error recovery, and usage recording
# ---------------------------------------------------------------------------


def flush_partial_text(
    text_parts: list[str], structured_messages: list[dict],
) -> None:
    """Append accumulated streamed text as a durable structured message."""
    if not text_parts:
        return
    partial_text = "".join(text_parts)
    if partial_text.strip():
        structured_messages.append({
            "type": "text",
            "role": "assistant",
            "content": partial_text,
            "timestamp": utc_timestamp(),
        })


async def stream_model_turn(
    provider: Any,
    session: Any,
    current_message: Any,
    *,
    on_text_delta: Optional[Callable[[str], Awaitable[None]]] = None,
    on_model_fallback: Optional[Callable[[dict, list[str]], Awaitable[None]]] = None,
    structured_messages: Optional[list[dict]] = None,
) -> tuple[list[str], list[Any]]:
    """Stream one model turn from ``provider.send_message_stream``.

    Forwards text deltas to ``on_text_delta`` (if supplied), handles
    ``model_fallback`` events (flushing pre-switch text into
    ``structured_messages`` when provided and invoking ``on_model_fallback``),
    and preserves partial streamed text on ``CancelledError`` or any other
    exception before re-raising.
    """
    text_parts: list[str] = []
    function_calls: list[Any] = []
    try:
        async for event in provider.send_message_stream(session, current_message):
            if event.type == "text":
                text_parts.append(event.text)
                if on_text_delta is not None:
                    await on_text_delta(event.text)
            elif event.type == "tool_call":
                function_calls.append(event)
            elif event.type == "model_fallback":
                if structured_messages is not None:
                    flush_partial_text(text_parts, structured_messages)
                    text_parts.clear()
                    structured_messages.append({
                        "type": "model_fallback",
                        "role": "assistant",
                        **event.data,
                        "timestamp": utc_timestamp(),
                    })
                if on_model_fallback is not None:
                    await on_model_fallback(event.data, text_parts)
    except asyncio.CancelledError:
        if structured_messages is not None:
            flush_partial_text(text_parts, structured_messages)
        raise
    except Exception:
        if structured_messages is not None:
            flush_partial_text(text_parts, structured_messages)
        raise
    return text_parts, function_calls


def _strip_gemini_file_parts_if_mime_error(
    provider: Any,
    current_message: Any,
    exc: Exception,
) -> Optional[list[Any]]:
    """If ``exc`` is a Gemini ``INVALID_ARGUMENT`` caused by file URI parts,
    return a cleaned copy of ``current_message`` with text error notes; else None."""
    error_str = str(exc)
    is_mime_error = (
        "INVALID_ARGUMENT" in error_str
        and isinstance(current_message, list)
        and any(
            getattr(p, "file_data", None)
            for p in current_message
            if hasattr(p, "file_data")
        )
    )
    if not is_mime_error:
        return None

    from chat.llm.gemini_provider import GeminiProvider
    if not isinstance(provider, GeminiProvider):
        return None

    from google.genai import types
    cleaned_parts = []
    for part in current_message:
        if getattr(part, "file_data", None):
            mime = getattr(part.file_data, "mime_type", "unknown")
            cleaned_parts.append(types.Part.from_text(
                text=(
                    f"[File upload error: the file ({mime}) was uploaded "
                    f"but the content generation API rejected it with: "
                    f"{error_str}. Advise the user to use run_script to "
                    f"extract contents programmatically instead.]"
                ),
            ))
        else:
            cleaned_parts.append(part)
    return cleaned_parts


@dataclass
class ModelTurnResult:
    """Outcome of one streamed LLM turn including usage and timing."""

    text_parts: list[str]
    function_calls: list[Any]
    usage: Any
    duration_ms: int
    provider_name: str
    fallback_events: list[dict] = field(default_factory=list)


async def execute_model_turn(
    *,
    provider: Any,
    session: Any,
    current_message: Any,
    conversation_id: str,
    user: dict[str, Any],
    model: str,
    call_type: Any,
    level: int = 1,
    agent_name: Optional[str] = None,
    provider_name: Optional[str] = None,
    on_text_delta: Optional[Callable[[str], Awaitable[None]]] = None,
    on_model_fallback: Optional[Callable[[dict, list[str]], Awaitable[None]]] = None,
    structured_messages: Optional[list[dict]] = None,
    record_api_call_fn: Callable[..., Awaitable[Any]] = record_api_call,
) -> ModelTurnResult:
    """Execute one model turn with streaming, MIME recovery, and usage recording."""
    fallback_events: list[dict] = []

    async def _wrapped_fallback(data: dict, text_parts: list[str]) -> None:
        fallback_events.append(data)
        if on_model_fallback is not None:
            await on_model_fallback(data, text_parts)

    turn_start_time = time.time()
    try:
        text_parts, function_calls = await stream_model_turn(
            provider,
            session,
            current_message,
            on_text_delta=on_text_delta,
            on_model_fallback=_wrapped_fallback,
            structured_messages=structured_messages,
        )
    except Exception as exc:
        cleaned = _strip_gemini_file_parts_if_mime_error(provider, current_message, exc)
        if cleaned is None:
            raise
        logger.warning(
            "LLM API rejected file part(s) in message — stripping "
            "file URI parts and retrying (conversation=%s, user=%s): %s",
            conversation_id, user.get("email"), exc,
        )
        turn_start_time = time.time()
        text_parts, function_calls = await stream_model_turn(
            provider,
            session,
            cleaned,
            on_text_delta=on_text_delta,
            on_model_fallback=_wrapped_fallback,
            structured_messages=structured_messages,
        )

    turn_usage = provider.get_usage(session)
    turn_duration_ms = int((time.time() - turn_start_time) * 1000)

    resolved_provider_name = provider_name
    if not resolved_provider_name:
        try:
            resolved_provider_name = get_provider_for_model(model)
        except ValueError:
            resolved_provider_name = "gemini"

    try:
        record_kwargs: dict[str, Any] = {
            "conversation_id": conversation_id,
            "user_id": user["id"],
            "model": model,
            "call_type": call_type,
            "input_tokens": turn_usage.input_tokens,
            "output_tokens": turn_usage.output_tokens,
            "duration_ms": turn_duration_ms,
            "cached_tokens": turn_usage.cached_tokens,
            "provider": resolved_provider_name,
            "backend": get_backend_for_model(model),
            "level": level,
            "raw_usage": turn_usage.raw_usage,
        }
        if agent_name is not None:
            record_kwargs["agent_name"] = agent_name
        await record_api_call_fn(**record_kwargs)
    except Exception:
        logger.warning("Failed to record API call usage", exc_info=True)

    return ModelTurnResult(
        text_parts=text_parts,
        function_calls=function_calls,
        usage=turn_usage,
        duration_ms=turn_duration_ms,
        provider_name=resolved_provider_name,
        fallback_events=fallback_events,
    )
