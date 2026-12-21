"""Tests for the static price table in db/llm_pricing.py."""

from datetime import datetime, timezone

import pytest

from chat.llm.config import MODEL_REGISTRY
from db.llm_pricing import (
    _ANTHROPIC_PRICING,
    _FIREWORKS_PRICING,
    _GEMINI_PRICING,
    _OPENROUTER_PRICING,
    LONG_CONTEXT_THRESHOLD,
    estimate_cost_usd,
    long_context_threshold,
    long_context_threshold_overrides,
    pricing_period_starts,
)


def test_every_non_deprecated_registry_model_is_priced():
    """A registry model without a price row silently reports "no estimate"
    in every dashboard, so adding a model must add its rates too."""
    tables = {
        "anthropic": _ANTHROPIC_PRICING,
        "gemini": _GEMINI_PRICING,
        "openrouter": _OPENROUTER_PRICING,
    }
    missing = [
        model_id for model_id, entry in MODEL_REGISTRY.items()
        if not entry.get("deprecated") and model_id not in tables[entry["provider"]]
    ]
    assert missing == []


def test_gemini_4_argon_prices_at_the_standard_list_rate_with_no_long_context_tier():
    metrics = {
        "prompt_token_count": 1_000_000,
        "cached_content_token_count": 250_000,
        "candidates_token_count": 100_000,
        "thoughts_token_count": 50_000,
    }
    # 750K uncached input at $4 + 250K cached at $0.20 + 150K output/thinking at $20
    expected = 3.00 + 0.05 + 3.00
    assert estimate_cost_usd("gemini", "gemini-4-argon", metrics) == pytest.approx(expected)
    # Every input token bills at the same rate: no long-context tier.
    assert "long_context" not in _GEMINI_PRICING["gemini-4-argon"]
    assert estimate_cost_usd(
        "gemini", "gemini-4-argon", metrics, long_context=True,
    ) == pytest.approx(expected)


def test_gemini_4_carbon_is_priced_like_argon():
    metrics = {
        "prompt_token_count": 1_000_000,
        "cached_content_token_count": 250_000,
        "candidates_token_count": 100_000,
        "thoughts_token_count": 50_000,
    }
    # 750K uncached input at $4 + 250K cached at $0.20 + 150K output/thinking at $20
    assert estimate_cost_usd("gemini", "gemini-4-carbon", metrics) == pytest.approx(6.05)
    assert _GEMINI_PRICING["gemini-4-carbon"] == _GEMINI_PRICING["gemini-4-argon"]


def test_gemini_4_hydrogen_prices_at_the_flash_rate_with_a_five_percent_cache_read():
    metrics = {
        "prompt_token_count": 1_000_000,
        "cached_content_token_count": 400_000,
        "candidates_token_count": 100_000,
        "thoughts_token_count": 100_000,
    }
    # 600K uncached input at $1.50 + 400K cached at $0.075 + 200K output/thinking at $7.50
    expected = 0.90 + 0.03 + 1.50
    assert estimate_cost_usd("gemini", "gemini-4-hydrogen", metrics) == pytest.approx(expected)
    # No long-context tier: a 1M-token prompt bills at the same rate.
    assert estimate_cost_usd(
        "gemini", "gemini-4-hydrogen", metrics, long_context=True,
    ) == pytest.approx(expected)


def test_gemini_4_neon_prices_at_twice_hydrogen_with_no_long_context_tier():
    metrics = {
        "prompt_token_count": 1_000_000,
        "cached_content_token_count": 400_000,
        "candidates_token_count": 100_000,
        "thoughts_token_count": 100_000,
    }
    # 600K uncached input at $3 + 400K cached at $0.15 + 200K output/thinking at $15
    expected = 1.80 + 0.06 + 3.00
    assert estimate_cost_usd("gemini", "gemini-4-neon", metrics) == pytest.approx(expected)
    assert estimate_cost_usd(
        "gemini", "gemini-4-neon", metrics, long_context=True,
    ) == pytest.approx(expected)


