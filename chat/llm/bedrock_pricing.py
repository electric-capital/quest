"""Dynamic Amazon Bedrock pricing fetched from the public AWS Price List Bulk API.

Amazon Bedrock's control-plane catalog endpoints (``/foundation-models`` and
``/inference-profiles``) return no pricing metadata. AWS instead publishes
public, unauthenticated per-region JSON offer files under the AWS Price List
Bulk API:

    https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/{service}/current/{region}/index.json

Bedrock SKUs are split across three service codes:

- ``AmazonBedrock`` -- first-party Amazon models (Nova, Ergo) and direct
  third-party models (Moonshot AI Kimi, DeepSeek, Meta Llama, Mistral, Qwen,
  Google Gemma, Nvidia Nemotron, OpenAI GPT-OSS, Minimax, Z AI GLM, xAI Grok).
- ``AmazonBedrockFoundationModels`` -- AWS Marketplace-billed models
  (Anthropic Claude, OpenAI GPT-5/6, Cohere Command, AI21 Jamba, Writer).
- ``AmazonBedrockService`` -- supplemental Bedrock service SKUs (e.g. select
  cross-region / Mantle SKUs).

This module downloads those offer files (best-effort across service codes,
parallelized per region), filters them to standard on-demand text inference
token SKUs (excluding batch, flex, priority, ultrafast, provisioned,
long-context, latency-optimized, cache-write, customization, and non-text
modalities), normalizes prices to USD per 1M tokens separated by ``global``
vs ``regional`` routing scope, and persists a compact per-region index
(~35 KB per region) to :data:`BEDROCK_PRICING_FILE`
(``data/bedrock_pricing.json``) with a 24-hour TTL and stale-on-failure
degradation.

Read-only lookups (:func:`lookup_cached_pricing`) never touch the network and
use an mtime-checked in-memory cache so ``db/llm_pricing.py`` can consult the
table cheaply on every analytics query. Uses only the Python standard library
so the ``db`` layer stays free of provider-SDK imports.
"""

from __future__ import annotations

import concurrent.futures
import gzip
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict

from chat.llm.catalog_cache import CATALOG_TTL_SECONDS, write_cache
from config.inference_providers import (
    BEDROCK_KIND,
    DEFAULT_BEDROCK_REGION,
    normalize_aws_region,
)
from config.paths import BEDROCK_PRICING_FILE

logger = logging.getLogger(__name__)

# AWS Price List Bulk API service codes that carry Amazon Bedrock token SKUs.
SERVICE_CODES: tuple[str, ...] = (
    "AmazonBedrock",
    "AmazonBedrockFoundationModels",
    "AmazonBedrockService",
)
PRICE_LIST_URL_TEMPLATE = (
    "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/{service}/current/{region}/index.json"
)
PRICING_TTL_SECONDS = CATALOG_TTL_SECONDS
FETCH_TIMEOUT_SECONDS = 25

# Non-standard, non-chat, or non-base-tier SKU markers to skip when indexing
# standard on-demand text token prices.
_SKIP_RE = re.compile(
    r"(?:^|[\s_\-:|/()])("
    r"batch|flex|priority|ultrafast|provisioned|customization|custom[\s_-]?model|training"
    r"|latency[\s_-]?optimized|long[\s_-]?ctx|long[\s_-]?context|longcontext"
    r"|cache[\s_-]?write|cachewrite"
    r"|image|video|audio|speech|embedding|rerank|optimi[sz]eprompt"
    r"|100k|200k|>\s*200|1m[\s_-]?context"
    r")(?:$|[\s_\-:|/()])",
    re.IGNORECASE,
)

