"""Declarative RunProfile policies for every agent run kind.

Every conversation run kind (web, public, public_routine, public_autoproject,
slack, routine, autoproject, user_subagent, inference_api, sub_agent, script)
is described once here as a frozen :class:`RunProfile` dataclass carrying explicit
capability flags.

Provider tool-tier assembly, system prompt dynamic-tool / skill builders,
turn-tool loop arms, and shared tool dispatch all consult the same resolved
:class:`RunProfile` instead of maintaining parallel boolean ladders and
exclusion-mask builders.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from db.models import ActionRequestType


# Action request types of public conversations: only cards for the public
# Quest Docs and Quest Tables of the conversation's own project or AutoProject
# may open there. Core-owned: plugins cannot extend it.
PUBLIC_ACTION_REQUEST_TYPES: frozenset[str] = frozenset({
    ActionRequestType.WRITE_DOC.value,
    ActionRequestType.CREATE_TABLE.value,
    ActionRequestType.CHANGE_TABLE_SCHEMA.value,
    ActionRequestType.WRITE_TABLE_ROWS.value,
})

# Code-owned system skills allowed in public conversations.
PUBLIC_SYSTEM_SKILLS: frozenset[str] = frozenset({
    "system:browser",
    "system:video",
})

CapabilityName = Literal[
    "wait_handles",
    "service_connections",
    "suggestions",
    "conversation_naming",
    "usage_stats",
    "video_rendering",
]


@dataclass(frozen=True)
class RunProfile:
    """Declarative capability policy for one agent run kind.

    Attributes:
        name: Canonical profile identifier (e.g. ``"web"``, ``"slack"``,
            ``"routine"``, ``"autoproject"``, ``"public"``, ``"public_routine"``,
            ``"public_autoproject"``, ``"user_subagent"``, ``"inference_api"``, ``"sub_agent"``,
            ``"script"``).
        artifact_run_kind: The ``chat.docs.access.RUN_KINDS`` value passed to
            the Quest Docs / Quest Tables access resolvers.
        is_public: Public isolation posture of a public project's
            conversations and a public AutoProject's runs (allowlist-only
            tools, internet-enabled sandbox, no internal services or user
            skills).
        read_only_external: Blocks approval-free mutating dynamic tools
            (``mutating_tool_call_tools()``) and ``MUTATING_PROXY_PATHS``.
        read_only_artifacts: Hides Quest Docs and Quest Tables write tools
            from prompts (their access rules also refuse them at dispatch).
        allow_action_requests: Whether ``create_action_request`` may be
            declared and invoked.
        allowed_action_request_types: ``None`` means all non-internal
            registered request types; a ``frozenset`` restricts to that exact
            allowlist (empty when ``allow_action_requests`` is False;
            :data:`PUBLIC_ACTION_REQUEST_TYPES` for public runs).
        allow_sub_agent_spawn: Whether ``agent_task*`` spawners may be
            declared and invoked (nested sub-agent spawning is controlled
            separately by ``can_nest``).
        allow_wait_handles: Whether ``wait_for_handles`` is permitted.
        allow_service_connections: Whether ``list_service_connections`` and
            ``request_service_connection`` are permitted.
        allow_suggestions: Whether non-blocking suggestions
            (``suggest_memory``, ``suggest_project_memory``,
            ``suggest_doc_note``) are permitted.
        allow_conversation_naming: Whether ``set_conversation_name`` is
            permitted.
        allow_personal_memories: Whether personal memories are loaded into
            the prompt.
        allow_video_rendering: Whether the ``video_render*`` tools are
            permitted (not in read-only runs, which end with their answer
            and leave nobody to collect a background render).
        is_slack: Slack-driven conversation (adds
            ``send_slack_reply_and_get_response``).
        is_routine: Routine conversation (adds ``routine_completed``).
        is_autoproject: Top-level AutoProject run (adds the three AutoProject
            loop tools).
        is_user_subagent: Cross-user subagent run (adds ``return_to_caller``).
        is_inference_api: One-shot inference API run (adds
            ``return_final_response``).
        is_sub_agent: Spawned sub-agent run (adds ``agent_task_response``).
        is_script: Sandbox script calling through ``POST /api/tool-call``.
        core_only_prompt: Whether the prompt's Dynamic Tools section inlines
            only core tools (True) or all offered non-skill tools (False, for
            public prompts).
        allowed_system_skills: ``None`` means all visible system skills; a
            ``frozenset`` restricts enumeration and loading to those ids
            (:data:`PUBLIC_SYSTEM_SKILLS` for public runs).
    """

    name: str
    artifact_run_kind: str

    # Isolation / mutation posture
    is_public: bool = False
    read_only_external: bool = False
    read_only_artifacts: bool = False

    # Interactive / top-level capabilities
    allow_action_requests: bool = False
    allowed_action_request_types: frozenset[str] | None = frozenset()
    allow_sub_agent_spawn: bool = False
    allow_wait_handles: bool = False
    allow_service_connections: bool = False
    allow_suggestions: bool = False
    allow_conversation_naming: bool = False
    allow_personal_memories: bool = False
    allow_usage_stats: bool = False
    allow_video_rendering: bool = False

    # Run-kind markers
    is_slack: bool = False
    is_routine: bool = False
    is_autoproject: bool = False
    is_user_subagent: bool = False
    is_inference_api: bool = False
    is_sub_agent: bool = False
    is_script: bool = False

    # Prompt rendering
    core_only_prompt: bool = True
    allowed_system_skills: frozenset[str] | None = None

    def allows_capability(self, capability: str | None) -> bool:
        """Whether this profile grants *capability* (``None`` = always)."""
        if capability is None:
            return True
        if capability == "wait_handles":
            return self.allow_wait_handles
        if capability == "service_connections":
            return self.allow_service_connections
        if capability == "suggestions":
            return self.allow_suggestions
        if capability == "conversation_naming":
            return self.allow_conversation_naming
        if capability == "usage_stats":
            return self.allow_usage_stats
        if capability == "video_rendering":
            return self.allow_video_rendering
        raise ValueError(f"Unknown RunProfile capability: {capability!r}")

    def allows_action_request_type(self, req_type: str) -> bool:
        """Whether *req_type* is permitted under this profile's policy."""
        if not self.allow_action_requests:
            return False
        if self.allowed_action_request_types is None:
            return True
        return req_type in self.allowed_action_request_types

    @property
    def public_scope_label(self) -> str:
        """Where a public run executes, for the refusals of the public layers
        (``"... is not available in <label>"``)."""
        return "public AutoProject runs" if self.is_autoproject else "public-project conversations"

    @property
    def run_label(self) -> str:
        """Human-readable label used in denial messages."""
        if self.is_user_subagent:
            return "cross-user subagent"
        if self.is_inference_api:
            return "inference API"
        if self.is_slack:
            return "Slack-driven"
        if self.is_routine:
            return "routine"
        if self.is_autoproject:
            return "public AutoProject" if self.is_public else "AutoProject"
        if self.is_sub_agent:
            return "sub-agent"
        if self.is_script:
            return "sandbox script"
        if self.is_public:
            return "public-project"
        return self.name

    def capability_denial_message(self, tool_name: str, capability: str) -> str:
        """Model-facing error message when *tool_name* is blocked by *capability*."""
        if capability == "wait_handles":
            if self.is_slack:
                return f"{tool_name} is not available in Slack-driven conversations."
            if self.is_user_subagent:
                return (
                    f"{tool_name} is not available in cross-user subagent runs. "
                    "Return your findings via return_to_caller instead."
                )
            if self.is_inference_api:
                return (
                    f"{tool_name} is not available in inference API runs. "
                    "Return your answer via return_final_response instead."
                )
            if self.is_public:
                return f"Tool '{tool_name}' is not available in {self.public_scope_label}."
            return (
                f"{tool_name} is only available to the top-level agent. "
                "Sub-agents cannot block on user-input handles."
            )

        if capability == "service_connections":
            if tool_name == "request_service_connection":
                if self.is_slack:
                    return (
                        "request_service_connection is not available in "
                        "Slack-driven conversations: the connect card lives in the "
                        "Quest web app. Tell the user which service to connect in "
                        "Settings > Data Connections instead."
                    )
                if self.is_user_subagent or self.is_inference_api:
                    return (
                        "request_service_connection is not available in this run: "
                        "there is no user watching to connect a service. Report "
                        "what you could not do in your response instead."
                    )
                if self.is_routine:
                    return (
                        "request_service_connection is not available in routine "
                        "runs. Say which service the routine needs and that the user "
                        "can connect it in Settings > Data Connections."
                    )
                return (
                    "request_service_connection is only available to the top-level "
                    "agent. Report which service is missing in your response so the "
                    "parent can offer the connect card."
                )
            if self.is_slack:
                return (
                    f"{tool_name} is not available in Slack-driven conversations. "
                    "Tell the user which service to connect in Settings > Data Connections instead."
                )
            if self.is_routine:
                return (
                    f"{tool_name} is not available in routine runs. "
                    "Say which service the routine needs and that the user can "
                    "connect it in Settings > Data Connections."
                )
            return (
                f"{tool_name} is only available to the top-level agent. "
                "Report which service you were missing in your response instead."
            )

        if capability == "suggestions":
            if tool_name == "suggest_project_memory":
                return (
                    "suggest_project_memory is only available to the top-level "
                    "agent of a non-routine project conversation. Include the "
                    "proposed project memory text in your response so the "
                    "caller can suggest it."
                )
            if tool_name == "suggest_doc_note":
                return (
                    "suggest_doc_note is only available to the top-level agent of a "
                    "user's own conversation, not to sub-agents, cross-user subagents, "
                    "inference API runs, sandbox scripts or routine runs. Include the "
                    "proposed note in your response instead."
                )
            return (
                f"{tool_name} is only available to the top-level agent of "
                "a user's own non-routine conversation. Include the proposed "
                "memory text in your response so the caller can suggest it."
            )

        if capability == "conversation_naming":
            if self.is_autoproject:
                renaming = (
                    "renamed afterwards only by the user, on its page."
                    if self.is_public
                    else "changed afterwards with the rename_autoproject action request."
                )
                return (
                    "An AutoProject run has no conversation name to set. "
                    "The AutoProject's title is set through complete_autoproject_run's "
                    f"autoproject_title while it is still the default one, and {renaming}"
                )
            if self.is_routine:
                return (
                    "set_conversation_name is not available in routine runs: "
                    "the conversation is already named after its routine."
                )
            return (
                "set_conversation_name is only available to the top-level agent "
                "of an interactive conversation."
            )

        if capability == "usage_stats":
            if self.is_public:
                return f"Tool '{tool_name}' is not available in {self.public_scope_label}."
            if self.is_user_subagent:
                return (
                    f"{tool_name} is not available in cross-user subagent runs: "
                    "a user's personal Quest activity history is private to their own conversations."
                )
            if self.is_inference_api:
                return (
                    f"{tool_name} is not available in inference API runs: "
                    "personal usage history is only available in the user's own conversations."
                )
            return (
                f"{tool_name} is not available in this run: "
                "personal usage history is restricted in read-only/headless runs."
            )

        return f"Tool '{tool_name}' is not available in {self.run_label} runs."


