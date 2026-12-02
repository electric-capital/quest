"""Inference-provider configuration: provider instances, per-instance model
lists, the Vertex enabled-model set, and the per-instance API-key store.

Two kinds of inference configuration are surfaced in Settings > Inference
Providers:

- **Vertex AI** (exactly one): credentials come from the environment (a
  service-account key file pointed at by ``GOOGLE_APPLICATION_CREDENTIALS``,
  or gcloud Application Default Credentials) plus ``vertex_project_id`` /
  ``vertex_region`` in ``server_config.json`` / env vars. The panel only
  *displays* what was detected -- it does not edit Vertex credentials. Its
  model catalog is fixed (the ``MODEL_REGISTRY`` in chat/llm/config.py);
  the one piece of admin state is the set of models an admin has DISABLED
  (``vertex.disabled_models``): a disabled model is hidden from the picker
  and never health-checked, but existing conversations keep running on it.

- **Provider instances** (zero or more): each is one configuration of a
  provider kind (:data:`INSTANCE_KINDS`) with an admin-chosen label and its
  own admin-chosen model list. ``anthropic``, ``openai`` and ``gemini``
  instances hold the vendor's own API key and pick models from the
  key-fetched vendor model list (``chat/llm/anthropic_catalog.py``,
  ``chat/llm/openai_catalog.py``, ``chat/llm/gemini_catalog.py``);
  ``openrouter`` instances hold an API key and
  pick models from the OpenRouter catalog (or a typed custom id);
  ``fireworks`` instances hold a Fireworks AI API key and pick models from
  Fireworks' serverless catalog (``chat/llm/fireworks_catalog.py``, fetched
  with that key); ``nearai`` instances hold a NEAR AI Cloud API key and
  pick models from NEAR AI's public, priced model list
  (``chat/llm/nearai_catalog.py``); ``trustedrouter`` instances hold a
  TrustedRouter API key and pick models from TrustedRouter's public, priced
  model list (``chat/llm/trustedrouter_catalog.py``); ``local`` instances point at a self-hosted inference
  server (``base_url`` + ``api_type``, optional key) and pick models from
  what that server reports (``chat/llm/local_catalog.py``). Several
  instances of the same kind can coexist (e.g. a personal and a team
  OpenRouter key with different curated models, or a llama.cpp box and an
  Ollama box).

**Qualified model ids.** Models served by an instance are identified
everywhere (``conversations.model``, ``routines.model``, user defaults, the
health store, analytics rows) by ``<instance_id>:<wire_model_id>``, e.g.
``openrouter:deepseek/deepseek-v4-flash-0731``. Instance ids never contain
``:`` or ``/`` (see :data:`INSTANCE_ID_RE`), while every OpenRouter wire id
contains a ``/`` before any ``:variant`` suffix, so "split on the first colon
and check the left part is an instance id" is unambiguous
(:func:`split_model_id`). Vertex model ids stay bare. The legacy single
OpenRouter configuration (credential file ``openrouter.json``) is instance
:data:`LEGACY_OPENROUTER_INSTANCE_ID`; alembic migration ``b8e4d2a7c1f5``
prefixed the bare ids stored before instances existed, and
``resolve_model`` in chat/llm/config.py still accepts a bare OpenRouter id
as belonging to that instance.

**Storage.** Non-secret configuration lives in ``DATA_DIR /
"inference_providers.json"`` (:func:`load_inference_config` /
:func:`save_inference_config`, atomic writes, same scheme as
``feature_gates.json``). API keys live in one file per instance under
``DATA_DIR / "inference_credentials" / "<instance_id>.json"`` (mode 0600,
directory 0700, encrypted at rest in the same ``{"encrypted": "qenc1:..."}``
wrapper as the service-credential store -- see config/service_credentials.py;
plaintext files written by local-mode pre-baking are converted by
:func:`encrypt_plaintext_inference_files`). The instance id IS the credential
file stem, which is what lets ``run.py`` pre-bake keys from the parent
directory dev-config.json (``inference_credentials: {"<instance_id>":
{"api_key": ...}}``) and what makes the legacy ``openrouter.json`` file the
``openrouter`` instance without any migration: :func:`load_inference_config`
synthesizes an instance entry for every credential file that has none, of
the key-holding kind the file stem starts with (``fireworks-2.json`` -> a
``fireworks`` instance, ``nearai.json`` -> a ``nearai`` one,
``trustedrouter.json`` -> a ``trustedrouter`` one; anything else
an OpenRouter one), seeded from the
file's optional ``models`` list so a pre-baked instance can come up with
ready-to-pick models.

This module sticks to the Python standard library (mirroring
``config/service_credentials.py``) so it can be imported early and from the
db layer (``db/llm_pricing.py`` reads per-model pricing snapshots from here);
the only non-stdlib touchpoint is a lazy import of ``load_server_config``
inside ``vertex_environment_status()``.
"""

from datetime import datetime, timezone
import copy
import json
import logging
import os
import re
import tempfile
from pathlib import Path

from config.paths import INFERENCE_CREDENTIALS_DIR, INFERENCE_PROVIDERS_FILE
from config.service_credentials import (
    _is_encrypted_file,
    _read_json_object,
    _unwrap_encrypted_file,
    _wrap_encrypted_file,
)

logger = logging.getLogger(__name__)