# Match an embedded Bedrock wire model id inside AWS ``usagetype`` values, e.g.:
#   USE1-moonshotai.kimi-k3-mantle-input-tokens-global-standard -> moonshotai.kimi-k3
#   USE1-amazon.ergo-1.0-mantle-output-tokens-standard -> amazon.ergo-1.0
#   USE1-deepseek.v3.2-input-tokens -> deepseek.v3.2
# Requiring a letter right after the dot excludes display prefixes like
# ``Nova2.0Lite`` or ``Claude2.0``.
_WIRE_ID_RE = re.compile(
    r"^[A-Z0-9]+-([a-z][a-z0-9]*\.[a-z][a-z0-9._-]*?)"
    r"(?:-mantle)?-(?:text-)?(?:input|output|cache[-_]read|cached[-_]input)[-_]tokens?",
    re.IGNORECASE,
)

_GLOBAL_TOKEN_RE = re.compile(r"(?:^|[\s_\-:|,])global(?:$|[\s_\-:|,])", re.IGNORECASE)
_GEO_PREFIX_RE = re.compile(r"^(global|us-gov|us|eu|apac|jp|au|ca|uk|in)\.", re.IGNORECASE)
_BEDROCK_WIRE_ID_RE = re.compile(
    r"^(?:arn:aws(?:-[a-z]+)*:bedrock:|"
    r"(?:(?:global|us-gov|us|eu|apac|jp|au|ca|uk|in)\.)?[a-z][a-z0-9]*\.[a-z])",
    re.IGNORECASE,
)
_VERSION_SUFFIX_RE = re.compile(r"-(?:v\d+(?::\d+)?|\d+:\d+)$", re.IGNORECASE)
_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")
_VARIANT_SUFFIX_RE = re.compile(r"-(?:instruct|it|chat)$", re.IGNORECASE)
_POINT_ZERO_RE = re.compile(r"(\d+)\.0(?=\b|[^0-9])")

# In-process stat-keyed cache of BEDROCK_PRICING_FILE so read-path callers
# (db/llm_pricing.py) avoid re-parsing JSON on every row.
_DISK_CACHE_KEY: tuple[str, int, int, int] | None = None
_DISK_CACHE_REGIONS: dict[str, dict] = {}


def _empty_index() -> dict:
    return {"by_wire": {}, "by_name": {}}


def _norm_key(text: str, *, drop_point_zero: bool = False) -> str:
    """Normalize a model name or slug for collision-free matching.

    Replaces ``+`` with ``plus`` before stripping punctuation so names like
    ``Command R+`` stay distinct from ``Command R`` and match wire ids like
    ``cohere.command-r-plus``.
    """
    cleaned = text.strip().lower().replace("+", "plus")
    if drop_point_zero:
        cleaned = _POINT_ZERO_RE.sub(r"\1", cleaned)
    return re.sub(r"[^a-z0-9]+", "", cleaned)


def _unit_multiplier(unit: str) -> float | None:
    """Factor turning one AWS Price List dimension unit into $/1M tokens."""
    normalized = unit.strip().lower()
    if normalized in ("1k tokens", "1000 tokens"):
        return 1000.0
    if normalized in ("1m tokens", "1000000 tokens"):
        return 1.0
    if normalized == "tokens":
        return 1_000_000.0
    return None


def _classify_token_kind(inference_type: str, usage_type: str, description: str) -> str | None:
    """Classify a token SKU as ``cache_read``, ``prompt``, or ``completion``."""
    # Check cache read first: "Prompt cache read input tokens" also mentions "input".
    for text in (inference_type, usage_type, description):
        low = text.lower()
        if any(
            marker in low
            for marker in (
                "cache read", "cache-read", "cache_read", "cacheread",
                "cached_input", "cached-input", "cached input",
            )
        ):
            return "cache_read"
    for text in (inference_type, usage_type, description):
        low = text.lower()
        if any(
            marker in low
            for marker in ("input token", "input-token", "input_token", "inputtoken", "prompt token")
        ):
            return "prompt"
        if any(
            marker in low
            for marker in ("output token", "output-token", "output_token", "outputtoken", "response token")
        ):
            return "completion"
    return None