# ---------------------------------------------------------------------------
# Canonical RunProfile instances (one per run kind)
# ---------------------------------------------------------------------------

WEB_PROFILE = RunProfile(
    name="web",
    artifact_run_kind="top_level",
    allow_action_requests=True,
    allowed_action_request_types=None,
    allow_sub_agent_spawn=True,
    allow_wait_handles=True,
    allow_service_connections=True,
    allow_suggestions=True,
    allow_conversation_naming=True,
    allow_personal_memories=True,
    allow_usage_stats=True,
    allow_video_rendering=True,
)

PUBLIC_PROFILE = RunProfile(
    name="public",
    artifact_run_kind="top_level",
    is_public=True,
    allow_action_requests=True,
    allowed_action_request_types=PUBLIC_ACTION_REQUEST_TYPES,
    allow_sub_agent_spawn=False,
    allow_wait_handles=False,
    allow_service_connections=False,
    allow_suggestions=True,
    allow_conversation_naming=True,
    allow_personal_memories=False,
    core_only_prompt=False,
    allowed_system_skills=PUBLIC_SYSTEM_SKILLS,
    allow_video_rendering=True,
)

PUBLIC_ROUTINE_PROFILE = RunProfile(
    name="public_routine",
    artifact_run_kind="top_level",
    is_public=True,
    is_routine=True,
    allow_action_requests=True,
    allowed_action_request_types=PUBLIC_ACTION_REQUEST_TYPES,
    allow_sub_agent_spawn=False,
    allow_wait_handles=False,
    allow_service_connections=False,
    allow_suggestions=False,
    allow_conversation_naming=False,
    allow_personal_memories=False,
    core_only_prompt=False,
    allowed_system_skills=PUBLIC_SYSTEM_SKILLS,
    allow_video_rendering=True,
)