# Provider-instance kinds an admin can add. ``provider`` is the LLMProvider
# implementation name (chat/llm/config.py get_provider_instance), ``backend``
# the cost-analytics transport label recorded on llm_calls_* rows, ``hint``
# the API-key input placeholder, ``key_required`` whether the instance is
# unusable without a stored key (a self-hosted server usually has none:
# the key is optional and sent as a bearer token only when set),
# ``endpoint`` whether the instance carries its own ``base_url`` +
# ``api_type`` (self-hosted servers) instead of a fixed upstream,
# ``upstream_url`` that fixed upstream's OpenAI-compatible base URL (None
# for endpoint kinds), and ``catalog`` where the admin "Add model"
# typeahead gets its candidates: ``openrouter`` = the shared public
# OpenRouter list (chat/llm/openrouter_catalog.py, no key needed),
# ``fireworks`` = Fireworks' serverless catalog fetched with the instance's
# own key (chat/llm/fireworks_catalog.py), ``nearai`` = NEAR AI Cloud's
# public model list (chat/llm/nearai_catalog.py, no key needed),
# ``trustedrouter`` = TrustedRouter's public model list
# (chat/llm/trustedrouter_catalog.py, no key needed), ``anthropic`` /
# ``openai`` / ``gemini`` = the vendor's own model list fetched with the
# instance's key (chat/llm/anthropic_catalog.py, openai_catalog.py,
# gemini_catalog.py), ``server`` = live discovery against the instance's
# server (chat/llm/local_catalog.py).
#
# The ``anthropic`` and ``gemini`` kinds are the vendors' own APIs reached
# with a plain API key -- the same ``AnthropicProvider`` / ``GeminiProvider``
# code paths (message format, history shape, ``llm_calls_anthropic`` /
# ``llm_calls_gemini`` analytics tables) as the Vertex-served registry
# models, through an API-key client instead of the Vertex one
# (``AnthropicApiProvider`` / ``GeminiApiProvider``). Every other kind runs
# on the ``openrouter`` LLMProvider family -- the OpenAI chat-completions
# message format, history shape and analytics table
# (``llm_calls_openrouter``) -- because OpenAI, Fireworks, NEAR AI and every
# self-hosted server speak that protocol (llama.cpp, vLLM, LM Studio,
# LocalAI, Ollama's ``/v1`` shim...). The transport differs per instance: fixed upstreams and
# the ``openai`` API type go through the openai SDK with the kind's or the
# instance's base URL, the ``ollama`` API type through Ollama's native
# ``/api/chat`` (chat/llm/ollama_provider.py) so the per-request context
# window can be set. ``backend`` tells the kinds apart on analytics rows.
#
# Dict order is display order: the "Add ... configuration" buttons in
# Settings and the provider list of the first-run model setup card.
INSTANCE_KINDS: dict[str, dict] = {
    # Anthropic's own API (https://api.anthropic.com): a Claude API key from
    # console.anthropic.com, sent as ``x-api-key``. Wire ids are the API's
    # model ids / aliases (``claude-sonnet-5``, ``claude-haiku-4-5-20251001``);
    # the catalog (chat/llm/anthropic_catalog.py) is the key-fetched
    # ``GET /v1/models`` list, enriched with the limits, pricing and
    # thinking levels of the matching MODEL_REGISTRY entry.
    "anthropic": {
        "label": "Anthropic",
        "hint": "sk-ant-...",
        "provider": "anthropic",
        "backend": "anthropic",
        "key_required": True,
        "endpoint": False,
        "upstream_url": "https://api.anthropic.com",
        "catalog": "anthropic",
    },
    # OpenAI's own API (https://api.openai.com/v1): an API key from
    # platform.openai.com, sent as a bearer token. Wire ids are OpenAI model
    # ids (``gpt-5``, ``gpt-4.1-mini``, ``o4-mini``); the catalog
    # (chat/llm/openai_catalog.py) is the key-fetched ``GET /v1/models`` list
    # reduced to chat models and enriched from a hand-maintained table.
    "openai": {
        "label": "OpenAI",
        "hint": "sk-...",
        "provider": "openrouter",
        "backend": "openai",
        "key_required": True,
        "endpoint": False,
        "upstream_url": "https://api.openai.com/v1",
        "catalog": "openai",
    },
    # The Gemini Developer API (https://generativelanguage.googleapis.com):
    # a Gemini API key from Google AI Studio, sent as ``x-goog-api-key``.
    # Wire ids are the API's model names without the ``models/`` prefix
    # (``gemini-3.8-flash``); the catalog (chat/llm/gemini_catalog.py) is
    # the key-fetched ``GET /v1beta/models`` list, which publishes real
    # token limits, enriched with the matching registry entry's pricing and
    # thinking levels.
    "gemini": {
        "label": "Google Gemini",
        "hint": "AIza...",
        "provider": "gemini",
        "backend": "gemini",
        "key_required": True,
        "endpoint": False,
        "upstream_url": "https://generativelanguage.googleapis.com",
        "catalog": "gemini",
    },
    # Amazon Bedrock (https://aws.amazon.com/bedrock): foundation models and
    # cross-region inference profiles invoked via Bedrock Runtime's Converse
    # API (``https://bedrock-runtime.<region>.amazonaws.com``), authenticated
    # by an Amazon Bedrock API key (``ABSK...`` long-term key or short-term
    # bearer token, sent as ``Authorization: Bearer <key>``). Each instance
    # targets one AWS region (default ``us-east-1``); wire ids are inference
    # profile ids (``us.anthropic.claude-sonnet-4-5-20250929-v1:0``),
    # on-demand foundation model ids (``amazon.nova-pro-v1:0``), or ARNs.
    "bedrock": {
        "label": "Amazon Bedrock",
        "hint": "ABSK...",
        "provider": "openrouter",
        "backend": "bedrock",
        "key_required": True,
        "endpoint": False,
        "region_required": True,
        "upstream_url": None,
        "catalog": "bedrock",
    },
    "openrouter": {
        "label": "OpenRouter",
        "hint": "sk-or-v1-...",
        "provider": "openrouter",
        "backend": "openrouter",
        "key_required": True,
        "endpoint": False,
        "upstream_url": "https://openrouter.ai/api/v1",
        "catalog": "openrouter",
    },
    # Fireworks AI (https://fireworks.ai): serverless open-weight models
    # behind an OpenAI-compatible API at api.fireworks.ai/inference/v1,
    # authenticated by an API key created in the Fireworks dashboard
    # (Settings > API keys, or ``firectl api-key create``) and sent as a
    # bearer token. Wire ids are Fireworks resource names such as
    # ``accounts/fireworks/models/deepseek-v3p1`` (serverless) or
    # ``accounts/<account>/deployments/<id>`` (a dedicated deployment).
    "fireworks": {
        "label": "Fireworks AI",
        "hint": "fw_...",
        "provider": "openrouter",
        "backend": "fireworks",
        "key_required": True,
        "endpoint": False,
        "upstream_url": "https://api.fireworks.ai/inference/v1",
        "catalog": "fireworks",
    },
    # NEAR AI Cloud (https://cloud.near.ai): hosted frontier and open-weight
    # models (several run in TEEs with attestation) behind an
    # OpenAI-compatible API at cloud-api.near.ai/v1, authenticated by an
    # API key created in the NEAR AI Cloud dashboard (an organization's
    # workspace API keys) and sent as a bearer token. Wire ids are
    # ``<vendor>/<model>`` slugs like OpenRouter's (``deepseek/deepseek-v3.2``,
    # ``anthropic/claude-sonnet-5``). Its model list is public and carries
    # per-token prices, so the catalog module needs no key; the public
    # metadata list also says where each model runs (NEAR's own TEE fleet
    # or a relayed third party), snapshotted as the model's ``tee`` label.
    "nearai": {
        "label": "NEAR AI",
        "hint": "sk-...",
        "provider": "openrouter",
        "backend": "nearai",
        "key_required": True,
        "endpoint": False,
        "upstream_url": "https://cloud-api.near.ai/v1",
        "catalog": "nearai",
    },
    # TrustedRouter (https://trustedrouter.com): an OpenAI-compatible router
    # at api.trustedrouter.com/v1 whose gateway runs attested in Google
    # Confidential Space (verifiable at https://trustedrouter.com/trust),
    # authenticated by an API key (``sk-tr-v1-...``) sent as a bearer token.
    # Wire ids are ``<vendor>/<model>`` slugs like OpenRouter's plus
    # TrustedRouter's own routes (``trustedrouter/auto``). Its model list is
    # public and carries per-token prices, so the catalog module needs no key.
    "trustedrouter": {
        "label": "TrustedRouter",
        "hint": "sk-tr-v1-...",
        "provider": "openrouter",
        "backend": "trustedrouter",
        "key_required": True,
        "endpoint": False,
        "upstream_url": "https://api.trustedrouter.com/v1",
        "catalog": "trustedrouter",
    },
    "local": {
        "label": "Self-hosted",
        "hint": "optional — only if the server checks one",
        "provider": "openrouter",
        "backend": "local",
        "key_required": False,
        "endpoint": True,
        "upstream_url": None,
        "catalog": "server",
    },
}