def _extract_token_price(sku_terms: dict) -> tuple[float, str] | None:
    """Return ``(usd_per_million, description)`` for the first token dimension."""
    if not isinstance(sku_terms, dict):
        return None
    for term in sku_terms.values():
        if not isinstance(term, dict):
            continue
        dimensions = term.get("priceDimensions")
        if not isinstance(dimensions, dict):
            continue
        for dim in dimensions.values():
            if not isinstance(dim, dict):
                continue
            mult = _unit_multiplier(str(dim.get("unit") or ""))
            if mult is None:
                continue
            price_per_unit = dim.get("pricePerUnit")
            if not isinstance(price_per_unit, dict):
                continue
            raw_usd = price_per_unit.get("USD")
            if raw_usd is None:
                continue
            try:
                val = float(raw_usd)
            except (TypeError, ValueError):
                continue
            if val < 0:
                continue
            return round(val * mult, 6), str(dim.get("description") or "")
    return None


def _normalize_scope_rates(raw_scopes) -> dict[str, dict]:
    """Validate and keep only complete ``{prompt, completion, cache_read?}`` scopes."""
    if not isinstance(raw_scopes, dict):
        return {}
    cleaned: dict[str, dict] = {}
    for scope in ("global", "regional"):
        rates = raw_scopes.get(scope)
        if not isinstance(rates, dict):
            continue
        prompt = rates.get("prompt")
        completion = rates.get("completion")
        if (
            isinstance(prompt, bool) or not isinstance(prompt, (int, float)) or prompt < 0
            or isinstance(completion, bool) or not isinstance(completion, (int, float)) or completion < 0
        ):
            continue
        entry: dict[str, float] = {
            "prompt": float(prompt),
            "completion": float(completion),
        }
        cache_read = rates.get("cache_read")
        if not isinstance(cache_read, bool) and isinstance(cache_read, (int, float)) and cache_read >= 0:
            entry["cache_read"] = float(cache_read)
        cleaned[scope] = entry
    return cleaned


def parse_price_list_payloads(payloads: list[dict]) -> dict:
    """Distill raw AWS Price List offer JSON payloads into a compact lookup index.

    Returns ``{"by_wire": {wire_family: {scope: rates}}, "by_name": {norm: {scope: rates}}}``.
    """
    by_wire: dict[str, dict[str, dict[str, float]]] = defaultdict(lambda: defaultdict(dict))
    by_name: dict[str, dict[str, dict[str, float]]] = defaultdict(lambda: defaultdict(dict))

    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        products = payload.get("products")
        terms = (payload.get("terms") or {}).get("OnDemand") if isinstance(payload.get("terms"), dict) else None
        if not isinstance(products, dict) or not isinstance(terms, dict):
            continue

        for sku, prod in products.items():
            if not isinstance(prod, dict):
                continue
            attrs = prod.get("attributes")
            if not isinstance(attrs, dict):
                continue

            feat = str(attrs.get("feature") or "")
            if feat and feat.lower() != "on-demand inference":
                continue
            tier = str(attrs.get("service_tier") or "")
            if tier and tier.lower() not in ("standard", "global-standard"):
                continue

            extracted = _extract_token_price(terms.get(sku))
            if extracted is None:
                continue
            price_per_m, desc = extracted

            itype = str(attrs.get("inferenceType") or "")
            utype = str(attrs.get("usagetype") or "")
            model = str(attrs.get("model") or "")
            provider = str(attrs.get("provider") or "")
            servicename = str(attrs.get("servicename") or "")

            blob = f"{feat} | {tier} | {itype} | {utype} | {servicename} | {desc} | {model}"
            if _SKIP_RE.search(blob):
                continue

            kind = _classify_token_kind(itype, utype, desc)
            if kind is None:
                continue

            is_global = (
                tier.lower() == "global-standard"
                or bool(_GLOBAL_TOKEN_RE.search(f"{itype} {utype} {desc}"))
            )
            scope = "global" if is_global else "regional"

            wire_match = _WIRE_ID_RE.match(utype)
            if wire_match:
                wire_key = wire_match.group(1).lower()
                by_wire[wire_key][scope].setdefault(kind, price_per_m)

            if model:
                name_variants = {model}
                if provider:
                    name_variants.add(f"{provider} {model}")
                    if model.lower().startswith(provider.lower() + " "):
                        name_variants.add(model[len(provider) + 1:])
                for variant in name_variants:
                    for drop_zero in (False, True):
                        nk = _norm_key(variant, drop_point_zero=drop_zero)
                        if nk:
                            by_name[nk][scope].setdefault(kind, price_per_m)

    clean_wire = {
        k: cleaned
        for k, scopes in by_wire.items()
        if (cleaned := _normalize_scope_rates(scopes))
    }
    clean_name = {
        k: cleaned
        for k, scopes in by_name.items()
        if (cleaned := _normalize_scope_rates(scopes))
    }
    return {"by_wire": clean_wire, "by_name": clean_name}


