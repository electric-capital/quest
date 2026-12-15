"""Tests for the admin Inference Providers system report.

Covers ``classify_call_provider()``, ``get_usage_by_provider()`` in
``db/llm_call_store.py``, ``_provider_report_view()`` and the
``GET /app/api/admin/system-monitor/provider-report`` endpoint in
``chat/routes/admin.py``.
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import update

from chat.routes.admin import _provider_report_view
from db.llm_call_store import classify_call_provider


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def _isolated_db(isolated_db):
    import db.llm_call_store as store_mod

    return store_mod, isolated_db.models


def _set_created_at(store, row_cls, row_id, dt):
    async def _do():
        async with store.AsyncSessionLocal() as db:
            await db.execute(
                update(row_cls).where(row_cls.id == row_id).values(created_at=dt)
            )
            await db.commit()
    _run(_do())


# ---------------------------------------------------------------------------
# classify_call_provider
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("provider", "model", "backend", "expected"),
    [
        ("gemini", "gemini-3.8-flash", "vertex", ("vertex", "vertex", "vertex")),
        ("gemini", "gemini-3.8-flash", None, ("vertex", "vertex", "vertex")),
        ("anthropic", "claude-opus-4-8", "vertex", ("vertex", "vertex", "vertex")),
        ("anthropic", "claude-opus-4-8", None, ("vertex", "vertex", "vertex")),
        ("gemini", "gemini-3.1-flash-lite-preview", "genapi", ("genapi", "genapi", "genapi")),
        ("gemini", "gemini:gemini-3.8-flash", "gemini", ("instance", "gemini", "gemini")),
        ("anthropic", "anthropic:claude-sonnet-5", "anthropic", ("instance", "anthropic", "anthropic")),
        ("anthropic", "anthropic-2:claude-sonnet-5", None, ("instance", "anthropic-2", "anthropic")),
        ("openrouter", "openrouter:deepseek/deepseek-v4-flash-0731", "openrouter", ("instance", "openrouter", "openrouter")),
        ("openrouter", "deepseek/deepseek-v4-flash-0731", "openrouter", ("instance", "openrouter", "openrouter")),
        ("openrouter", "deepseek/deepseek-v4-flash-0731", None, ("instance", "openrouter", "openrouter")),
        ("openrouter", "openai:gpt-5", "openai", ("instance", "openai", "openai")),
        ("openrouter", "bedrock:us.anthropic.claude-sonnet-4-5-20250929-v1:0", "bedrock", ("instance", "bedrock", "bedrock")),
        ("openrouter", "fireworks:accounts/fireworks/models/deepseek-v3p1", "fireworks", ("instance", "fireworks", "fireworks")),
        ("openrouter", "nearai:deepseek/deepseek-v3.2", "nearai", ("instance", "nearai", "nearai")),
        ("openrouter", "trustedrouter:deepseek/deepseek-v4-flash-0731", "trustedrouter", ("instance", "trustedrouter", "trustedrouter")),
        ("openrouter", "local:qwen2.5:0.5b", "local", ("instance", "local", "local")),
        ("openrouter", "local-2:qwen2.5:0.5b", None, ("instance", "local-2", "local")),
        ("openrouter", "team-fw:accounts/fireworks/models/deepseek-v3p1", "fireworks", ("instance", "team-fw", "fireworks")),
    ],
)
def test_classify_call_provider(provider, model, backend, expected):
    assert classify_call_provider(provider, model, backend) == expected


# ---------------------------------------------------------------------------
# get_usage_by_provider
# ---------------------------------------------------------------------------

def test_usage_by_provider_folds_vertex_separates_genapi_and_tracks_splits(_isolated_db):
    """Vertex AI combines Gemini + Claude Vertex calls into one provider row;
    legacy genapi stays separate even on the same model id; routine convos,
    routine/subagent cost shares, and avg latency (ignoring 0ms rows) match."""
    store, models_mod = _isolated_db
    chat_a, chat_b, routine_chat, genapi_chat = (str(uuid.uuid4()) for _ in range(4))
    sub_agent = models_mod.ApiCallType.SUB_AGENT

    # Vertex Claude calls: user 1 (top-level 1000ms + subagent 2000ms),
    # user 2 in routine chat (0ms backfilled -> excluded from avg latency).
    _run(store.record_api_call(
        conversation_id=chat_a, user_id=1, model="claude-opus-4-8",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=100, output_tokens=1_000, duration_ms=1000,
        provider="anthropic", backend="vertex",
        raw_usage={"input_tokens": 100, "output_tokens": 1_000,
                   "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
    ))
    _run(store.record_api_call(
        conversation_id=chat_a, user_id=1, model="claude-opus-4-8",
        call_type=sub_agent,
        input_tokens=100, output_tokens=2_000, duration_ms=2000,
        provider="anthropic", backend="vertex",
        raw_usage={"input_tokens": 100, "output_tokens": 2_000,
                   "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
    ))
    _run(store.record_api_call(
        conversation_id=routine_chat, user_id=2, model="claude-opus-4-8",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=100, output_tokens=4_000, duration_ms=0,
        provider="anthropic", backend="vertex",
        raw_usage={"input_tokens": 100, "output_tokens": 4_000,
                   "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
    ))
    # Vertex Gemini call in chat_b (user 3, 3000ms) -> folds into the SAME Vertex AI row.
    _run(store.record_api_call(
        conversation_id=chat_b, user_id=3, model="gemini-3.5-flash",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=500, output_tokens=100, duration_ms=3000,
        provider="gemini", backend="vertex",
        raw_usage={"prompt_token_count": 500, "candidates_token_count": 100},
    ))
    # Legacy genapi call on the EXACT SAME Gemini model id -> separate row.
    _run(store.record_api_call(
        conversation_id=genapi_chat, user_id=1, model="gemini-3.5-flash",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=200, output_tokens=50, duration_ms=500,
        provider="gemini", backend="genapi",
        raw_usage={"prompt_token_count": 200, "candidates_token_count": 50},
    ))

    result = _run(store.get_usage_by_provider(
        routine_id_by_conversation={routine_chat: "routine-1"}
    ))

    assert [(p["provider_type"], p["provider_id"]) for p in result] == [
        ("vertex", "vertex"),
        ("genapi", "genapi"),
    ]
    vertex = result[0]
    assert vertex["model_count"] == 2
    assert vertex["user_count"] == 3
    assert vertex["conversation_count"] == 3
    assert vertex["routine_conversation_count"] == 1
    assert vertex["total"]["call_count"] == 4
    assert vertex["total"]["cost_source"] == "estimated"
    # Timed calls on Vertex: 1000ms, 2000ms, 3000ms (0ms excluded) -> avg 2000ms.
    assert vertex["timed_call_count"] == 3
    assert vertex["avg_duration_ms"] == 2000
    assert {m["model"] for m in vertex["models"]} == {"claude-opus-4-8", "gemini-3.5-flash"}
    # Routine share = routine_chat opus call (100 in * $5/M + 4000 out * $25/M = $0.1005).
    assert vertex["cost_routines_usd"] == pytest.approx(0.1005)
    assert vertex["cost_routines_source"] == "estimated"
    # Subagent share = chat_a subagent opus call (100 in * $5/M + 2000 out * $25/M = $0.0505).
    assert vertex["cost_subagents_usd"] == pytest.approx(0.0505)
    assert vertex["cost_subagents_source"] == "estimated"

    genapi = result[1]
    assert genapi["model_count"] == 1
    assert genapi["user_count"] == 1
    assert genapi["conversation_count"] == 1
    assert genapi["avg_duration_ms"] == 500
    assert genapi["timed_call_count"] == 1


def test_usage_by_provider_merges_legacy_openrouter_and_separates_instances(_isolated_db):
    """Bare legacy OpenRouter ids fold into the ``openrouter`` instance, a
    second instance stays separate, and provider-reported + estimated rows
    combine into ``mixed`` cost provenance."""
    store, models_mod = _isolated_db
    c1, c2, c3 = (str(uuid.uuid4()) for _ in range(3))

    # Qualified openrouter call with provider-reported cost.
    _run(store.record_api_call(
        conversation_id=c1, user_id=1,
        model="openrouter:deepseek/deepseek-v4-flash-0731",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=1_000, output_tokens=500, duration_ms=1200,
        provider="openrouter", backend="openrouter",
        raw_usage={"prompt_tokens": 1_000, "completion_tokens": 500, "cost": 0.25},
    ))
    # Bare legacy OpenRouter call (estimated, no reported cost) -> same ``openrouter`` instance.
    _run(store.record_api_call(
        conversation_id=c2, user_id=2,
        model="deepseek/deepseek-v4-flash-0731",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=1_000_000, output_tokens=0, duration_ms=800,
        provider="openrouter", backend="openrouter",
        raw_usage={"prompt_tokens": 1_000_000, "completion_tokens": 0},
    ))
    # Second OpenRouter instance -> separate row with reported cost only.
    _run(store.record_api_call(
        conversation_id=c3, user_id=1,
        model="openrouter-2:deepseek/deepseek-v4-flash-0731",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=2_000, output_tokens=500, duration_ms=600,
        provider="openrouter", backend="openrouter",
        raw_usage={"prompt_tokens": 2_000, "completion_tokens": 500, "cost": 0.10},
    ))

    result = _run(store.get_usage_by_provider())
    assert [p["provider_id"] for p in result] == ["openrouter", "openrouter-2"]

    primary = result[0]
    assert primary["provider_type"] == "instance"
    assert primary["inferred_kind"] == "openrouter"
    assert primary["user_count"] == 2
    assert primary["conversation_count"] == 2
    assert primary["total"]["call_count"] == 2
    assert primary["total"]["cost_source"] == "mixed"
    assert primary["known_cost_source"] == "mixed"
    assert primary["total"]["estimated_cost_usd"] > 0.25
    assert primary["avg_duration_ms"] == 1000

    secondary = result[1]
    assert secondary["total"]["estimated_cost_usd"] == pytest.approx(0.10)
    assert secondary["total"]["cost_source"] == "reported"
    assert secondary["known_cost_source"] == "reported"


def test_usage_by_provider_partial_unpriced_keeps_known_cost_and_filters_range(_isolated_db):
    """A provider mixing priced and unpriced models nulls total.estimated_cost_usd
    while preserving known_cost_usd for ranking and >= lower-bound rendering."""
    store, models_mod = _isolated_db
    c1, c2, old_chat = (str(uuid.uuid4()) for _ in range(3))

    # Vertex: one priced call + one unpriced call.
    _run(store.record_api_call(
        conversation_id=c1, user_id=1, model="claude-opus-4-8",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=100, output_tokens=10_000, duration_ms=1000,
        provider="anthropic", backend="vertex",
        raw_usage={"input_tokens": 100, "output_tokens": 10_000,
                   "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
    ))
    _run(store.record_api_call(
        conversation_id=c2, user_id=1, model="gemini-unpriced-model",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=1_000, output_tokens=100, duration_ms=500,
        provider="gemini", backend="vertex",
        raw_usage={"prompt_token_count": 1_000, "candidates_token_count": 100},
    ))
    # Backdated Anthropic API call outside window.
    old = _run(store.record_api_call(
        conversation_id=old_chat, user_id=2, model="anthropic:claude-sonnet-5",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=100, output_tokens=50_000, duration_ms=900,
        provider="anthropic", backend="anthropic",
        raw_usage={"input_tokens": 100, "output_tokens": 50_000,
                   "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
    ))
    _set_created_at(store, models_mod.LlmCallAnthropic, old["id"],
                    datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc))

    result = _run(store.get_usage_by_provider(
        start=datetime(2026, 6, 1, tzinfo=timezone.utc)
    ))
    assert [p["provider_id"] for p in result] == ["vertex"]
    vertex = result[0]
    assert vertex["total"]["estimated_cost_usd"] is None
    assert vertex["total"]["cost_source"] is None
    assert vertex["known_cost_usd"] == pytest.approx(0.2505)
    assert vertex["known_cost_source"] == "estimated"


def test_usage_by_provider_empty_window(_isolated_db):
    store, _models_mod = _isolated_db
    assert _run(store.get_usage_by_provider()) == []


# ---------------------------------------------------------------------------
# _provider_report_view
# ---------------------------------------------------------------------------

def _stub_entry(provider_type, provider_id, inferred_kind):
    return {
        "provider_type": provider_type,
        "provider_id": provider_id,
        "inferred_kind": inferred_kind,
        "models": [],
        "total": {"call_count": 1, "total_tokens": 100, "estimated_cost_usd": 0.01, "cost_source": "estimated"},
        "known_cost_usd": 0.01,
        "known_cost_source": "estimated",
        "model_count": 1,
        "user_count": 1,
        "conversation_count": 1,
        "routine_conversation_count": 0,
        "cost_routines_usd": 0.0,
        "cost_routines_source": None,
        "cost_subagents_usd": 0.0,
        "cost_subagents_source": None,
        "avg_duration_ms": 500,
        "timed_call_count": 1,
    }


def test_provider_report_view_resolves_labels_and_statuses():
    instances = {
        "local": {"id": "local", "kind": "local", "label": "Ollama box"},
        "fireworks": {"id": "fireworks", "kind": "fireworks", "label": "Fireworks AI"},
        "vertex": {"id": "vertex", "kind": "openrouter", "label": "Custom OR"},
    }
    configured = {"local", "vertex"}

    v_cfg = _provider_report_view(_stub_entry("vertex", "vertex", "vertex"), instances, configured, True)
    assert (v_cfg["provider_id"], v_cfg["label"], v_cfg["kind"], v_cfg["status"]) == (
        "vertex", "Vertex AI", "vertex", "configured"
    )

    v_uncfg = _provider_report_view(_stub_entry("vertex", "vertex", "vertex"), instances, configured, False)
    assert v_uncfg["status"] == "unconfigured"

    genapi = _provider_report_view(_stub_entry("genapi", "genapi", "genapi"), instances, configured, True)
    assert (genapi["provider_id"], genapi["label"], genapi["kind_label"], genapi["status"]) == (
        "genapi", "Google Gemini (legacy)", "Legacy Gemini API", "legacy"
    )

    local = _provider_report_view(_stub_entry("instance", "local", "local"), instances, configured, True)
    assert (local["provider_id"], local["label"], local["kind_label"], local["status"]) == (
        "local", "Ollama box", "Self-hosted", "configured"
    )

    fw = _provider_report_view(_stub_entry("instance", "fireworks", "fireworks"), instances, configured, True)
    assert fw["status"] == "unconfigured"

    deleted = _provider_report_view(_stub_entry("instance", "nearai-old", "nearai"), instances, configured, True)
    assert (deleted["provider_id"], deleted["label"], deleted["kind_label"], deleted["status"]) == (
        "nearai-old", "nearai-old", "NEAR AI", "deleted"
    )

    # An instance literally named "vertex" is disambiguated from built-in Vertex AI.
    collision = _provider_report_view(_stub_entry("instance", "vertex", "openrouter"), instances, configured, True)
    assert (collision["provider_id"], collision["label"], collision["kind"]) == (
        "instance:vertex", "Custom OR", "openrouter"
    )


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

def test_provider_report_endpoint_auth_validation_and_payload(
    monkeypatch, isolated_db, admin_client_for
):
    import config.inference_providers as inf_mod
    import db.llm_call_store as store_mod

    # Non-admin rejected with 403.
    non_admin = admin_client_for({"id": 2, "email": "nobody@example.com"})
    assert non_admin.get("/app/api/admin/system-monitor/provider-report").status_code == 403

    admin = admin_client_for({"id": 1, "email": "admin@example.com"})
    monkeypatch.setattr("chat.auth.is_admin", lambda email: email == "admin@example.com")

    # Bad date range -> 400.
    bad = admin.get(
        "/app/api/admin/system-monitor/provider-report",
        params={"start": "2026-10-10", "end": "2026-10-01"},
    )
    assert bad.status_code == 400

    # Seed one Vertex call and one configured Fireworks call.
    models_mod = isolated_db.models
    _run(store_mod.record_api_call(
        conversation_id=str(uuid.uuid4()), user_id=1, model="claude-opus-4-8",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=100, output_tokens=5_000, duration_ms=1500,
        provider="anthropic", backend="vertex",
        raw_usage={"input_tokens": 100, "output_tokens": 5_000,
                   "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
    ))
    _run(store_mod.record_api_call(
        conversation_id=str(uuid.uuid4()), user_id=2,
        model="fireworks:accounts/fireworks/models/deepseek-v3p1",
        call_type=models_mod.ApiCallType.TOP_LEVEL,
        input_tokens=1_000, output_tokens=500, duration_ms=700,
        provider="openrouter", backend="fireworks",
        raw_usage={"prompt_tokens": 1_000, "completion_tokens": 500},
    ))

    monkeypatch.setattr(
        inf_mod,
        "list_instances",
        lambda: [{"id": "fireworks", "kind": "fireworks", "label": "Fireworks Prod", "models": []}],
    )
    monkeypatch.setattr(inf_mod, "instance_configured", lambda inst: inst["id"] == "fireworks")
    monkeypatch.setattr(inf_mod, "vertex_environment_status", lambda: {"configured": True})

    resp = admin.get("/app/api/admin/system-monitor/provider-report")
    assert resp.status_code == 200
    providers = resp.json()["providers"]
    assert [p["provider_id"] for p in providers] == ["vertex", "fireworks"]
    assert providers[0]["label"] == "Vertex AI"
    assert providers[0]["status"] == "configured"
    assert providers[0]["avg_duration_ms"] == 1500
    assert providers[1]["label"] == "Fireworks Prod"
    assert providers[1]["kind_label"] == "Fireworks AI"
    assert providers[1]["status"] == "configured"
    assert providers[1]["avg_duration_ms"] == 700
