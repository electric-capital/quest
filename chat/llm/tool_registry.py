"""Declarative ToolDefinition descriptor and unified ToolRegistry for core tools.

Brings core tools onto the same single-source-of-truth pattern that plugins
already use (``config/plugin_types.py:PluginTool``): each core tool is declared
once as a :class:`ToolDefinition` in its domain module under
``chat/llm/tools/``, carrying its schema, handler reference, routing mode,
prompt tier, service gate, mutation flag, workspace scope, capability gate,
public/script allowlist opt-ins, and optional AutoProject spec override.

Every derived surface -- ``TOOL_CALL_REGISTRY``, ``TOOL_CALL_HANDLERS``,
``DIRECT_TOOL_HANDLERS``, provider tool lists, system-prompt dynamic-tool
exclusions, dispatch authorization backstops, ``SCRIPT_TOOL_CALL_ALLOWLIST``,
and ``"Unknown tool"`` suggestions -- reads from :data:`TOOL_REGISTRY` +
:class:`~chat.llm.run_profiles.RunProfile`, eliminating prompt-vs-dispatch
drift structurally.
"""

from __future__ import annotations

import copy
import importlib
import json
from dataclasses import dataclass
from typing import Any, Callable, Literal

from chat.llm.base import ToolSpec
from chat.llm.run_profiles import RunProfile


ToolRouting = Literal["tool_call", "tool_call_direct", "direct", "loop"]
ToolScope = Literal[
    None,
    "standalone_workspace",
    "project_only",
    "scheme_file",
    "autoproject_only",
]
ToolCapability = Literal[
    None,
    "wait_handles",
    "service_connections",
    "suggestions",
    "conversation_naming",
    "usage_stats",
    "video_rendering",
]

# Core-owned public-allowlist entries whose implementation was migrated into
# an in-tree plugin (config/plugins.py:_PUBLIC_ALLOWLIST_MIGRATED_TOOLS).
# Keeping this here preserves the invariant that plugins cannot extend the
# public allowlist on their own.
PUBLIC_ALLOWLIST_MIGRATED_TOOLS: frozenset[str] = frozenset({
    "send_slack_dm_to_self",
})

# System skills whose mutating tools are Quest artifact writes (Quest Docs and
# Quest Tables), hidden from read_only_artifacts profiles (sub-agents, scripts,
# inference_api, user_subagent).
_ARTIFACT_WRITE_SKILLS: frozenset[str] = frozenset({
    "system:quest_docs",
    "system:tables",
})