def _fetch_service_offer(service: str, region: str) -> dict | None:
    """Download one AWS Price List offer JSON file; None on HTTP/network error."""
    url = PRICE_LIST_URL_TEMPLATE.format(service=service, region=region)
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": "quest/bedrock-pricing",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            raw = response.read()
            headers = getattr(response, "headers", None)
            encoding = headers.get("Content-Encoding", "") if headers else ""
            if "gzip" in str(encoding).lower():
                raw = gzip.decompress(raw)
        data = json.loads(raw.decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError, gzip.BadGzipFile) as exc:
        logger.debug("AWS Price List fetch skipped for %s (%s): %s", service, region, exc)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("products"), dict):
        return None
    return data


def fetch_region_pricing(region: str = DEFAULT_BEDROCK_REGION) -> dict | None:
    """Fetch and parse Bedrock pricing for ``region`` across all AWS Price List
    service codes. Returns ``{"by_wire", "by_name"}`` or None when nothing
    usable could be downloaded."""
    clean_region = normalize_aws_region(region)
    if clean_region is None:
        return None

    payloads: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(SERVICE_CODES)) as pool:
        futures = [
            pool.submit(_fetch_service_offer, service, clean_region)
            for service in SERVICE_CODES
        ]
        for fut in futures:
            payload = fut.result()
            if payload is not None:
                payloads.append(payload)

    if not payloads:
        return None
    index = parse_price_list_payloads(payloads)
    if not index["by_wire"] and not index["by_name"]:
        return None
    return index


# ---------------------------------------------------------------------------
# Per-region cache (stored inside BEDROCK_PRICING_FILE)
# ---------------------------------------------------------------------------

def _validate_region_bucket(bucket) -> dict | None:
    if not isinstance(bucket, dict):
        return None
    fetched_at = bucket.get("fetched_at")
    if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)):
        return None
    raw_wire = bucket.get("by_wire")
    raw_name = bucket.get("by_name")
    if not isinstance(raw_wire, dict) or not isinstance(raw_name, dict):
        return None
    by_wire = {
        k: cleaned
        for k, v in raw_wire.items()
        if isinstance(k, str) and k and (cleaned := _normalize_scope_rates(v))
    }
    by_name = {
        k: cleaned
        for k, v in raw_name.items()
        if isinstance(k, str) and k and (cleaned := _normalize_scope_rates(v))
    }
    return {
        "fetched_at": float(fetched_at),
        "by_wire": by_wire,
        "by_name": by_name,
    }


def _read_regions_cache() -> dict[str, dict]:
    """Read ``BEDROCK_PRICING_FILE`` with an mtime-checked in-process cache."""
    global _DISK_CACHE_KEY, _DISK_CACHE_REGIONS
    path = BEDROCK_PRICING_FILE
    try:
        st = os.stat(path)
    except FileNotFoundError:
        _DISK_CACHE_KEY = None
        _DISK_CACHE_REGIONS = {}
        return {}
    except OSError:
        return {}

    key = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
    if _DISK_CACHE_KEY == key:
        return _DISK_CACHE_REGIONS

    try:
        with open(path, "r") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        logger.warning("Unreadable Amazon Bedrock pricing cache: %s", path)
        return {}
    raw_regions = data.get("regions") if isinstance(data, dict) else None
    if not isinstance(raw_regions, dict):
        return {}
    cleaned: dict[str, dict] = {}
    for region, bucket in raw_regions.items():
        if not isinstance(region, str):
            continue
        validated = _validate_region_bucket(bucket)
        if validated is not None:
            cleaned[region] = validated
    _DISK_CACHE_KEY = key
    _DISK_CACHE_REGIONS = cleaned
    return cleaned


