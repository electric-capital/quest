"""Canonical tool schema facade backed by ToolRegistry and RunProfile.

All core tool definitions live in domain modules under ``chat/llm/tools/``
as declarative :class:`~chat.llm.tool_registry.ToolDefinition` descriptors
registered into :data:`~chat.llm.tool_registry.TOOL_REGISTRY`.

This module populates the singleton registry at import time, derives the
provider tool tiers from :class:`~chat.llm.run_profiles.RunProfile`, and
re-exports the canonical registry maps, allowlists, registration helpers,
prompt formatters, and provider converters (Gemini / Anthropic / OpenAI).
"""

from __future__ import annotations

import copy

from chat.llm.base import ToolSpec
from chat.llm.public_run_specs import public_run_tool_specs
from chat.llm.run_profiles import (
    AUTOPROJECT_PROFILE,
    INFERENCE_API_PROFILE,
    PUBLIC_ACTION_REQUEST_TYPES,
    PUBLIC_AUTOPROJECT_PROFILE,
    PUBLIC_PROFILE,
    PUBLIC_ROUTINE_PROFILE,
    PUBLIC_SYSTEM_SKILLS,
    ROUTINE_PROFILE,
    SLACK_PROFILE,
    SUB_AGENT_PROFILE,
    USER_SUBAGENT_PROFILE,
    WEB_PROFILE,
    RunProfile,
)
from chat.llm.tool_registry import TOOL_REGISTRY, tool_is_advertised
from chat.llm.tools import ALL_CORE_TOOL_DEFINITIONS
from chat.llm.tools.base_tools import TOOL_CALL_SPEC, _PUBLIC_LOAD_SKILLS
from chat.llm.tools.gmail import _GMAIL_ATTACHMENTS_SCHEMA
from chat.llm.tools.loop_tools import (
    ACTION_REQUEST_TYPE_ENUM,
    MAX_PARALLEL_TASKS,
    MAX_PARALLEL_TEMPLATE_TASKS,
    NESTED_SUB_AGENT_ALLOWED_MODELS,
    TEMPLATE_BATCH_ALLOWED_MODELS,
    _AGENT_TASK,
    _AGENT_TASK_NESTED,
    _AGENT_TASK_PARALLEL,
    _AGENT_TASK_PARALLEL_TEMPLATE,
    _AGENT_TASK_RESPONSE,
    _ASK_AUTOPROJECT_QUESTION,
    _COMPLETE_AUTOPROJECT_RUN,
    _CREATE_ACTION_REQUEST,
    _PUBLIC_AUTOPROJECT_CREATE_ACTION_REQUEST,
    _PUBLIC_COMPLETE_AUTOPROJECT_RUN,
    _PUBLIC_CREATE_ACTION_REQUEST,
    _PUBLIC_UPDATE_AUTOPROJECT_AGENT_BRIEF,
    _RETURN_FINAL_RESPONSE,
    _RETURN_TO_CALLER,
    _ROUTINE_COMPLETED,
    _SEND_SLACK_REPLY,
    _UPDATE_AUTOPROJECT_AGENT_BRIEF,
    register_action_request_type,
)


# Populate the singleton registry from all domain modules once at import time.
TOOL_REGISTRY.register_core_many(ALL_CORE_TOOL_DEFINITIONS)

# Live registry dicts / sets (shared object references with TOOL_REGISTRY so
# plugins and tests mutating them remain in sync).
TOOL_CALL_REGISTRY: dict[str, ToolSpec] = TOOL_REGISTRY.tool_call_specs
PLUGIN_TOOL_NAMES: set[str] = TOOL_REGISTRY.plugin_tool_names
BASE_TOOLS: list[ToolSpec] = TOOL_REGISTRY.base_tools

# Derived scope, prompt-tier, and allowlist sets (single source of truth).
CORE_TOOL_CALL_TOOLS: frozenset[str] = TOOL_REGISTRY.core_tool_call_names()
_SKILL_DOCUMENTED_TOOLS: dict[str, str] = TOOL_REGISTRY.skill_documented_tools()
PUBLIC_TOOL_CALL_ALLOWLIST: frozenset[str] = TOOL_REGISTRY.public_tool_call_allowlist()
PROJECT_ONLY_TOOL_CALL_TOOLS: frozenset[str] = TOOL_REGISTRY.project_only_tools()
SCHEME_FILE_TOOLS: frozenset[str] = TOOL_REGISTRY.scheme_file_tools()
AUTOPROJECT_ONLY_TOOL_CALL_TOOLS: frozenset[str] = TOOL_REGISTRY.autoproject_only_tools()
PROJECT_HIDDEN_WORKSPACE_TOOLS: frozenset[str] = TOOL_REGISTRY.project_hidden_workspace_tools()
AUTOPROJECT_RUN_EXCLUDED_TOOLS: frozenset[str] = TOOL_REGISTRY.autoproject_run_excluded_tools()
AUTOPROJECT_RUN_FILE_TOOL_SPECS: dict[str, ToolSpec] = TOOL_REGISTRY.autoproject_run_file_tool_specs()