@dataclass(frozen=True)
class ToolDefinition:
    """Single declarative specification of one core tool.

    Attributes:
        name: Canonical tool name (must equal ``spec["name"]``).
        spec: Provider-agnostic JSON Schema :class:`ToolSpec`.
        routing: How the model invokes this tool:
            - ``"tool_call"``: dynamic tool invoked through ``tool_call``.
            - ``"tool_call_direct"``: dynamic tool in ``TOOL_CALL_REGISTRY``
              that is also accepted by bare name in ``DIRECT_TOOL_HANDLERS``.
            - ``"direct"``: declared in ``BASE_TOOLS``, dispatched directly
              (handler may be ``None`` for HTTP proxy tools ``curl_proxy_*``
              and for ``tool_call`` itself).
            - ``"loop"``: declared on specific run profiles and handled by
              the conversation / sub-agent turn loop (``TURN_TOOL_HANDLERS``).
        handler: Async handler callable ``(ToolContext, dict) -> ToolResult``,
            a lazy ``"module.path:attr"`` reference resolved when dispatch
            tables are materialized, or ``None`` for loop / HTTP-proxy tools.
        core: Prompt tier flag -- documented in full in every non-public
            prompt's Dynamic Tools section (mutually exclusive with ``skill``).
        skill: System skill id (``"system:<name>"``) documenting this tool
            (mutually exclusive with ``core``).
        requires_service: Optional ``connected_services`` / pseudo-service key
            gating prompt advertisement.
        mutating: True if the tool changes external or persistent artifact
            state without an approval card (refused in ``read_only_external``
            runs such as inference API and cross-user subagents).
        scope: Workspace/context scoping rule:
            - ``None``: available in all workspace scopes.
            - ``"standalone_workspace"``: the four ``*_workspace_file`` tools
              (hidden from project/AutoProject prompts; stay dispatchable for
              replayed transcripts).
            - ``"project_only"``: project-only tools (``project_db_query``,
              ``project_memory_*``).
            - ``"scheme_file"``: the five scheme-qualified file tools
              (offered in both project conversations and AutoProject runs).
            - ``"autoproject_only"``: AutoProject run log read tools.
        capability: Optional :class:`RunProfile` capability required to
            advertise AND execute this tool.
        public_allowed: Explicit opt-in to the public allowlists (or public
            direct tools for ``routing="direct"``), narrowed by ``scope``: an
            ``"autoproject_only"`` tool is allowed in public AutoProject runs
            only, a ``"project_only"`` one in public projects only (see
            :meth:`ToolRegistry.public_tool_call_allowlist`).
        script_allowed: Explicit opt-in to ``SCRIPT_TOOL_CALL_ALLOWLIST``.
        autoproject_spec: Optional alternate :class:`ToolSpec` text rendered
            in AutoProject run prompts (``chat://`` + ``autoproject://``).
        defer_capability_check_to_handler: When True, central dispatch lets
            the tool's own handler run feature-gate checks before enforcing
            ``capability`` (used by ``suggest_doc_note``, whose closed gate
            must return ``doc_notes_disabled`` uniformly for every run kind).
    """

    name: str
    spec: ToolSpec
    routing: ToolRouting = "tool_call"
    handler: Callable | str | None = None
    core: bool = False
    skill: str | None = None
    requires_service: str | None = None
    mutating: bool = False
    scope: ToolScope = None
    capability: ToolCapability = None
    public_allowed: bool = False
    script_allowed: bool = False
    autoproject_spec: ToolSpec | None = None
    defer_capability_check_to_handler: bool = False

    def __post_init__(self) -> None:
        if not self.name or self.spec.get("name") != self.name:
            raise ValueError(
                f"ToolDefinition name {self.name!r} does not match "
                f"spec['name']={self.spec.get('name')!r}"
            )
        if self.routing in ("tool_call", "tool_call_direct"):
            if bool(self.core) == bool(self.skill):
                raise ValueError(
                    f"Dynamic tool {self.name!r} must set exactly one of "
                    "core=True or skill='system:...'"
                )

    def materialized_spec(self) -> ToolSpec:
        """Build the stamped :class:`ToolSpec` dict placed in ``TOOL_CALL_REGISTRY``."""
        stamped: ToolSpec = copy.deepcopy(self.spec)
        if self.core:
            stamped["core"] = True
        elif self.skill:
            stamped["skill"] = self.skill
        if self.requires_service:
            stamped["requires_service"] = self.requires_service
        if self.mutating:
            stamped["mutating"] = True
        return stamped


def resolve_handler_ref(ref: Callable | str | None) -> Callable | None:
    """Resolve a ``ToolDefinition.handler`` (callable or ``'mod:attr'`` string)."""
    if ref is None or callable(ref):
        return ref
    mod_name, attr = ref.split(":", 1)
    module = importlib.import_module(mod_name)
    fn = getattr(module, attr)
    if not callable(fn):
        raise TypeError(f"Handler reference {ref!r} is not callable")
    return fn


def tool_is_advertised(spec: ToolSpec, connected_services: dict[str, bool] | None) -> bool:
    """Whether a prompt built for *connected_services* may name this tool.

    A spec's ``requires_service`` hides it until that key is truthy;
    ``None`` (unknown caller context) keeps the show-everything behavior.
    """
    required_service = spec.get("requires_service")
    if not required_service or connected_services is None:
        return True
    return bool(connected_services.get(required_service))


