"""Amazon Bedrock Converse API transport using a Bedrock API key.

Amazon Bedrock (https://aws.amazon.com/bedrock) supports API keys
(``ABSK...`` long-term keys or short-term bearer tokens, sent as
``Authorization: Bearer <key>``) on Bedrock Runtime's unified Converse
endpoints:

- ``POST https://bedrock-runtime.<region>.amazonaws.com/model/<id>/converse-stream``
- ``POST https://bedrock-runtime.<region>.amazonaws.com/model/<id>/converse``

Using the native Converse API rather than Bedrock's OpenAI compatibility
layer lets one provider instance invoke every chat model Bedrock hosts
(Anthropic Claude, Amazon Nova, DeepSeek, Meta Llama, Mistral, Qwen,
OpenAI GPT-OSS, and custom/application inference profiles) with streaming,
tool calling, and token-usage accounting, with no ``boto3`` dependency.

Like :class:`chat.llm.ollama_provider.OllamaProvider`, this class
subclasses :class:`OpenRouterProvider` so only the wire transport differs:
``OpenRouterSession``, OpenAI-format stored history in
``sdk_history.json``, tool-result formatting, pending-tool detection,
history repair, ``get_usage()``, and the ``llm_calls_openrouter`` analytics
table (tagged with ``backend="bedrock"``) are all inherited unchanged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import urllib.parse
import uuid
import zlib
from typing import Any, AsyncIterator

from chat.llm.base import StreamEvent
from chat.llm.openrouter_provider import (
    EMPTY_ARGUMENTS_JSON,
    OpenRouterProvider,
    parse_tool_arguments,
)

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT_SECONDS = 15
_READ_TIMEOUT_SECONDS = 300

# Upper bound on a single AWS EventStream binary frame (defensive guard
# against corrupted length fields).
_MAX_EVENT_FRAME_BYTES = 64 * 1024 * 1024

# Minimum output-token budget for ``check_model_access()``. Reasoning models
# on Bedrock (such as Amazon Ergo 1.0) reject smaller values (``1..15``) with
# ``ValidationException: The provided request is not valid``.
_BEDROCK_CHECK_MAX_TOKENS = 16


class BedrockError(RuntimeError):
    """An error returned by Amazon Bedrock (HTTP status or in-stream
    exception frame). ``status_code`` / ``message`` match the attributes
    ``chat/llm/health.py:extract_error_message`` understands."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# ---------------------------------------------------------------------------
# AWS EventStream binary framing (application/vnd.amazon.eventstream)
# ---------------------------------------------------------------------------

def encode_event_stream_frame(headers: dict[str, str], payload: bytes) -> bytes:
    """Encode one AWS EventStream binary frame (string headers + payload).

    Layout (big-endian):
      total_len (4B) | headers_len (4B) | prelude_crc32 (4B)
      | headers (headers_len B) | payload | message_crc32 (4B)
    """
    header_parts: list[bytes] = []
    for name, value in headers.items():
        name_bytes = name.encode("utf-8")
        value_bytes = value.encode("utf-8")
        # Type 7 = UTF-8 string prefixed by uint16 byte length
        header_parts.append(
            struct.pack("!B", len(name_bytes))
            + name_bytes
            + struct.pack("!BH", 7, len(value_bytes))
            + value_bytes
        )
    headers_bytes = b"".join(header_parts)
    total_len = 12 + len(headers_bytes) + len(payload) + 4
    prelude = struct.pack("!II", total_len, len(headers_bytes))
    prelude_crc = struct.pack("!I", zlib.crc32(prelude) & 0xFFFFFFFF)
    body = prelude + prelude_crc + headers_bytes + payload
    message_crc = struct.pack("!I", zlib.crc32(body) & 0xFFFFFFFF)
    return body + message_crc


