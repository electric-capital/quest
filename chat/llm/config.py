"""Provider configuration, model registry, and model resolution.

Maps model ids to ``ModelSpec`` records (provider, wire id, limits, per-model
knobs) and manages provider singleton instances. Two model sources feed the
same resolver:

- the fixed Vertex catalog below (``MODEL_REGISTRY``: every Gemini and
  Anthropic model, bare ids), filtered by the admin's Vertex disabled set;
- admin-configured provider instances (``config/inference_providers.py``:
  OpenRouter configurations with their own key, and self-hosted endpoints
  with their own base URL / API type, each with its own model list),
  whose models carry qualified ids ``<instance_id>:<wire_id>``.

Consumers should go through :func:`resolve_model` / the helper functions
rather than indexing ``MODEL_REGISTRY`` directly, so instance models
resolve too.
"""

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Model registry
# ---------------------------------------------------------------------------

# The fixed Vertex catalog: every Gemini and Anthropic model runs on Vertex
# AI, auth via ADC + project/region. OpenRouter (and future API-key) models
# are NOT in here -- they live in admin-configured provider instances
# (config/inference_providers.py) and resolve through resolve_model(). The Gemini developer-endpoint ("genapi") transport was
# removed: thought signatures are not portable across the Vertex / AI
# Studio border, so mixing backends in one conversation history broke
# mid-conversation model switches with signature-validation errors.
# ``vertex_model_id`` is the publisher id used on Vertex (defaults to the
# registry key when absent). Used by both Gemini-on-Vertex and Anthropic.
#
# ``deprecated`` marks a model that stays fully runnable (existing
# conversations, routines, and stored defaults keep working) but is excluded
# from get_available_models() so it disappears from the new-conversation
# picker. The FE mirrors the flag in frontend/src/constants/models.ts.
#
# ``discontinued_on`` ("YYYY-MM-DD") is the shutdown date from the
# provider's deprecation notice. From that date on (UTC) the model counts as
# ``deprecated`` -- see :func:`is_discontinued` -- so it drops out of every
# picker, the admin tables and the health sweep on the day with no code
# change. Until then it stays selectable and the admin Inference Providers
# card shows the upcoming date. Unlike a hand-set ``deprecated`` flag, runs
# on the model fail at the provider after the date: it no longer exists.
#
# ``thinking_effort`` is the thinking level a conversation runs at when the
# user picks none ("low" | "medium" | "high" | "xhigh" | "max"). On
# Anthropic models it turns on adaptive thinking and is sent as
# ``output_config.effort`` with every request; models without the key run
# with thinking off (the pre-4.6-era behavior: omitting the ``thinking``
# param disables it on Opus 4.7/4.8). On Gemini models it only documents
# the API default -- the provider sends no thinking config unless the user
# picked a level. Keep the value constant for a model: effort shapes the
# rendered prompt, so changing it between requests of one conversation
# invalidates the Anthropic prompt cache (a user switching levels
# mid-conversation pays that cache miss once, like a model switch).
#
# ``thinking_efforts`` lists the levels a user may pick for the model in
# the composer's model menu (``THINKING_EFFORT_ORDER`` order; ``"none"`` =
# thinking off, only for models that accept a request without thinking).
# Absent = no sublevel: the model always runs at ``thinking_effort``.
MODEL_REGISTRY: dict[str, dict[str, Any]] = {
    "gemini-3.1-pro-preview": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 3.1 Pro",
        "vertex_model_id": "gemini-3.1-pro-preview",
        "deprecated": True,
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
    },
    "gemini-3-flash-preview": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 3 Flash",
        "vertex_model_id": "gemini-3-flash-preview",
        "deprecated": True,
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
    },
    "gemini-3.1-flash-lite-preview": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 3.1 Flash-Lite",
        # Historically ran on the genapi backend under the ``-preview`` id;
        # the Vertex publisher catalog serves the same model without the
        # suffix (the ``-preview`` id 404s on Vertex).
        "vertex_model_id": "gemini-3.1-flash-lite",
        "deprecated": True,
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
    },
    "gemini-3.5-flash": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 3.5 Flash",
        "vertex_model_id": "gemini-3.5-flash",
        "deprecated": True,
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 64_000,
    },
    "gemini-3.5-flash-lite": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 3.5 Flash-Lite",
        "vertex_model_id": "gemini-3.5-flash-lite",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 64_000,
    },
    "gemini-3.6-flash": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 3.6 Flash",
        "vertex_model_id": "gemini-3.6-flash",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
        "discontinued_on": "2026-11-19",
    },
    "gemini-3.7-flash": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 3.7 Flash",
        "vertex_model_id": "gemini-3.7-flash",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
        "discontinued_on": "2027-01-28",
    },
    # Released 2026-09-02 (1,048,576-token input window, 65,536 output,
    # thinking low/medium/high, default medium -- ``minimal`` is rejected).
    # Limits kept in line with the other Flash entries.
    "gemini-3.8-flash": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 3.8 Flash",
        "vertex_model_id": "gemini-3.8-flash",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
        "thinking_effort": "medium",
        "thinking_efforts": ["low", "medium", "high"],
    },
    # Released 2026-10-13 (GA on the global endpoint and the us/eu
    # multi-regions). Google's frontier model: ONE 1,048,576-token window
    # shared by input, thinking and output, with a single synchronous
    # request generating up to 65,536 thinking + output tokens -- the
    # 1M-token "long decode" output needs the continuation-token flow,
    # which the provider does not drive, so the output cap stays in line
    # with the Flash entries. Thinking is always on (low/medium/high,
    # default medium; the provider sends no thinking config). Implicit
    # caching only. Priced like Opus 5.5 ($4/$20 list) -- see
    # db/llm_pricing.py -- so it is a top-level / sub-agent model, not a
    # template-batch or nested-sub-agent one.
    "gemini-4-argon": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 4 Argon",
        "vertex_model_id": "gemini-4-argon",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
        "thinking_effort": "medium",
        "thinking_efforts": ["low", "medium", "high"],
    },
    # Generally available since 2026-11-10 (global endpoint and the us/eu
    # multi-regions; the Vertex model card still words access as "verified
    # enterprise customers in select regions"). Argon's successor at the
    # top of the Gemini line with the same request contract: ONE
    # 1,048,576-token window shared by input, thinking and output, up to
    # 65,536 thinking + output tokens per streamed synchronous request
    # (long decode not driven, as for Argon), thinking always on
    # (low/medium/high, default medium; ``minimal`` and ``thinking_budget``
    # are rejected with a 400), sampling parameters ignored, implicit
    # caching only. Same $4/$20 list price as Argon -- see
    # db/llm_pricing.py -- so the same tiers: top-level / sub-agent, not
    # template-batch or nested-sub-agent.
    "gemini-4-carbon": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 4 Carbon",
        "vertex_model_id": "gemini-4-carbon",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
        "thinking_effort": "medium",
        "thinking_efforts": ["low", "medium", "high"],
    },
    # Generally available since 2026-11-12 (global endpoint and the us/eu
    # multi-regions), a short-term GA release with a 45-day minimum
    # retirement notice. The fast, low-cost Gemini 4 model, priced like
    # the 3.x Flash line ($1.50/$7.50 -- see db/llm_pricing.py), so it
    # sits in the Flash tiers: top-level, sub-agent and template-batch,
    # not nested-sub-agent. Request contract as for Argon and Carbon: ONE
    # 1,048,576-token window shared by input, thinking and output, up to
    # 65,536 thinking + output tokens per streamed synchronous request
    # (long decode not driven), thinking always on, sampling parameters
    # ignored, implicit caching only. Unlike them it defaults to ``high``
    # and adds an ``xhigh`` level (low/medium/high/xhigh; ``minimal`` and
    # ``thinking_budget`` are rejected with a 400).
    "gemini-4-hydrogen": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 4 Hydrogen",
        "vertex_model_id": "gemini-4-hydrogen",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
        "thinking_effort": "high",
        "thinking_efforts": ["low", "medium", "high", "xhigh"],
    },
    # Generally available since 2026-11-18 (global endpoint and the us/eu
    # multi-regions; Google limits it to verified enterprise customers).
    # The fast reasoning Gemini 4 model, priced between Hydrogen and the
    # Argon/Carbon list rate ($3/$15 -- see db/llm_pricing.py), so it sits
    # with Argon and Carbon: top-level and sub-agent, not template-batch
    # or nested-sub-agent. Request contract identical to Hydrogen: ONE
    # 1,048,576-token window shared by input, thinking and output, up to
    # 65,536 thinking + output tokens per synchronous request (long decode
    # not driven), thinking always on, sampling parameters ignored,
    # implicit caching only, default level ``high`` with
    # low/medium/high/xhigh (``minimal`` and ``thinking_budget`` are
    # rejected with a 400).
    "gemini-4-neon": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini 4 Neon",
        "vertex_model_id": "gemini-4-neon",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
        "thinking_effort": "high",
        "thinking_efforts": ["low", "medium", "high", "xhigh"],
    },
    # Generally available since 2026-12-18 (global and us endpoints; Google
    # dropped the "4" generation number from the name/id with this release).
    # Successor to Gemini 4 Hydrogen for high-volume coding, agentic, and
    # parallel sub-agent workloads at the same list price ($1.50/$7.50 --
    # see db/llm_pricing.py), so it sits in the Flash tiers: top-level,
    # sub-agent and template-batch, not nested-sub-agent. Same unified
    # 1,048,576-token window shared by input, thinking and output, up to
    # 65,536 tokens per synchronous request (long decode not driven),
    # implicit caching only. Defaults to ``high`` and reintroduces
    # ``minimal`` alongside low/medium/high/xhigh.
    "gemini-helium": {
        "provider": "gemini",
        "backend": "vertex",
        "display_name": "Gemini Helium",
        "vertex_model_id": "gemini-helium",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 65_000,
        "thinking_effort": "high",
        "thinking_efforts": ["minimal", "low", "medium", "high", "xhigh"],
    },
    "claude-haiku-4.5": {
        "provider": "anthropic",
        "display_name": "Claude Haiku 4.5",
        "vertex_model_id": "claude-haiku-4-5",
        "max_input_tokens": 200_000,
        "max_output_tokens": 8_192,
    },
    # Released 2026-10-07. Haiku 4.5's successor: 1M input / 128K output
    # (vs 200K / 8K) on the newer tokenizer (~30% more tokens for the same
    # text), priced by prompt length -- see db/llm_pricing.py. First Haiku
    # with adaptive thinking + effort; thinking is on by default, so
    # ``thinking_effort`` is pinned at the model's own "medium" default
    # rather than left to the API. Sampling params and assistant prefill
    # 400 (the provider sends neither). A forced ``tool_choice`` is
    # accepted but skips thinking; the provider only uses auto. Its
    # thinking blocks are bound to the producing account and the request
    # prefix, like Opus 5.5 / Sonnet 5.5.
    "claude-haiku-5-5": {
        "provider": "anthropic",
        "display_name": "Claude Haiku 5.5",
        "vertex_model_id": "claude-haiku-5-5",
        "vertex_region": "global",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 128_000,
        "thinking_effort": "medium",
        "thinking_efforts": ["low", "medium", "high", "xhigh", "max"],
        # New to Haiku: safety classifiers (cyber, frontier_llm, bio,
        # general_harms) that can decline a request. Anthropic runs no
        # server-side fallback for Haiku 5.5, so the client-side chain
        # falls back to Haiku 4.5, which runs none of these classifiers.
        # Haiku 4.5's window is 200K, so a decline on a longer
        # conversation surfaces as a provider error instead.
        "refusal_fallback_models": ["claude-haiku-4.5"],
    },
    "claude-sonnet-4-6": {
        "provider": "anthropic",
        "display_name": "Claude Sonnet 4.6",
        "vertex_model_id": "claude-sonnet-4-6",
        "max_input_tokens": 200_000,
        "max_output_tokens": 8_192,
    },
    "claude-opus-4-6": {
        "provider": "anthropic",
        "display_name": "Claude Opus 4.6",
        "vertex_model_id": "claude-opus-4-6",
        "max_input_tokens": 200_000,
        "max_output_tokens": 16_384,
    },
    "claude-opus-4-7": {
        "provider": "anthropic",
        "display_name": "Claude Opus 4.7",
        "vertex_model_id": "claude-opus-4-7",
        "vertex_region": "global",
        "max_input_tokens": 200_000,
        "max_output_tokens": 16_384,
    },
    "claude-opus-4-8": {
        "provider": "anthropic",
        "display_name": "Claude Opus 4.8",
        "vertex_model_id": "claude-opus-4-8",
        "vertex_region": "global",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 128_000,
        "thinking_effort": "medium",
        # Thinking can still be switched off on this model (omit the
        # ``thinking`` param), hence the ``none`` level.
        "thinking_efforts": ["none", "low", "medium", "high", "xhigh", "max"],
    },
    "claude-sonnet-5": {
        "provider": "anthropic",
        "display_name": "Claude Sonnet 5",
        "vertex_model_id": "claude-sonnet-5",
        "vertex_region": "global",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 128_000,
    },
    # Released 2026-09-28. Same 1M/128K limits and $2/$10 list price as
    # Sonnet 5 (same tokenizer too). Like Opus 5.5, thinking can no longer
    # be switched off -- ``thinking: disabled`` and manual ``budget_tokens``
    # both 400; the lowest setting is ``between_tools`` -- so
    # ``thinking_effort`` is pinned explicitly at the model's own "high"
    # default (the same level Sonnet 5 runs at here when the API default
    # applies) rather than left to the API. Forced tool use (``tool_choice``
    # any/tool) is rejected; the provider only ever uses the default auto
    # choice. Notes longer than a sentence or two written between tool
    # calls arrive as progress-update ``thinking`` blocks (empty at the
    # default display), so that narration is not streamed to the UI. Its
    # thinking blocks are bound to the model and the conversation: a refusal
    # fallback or mid-conversation switch to another model runs without
    # them (dropped server-side, not an error).
    "claude-sonnet-5-5": {
        "provider": "anthropic",
        "display_name": "Claude Sonnet 5.5",
        "vertex_model_id": "claude-sonnet-5-5",
        "vertex_region": "global",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 128_000,
        "thinking_effort": "high",
        "thinking_efforts": ["low", "medium", "high", "xhigh", "max"],
        # Declines in more categories than Sonnet 5 (cyber, frontier_llm,
        # bio, reasoning_extraction, general_harms). Anthropic's own
        # server-side default retries cyber/frontier_llm declines on
        # Sonnet 5, so that is the client-side chain here too.
        "refusal_fallback_models": ["claude-sonnet-5"],
    },
    "claude-opus-5": {
        "provider": "anthropic",
        "display_name": "Claude Opus 5",
        "vertex_model_id": "claude-opus-5",
        "vertex_region": "global",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 128_000,
        # Opus 5 ships with elevated safety classifiers that can decline a
        # request (HTTP 200, stop_reason "refusal") -- benign security work
        # occasionally trips them. Requests refused this way are retried on
        # these models, in order, via the Anthropic SDK's client-side
        # refusal-fallback middleware (Vertex has no server-side `fallbacks`
        # param). Opus 4.8 is Anthropic's recommended fallback for
        # cyber-category refusals. Entries must be Anthropic registry models.
        "refusal_fallback_models": ["claude-opus-4-8"],
    },
    # Released 2026-09-22. Same 1M/128K limits as Opus 5 at a lower list
    # price ($4/$20 per 1M tokens). Adaptive thinking is ALWAYS on for this
    # model -- ``thinking: disabled`` and manual ``budget_tokens`` both 400
    # -- so ``thinking_effort`` is set explicitly (the model's own default
    # is "medium"; Opus 5's was "high") rather than left to the API. Forced
    # tool use (``tool_choice`` any/tool) is rejected; the provider only
    # ever uses the default auto choice. Text the model writes between tool
    # calls arrives as progress-update ``thinking`` blocks (empty at the
    # default display), so between-tool-call narration is not streamed to
    # the UI on this model. Its thinking blocks can only be read back by
    # itself (and Fable/Mythos 5.1 on the Claude API): a refusal fallback or
    # mid-conversation switch to another model runs without them (dropped
    # server-side, not an error).
    "claude-opus-5-5": {
        "provider": "anthropic",
        "display_name": "Claude Opus 5.5",
        "vertex_model_id": "claude-opus-5-5",
        "vertex_region": "global",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 128_000,
        "thinking_effort": "medium",
        "thinking_efforts": ["low", "medium", "high", "xhigh", "max"],
        # Broader safety classifiers than Opus 5 (cyber + bio +
        # reasoning_extraction). Same client-side refusal-fallback chain.
        "refusal_fallback_models": ["claude-opus-4-8"],
    },
    # Opus 5.6 and Sonnet 5.6, released 2026-12-21. Same limits and list
    # prices as their 5.5 predecessors, served on Vertex's global and
    # multi-region endpoints only. Thinking is always on for both
    # (``disabled``, ``budget_tokens`` and Sonnet 5.5's ``between_tools``
    # all 400) and both default to "medium" effort -- one level below
    # Sonnet 5.5's "high". Replaying a thinking block after its prefix
    # (system prompt, tools, earlier messages) changed is a 400 on every
    # account; see STRICT_THINKING_PREFIX_MODELS in anthropic_provider.py.
    # No earlier model reads their thinking blocks, so a refusal fallback
    # or a switch away runs without them (dropped server-side, no error).
    "claude-sonnet-5-6": {
        "provider": "anthropic",
        "display_name": "Claude Sonnet 5.6",
        "vertex_model_id": "claude-sonnet-5-6",
        "vertex_region": "global",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 128_000,
        "thinking_effort": "medium",
        "thinking_efforts": ["low", "medium", "high", "xhigh", "max"],
        # Sonnet 5.5's decline categories plus cryptanalysis; same chain.
        "refusal_fallback_models": ["claude-sonnet-5"],
    },
    # Requires 30-day data retention: the Google Cloud project has to
    # enable the model (and accept that) on its Model Garden page first.
    "claude-opus-5-6": {
        "provider": "anthropic",
        "display_name": "Claude Opus 5.6",
        "vertex_model_id": "claude-opus-5-6",
        "vertex_region": "global",
        "max_input_tokens": 1_000_000,
        "max_output_tokens": 128_000,
        "thinking_effort": "medium",
        "thinking_efforts": ["low", "medium", "high", "xhigh", "max"],
        # Declines cyber, bio, cryptanalysis and frontier_llm requests.
        # Opus 4.8 is a permitted fallback target, as for Opus 5.5.
        "refusal_fallback_models": ["claude-opus-4-8"],
    },
}


