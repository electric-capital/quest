"""Tests for Amazon Bedrock inference provider instances (kind ``bedrock``).

Covers:
- Registry entry, AWS region normalization, credential-file bootstrap (incl.
  optional ``region`` and seeded ``models``), and readiness in
  ``config/inference_providers.py``.
- Model resolution (colon-bearing inference profile ids and ARNs), backend
  label, and provider-class selection in ``chat/llm/config.py``.
- AWS EventStream binary framing (encoding/decoding, chunk splitting, CRC32
  validation, malformed/truncated streams), message & tool-schema conversion,
  reasoning request fields, streaming text/tool calls/usage/errors/cancellation,
  and ``check_model_access`` in ``chat/llm/bedrock_provider.py`` against
  ``httpx.MockTransport``.
- Catalog discovery, pagination, metadata enrichment (MODEL_REGISTRY +
  KNOWN_MODELS), partial IAM resilience, per-region caching, degradation, and
  quick-setup suggestions in ``chat/llm/bedrock_catalog.py`` against stubbed
  ``urllib``.
- Admin endpoints (create, update with region + validation, catalog route,
  quick-setup, delete) and first-run ``POST /app/api/setup/inference/provider``.

No network: every HTTP call is stubbed.
"""

from __future__ import annotations

import asyncio
import io
import json
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

import httpx
import pytest
from fastapi import HTTPException

import chat.llm.bedrock_catalog as bc
import chat.llm.bedrock_pricing as bp
import config.inference_providers as ip
from chat.llm.bedrock_provider import (
    BedrockError,
    BedrockProvider,
    EventStreamDecoder,
    _additional_model_request_fields,
    bedrock_runtime_url,
    encode_event_stream_frame,
    to_bedrock_messages,
    to_bedrock_tool_config,
)
from chat.llm.catalog_cache import CatalogError

ADMIN_USER = {"id": 1, "email": "admin@example.com", "is_admin": True}


def _run(coro):
    return asyncio.run(coro)


def _bedrock(instance_id="bedrock", region="us-east-1", models=()):
    return {
        "id": instance_id,
        "kind": "bedrock",
        "label": "Amazon Bedrock",
        "region": region,
        "models": list(models),
    }


def _event_frame(event_type: str, payload: dict) -> bytes:
    return encode_event_stream_frame(
        {":message-type": "event", ":event-type": event_type, ":content-type": "application/json"},
        json.dumps(payload).encode("utf-8"),
    )


def _exception_frame(exc_type: str, message: str) -> bytes:
    return encode_event_stream_frame(
        {":message-type": "exception", ":exception-type": exc_type, ":content-type": "application/json"},
        json.dumps({"message": message}).encode("utf-8"),
    )


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _stub_urllib(monkeypatch, handler):
    calls: list[tuple[str, dict]] = []

    def fake_urlopen(request, timeout=None):
        headers = {k.lower(): v for k, v in request.header_items()}
        calls.append((request.full_url, headers))
        payload = handler(request.full_url, headers)
        return _Response(json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return calls


def _http_error(code: int, message: str):
    body = json.dumps({"message": message}).encode()
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(body))


class _Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0)
        if len(item) == 3:
            status, body, headers = item
            return httpx.Response(status, content=body, headers=headers)
        status, body = item
        return httpx.Response(status, content=body)


# ---------------------------------------------------------------------------
# Registry, region normalization & config store
# ---------------------------------------------------------------------------

def test_bedrock_kind_registry_entry():
    spec = ip.INSTANCE_KINDS["bedrock"]
    assert spec["label"] == "Amazon Bedrock"
    assert spec["hint"] == "ABSK..."
    assert spec["provider"] == "openrouter"
    assert spec["backend"] == "bedrock"
    assert spec["key_required"] is True
    assert spec["endpoint"] is False
    assert spec["region_required"] is True
    assert spec["upstream_url"] is None
    assert spec["catalog"] == "bedrock"
    assert ip.is_endpoint_kind("bedrock") is False
    assert ip.is_region_kind("bedrock") is True
    assert ip.is_region_kind("openrouter") is False


def test_normalize_aws_region():
    assert ip.normalize_aws_region("us-east-1") == "us-east-1"
    assert ip.normalize_aws_region("  EU-Central-1 ") == "eu-central-1"
    assert ip.normalize_aws_region("us-gov-west-1") == "us-gov-west-1"
    assert ip.normalize_aws_region("ap-southeast-2") == "ap-southeast-2"
    for bad in ("", "   ", "us-east-1.evil.com", "../us-east-1", "us_east_1", "us-east", "123", None, 42):
        assert ip.normalize_aws_region(bad) is None


def test_bedrock_instance_normalization_and_readiness():
    stored = ip.upsert_instance({
        "id": "bedrock", "kind": "bedrock", "label": "",
        "region": "EU-WEST-1", "base_url": "http://ignored",
        "models": ["us.anthropic.claude-sonnet-4-5-20250929-v1:0"],
    })
    assert stored["label"] == "Amazon Bedrock"
    assert stored["region"] == "eu-west-1"
    assert "base_url" not in stored and "api_type" not in stored
    assert ip.get_instance("bedrock")["region"] == "eu-west-1"
    assert ip.instance_configured(ip.get_instance("bedrock")) is False
    ip.write_inference_credentials("bedrock", {"api_key": "ABSK-secret"})
    assert ip.instance_configured(ip.get_instance("bedrock")) is True

    # Invalid/missing region falls back to default on normalization
    defaulted = ip.upsert_instance({"id": "bedrock-2", "kind": "bedrock", "region": "bad!", "models": []})
    assert defaulted["region"] == ip.DEFAULT_BEDROCK_REGION

    # Non-bedrock kinds never carry a region field
    other = ip.upsert_instance({"id": "openrouter", "kind": "openrouter", "region": "us-east-1", "models": []})
    assert "region" not in other


def test_kind_for_credential_file_and_bootstrap_bedrock():
    assert ip.kind_for_credential_file("bedrock") == "bedrock"
    assert ip.kind_for_credential_file("bedrock-2") == "bedrock"
    assert ip.kind_for_credential_file("bedrockx") == "openrouter"

    ip.write_inference_credentials("bedrock", {
        "api_key": "ABSK-one",
        "region": "us-west-2",
        "models": ["us.amazon.nova-pro-v1:0"],
    })
    ip.write_inference_credentials("bedrock-2", {"api_key": "ABSK-two"})
    instances = {i["id"]: i for i in ip.load_inference_config()["instances"]}
    assert instances["bedrock"]["kind"] == "bedrock"
    assert instances["bedrock"]["region"] == "us-west-2"
    assert [m["id"] for m in instances["bedrock"]["models"]] == ["us.amazon.nova-pro-v1:0"]
    assert instances["bedrock-2"]["kind"] == "bedrock"
    assert instances["bedrock-2"]["region"] == ip.DEFAULT_BEDROCK_REGION
    assert instances["bedrock-2"]["models"] == []


# ---------------------------------------------------------------------------
# Resolution & provider selection
# ---------------------------------------------------------------------------

def test_resolve_bedrock_model_ids_and_arns(monkeypatch):
    import chat.llm.config as llm_config
    import chat.llm.health as health

    monkeypatch.setattr(llm_config, "_provider_instances", {})
    monkeypatch.setattr(health, "_store", health.ModelHealthStore(ip.INFERENCE_PROVIDERS_FILE.parent / "h.json"))

    profile_id = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    arn_id = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/team-profile"
    ip.upsert_instance(_bedrock(models=[
        {"id": profile_id, "name": "US Claude Sonnet 4.5", "context_length": 200_000, "max_completion_tokens": 64_000},
        {"id": arn_id, "name": "Team Profile"},
    ]))

    spec = llm_config.resolve_model(f"bedrock:{profile_id}")
    assert spec is not None
    assert (spec.instance_id, spec.wire_id) == ("bedrock", profile_id)
    assert spec.provider == "openrouter" and spec.backend == "bedrock"
    assert spec.max_input_tokens == 200_000 and spec.max_output_tokens == 64_000
    assert llm_config.get_backend_for_model(f"bedrock:{profile_id}") == "bedrock"
    assert llm_config.session_state_group(spec) == "openrouter"

    arn_spec = llm_config.resolve_model(f"bedrock:{arn_id}")
    assert arn_spec is not None and arn_spec.wire_id == arn_id

    # Hidden until key exists
    assert f"bedrock:{profile_id}" not in llm_config.get_configured_models()
    ip.write_inference_credentials("bedrock", {"api_key": "ABSK-secret"})
    assert f"bedrock:{profile_id}" in llm_config.get_configured_models()

    # Factory selects BedrockProvider and caches per instance
    provider = llm_config.get_provider_instance("openrouter", "bedrock")
    assert isinstance(provider, BedrockProvider) and provider.instance_id == "bedrock"
    assert llm_config.get_provider_instance("openrouter", "bedrock") is provider