def _parse_event_headers(data: bytes) -> dict[str, Any]:
    """Decode the headers section of an AWS EventStream frame (types 0..9)."""
    headers: dict[str, Any] = {}
    pos = 0
    end = len(data)
    while pos < end:
        name_len = data[pos]
        pos += 1
        if pos + name_len + 1 > end:
            raise BedrockError("Malformed Bedrock event stream header")
        name = data[pos : pos + name_len].decode("utf-8", "replace")
        pos += name_len
        value_type = data[pos]
        pos += 1

        if value_type == 0:
            value: Any = True
        elif value_type == 1:
            value = False
        elif value_type == 2:
            if pos + 1 > end:
                raise BedrockError("Malformed Bedrock event stream header")
            (value,) = struct.unpack_from("!b", data, pos)
            pos += 1
        elif value_type == 3:
            if pos + 2 > end:
                raise BedrockError("Malformed Bedrock event stream header")
            (value,) = struct.unpack_from("!h", data, pos)
            pos += 2
        elif value_type == 4:
            if pos + 4 > end:
                raise BedrockError("Malformed Bedrock event stream header")
            (value,) = struct.unpack_from("!i", data, pos)
            pos += 4
        elif value_type in (5, 8):
            if pos + 8 > end:
                raise BedrockError("Malformed Bedrock event stream header")
            (value,) = struct.unpack_from("!q", data, pos)
            pos += 8
        elif value_type in (6, 7):
            if pos + 2 > end:
                raise BedrockError("Malformed Bedrock event stream header")
            (val_len,) = struct.unpack_from("!H", data, pos)
            pos += 2
            if pos + val_len > end:
                raise BedrockError("Malformed Bedrock event stream header")
            raw = data[pos : pos + val_len]
            pos += val_len
            value = raw.decode("utf-8", "replace") if value_type == 7 else raw
        elif value_type == 9:
            if pos + 16 > end:
                raise BedrockError("Malformed Bedrock event stream header")
            value = data[pos : pos + 16]
            pos += 16
        else:
            raise BedrockError(f"Unknown Bedrock event stream header type: {value_type}")
        headers[name] = value
    return headers


class EventStreamDecoder:
    """Incremental decoder for ``application/vnd.amazon.eventstream`` chunks."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[tuple[dict[str, Any], bytes]]:
        """Append ``chunk`` and return all complete ``(headers, payload)`` frames."""
        self._buf.extend(chunk)
        frames: list[tuple[dict[str, Any], bytes]] = []
        while len(self._buf) >= 12:
            total_len, headers_len, prelude_crc = struct.unpack_from("!III", self._buf, 0)
            if total_len < 16 or total_len > _MAX_EVENT_FRAME_BYTES:
                raise BedrockError(f"Invalid Bedrock event stream frame length: {total_len}")
            expected_prelude = zlib.crc32(memoryview(self._buf)[:8]) & 0xFFFFFFFF
            if prelude_crc != expected_prelude:
                raise BedrockError("Bedrock event stream prelude checksum mismatch")
            if headers_len > total_len - 16:
                raise BedrockError("Invalid Bedrock event stream headers length")
            if len(self._buf) < total_len:
                break
            frame = bytes(self._buf[:total_len])
            del self._buf[:total_len]
            (message_crc,) = struct.unpack_from("!I", frame, total_len - 4)
            expected_msg = zlib.crc32(frame[:-4]) & 0xFFFFFFFF
            if message_crc != expected_msg:
                raise BedrockError("Bedrock event stream message checksum mismatch")
            headers = _parse_event_headers(frame[12 : 12 + headers_len])
            payload = frame[12 + headers_len : total_len - 4]
            frames.append((headers, payload))
        return frames

    def finish(self) -> None:
        """Ensure no partial frame was truncated at EOF."""
        if self._buf:
            raise BedrockError("Truncated Bedrock event stream frame at end of stream")


# ---------------------------------------------------------------------------
# Message & tool schema conversion (OpenAI history <-> Bedrock Converse)
# ---------------------------------------------------------------------------

def _content_text(content: Any) -> str:
    """Flatten OpenAI message content (string, None, or text parts) to str."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                texts.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                texts.append(part)
        return "\n".join(t for t in texts if t)
    return str(content)


def _parse_arguments(raw: Any) -> dict:
    """Tool arguments as a dict for the request boundary (malformed -> ``{}``)."""
    return parse_tool_arguments(raw)[0]