def _today_utc() -> date:
    """Today's UTC date (a seam so tests can move the clock)."""
    return datetime.now(timezone.utc).date()


def is_discontinued(entry: dict[str, Any], today: date | None = None) -> bool:
    """Whether a registry entry's ``discontinued_on`` date has arrived."""
    discontinued_on = entry.get("discontinued_on")
    if not discontinued_on:
        return False
    return (today or _today_utc()) >= date.fromisoformat(discontinued_on)


# ---------------------------------------------------------------------------
# Thinking effort levels
# ---------------------------------------------------------------------------

# Every level a model may list, lowest to highest. ``none`` is thinking
# off; the rest are the effort names the providers accept (Anthropic
# ``output_config.effort``, Gemini ``thinking_level``, OpenRouter
# ``reasoning.effort``). Catalog levels outside this list keep their
# catalog order after these.
THINKING_EFFORT_ORDER: tuple[str, ...] = (
    "none", "minimal", "low", "medium", "high", "xhigh", "max",
)

# Levels offered for a router model that advertises reasoning without an
# explicit ``supported_efforts`` list (OpenRouter maps them onto the
# model's own budget scale).
_GENERIC_THINKING_EFFORTS: tuple[str, ...] = ("low", "medium", "high")

# Longest level name the stores accept (conversation column, settings).
MAX_THINKING_EFFORT_LENGTH = 20