# API types a self-hosted (``endpoint``) instance can speak. ``openai`` is
# the OpenAI chat-completions protocol every local server implements
# (llama.cpp ``llama-server``, vLLM, LM Studio, LocalAI, SGLang, TGI,
# text-generation-webui, Ollama's compatibility layer): requests go to
# ``<base_url>/v1/chat/completions`` and the model list comes from
# ``<base_url>/v1/models``. ``ollama`` is Ollama's native API
# (``/api/chat``, ``/api/tags``, ``/api/show``), preferred over its OpenAI
# shim because only the native API accepts a per-request ``num_ctx`` --
# Ollama otherwise runs every model at a small default context window
# (4096 tokens without a GPU) and silently truncates the prompt.
LOCAL_API_TYPES: dict[str, dict] = {
    "openai": {
        "label": "OpenAI-compatible",
        "description": "llama.cpp, vLLM, LM Studio, LocalAI, SGLang… (/v1/chat/completions)",
    },
    "ollama": {
        "label": "Ollama",
        "description": "Ollama's native API (/api/chat) — sets the context window per request",
    },
}
DEFAULT_LOCAL_API_TYPE = "openai"

# Context window requested from Ollama (``options.num_ctx``) for a model
# whose training context is unknown or larger than this. Ollama sizes the
# KV cache from it on every load, so it is deliberately modest; the admin
# can raise it per model (``context_length`` on the model entry).
DEFAULT_OLLAMA_CONTEXT_LENGTH = 32_768

# Self-hosted models are free per token (the hardware is already paid
# for), so their pricing snapshot is an explicit zero rather than "unknown"
# -- a null would make every cost report that includes them show no total.
LOCAL_MODEL_PRICING: dict = {"prompt": 0.0, "completion": 0.0}


BEDROCK_KIND = "bedrock"
DEFAULT_BEDROCK_REGION = "us-east-1"

# Strict AWS region slug (e.g. ``us-east-1``, ``eu-central-1``,
# ``us-gov-west-1``). Validating before interpolating into
# ``bedrock-runtime.<region>.amazonaws.com`` prevents hostname injection.
AWS_REGION_RE = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d+$")
# Optional Amazon Bedrock project identifier (``default``, a project id such
# as ``proj_...``, or a project ARN ``arn:aws:bedrock:<region>:<acct>:project/...``).
BEDROCK_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_.:/@-]{1,2048}$")


def is_endpoint_kind(kind: str) -> bool:
    """True for kinds carrying their own base URL (self-hosted servers)."""
    return bool(INSTANCE_KINDS.get(kind, {}).get("endpoint"))