def to_bedrock_messages(messages: list[dict]) -> list[dict]:
    """Convert OpenAI-format session history into Bedrock Converse messages.

    - ``role="tool"`` results become ``toolResult`` content blocks inside a
      ``role="user"`` message;
    - assistant ``tool_calls`` become ``toolUse`` content blocks with
      object ``input`` (not JSON string);
    - consecutive messages of the same role (e.g. several tool results
      followed by an appended user message) are merged into one message
      so the sequence strictly alternates ``user`` / ``assistant``.
    """
    out: list[dict] = []

    def _push(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "assistant":
            blocks: list[dict] = []
            text = _content_text(message.get("content"))
            if text:
                blocks.append({"text": text})
            for tc in message.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                function = tc.get("function") or {}
                name = function.get("name") or ""
                call_id = tc.get("id") or f"call_{uuid.uuid4().hex[:24]}"
                blocks.append({
                    "toolUse": {
                        "toolUseId": call_id,
                        "name": name,
                        "input": _parse_arguments(function.get("arguments")),
                    },
                })
            _push("assistant", blocks)
        elif role == "tool":
            text = _content_text(message.get("content"))
            _push("user", [{
                "toolResult": {
                    "toolUseId": message.get("tool_call_id") or "",
                    "content": [{"text": text if text else "(empty)"}],
                },
            }])
        else:
            text = _content_text(message.get("content"))
            _push("user", [{"text": text if text else " "}])
    return out


def to_bedrock_tool_config(openai_tools: list[dict]) -> dict | None:
    """Convert OpenAI ``tools`` dicts into a Bedrock Converse ``toolConfig``."""
    tools: list[dict] = []
    for entry in openai_tools or []:
        if not isinstance(entry, dict):
            continue
        fn = entry.get("function") if entry.get("type") == "function" else entry
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict) or not params:
            params = {"type": "object", "properties": {}}
        tools.append({
            "toolSpec": {
                "name": fn["name"],
                "description": fn.get("description") or fn["name"],
                "inputSchema": {"json": params},
            },
        })
    return {"tools": tools} if tools else None


def _additional_model_request_fields(
    wire_id: str, thinking_effort: str | None,
) -> dict | None:
    """Model-family reasoning configuration for Converse's
    ``additionalModelRequestFields``, or None when no effort was picked."""
    if not thinking_effort:
        return None
    lowered = wire_id.lower()
    if "anthropic.claude" in lowered:
        if thinking_effort == "none":
            return None
        return {
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": thinking_effort},
        }
    if "amazon.nova" in lowered:
        if thinking_effort == "none":
            return {"reasoningConfig": {"type": "disabled"}}
        return {
            "reasoningConfig": {
                "type": "enabled",
                "maxReasoningEffort": thinking_effort,
            },
        }
    if "amazon.ergo" in lowered:
        if thinking_effort == "none":
            return None
        return {"reasoning_config": thinking_effort}
    return None


def bedrock_runtime_url(region: str, wire_id: str, action: str) -> str:
    """Build ``https://bedrock-runtime.<region>.amazonaws.com/model/<id>/<action>``
    with colons and slashes in ``wire_id`` (version suffixes, ARNs) encoded."""
    encoded = urllib.parse.quote(wire_id, safe="")
    return f"https://bedrock-runtime.{region}.amazonaws.com/model/{encoded}/{action}"


# ---------------------------------------------------------------------------
# Provider implementation
# ---------------------------------------------------------------------------