def normalize_thinking_efforts(levels) -> tuple[str, ...]:
    """Lower-cased, de-duplicated levels in :data:`THINKING_EFFORT_ORDER`
    order (unknown names last, in the given order). Non-lists give ``()``."""
    if not isinstance(levels, (list, tuple)):
        return ()
    seen: list[str] = []
    for level in levels:
        if isinstance(level, str) and level.strip():
            cleaned = level.strip().lower()[:MAX_THINKING_EFFORT_LENGTH]
            if cleaned not in seen:
                seen.append(cleaned)
    known = [level for level in THINKING_EFFORT_ORDER if level in seen]
    return tuple(known + [level for level in seen if level not in THINKING_EFFORT_ORDER])


def thinking_efforts_from_reasoning(reasoning) -> tuple[tuple[str, ...], str | None]:
    """``(selectable levels, default level)`` for an instance model from the
    OpenRouter-shaped ``reasoning`` object of its catalog snapshot.

    ``None`` (no reasoning support) gives no levels. ``supported_efforts``
    is used when published, otherwise the generic low/medium/high trio;
    ``none`` is added when ``mandatory`` is explicitly false (the model
    accepts a request with reasoning off). The default is ``none`` when the
    catalog says reasoning is off unless asked for (``default_enabled:
    false``), else the published ``default_effort``, else unknown.
    """
    if not isinstance(reasoning, dict):
        return (), None
    published = reasoning.get("supported_efforts")
    levels = normalize_thinking_efforts(published) or _GENERIC_THINKING_EFFORTS
    levels = tuple(level for level in levels if level != "none")
    if reasoning.get("mandatory") is False:
        levels = ("none",) + levels
    default: str | None = None
    if reasoning.get("default_enabled") is False and "none" in levels:
        default = "none"
    elif isinstance(reasoning.get("default_effort"), str):
        candidate = reasoning["default_effort"].strip().lower()
        default = candidate if candidate in levels else None
    return levels, default