def is_region_kind(kind: str) -> bool:
    """True for kinds targeting a regional cloud endpoint (Amazon Bedrock)."""
    return bool(INSTANCE_KINDS.get(kind, {}).get("region_required"))


def normalize_aws_region(value) -> str | None:
    """Normalize an AWS region name (e.g. ``us-east-1``); None when invalid."""
    if not isinstance(value, str):
        return None
    region = value.strip().lower()
    if not region or not AWS_REGION_RE.match(region):
        return None
    return region


def normalize_bedrock_project_id(value) -> str | None:
    """Normalize an optional Bedrock project id or ARN; None when empty/invalid."""
    if not isinstance(value, str):
        return None
    project_id = value.strip()
    if not project_id or not BEDROCK_PROJECT_ID_RE.match(project_id):
        return None
    return project_id


def normalize_base_url(value) -> str | None:
    """Normalize an admin-entered server URL; None when unusable.

    Accepts ``http://`` / ``https://`` origins with an optional path prefix
    (a reverse proxy may mount the server under one); a bare ``host:port``
    gets ``http://``. Trailing slashes and a trailing ``/v1`` are dropped
    so the API-type transports can append their own paths.
    """
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url:
        return None
    if "://" not in url:
        url = "http://" + url
    scheme, _, rest = url.partition("://")
    if scheme.lower() not in ("http", "https") or not rest or rest.startswith("/"):
        return None
    url = f"{scheme.lower()}://{rest}".rstrip("/")
    if url.lower().endswith("/v1"):
        url = url[:-3].rstrip("/")
    return url or None

# Instance ids double as credential file stems and as the left part of
# qualified model ids, so they are restricted to a URL/file-safe slug with
# no ``:`` (the qualified-id separator) and no ``/`` (present in every
# OpenRouter wire id, which is what makes bare legacy ids recognizable).
INSTANCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

# The single pre-instances OpenRouter configuration: credential file
# ``openrouter.json`` and, since the data migration, the ``openrouter:``
# prefix on every model id that used to be stored bare.
LEGACY_OPENROUTER_INSTANCE_ID = "openrouter"

# Models the legacy configuration served (the former ``backend:
# "openrouter"`` MODEL_REGISTRY entries), seeded into the synthesized
# ``openrouter`` instance so an upgraded install keeps its picker entries.
# Limits/pricing mirror the old registry + price-table values.
_LEGACY_OPENROUTER_MODELS: list[dict] = [
    {
        "id": "deepseek/deepseek-v4-flash-0731",
        "enabled": True,
        "name": "DeepSeek V4 Flash 0731",
        "context_length": 1_310_720,
        "max_completion_tokens": 64_000,
        "pricing": {"prompt": 0.08, "completion": 0.18, "cache_read": 0.016},
    },
    {
        "id": "qwen/qwen3.8-27b",
        "enabled": True,
        "name": "Qwen3.8 27B",
        "context_length": 1_000_000,
        "max_completion_tokens": 64_000,
        "pricing": {"prompt": 0.45, "completion": 3.20, "cache_read": 0.05},
    },
]

# Limits assumed for an instance model whose catalog metadata is unknown
# (custom ids the OpenRouter catalog does not list). Conservative on
# purpose: the context figure only drives UI meters and sub-agent turn
# limits, and the output cap is what the API request asks for.
DEFAULT_INSTANCE_CONTEXT_LENGTH = 128_000
DEFAULT_INSTANCE_MAX_OUTPUT_TOKENS = 8_192

# ``max_completion_tokens`` snapshotted from the catalog is capped here in
# line with the registry's Vertex entries (the request asks for this many).
MAX_INSTANCE_OUTPUT_TOKENS = 64_000


# ---------------------------------------------------------------------------
# Model id helpers (pure string functions -- never touch disk)
# ---------------------------------------------------------------------------


def is_valid_instance_id(instance_id) -> bool:
    return isinstance(instance_id, str) and bool(INSTANCE_ID_RE.match(instance_id))


def qualify_model_id(instance_id: str, wire_id: str) -> str:
    """Build the qualified id an instance-served model is stored under."""
    return f"{instance_id}:{wire_id}"


def split_model_id(model_id: str) -> tuple[str | None, str]:
    """Split a stored model id into ``(instance_id, wire_id)``.

    ``instance_id`` is None for Vertex ids and for bare legacy OpenRouter ids
    (``deepseek/...``): only a left part that is a valid instance id (no
    ``/``) counts as a qualifier, so a wire id's own ``:variant`` suffix can
    never be mistaken for one. Never raises.
    """
    if not isinstance(model_id, str) or ":" not in model_id:
        return None, model_id
    head, _, tail = model_id.partition(":")
    if tail and is_valid_instance_id(head):
        return head, tail
    return None, model_id


def is_bare_openrouter_id(model_id: str) -> bool:
    """True for a pre-instances OpenRouter id stored without a qualifier."""
    return (
        isinstance(model_id, str)
        and "/" in model_id
        and split_model_id(model_id)[0] is None
    )


def canonical_model_id(model_id: str) -> str:
    """Map a bare legacy OpenRouter id to its qualified form; identity otherwise."""
    if is_bare_openrouter_id(model_id):
        return qualify_model_id(LEGACY_OPENROUTER_INSTANCE_ID, model_id)
    return model_id


# ---------------------------------------------------------------------------
# Per-instance credential store
# ---------------------------------------------------------------------------


def inference_credentials_path(instance_id: str) -> Path:
    """Return the credential file path for an instance id (format-checked)."""
    if not is_valid_instance_id(instance_id):
        raise ValueError(f"Invalid inference provider instance id: {instance_id!r}")
    return INFERENCE_CREDENTIALS_DIR / f"{instance_id}.json"