PUBLIC_AUTOPROJECT_PROFILE = RunProfile(
    name="public_autoproject",
    artifact_run_kind="top_level",
    is_public=True,
    is_autoproject=True,
    allow_action_requests=True,
    allowed_action_request_types=PUBLIC_ACTION_REQUEST_TYPES,
    allow_sub_agent_spawn=False,
    allow_wait_handles=False,
    allow_service_connections=False,
    allow_suggestions=True,
    allow_conversation_naming=False,
    allow_personal_memories=False,
    core_only_prompt=False,
    allowed_system_skills=PUBLIC_SYSTEM_SKILLS,
    allow_video_rendering=True,
)

SLACK_PROFILE = RunProfile(
    name="slack",
    artifact_run_kind="slack",
    is_slack=True,
    allow_action_requests=False,
    allowed_action_request_types=frozenset(),
    allow_sub_agent_spawn=True,
    allow_wait_handles=False,
    allow_service_connections=False,
    allow_suggestions=True,
    allow_conversation_naming=True,
    allow_personal_memories=True,
    allow_usage_stats=True,
    allow_video_rendering=True,
)

ROUTINE_PROFILE = RunProfile(
    name="routine",
    artifact_run_kind="top_level",
    is_routine=True,
    allow_action_requests=True,
    allowed_action_request_types=None,
    allow_sub_agent_spawn=True,
    allow_wait_handles=True,
    allow_service_connections=False,
    allow_suggestions=False,
    allow_conversation_naming=False,
    allow_personal_memories=True,
    allow_usage_stats=True,
    allow_video_rendering=True,
)