def resolve_thinking_effort(spec: "ModelSpec | None", requested) -> str | None:
    """The thinking level a turn should run at: ``requested`` when the model
    lists it in ``thinking_efforts``, else ``None`` (the model's default).
    Never raises -- an unknown model or a level the catalog no longer
    advertises just falls back to the default."""
    if spec is None or not isinstance(requested, str):
        return None
    level = requested.strip().lower()
    return level if level and level in spec.thinking_efforts else None


# ---------------------------------------------------------------------------
# Model resolution
# ---------------------------------------------------------------------------

# Vertex model families, keyed by LLMProvider name, with the server_config
# section that must carry a project id for the family to count as
# configured and the label shown in pickers/admin cards.
VERTEX_FAMILIES: dict[str, dict[str, str]] = {
    "anthropic": {"section": "anthropic", "label": "Claude on Vertex"},
    "gemini": {"section": "gemini_vertex", "label": "Gemini on Vertex"},
}


@dataclass(frozen=True)
class ModelSpec:
    """Everything the app needs to know about one selectable model.

    ``id`` is the stored/qualified id (what conversations, routines and
    user defaults carry); ``wire_id`` is what goes in the API request.
    ``enabled`` reflects the admin toggle (Vertex disabled set / instance
    model flag); ``listed`` is False for an instance model the admin has
    removed from its instance but that old conversations still reference.
    """
    id: str
    wire_id: str
    provider: str
    backend: str
    display_name: str
    provider_label: str
    max_input_tokens: int
    max_output_tokens: int
    instance_id: str | None = None
    deprecated: bool = False
    discontinued_on: str | None = None
    enabled: bool = True
    listed: bool = True
    vertex_region: str | None = None
    # The thinking level the model runs at when the conversation picks none
    # (see the registry notes), and the levels a user may pick instead --
    # empty when the model offers no choice. Vertex models take both from
    # the registry entry; instance models derive them from the ``reasoning``
    # object of their catalog snapshot (thinking_efforts_from_reasoning).
    thinking_effort: str | None = None
    thinking_efforts: tuple[str, ...] = field(default_factory=tuple)
    refusal_fallback_models: tuple[str, ...] = field(default_factory=tuple)
    # NEAR AI models only: "enclave" (NEAR's own hardware-attested TEE
    # fleet) or "proxy" (relayed to a third party), from the catalog
    # snapshot. Informational -- a badge in Settings, enforced nowhere.
    tee: str | None = None

    @property
    def family(self) -> str | None:
        """Vertex family key (``anthropic`` / ``gemini_vertex``); None otherwise."""
        if self.instance_id is not None:
            return None
        return VERTEX_FAMILIES[self.provider]["section"]