class BedrockProvider(OpenRouterProvider):
    """LLMProvider for Amazon Bedrock via the Converse API + API key."""

    def __init__(self, instance_id: str | None = None):
        super().__init__(instance_id)
        self._http = None

    def _bedrock_config(self) -> tuple[str, str | None, dict[str, str]]:
        """``(region, project_id, auth_headers)`` for this instance; raises when unconfigured."""
        from config.inference_providers import (
            DEFAULT_BEDROCK_REGION,
            effective_api_key,
            get_instance,
            normalize_aws_region,
            normalize_bedrock_project_id,
        )

        instance = get_instance(self.instance_id)
        region = (
            normalize_aws_region((instance or {}).get("region"))
            or DEFAULT_BEDROCK_REGION
        )
        project_id = normalize_bedrock_project_id((instance or {}).get("project_id"))
        api_key, _source = effective_api_key(self.instance_id)
        if not api_key:
            raise ValueError(
                f"Amazon Bedrock API key not configured for instance "
                f"'{self.instance_id}'. Add it in Settings > Inference "
                "Providers (admin only)."
            )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        return region, project_id, headers

    def _get_http(self):
        if self._http is None:
            import httpx

            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    _READ_TIMEOUT_SECONDS, connect=_CONNECT_TIMEOUT_SECONDS,
                ),
            )
        return self._http

    def reset_cached_clients(self) -> None:
        """Drop the cached HTTP client so a newly saved key/region takes effect."""
        super().reset_cached_clients()
        self._http = None

    @staticmethod
    def _error_from_body(
        status_code: int,
        body: bytes | str,
        headers: Any = None,
    ) -> BedrockError:
        text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
        message = text.strip()
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            extracted = (
                parsed.get("message")
                or parsed.get("Message")
                or (parsed.get("error") or {}).get("message")
                if isinstance(parsed.get("error"), dict)
                else parsed.get("message") or parsed.get("Message")
            )
            if isinstance(extracted, str) and extracted.strip():
                message = extracted.strip()
        error_type = ""
        if headers is not None:
            raw_type = headers.get("x-amzn-errortype") or headers.get("X-Amzn-Errortype") or ""
            if isinstance(raw_type, str) and raw_type:
                error_type = raw_type.split(":", 1)[0].strip()
        if error_type and message and not message.startswith(error_type):
            message = f"{error_type}: {message}"
        elif error_type and not message:
            message = error_type
        return BedrockError(
            message or f"Amazon Bedrock request failed ({status_code})",
            status_code=status_code,
        )

    async def check_model_access(self, model: str) -> None:
        """Minimal non-streaming ``/converse`` call (16 output tokens).

        Verifies the API key, region, IAM permissions, and model/inference-
        profile availability through the exact same runtime path as real turns.
        Uses ``_BEDROCK_CHECK_MAX_TOKENS`` (16) rather than 1 because Bedrock
        reasoning models such as Amazon Ergo 1.0 reject ``maxTokens < 16``.
        """
        region, project_id, headers = self._bedrock_config()
        wire_id = self._get_openrouter_model_id(model)
        url = bedrock_runtime_url(region, wire_id, "converse")
        payload: dict[str, Any] = {
            "messages": [{"role": "user", "content": [{"text": "ok"}]}],
            "inferenceConfig": {"maxTokens": _BEDROCK_CHECK_MAX_TOKENS},
        }
        if project_id:
            payload["projectIdentifier"] = project_id
        response = await self._get_http().post(
            url,
            headers=headers,
            json=payload,
        )
        if response.status_code >= 400:
            raise self._error_from_body(
                response.status_code, response.content, response.headers,
            )

    async def send_message_stream(
        self,
        session: Any,
        message: Any,
    ) -> AsyncIterator[StreamEvent]:
        """Stream a Bedrock ``/converse-stream`` response as normalized StreamEvents."""
        if isinstance(message, str):
            session.messages.append({"role": "user", "content": message})
        elif isinstance(message, list):
            session.messages.extend(message)

        session.last_usage = {}
        region, project_id, headers = self._bedrock_config()
        wire_id = self._get_openrouter_model_id(session.model)

        from chat.llm.config import resolve_model

        spec = resolve_model(session.model)
        max_tokens = spec.max_output_tokens if spec else 8192

        body: dict[str, Any] = {
            "messages": to_bedrock_messages(session.messages),
            "inferenceConfig": {"maxTokens": max_tokens},
        }
        if project_id:
            body["projectIdentifier"] = project_id
        if session.system_prompt:
            body["system"] = [{"text": session.system_prompt}]
        tool_config = to_bedrock_tool_config(session.tools)
        if tool_config is not None:
            body["toolConfig"] = tool_config
        additional = _additional_model_request_fields(wire_id, session.thinking_effort)
        if additional is not None:
            body["additionalModelRequestFields"] = additional

        url = bedrock_runtime_url(region, wire_id, "converse-stream")
        stream_headers = {
            **headers,
            "Accept": "application/vnd.amazon.eventstream",
        }

        accumulated_text = ""
        tool_calls_by_index: dict[int, dict[str, Any]] = {}

        def _finalized_tool_calls() -> list[dict]:
            calls = []
            for index in sorted(tool_calls_by_index):
                partial = tool_calls_by_index[index]
                raw_arguments = partial["arguments"] or EMPTY_ARGUMENTS_JSON
                _args, error = parse_tool_arguments(raw_arguments)
                calls.append({
                    "id": partial["id"],
                    "type": "function",
                    "function": {
                        "name": partial["name"],
                        "arguments": (
                            EMPTY_ARGUMENTS_JSON if error else raw_arguments
                        ),
                    },
                })
            return calls

        def _append_assistant_message(include_tool_calls: bool) -> None:
            tool_calls = _finalized_tool_calls() if include_tool_calls else []
            if not accumulated_text and not tool_calls:
                return
            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": accumulated_text or None,
            }
            if tool_calls:
                assistant_message["tool_calls"] = tool_calls
            session.messages.append(assistant_message)

        decoder = EventStreamDecoder()
        try:
            async with self._get_http().stream(
                "POST", url, headers=stream_headers, json=body,
            ) as response:
                if response.status_code >= 400:
                    raise self._error_from_body(
                        response.status_code,
                        await response.aread(),
                        response.headers,
                    )
                async for raw_chunk in response.aiter_bytes():
                    if not raw_chunk:
                        continue
                    for frame_headers, payload in decoder.feed(raw_chunk):
                        msg_type = frame_headers.get(":message-type", "event")
                        if msg_type in ("exception", "error"):
                            raise self._error_from_stream_frame(frame_headers, payload)
                        if msg_type != "event":
                            continue
                        event_type = frame_headers.get(":event-type", "")
                        if not payload:
                            continue
                        try:
                            event = json.loads(payload.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            logger.debug(
                                "Skipping non-JSON Bedrock event %r", event_type,
                            )
                            continue
                        if not isinstance(event, dict):
                            continue
                        if event_type == "contentBlockStart":
                            idx = event.get("contentBlockIndex", 0)
                            tool_use = (event.get("start") or {}).get("toolUse")
                            if isinstance(tool_use, dict):
                                tool_calls_by_index[idx] = {
                                    "id": tool_use.get("toolUseId") or "",
                                    "name": tool_use.get("name") or "",
                                    "arguments": "",
                                }
                        elif event_type == "contentBlockDelta":
                            idx = event.get("contentBlockIndex", 0)
                            delta = event.get("delta") or {}
                            if isinstance(delta, dict):
                                text = delta.get("text")
                                if isinstance(text, str) and text:
                                    accumulated_text += text
                                    yield StreamEvent(type="text", text=text)
                                tool_delta = delta.get("toolUse")
                                if isinstance(tool_delta, dict):
                                    partial = tool_calls_by_index.setdefault(
                                        idx, {"id": "", "name": "", "arguments": ""},
                                    )
                                    chunk_in = tool_delta.get("input")
                                    if isinstance(chunk_in, str):
                                        partial["arguments"] += chunk_in
                                    elif isinstance(chunk_in, dict):
                                        partial["arguments"] = json.dumps(chunk_in)
                        elif event_type == "metadata":
                            usage = event.get("usage")
                            if isinstance(usage, dict):
                                self._capture_bedrock_usage(session, usage)
                decoder.finish()
        except asyncio.CancelledError:
            _append_assistant_message(include_tool_calls=False)
            raise

        for partial in tool_calls_by_index.values():
            if not partial["id"]:
                partial["id"] = f"call_{uuid.uuid4().hex[:24]}"

        _append_assistant_message(include_tool_calls=True)

        for index in sorted(tool_calls_by_index):
            partial = tool_calls_by_index[index]
            tool_args, error = parse_tool_arguments(partial["arguments"])
            if error:
                logger.warning(
                    "Model %s streamed malformed arguments for tool call %s (%s): %s",
                    session.model, partial["name"], partial["id"],
                    partial["arguments"][:200],
                )
            yield StreamEvent(
                type="tool_call",
                tool_name=partial["name"],
                tool_args=tool_args,
                tool_id=partial["id"],
                tool_args_error=error,
            )

    @staticmethod
    def _error_from_stream_frame(
        frame_headers: dict[str, Any], payload: bytes,
    ) -> BedrockError:
        exc_type = (
            frame_headers.get(":exception-type")
            or frame_headers.get(":error-code")
            or ""
        )
        message = str(frame_headers.get(":error-message") or "")
        if payload:
            try:
                parsed = json.loads(payload.decode("utf-8", "replace"))
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                body_msg = parsed.get("message") or parsed.get("Message")
                if isinstance(body_msg, str) and body_msg.strip():
                    message = body_msg.strip()
        if exc_type and message and not message.startswith(str(exc_type)):
            message = f"{exc_type}: {message}"
        elif exc_type and not message:
            message = str(exc_type)
        return BedrockError(message or "Amazon Bedrock stream error")

    @staticmethod
    def _capture_bedrock_usage(session: Any, usage: dict) -> None:
        """Record Bedrock Converse usage under the OpenAI key names the
        ``openrouter`` analytics table uses.

        Bedrock's ``inputTokens`` excludes ``cacheReadInputTokens`` and
        ``cacheWriteInputTokens``; ``prompt_tokens`` in this provider family
        includes cached tokens (``cached_prompt_tokens`` is the cache-hit
        subset), so ``prompt_tokens`` is their sum.
        """
        last = session.last_usage
        input_tokens = usage.get("inputTokens")
        output_tokens = usage.get("outputTokens")
        cache_read = usage.get("cacheReadInputTokens")
        cache_write = usage.get("cacheWriteInputTokens")
        if isinstance(input_tokens, int):
            total_prompt = input_tokens
            if isinstance(cache_read, int):
                total_prompt += cache_read
            if isinstance(cache_write, int):
                total_prompt += cache_write
            last["prompt_tokens"] = total_prompt
        if isinstance(output_tokens, int):
            last["completion_tokens"] = output_tokens
        if "prompt_tokens" in last and "completion_tokens" in last:
            last["total_tokens"] = last["prompt_tokens"] + last["completion_tokens"]
        if isinstance(cache_read, int) and cache_read > 0:
            last["cached_prompt_tokens"] = cache_read
