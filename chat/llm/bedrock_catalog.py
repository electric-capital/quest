"""Cached Amazon Bedrock model catalog for the ``bedrock`` instance kind.

Queries the regional Amazon Bedrock control plane
(``https://bedrock.<region>.amazonaws.com``) with the instance's Bedrock API
key (``Authorization: Bearer <key>``):

- ``GET /foundation-models?byOutputModality=TEXT`` for foundation model
  metadata (provider, modalities, streaming support, lifecycle, inference
  types). Bare foundation model ids are included only when ``ON_DEMAND`` is
  in ``inferenceTypesSupported`` -- newer models that are
  ``INFERENCE_PROFILE``-only cannot be called by their bare id.
- ``GET /inference-profiles?maxResults=100`` (paginated via ``nextToken``)
  for active system-defined cross-region inference profiles (e.g.
  ``us.anthropic.claude-sonnet-4-5-20250929-v1:0``,
  ``global.anthropic.claude-opus-4-6-v1``) and application profiles.

Each endpoint is queried best-effort when the other succeeds so an IAM policy
allowing only one of the two still populates the typeahead; if both fail the
primary :class:`CatalogError` is raised.

Metadata enrichment: live on-demand token prices (separated by ``global`` vs
``regional`` routing scope) are fetched from the public AWS Price List Bulk
API via :mod:`chat.llm.bedrock_pricing` (24h per-region cache in
``data/bedrock_pricing.json``, best-effort). Anthropic Claude ids also borrow
limits, thinking levels and fallback list prices from ``MODEL_REGISTRY`` in
``chat/llm/config.py``; other widely used Bedrock families (Amazon Ergo,
Amazon Nova, Moonshot AI Kimi K3.1, older Claude 3.5/3.7/4.x, DeepSeek,
Llama, GPT-OSS) pull limits, reasoning config and fallback list prices from
:data:`KNOWN_MODELS`. Unlisted models with no AWS Price List match stay
addable with Bedrock's own display name and conservative defaults ("no
estimate" in cost reports).

Cached per region inside ``data/bedrock_catalog.json``
(:data:`BEDROCK_CATALOG_FILE`) for 24 hours, with stale-on-failure
degradation mirroring :mod:`chat.llm.catalog_cache`. Cached rows are
re-enriched against cached AWS pricing, ``MODEL_REGISTRY`` and
:data:`KNOWN_MODELS` on read so newly fetched prices, newly added families, or
static price updates take effect without waiting for the cache TTL.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse

from chat.llm.catalog_cache import (
    CATALOG_TTL_SECONDS,
    CatalogError,
    get_json,
    validate_cached_entry,
    write_cache,
)
from config.inference_providers import (
    DEFAULT_BEDROCK_REGION,
    normalize_aws_region,
    normalize_bedrock_project_id,
)
from config.paths import BEDROCK_CATALOG_FILE

logger = logging.getLogger(__name__)

PAGE_SIZE = 100
MAX_PAGES = 20

# Geographic routing prefixes on Bedrock system-defined inference profile ids
# (e.g. ``us.anthropic.claude-...``, ``global.amazon.nova-...``).
_GEO_LABELS: dict[str, str] = {
    "global": "Global",
    "us-gov": "US Gov",
    "us": "US",
    "eu": "EU",
    "apac": "APAC",
    "jp": "JP",
    "au": "AU",
    "ca": "CA",
    "uk": "UK",
    "in": "IN",
}
_GEO_PREFIX_RE = re.compile(r"^(global|us-gov|us|eu|apac|jp|au|ca|uk|in)\.")
# Trailing Bedrock model version suffix (``-v1:0``, ``-v2:0``, ``-v1``, ``-1:0``).
_VERSION_SUFFIX_RE = re.compile(r"-(?:v\d+(?::\d+)?|\d+:\d+)$")
# Trailing 8-digit release date (``-20250929``) before the version suffix.
_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")

# Limits ($/1M tokens, context / output in tokens) for popular Bedrock models
# not covered by the Vertex MODEL_REGISTRY. Checked against AWS Bedrock
# on-demand pricing (us-east-1).
_ERGO_REASONING = {
    "supported_efforts": ["low", "medium", "high", "xhigh", "max"],
    "mandatory": True,
    "default_effort": "medium",
    "default_enabled": True,
}
_NOVA_REASONING = {
    "supported_efforts": ["low", "medium", "high"],
    "mandatory": False,
    "default_effort": "none",
    "default_enabled": False,
}
KNOWN_MODELS: dict[str, dict] = {
    "anthropic.claude-opus-4-5": {
        "context_length": 200_000, "max_completion_tokens": 64_000,
        "pricing": {"prompt": 5.00, "completion": 25.00, "cache_read": 0.50},
    },
    "anthropic.claude-sonnet-4-5": {
        "context_length": 200_000, "max_completion_tokens": 64_000,
        "pricing": {"prompt": 3.00, "completion": 15.00, "cache_read": 0.30},
    },
    "anthropic.claude-opus-4-1": {
        "context_length": 200_000, "max_completion_tokens": 32_000,
        "pricing": {"prompt": 15.00, "completion": 75.00, "cache_read": 1.50},
    },
    "anthropic.claude-opus-4": {
        "context_length": 200_000, "max_completion_tokens": 32_000,
        "pricing": {"prompt": 15.00, "completion": 75.00, "cache_read": 1.50},
    },
    "anthropic.claude-sonnet-4": {
        "context_length": 200_000, "max_completion_tokens": 64_000,
        "pricing": {"prompt": 3.00, "completion": 15.00, "cache_read": 0.30},
    },
    "anthropic.claude-3-7-sonnet": {
        "context_length": 200_000, "max_completion_tokens": 64_000,
        "pricing": {"prompt": 3.00, "completion": 15.00, "cache_read": 0.30},
    },
    "anthropic.claude-3-5-sonnet": {
        "context_length": 200_000, "max_completion_tokens": 8_192,
        "pricing": {"prompt": 3.00, "completion": 15.00, "cache_read": 0.30},
    },
    "anthropic.claude-3-5-haiku": {
        "context_length": 200_000, "max_completion_tokens": 8_192,
        "pricing": {"prompt": 0.80, "completion": 4.00, "cache_read": 0.08},
    },
    "amazon.ergo-1.0": {
        "context_length": 1_000_000, "max_completion_tokens": 131_072,
        "pricing": {"prompt": 1.00, "completion": 3.00, "cache_read": 0.03},
        "reasoning": _ERGO_REASONING,
    },
    # Moonshot AI Kimi K3.1 Pro - Highspeed (checked against AWS Bedrock
    # docs 2026-12-03): Global CRIS $4/$20 ($0.20 cache read); US/IN CRIS
    # +10% ($4.40/$22/$0.22). 1M context, natively multimodal.
    "moonshotai.kimi-k3.1": {
        "context_length": 1_048_576, "max_completion_tokens": 131_072,
        "pricing": {"prompt": 4.00, "completion": 20.00, "cache_read": 0.20},
        "regional_pricing": {"prompt": 4.40, "completion": 22.00, "cache_read": 0.22},
        "vision": True,
    },
    "amazon.nova-premier": {
        "context_length": 1_000_000, "max_completion_tokens": 32_000,
        "pricing": {"prompt": 2.50, "completion": 12.50},
    },
    "amazon.nova-2-lite": {
        "context_length": 1_000_000, "max_completion_tokens": 64_000,
        "pricing": {"prompt": 0.30, "completion": 2.50},
        "reasoning": _NOVA_REASONING,
    },
    "amazon.nova-pro": {
        "context_length": 300_000, "max_completion_tokens": 10_000,
        "pricing": {"prompt": 0.80, "completion": 3.20, "cache_read": 0.20},
    },
    "amazon.nova-lite": {
        "context_length": 300_000, "max_completion_tokens": 10_000,
        "pricing": {"prompt": 0.06, "completion": 0.24, "cache_read": 0.015},
    },
    "amazon.nova-micro": {
        "context_length": 128_000, "max_completion_tokens": 10_000,
        "pricing": {"prompt": 0.035, "completion": 0.14, "cache_read": 0.00875},
    },
    "deepseek.r1": {
        "context_length": 128_000, "max_completion_tokens": 32_768,
        "pricing": {"prompt": 1.35, "completion": 5.40},
    },
    "deepseek.v3": {
        "context_length": 128_000, "max_completion_tokens": 32_768,
        "pricing": {"prompt": 0.58, "completion": 1.68},
    },
    "meta.llama3-3-70b-instruct": {
        "context_length": 128_000, "max_completion_tokens": 8_192,
        "pricing": {"prompt": 0.72, "completion": 0.72},
    },
    "openai.gpt-oss-120b": {
        "context_length": 128_000, "max_completion_tokens": 32_768,
        "pricing": {"prompt": 0.15, "completion": 0.60},
    },
    "openai.gpt-oss-20b": {
        "context_length": 128_000, "max_completion_tokens": 32_768,
        "pricing": {"prompt": 0.07, "completion": 0.30},
    },
}

_SUGGESTIONS_LIMIT = 4


def _geo_label(wire_id: str) -> str | None:
    """Human-readable routing scope for a geo-prefixed profile id, or None."""
    match = _GEO_PREFIX_RE.match(wire_id.strip())
    return _GEO_LABELS.get(match.group(1)) if match else None


def canonical_bedrock_model_id(wire_id: str) -> str:
    """Strip a foundation-model ARN prefix and/or geo inference-profile
    prefix (``us.`` / ``global.`` / ``eu.``)."""
    stripped = wire_id.strip()
    if "foundation-model/" in stripped:
        stripped = _foundation_model_id_from_arn(stripped) or stripped
    return _GEO_PREFIX_RE.sub("", stripped)


def family_of(wire_id: str) -> str:
    """Reduce a Bedrock id to its undated, unversioned family key.

    ``us.anthropic.claude-sonnet-4-5-20250929-v1:0`` ->
    ``anthropic.claude-sonnet-4-5``.
    """
    base = canonical_bedrock_model_id(wire_id)
    base = _VERSION_SUFFIX_RE.sub("", base)
    return _DATE_SUFFIX_RE.sub("", base)


def _foundation_model_id_from_arn(arn: str) -> str:
    """Extract ``anthropic.claude-...`` from a foundation-model ARN."""
    if not isinstance(arn, str):
        return ""
    marker = "foundation-model/"
    idx = arn.find(marker)
    return arn[idx + len(marker):].strip() if idx != -1 else ""


def known_pricing_for_wire_id(wire_id: str) -> dict | None:
    """Static fallback pricing ($/1M tokens) from :data:`KNOWN_MODELS` for
    ``wire_id``, honoring ``regional_pricing`` on non-global geo-prefixed
    cross-region inference profiles when present."""
    known = KNOWN_MODELS.get(family_of(wire_id))
    if known is None:
        return None
    geo_match = _GEO_PREFIX_RE.match(wire_id.strip())
    if geo_match and geo_match.group(1) != "global" and known.get("regional_pricing"):
        return dict(known["regional_pricing"])
    return dict(known["pricing"]) if known.get("pricing") else None


def _lookup_known_metadata(wire_id: str) -> dict | None:
    """Match ``wire_id`` against ``MODEL_REGISTRY`` (Anthropic Claude) or
    :data:`KNOWN_MODELS`. Returns a partial metadata dict when matched, else
    None."""
    from chat.llm.config import reasoning_from_registry_entry, registry_entry_for_wire_id
    from db.llm_pricing import static_pricing_snapshot

    canonical = canonical_bedrock_model_id(wire_id)
    if canonical.startswith("anthropic."):
        claude_wire = _VERSION_SUFFIX_RE.sub("", canonical.removeprefix("anthropic."))
        match = registry_entry_for_wire_id("anthropic", claude_wire)
        if match is not None:
            registry_id, registry = match
            reasoning = reasoning_from_registry_entry(registry)
            return {
                "registry_id": registry_id,
                "context_length": registry.get("max_input_tokens"),
                "max_completion_tokens": registry.get("max_output_tokens"),
                "pricing": static_pricing_snapshot("anthropic", registry_id),
                "reasoning": reasoning,
                "vision": True,
                "detail_tag": "thinking" if reasoning else None,
            }

    known = KNOWN_MODELS.get(family_of(wire_id))
    if known is None:
        return None
    reasoning = dict(known["reasoning"]) if known.get("reasoning") else None
    return {
        "context_length": known.get("context_length"),
        "max_completion_tokens": known.get("max_completion_tokens"),
        "pricing": known_pricing_for_wire_id(wire_id),
        "reasoning": reasoning,
        "vision": bool(known.get("vision", False)),
        "detail_tag": "reasoning" if reasoning else None,
    }


def fallback_snapshot(wire_id: str) -> dict:
    """Metadata snapshot for a Bedrock wire id not found in the cached catalog
    (e.g. a custom id or ARN), populated from ``MODEL_REGISTRY`` /
    :data:`KNOWN_MODELS`."""
    meta = _lookup_known_metadata(wire_id)
    if meta is None:
        return {}
    snapshot: dict = {
        "context_length": meta["context_length"],
        "max_completion_tokens": meta["max_completion_tokens"],
        "pricing": dict(meta["pricing"]) if meta["pricing"] is not None else None,
    }
    if isinstance(meta.get("reasoning"), dict):
        snapshot["reasoning"] = dict(meta["reasoning"])
    return snapshot


def _enrich_metadata(
    wire_id: str,
    name: str,
    *,
    input_modalities: list[str] | None,
    detail_bits: list[str],
    metadata_id: str | None = None,
    pricing_index: dict | None = None,
) -> dict:
    """Build one OpenRouter-shaped catalog row enriched from live AWS pricing
    (:mod:`chat.llm.bedrock_pricing`), ``MODEL_REGISTRY`` (for Claude models),
    and :data:`KNOWN_MODELS`.

    When ``wire_id`` itself does not match (for example a custom application
    inference profile ARN/id), falls back to ``metadata_id`` (the profile's
    underlying foundation model id). Live AWS pricing wins over static
    fallback pricing when present so region and Global-vs-regional CRIS rates
    are reflected accurately.
    """
    from chat.llm.bedrock_pricing import lookup_pricing

    capabilities = ["tools"]
    if input_modalities and "IMAGE" in input_modalities:
        capabilities.append("vision")

    bits = list(detail_bits)
    entry: dict = {
        "id": wire_id,
        "name": name or wire_id,
        "context_length": None,
        "max_completion_tokens": None,
        "pricing": None,
        "reasoning": None,
        "detail": "",
        "capabilities": capabilities,
    }

    meta = _lookup_known_metadata(wire_id)
    if meta is None and metadata_id:
        meta = _lookup_known_metadata(metadata_id)

    if meta is not None:
        if meta.get("registry_id"):
            entry["registry_id"] = meta["registry_id"]
        entry["context_length"] = meta["context_length"]
        entry["max_completion_tokens"] = meta["max_completion_tokens"]
        if meta["pricing"] is not None:
            entry["pricing"] = dict(meta["pricing"])
        if meta["reasoning"] is not None:
            entry["reasoning"] = dict(meta["reasoning"])
        if meta["vision"] and "vision" not in capabilities:
            capabilities.append("vision")
        if meta["detail_tag"]:
            bits.append(meta["detail_tag"])

    dynamic_pricing = lookup_pricing(
        pricing_index, wire_id, model_name=name, metadata_id=metadata_id,
    )
    if dynamic_pricing is not None:
        entry["pricing"] = dynamic_pricing

    entry["detail"] = " · ".join(b for b in bits if b)
    return entry


def _re_enrich_cached_entry(
    entry: dict, *, pricing_index: dict | None = None,
) -> dict:
    """Overlay cached AWS pricing plus current ``MODEL_REGISTRY`` /
    :data:`KNOWN_MODELS` metadata onto a cached catalog row so newly fetched
    prices, newly added model families, or static price updates take effect
    immediately without waiting for the 24h cache TTL."""
    from chat.llm.bedrock_pricing import lookup_pricing

    meta = _lookup_known_metadata(entry["id"])
    dynamic_pricing = lookup_pricing(
        pricing_index, entry["id"], model_name=entry.get("name", ""),
    )
    if meta is None and dynamic_pricing is None:
        return entry
    updated = dict(entry)
    if meta is not None:
        if meta.get("registry_id"):
            updated["registry_id"] = meta["registry_id"]
        if meta["context_length"] is not None:
            updated["context_length"] = meta["context_length"]
        if meta["max_completion_tokens"] is not None:
            updated["max_completion_tokens"] = meta["max_completion_tokens"]
        if meta["pricing"] is not None:
            updated["pricing"] = dict(meta["pricing"])
        if meta["reasoning"] is not None:
            updated["reasoning"] = dict(meta["reasoning"])
        if meta["vision"]:
            caps = list(updated.get("capabilities") or [])
            if "vision" not in caps:
                caps.append("vision")
            updated["capabilities"] = caps
        tag = meta["detail_tag"]
        if tag:
            bits = [b for b in (updated.get("detail") or "").split(" · ") if b]
            if tag not in bits:
                bits.append(tag)
            updated["detail"] = " · ".join(bits)
    if dynamic_pricing is not None:
        updated["pricing"] = dynamic_pricing
    return updated


def _is_chat_foundation_model(summary: dict) -> bool:
    """True when a foundation model supports streaming text chat."""
    if not isinstance(summary, dict):
        return False
    if not isinstance(summary.get("modelId"), str) or not summary["modelId"].strip():
        return False
    lifecycle = summary.get("modelLifecycle")
    if isinstance(lifecycle, dict):
        status = str(lifecycle.get("status") or "").upper()
        if status and status not in ("ACTIVE",):
            return False
    if summary.get("responseStreamingSupported") is False:
        return False
    inputs = summary.get("inputModalities")
    if isinstance(inputs, list) and inputs and "TEXT" not in inputs:
        return False
    outputs = summary.get("outputModalities")
    if isinstance(outputs, list) and outputs and "TEXT" not in outputs:
        return False
    return True


def _fetch_foundation_models(
    region: str, headers: dict[str, str], project_id: str | None = None,
) -> list[dict]:
    query: dict[str, str] = {"byOutputModality": "TEXT"}
    if project_id:
        query["projectIdentifier"] = project_id
    url = f"https://bedrock.{region}.amazonaws.com/foundation-models?{urllib.parse.urlencode(query)}"
    payload = get_json(url, headers, label="Amazon Bedrock")
    summaries = payload.get("modelSummaries") if isinstance(payload, dict) else None
    if not isinstance(summaries, list):
        raise CatalogError("Unexpected Bedrock foundation-models response shape")
    return summaries


def _fetch_inference_profiles(
    region: str, headers: dict[str, str], project_id: str | None = None,
) -> list[dict]:
    base_url = f"https://bedrock.{region}.amazonaws.com/inference-profiles"
    profiles: list[dict] = []
    next_token: str | None = None
    for _ in range(MAX_PAGES):
        query: dict = {"maxResults": PAGE_SIZE}
        if next_token:
            query["nextToken"] = next_token
        if project_id:
            query["projectIdentifier"] = project_id
        url = f"{base_url}?{urllib.parse.urlencode(query)}"
        payload = get_json(url, headers, label="Amazon Bedrock")
        summaries = payload.get("inferenceProfileSummaries") if isinstance(payload, dict) else None
        if not isinstance(summaries, list):
            raise CatalogError("Unexpected Bedrock inference-profiles response shape")
        profiles.extend(summaries)
        token = payload.get("nextToken")
        if not isinstance(token, str) or not token:
            break
        next_token = token
    return profiles


def fetch_catalog(
    api_key: str,
    region: str = DEFAULT_BEDROCK_REGION,
    project_id: str | None = None,
    *,
    pricing_index: dict | None = None,
) -> list[dict]:
    """Download and normalize callable Bedrock chat models for ``region``."""
    from chat.llm.bedrock_pricing import read_cached_region_pricing

    if not api_key:
        raise CatalogError("No API key saved yet.")
    clean_region = normalize_aws_region(region)
    if clean_region is None:
        raise CatalogError(f"Invalid AWS region: {region!r}")
    clean_project = normalize_bedrock_project_id(project_id) if project_id else None
    if pricing_index is None:
        pricing_index = read_cached_region_pricing(clean_region)

    headers = {"Authorization": f"Bearer {api_key}"}
    fm_error: CatalogError | None = None
    ip_error: CatalogError | None = None
    fm_summaries: list[dict] = []
    ip_summaries: list[dict] = []

    try:
        fm_summaries = _fetch_foundation_models(clean_region, headers, clean_project)
    except CatalogError as exc:
        fm_error = exc

    try:
        ip_summaries = _fetch_inference_profiles(clean_region, headers, clean_project)
    except CatalogError as exc:
        ip_error = exc

    if fm_error is not None and ip_error is not None:
        raise fm_error

    fm_by_id: dict[str, dict] = {}
    for summary in fm_summaries:
        if isinstance(summary, dict) and isinstance(summary.get("modelId"), str):
            fm_by_id[summary["modelId"].strip()] = summary

    models: list[dict] = []
    seen: set[str] = set()

    # 1. Active inference profiles first (required for most modern Bedrock models)
    for profile in ip_summaries:
        if not isinstance(profile, dict):
            continue
        status = str(profile.get("status") or "").upper()
        if status and status != "ACTIVE":
            continue
        profile_id = profile.get("inferenceProfileId")
        if not isinstance(profile_id, str) or not profile_id.strip():
            continue
        profile_id = profile_id.strip()
        if profile_id in seen:
            continue

        underlying_id = ""
        for model_ref in profile.get("models") or []:
            if isinstance(model_ref, dict):
                underlying_id = _foundation_model_id_from_arn(model_ref.get("modelArn", ""))
                if underlying_id:
                    break
        underlying = fm_by_id.get(underlying_id) if underlying_id else None
        if underlying is not None and not _is_chat_foundation_model(underlying):
            continue

        seen.add(profile_id)
        profile_type = str(profile.get("type") or "").upper()
        underlying_name = (
            str(underlying.get("modelName") or "").strip() if underlying else ""
        )
        # System-defined cross-region profiles carry a verbose AWS label like
        # "Global Moonshot AI Kimi K3.1"; default to the underlying foundation
        # model's clean modelName ("Kimi K3.1") when available, while keeping
        # custom APPLICATION profile names (and falling back when
        # /foundation-models was inaccessible).
        if profile_type != "APPLICATION" and underlying_name:
            name = underlying_name
        else:
            name = (profile.get("inferenceProfileName") or "").strip() or profile_id
        geo = _geo_label(profile_id)
        detail_bits = [f"{geo} inference profile" if geo else "inference profile"]
        if underlying and underlying.get("providerName"):
            detail_bits.append(str(underlying["providerName"]))
        models.append(_enrich_metadata(
            profile_id,
            name,
            input_modalities=(underlying or {}).get("inputModalities"),
            detail_bits=detail_bits,
            metadata_id=underlying_id or None,
            pricing_index=pricing_index,
        ))

    # 2. Directly callable ON_DEMAND foundation models
    for summary in fm_summaries:
        if not _is_chat_foundation_model(summary):
            continue
        inference_types = summary.get("inferenceTypesSupported")
        if isinstance(inference_types, list) and "ON_DEMAND" not in inference_types:
            continue
        model_id = summary["modelId"].strip()
        if model_id in seen:
            continue
        seen.add(model_id)
        provider_name = str(summary.get("providerName") or "").strip()
        model_name = str(summary.get("modelName") or "").strip()
        display = model_name or model_id
        detail_bits = [provider_name] if provider_name else []
        models.append(_enrich_metadata(
            model_id,
            display,
            input_modalities=summary.get("inputModalities"),
            detail_bits=detail_bits,
            pricing_index=pricing_index,
        ))

    if not models:
        raise CatalogError("Bedrock returned no callable chat models for this region")

    known_order = {family: idx for idx, family in enumerate(KNOWN_MODELS)}

    def _sort_key(model: dict):
        wire = model["id"]
        has_registry = "registry_id" in model
        fam = family_of(wire)
        is_known = fam in known_order
        is_profile = bool(_GEO_PREFIX_RE.match(wire))
        return (
            not has_registry,
            not is_known,
            not is_profile,
            known_order.get(fam, 0),
            wire,
        )

    models.sort(key=_sort_key)
    return models


# ---------------------------------------------------------------------------
# Per-region cache (stored inside BEDROCK_CATALOG_FILE)
# ---------------------------------------------------------------------------

def _read_regions_cache() -> dict[str, dict]:
    from chat.llm.bedrock_pricing import read_cached_region_pricing

    try:
        with open(BEDROCK_CATALOG_FILE, "r") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError):
        logger.warning("Unreadable Amazon Bedrock catalog cache: %s", BEDROCK_CATALOG_FILE)
        return {}
    raw_regions = data.get("regions") if isinstance(data, dict) else None
    if not isinstance(raw_regions, dict):
        return {}
    cleaned: dict[str, dict] = {}
    for region, bucket in raw_regions.items():
        if not isinstance(bucket, dict):
            continue
        fetched_at = bucket.get("fetched_at")
        raw_models = bucket.get("models")
        if not isinstance(fetched_at, (int, float)) or not isinstance(raw_models, list):
            continue
        region_name = region.split(":", 1)[0] if isinstance(region, str) else DEFAULT_BEDROCK_REGION
        pricing_index = read_cached_region_pricing(region_name)
        models = [
            _re_enrich_cached_entry(m, pricing_index=pricing_index)
            for m in (validate_cached_entry(x) for x in raw_models)
            if m
        ]
        cleaned[region] = {"fetched_at": float(fetched_at), "models": models}
    return cleaned


def get_catalog(
    api_key: str | None,
    region: str = DEFAULT_BEDROCK_REGION,
    refresh: bool = False,
    project_id: str | None = None,
) -> dict:
    """``{"models", "fetched_at", "stale", "error"}`` for ``region`` (and optional
    ``project_id``) (blocking)."""
    from chat.llm.bedrock_pricing import get_region_pricing

    clean_region = normalize_aws_region(region) or DEFAULT_BEDROCK_REGION
    clean_project = normalize_bedrock_project_id(project_id) if project_id else None
    cache_key = f"{clean_region}:{clean_project}" if clean_project else clean_region
    regions = _read_regions_cache()
    cached = regions.get(cache_key)
    fresh = (
        cached is not None
        and (time.time() - cached["fetched_at"]) < CATALOG_TTL_SECONDS
    )
    if fresh and not refresh:
        return {**cached, "stale": False, "error": None}
    try:
        pricing_index = get_region_pricing(clean_region, refresh=refresh) if api_key else None
        models = fetch_catalog(
            api_key or "",
            region=clean_region,
            project_id=clean_project,
            pricing_index=pricing_index,
        )
    except CatalogError as exc:
        error = str(exc) or exc.__class__.__name__
        logger.warning("Amazon Bedrock catalog fetch failed (%s): %s", cache_key, error)
        if cached is None:
            return {"fetched_at": None, "models": [], "stale": True, "error": error}
        return {**cached, "stale": True, "error": error}
    bucket = {"fetched_at": time.time(), "models": models}
    regions[cache_key] = bucket
    try:
        write_cache(BEDROCK_CATALOG_FILE, {"regions": regions})
    except OSError:
        logger.warning("Failed to write Amazon Bedrock catalog cache", exc_info=True)
    return {**bucket, "stale": False, "error": None}


def suggested_wire_ids(models: list[dict]) -> list[str]:
    """Quick-setup picks for a new Bedrock instance: up to four well-known
    models (registry-matched non-deprecated Claude models first, then
    :data:`KNOWN_MODELS`), deduplicated by underlying model family so we
    never add both ``us.`` and ``global.`` for the same model."""
    from chat.llm.config import MODEL_REGISTRY

    picked: list[str] = []
    seen_families: set[str] = set()
    for model in models:
        registry_id = model.get("registry_id")
        if registry_id and MODEL_REGISTRY.get(registry_id, {}).get("deprecated"):
            continue
        fam = family_of(model["id"])
        if not registry_id and fam not in KNOWN_MODELS:
            continue
        if fam in seen_families:
            continue
        seen_families.add(fam)
        picked.append(model["id"])
        if len(picked) >= _SUGGESTIONS_LIMIT:
            break
    return picked