def read_cached_region_pricing(region: str = DEFAULT_BEDROCK_REGION) -> dict | None:
    """Return the cached pricing index ``{"by_wire", "by_name"}`` for ``region``
    without touching the network, or None when not cached."""
    clean_region = normalize_aws_region(region) or DEFAULT_BEDROCK_REGION
    bucket = _read_regions_cache().get(clean_region)
    if bucket is None:
        return None
    return {"by_wire": bucket["by_wire"], "by_name": bucket["by_name"]}


def get_region_pricing(
    region: str = DEFAULT_BEDROCK_REGION,
    *,
    refresh: bool = False,
) -> dict:
    """Return the Bedrock pricing index ``{"by_wire", "by_name"}`` for ``region``.

    Serves the 24h on-disk cache when fresh (unless ``refresh=True``); on a
    failed download degrades to the stale cache or an empty index and never
    raises.
    """
    clean_region = normalize_aws_region(region) or DEFAULT_BEDROCK_REGION
    regions = dict(_read_regions_cache())
    cached = regions.get(clean_region)
    fresh = (
        cached is not None
        and (time.time() - cached["fetched_at"]) < PRICING_TTL_SECONDS
    )
    if fresh and not refresh:
        return {"by_wire": cached["by_wire"], "by_name": cached["by_name"]}

    fetched = fetch_region_pricing(clean_region)
    if fetched is None:
        if cached is not None:
            logger.warning(
                "Amazon Bedrock pricing refresh failed (%s); keeping stale cache",
                clean_region,
            )
            return {"by_wire": cached["by_wire"], "by_name": cached["by_name"]}
        return _empty_index()

    bucket = {
        "fetched_at": time.time(),
        "by_wire": fetched["by_wire"],
        "by_name": fetched["by_name"],
    }
    regions[clean_region] = bucket
    try:
        write_cache(BEDROCK_PRICING_FILE, {"regions": regions})
    except OSError:
        logger.warning("Failed to write Amazon Bedrock pricing cache", exc_info=True)
    return fetched


# ---------------------------------------------------------------------------
# Wire-id / model-name lookup against a pricing index
# ---------------------------------------------------------------------------

def is_bedrock_wire_id(wire_id: str) -> bool:
    """True when ``wire_id`` has the shape of an Amazon Bedrock model id,
    inference profile id, or Bedrock ARN (excludes OpenRouter/Fireworks
    ``vendor/model`` slugs and OpenAI/local ids like ``gpt-4.1``)."""
    if not isinstance(wire_id, str):
        return False
    stripped = wire_id.strip()
    if not stripped:
        return False
    if "/" in stripped and not stripped.lower().startswith("arn:aws"):
        return False
    return bool(_BEDROCK_WIRE_ID_RE.match(stripped))


def _unwrap_arn(wire_id: str) -> str:
    stripped = wire_id.strip()
    marker = "foundation-model/"
    idx = stripped.find(marker)
    return stripped[idx + len(marker):].strip() if idx != -1 else stripped