def _vertex_spec(model_id: str, entry: dict, disabled: set[str]) -> ModelSpec:
    provider = entry["provider"]
    return ModelSpec(
        id=model_id,
        wire_id=entry.get("vertex_model_id", model_id),
        provider=provider,
        backend="vertex",
        display_name=entry.get("display_name", model_id),
        provider_label=VERTEX_FAMILIES[provider]["label"],
        max_input_tokens=entry.get("max_input_tokens", 0),
        max_output_tokens=entry.get("max_output_tokens", 8192),
        deprecated=bool(entry.get("deprecated")) or is_discontinued(entry),
        discontinued_on=entry.get("discontinued_on"),
        enabled=model_id not in disabled,
        vertex_region=entry.get("vertex_region"),
        thinking_effort=entry.get("thinking_effort"),
        thinking_efforts=normalize_thinking_efforts(entry.get("thinking_efforts")),
        refusal_fallback_models=tuple(entry.get("refusal_fallback_models") or ()),
    )


def _instance_spec(instance: dict, model: dict | None, wire_id: str) -> ModelSpec:
    from config.inference_providers import (
        DEFAULT_INSTANCE_CONTEXT_LENGTH,
        DEFAULT_INSTANCE_MAX_OUTPUT_TOKENS,
        INSTANCE_KINDS,
        MAX_INSTANCE_OUTPUT_TOKENS,
        qualify_model_id,
    )

    kind = INSTANCE_KINDS[instance["kind"]]
    model = model or {}
    max_output = model.get("max_completion_tokens") or DEFAULT_INSTANCE_MAX_OUTPUT_TOKENS
    thinking_efforts, thinking_effort = thinking_efforts_from_reasoning(model.get("reasoning"))
    return ModelSpec(
        id=qualify_model_id(instance["id"], wire_id),
        wire_id=wire_id,
        provider=kind["provider"],
        backend=kind["backend"],
        display_name=model.get("name") or wire_id,
        provider_label=instance["label"],
        max_input_tokens=model.get("context_length") or DEFAULT_INSTANCE_CONTEXT_LENGTH,
        max_output_tokens=min(max_output, MAX_INSTANCE_OUTPUT_TOKENS),
        instance_id=instance["id"],
        enabled=bool(model) and model.get("enabled", True),
        listed=bool(model),
        thinking_effort=thinking_effort,
        thinking_efforts=thinking_efforts,
        tee=model.get("tee"),
    )


def _strip_model_date_suffix(model_id: str) -> str:
    """``claude-haiku-4-5-20251001`` -> ``claude-haiku-4-5``; a Vertex
    ``claude-haiku-4-5@20251001`` -> ``claude-haiku-4-5``; others unchanged."""
    base = model_id.partition("@")[0]
    head, sep, tail = base.rpartition("-")
    if sep and len(tail) == 8 and tail.isdigit():
        return head
    return base