class ToolRegistry:
    """Unified registry of core (and plugin) tools driving prompts & dispatch."""

    def __init__(self) -> None:
        self._core_defs: dict[str, ToolDefinition] = {}
        # Live dynamic-tool spec map (shared with TOOL_CALL_REGISTRY). Plugins
        # and tests may also mutate this dict via register_tool_call_tool /
        # patch.dict, so query methods always consult it for membership & specs.
        self.tool_call_specs: dict[str, ToolSpec] = {}
        self.plugin_tool_names: set[str] = set()
        self.base_tools: list[ToolSpec] = []
        self.loop_defs: dict[str, ToolDefinition] = {}

    def register_core(self, td: ToolDefinition) -> None:
        """Register one core :class:`ToolDefinition` at import time."""
        if td.name in self._core_defs:
            raise RuntimeError(f"Duplicate core ToolDefinition: {td.name!r}")
        self._core_defs[td.name] = td
        if td.routing in ("tool_call", "tool_call_direct"):
            self.tool_call_specs[td.name] = td.materialized_spec()
        elif td.routing == "direct":
            self.base_tools.append(td.spec)
        elif td.routing == "loop":
            self.loop_defs[td.name] = td

    def register_core_many(self, defs: list[ToolDefinition] | tuple[ToolDefinition, ...]) -> None:
        for td in defs:
            self.register_core(td)

    def get_core(self, name: str) -> ToolDefinition | None:
        return self._core_defs.get(name)

    def core_dynamic_defs(self) -> list[ToolDefinition]:
        return [
            td for td in self._core_defs.values()
            if td.routing in ("tool_call", "tool_call_direct")
        ]

    # -- Derived static sets (single source of truth) -----------------------

    def core_tool_call_names(self) -> frozenset[str]:
        return frozenset(td.name for td in self.core_dynamic_defs() if td.core)

    def skill_documented_tools(self) -> dict[str, str]:
        return {
            td.name: td.skill
            for td in self.core_dynamic_defs()
            if td.skill is not None
        }

    def public_tool_call_allowlist(self, *, autoproject_run: bool = False) -> frozenset[str]:
        """Dynamic tools a public project's conversation may call, or with
        ``autoproject_run`` those a public AutoProject's run may call."""
        other_scope = "project_only" if autoproject_run else "autoproject_only"
        return frozenset(
            td.name for td in self.core_dynamic_defs()
            if td.public_allowed and td.scope != other_scope
        ) | PUBLIC_ALLOWLIST_MIGRATED_TOOLS

    def public_direct_tool_names(self) -> frozenset[str]:
        return frozenset(
            td.name for td in self._core_defs.values()
            if td.routing == "direct" and td.public_allowed
        )

    def script_tool_call_allowlist(self) -> frozenset[str]:
        return frozenset(
            td.name for td in self.core_dynamic_defs() if td.script_allowed
        )

    def project_only_tools(self) -> frozenset[str]:
        return frozenset(
            td.name for td in self.core_dynamic_defs()
            if td.scope in ("project_only", "scheme_file")
        )

    def scheme_file_tools(self) -> frozenset[str]:
        return frozenset(
            td.name for td in self.core_dynamic_defs()
            if td.scope == "scheme_file"
        )

    def autoproject_only_tools(self) -> frozenset[str]:
        return frozenset(
            td.name for td in self.core_dynamic_defs()
            if td.scope == "autoproject_only"
        )

    def project_hidden_workspace_tools(self) -> frozenset[str]:
        return frozenset(
            td.name for td in self.core_dynamic_defs()
            if td.scope == "standalone_workspace"
        )

    def autoproject_run_excluded_tools(self) -> frozenset[str]:
        return self.project_hidden_workspace_tools() | (
            self.project_only_tools() - self.scheme_file_tools()
        )

    def autoproject_run_file_tool_specs(self) -> dict[str, ToolSpec]:
        out: dict[str, ToolSpec] = {}
        for td in self.core_dynamic_defs():
            if td.autoproject_spec is not None:
                stamped: ToolSpec = copy.deepcopy(td.autoproject_spec)
                if td.core:
                    stamped["core"] = True
                elif td.skill:
                    stamped["skill"] = td.skill
                if td.requires_service:
                    stamped["requires_service"] = td.requires_service
                if td.mutating:
                    stamped["mutating"] = True
                out[td.name] = stamped
        return out

    def mutating_tool_call_tools(self) -> frozenset[str]:
        """Names of all live tool_call tools (core + plugin) flagged mutating."""
        return frozenset(
            name for name, spec in self.tool_call_specs.items()
            if spec.get("mutating")
        )

    # -- Handler table materialization (called by tool_dispatch.py) ---------

    def build_tool_call_handlers(self) -> dict[str, Callable]:
        handlers: dict[str, Callable] = {}
        for td in self.core_dynamic_defs():
            fn = resolve_handler_ref(td.handler)
            if fn is None:
                raise RuntimeError(f"Dynamic tool {td.name!r} has no handler")
            handlers[td.name] = fn
        return handlers

    def build_direct_tool_handlers(self) -> dict[str, Callable]:
        handlers: dict[str, Callable] = {}
        for td in self._core_defs.values():
            if td.routing in ("direct", "tool_call_direct") and td.handler is not None:
                fn = resolve_handler_ref(td.handler)
                if fn is not None:
                    handlers[td.name] = fn
        return handlers

    # -- Unified visibility & authorization resolver ------------------------

    def is_dynamic_tool_visible(
        self,
        name: str,
        profile: RunProfile,
        *,
        has_project: bool = False,
        is_autoproject_run: bool = False,
        connected_services: dict[str, bool] | None = None,
        script_allowlist: frozenset[str] | None = None,
    ) -> bool:
        """Whether dynamic tool *name* should be advertised / listed for this context.

        Single policy resolver driving system-prompt dynamic-tool sections,
        system-skill tool enumerations, and ``"Unknown tool"`` suggestions.
        """
        spec = self.tool_call_specs.get(name)
        if spec is None:
            return False

        td = self._core_defs.get(name)
        effective_autoproject = profile.is_autoproject or is_autoproject_run
        effective_project = has_project and not effective_autoproject

        # 1. Public allowlist (strict security boundary)
        if profile.is_public and name not in self.public_tool_call_allowlist(
            autoproject_run=effective_autoproject,
        ):
            return False

        # 2. Sandbox script allowlist
        if profile.is_script:
            allow = script_allowlist if script_allowlist is not None else self.script_tool_call_allowlist()
            if name not in allow:
                return False

        # 3. External mutation block (inference_api, user_subagent, read-only script)
        if profile.read_only_external and spec.get("mutating"):
            return False

        # 4. Artifact write block (sub_agent, inference_api, user_subagent, script)
        if (
            profile.read_only_artifacts
            and spec.get("mutating")
            and spec.get("skill") in _ARTIFACT_WRITE_SKILLS
        ):
            return False

        # 5. Capability gate (wait_handles, service_connections, suggestions, naming)
        if td is not None and not profile.allows_capability(td.capability):
            return False

        # 6. Workspace / scope rules
        if td is not None and td.scope is not None:
            if td.scope == "autoproject_only":
                if not effective_autoproject:
                    return False
            elif td.scope == "project_only":
                if not (effective_project or profile.is_public):
                    return False
            elif td.scope == "scheme_file":
                if not (effective_project or effective_autoproject or profile.is_public):
                    return False
            elif td.scope == "standalone_workspace":
                # Hidden from prompts whenever the conversation has two file spaces
                # (project or AutoProject); stays dispatchable for replayed calls.
                if effective_project or effective_autoproject:
                    return False

        # 7. Service / feature-gate advertisement
        if not tool_is_advertised(spec, connected_services):
            return False

        return True

    def excluded_dynamic_tools(
        self,
        profile: RunProfile,
        *,
        has_project: bool = False,
        is_autoproject_run: bool = False,
        connected_services: dict[str, bool] | None = None,
        extra_exclude: set[str] | frozenset[str] | None = None,
    ) -> set[str]:
        """Set of ``TOOL_CALL_REGISTRY`` names NOT visible in this context."""
        excluded = {
            name for name in self.tool_call_specs
            if not self.is_dynamic_tool_visible(
                name,
                profile,
                has_project=has_project,
                is_autoproject_run=is_autoproject_run,
                connected_services=connected_services,
            )
        }
        if extra_exclude:
            excluded |= set(extra_exclude)
        return excluded

    def available_dynamic_tools(
        self,
        profile: RunProfile,
        *,
        has_project: bool = False,
        is_autoproject_run: bool = False,
        connected_services: dict[str, bool] | None = None,
        script_allowlist: frozenset[str] | None = None,
    ) -> list[str]:
        """Sorted list of dynamic tool names permitted/advertised in this context."""
        return sorted(
            name for name in self.tool_call_specs
            if self.is_dynamic_tool_visible(
                name,
                profile,
                has_project=has_project,
                is_autoproject_run=is_autoproject_run,
                connected_services=connected_services,
                script_allowlist=script_allowlist,
            )
        )

    def check_dynamic_tool_dispatch(
        self,
        name: str,
        profile: RunProfile,
        *,
        has_project: bool = False,
        is_autoproject_run: bool = False,
        connected_services: dict[str, bool] | None = None,
    ) -> str | None:
        """Enforce *profile* policy on a dynamic tool dispatch call.

        Returns a JSON error string if the call is forbidden, or ``None`` if
        dispatch may proceed to the handler. Checks run in security-boundary
        order: public allowlist -> read_only_external -> capability gate.
        """
        # 1. Public allowlist (hard security boundary)
        if profile.is_public and name and name not in self.public_tool_call_allowlist(
            autoproject_run=profile.is_autoproject or is_autoproject_run,
        ):
            offered = self.available_dynamic_tools(
                profile,
                has_project=has_project,
                is_autoproject_run=is_autoproject_run,
                connected_services=connected_services,
            )
            available = ", ".join(offered)
            return json.dumps({
                "error": (
                    f"Tool '{name}' is not available in "
                    f"{profile.public_scope_label}. Available dynamic tools: {available}."
                ),
            })

        # 2. Read-only external mutation block (inference_api / user_subagent)
        if profile.read_only_external and name and name in self.mutating_tool_call_tools():
            run_label = "cross-user subagent" if profile.is_user_subagent else "inference API"
            return json.dumps({
                "error": (
                    f"Tool '{name}' is not available in {run_label} "
                    "runs: it changes external state and these runs "
                    "are read-only. Report what the caller should do "
                    "instead in the final response."
                ),
            })

        # 3. Profile capability gate (wait_handles, service_connections,
        #    suggestions, conversation_naming). Tools with
        #    defer_capability_check_to_handler=True (suggest_doc_note) enforce
        #    the same profile flag inside the handler right after checking
        #    their feature gate so closed-gate errors stay uniform.
        td = self._core_defs.get(name)
        if (
            td is not None
            and td.capability is not None
            and not td.defer_capability_check_to_handler
            and not profile.allows_capability(td.capability)
        ):
            return json.dumps({
                "error": profile.capability_denial_message(name, td.capability),
            })

        return None


# Singleton core + plugin tool registry populated by chat/llm/tool_schemas.py
TOOL_REGISTRY = ToolRegistry()