PUBLIC_AUTOPROJECT_RUN_TOOL_SPECS: dict[str, ToolSpec] = {
    **AUTOPROJECT_RUN_FILE_TOOL_SPECS,
    **public_run_tool_specs({**TOOL_CALL_REGISTRY, **AUTOPROJECT_RUN_FILE_TOOL_SPECS}),
}

# Internal /api/* routes reachable through curl_proxy_post (main app) or
# from a sandbox container (sandbox tool API) that change state. Blocked
# for read_only_external runs alongside the mutating dynamic tools.
MUTATING_PROXY_PATHS: frozenset[str] = frozenset({
    "/api/gmail-simple/drafts",
    "/api/gmail-simple/send-self",
    "/api/reset-api-key",
})

# Public base tools (excludes load_skills, which uses _PUBLIC_LOAD_SKILLS).
_PUBLIC_BASE_TOOL_NAMES = {"tool_call", "run_script", "run_python"}


# ---------------------------------------------------------------------------
# Plugin dynamic-tool registration
# ---------------------------------------------------------------------------


def register_tool_call_tool(spec: ToolSpec) -> None:
    """Register a plugin-contributed tool into ``TOOL_CALL_REGISTRY``.

    Plugin tools are always documented by one of their plugin's system
    skills (``spec["skill"]``, stamped by the plugin loader from
    ``PluginTool.skill``) and never enter the core prompt tier.
    """
    name = spec.get("name", "")
    if not name:
        raise ValueError("Tool spec missing 'name'")
    if "parameters" not in spec:
        raise ValueError(f"Tool spec {name!r} missing 'parameters'")
    if name in TOOL_CALL_REGISTRY:
        raise ValueError(f"Tool already registered: {name!r}")
    if spec.get("core"):
        raise ValueError(f"Plugin tool {name!r} cannot be core; assign it to a system skill")
    if not spec.get("skill"):
        raise ValueError(f"Plugin tool {name!r} must declare 'skill' (a system skill id)")
    TOOL_CALL_REGISTRY[name] = spec
    PLUGIN_TOOL_NAMES.add(name)


def mutating_tool_call_tools() -> frozenset[str]:
    """Names of the tool_call-routed tools that change external state.

    Read from the live registry (plugins register at startup), so the
    result reflects every loaded plugin's ``PluginTool.mutating`` flag as
    well as the core definitions' ``mutating=True`` flag.
    """
    return TOOL_REGISTRY.mutating_tool_call_tools()


# ---------------------------------------------------------------------------
# Profile-driven provider tool tiers
# ---------------------------------------------------------------------------


def _build_provider_tools_for_profile(
    profile: RunProfile,
    *,
    can_nest: bool = False,
) -> list[ToolSpec]:
    """Assemble the provider-level tool declarations for *profile*."""
    if profile.is_public:
        tools: list[ToolSpec] = [
            t for t in BASE_TOOLS if t["name"] in _PUBLIC_BASE_TOOL_NAMES
        ]
        if profile.is_autoproject:
            return tools + [
                _PUBLIC_AUTOPROJECT_CREATE_ACTION_REQUEST,
                _PUBLIC_LOAD_SKILLS,
                _PUBLIC_COMPLETE_AUTOPROJECT_RUN,
                _ASK_AUTOPROJECT_QUESTION,
                _PUBLIC_UPDATE_AUTOPROJECT_AGENT_BRIEF,
            ]
        tools += [_PUBLIC_CREATE_ACTION_REQUEST, _PUBLIC_LOAD_SKILLS]
        if profile.is_routine:
            tools.append(_ROUTINE_COMPLETED)
        return tools

    tools = list(BASE_TOOLS)

    if profile.is_sub_agent:
        tools.append(_AGENT_TASK_RESPONSE)
        if can_nest:
            tools.append(_AGENT_TASK_NESTED)
        return tools

    if profile.is_user_subagent:
        tools.append(_RETURN_TO_CALLER)
        return tools

    if profile.is_inference_api:
        tools.append(_RETURN_FINAL_RESPONSE)
        return tools

    if profile.allow_sub_agent_spawn:
        tools.extend([
            _AGENT_TASK,
            _AGENT_TASK_PARALLEL,
            _AGENT_TASK_PARALLEL_TEMPLATE,
        ])

    if profile.allow_action_requests:
        tools.append(_CREATE_ACTION_REQUEST)

    if profile.is_slack:
        tools.append(_SEND_SLACK_REPLY)

    if profile.is_routine:
        tools.append(_ROUTINE_COMPLETED)

    if profile.is_autoproject:
        tools.extend([
            _COMPLETE_AUTOPROJECT_RUN,
            _ASK_AUTOPROJECT_QUESTION,
            _UPDATE_AUTOPROJECT_AGENT_BRIEF,
        ])

    return tools