AUTOPROJECT_PROFILE = RunProfile(
    name="autoproject",
    artifact_run_kind="top_level",
    is_autoproject=True,
    allow_action_requests=True,
    allowed_action_request_types=None,
    allow_sub_agent_spawn=True,
    allow_wait_handles=True,
    allow_service_connections=True,
    allow_suggestions=True,
    allow_conversation_naming=False,
    allow_personal_memories=True,
    allow_usage_stats=True,
    allow_video_rendering=True,
)

USER_SUBAGENT_PROFILE = RunProfile(
    name="user_subagent",
    artifact_run_kind="user_subagent",
    is_user_subagent=True,
    read_only_external=True,
    read_only_artifacts=True,
    allow_action_requests=False,
    allowed_action_request_types=frozenset(),
    allow_sub_agent_spawn=False,
    allow_wait_handles=False,
    allow_service_connections=False,
    allow_suggestions=False,
    allow_conversation_naming=False,
    allow_personal_memories=False,
)

INFERENCE_API_PROFILE = RunProfile(
    name="inference_api",
    artifact_run_kind="inference_api",
    is_inference_api=True,
    read_only_external=True,
    read_only_artifacts=True,
    allow_action_requests=False,
    allowed_action_request_types=frozenset(),
    allow_sub_agent_spawn=False,
    allow_wait_handles=False,
    allow_service_connections=False,
    allow_suggestions=False,
    allow_conversation_naming=False,
    allow_personal_memories=False,
)