def _file_aad(instance_id: str) -> str:
    return f"inference_credentials/{instance_id}"


def read_inference_credentials(instance_id: str) -> dict | None:
    """Read one instance's credentials from the store.

    Returns None when the file is missing, unreadable, or not a non-empty
    JSON object -- callers treat None as "not configured".
    """
    path = inference_credentials_path(instance_id)
    if not path.exists():
        return None
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        logger.warning("Unreadable inference credential file: %s", path)
        return None
    if not isinstance(data, dict) or not data:
        logger.warning("Ignoring malformed inference credential file: %s", path)
        return None
    data = _unwrap_encrypted_file(data, _file_aad(instance_id), path)
    if not isinstance(data, dict) or not data:
        logger.warning("Ignoring malformed inference credential file: %s", path)
        return None
    return data


def write_inference_credentials(instance_id: str, credentials: dict) -> None:
    """Atomically write one instance's credentials, encrypted, with
    restrictive permissions.

    Same temp-file + ``os.replace`` scheme as the service-credential store so
    a crash mid-write can never leave a truncated credential file behind.
    """
    path = inference_credentials_path(instance_id)
    INFERENCE_CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_path = tempfile.mkstemp(
        dir=INFERENCE_CREDENTIALS_DIR, prefix=f".{instance_id}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(_wrap_encrypted_file(credentials, _file_aad(instance_id)), f, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)


def delete_inference_credentials(instance_id: str) -> bool:
    """Remove an instance's credential file; True when one was removed."""
    path = inference_credentials_path(instance_id)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def list_credential_instance_ids() -> list[str]:
    """Instance ids that have a credential file in the store (sorted)."""
    if not INFERENCE_CREDENTIALS_DIR.is_dir():
        return []
    ids = []
    for path in INFERENCE_CREDENTIALS_DIR.iterdir():
        if path.suffix != ".json" or path.name.startswith("."):
            continue
        if is_valid_instance_id(path.stem):
            ids.append(path.stem)
    return sorted(ids)


def encrypt_plaintext_inference_files() -> list[str]:
    """Encrypt any credential file still holding plaintext JSON; returns the
    instance ids converted. Idempotent."""
    converted: list[str] = []
    for instance_id in list_credential_instance_ids():
        path = inference_credentials_path(instance_id)
        raw = _read_json_object(path)
        if raw is None or _is_encrypted_file(raw):
            continue
        write_inference_credentials(instance_id, raw)
        converted.append(instance_id)
        logger.info("Encrypted plaintext inference credential file %s", path)
    return converted


def effective_api_key(instance_id: str) -> tuple[str | None, str | None]:
    """Return ``(api_key, source)`` for an instance.

    ``source`` is ``"store"`` or None when the instance has no usable key.
    (Kept as a tuple for callers written against the former store-or-legacy
    precedence; there is no legacy location for instance keys.)
    """
    stored = read_inference_credentials(instance_id)
    if stored and stored.get("api_key"):
        return stored["api_key"], "store"
    return None, None


# ---------------------------------------------------------------------------
# Provider configuration store (inference_providers.json)
# ---------------------------------------------------------------------------


def _as_positive_int(value, default: int | None) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if value <= 0:
        return default
    return int(value)


def _normalize_pricing(value) -> dict | None:
    """Normalize a snapshot ``{prompt, completion, cache_read?}`` ($/1M tokens)."""
    if not isinstance(value, dict):
        return None
    out: dict = {}
    for key in ("prompt", "completion", "cache_read"):
        rate = value.get(key)
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or rate < 0:
            continue
        out[key] = float(rate)
    if "prompt" not in out or "completion" not in out:
        return None
    return out


def _normalize_pricing_history(value) -> list[dict]:
    """Normalize a model's retired pricing snapshots.

    ``[{"until": <ISO 8601 naive-UTC timestamp>, "prompt", "completion",
    "cache_read"?}, ...]`` ascending by ``until`` -- each the pricing the
    model carried until that moment, kept by :func:`upsert_instance` when a
    save changes the model's ``pricing`` so historical calls keep the rate
    in force when they were made (``db/llm_pricing.py``). Malformed
    entries are dropped.
    """
    if not isinstance(value, list):
        return []
    history: list[dict] = []
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("until"), str):
            continue
        try:
            until = _parse_until(item["until"])
        except ValueError:
            continue
        pricing = _normalize_pricing(item)
        if pricing is None:
            continue
        history.append({"until": until.isoformat(timespec="seconds"), **pricing})
    history.sort(key=lambda retired: retired["until"])
    return history


def _parse_until(value: str) -> datetime:
    """A retired snapshot's ``until`` stamp as naive UTC."""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# Where a NEAR AI model runs, as snapshotted from its public catalog:
# ``enclave`` = NEAR's own hardware-attested TEE fleet (Intel TDX + NVIDIA
# TEE GPUs), ``proxy`` = relayed to a third-party provider. Informational
# -- a badge on the admin model row; nothing enforces it and no attestation
# is verified. Only NEAR AI snapshots carry it.
TEE_LABELS = ("enclave", "proxy")