# ---------------------------------------------------------------------------
# AWS EventStream binary framing
# ---------------------------------------------------------------------------

def test_event_stream_round_trip_and_byte_by_byte_chunking():
    f1 = _event_frame("messageStart", {"role": "assistant"})
    f2 = _event_frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "hello"}})
    stream = f1 + f2

    # Feed 1 byte at a time to verify incremental buffering
    decoder = EventStreamDecoder()
    decoded = []
    for i in range(len(stream)):
        decoded.extend(decoder.feed(stream[i : i + 1]))
    decoder.finish()

    assert len(decoded) == 2
    assert decoded[0][0][":event-type"] == "messageStart"
    assert json.loads(decoded[0][1]) == {"role": "assistant"}
    assert decoded[1][0][":event-type"] == "contentBlockDelta"
    assert json.loads(decoded[1][1])["delta"]["text"] == "hello"


def test_event_stream_rejects_bad_crc_and_truncated_stream():
    frame = bytearray(_event_frame("messageStart", {"role": "assistant"}))
    # Corrupt prelude CRC
    bad_prelude = bytearray(frame)
    bad_prelude[10] ^= 0xFF
    with pytest.raises(BedrockError, match="prelude checksum"):
        EventStreamDecoder().feed(bytes(bad_prelude))

    # Corrupt message CRC
    bad_msg = bytearray(frame)
    bad_msg[-1] ^= 0xFF
    with pytest.raises(BedrockError, match="message checksum"):
        EventStreamDecoder().feed(bytes(bad_msg))

    # Truncated frame at EOF
    dec = EventStreamDecoder()
    assert dec.feed(bytes(frame[:-3])) == []
    with pytest.raises(BedrockError, match="Truncated"):
        dec.finish()


def test_event_stream_decodes_all_header_value_types():
    # Craft a valid frame containing bool/int/bytes/str/uuid headers
    headers_raw = bytearray()
    headers_raw += b"\x01a\x00"  # bool True
    headers_raw += b"\x01b\x01"  # bool False
    headers_raw += b"\x01c\x02" + struct.pack("!b", -5)
    headers_raw += b"\x01d\x03" + struct.pack("!h", 1234)
    headers_raw += b"\x01e\x04" + struct.pack("!i", 99999)
    headers_raw += b"\x01f\x05" + struct.pack("!q", 123456789)
    headers_raw += b"\x01g\x06" + struct.pack("!H", 2) + b"\xab\xcd"
    headers_raw += b"\x01h\x07" + struct.pack("!H", 2) + b"ok"
    headers_raw += b"\x01i\x08" + struct.pack("!q", 1700000000000)
    headers_raw += b"\x01j\x09" + b"\x11" * 16

    payload = b"{}"
    total = 12 + len(headers_raw) + len(payload) + 4
    prelude = struct.pack("!II", total, len(headers_raw))
    body = prelude + struct.pack("!I", zlib.crc32(prelude) & 0xFFFFFFFF) + bytes(headers_raw) + payload
    frame = body + struct.pack("!I", zlib.crc32(body) & 0xFFFFFFFF)

    dec = EventStreamDecoder()
    [(headers, got_payload)] = dec.feed(frame)
    assert headers["a"] is True and headers["b"] is False
    assert headers["c"] == -5 and headers["d"] == 1234 and headers["e"] == 99999
    assert headers["f"] == 123456789 and headers["g"] == b"\xab\xcd" and headers["h"] == "ok"
    assert headers["i"] == 1700000000000 and headers["j"] == b"\x11" * 16
    assert got_payload == b"{}"


# ---------------------------------------------------------------------------
# Message, tool & URL conversion
# ---------------------------------------------------------------------------

def test_to_bedrock_messages_merges_tool_results_and_user_turns():
    history = [
        {"role": "user", "content": "weather?"},
        {"role": "assistant", "content": "Checking...", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city":"NYC"}'}},
            {"id": "call_2", "type": "function", "function": {"name": "get_time", "arguments": "not json"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"temp": 20}'},
        {"role": "tool", "tool_call_id": "call_2", "content": ""},
        {"role": "user", "content": [{"type": "text", "text": "hurry"}]},
    ]
    out = to_bedrock_messages(history)
    assert out == [
        {"role": "user", "content": [{"text": "weather?"}]},
        {"role": "assistant", "content": [
            {"text": "Checking..."},
            {"toolUse": {"toolUseId": "call_1", "name": "get_weather", "input": {"city": "NYC"}}},
            {"toolUse": {"toolUseId": "call_2", "name": "get_time", "input": {}}},
        ]},
        {"role": "user", "content": [
            {"toolResult": {"toolUseId": "call_1", "content": [{"text": '{"temp": 20}'}]}},
            {"toolResult": {"toolUseId": "call_2", "content": [{"text": "(empty)"}]}},
            {"text": "hurry"},
        ]},
    ]


def test_to_bedrock_tool_config_and_urls_and_reasoning():
    cfg = to_bedrock_tool_config([
        {"type": "function", "function": {
            "name": "ping", "description": "Ping host",
            "parameters": {"type": "object", "properties": {"host": {"type": "string"}}},
        }},
        {"type": "function", "function": {"name": "noop", "description": "", "parameters": {}}},
    ])
    assert cfg == {
        "tools": [
            {"toolSpec": {
                "name": "ping", "description": "Ping host",
                "inputSchema": {"json": {"type": "object", "properties": {"host": {"type": "string"}}}},
            }},
            {"toolSpec": {
                "name": "noop", "description": "noop",
                "inputSchema": {"json": {"type": "object", "properties": {}}},
            }},
        ],
    }
    assert to_bedrock_tool_config([]) is None

    assert bedrock_runtime_url("us-east-1", "us.amazon.nova-pro-v1:0", "converse-stream") == (
        "https://bedrock-runtime.us-east-1.amazonaws.com/model/us.amazon.nova-pro-v1%3A0/converse-stream"
    )
    assert "%2F" in bedrock_runtime_url(
        "eu-west-1", "arn:aws:bedrock:eu-west-1:123:inference-profile/p", "converse",
    )

    assert _additional_model_request_fields("us.anthropic.claude-sonnet-5-5-v1:0", "high") == {
        "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"},
    }
    assert _additional_model_request_fields("us.anthropic.claude-sonnet-5-5-v1:0", "none") is None
    assert _additional_model_request_fields("us.amazon.nova-2-lite-v1:0", "medium") == {
        "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "medium"},
    }
    assert _additional_model_request_fields("us.amazon.nova-2-lite-v1:0", "none") == {
        "reasoningConfig": {"type": "disabled"},
    }
    assert _additional_model_request_fields("us.amazon.ergo-1.0", "low") == {
        "reasoning_config": "low",
    }
    assert _additional_model_request_fields("us.amazon.ergo-1.0", "xhigh") == {
        "reasoning_config": "xhigh",
    }
    assert _additional_model_request_fields("us.amazon.ergo-1.0", "none") is None
    assert _additional_model_request_fields("us.deepseek.r1-v1:0", "high") is None


# ---------------------------------------------------------------------------
# BedrockProvider streaming, usage, errors & health checks
# ---------------------------------------------------------------------------

@pytest.fixture
def bedrock_provider():
    wire_id = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    ip.upsert_instance(_bedrock("bedrock", region="us-west-2", models=[
        {"id": wire_id, "context_length": 200_000, "max_completion_tokens": 4096},
    ]))
    ip.write_inference_credentials("bedrock", {"api_key": "ABSK-test-key"})
    provider = BedrockProvider("bedrock")

    def install(*responses):
        recorder = _Recorder(responses)
        provider._http = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
        return recorder

    return provider, f"bedrock:{wire_id}", install


def test_bedrock_stream_text_tool_calls_and_usage(bedrock_provider):
    provider, model_id, install = bedrock_provider
    stream_body = b"".join([
        _event_frame("messageStart", {"role": "assistant"}),
        _event_frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Hi "}}),
        _event_frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "there"}}),
        _event_frame("contentBlockStart", {
            "contentBlockIndex": 1,
            "start": {"toolUse": {"toolUseId": "tu_1", "name": "get_weather"}},
        }),
        _event_frame("contentBlockDelta", {
            "contentBlockIndex": 1, "delta": {"toolUse": {"input": '{"city":'}},
        }),
        _event_frame("contentBlockDelta", {
            "contentBlockIndex": 1, "delta": {"toolUse": {"input": '"NYC"}'}},
        }),
        _event_frame("contentBlockStop", {"contentBlockIndex": 1}),
        _event_frame("messageStop", {"stopReason": "tool_use"}),
        _event_frame("metadata", {
            "usage": {
                "inputTokens": 100,
                "outputTokens": 40,
                "totalTokens": 140,
                "cacheReadInputTokens": 300,
                "cacheWriteInputTokens": 50,
            },
        }),
    ])
    recorder = install((200, stream_body))

    session = provider.create_session(
        model=model_id,
        system_prompt="You are helpful.",
        tools=[{"name": "get_weather", "description": "Weather", "parameters": {"type": "object", "properties": {}}}],
        thinking_effort="high",
    )

    async def collect():
        return [ev async for ev in provider.send_message_stream(session, "Weather in NYC?")]

    events = _run(collect())
    assert [(e.type, e.text, e.tool_name, e.tool_args, e.tool_id) for e in events] == [
        ("text", "Hi ", "", {}, ""),
        ("text", "there", "", {}, ""),
        ("tool_call", "", "get_weather", {"city": "NYC"}, "tu_1"),
    ]

    # Verify HTTP request URL, auth header, and payload
    req = recorder.requests[0]
    assert str(req.url) == (
        "https://bedrock-runtime.us-west-2.amazonaws.com/model/"
        "us.anthropic.claude-sonnet-4-5-20250929-v1%3A0/converse-stream"
    )
    assert req.headers["authorization"] == "Bearer ABSK-test-key"
    body = json.loads(req.content)
    assert body["system"] == [{"text": "You are helpful."}]
    assert body["inferenceConfig"] == {"maxTokens": 4096}
    assert body["additionalModelRequestFields"] == {
        "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"},
    }
    assert body["toolConfig"]["tools"][0]["toolSpec"]["name"] == "get_weather"

    # Usage folds cacheRead + cacheWrite into prompt_tokens (OpenAI/openrouter convention)
    usage = provider.get_usage(session)
    assert usage.input_tokens == 450  # 100 + 300 + 50
    assert usage.output_tokens == 40
    assert usage.cached_tokens == 300
    assert usage.raw_usage["prompt_tokens"] == 450
    assert usage.raw_usage["cached_prompt_tokens"] == 300
    assert usage.raw_usage["completion_tokens"] == 40
    assert usage.raw_usage["total_tokens"] == 490

    # History stored in OpenAI shape
    assert session.messages[-1]["role"] == "assistant"
    assert session.messages[-1]["content"] == "Hi there"
    assert session.messages[-1]["tool_calls"][0]["id"] == "tu_1"