def registry_entry_for_wire_id(provider: str, wire_id: str) -> tuple[str, dict] | None:
    """The ``(registry id, entry)`` of ``provider`` whose Vertex model id
    names the same model as a vendor-API ``wire_id``, or None.

    The direct-API instance kinds (``anthropic`` / ``gemini`` in
    ``INSTANCE_KINDS``) serve the same models as the Vertex registry under
    the vendor's own ids -- ``claude-sonnet-5`` or the dated
    ``claude-sonnet-5-20260801`` on the Claude API, ``gemini-3.8-flash`` on
    the Gemini API -- so their catalogs and the cost reports borrow the
    registry entry's limits, thinking levels and list prices. Matches the
    registry key or the entry's ``vertex_model_id`` with any ``@date`` /
    ``-YYYYMMDD`` suffix dropped on both sides; a wire id no entry covers
    (a brand-new model) is simply unknown to the registry.
    """
    wanted = _strip_model_date_suffix(wire_id.strip())
    if not wanted:
        return None
    for registry_id, entry in MODEL_REGISTRY.items():
        if entry.get("provider") != provider:
            continue
        candidates = {registry_id, _strip_model_date_suffix(entry.get("vertex_model_id", registry_id))}
        if wanted in candidates:
            return registry_id, entry
    return None


def reasoning_from_registry_entry(entry: dict) -> dict | None:
    """The OpenRouter-shaped ``reasoning`` object (what instance model
    snapshots carry, see :func:`thinking_efforts_from_reasoning`) that
    reproduces a registry entry's thinking levels: its ``thinking_efforts``
    minus ``none`` as ``supported_efforts``, ``mandatory`` unless ``none``
    is offered, and ``thinking_effort`` as the default. None for an entry
    without a thinking sublevel."""
    levels = normalize_thinking_efforts(entry.get("thinking_efforts"))
    if not levels:
        return None
    reasoning: dict = {
        "supported_efforts": [level for level in levels if level != "none"],
        "mandatory": "none" not in levels,
    }
    default = entry.get("thinking_effort")
    if isinstance(default, str) and default in levels:
        reasoning["default_effort"] = default
        reasoning["default_enabled"] = default != "none"
    return reasoning


def resolve_model(model_id: str) -> ModelSpec | None:
    """Resolve any stored model id to its spec; None when unknown.

    Order: the Vertex registry (bare ids), then ``<instance_id>:<wire_id>``
    against the configured instances (a model the instance no longer lists
    still resolves, unlisted and disabled, so old conversations keep their
    provider), then a bare legacy OpenRouter id mapped onto the
    ``openrouter`` instance. An id whose instance does not exist is unknown.
    """
    from config.inference_providers import (
        canonical_model_id,
        get_instance,
        split_model_id,
        vertex_disabled_models,
    )

    if not isinstance(model_id, str) or not model_id:
        return None
    entry = MODEL_REGISTRY.get(model_id)
    if entry is not None:
        return _vertex_spec(model_id, entry, vertex_disabled_models())
    instance_id, wire_id = split_model_id(canonical_model_id(model_id))
    if instance_id is None:
        return None
    instance = get_instance(instance_id)
    if instance is None:
        return None
    listed = next((m for m in instance["models"] if m["id"] == wire_id), None)
    return _instance_spec(instance, listed, wire_id)


def list_model_specs() -> list[ModelSpec]:
    """Every known model: registry order, then each instance's models in
    admin order. Includes deprecated and disabled models (for lookups)."""
    from config.inference_providers import load_inference_config

    config = load_inference_config()
    disabled = set(config["vertex"]["disabled_models"])
    specs = [_vertex_spec(mid, entry, disabled) for mid, entry in MODEL_REGISTRY.items()]
    for instance in config["instances"]:
        for model in instance["models"]:
            specs.append(_instance_spec(instance, model, model["id"]))
    return specs


def get_provider_for_model(model_id: str) -> str:
    """Return the provider name for a model id.

    Returns:
        Provider name string: 'gemini', 'anthropic', or 'openrouter'.

    Raises:
        ValueError: If the model id is unknown.
    """
    spec = resolve_model(model_id)
    if spec is None:
        raise ValueError(
            f"Unknown model: {model_id}. "
            f"Valid models: {[s.id for s in list_model_specs() if not s.deprecated]}"
        )
    return spec.provider


def get_backend_for_model(model_id: str) -> str | None:
    """Return the SDK transport backend label for cost analytics.

    Vertex-served models (the registry's Gemini and Anthropic models)
    resolve to ``"vertex"``; instance-served models to their kind's backend
    label (``"anthropic"`` / ``"gemini"`` for the vendors' own APIs,
    ``"openai"``, ``"bedrock"``, ``"openrouter"``, ``"fireworks"``,
    ``"nearai"``, ``"trustedrouter"``, ``"local"``). Historical analytics
    rows recorded under ``"genapi"`` keep that label in the DB. ``None``
    for unknown models so callers can record without raising.
    """
    spec = resolve_model(model_id)
    return spec.backend if spec else None


def get_model_display_name(model_id: str) -> str:
    """Human-readable name, falling back to the raw id for unknown models."""
    spec = resolve_model(model_id)
    return spec.display_name if spec else model_id


def get_max_input_tokens(model_id: str) -> int:
    """Context-window ceiling, 0 for unknown models."""
    spec = resolve_model(model_id)
    return spec.max_input_tokens if spec else 0


def model_instance_id(model_id: str) -> str | None:
    """The instance qualifier of a stored model id (None for Vertex ids and
    bare legacy OpenRouter ids). A pure parse -- never raises -- so call
    sites can pass it to :func:`get_provider_instance` unconditionally."""
    from config.inference_providers import split_model_id

    return split_model_id(model_id)[0]


def _instance_credentialed(instance_id: str, cache: dict[str, bool]) -> bool:
    from config.inference_providers import get_instance, instance_configured

    if instance_id not in cache:
        instance = get_instance(instance_id)
        cache[instance_id] = instance is not None and instance_configured(instance)
    return cache[instance_id]