def _lookup_one(index: dict, wire_id: str, model_name: str, is_global: bool) -> dict | None:
    by_wire = index.get("by_wire") or {}
    by_name = index.get("by_name") or {}
    if not by_wire and not by_name:
        return None

    unwrapped = _unwrap_arn(wire_id)
    base = _GEO_PREFIX_RE.sub("", unwrapped)
    no_ver = _VERSION_SUFFIX_RE.sub("", base).lower()
    fam = _DATE_SUFFIX_RE.sub("", no_ver).lower()

    # Candidate keys for by_wire (exact wire family first, then with release date)
    wire_keys = [fam]
    if no_ver != fam:
        wire_keys.append(no_ver)

    # Candidate strings for by_name (clean model_name first, then wire-id slugs)
    name_candidates: list[str] = []
    if model_name:
        name_candidates.append(model_name)
    if "." in fam:
        vendor, _, model_part = fam.partition(".")
        stripped_variant = _VARIANT_SUFFIX_RE.sub("", model_part)
        name_candidates.append(model_part)
        if stripped_variant != model_part:
            name_candidates.append(stripped_variant)
        name_candidates.append(f"{vendor} {model_part}")
        if stripped_variant != model_part:
            name_candidates.append(f"{vendor} {stripped_variant}")
    name_candidates.append(fam)

    name_keys: list[str] = []
    seen_nk: set[str] = set()
    for cand in name_candidates:
        for drop_zero in (False, True):
            nk = _norm_key(cand, drop_point_zero=drop_zero)
            if nk and nk not in seen_nk:
                seen_nk.add(nk)
                name_keys.append(nk)

    # Prefer exact routing scope across both tables before falling back to the
    # alternate scope (e.g. Global Claude Haiku 4.5 lives in by_name while
    # by_wire only carries its regional Mantle SKU).
    scopes = ("global", "regional") if is_global else ("regional", "global")
    for scope in scopes:
        for wk in wire_keys:
            rates = (by_wire.get(wk) or {}).get(scope)
            if rates is not None:
                return dict(rates)
        for nk in name_keys:
            rates = (by_name.get(nk) or {}).get(scope)
            if rates is not None:
                return dict(rates)
    return None


def lookup_pricing(
    index: dict | None,
    wire_id: str,
    *,
    model_name: str = "",
    metadata_id: str | None = None,
) -> dict | None:
    """Resolve ``{prompt, completion, cache_read?}`` ($/1M tokens) for ``wire_id``
    from ``index``.

    When ``wire_id`` is an opaque application inference profile ARN/id, falls
    back to ``metadata_id`` (its underlying foundation model id) while keeping
    the profile's own routing scope.
    """
    if not index or not isinstance(wire_id, str) or not wire_id.strip():
        return None
    is_global = wire_id.strip().lower().startswith("global.")
    hit = _lookup_one(index, wire_id, model_name, is_global)
    if hit is not None:
        return hit
    if metadata_id and metadata_id.strip() and metadata_id.strip() != wire_id.strip():
        return _lookup_one(index, metadata_id, model_name, is_global)
    return None


def _preferred_cached_regions(region: str | None) -> list[str]:
    """Ordered list of cached regions to consult for read-only lookups."""
    regions = _read_regions_cache()
    if not regions:
        return []
    ordered: list[str] = []
    if region:
        clean = normalize_aws_region(region)
        if clean and clean in regions:
            ordered.append(clean)
    else:
        try:
            from config.inference_providers import list_instances

            for inst in list_instances():
                if inst.get("kind") == BEDROCK_KIND:
                    r = normalize_aws_region(inst.get("region")) or DEFAULT_BEDROCK_REGION
                    if r in regions and r not in ordered:
                        ordered.append(r)
        except Exception:
            pass
    if DEFAULT_BEDROCK_REGION in regions and DEFAULT_BEDROCK_REGION not in ordered:
        ordered.append(DEFAULT_BEDROCK_REGION)
    for r in sorted(regions):
        if r not in ordered:
            ordered.append(r)
    return ordered


def lookup_cached_pricing(
    wire_id: str,
    *,
    region: str | None = None,
    model_name: str = "",
    metadata_id: str | None = None,
) -> dict | None:
    """Read-only lookup against ``BEDROCK_PRICING_FILE`` (never touches the
    network). Used by ``db/llm_pricing.py`` and cached catalog re-enrichment."""
    regions = _read_regions_cache()
    if not regions:
        return None
    for reg in _preferred_cached_regions(region):
        bucket = regions.get(reg)
        if bucket is None:
            continue
        hit = lookup_pricing(
            bucket, wire_id, model_name=model_name, metadata_id=metadata_id,
        )
        if hit is not None:
            return hit
    return None