def test_bedrock_stream_malformed_tool_args_and_in_stream_exception(bedrock_provider):
    provider, model_id, install = bedrock_provider
    bad_args_stream = b"".join([
        _event_frame("contentBlockStart", {
            "contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "", "name": "broken"}},
        }),
        _event_frame("contentBlockDelta", {
            "contentBlockIndex": 0, "delta": {"toolUse": {"input": "{bad json"}},
        }),
        _event_frame("messageStop", {"stopReason": "tool_use"}),
    ])
    install((200, bad_args_stream))
    session = provider.create_session(model=model_id, system_prompt="", tools=[])
    events = _run(_collect_stream(provider, session, "go"))
    assert len(events) == 1
    assert events[0].type == "tool_call"
    assert events[0].tool_id.startswith("call_")
    assert events[0].tool_args == {}
    assert "not valid JSON" in events[0].tool_args_error
    # Replayed history carries clean "{}"
    assert session.messages[-1]["tool_calls"][0]["function"]["arguments"] == "{}"

    # In-stream exception frame raises BedrockError
    exc_stream = _exception_frame("throttlingException", "Rate limit exceeded")
    install((200, exc_stream))
    with pytest.raises(BedrockError, match="throttlingException: Rate limit exceeded"):
        _run(_collect_stream(provider, session, "again"))


async def _collect_stream(provider, session, msg):
    return [ev async for ev in provider.send_message_stream(session, msg)]