def test_gemini_helium_prices_like_hydrogen_with_no_long_context_tier():
    metrics = {
        "prompt_token_count": 1_000_000,
        "cached_content_token_count": 400_000,
        "candidates_token_count": 100_000,
        "thoughts_token_count": 100_000,
    }
    # 600K uncached input at $1.50 + 400K cached at $0.075 + 200K output/thinking at $7.50
    expected = 0.90 + 0.03 + 1.50
    assert estimate_cost_usd("gemini", "gemini-helium", metrics) == pytest.approx(expected)
    assert estimate_cost_usd(
        "gemini", "gemini-helium", metrics, long_context=True,
    ) == pytest.approx(expected)


def test_anthropic_default_cache_read_is_ten_percent_of_input():
    cost = estimate_cost_usd(
        "anthropic", "claude-opus-5", {"cache_read_input_tokens": 1_000_000},
    )
    assert cost == pytest.approx(0.50)  # $5 input * 0.10


def test_opus_5_5_cache_read_override_is_five_percent_of_input():
    cost = estimate_cost_usd(
        "anthropic", "claude-opus-5-5", {"cache_read_input_tokens": 1_000_000},
    )
    assert cost == pytest.approx(0.20)  # $4 input * 0.05


def test_sonnet_5_5_cache_read_cut_applies_from_its_date():
    metrics = {
        "input_tokens": 1_000_000,
        "output_tokens": 1_000_000,
        "cache_read_input_tokens": 1_000_000,
        "cache_creation_input_tokens": 2_000_000,
        "cache_creation_5m_input_tokens": 1_000_000,
        "cache_creation_1h_input_tokens": 1_000_000,
    }
    cost = lambda model, **kw: estimate_cost_usd("anthropic", model, metrics, **kw)
    # $2 input + $10 output + read + $2.50 (5m write) + $4 (1h write), with
    # the read at $0.20 before 2026-10-07 and $0.10 from then on.
    assert cost("claude-sonnet-5-5", at=datetime(2026, 10, 6, 23, 59, 59)) == pytest.approx(18.70)
    assert cost("claude-sonnet-5-5", at=datetime(2026, 10, 7)) == pytest.approx(18.60)
    assert cost("claude-sonnet-5-5") == pytest.approx(18.60)
    # Sonnet 5 keeps the standard 10% read rate.
    assert cost("claude-sonnet-5") == pytest.approx(18.70)


@pytest.mark.parametrize("model, expected", [
    # input + output + read (5% of input) + 5m write (1.25x) + 1h write (2x)
    ("claude-opus-5-6", 4 + 20 + 0.20 + 5 + 8),
    ("claude-sonnet-5-6", 2 + 10 + 0.10 + 2.50 + 4),
])
def test_5_6_models_list_rates(model, expected):
    metrics = {
        "input_tokens": 1_000_000,
        "output_tokens": 1_000_000,
        "cache_read_input_tokens": 1_000_000,
        "cache_creation_input_tokens": 2_000_000,
        "cache_creation_5m_input_tokens": 1_000_000,
        "cache_creation_1h_input_tokens": 1_000_000,
    }
    assert estimate_cost_usd("anthropic", model, metrics) == pytest.approx(expected)


_HAIKU_5_5_METRICS = {
    "input_tokens": 1_000_000,
    "output_tokens": 1_000_000,
    "cache_read_input_tokens": 1_000_000,
    "cache_creation_input_tokens": 2_000_000,
    "cache_creation_5m_input_tokens": 1_000_000,
    "cache_creation_1h_input_tokens": 1_000_000,
}


def test_haiku_5_5_short_prompt_rates():
    # $0.10 input + $0.50 output + $0.01 read + $0.125 (5m) + $0.20 (1h)
    assert estimate_cost_usd(
        "anthropic", "claude-haiku-5-5", _HAIKU_5_5_METRICS,
    ) == pytest.approx(0.935)