SUB_AGENT_PROFILE = RunProfile(
    name="sub_agent",
    artifact_run_kind="sub_agent",
    is_sub_agent=True,
    read_only_external=False,
    read_only_artifacts=True,
    allow_action_requests=False,
    allowed_action_request_types=frozenset(),
    allow_sub_agent_spawn=False,
    allow_wait_handles=False,
    allow_service_connections=False,
    allow_suggestions=False,
    allow_conversation_naming=False,
    allow_personal_memories=False,
    allow_usage_stats=True,
    allow_video_rendering=True,
)

SCRIPT_PROFILE = RunProfile(
    name="script",
    artifact_run_kind="script",
    is_script=True,
    read_only_external=False,
    read_only_artifacts=True,
    allow_action_requests=False,
    allowed_action_request_types=frozenset(),
    allow_sub_agent_spawn=False,
    allow_wait_handles=False,
    allow_service_connections=False,
    allow_suggestions=False,
    allow_conversation_naming=False,
    allow_personal_memories=False,
    allow_usage_stats=True,
)


RUN_PROFILES: dict[str, RunProfile] = {
    p.name: p
    for p in (
        WEB_PROFILE,
        PUBLIC_PROFILE,
        PUBLIC_ROUTINE_PROFILE,
        PUBLIC_AUTOPROJECT_PROFILE,
        SLACK_PROFILE,
        ROUTINE_PROFILE,
        AUTOPROJECT_PROFILE,
        USER_SUBAGENT_PROFILE,
        INFERENCE_API_PROFILE,
        SUB_AGENT_PROFILE,
        SCRIPT_PROFILE,
    )
}


def resolve_run_profile(
    *,
    origin: str = "web",
    is_public: bool = False,
    is_routine: bool = False,
    is_autoproject: bool = False,
    is_sub_agent: bool = False,
    is_script: bool = False,
    is_slack: bool = False,
    is_user_subagent: bool = False,
    is_inference_api: bool = False,
    block_mutating_tools: bool = False,
) -> RunProfile:
    """Resolve run flags / origin into the canonical :class:`RunProfile`.

    Precedence mirrors the runtime execution boundary:
    ``script`` > ``sub_agent`` > ``inference_api`` > ``user_subagent`` >
    ``slack`` > ``public_autoproject`` > ``public_routine`` > ``public`` >
    ``autoproject`` > ``routine`` > ``web``.

    For ``script`` runs, the launching conversation's ``is_public`` and
    ``block_mutating_tools`` flags (carried on the sandbox lease) are
    reflected on the returned profile.
    """
    if is_script:
        if is_public or block_mutating_tools or is_user_subagent or is_inference_api:
            return replace(
                SCRIPT_PROFILE,
                is_public=is_public,
                is_user_subagent=is_user_subagent,
                is_inference_api=is_inference_api,
                read_only_external=block_mutating_tools or is_user_subagent or is_inference_api,
                allow_usage_stats=False,
            )
        return SCRIPT_PROFILE
    if is_sub_agent:
        if is_public or block_mutating_tools or is_user_subagent or is_inference_api:
            return replace(
                SUB_AGENT_PROFILE,
                is_public=is_public,
                is_user_subagent=is_user_subagent,
                is_inference_api=is_inference_api,
                read_only_external=block_mutating_tools or is_user_subagent or is_inference_api,
                allow_usage_stats=False,
                allow_video_rendering=not (
                    block_mutating_tools or is_user_subagent or is_inference_api
                ),
            )
        return SUB_AGENT_PROFILE
    if is_inference_api or origin == "inference_api":
        return INFERENCE_API_PROFILE
    if is_user_subagent or origin == "user_subagent":
        return USER_SUBAGENT_PROFILE
    if is_slack or origin == "slack":
        return SLACK_PROFILE
    if is_public and (is_autoproject or origin == "autoproject"):
        return PUBLIC_AUTOPROJECT_PROFILE
    if is_public and is_routine:
        return PUBLIC_ROUTINE_PROFILE
    if is_public:
        return PUBLIC_PROFILE
    if is_autoproject or origin == "autoproject":
        return AUTOPROJECT_PROFILE
    if is_routine:
        return ROUTINE_PROFILE
    return WEB_PROFILE