def test_bedrock_http_error_and_check_model_access(bedrock_provider, monkeypatch):
    import chat.llm.config as llm_config
    from chat.llm.health import check_model

    provider, model_id, install = bedrock_provider
    monkeypatch.setattr(llm_config, "_provider_instances", {("openrouter", "bedrock"): provider})

    # Passing health check hits non-streaming /converse with maxTokens=16
    # (Bedrock reasoning models like Amazon Ergo 1.0 reject maxTokens < 16)
    recorder = install((200, json.dumps({"output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}}}).encode()))
    verdict = _run(check_model(model_id))
    assert verdict["ok"] is True and verdict["error"] is None
    assert str(recorder.requests[0].url).endswith("/converse")
    assert json.loads(recorder.requests[0].content)["inferenceConfig"] == {"maxTokens": 16}

    # Failing 403 surfaces AWS error type + message cleanly
    install((
        403,
        json.dumps({"message": "User is not authorized to perform bedrock:InvokeModel"}).encode(),
        {"x-amzn-errortype": "AccessDeniedException:http://internal.amazon.com/coral"},
    ))
    verdict = _run(check_model(model_id))
    assert verdict["ok"] is False
    assert "HTTP 403:" in verdict["error"]
    assert "AccessDeniedException" in verdict["error"]
    assert "bedrock:InvokeModel" in verdict["error"]


def test_bedrock_missing_key_raises_clear_error():
    ip.upsert_instance(_bedrock("bedrock", region="us-east-1"))
    provider = BedrockProvider("bedrock")
    with pytest.raises(ValueError, match="Amazon Bedrock API key not configured"):
        provider._bedrock_config()


# ---------------------------------------------------------------------------
# Catalog discovery, enrichment, per-region caching & suggestions
# ---------------------------------------------------------------------------

def test_bedrock_catalog_merges_profiles_and_foundation_models(monkeypatch):
    def handler(url, headers):
        assert headers["authorization"] == "Bearer ABSK-key"
        parsed = urllib.parse.urlparse(url)
        assert parsed.scheme == "https" and parsed.hostname == "bedrock.us-east-1.amazonaws.com"
        if parsed.path == "/foundation-models":
            return {"modelSummaries": [
                {
                    "modelId": "anthropic.claude-sonnet-5-5-20260928-v1:0",
                    "modelName": "Claude Sonnet 5.5",
                    "providerName": "Anthropic",
                    "inputModalities": ["TEXT", "IMAGE"],
                    "outputModalities": ["TEXT"],
                    "responseStreamingSupported": True,
                    "inferenceTypesSupported": ["INFERENCE_PROFILE"],  # not ON_DEMAND!
                    "modelLifecycle": {"status": "ACTIVE"},
                },
                {
                    "modelId": "amazon.nova-pro-v1:0",
                    "modelName": "Nova Pro",
                    "providerName": "Amazon",
                    "inputModalities": ["TEXT", "IMAGE"],
                    "outputModalities": ["TEXT"],
                    "responseStreamingSupported": True,
                    "inferenceTypesSupported": ["ON_DEMAND"],
                    "modelLifecycle": {"status": "ACTIVE"},
                },
                {
                    "modelId": "amazon.titan-embed-text-v2:0",
                    "modelName": "Titan Embed",
                    "providerName": "Amazon",
                    "inputModalities": ["TEXT"],
                    "outputModalities": ["EMBEDDING"],
                    "responseStreamingSupported": False,
                    "inferenceTypesSupported": ["ON_DEMAND"],
                    "modelLifecycle": {"status": "ACTIVE"},
                },
                {
                    "modelId": "anthropic.claude-v2",
                    "modelName": "Claude 2",
                    "providerName": "Anthropic",
                    "inputModalities": ["TEXT"],
                    "outputModalities": ["TEXT"],
                    "responseStreamingSupported": True,
                    "inferenceTypesSupported": ["ON_DEMAND"],
                    "modelLifecycle": {"status": "EOL"},
                },
            ]}
        if "/inference-profiles" in url:
            if "nextToken=p2" in url:
                return {"inferenceProfileSummaries": [
                    {
                        "inferenceProfileId": "us.amazon.nova-pro-v1:0",
                        "inferenceProfileName": "US Amazon Nova Pro",
                        "status": "ACTIVE",
                        "type": "SYSTEM_DEFINED",
                        "models": [{"modelArn": "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-pro-v1:0"}],
                    },
                    {
                        "inferenceProfileId": "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/app1",
                        "inferenceProfileName": "Team Custom Nova",
                        "status": "ACTIVE",
                        "type": "APPLICATION",
                        "models": [{"modelArn": "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-pro-v1:0"}],
                    },
                ]}
            return {
                "inferenceProfileSummaries": [
                    {
                        "inferenceProfileId": "us.anthropic.claude-sonnet-5-5-20260928-v1:0",
                        "inferenceProfileName": "US Anthropic Claude Sonnet 5.5",
                        "status": "ACTIVE",
                        "type": "SYSTEM_DEFINED",
                        "models": [
                            {"modelArn": "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5-20260928-v1:0"},
                        ],
                    },
                    {
                        "inferenceProfileId": "global.anthropic.claude-sonnet-5-5-20260928-v1:0",
                        "inferenceProfileName": "Global Anthropic Claude Sonnet 5.5",
                        "status": "ACTIVE",
                        "type": "SYSTEM_DEFINED",
                        "models": [
                            {"modelArn": "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5-20260928-v1:0"},
                        ],
                    },
                    {
                        "inferenceProfileId": "us.inactive.profile",
                        "inferenceProfileName": "Inactive",
                        "status": "INACTIVE",
                        "models": [],
                    },
                ],
                "nextToken": "p2",
            }
        raise AssertionError(f"Unexpected URL: {url}")

    _stub_urllib(monkeypatch, handler)
    models = bc.fetch_catalog("ABSK-key", region="us-east-1")
    ids = [m["id"] for m in models]

    # INFERENCE_PROFILE-only bare model, embedding, EOL, and INACTIVE are excluded
    assert "anthropic.claude-sonnet-5-5-20260928-v1:0" not in ids
    assert "amazon.titan-embed-text-v2:0" not in ids
    assert "anthropic.claude-v2" not in ids
    assert "us.inactive.profile" not in ids

    by_id = {m["id"]: m for m in models}
    # Registry-enriched Claude profile gets clean modelName, geo detail, 1M context, thinking levels, and pricing
    sonnet = by_id["us.anthropic.claude-sonnet-5-5-20260928-v1:0"]
    assert sonnet["name"] == "Claude Sonnet 5.5"
    assert "US inference profile" in sonnet["detail"] and "Anthropic" in sonnet["detail"]
    assert sonnet["registry_id"] == "claude-sonnet-5-5"
    assert sonnet["context_length"] == 1_000_000
    assert sonnet["pricing"]["prompt"] == 2.0
    assert sonnet["reasoning"]["default_effort"] == "high"
    assert "vision" in sonnet["capabilities"]

    global_sonnet = by_id["global.anthropic.claude-sonnet-5-5-20260928-v1:0"]
    assert global_sonnet["name"] == "Claude Sonnet 5.5"
    assert "Global inference profile" in global_sonnet["detail"]

    # KNOWN_MODELS-enriched Nova Pro (both profile and ON_DEMAND bare id use clean modelName)
    nova = by_id["us.amazon.nova-pro-v1:0"]
    assert nova["name"] == "Nova Pro"
    assert nova["context_length"] == 300_000 and nova["pricing"]["prompt"] == 0.80
    assert by_id["amazon.nova-pro-v1:0"]["name"] == "Nova Pro"

    # Custom APPLICATION inference profiles keep their user-chosen inferenceProfileName
    app_profile = by_id["arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/app1"]
    assert app_profile["name"] == "Team Custom Nova"

    # KNOWN_MODELS-enriched Amazon Ergo 1.0 (1M context, 128K output, mandatory reasoning)
    ergo = bc._enrich_metadata(
        "us.amazon.ergo-1.0",
        "US Amazon Ergo 1.0",
        input_modalities=["TEXT"],
        detail_bits=["inference profile", "Amazon"],
    )
    assert bc.family_of("us.amazon.ergo-1.0") == "amazon.ergo-1.0"
    assert ergo["context_length"] == 1_000_000
    assert ergo["max_completion_tokens"] == 131_072
    assert ergo["pricing"] == {"prompt": 1.00, "completion": 3.00, "cache_read": 0.03}
    assert ergo["reasoning"] == {
        "supported_efforts": ["low", "medium", "high", "xhigh", "max"],
        "mandatory": True,
        "default_effort": "medium",
        "default_enabled": True,
    }

    # Quick-setup suggestions deduplicate by underlying family (one Sonnet 5.5, one Nova Pro)
    suggested = bc.suggested_wire_ids(models)
    assert len(suggested) == 2
    assert any("claude-sonnet-5-5" in s for s in suggested)
    assert any("nova-pro" in s for s in suggested)


def test_bedrock_catalog_partial_iam_and_per_region_cache(monkeypatch):
    # Partial IAM: /inference-profiles returns 403, /foundation-models still populates catalog
    def handler(url, headers):
        parsed = urllib.parse.urlparse(url)
        if parsed.path == "/inference-profiles":
            raise _http_error(403, "AccessDeniedException")
        region = "eu-west-1" if parsed.hostname == "bedrock.eu-west-1.amazonaws.com" else "us-east-1"
        return {"modelSummaries": [{
            "modelId": f"amazon.nova-lite-v1:0",
            "modelName": f"Nova Lite ({region})",
            "providerName": "Amazon",
            "inputModalities": ["TEXT"],
            "outputModalities": ["TEXT"],
            "responseStreamingSupported": True,
            "inferenceTypesSupported": ["ON_DEMAND"],
            "modelLifecycle": {"status": "ACTIVE"},
        }]}

    calls = _stub_urllib(monkeypatch, handler)
    us = bc.get_catalog("ABSK-key", region="us-east-1")
    assert us["error"] is None and us["stale"] is False
    assert us["models"][0]["name"] == "Nova Lite (us-east-1)"

    # Second call in us-east-1 hits cache (no new HTTP requests)
    count_after_us = len(calls)
    us2 = bc.get_catalog("ABSK-key", region="us-east-1")
    assert len(calls) == count_after_us and us2["models"][0]["name"] == "Nova Lite (us-east-1)"

    # Separate region fetches and caches independently without clobbering us-east-1
    eu = bc.get_catalog("ABSK-key", region="eu-west-1")
    assert eu["error"] is None and eu["models"][0]["name"] == "Nova Lite (eu-west-1)"
    assert bc.get_catalog("ABSK-key", region="us-east-1")["models"][0]["name"] == "Nova Lite (us-east-1)"

    # Refresh failure degrades to stale cache for that region
    def fail_all(url, headers):
        raise _http_error(401, "Invalid API key")

    _stub_urllib(monkeypatch, fail_all)
    stale = bc.get_catalog("ABSK-bad", region="us-east-1", refresh=True)
    assert stale["stale"] is True and "HTTP 401" in stale["error"]
    assert len(stale["models"]) == 1

    # Uncached region with failure returns empty list + error
    empty = bc.get_catalog("ABSK-bad", region="ap-northeast-1")
    assert empty["stale"] is True and empty["models"] == [] and "HTTP 401" in empty["error"]

    # Reverse partial IAM: /foundation-models returns 403, /inference-profiles falls back to inferenceProfileName
    def profiles_only(url, headers):
        parsed = urllib.parse.urlparse(url)
        if parsed.path == "/foundation-models":
            raise _http_error(403, "AccessDeniedException")
        return {"inferenceProfileSummaries": [{
            "inferenceProfileId": "global.moonshotai.kimi-k3.1",
            "inferenceProfileName": "Global Moonshot AI Kimi K3.1",
            "status": "ACTIVE",
            "type": "SYSTEM_DEFINED",
            "models": [{"modelArn": "arn:aws:bedrock:us-east-1::foundation-model/moonshotai.kimi-k3.1"}],
        }]}

    _stub_urllib(monkeypatch, profiles_only)
    ip_only = bc.get_catalog("ABSK-key", region="ap-southeast-1")
    assert ip_only["error"] is None
    assert ip_only["models"][0]["name"] == "Global Moonshot AI Kimi K3.1"
    assert "Global inference profile" in ip_only["models"][0]["detail"]


def test_bedrock_catalog_re_enriches_cached_entries_and_app_profiles(monkeypatch):
    import time

    # 1. Pre-existing fresh cache row with pricing/limits/reasoning=None (e.g.
    #    cached before Amazon Ergo 1.0 was added to KNOWN_MODELS) gets enriched
    #    on read without making any network call.
    bc.BEDROCK_CATALOG_FILE.write_text(json.dumps({
        "regions": {
            "us-east-2": {
                "fetched_at": time.time(),
                "models": [{
                    "id": "us.amazon.ergo-1.0",
                    "name": "US Amazon Ergo 1.0",
                    "context_length": None,
                    "max_completion_tokens": None,
                    "pricing": None,
                    "reasoning": None,
                    "detail": "inference profile · Amazon",
                    "capabilities": ["tools"],
                }],
            },
        },
    }))
    calls = _stub_urllib(monkeypatch, lambda url, headers: (_ for _ in ()).throw(AssertionError("unexpected fetch")))
    cached = bc.get_catalog("ABSK-key", region="us-east-2", refresh=False)
    assert calls == []
    assert cached["stale"] is False and cached["error"] is None
    ergo = cached["models"][0]
    assert ergo["context_length"] == 1_000_000
    assert ergo["max_completion_tokens"] == 131_072
    assert ergo["pricing"] == {"prompt": 1.00, "completion": 3.00, "cache_read": 0.03}
    assert ergo["reasoning"]["mandatory"] is True
    assert ergo["detail"] == "inference profile · Amazon · reasoning"

    # 2. Custom application inference profile whose profile id is opaque still
    #    inherits metadata from its underlying foundation model ARN.
    app_arn = "arn:aws:bedrock:us-east-2:123456789012:application-inference-profile/ergo-team"

    def handler(url, headers):
        parsed = urllib.parse.urlparse(url)
        if parsed.path == "/foundation-models":
            return {"modelSummaries": []}
        return {"inferenceProfileSummaries": [{
            "inferenceProfileId": app_arn,
            "inferenceProfileName": "Team Ergo",
            "status": "ACTIVE",
            "type": "APPLICATION",
            "models": [{"modelArn": "arn:aws:bedrock:us-east-2::foundation-model/amazon.ergo-1.0"}],
        }]}

    _stub_urllib(monkeypatch, handler)
    models = bc.fetch_catalog("ABSK-key", region="us-east-2")
    assert len(models) == 1
    app_ergo = models[0]
    assert app_ergo["id"] == app_arn
    assert app_ergo["pricing"] == {"prompt": 1.00, "completion": 3.00, "cache_read": 0.03}
    assert app_ergo["context_length"] == 1_000_000
    assert app_ergo["reasoning"]["default_effort"] == "medium"


# ---------------------------------------------------------------------------
# Admin API & first-run setup routes
# ---------------------------------------------------------------------------

@pytest.fixture
def admin(monkeypatch):
    import chat.llm.config as llm_config
    import chat.llm.health as health
    import chat.routes.admin as admin_mod

    monkeypatch.setattr(llm_config, "_provider_instances", {})
    monkeypatch.setattr(health, "_store", health.ModelHealthStore(ip.INFERENCE_PROVIDERS_FILE.parent / "h.json"))
    monkeypatch.setattr(health, "schedule_model_rechecks", lambda ids: None)
    return admin_mod


def test_admin_create_update_catalog_and_delete_bedrock(admin, monkeypatch):
    created = _run(admin.admin_create_inference_instance(
        admin.InstanceCreate(kind="bedrock", label="AWS Prod"), user=ADMIN_USER,
    ))
    assert created["id"] == "bedrock" and created["kind"] == "bedrock"
    assert created["region"] == "us-east-1" and created["configured"] is False
    assert created["base_url"] is None and created["api_type"] is None

    # Non-bedrock kinds reject region updates
    ip.upsert_instance({"id": "openrouter", "kind": "openrouter", "models": []})
    with pytest.raises(HTTPException) as exc_info:
        _run(admin.admin_update_inference_instance(
            "openrouter", admin.InstanceUpdate(region="us-east-1"), user=ADMIN_USER,
        ))
    assert exc_info.value.status_code == 400

    # Invalid region rejected on bedrock
    with pytest.raises(HTTPException) as exc_info:
        _run(admin.admin_update_inference_instance(
            "bedrock", admin.InstanceUpdate(region="not-a-region!"), user=ADMIN_USER,
        ))
    assert exc_info.value.status_code == 400

    # Can save region before key, then save key
    updated = _run(admin.admin_update_inference_instance(
        "bedrock", admin.InstanceUpdate(region="eu-west-1", api_key=""), user=ADMIN_USER,
    ))
    assert updated["region"] == "eu-west-1" and updated["configured"] is False

    # Catalog before key saved reports "No API key saved yet."
    no_key_cat = _run(admin.admin_instance_catalog("bedrock", user=ADMIN_USER))
    assert no_key_cat == {"models": [], "error": "No API key saved yet."}

    updated = _run(admin.admin_update_inference_instance(
        "bedrock", admin.InstanceUpdate(api_key="ABSK-prod"), user=ADMIN_USER,
    ))
    assert updated["configured"] is True and updated["credentials"]["api_key_set"] is True

    # Catalog route uses the instance's stored key + region + project_id
    seen_regions: list[tuple[str, str, bool, str | None]] = []
    monkeypatch.setattr(
        bc, "get_catalog",
        lambda key, region="us-east-1", refresh=False, project_id=None: (
            seen_regions.append((key, region, refresh, project_id))
            or {
                "fetched_at": time.time(),
                "stale": False,
                "error": None,
                "models": [{
                    "id": "eu.amazon.nova-pro-v1:0",
                    "name": "EU Amazon Nova Pro",
                    "context_length": 300_000,
                    "max_completion_tokens": 10_000,
                    "pricing": {"prompt": 0.80, "completion": 3.20},
                    "reasoning": None,
                    "detail": "inference profile",
                    "capabilities": ["tools", "vision"],
                }],
            }
        ),
    )
    monkeypatch.setattr(
        bp, "get_region_pricing",
        lambda region="us-east-1", refresh=False: {"by_wire": {}, "by_name": {}},
    )
    cat = _run(admin.admin_instance_catalog("bedrock", q="nova", refresh=True, user=ADMIN_USER))
    assert seen_regions == [("ABSK-prod", "eu-west-1", True, None)]
    assert [m["id"] for m in cat["models"]] == ["eu.amazon.nova-pro-v1:0"]

    # Adding model snapshots metadata and restricts private use
    with_model = _run(admin.admin_update_inference_instance(
        "bedrock",
        admin.InstanceUpdate(models=[admin.InstanceModelUpdate(id="eu.amazon.nova-pro-v1:0")]),
        user=ADMIN_USER,
    ))
    assert with_model["models"][0]["id"] == "bedrock:eu.amazon.nova-pro-v1:0"
    assert with_model["models"][0]["max_input_tokens"] == 300_000

    # Delete cleans up instance + credential file
    assert _run(admin.admin_delete_inference_instance("bedrock", user=ADMIN_USER)) == {"success": True}
    assert ip.get_instance("bedrock") is None
    assert ip.read_inference_credentials("bedrock") is None


def test_admin_quick_setup_bedrock_with_region(admin, monkeypatch):
    import chat.llm.health as health

    monkeypatch.setattr(
        bc, "get_catalog",
        lambda key, region="us-east-1", refresh=False, project_id=None: {
            "fetched_at": time.time(),
            "stale": False,
            "error": None,
            "models": [{
                "id": "us.amazon.nova-pro-v1:0",
                "name": "US Amazon Nova Pro",
                "context_length": 300_000,
                "max_completion_tokens": 10_000,
                "pricing": {"prompt": 0.80, "completion": 3.20},
                "reasoning": None,
                "detail": "inference profile",
                "capabilities": ["tools", "vision"],
            }],
        },
    )

    async def fake_check(model_id):
        return {"model": model_id, "ok": True, "error": None, "checked_at": "now"}

    monkeypatch.setattr(health.get_model_health_store(), "run_check", fake_check)

    # Invalid region rejected
    with pytest.raises(HTTPException) as exc_info:
        _run(admin.admin_quick_setup_inference(
            admin.QuickSetupRequest(kind="bedrock", api_key="ABSK-k", region="bad region"),
            user=ADMIN_USER,
        ))
    assert exc_info.value.status_code == 400

    # Invalid project_id rejected
    with pytest.raises(HTTPException) as exc_info:
        _run(admin.admin_quick_setup_inference(
            admin.QuickSetupRequest(kind="bedrock", api_key="ABSK-k", project_id="bad project id"),
            user=ADMIN_USER,
        ))
    assert exc_info.value.status_code == 400

    res = _run(admin.admin_quick_setup_inference(
        admin.QuickSetupRequest(
            kind="bedrock", api_key="ABSK-k", region="us-west-2", project_id="proj_zdr001",
        ),
        user=ADMIN_USER,
    ))
    assert res["instance"]["kind"] == "bedrock"
    assert res["instance"]["region"] == "us-west-2"
    assert res["instance"]["project_id"] == "proj_zdr001"
    assert res["added"] == ["bedrock:us.amazon.nova-pro-v1:0"]
    assert res["check"]["ok"] is True


def test_bedrock_project_identifier_normalization_bootstrap_and_wire_calls(admin, monkeypatch):
    # Validation: accepts default, project IDs, and ARNs; rejects whitespace/garbage
    assert ip.normalize_bedrock_project_id("default") == "default"
    assert ip.normalize_bedrock_project_id("  proj_abc-123 ") == "proj_abc-123"
    arn = "arn:aws:bedrock:us-east-1:123456789012:project/proj_abc123"
    assert ip.normalize_bedrock_project_id(arn) == arn
    for bad in ("", "   ", "has space", "bad\nline", "bad?query", None, 7):
        assert ip.normalize_bedrock_project_id(bad) is None

    # Pre-baked credential file seeds project_id onto synthesized instance
    ip.write_inference_credentials("bedrock", {
        "api_key": "ABSK-secret",
        "region": "us-east-1",
        "project_id": "proj_prebaked",
        "models": ["us.amazon.nova-pro-v1:0"],
    })
    inst = ip.get_instance("bedrock")
    assert inst["project_id"] == "proj_prebaked"

    # Non-bedrock kinds reject project_id updates
    ip.upsert_instance({"id": "openrouter", "kind": "openrouter", "models": []})
    with pytest.raises(HTTPException) as exc_info:
        _run(admin.admin_update_inference_instance(
            "openrouter", admin.InstanceUpdate(project_id="proj_x"), user=ADMIN_USER,
        ))
    assert exc_info.value.status_code == 400

    # Admin PUT updates and clears project_id
    updated = _run(admin.admin_update_inference_instance(
        "bedrock", admin.InstanceUpdate(project_id=arn), user=ADMIN_USER,
    ))
    assert updated["project_id"] == arn

    # ConverseStream & Converse health check include projectIdentifier in JSON body
    provider = BedrockProvider("bedrock")
    recorder = _Recorder([
        (200, b"".join([
            _event_frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "ok"}}),
            _event_frame("messageStop", {"stopReason": "end_turn"}),
        ])),
        (200, json.dumps({"output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}}}).encode()),
    ])
    provider._http = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    session = provider.create_session(model="bedrock:us.amazon.nova-pro-v1:0", system_prompt="", tools=[])
    _run(_collect_stream(provider, session, "hi"))
    _run(provider.check_model_access("bedrock:us.amazon.nova-pro-v1:0"))
    assert json.loads(recorder.requests[0].content)["projectIdentifier"] == arn
    assert json.loads(recorder.requests[1].content)["projectIdentifier"] == arn

    # Catalog passes projectIdentifier query parameter and caches separately per project
    calls = _stub_urllib(monkeypatch, lambda url, headers: (
        {"modelSummaries": [{
            "modelId": "amazon.nova-pro-v1:0", "modelName": "Nova Pro", "providerName": "Amazon",
            "inputModalities": ["TEXT"], "outputModalities": ["TEXT"],
            "responseStreamingSupported": True, "inferenceTypesSupported": ["ON_DEMAND"],
            "modelLifecycle": {"status": "ACTIVE"},
        }]}
        if urllib.parse.urlparse(url).path == "/foundation-models"
        else {"inferenceProfileSummaries": []}
    ))
    res_proj = bc.get_catalog("ABSK-secret", region="us-east-1", project_id="proj_one")
    assert res_proj["error"] is None
    control_calls = [
        (u, h) for u, h in calls
        if urllib.parse.urlparse(u).hostname == "bedrock.us-east-1.amazonaws.com"
    ]
    assert control_calls
    assert all(
        urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get("projectIdentifier") == ["proj_one"]
        for u, _ in control_calls
    )
    count_one = len(control_calls)
    # Different project fetches independently (does not reuse proj_one cache)
    bc.get_catalog("ABSK-secret", region="us-east-1", project_id="proj_two")
    control_calls_two = [
        (u, h) for u, h in calls
        if urllib.parse.urlparse(u).hostname == "bedrock.us-east-1.amazonaws.com"
    ]
    assert len(control_calls_two) > count_one

    # Empty string clears stored project_id and omits projectIdentifier from requests
    cleared = _run(admin.admin_update_inference_instance(
        "bedrock", admin.InstanceUpdate(project_id=""), user=ADMIN_USER,
    ))
    assert cleared["project_id"] is None
    recorder2 = _Recorder([
        (200, json.dumps({"output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}}}).encode()),
    ])
    provider._http = httpx.AsyncClient(transport=httpx.MockTransport(recorder2))
    _run(provider.check_model_access("bedrock:us.amazon.nova-pro-v1:0"))
    assert "projectIdentifier" not in json.loads(recorder2.requests[0].content)


# ---------------------------------------------------------------------------
# Dynamic AWS Price List fetch, cache, enrichment, and Kimi K3.1 metadata
# ---------------------------------------------------------------------------

def _aws_offer(entries: list[tuple[str, dict, str, str, str]]) -> dict:
    """Build a minimal AWS Price List Bulk JSON payload from
    ``(sku, attributes, unit, usd_str, description)`` tuples."""
    products: dict[str, dict] = {}
    terms: dict[str, dict] = {}
    for sku, attrs, unit, usd_str, desc in entries:
        products[sku] = {"sku": sku, "attributes": attrs}
        terms[sku] = {
            f"{sku}.JRTCKXETXF": {
                "priceDimensions": {
                    f"{sku}.JRTCKXETXF.6YS6EN2CT7": {
                        "unit": unit,
                        "pricePerUnit": {"USD": usd_str},
                        "description": desc,
                    },
                },
            },
        }
    return {"products": products, "terms": {"OnDemand": terms}}


def _sample_aws_offers() -> dict[str, dict]:
    """Realistic subset of AWS's three Bedrock price list service offers."""
    amazon_bedrock = _aws_offer([
        # Amazon Ergo 1.0 (1K tokens, global vs regional standard + batch/flex/priority noise)
        ("ERG1", {"provider": "Amazon", "model": "Amazon Ergo 1.0", "service_tier": "global-standard",
                  "inferenceType": "Input tokens global",
                  "usagetype": "USE1-amazon.ergo-1.0-mantle-input-tokens-global-standard"},
         "1K tokens", "0.0010000000", "$0.001 per 1K token"),
        ("ERG2", {"provider": "Amazon", "model": "Amazon Ergo 1.0", "service_tier": "global-standard",
                  "inferenceType": "Output tokens global",
                  "usagetype": "USE1-amazon.ergo-1.0-mantle-output-tokens-global-standard"},
         "1K tokens", "0.0030000000", "$0.003 per 1K token"),
        ("ERG3", {"provider": "Amazon", "model": "Amazon Ergo 1.0", "service_tier": "global-standard",
                  "inferenceType": "Cache read tokens global",
                  "usagetype": "USE1-amazon.ergo-1.0-mantle-cache-read-tokens-global-standard"},
         "1K tokens", "0.0000300000", "$0.00003 per 1K token"),
        ("ERG4", {"provider": "Amazon", "model": "Amazon Ergo 1.0", "service_tier": "standard",
                  "inferenceType": "Input tokens",
                  "usagetype": "USE1-amazon.ergo-1.0-mantle-input-tokens-standard"},
         "1K tokens", "0.0011000000", "$0.0011 per 1K token"),
        ("ERG5", {"provider": "Amazon", "model": "Amazon Ergo 1.0", "service_tier": "standard",
                  "inferenceType": "Output tokens",
                  "usagetype": "USE1-amazon.ergo-1.0-mantle-output-tokens-standard"},
         "1K tokens", "0.0033000000", "$0.0033 per 1K token"),
        ("ERG6", {"provider": "Amazon", "model": "Amazon Ergo 1.0", "service_tier": "standard",
                  "inferenceType": "Cache read tokens",
                  "usagetype": "USE1-amazon.ergo-1.0-mantle-cache-read-tokens-standard"},
         "1K tokens", "0.0000330000", "$0.000033 per 1K token"),
        # Noise tiers that MUST be ignored (batch, flex, priority, cache-write)
        ("ERG_FLEX", {"provider": "Amazon", "model": "Amazon Ergo 1.0", "service_tier": "flex",
                      "inferenceType": "Input tokens flex",
                      "usagetype": "USE1-amazon.ergo-1.0-mantle-input-tokens-flex"},
         "1K tokens", "0.0005500000", "$0.00055 per 1K token"),
        ("ERG_CW", {"provider": "Amazon", "model": "Amazon Ergo 1.0", "service_tier": "global-standard",
                    "inferenceType": "Cache write tokens 30m global",
                    "usagetype": "USE1-amazon.ergo-1.0-mantle-cache-write-tokens-30m-global-standard"},
         "1K tokens", "0.0012500000", "$0.00125 per 1K token"),
        # Unlisted model (not in KNOWN_MODELS): xAI Grok 4.7
        ("GRK1", {"provider": "xAI", "model": "Grok 4.7", "service_tier": "global-standard",
                  "inferenceType": "Input tokens global",
                  "usagetype": "USE1-xai.grok-4.7-mantle-input-tokens-global-standard"},
         "1K tokens", "0.0020000000", "$0.002 per 1K token"),
        ("GRK2", {"provider": "xAI", "model": "Grok 4.7", "service_tier": "global-standard",
                  "inferenceType": "Output tokens global",
                  "usagetype": "USE1-xai.grok-4.7-mantle-output-tokens-global-standard"},
         "1K tokens", "0.0060000000", "$0.006 per 1K token"),
        ("GRK3", {"provider": "xAI", "model": "Grok 4.7", "service_tier": "global-standard",
                  "inferenceType": "Cache read tokens global",
                  "usagetype": "USE1-xai.grok-4.7-mantle-cache-read-tokens-global-standard"},
         "1K tokens", "0.0005000000", "$0.0005 per 1K token"),
        ("GRK4", {"provider": "xAI", "model": "Grok 4.7", "service_tier": "standard",
                  "inferenceType": "Input tokens",
                  "usagetype": "USE1-xai.grok-4.7-mantle-input-tokens-standard"},
         "1K tokens", "0.0022000000", "$0.0022 per 1K token"),
        ("GRK5", {"provider": "xAI", "model": "Grok 4.7", "service_tier": "standard",
                  "inferenceType": "Output tokens",
                  "usagetype": "USE1-xai.grok-4.7-mantle-output-tokens-standard"},
         "1K tokens", "0.0066000000", "$0.0066 per 1K token"),
        ("GRK6", {"provider": "xAI", "model": "Grok 4.7", "service_tier": "standard",
                  "inferenceType": "Cache read tokens",
                  "usagetype": "USE1-xai.grok-4.7-mantle-cache-read-tokens-standard"},
         "1K tokens", "0.0005500000", "$0.00055 per 1K token"),
        # DeepSeek V3.2 (regional only, no service_tier, On-demand Inference feature)
        ("DS1", {"provider": "DeepSeek", "model": "DeepSeek v3.2", "feature": "On-demand Inference",
                 "inferenceType": "Input tokens", "usagetype": "USE1-deepseek.v3.2-input-tokens"},
         "1K tokens", "0.0006200000", "$0.00062 per 1K input tokens"),
        ("DS2", {"provider": "DeepSeek", "model": "DeepSeek v3.2", "feature": "On-demand Inference",
                 "inferenceType": "Output tokens", "usagetype": "USE1-deepseek.v3.2-output-tokens"},
         "1K tokens", "0.0018500000", "$0.00185 per 1K output tokens"),
        # Nova 2.0 Lite (.0 normalization + dot inside model display name must NOT pollute by_wire)
        ("N2L1", {"model": "Nova 2.0 Lite", "inferenceType": "Input tokens",
                  "usagetype": "USE1-Nova2.0Lite-input-tokens-cross-region-global"},
         "1K tokens", "0.0003000000", "$0.0003 per 1K token"),
        ("N2L2", {"model": "Nova 2.0 Lite", "inferenceType": "Output tokens",
                  "usagetype": "USE1-Nova2.0Lite-output-tokens-cross-region-global"},
         "1K tokens", "0.0025000000", "$0.0025 per 1K token"),
        ("N2L3", {"model": "Nova 2.0 Lite", "inferenceType": "",
                  "usagetype": "USE1-Nova2.0Lite-cache-read-input-token-count-cross-region-global"},
         "1K tokens", "0.0000750000", "$0.000075 per 1K token"),
        # Non-token SKU (hour) must be skipped
        ("PROV", {"provider": "Amazon", "model": "Nova Pro", "feature": "Provisioned Throughput Inference",
                  "usagetype": "USE1-NovaPro-ModelUnits"},
         "hour", "40.0000000000", "$40 per hour"),
    ])

    foundation_models = _aws_offer([
        # Marketplace Claude Haiku 4.5 (1M tokens, Global vs Regional + long-context/ultrafast noise)
        ("CH1", {"provider": "Anthropic", "model": "Claude Haiku 4.5", "feature": "On-demand Inference",
                 "inferenceType": "Input tokens", "usagetype": "USE1-MP:USE1_InputTokenCount_Global-Units",
                 "servicename": "Claude Haiku 4.5 (Amazon Bedrock Edition)"},
         "1M tokens", "1.0000000000", "AWS Marketplace|us-east-1|Million Input Tokens Global"),
        ("CH2", {"provider": "Anthropic", "model": "Claude Haiku 4.5", "feature": "On-demand Inference",
                 "inferenceType": "Output tokens", "usagetype": "USE1-MP:USE1_OutputTokenCount_Global-Units",
                 "servicename": "Claude Haiku 4.5 (Amazon Bedrock Edition)"},
         "1M tokens", "5.0000000000", "AWS Marketplace|us-east-1|Million Response Tokens Global"),
        ("CH3", {"provider": "Anthropic", "model": "Claude Haiku 4.5", "feature": "On-demand Inference",
                 "inferenceType": "Prompt cache read input tokens",
                 "usagetype": "USE1-MP:USE1_CacheReadInputTokenCount_Global-Units",
                 "servicename": "Claude Haiku 4.5 (Amazon Bedrock Edition)"},
         "1M tokens", "0.1000000000", "AWS Marketplace|us-east-1|Million Cache Read Global"),
        ("CH_LC", {"provider": "Anthropic", "model": "Claude Haiku 4.5", "feature": "On-demand Inference",
                   "inferenceType": "Input tokens",
                   "usagetype": "USE1-MP:USE1_input_tokens_long_ctx_global_standard-Units",
                   "servicename": "Claude Haiku 4.5 (Amazon Bedrock Edition)"},
         "1M tokens", "2.0000000000", "AWS Marketplace|us-east-1|Input Tokens Long Context Global"),
        # Cohere Command R vs Command R+ must NOT collide
        ("CR1", {"provider": "Cohere", "model": "Command R", "feature": "On-demand Inference",
                 "inferenceType": "Input tokens", "usagetype": "USE1-MP:USE1_InputTokenCount-Units"},
         "1M tokens", "0.5000000000", "AWS Marketplace|us-east-1|Input Tokens"),
        ("CR2", {"provider": "Cohere", "model": "Command R", "feature": "On-demand Inference",
                 "inferenceType": "Output tokens", "usagetype": "USE1-MP:USE1_OutputTokenCount-Units"},
         "1M tokens", "1.5000000000", "AWS Marketplace|us-east-1|Output Tokens"),
        ("CRP1", {"provider": "Cohere", "model": "Command R+", "feature": "On-demand Inference",
                  "inferenceType": "Input tokens", "usagetype": "USE1-MP:USE1_InputTokenCount-Units"},
         "1M tokens", "3.0000000000", "AWS Marketplace|us-east-1|Input Tokens"),
        ("CRP2", {"provider": "Cohere", "model": "Command R+", "feature": "On-demand Inference",
                  "inferenceType": "Output tokens", "usagetype": "USE1-MP:USE1_OutputTokenCount-Units"},
         "1M tokens", "15.0000000000", "AWS Marketplace|us-east-1|Output Tokens"),
    ])

    bedrock_service = _aws_offer([
        # Regional-only Mantle SKU for Claude Haiku 4.5 in by_wire: verifies Global
        # lookup still prefers the Global Marketplace rate in by_name over Regional by_wire.
        ("CHS1", {"provider": "Anthropic", "model": "Claude Haiku 4.5", "service_tier": "standard",
                  "inferenceType": "Input tokens",
                  "usagetype": "USE1-anthropic.claude-haiku-4-5-mantle-input-tokens-standard"},
         "1K tokens", "0.0011000000", "$0.0011 per 1K token"),
        ("CHS2", {"provider": "Anthropic", "model": "Claude Haiku 4.5", "service_tier": "standard",
                  "inferenceType": "Output tokens",
                  "usagetype": "USE1-anthropic.claude-haiku-4-5-mantle-output-tokens-standard"},
         "1K tokens", "0.0055000000", "$0.0055 per 1K token"),
        ("CHS3", {"provider": "Anthropic", "model": "Claude Haiku 4.5", "service_tier": "standard",
                  "inferenceType": "Cache read tokens",
                  "usagetype": "USE1-anthropic.claude-haiku-4-5-mantle-cache-read-tokens-standard"},
         "1K tokens", "0.0001100000", "$0.00011 per 1K token"),
    ])

    return {
        "AmazonBedrock": amazon_bedrock,
        "AmazonBedrockFoundationModels": foundation_models,
        "AmazonBedrockService": bedrock_service,
    }


def test_bedrock_pricing_parse_lookup_scope_and_wire_id_guard():
    offers = _sample_aws_offers()
    index = bp.parse_price_list_payloads(list(offers.values()))

    # Nova2.0Lite must not be mistaken for a vendor.model wire id
    assert "nova2.0lite" not in index["by_wire"]

    # Global vs Regional CRIS rates resolved cleanly
    assert bp.lookup_pricing(index, "global.amazon.ergo-1.0") == {
        "prompt": 1.0, "completion": 3.0, "cache_read": 0.03,
    }
    assert bp.lookup_pricing(index, "us.amazon.ergo-1.0") == {
        "prompt": 1.1, "completion": 3.3, "cache_read": 0.033,
    }
    # Unlisted model in AWS Price List (not in KNOWN_MODELS)
    assert bp.lookup_pricing(index, "global.xai.grok-4.7") == {
        "prompt": 2.0, "completion": 6.0, "cache_read": 0.5,
    }
    assert bp.lookup_pricing(index, "us.xai.grok-4.7") == {
        "prompt": 2.2, "completion": 6.6, "cache_read": 0.55,
    }
    assert bp.lookup_pricing(index, "deepseek.v3.2") == {
        "prompt": 0.62, "completion": 1.85,
    }
    # .0 normalization matches amazon.nova-2-lite against "Nova 2.0 Lite"
    assert bp.lookup_pricing(index, "global.amazon.nova-2-lite-v1:0") == {
        "prompt": 0.3, "completion": 2.5, "cache_read": 0.075,
    }
    # Scope precedence: Global Haiku 4.5 matches Global in by_name ($1/$5/$0.10),
    # while Regional Haiku 4.5 matches Regional in by_wire ($1.10/$5.50/$0.11).
    assert bp.lookup_pricing(index, "global.anthropic.claude-haiku-4-5-20251001-v1:0") == {
        "prompt": 1.0, "completion": 5.0, "cache_read": 0.1,
    }
    assert bp.lookup_pricing(index, "us.anthropic.claude-haiku-4-5-20251001-v1:0") == {
        "prompt": 1.1, "completion": 5.5, "cache_read": 0.11,
    }
    # Command R vs Command R+ do not collide
    assert bp.lookup_pricing(index, "cohere.command-r-v1:0") == {"prompt": 0.5, "completion": 1.5}
    assert bp.lookup_pricing(index, "cohere.command-r-plus-v1:0") == {"prompt": 3.0, "completion": 15.0}

    # Application inference profile falls back to underlying foundation model ARN
    app_arn = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/team-grok"
    assert bp.lookup_pricing(
        index, app_arn, model_name="Team Grok", metadata_id="xai.grok-4.7",
    ) == {"prompt": 2.2, "completion": 6.6, "cache_read": 0.55}

    # Wire-id guard accepts Bedrock ids/ARNs and rejects OpenRouter/Fireworks/OpenAI/local ids
    for valid in (
        "global.moonshotai.kimi-k3.1",
        "in.moonshotai.kimi-k3.1",
        "us.amazon.ergo-1.0",
        "amazon.nova-pro-v1:0",
        "openai.gpt-oss-120b-1:0",
        "arn:aws:bedrock:us-east-1::foundation-model/amazon.ergo-1.0",
    ):
        assert bp.is_bedrock_wire_id(valid) is True, valid
    for invalid in (
        "anthropic/claude-opus-5.5",
        "accounts/fireworks/models/kimi-k3",
        "gpt-4.1",
        "qwen2.5:0.5b",
        "",
    ):
        assert bp.is_bedrock_wire_id(invalid) is False, invalid


def test_bedrock_pricing_cache_gzip_partial_service_and_stale_fallback(monkeypatch):
    import gzip

    offers = _sample_aws_offers()
    calls: list[str] = []

    class _GzipResponse(io.BytesIO):
        def __init__(self, payload_bytes: bytes, *, compressed: bool = False):
            super().__init__(gzip.compress(payload_bytes) if compressed else payload_bytes)
            self.headers = {"Content-Encoding": "gzip"} if compressed else {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        # Simulate AmazonBedrockService returning 404 in a smaller region while
        # AmazonBedrock (gzipped) and AmazonBedrockFoundationModels succeed.
        if "/AmazonBedrockService/" in request.full_url:
            raise _http_error(404, "Not Found")
        for svc in ("AmazonBedrock", "AmazonBedrockFoundationModels"):
            if f"/{svc}/" in request.full_url:
                raw = json.dumps(offers[svc]).encode("utf-8")
                return _GzipResponse(raw, compressed=(svc == "AmazonBedrock"))
        raise AssertionError(f"Unexpected URL: {request.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    first = bp.get_region_pricing("us-east-1")
    assert len(calls) == 3
    assert bp.lookup_pricing(first, "global.xai.grok-4.7") == {
        "prompt": 2.0, "completion": 6.0, "cache_read": 0.5,
    }
    assert bp.BEDROCK_PRICING_FILE.exists()

    # Second call within 24h TTL hits disk cache with zero network
    second = bp.get_region_pricing("us-east-1")
    assert len(calls) == 3
    assert bp.lookup_pricing(second, "deepseek.v3.2") == {"prompt": 0.62, "completion": 1.85}

    # Read-only lookup_cached_pricing uses the cached file without network
    assert bp.lookup_cached_pricing("global.xai.grok-4.7", region="us-east-1") == {
        "prompt": 2.0, "completion": 6.0, "cache_read": 0.5,
    }

    # Refresh failure degrades to stale cache rather than raising or wiping prices
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.URLError("offline")),
    )
    stale = bp.get_region_pricing("us-east-1", refresh=True)
    assert bp.lookup_pricing(stale, "global.xai.grok-4.7") == {
        "prompt": 2.0, "completion": 6.0, "cache_read": 0.5,
    }


def test_bedrock_kimi_k3_1_metadata_and_dynamic_pricing_on_enable(admin, monkeypatch):
    # 1. Kimi K3.1 static KNOWN_MODELS fallback (1M context, vision, Global vs Regional CRIS)
    global_kimi = bc._enrich_metadata(
        "global.moonshotai.kimi-k3.1", "Kimi K3.1",
        input_modalities=["TEXT"], detail_bits=["Global inference profile", "Moonshot AI"],
    )
    assert global_kimi["context_length"] == 1_048_576
    assert global_kimi["max_completion_tokens"] == 131_072
    assert global_kimi["pricing"] == {"prompt": 4.00, "completion": 20.00, "cache_read": 0.20}
    assert "vision" in global_kimi["capabilities"]

    us_kimi = bc._enrich_metadata(
        "us.moonshotai.kimi-k3.1", "Kimi K3.1",
        input_modalities=["TEXT"], detail_bits=["US inference profile", "Moonshot AI"],
    )
    assert us_kimi["pricing"] == {"prompt": 4.40, "completion": 22.00, "cache_read": 0.22}

    in_kimi = bc._enrich_metadata(
        "in.moonshotai.kimi-k3.1", "Kimi K3.1",
        input_modalities=["TEXT"], detail_bits=["IN inference profile", "Moonshot AI"],
    )
    assert in_kimi["pricing"] == {"prompt": 4.40, "completion": 22.00, "cache_read": 0.22}
    assert bc._geo_label("in.moonshotai.kimi-k3.1") == "IN"

    # 2. End-to-end admin enable: pre-cached Bedrock catalog lacks pricing for Grok 4.7
    #    and doesn't list custom id Kimi K3.1; enabling both dynamically fetches AWS
    #    Price List (for Grok 4.7) and falls back to KNOWN_MODELS (for Kimi K3.1).
    offers = _sample_aws_offers()
    pricing_fetches: list[str] = []

    def handler(url, headers):
        for svc, payload in offers.items():
            if f"/{svc}/" in url:
                pricing_fetches.append(svc)
                return payload
        raise AssertionError(f"Unexpected URL: {url}")

    _stub_urllib(monkeypatch, handler)

    ip.upsert_instance(_bedrock(region="us-east-1", models=[
        {"id": "global.xai.grok-4.7", "name": "Grok 4.7", "enabled": True, "pricing": None},
    ]))
    ip.write_inference_credentials("bedrock", {"api_key": "ABSK-secret"})
    # Seed a fresh catalog cache that had Grok 4.7 without pricing
    bc.BEDROCK_CATALOG_FILE.write_text(json.dumps({
        "regions": {
            "us-east-1": {
                "fetched_at": time.time(),
                "models": [{
                    "id": "global.xai.grok-4.7",
                    "name": "Grok 4.7",
                    "context_length": None,
                    "max_completion_tokens": None,
                    "pricing": None,
                    "reasoning": None,
                    "detail": "Global inference profile · xAI",
                    "capabilities": ["tools"],
                }],
            },
        },
    }))

    _run(admin.admin_update_inference_instance(
        "bedrock",
        admin.InstanceUpdate(models=[
            admin.InstanceModelUpdate(id="global.xai.grok-4.7", enabled=True),
            admin.InstanceModelUpdate(id="global.moonshotai.kimi-k3.1", enabled=True),
            admin.InstanceModelUpdate(id="us.moonshotai.kimi-k3.1", enabled=True),
        ]),
        user=ADMIN_USER,
    ))
    assert set(pricing_fetches) == set(bp.SERVICE_CODES)
    stored = {m["id"]: m for m in ip.get_instance("bedrock")["models"]}
    # Existing Grok 4.7 backfilled dynamically from AWS Price List
    assert stored["global.xai.grok-4.7"]["pricing"] == {
        "prompt": 2.0, "completion": 6.0, "cache_read": 0.5,
    }
    # Newly enabled custom Kimi K3.1 profiles got limits + Global/Regional pricing
    assert stored["global.moonshotai.kimi-k3.1"]["context_length"] == 1_048_576
    assert stored["global.moonshotai.kimi-k3.1"]["pricing"] == {
        "prompt": 4.0, "completion": 20.0, "cache_read": 0.2,
    }
    assert stored["us.moonshotai.kimi-k3.1"]["pricing"] == {
        "prompt": 4.4, "completion": 22.0, "cache_read": 0.22,
    }