def normalize_instance_model(entry) -> dict | None:
    """Normalize one instance model entry; None when it has no usable id.

    Accepts a bare wire-id string (enabled, no metadata) or the full dict
    shape written by the admin endpoints. Unknown keys are dropped; the
    optional ``tee`` label is kept only when it is one of :data:`TEE_LABELS`,
    and ``pricing_history`` (retired pricing snapshots, see
    :func:`_normalize_pricing_history`) only when non-empty.
    """
    if isinstance(entry, str):
        entry = {"id": entry}
    if not isinstance(entry, dict):
        return None
    wire_id = entry.get("id")
    if not isinstance(wire_id, str) or not wire_id.strip():
        return None
    wire_id = wire_id.strip()
    name = entry.get("name")
    normalized = {
        "id": wire_id,
        "enabled": entry.get("enabled", True) is not False,
        "name": name.strip() if isinstance(name, str) and name.strip() else wire_id,
        "context_length": _as_positive_int(entry.get("context_length"), None),
        "max_completion_tokens": _as_positive_int(entry.get("max_completion_tokens"), None),
        "pricing": _normalize_pricing(entry.get("pricing")),
    }
    if entry.get("tee") in TEE_LABELS:
        normalized["tee"] = entry["tee"]
    # The catalog's per-model reasoning object (router kinds only): what
    # thinking levels the composer offers for the model -- see
    # chat.llm.config.thinking_efforts_from_reasoning. Only its known keys
    # are kept; absent = the model offers no thinking sublevel.
    reasoning = entry.get("reasoning")
    if isinstance(reasoning, dict):
        normalized["reasoning"] = {
            key: value for key, value in reasoning.items()
            if key in ("mandatory", "default_enabled", "supported_efforts", "default_effort")
        }
    history = _normalize_pricing_history(entry.get("pricing_history"))
    if history:
        normalized["pricing_history"] = history
    return normalized


def _normalize_instance(entry) -> dict | None:
    if not isinstance(entry, dict):
        return None
    instance_id = entry.get("id")
    kind = entry.get("kind")
    if not is_valid_instance_id(instance_id) or kind not in INSTANCE_KINDS:
        return None
    label = entry.get("label")
    models: list[dict] = []
    seen: set[str] = set()
    for raw in entry.get("models") or []:
        model = normalize_instance_model(raw)
        if model is None or model["id"] in seen:
            continue
        seen.add(model["id"])
        models.append(model)
    normalized = {
        "id": instance_id,
        "kind": kind,
        "label": (
            label.strip() if isinstance(label, str) and label.strip()
            else INSTANCE_KINDS[kind]["label"]
        ),
        "models": models,
    }
    if is_endpoint_kind(kind):
        api_type = entry.get("api_type")
        normalized["base_url"] = normalize_base_url(entry.get("base_url"))
        normalized["api_type"] = (
            api_type if api_type in LOCAL_API_TYPES else DEFAULT_LOCAL_API_TYPE
        )
    if is_region_kind(kind):
        normalized["region"] = normalize_aws_region(entry.get("region")) or DEFAULT_BEDROCK_REGION
        normalized["project_id"] = normalize_bedrock_project_id(entry.get("project_id"))
    return normalized


def instance_configured(instance: dict) -> bool:
    """Whether an instance can serve requests at all: a stored API key for
    key-required kinds, a base URL for self-hosted endpoints (their key is
    optional). A config-presence check, not a live probe."""
    kind = INSTANCE_KINDS[instance["kind"]]
    if kind["endpoint"]:
        return bool(instance.get("base_url"))
    return bool(effective_api_key(instance["id"])[0])


def _empty_config() -> dict:
    return {"version": 1, "vertex": {"disabled_models": []}, "instances": []}


def _read_config_file() -> dict | None:
    """The normalized on-disk config, or None when the file is absent/malformed."""
    if not INFERENCE_PROVIDERS_FILE.exists():
        return None
    try:
        with open(INFERENCE_PROVIDERS_FILE, "r") as f:
            loaded = json.load(f)
    except (OSError, json.JSONDecodeError):
        logger.warning("Unreadable inference providers file: %s", INFERENCE_PROVIDERS_FILE)
        return None
    if not isinstance(loaded, dict):
        logger.warning("Ignoring malformed inference providers file: %s", INFERENCE_PROVIDERS_FILE)
        return None
    config = _empty_config()
    vertex = loaded.get("vertex")
    if isinstance(vertex, dict) and isinstance(vertex.get("disabled_models"), list):
        config["vertex"]["disabled_models"] = sorted({
            m for m in vertex["disabled_models"] if isinstance(m, str) and m
        })
    seen: set[str] = set()
    for raw in loaded.get("instances") or []:
        instance = _normalize_instance(raw)
        if instance is None or instance["id"] in seen:
            continue
        seen.add(instance["id"])
        config["instances"].append(instance)
    return config


def kind_for_credential_file(instance_id: str) -> str:
    """The kind a credential file with no config entry is synthesized as.

    A stem that is a key-holding kind name, or that kind name plus a
    ``-<n>`` suffix (the ids :func:`new_instance_id` generates), belongs to
    that kind -- so a dev-config ``inference_credentials: {"fireworks":
    {...}}`` entry comes up as a Fireworks instance. Anything else is an
    OpenRouter instance, the only kind that existed before instances did.
    """
    head = instance_id.split("-", 1)[0]
    spec = INSTANCE_KINDS.get(head)
    if spec is not None and not spec["endpoint"] and spec["key_required"]:
        return head
    return "openrouter"