def test_haiku_5_5_long_prompt_rates():
    # $0.50 input + $2.50 output + $0.05 read + $0.625 (5m) + $1 (1h)
    assert estimate_cost_usd(
        "anthropic", "claude-haiku-5-5", _HAIKU_5_5_METRICS, long_context=True,
    ) == pytest.approx(4.675)


def test_haiku_5_5_switches_tier_above_100k_prompt_tokens():
    assert long_context_threshold("anthropic", "claude-haiku-5-5") == 100_000
    assert long_context_threshold_overrides("anthropic") == {
        "claude-haiku-5-5": 100_000,
    }
    # Everything else keeps the default threshold.
    assert long_context_threshold("anthropic", "claude-opus-5-5") == LONG_CONTEXT_THRESHOLD
    assert long_context_threshold("gemini", "gemini-3.1-pro-preview") == LONG_CONTEXT_THRESHOLD
    assert long_context_threshold("openrouter", "openrouter:x/y") == LONG_CONTEXT_THRESHOLD
    assert long_context_threshold_overrides("gemini") == {}


def test_opus_5_5_cache_writes_use_standard_multipliers():
    cost = estimate_cost_usd(
        "anthropic", "claude-opus-5-5",
        {
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
            "cache_creation_input_tokens": 2_000_000,
            "cache_creation_5m_input_tokens": 1_000_000,
            "cache_creation_1h_input_tokens": 1_000_000,
        },
    )
    # $4 input + $20 output + $5 (5m write) + $8 (1h write)
    assert cost == pytest.approx(37.0)


_FIREWORKS_METRICS = {
    "prompt_tokens": 2_000_000,  # includes the 1M cached below
    "cached_prompt_tokens": 1_000_000,
    "completion_tokens": 1_000_000,
}


def test_fireworks_table_keys_are_fireworks_wire_ids_with_full_rates():
    for wire_id, entry in _FIREWORKS_PRICING.items():
        assert wire_id.startswith("accounts/fireworks/"), wire_id
        assert set(entry) == {"input", "output", "cache_read"}, wire_id
        assert entry["cache_read"] < entry["input"] < entry["output"], wire_id
    # The two namespaces must never share a key (the lookup chains them).
    assert not set(_FIREWORKS_PRICING) & set(_OPENROUTER_PRICING)


def test_fireworks_rows_price_from_the_static_table():
    # $3 x 1M uncached + $0.30 x 1M cached + $15 x 1M output
    assert estimate_cost_usd(
        "openrouter", "fireworks:accounts/fireworks/models/kimi-k3", _FIREWORKS_METRICS,
    ) == pytest.approx(18.30)
    # The speed router bills at its own "Fast" rates, not the base model's.
    assert estimate_cost_usd(
        "openrouter", "fireworks:accounts/fireworks/routers/kimi-k3-fast", _FIREWORKS_METRICS,
    ) == pytest.approx(27.45)
    # Unqualified (legacy) and differently-labelled instance ids resolve alike.
    assert estimate_cost_usd(
        "openrouter", "accounts/fireworks/models/kimi-k3", _FIREWORKS_METRICS,
    ) == pytest.approx(18.30)
    assert estimate_cost_usd(
        "openrouter", "fw2:accounts/fireworks/models/kimi-k3", _FIREWORKS_METRICS,
    ) == pytest.approx(18.30)


def test_fireworks_meta_routers_and_unlisted_ids_have_no_estimate():
    for model in ("fireworks:auto", "fireworks:firerouter/auto",
                  "fireworks:accounts/acme/deployments/abc123"):
        assert estimate_cost_usd("openrouter", model, _FIREWORKS_METRICS) is None


def test_instance_snapshot_pricing_wins_over_the_static_tables(monkeypatch):
    import config.inference_providers as ip

    monkeypatch.setattr(
        ip, "instance_model_pricing",
        lambda wire_id, at=None: {"prompt": 1.0, "completion": 2.0} if wire_id.endswith("kimi-k3") else None,
    )
    # $1 x 1M uncached + $1 x 1M cached (no cache_read -> input rate) + $2 x 1M
    assert estimate_cost_usd(
        "openrouter", "fireworks:accounts/fireworks/models/kimi-k3", _FIREWORKS_METRICS,
    ) == pytest.approx(4.0)