def session_state_group(model_or_spec: "str | ModelSpec | None") -> str | None:
    """API session-state compatibility class for a model, or ``None`` if unknown.

    Two models in the same class can share a serialized ``sdk_history.json``
    session across a mid-conversation switch or retirement replacement without
    losing history or failing API signature checks:

    - ``openrouter`` -- every OpenAI chat-completions model (OpenRouter,
      OpenAI, Fireworks, NEAR AI, TrustedRouter, self-hosted OpenAI/Ollama):
      plain OpenAI-format JSON messages with no provider-bound signatures.
    - ``gemini:vertex`` -- Gemini models on Vertex AI (thought signatures are
      portable within Vertex, NOT across the Vertex / Developer API border).
    - ``gemini:instance:<id>`` -- Gemini Developer API models on the same
      configured instance.
    - ``anthropic:vertex`` -- Claude models on Vertex AI (thinking blocks are
      replayed or safely dropped server-side within Vertex, NOT portable to
      the direct Anthropic API).
    - ``anthropic:instance:<id>`` -- Claude models on the same direct
      Anthropic API instance (newer Claude thinking blocks are account-bound).
    """
    spec = resolve_model(model_or_spec) if isinstance(model_or_spec, str) else model_or_spec
    if spec is None:
        return None
    if spec.provider == "openrouter":
        return "openrouter"
    if spec.instance_id is None:
        return f"{spec.provider}:vertex"
    return f"{spec.provider}:instance:{spec.instance_id}"


def are_models_session_compatible(source_model: str, target_model: str) -> bool:
    """True when ``target_model`` can seamlessly continue an API session
    started on ``source_model``."""
    g1 = session_state_group(source_model)
    g2 = session_state_group(target_model)
    return g1 is not None and g1 == g2


def get_configured_models() -> list[str]:
    """Return the model ids that are enabled AND whose credentials appear
    configured.

    This is a config-presence check, not a live probe:

    - Vertex models need their family's ``vertex_project_id`` (Gemini:
      ``gemini_vertex``, Anthropic: ``anthropic``) and must not be in the
      admin's Vertex disabled set.
    - Instance models need their instance configured (an API key in the
      credential store for OpenRouter, a base URL for a self-hosted
      endpoint -- ``instance_configured()``) and their per-model
      ``enabled`` flag.

    Deprecated Vertex models and admin-retired models are excluded regardless:
    they remain resolvable (existing conversations/routines keep working or
    substitute their configured replacement) but must not be offered for new
    selection. That includes models whose ``discontinued_on`` date has passed
    (no longer runnable at all).

    This is the universe the health sweeps check (``run_startup_checks``);
    the picker goes through :func:`get_available_models`, which additionally
    drops models with a failing health verdict. Order matches
    :func:`list_model_specs`.
    """
    from config.model_selection import is_model_retired, read_retired_models
    from config.server_config import load_server_config

    server_config = load_server_config()
    retired = read_retired_models()
    key_cache: dict[str, bool] = {}
    configured = []
    for spec in list_model_specs():
        if spec.deprecated or not spec.enabled or is_model_retired(spec.id, retired):
            continue
        if spec.instance_id is None:
            section = VERTEX_FAMILIES[spec.provider]["section"]
            if server_config[section]["vertex_project_id"]:
                configured.append(spec.id)
        elif _instance_credentialed(spec.instance_id, key_cache):
            configured.append(spec.id)
    return configured


def get_available_models() -> list[str]:
    """Return the model ids that are configured AND not known-unhealthy.

    Starts from :func:`get_configured_models` and drops every model whose
    latest verdict in the model-health store (``chat/llm/health.py``) is a
    failure. A model that was never checked -- e.g. right after boot while
    the startup sweep is still running, or when ``data/model_health.json``
    was deleted -- stays included: only a recorded failing check hides a
    model, so an absent verdict can never empty the picker.

    Health only filters *selection* (the frontend model picker via
    GET /app/api/config); existing conversations and routines on an
    unhealthy model keep running and fail at the provider, same as before.
    Recovery is automatic: the startup sweep, admin per-model rechecks, and
    the post-credential-save recheck all update the store, and this function
    re-reads it on every call.
    """
    from chat.llm.health import get_model_health_store

    statuses = get_model_health_store().get_all()
    return [
        model_id
        for model_id in get_configured_models()
        # Only an explicit failing verdict hides a model; a missing or
        # malformed entry keeps it visible.
        if (statuses.get(model_id) or {}).get("ok") is not False
    ]