def _synthesize_missing_instances(config: dict) -> bool:
    """Add an instance for every credential file without a config entry
    (legacy single-key layout, dev-config pre-baking), of the kind named by
    the file stem (:func:`kind_for_credential_file`).

    The legacy ``openrouter`` instance is seeded with the models the old
    fixed registry served; any credential file may carry an optional
    ``models`` list (wire ids or full model entries, the dev-config
    pre-baking format for a ready-to-use local instance) that seeds the
    new entry's model list; otherwise the list starts empty for the admin
    to fill. Returns True when anything was added.
    """
    known = {inst["id"] for inst in config["instances"]}
    added = False
    for instance_id in list_credential_instance_ids():
        if instance_id in known:
            continue
        legacy = instance_id == LEGACY_OPENROUTER_INSTANCE_ID
        kind = kind_for_credential_file(instance_id)
        credentials = read_inference_credentials(instance_id) or {}
        seeded = credentials.get("models")
        if isinstance(seeded, list) and seeded:
            # Normalize here too: the returned config is used before the
            # persisted (normalized) copy is ever re-read.
            models, seen = [], set()
            for raw in seeded:
                model = normalize_instance_model(raw)
                if model is not None and model["id"] not in seen:
                    seen.add(model["id"])
                    models.append(model)
        elif legacy:
            models = copy.deepcopy(_LEGACY_OPENROUTER_MODELS)
        else:
            models = []
        synthesized: dict = {
            "id": instance_id,
            "kind": kind,
            "label": (
                INSTANCE_KINDS[kind]["label"] if legacy or instance_id == kind
                else f"{INSTANCE_KINDS[kind]['label']} ({instance_id})"
            ),
            "models": models,
        }
        if is_region_kind(kind):
            synthesized["region"] = (
                normalize_aws_region(credentials.get("region")) or DEFAULT_BEDROCK_REGION
            )
            synthesized["project_id"] = normalize_bedrock_project_id(
                credentials.get("project_id")
            )
        config["instances"].append(synthesized)
        logger.info(
            "Synthesized inference provider instance %r from its credential file",
            instance_id,
        )
        added = True
    return added


def load_inference_config() -> dict:
    """Return the normalized provider configuration (re-read on every call).

    ``{"version": 1, "vertex": {"disabled_models": [...]}, "instances":
    [{"id", "kind", "label", "models": [{"id", "enabled", "name",
    "context_length", "max_completion_tokens", "pricing"}]}]}``. A missing or
    malformed file means "nothing disabled, no instances" -- except that a
    credential file with no instance entry always gets one synthesized (and
    persisted) so a pre-instances install keeps its OpenRouter models.
    """
    config = _read_config_file()
    persist = False
    if config is None:
        config = _empty_config()
    if _synthesize_missing_instances(config):
        persist = True
    if persist:
        try:
            save_inference_config(config)
        except OSError:
            logger.warning(
                "Failed to persist synthesized inference providers config",
                exc_info=True,
            )
    return config


def save_inference_config(config: dict) -> None:
    """Persist the full provider configuration atomically (normalizing)."""
    normalized = _empty_config()
    vertex = config.get("vertex") or {}
    normalized["vertex"]["disabled_models"] = sorted({
        m for m in (vertex.get("disabled_models") or []) if isinstance(m, str) and m
    })
    seen: set[str] = set()
    for raw in config.get("instances") or []:
        instance = _normalize_instance(raw)
        if instance is None or instance["id"] in seen:
            continue
        seen.add(instance["id"])
        normalized["instances"].append(instance)
    INFERENCE_PROVIDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=INFERENCE_PROVIDERS_FILE.parent, prefix=".inference_providers.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(normalized, f, indent=2)
        os.replace(tmp_path, INFERENCE_PROVIDERS_FILE)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def list_instances() -> list[dict]:
    return load_inference_config()["instances"]


def get_instance(instance_id: str) -> dict | None:
    for instance in list_instances():
        if instance["id"] == instance_id:
            return instance
    return None


def vertex_disabled_models() -> set[str]:
    return set(load_inference_config()["vertex"]["disabled_models"])


def set_vertex_disabled_models(model_ids) -> list[str]:
    """Replace the Vertex disabled set; returns the stored (sorted) list."""
    config = load_inference_config()
    config["vertex"]["disabled_models"] = sorted({str(m) for m in model_ids if m})
    save_inference_config(config)
    return config["vertex"]["disabled_models"]


def new_instance_id(kind: str) -> str:
    """First free id of the form ``<kind>``, ``<kind>-2``, ``<kind>-3``, ...

    Both the config entries and orphaned credential files count as taken so
    a new instance can never silently adopt a stale key file.
    """
    if kind not in INSTANCE_KINDS:
        raise ValueError(f"Unknown inference provider kind: {kind!r}")
    taken = {inst["id"] for inst in list_instances()} | set(list_credential_instance_ids())
    candidate = kind
    n = 1
    while candidate in taken:
        n += 1
        candidate = f"{kind}-{n}"
    return candidate


def upsert_instance(instance: dict, now: datetime | None = None) -> dict:
    """Insert or replace one instance entry (by id); returns the stored entry.

    A model whose ``pricing`` differs from what the instance stored for the
    same wire id keeps the old snapshot in its ``pricing_history`` with
    ``until`` = ``now`` (naive UTC, default the current time), so the
    calls made under the old rates stay priced at them.
    """
    normalized = _normalize_instance(instance)
    if normalized is None:
        raise ValueError("Invalid inference provider instance")
    config = load_inference_config()
    for index, existing in enumerate(config["instances"]):
        if existing["id"] == normalized["id"]:
            _retire_changed_pricing(normalized["models"], existing["models"], now)
            config["instances"][index] = normalized
            break
    else:
        config["instances"].append(normalized)
    save_inference_config(config)
    return normalized


def _retire_changed_pricing(
    models: list[dict], previous: list[dict], now: datetime | None,
) -> None:
    """Carry each model's stored ``pricing_history`` over to its new entry
    (a caller need not pass it back) and append the stored pricing of every
    model whose new ``pricing`` differs from it, stamped ``until`` = now."""
    before = {model["id"]: model for model in previous}
    stamp = (now or _utc_now()).isoformat(timespec="seconds")
    for model in models:
        old = before.get(model["id"])
        if old is None:
            continue
        history = list(model.get("pricing_history") or old.get("pricing_history") or [])
        if old.get("pricing") and old["pricing"] != model["pricing"]:
            history.append({"until": stamp, **old["pricing"]})
        if history:
            model["pricing_history"] = _normalize_pricing_history(history)


