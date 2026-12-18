"""Parametrized matrix tests for RunProfile, ToolDefinition, and ActionRequestHandler polymorphism.

Pins the acceptance criteria of issue #270:
1. A single RunProfile + ToolDefinition source of truth governs both prompt
   advertisement and dispatch/turn-tool authorization.
2. wait_for_handles, suggest_*, set_conversation_name, list_service_connections,
   request_service_connection, and create_action_request cannot be invoked in
   any run kind where their prompt hides them.
3. "Unknown tool" errors list only tools permitted for the current
   (RunProfile, connected_services).
4. chat/llm/tool_schemas.py is decomposed into domain modules under
   chat/llm/tools/ with no reverse dependency from tool_dispatch.py to
   system_prompt.py, and ActionRequestHandler pre-card/preview hooks are
   fully polymorphic.
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from chat.gemini_api.run_context import RunContext
from chat.gemini_api.system_prompt import (
    get_inference_api_system_prompt,
    get_public_project_system_prompt,
    get_sub_agent_system_prompt,
    get_system_prompt,
    get_user_subagent_system_prompt,
)
from chat.gemini_api.tool_dispatch import _dispatch_tool_call
from chat.gemini_api.turn_tools import (
    REQUEST_SERVICE_CONNECTION_KEY,
    TURN_TOOL_HANDLERS,
    WAIT_FOR_HANDLES_KEY,
    ToolCall,
    TurnState,
    _handle_create_action_request,
    _handle_request_service_connection,
    _handle_wait_for_handles,
)
from chat.gemini_api.usage import UsageAccumulator
from chat.llm.run_profiles import (
    AUTOPROJECT_PROFILE,
    INFERENCE_API_PROFILE,
    PUBLIC_AUTOPROJECT_PROFILE,
    PUBLIC_PROFILE,
    PUBLIC_ROUTINE_PROFILE,
    ROUTINE_PROFILE,
    RUN_PROFILES,
    SCRIPT_PROFILE,
    SLACK_PROFILE,
    SUB_AGENT_PROFILE,
    USER_SUBAGENT_PROFILE,
    WEB_PROFILE,
    resolve_run_profile,
)
from chat.llm.tool_registry import TOOL_REGISTRY
from chat.llm.tool_schemas import (
    SLACK_TOP_LEVEL_TOOLS,
    SUB_AGENT_TOOLS,
    SUB_AGENT_TOOLS_NESTED,
    INFERENCE_API_TOOLS,
    USER_SUBAGENT_TOOLS,
    provider_tools_for_profile,
)
from chat.system_skills.loader import load_system_skills
from tests.prompt_support import tool_offered


REPO_ROOT = Path(__file__).resolve().parent.parent


def _run(coro):
    return asyncio.run(coro)


def _make_run_ctx(**overrides) -> RunContext:
    async def _noop(_event):
        return None

    fields = dict(
        app=None,
        user={"id": 1, "email": "u@example.com"},
        conversation_id="conv-matrix-1",
        timezone="UTC",
        model="test-model",
        origin="web",
        project_id=None,
        routine_id=None,
        slack_context=None,
        provider=None,
        provider_name="gemini",
        chat=None,
        is_slack_origin=False,
        is_user_subagent=False,
        is_inference_api=False,
        is_public=False,
        nested_subagents=False,
        user_subagents_enabled=False,
        user_subagents_gate_open=True,
        subagent_run=None,
        subagent_caller=None,
        resolved_project_guide="",
        resolved_skills_content="",
        on_event=_noop,
        structured_messages=[],
        usage_acc=UsageAccumulator(),
    )
    fields.update(overrides)
    return RunContext(**fields)


def _call(name: str, args: dict | None = None, key: str | None = None) -> ToolCall:
    return ToolCall(
        name=name,
        key=key or name,
        tool_id="tid-1",
        raw_tool_id="raw-1",
        args=args or {},
    )


# ---------------------------------------------------------------------------
# 1. RunProfile resolution & provider tool tiers
# ---------------------------------------------------------------------------


class TestRunProfileResolutionAndTiers:
    def test_slack_top_level_tools_excludes_create_action_request(self):
        names = [t["name"] for t in SLACK_TOP_LEVEL_TOOLS]
        assert "send_slack_reply_and_get_response" in names
        assert "create_action_request" not in names

    def test_slack_prompt_omits_create_action_request_from_tool_list(self):
        prompt = get_system_prompt("k", connected_services={}, is_slack=True)
        assert "**create_action_request(" not in prompt
        assert "create_action_request` is disabled in Slack mode" in prompt

    @pytest.mark.parametrize("tier,profile", [
        (SLACK_TOP_LEVEL_TOOLS, SLACK_PROFILE),
        (USER_SUBAGENT_TOOLS, USER_SUBAGENT_PROFILE),
        (INFERENCE_API_TOOLS, INFERENCE_API_PROFILE),
        (SUB_AGENT_TOOLS, SUB_AGENT_PROFILE),
    ])
    def test_profiles_without_action_requests_never_declare_tool(self, tier, profile):
        assert not profile.allow_action_requests
        assert "create_action_request" not in {t["name"] for t in tier}
        assert "create_action_request" not in {
            t["name"] for t in provider_tools_for_profile(profile)
        }

    def test_nested_sub_agent_tier_has_no_create_action_request(self):
        assert "create_action_request" not in {t["name"] for t in SUB_AGENT_TOOLS_NESTED}

    def test_resolve_run_profile_covers_every_canonical_profile(self):
        assert resolve_run_profile() is WEB_PROFILE
        assert resolve_run_profile(is_public=True) is PUBLIC_PROFILE
        assert resolve_run_profile(is_public=True, is_routine=True) is PUBLIC_ROUTINE_PROFILE
        assert resolve_run_profile(is_public=True, is_autoproject=True) is PUBLIC_AUTOPROJECT_PROFILE
        assert resolve_run_profile(origin="slack") is SLACK_PROFILE
        assert resolve_run_profile(is_routine=True) is ROUTINE_PROFILE
        assert resolve_run_profile(is_autoproject=True) is AUTOPROJECT_PROFILE
        assert resolve_run_profile(origin="user_subagent") is USER_SUBAGENT_PROFILE
        assert resolve_run_profile(origin="inference_api") is INFERENCE_API_PROFILE
        assert resolve_run_profile(is_sub_agent=True) is SUB_AGENT_PROFILE
        assert resolve_run_profile(is_script=True) is SCRIPT_PROFILE


# ---------------------------------------------------------------------------
# 2. Parametrized prompt-vs-dispatch matrix over all run kinds
# ---------------------------------------------------------------------------

# Maps each interactive run kind to:
#   - profile
#   - dispatch_kwargs (for _dispatch_tool_call)
#   - run_ctx_kwargs (for RunContext / turn_tools; None for sub_agent/script)
#   - prompt_builder (returns rendered system prompt with all services enabled)
def _build_prompt_for_kind(kind: str) -> str | None:
    if kind == "web":
        return get_system_prompt("k", connected_services=None, has_project=True)
    if kind == "public":
        return get_public_project_system_prompt(
            browser_enabled=True, project_db_enabled=True,
        )
    if kind == "public_routine":
        return get_public_project_system_prompt(
            is_routine=True, browser_enabled=True, project_db_enabled=True,
        )
    if kind == "public_autoproject":
        return get_public_project_system_prompt(
            browser_enabled=True, autoproject_context="## AutoProject\n\nctx",
        )
    if kind == "slack":
        return get_system_prompt("k", connected_services=None, has_project=True, is_slack=True)
    if kind == "routine":
        return get_system_prompt("k", connected_services=None, has_project=True, is_routine=True)
    if kind == "autoproject":
        return get_system_prompt(
            "k", connected_services=None, autoproject_context="## AutoProject\n\nctx",
        )
    if kind == "user_subagent":
        return get_user_subagent_system_prompt("k", connected_services=None)
    if kind == "inference_api":
        return get_inference_api_system_prompt("k", connected_services=None)
    if kind == "sub_agent":
        return get_sub_agent_system_prompt("A", "k", connected_services=None, has_project=True)
    return None  # script has no LLM prompt


RUN_KIND_CONFIGS = [
    ("web", WEB_PROFILE, {"project_id": "p1"}, {"project_id": "p1"}),
    ("public", PUBLIC_PROFILE, {"project_id": "p1", "is_public": True}, {"project_id": "p1", "is_public": True}),
    ("public_routine", PUBLIC_ROUTINE_PROFILE, {"project_id": "p1", "is_public": True, "is_routine": True}, {"project_id": "p1", "is_public": True, "routine_id": "r1"}),
    ("public_autoproject", PUBLIC_AUTOPROJECT_PROFILE, {"autoproject_id": "ap1", "autoproject_run_id": "run1", "is_public": True}, {"origin": "autoproject", "autoproject_id": "ap1", "autoproject_run_id": "run1", "is_public": True}),
    ("slack", SLACK_PROFILE, {"project_id": "p1", "is_slack": True}, {"origin": "slack", "is_slack_origin": True, "project_id": "p1"}),
    ("routine", ROUTINE_PROFILE, {"project_id": "p1", "is_routine": True}, {"project_id": "p1", "routine_id": "r1"}),
    ("autoproject", AUTOPROJECT_PROFILE, {"autoproject_id": "ap1", "autoproject_run_id": "run1"}, {"origin": "autoproject", "autoproject_id": "ap1", "autoproject_run_id": "run1"}),
    ("user_subagent", USER_SUBAGENT_PROFILE, {"is_user_subagent": True}, {"origin": "user_subagent", "is_user_subagent": True}),
    ("inference_api", INFERENCE_API_PROFILE, {"is_inference_api": True}, {"origin": "inference_api", "is_inference_api": True}),
    ("sub_agent", SUB_AGENT_PROFILE, {"project_id": "p1", "is_sub_agent": True}, None),
    ("script", SCRIPT_PROFILE, {"project_id": "p1", "is_script": True}, None),
]


class TestPromptDispatchAuthorizationMatrix:
    @pytest.mark.parametrize(
        "kind,profile,dispatch_kw,ctx_kw",
        RUN_KIND_CONFIGS,
        ids=[c[0] for c in RUN_KIND_CONFIGS],
    )
    def test_wait_for_handles_hidden_implies_blocked(self, kind, profile, dispatch_kw, ctx_kw):
        prompt = _build_prompt_for_kind(kind)
        if prompt is not None:
            assert tool_offered(prompt, "wait_for_handles") is profile.allow_wait_handles

        if not profile.allow_wait_handles:
            # Shared dispatch path (sub-agent / script / fallback)
            res_str, _ = _run(_dispatch_tool_call(
                app=None, provider=None, user={"id": 1, "email": "u@example.com"},
                conversation_id="c1", timezone="UTC",
                tool_name="tool_call",
                args={"tool_name": "wait_for_handles", "arguments": {"handle_ids": ["h1"]}},
                **dispatch_kw,
            ))
            assert "error" in json.loads(res_str)

            # Top-level turn-tool loop arm (when applicable)
            if ctx_kw is not None:
                ctx = _make_run_ctx(**ctx_kw)
                loop_res = _run(_handle_wait_for_handles(
                    ctx,
                    _call("tool_call", {"tool_name": "wait_for_handles", "arguments": {"handle_ids": ["h1"]}}, key=WAIT_FOR_HANDLES_KEY),
                    TurnState(),
                ))
                assert "error" in json.loads(loop_res)

    @pytest.mark.parametrize(
        "kind,profile,dispatch_kw,ctx_kw",
        RUN_KIND_CONFIGS,
        ids=[c[0] for c in RUN_KIND_CONFIGS],
    )
    @pytest.mark.parametrize("tool_name", [
        "suggest_memory",
        "suggest_project_memory",
        "suggest_doc_note",
        "set_conversation_name",
        "list_service_connections",
        "request_service_connection",
        "get_my_usage_summary",
        "query_my_tool_calls",
        "list_my_action_requests",
    ])
    def test_gated_dynamic_tools_hidden_implies_blocked(
        self, kind, profile, dispatch_kw, ctx_kw, tool_name, monkeypatch,
    ):
        prompt = _build_prompt_for_kind(kind)
        has_project = bool(dispatch_kw.get("project_id"))
        is_ap = bool(dispatch_kw.get("autoproject_id"))
        expected_visible = TOOL_REGISTRY.is_dynamic_tool_visible(
            tool_name, profile, has_project=has_project, is_autoproject_run=is_ap,
        )
        if prompt is not None:
            assert tool_offered(prompt, tool_name) is expected_visible, (
                f"{kind}: {tool_name} prompt mismatch (expected {expected_visible})"
            )

        if not expected_visible:
            res_str, _ = _run(_dispatch_tool_call(
                app=None, provider=None, user={"id": 1, "email": "u@example.com"},
                conversation_id="c1", timezone="UTC",
                tool_name="tool_call",
                args={"tool_name": tool_name, "arguments": {"name": "X", "content": "Y", "doc_id": "d1"}},
                **dispatch_kw,
            ))
            payload = json.loads(res_str)
            assert "error" in payload, f"{kind}: {tool_name} was NOT blocked at dispatch: {payload}"

            if tool_name == "request_service_connection" and ctx_kw is not None:
                ctx = _make_run_ctx(**ctx_kw)
                loop_res = _run(_handle_request_service_connection(
                    ctx,
                    _call("tool_call", {"tool_name": "request_service_connection", "arguments": {"service": "slack", "reason": "test"}}, key=REQUEST_SERVICE_CONNECTION_KEY),
                    TurnState(),
                ))
                assert "error" in json.loads(loop_res)

    @pytest.mark.parametrize(
        "kind,profile,_dispatch_kw,ctx_kw",
        [c for c in RUN_KIND_CONFIGS if c[3] is not None],
        ids=[c[0] for c in RUN_KIND_CONFIGS if c[3] is not None],
    )
    def test_create_action_request_blocked_when_profile_disallows(
        self, kind, profile, _dispatch_kw, ctx_kw,
    ):
        if not profile.allow_action_requests:
            ctx = _make_run_ctx(**ctx_kw)
            res = _run(_handle_create_action_request(
                ctx,
                _call("create_action_request", {"request_type": "create_memory", "params": {"content": "x"}, "reasoning": "r"}),
                TurnState(),
            ))
            assert "error" in json.loads(res)


# ---------------------------------------------------------------------------
# 3. "Unknown tool" error listing accuracy per (RunProfile, connected_services)
# ---------------------------------------------------------------------------


class TestUnknownToolErrorListing:
    def _unknown_tools_list(self, **dispatch_kw) -> set[str]:
        res_str, _ = _run(_dispatch_tool_call(
            app=None, provider=None, user={"id": 1, "email": "u@example.com"},
            conversation_id="c1", timezone="UTC",
            tool_name="tool_call",
            args={"tool_name": "totally_nonexistent_tool", "arguments": {}},
            **dispatch_kw,
        ))
        err = json.loads(res_str)["error"]
        assert "Available dynamic tools: " in err
        listed = err.split("Available dynamic tools: ", 1)[1].rstrip(".")
        return {name.strip() for name in listed.split(",") if name.strip()}

    def test_unconnected_plugin_and_browser_tools_not_leaked(self, slack_plugin):
        listed = self._unknown_tools_list(connected_services={"slack": False, "browser": False})
        assert "list_slack_teams" not in listed
        assert "browser_navigate" not in listed
        assert "get_current_time" in listed

    def test_connected_plugin_tool_appears_when_connected(self, slack_plugin):
        listed = self._unknown_tools_list(connected_services={"slack": True, "browser": False})
        assert "list_slack_teams" in listed
        assert "browser_navigate" not in listed

    def test_inference_api_omits_mutating_and_top_level_tools(self):
        listed = self._unknown_tools_list(
            is_inference_api=True,
            connected_services={"docs": True, "tables": True, "doc_notes": True, "browser": False},
        )
        for forbidden in (
            "create_gmail_draft", "send_gmail_to_self", "archive_gmail_message",
            "create_doc", "edit_doc", "insert_rows", "delete_rows",
            "wait_for_handles", "suggest_memory", "suggest_doc_note",
            "set_conversation_name", "list_service_connections",
            "request_service_connection", "browser_navigate",
            "list_autoproject_runs", "list_files",
        ):
            assert forbidden not in listed, forbidden
        assert "get_current_time" in listed
        assert "list_docs" in listed
        assert "list_tables" in listed

    def test_sub_agent_omits_top_level_and_artifact_write_tools(self):
        listed = self._unknown_tools_list(
            is_sub_agent=True,
            project_id="p1",
            connected_services={"docs": True, "tables": True, "doc_notes": True, "browser": False},
        )
        for forbidden in (
            "wait_for_handles", "suggest_memory", "suggest_project_memory",
            "suggest_doc_note", "set_conversation_name",
            "list_service_connections", "request_service_connection",
            "create_doc", "edit_doc", "insert_rows", "delete_rows",
            "list_workspace_files", "browser_navigate",
        ):
            assert forbidden not in listed, forbidden
        assert "list_files" in listed
        assert "list_docs" in listed

    def test_routine_omits_naming_suggestions_and_service_connections(self):
        listed = self._unknown_tools_list(
            is_routine=True,
            connected_services={"docs": False, "tables": False, "browser": False},
        )
        for forbidden in (
            "set_conversation_name", "suggest_memory", "suggest_project_memory",
            "suggest_doc_note", "list_service_connections", "request_service_connection",
        ):
            assert forbidden not in listed, forbidden
        assert "wait_for_handles" in listed

    def test_slack_omits_wait_handles_and_service_connections(self):
        listed = self._unknown_tools_list(
            is_slack=True,
            connected_services={"docs": False, "tables": False, "browser": False},
        )
        for forbidden in (
            "wait_for_handles", "list_service_connections", "request_service_connection",
        ):
            assert forbidden not in listed, forbidden
        assert "set_conversation_name" in listed
        assert "suggest_memory" in listed


# ---------------------------------------------------------------------------
# 4. Bug fixes: AutoProject sub-agent skill & requires_project error message
# ---------------------------------------------------------------------------


def test_autoproject_sub_agent_prompt_enumerates_autoprojects_skill():
    prompt = get_sub_agent_system_prompt(
        "Researcher", "k",
        connected_services={"autoprojects": True},
        autoproject_context="## AutoProject\n\nBrief.",
    )
    assert "`system:autoprojects`" in prompt


def test_requires_project_skill_error_names_the_actual_skill():
    [routines_res] = load_system_skills(
        ["system:routines"], connected_services=None,
        base_url="http://x", api_key="k", has_project=False,
    )
    assert "error" in routines_res
    assert "Routines" in routines_res["error"]
    assert "Project DB" not in routines_res["error"]

    [proj_db_res] = load_system_skills(
        ["system:project_db"], connected_services=None,
        base_url="http://x", api_key="k", has_project=False,
    )
    assert "error" in proj_db_res
    assert "Project DB" in proj_db_res["error"]


# ---------------------------------------------------------------------------
# 5. Structural architectural invariants & ActionRequestHandler polymorphism
# ---------------------------------------------------------------------------


def test_no_reverse_dependency_from_tool_dispatch_to_system_prompt():
    src = (REPO_ROOT / "chat/gemini_api/tool_dispatch.py").read_text()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "system_prompt" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert "system_prompt" not in mod


def test_tool_schemas_decomposed_into_domain_modules():
    facade_lines = (REPO_ROOT / "chat/llm/tool_schemas.py").read_text().splitlines()
    assert len(facade_lines) < 500
    tools_dir = REPO_ROOT / "chat/llm/tools"
    domain_files = {p.name for p in tools_dir.glob("*.py")}
    assert {
        "__init__.py", "base_tools.py", "loop_tools.py", "workspace.py",
        "memory.py", "connections.py", "google_workspace.py", "gmail.py",
        "docs.py", "tables.py", "browser.py", "autoprojects.py",
    } <= domain_files


def test_turn_tools_has_no_hardcoded_precard_or_preview_ladders():
    src = (REPO_ROOT / "chat/gemini_api/turn_tools.py").read_text()
    for legacy in (
        "_enrich_params_for_preview",
        "skill_precard_check",
        "archive_memory_precard_check",
        "rename_autoproject_precard_check",
        "routine_precard_check",
        "doc_precard_check",
        "table_precard_check",
    ):
        assert legacy not in src, f"Legacy hardcoded reference still in turn_tools.py: {legacy}"


def test_polymorphic_preview_enrichers_on_calendar_and_drive_handlers(monkeypatch):
    from chat.action_request_types import create_calendar_invite, create_drive_folder, upload_to_drive

    monkeypatch.setattr(
        create_calendar_invite, "_resolve_calendar_name",
        AsyncMock(return_value="Team Calendar"),
    )
    monkeypatch.setattr(
        upload_to_drive, "_resolve_folder_name",
        AsyncMock(side_effect=lambda fid, _u: f"Name({fid})"),
    )
    monkeypatch.setattr(
        create_drive_folder, "_resolve_folder_name",
        AsyncMock(return_value="Parent Folder"),
    )

    cal_params = {"calendar_id": "cal-1"}
    _run(create_calendar_invite.CreateCalendarInviteHandler().enrich_params_for_preview(cal_params, {}))
    assert cal_params["calendar_name"] == "Team Calendar"

    up_params = {"folder_id": "f-1", "new_folder_parent_id": "f-2"}
    _run(upload_to_drive.UploadToDriveHandler().enrich_params_for_preview(up_params, {}))
    assert up_params["folder_name"] == "Name(f-1)"
    assert up_params["new_folder_parent_name"] == "Name(f-2)"

    dir_params = {"parent_folder_id": "p-1"}
    _run(create_drive_folder.CreateDriveFolderHandler().enrich_params_for_preview(dir_params, {}))
    assert dir_params["parent_folder_name"] == "Parent Folder"