def test_bedrock_rows_fall_back_to_known_models_and_registry(monkeypatch):
    """Bedrock calls without an instance pricing snapshot (e.g. added before a
    model joined KNOWN_MODELS or removed from the instance) still price from
    MODEL_REGISTRY (Claude) and bedrock_catalog.KNOWN_MODELS (Ergo, Nova, ...)."""
    import config.inference_providers as ip

    monkeypatch.setattr(ip, "instance_model_pricing", lambda wire_id, at=None: None)
    metrics = {
        "prompt_tokens": 2_000_000,  # includes 1M cached below
        "cached_prompt_tokens": 1_000_000,
        "completion_tokens": 1_000_000,
    }
    # Amazon Ergo 1.0: $1.00 input + $0.03 cache_read + $3.00 output = $4.03
    for model in (
        "bedrock:us.amazon.ergo-1.0",
        "bedrock:global.amazon.ergo-1.0",
        "bedrock:arn:aws:bedrock:us-east-2::foundation-model/amazon.ergo-1.0",
    ):
        assert estimate_cost_usd("openrouter", model, metrics) == pytest.approx(4.03)

    # Bedrock Claude matched via MODEL_REGISTRY (Opus 5.5 uses 0.05x cache read: $0.20)
    # $4.00 input + $0.20 cache_read + $20.00 output = $24.20
    assert estimate_cost_usd(
        "openrouter", "bedrock:us.anthropic.claude-opus-5-5-20260922-v1:0", metrics,
    ) == pytest.approx(24.20)

    # Older Bedrock Claude matched via KNOWN_MODELS ($3.00 / $0.30 / $15.00 = $18.30)
    assert estimate_cost_usd(
        "openrouter", "bedrock:us.anthropic.claude-sonnet-4-5-20250929-v1:0", metrics,
    ) == pytest.approx(18.30)

    # Kimi K3.1 via KNOWN_MODELS: Global CRIS $4/$20 ($0.20 cache read = $24.20),
    # US/IN CRIS +10% ($4.40/$22/$0.22 = $26.62)
    assert estimate_cost_usd(
        "openrouter", "bedrock:global.moonshotai.kimi-k3.1", metrics,
    ) == pytest.approx(24.20)
    assert estimate_cost_usd(
        "openrouter", "bedrock:arn:aws:bedrock:us-east-1::foundation-model/moonshotai.kimi-k3.1", metrics,
    ) == pytest.approx(24.20)
    for regional_id in ("bedrock:us.moonshotai.kimi-k3.1", "bedrock:in.moonshotai.kimi-k3.1"):
        assert estimate_cost_usd("openrouter", regional_id, metrics) == pytest.approx(26.62)

    # Unlisted Bedrock model still has no estimate
    assert estimate_cost_usd("openrouter", "bedrock:us.unknown.model-v1:0", metrics) is None