# Canonical tool-tier constants derived directly from RunProfile.
SUB_AGENT_TOOLS: list[ToolSpec] = _build_provider_tools_for_profile(SUB_AGENT_PROFILE, can_nest=False)
SUB_AGENT_TOOLS_NESTED: list[ToolSpec] = _build_provider_tools_for_profile(SUB_AGENT_PROFILE, can_nest=True)
TOP_LEVEL_TOOLS: list[ToolSpec] = _build_provider_tools_for_profile(WEB_PROFILE)
SLACK_TOP_LEVEL_TOOLS: list[ToolSpec] = _build_provider_tools_for_profile(SLACK_PROFILE)
ROUTINE_TOP_LEVEL_TOOLS: list[ToolSpec] = _build_provider_tools_for_profile(ROUTINE_PROFILE)
AUTOPROJECT_RUN_TOOLS: list[ToolSpec] = _build_provider_tools_for_profile(AUTOPROJECT_PROFILE)
USER_SUBAGENT_TOOLS: list[ToolSpec] = _build_provider_tools_for_profile(USER_SUBAGENT_PROFILE)
INFERENCE_API_TOOLS: list[ToolSpec] = _build_provider_tools_for_profile(INFERENCE_API_PROFILE)
PUBLIC_TOOLS: list[ToolSpec] = _build_provider_tools_for_profile(PUBLIC_PROFILE)
PUBLIC_ROUTINE_TOOLS: list[ToolSpec] = _build_provider_tools_for_profile(PUBLIC_ROUTINE_PROFILE)
PUBLIC_AUTOPROJECT_RUN_TOOLS: list[ToolSpec] = _build_provider_tools_for_profile(PUBLIC_AUTOPROJECT_PROFILE)

_CANONICAL_PROFILE_TOOLS: dict[tuple[str, bool], list[ToolSpec]] = {
    (WEB_PROFILE.name, False): TOP_LEVEL_TOOLS,
    (SLACK_PROFILE.name, False): SLACK_TOP_LEVEL_TOOLS,
    (ROUTINE_PROFILE.name, False): ROUTINE_TOP_LEVEL_TOOLS,
    (AUTOPROJECT_PROFILE.name, False): AUTOPROJECT_RUN_TOOLS,
    (USER_SUBAGENT_PROFILE.name, False): USER_SUBAGENT_TOOLS,
    (INFERENCE_API_PROFILE.name, False): INFERENCE_API_TOOLS,
    (PUBLIC_PROFILE.name, False): PUBLIC_TOOLS,
    (PUBLIC_ROUTINE_PROFILE.name, False): PUBLIC_ROUTINE_TOOLS,
    (PUBLIC_AUTOPROJECT_PROFILE.name, False): PUBLIC_AUTOPROJECT_RUN_TOOLS,
    (SUB_AGENT_PROFILE.name, False): SUB_AGENT_TOOLS,
    (SUB_AGENT_PROFILE.name, True): SUB_AGENT_TOOLS_NESTED,
}


def provider_tools_for_profile(
    profile: RunProfile,
    *,
    can_nest: bool = False,
) -> list[ToolSpec]:
    """Return the provider-level tool declarations for *profile*.

    Returns the canonical cached tier list for standard profiles so sessions
    and tests observe stable list identity without per-turn reallocation.
    """
    cached = _CANONICAL_PROFILE_TOOLS.get((profile.name, bool(can_nest)))
    if cached is not None:
        return cached
    return _build_provider_tools_for_profile(profile, can_nest=can_nest)


# ---------------------------------------------------------------------------
# Prompt & skill-reference formatting helpers
# ---------------------------------------------------------------------------


def tools_for_skill(skill_id: str) -> list[str]:
    """Names of the registry tools documented by *skill_id*, in registry order."""
    return [
        name for name, spec in TOOL_CALL_REGISTRY.items()
        if spec.get("skill") == skill_id
    ]