def public_model_catalog() -> list[dict]:
    """Model metadata for the frontend (``models`` on GET /app/api/config).

    Every known model incl. deprecated/disabled/retired ones, so the UI can
    still label, size, and remap old conversations; selection is governed
    separately by ``available_models``. Each entry also carries the thinking
    levels the composer's model menu offers for the model
    (``thinking_efforts``, with ``default_thinking_effort`` the one a
    conversation runs at when none is picked) and the admin's Model Selection
    settings (``config/model_selection.py``): the private and public top-level
    menu slots + ``descriptor``, the level a slotted pick is fixed to
    (``slot_effort``, cleared when the model no longer lists it), the
    ``allow_private`` / ``allow_public`` usage flags, and retirement metadata
    (``retired``, ``replacement_model``).
    """
    from config.model_selection import (
        is_model_retired,
        read_model_selection,
        read_retired_models,
        replacement_for,
        selection_for,
    )

    selection = read_model_selection()
    retired = read_retired_models()
    catalog = []
    seen: set[str] = set()
    for spec in list_model_specs():
        seen.add(spec.id)
        entry = selection_for(spec.id, selection)
        is_retired = is_model_retired(spec.id, retired)
        catalog.append({
            "id": spec.id,
            "display_name": spec.display_name,
            "provider": spec.provider,
            "provider_label": spec.provider_label,
            "max_input_tokens": spec.max_input_tokens,
            "deprecated": spec.deprecated,
            "retired": is_retired,
            "replacement_model": replacement_for(spec.id, retired),
            "thinking_efforts": list(spec.thinking_efforts),
            "default_thinking_effort": spec.thinking_effort,
            "slot": None if is_retired else entry["slot"],
            "public_slot": None if is_retired else entry["public_slot"],
            "descriptor": entry["descriptor"],
            "slot_effort": resolve_thinking_effort(spec, entry["slot_effort"]),
            "allow_private": entry["allow_private"],
            "allow_public": entry["allow_public"],
        })
    # Also surface any retired model not present in list_model_specs()
    # (e.g. an instance model that was removed from Inference Providers after
    # conversations already used it), so the frontend still knows its name and
    # configured replacement.
    for retired_id in retired:
        if retired_id in seen:
            continue
        seen.add(retired_id)
        spec = resolve_model(retired_id)
        catalog.append({
            "id": retired_id,
            "display_name": spec.display_name if spec else retired_id,
            "provider": spec.provider if spec else "openrouter",
            "provider_label": spec.provider_label if spec else "",
            "max_input_tokens": spec.max_input_tokens if spec else 0,
            "deprecated": True,
            "retired": True,
            "replacement_model": replacement_for(retired_id, retired),
            "thinking_efforts": [],
            "default_thinking_effort": None,
            "slot": None,
            "public_slot": None,
            "descriptor": "",
            "slot_effort": None,
            "allow_private": True,
            "allow_public": True,
        })
    return catalog


# ---------------------------------------------------------------------------
# Provider singletons
# ---------------------------------------------------------------------------

_provider_instances: dict[tuple[str, str | None], Any] = {}


def get_provider_instance(provider_name: str, instance_id: str | None = None) -> "LLMProvider":
    """Return the LLMProvider singleton for ``(provider_name, instance_id)``.

    The Vertex providers (``gemini``, ``anthropic`` with ``instance_id=None``)
    are single objects serving the registry models over ADC. With an
    ``instance_id`` the same provider names select the direct-API variants
    for the models of an ``anthropic`` / ``gemini`` provider instance
    (``AnthropicApiProvider`` / ``GeminiApiProvider``, one object per
    instance, each reading its own API key). Instance-backed
    OpenAI-compatible providers (``openrouter``) get one object per
    configured instance, each reading its own key/endpoint;
    ``instance_id=None`` selects the legacy ``openrouter`` instance so
    callers that only know the provider name keep working. A self-hosted
    instance whose API type is ``ollama`` gets the native-transport
    ``OllamaProvider`` subclass instead of the openai-SDK
    ``OpenRouterProvider`` (the admin endpoint drops the cached object when
    the API type changes). Lazily created.

    Raises:
        ValueError: If the provider name is unknown.
    """
    from config.inference_providers import LEGACY_OPENROUTER_INSTANCE_ID, get_instance

    if provider_name == "openrouter" and instance_id is None:
        instance_id = LEGACY_OPENROUTER_INSTANCE_ID

    key = (provider_name, instance_id)
    if key in _provider_instances:
        return _provider_instances[key]

    if provider_name == "gemini":
        if instance_id is None:
            from chat.llm.gemini_provider import GeminiProvider
            instance = GeminiProvider()
        else:
            from chat.llm.gemini_provider import GeminiApiProvider
            instance = GeminiApiProvider(instance_id)
    elif provider_name == "anthropic":
        if instance_id is None:
            from chat.llm.anthropic_provider import AnthropicProvider
            instance = AnthropicProvider()
        else:
            from chat.llm.anthropic_provider import AnthropicApiProvider
            instance = AnthropicApiProvider(instance_id)
    elif provider_name == "openrouter":
        configured = get_instance(instance_id)
        if configured is not None and configured.get("api_type") == "ollama":
            from chat.llm.ollama_provider import OllamaProvider
            instance = OllamaProvider(instance_id)
        elif configured is not None and configured.get("kind") == "bedrock":
            from chat.llm.bedrock_provider import BedrockProvider
            instance = BedrockProvider(instance_id)
        else:
            from chat.llm.openrouter_provider import OpenRouterProvider
            instance = OpenRouterProvider(instance_id)
    else:
        raise ValueError(
            f"Unknown provider: {provider_name}. "
            "Valid providers: gemini, anthropic, openrouter"
        )
    _provider_instances[key] = instance
    return instance


def drop_provider_instance(provider_name: str, instance_id: str | None) -> None:
    """Forget a cached provider object (after its instance is deleted)."""
    _provider_instances.pop((provider_name, instance_id), None)


def reset_provider_client_caches() -> None:
    """Drop cached SDK clients on providers that support it.

    Called when inference-provider credentials change through the admin UI so
    the new credentials take effect without a server restart. Providers opt in
    by implementing ``reset_cached_clients()``.
    """
    for instance in _provider_instances.values():
        reset = getattr(instance, "reset_cached_clients", None)
        if callable(reset):
            reset()


def get_provider_for_model_instance(model_id: str) -> "LLMProvider":
    """Return the provider object that serves ``model_id``.

    Combines :func:`resolve_model` and :func:`get_provider_instance`.

    Raises:
        ValueError: If the model id is unknown.
    """
    spec = resolve_model(model_id)
    if spec is None:
        raise ValueError(f"Unknown model: {model_id}")
    return get_provider_instance(spec.provider, spec.instance_id)