def delete_instance(instance_id: str) -> bool:
    """Remove an instance entry AND its credential file; True when it existed.

    The credential file must go too: :func:`load_inference_config` would
    otherwise resurrect the instance from the orphaned file.
    """
    config = load_inference_config()
    remaining = [inst for inst in config["instances"] if inst["id"] != instance_id]
    existed = len(remaining) != len(config["instances"])
    if existed:
        config["instances"] = remaining
        save_inference_config(config)
    removed_file = delete_inference_credentials(instance_id)
    return existed or removed_file


def instance_model_pricing(wire_id: str, at: datetime | None = None) -> dict | None:
    """Pricing snapshot ($/1M tokens) for an instance-served wire id, if any
    configured instance lists it with pricing. Used by db/llm_pricing.py.

    With ``at`` (naive UTC), the snapshot in force then: the oldest retired
    snapshot whose ``until`` is after ``at``, else the current pricing (which
    also covers moments before the model had any recorded history).
    """
    for instance in list_instances():
        for model in instance["models"]:
            if model["id"] != wire_id:
                continue
            if at is not None:
                for retired in model.get("pricing_history") or []:
                    if _parse_until(retired["until"]) > at:
                        return {key: value for key, value in retired.items() if key != "until"}
            if model["pricing"]:
                return model["pricing"]
    return None


def instance_pricing_period_starts() -> dict[str, list[datetime]]:
    """Wire ids with retired pricing snapshots -> the ascending naive-UTC
    moments their pricing changed (every ``until`` stamp, across all
    instances). Feeds ``pricing_period_starts()`` in db/llm_pricing.py."""
    starts: dict[str, set[datetime]] = {}
    for instance in list_instances():
        for model in instance["models"]:
            for retired in model.get("pricing_history") or []:
                starts.setdefault(model["id"], set()).add(_parse_until(retired["until"]))
    return {wire_id: sorted(moments) for wire_id, moments in starts.items()}


# ---------------------------------------------------------------------------
# Vertex AI environment detection (display-only)
# ---------------------------------------------------------------------------


def _gcloud_adc_path() -> Path:
    """Well-known gcloud Application Default Credentials file location."""
    config_dir = os.environ.get("CLOUDSDK_CONFIG")
    base = Path(config_dir) if config_dir else Path.home() / ".config" / "gcloud"
    return base / "application_default_credentials.json"


def _detect_google_credentials() -> dict:
    """Describe where Google credentials for Vertex would come from.

    Checks ``GOOGLE_APPLICATION_CREDENTIALS`` first (a service-account key
    file; this is how run.py and the first-run setup flow wire Vertex auth),
    then the gcloud ADC well-known file. Metadata-server credentials (GCE)
    are intentionally not probed -- that would add network latency to a
    settings request -- so ``source`` may be None on a GCE deployment that
    relies on the instance service account.
    """
    info: dict = {
        "source": None,
        "key_path": None,
        "service_account_email": None,
        "project_id": None,
        "problem": None,
    }
    env_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    candidates = (
        [("env", Path(env_path))] if env_path else [("gcloud_adc", _gcloud_adc_path())]
    )
    for source, path in candidates:
        if source != "env" and not path.exists():
            continue
        info["source"] = source
        info["key_path"] = str(path)
        try:
            with open(path, "r") as f:
                data = json.load(f)
        except (OSError, ValueError):
            info["problem"] = "The credentials file could not be read."
            return info
        info["service_account_email"] = data.get("client_email") or None
        # Service-account keys carry project_id; gcloud user ADC carries at
        # most a quota_project_id.
        info["project_id"] = (
            data.get("project_id") or data.get("quota_project_id") or None
        )
        return info
    return info


def _vertex_section_status(config: dict, raw_config: dict, section: str) -> dict:
    """Project one Vertex config section (anthropic / gemini_vertex) with sources.

    ``config`` is the merged ``load_server_config()`` result (env overrides and
    the gemini_vertex->anthropic project fallback already applied); ``raw_config``
    is the unmerged server_config.json content, used to tell which layer a
    value actually came from.
    """
    env_var = {
        "anthropic": "ANTHROPIC_VERTEX_PROJECT_ID",
        "gemini_vertex": "GEMINI_VERTEX_PROJECT_ID",
    }[section]
    project_id = config[section]["vertex_project_id"]
    raw_project = (raw_config.get(section) or {}).get("vertex_project_id", "")
    if not project_id:
        source = None
    elif os.environ.get(env_var):
        source = "env"
    elif raw_project:
        source = "server_config"
    else:
        # Only reachable for gemini_vertex, via the anthropic project fallback
        # in load_server_config().
        source = "anthropic_fallback"
    return {
        "configured": bool(project_id),
        "vertex_project_id": project_id,
        "vertex_region": config[section]["vertex_region"],
        "project_source": source,
    }


def vertex_environment_status() -> dict:
    """Snapshot of the detected Vertex AI environment for the admin panel.

    Everything here is read-only display data: which credentials were found
    in the environment and which project/region each Vertex-backed model
    family (Anthropic, Gemini) would use, with the layer each value came from.
    """
    from config.server_config import SERVER_CONFIG_FILE, load_server_config

    config = load_server_config()
    raw_config = _read_json_object(SERVER_CONFIG_FILE) or {}
    anthropic = _vertex_section_status(config, raw_config, "anthropic")
    gemini_vertex = _vertex_section_status(config, raw_config, "gemini_vertex")
    return {
        "credentials": _detect_google_credentials(),
        "anthropic": anthropic,
        "gemini_vertex": gemini_vertex,
        "configured": anthropic["configured"] or gemini_vertex["configured"],
    }