def format_tool_call_doc(name: str, spec: ToolSpec) -> str:
    """One Markdown bullet documenting a tool_call tool: description and
    parameters (``intent_message`` left out -- tool_call handles it)."""
    desc = spec.get("description", "")
    params = spec.get("parameters", {})
    properties = params.get("properties", {})
    required = params.get("required", [])

    param_parts = []
    for pname, pschema in properties.items():
        if pname == "intent_message":
            continue
        pdesc = pschema.get("description", "")
        ptype = pschema.get("type", "string")
        req_marker = " (required)" if pname in required else ""
        param_parts.append(f"`{pname}` ({ptype}{req_marker}) -- {pdesc}")

    if param_parts:
        args_doc = " Arguments: " + "; ".join(param_parts) + "."
    else:
        args_doc = " No required arguments."
    return f"- **{name}** -- {desc}{args_doc}"


def render_tool_reference(skill_id: str) -> str:
    """The "Tool reference" section appended to a loaded system skill: the
    full documentation of every tool the skill owns, or "" when it owns
    none. Rendered from the live registry so it cannot drift from the
    specs dispatch validates against."""
    names = tools_for_skill(skill_id)
    if not names:
        return ""
    lines = [
        "## Tool reference",
        "",
        "These tools are called through "
        '`tool_call(tool_name="<name>", arguments={...})`:',
        "",
    ]
    for name in names:
        lines.append(format_tool_call_doc(name, TOOL_CALL_REGISTRY[name]))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Provider-specific description resolution & schema converters
# ---------------------------------------------------------------------------


def _apply_provider_descriptions(tools: list[ToolSpec], provider: str) -> list[ToolSpec]:
    """Return a copy of *tools* with provider-specific descriptions applied."""
    tools = copy.deepcopy(tools)
    for tool in tools:
        overrides = tool.pop("provider_descriptions", None)
        if overrides and provider in overrides:
            tool["description"] = overrides[provider]
    return tools


def _json_schema_type_to_gemini(json_type: str) -> str:
    """Map JSON Schema type strings to Gemini types.Schema type strings."""
    mapping = {
        "string": "STRING",
        "integer": "INTEGER",
        "number": "NUMBER",
        "boolean": "BOOLEAN",
        "object": "OBJECT",
        "array": "ARRAY",
    }
    return mapping.get(json_type, "STRING")


def _json_schema_to_gemini_schema(schema: dict):
    """Convert a JSON Schema dict to a Gemini types.Schema object."""
    from google.genai import types

    kwargs: dict = {"type": _json_schema_type_to_gemini(schema.get("type", "string"))}

    if "description" in schema:
        kwargs["description"] = schema["description"]

    if "enum" in schema:
        kwargs["enum"] = schema["enum"]

    if "properties" in schema:
        kwargs["properties"] = {
            name: _json_schema_to_gemini_schema(prop_schema)
            for name, prop_schema in schema["properties"].items()
        }

    if "required" in schema:
        kwargs["required"] = schema["required"]

    if "items" in schema:
        kwargs["items"] = _json_schema_to_gemini_schema(schema["items"])

    return types.Schema(**kwargs)


def to_gemini_declarations(tools: list[ToolSpec]) -> list:
    """Convert canonical tool specs to Gemini FunctionDeclaration objects."""
    from google.genai import types

    tools = _apply_provider_descriptions(tools, "gemini")
    declarations = []
    for tool in tools:
        params = tool.get("parameters", {})
        declarations.append(
            types.FunctionDeclaration(
                name=tool["name"],
                description=tool.get("description", ""),
                parameters=_json_schema_to_gemini_schema(params),
            )
        )
    return declarations


def to_anthropic_tools(tools: list[ToolSpec]) -> list[dict]:
    """Convert canonical tool specs to Anthropic tool definition dicts."""
    tools = _apply_provider_descriptions(tools, "anthropic")
    anthropic_tools = []
    for tool in tools:
        anthropic_tools.append({
            "name": tool["name"],
            "description": tool.get("description", ""),
            "input_schema": tool.get("parameters", {"type": "object", "properties": {}}),
        })
    return anthropic_tools


def to_openai_tools(tools: list[ToolSpec]) -> list[dict]:
    """Convert canonical tool specs to OpenAI function-tool definition dicts."""
    tools = _apply_provider_descriptions(tools, "openai")
    openai_tools = []
    for tool in tools:
        openai_tools.append({
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get(
                    "parameters", {"type": "object", "properties": {}}
                ),
            },
        })
    return openai_tools