def test_bedrock_rows_fall_back_to_cached_aws_price_list(monkeypatch):
    """When data/bedrock_pricing.json holds cached AWS Price List entries,
    unlisted Bedrock models and regional-vs-global CRIS profiles price from it
    without touching the network, while non-Bedrock wire ids never match it."""
    import json
    import time

    import chat.llm.bedrock_pricing as bp
    import config.inference_providers as ip

    monkeypatch.setattr(ip, "instance_model_pricing", lambda wire_id, at=None: None)
    bp.BEDROCK_PRICING_FILE.write_text(json.dumps({
        "regions": {
            "us-east-1": {
                "fetched_at": time.time(),
                "by_wire": {
                    "xai.grok-4.7": {
                        "global": {"prompt": 2.0, "completion": 6.0, "cache_read": 0.5},
                        "regional": {"prompt": 2.2, "completion": 6.6, "cache_read": 0.55},
                    },
                    "deepseek.v3.2": {
                        "regional": {"prompt": 0.62, "completion": 1.85},
                    },
                },
                "by_name": {
                    "anthropicclaudeopus55": {
                        "global": {"prompt": 4.0, "completion": 20.0, "cache_read": 0.2},
                        "regional": {"prompt": 4.4, "completion": 22.0, "cache_read": 0.22},
                    },
                },
            },
        },
    }))

    metrics = {
        "prompt_tokens": 2_000_000,
        "cached_prompt_tokens": 1_000_000,
        "completion_tokens": 1_000_000,
    }
    # Global vs Regional CRIS for unlisted xAI Grok 4.7
    assert estimate_cost_usd("openrouter", "bedrock:global.xai.grok-4.7", metrics) == pytest.approx(8.50)
    assert estimate_cost_usd("openrouter", "bedrock:us.xai.grok-4.7", metrics) == pytest.approx(9.35)
    # Regional-only DeepSeek v3.2 (no cache_read -> cached tokens bill at input rate: 2*0.62 + 1.85 = 3.09)
    assert estimate_cost_usd("openrouter", "bedrock:deepseek.v3.2", metrics) == pytest.approx(3.09)
    # Regional Bedrock Claude Opus 5.5 gets AWS's +10% regional rate ($4.40 + $0.22 + $22.00 = $26.62)
    assert estimate_cost_usd(
        "openrouter", "bedrock:us.anthropic.claude-opus-5-5-20260922-v1:0", metrics,
    ) == pytest.approx(26.62)
    # Non-Bedrock OpenRouter/OpenAI wire ids must NEVER fall through to Bedrock pricing
    assert estimate_cost_usd("openrouter", "openrouter:anthropic/claude-opus-5.5", metrics) is None
    assert estimate_cost_usd("openrouter", "openai:gpt-4.1", metrics) is None


def test_instance_snapshot_pricing_wins_over_bedrock_fallback(monkeypatch):
    import config.inference_providers as ip

    monkeypatch.setattr(
        ip, "instance_model_pricing",
        lambda wire_id, at=None: (
            {"prompt": 2.0, "completion": 6.0, "cache_read": 0.10}
            if wire_id == "us.amazon.ergo-1.0" else None
        ),
    )
    metrics = {
        "prompt_tokens": 2_000_000,
        "cached_prompt_tokens": 1_000_000,
        "completion_tokens": 1_000_000,
    }
    assert estimate_cost_usd(
        "openrouter", "bedrock:us.amazon.ergo-1.0", metrics,
    ) == pytest.approx(8.10)


# ---------------------------------------------------------------------------
# Date-ranged rate sets
# ---------------------------------------------------------------------------

_DATED_ENTRY = [
    {
        "input": 1.00, "output": 4.00,
        "long_context_threshold": 100_000,
        "long_context": {"input": 2.00, "output": 8.00},
    },
    {
        "effective_from": "2026-01-01",
        "input": 1.50, "output": 6.00,
        "long_context_threshold": 100_000,
        "long_context": {"input": 3.00, "output": 12.00},
    },
]


def test_tables_are_well_formed():
    """Every entry is one rate set or a dated list: later sets carry an
    ascending ``effective_from``, every set has input + output rates, and a
    model's long-context threshold never changes between its sets (the
    tier flag is computed per model)."""
    for table in (_GEMINI_PRICING, _ANTHROPIC_PRICING, _OPENROUTER_PRICING, _FIREWORKS_PRICING):
        for model, entry in table.items():
            sets = entry if isinstance(entry, list) else [entry]
            assert sets, model
            starts = [rate_set.get("effective_from") for rate_set in sets[1:]]
            assert all(isinstance(start, str) for start in starts), model
            parsed = [datetime.fromisoformat(start) for start in starts]
            assert parsed == sorted(parsed), model
            assert len({rate_set.get("long_context_threshold") for rate_set in sets}) == 1, model
            for rate_set in sets:
                assert {"input", "output"} <= set(rate_set), model


def test_single_rate_set_entries_are_one_open_ended_period():
    metrics = {"input_tokens": 1_000_000}
    for at in (None, datetime.min, datetime(2020, 1, 1), datetime(2030, 1, 1)):
        assert estimate_cost_usd("anthropic", "claude-opus-5", metrics, at=at) == pytest.approx(5.0)


def test_date_ranged_entry_prices_each_period_at_its_own_rates(monkeypatch):
    monkeypatch.setitem(_ANTHROPIC_PRICING, "claude-test", _DATED_ENTRY)
    metrics = {"input_tokens": 1_000_000}
    cost = lambda **kw: estimate_cost_usd("anthropic", "claude-test", metrics, **kw)

    # The last moment of the first period, the first of the second.
    assert cost(at=datetime(2025, 12, 31, 23, 59, 59)) == pytest.approx(1.0)
    assert cost(at=datetime(2026, 1, 1)) == pytest.approx(1.5)
    # datetime.min always selects the open-ended first set; None = today.
    assert cost(at=datetime.min) == pytest.approx(1.0)
    assert cost() == pytest.approx(1.5)
    # A tz-aware moment is compared as UTC.
    assert cost(at=datetime(2025, 12, 31, 23, 59, tzinfo=timezone.utc)) == pytest.approx(1.0)
    # The long-context tier lives inside each rate set.
    assert cost(long_context=True, at=datetime(2025, 6, 1)) == pytest.approx(2.0)
    assert cost(long_context=True, at=datetime(2026, 6, 1)) == pytest.approx(3.0)
    # The threshold is read from the first set.
    assert long_context_threshold("anthropic", "claude-test") == 100_000
    assert long_context_threshold_overrides("anthropic")["claude-test"] == 100_000
    assert pricing_period_starts("anthropic")["claude-test"] == [datetime(2026, 1, 1)]


def test_openrouter_periods_merge_static_dates_and_retired_snapshots(monkeypatch):
    import config.inference_providers as ip

    monkeypatch.setitem(_OPENROUTER_PRICING, "vendor/dated", [
        {"input": 1.0, "output": 2.0},
        {"effective_from": "2026-03-01", "input": 2.0, "output": 4.0},
    ])
    monkeypatch.setattr(ip, "instance_model_pricing", lambda wire_id, at=None: None)
    monkeypatch.setattr(ip, "instance_pricing_period_starts", lambda: {
        "vendor/snap": [datetime(2026, 5, 1)],
        "vendor/dated": [datetime(2026, 9, 1)],
    })
    metrics = {"prompt_tokens": 1_000_000}
    assert estimate_cost_usd(
        "openrouter", "openrouter:vendor/dated", metrics, at=datetime(2026, 2, 28),
    ) == pytest.approx(1.0)
    assert estimate_cost_usd(
        "openrouter", "openrouter:vendor/dated", metrics, at=datetime(2026, 3, 1),
    ) == pytest.approx(2.0)
    assert pricing_period_starts("openrouter") == {
        "vendor/snap": [datetime(2026, 5, 1)],
        "vendor/dated": [datetime(2026, 3, 1), datetime(2026, 9, 1)],
    }


def test_retired_instance_snapshot_prices_calls_made_under_it(monkeypatch):
    import config.inference_providers as ip

    def snapshot_at(wire_id, at=None):
        if at is not None and at < datetime(2026, 5, 1):
            return {"prompt": 1.0, "completion": 1.0}
        return {"prompt": 2.0, "completion": 2.0}

    monkeypatch.setattr(ip, "instance_model_pricing", snapshot_at)
    metrics = {"prompt_tokens": 1_000_000}
    assert estimate_cost_usd(
        "openrouter", "x:vendor/snap", metrics, at=datetime(2026, 4, 30),
    ) == pytest.approx(1.0)
    assert estimate_cost_usd("openrouter", "x:vendor/snap", metrics) == pytest.approx(2.0)
