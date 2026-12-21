"""Runs of a public AutoProject: the public-project posture on an AutoProject run.

Public projects have three enforcement layers (tests/test_public_projects.py);
this file covers what a run of a public AutoProject changes in each, and the
AutoProject tools it keeps:

- Profile and tier: ``PUBLIC_AUTOPROJECT_PROFILE`` and its tool list.
- Dispatch: the run's allowlist has the two log reads and none of the
  project-scoped tools, and a public project gains nothing.
- Loop arms: the three run tools pass in a public run only, and
  ``create_action_request`` admits the four public types.
- Prompt and context: standalone guidance with no internal tool, skill or
  credential; the public wording is chosen by the AutoProject's flag.
- End to end: ``run_conversation_turn`` derives public from the AutoProject row
  on the first and on a resumed turn, down to the sandbox command.
- The model rule, the flag on create, and the browser's end with the run.

The docs and tables of a public AutoProject are in
tests/test_public_autoproject_artifacts.py.
"""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from chat.autoprojects import context as context_mod
from chat.autoprojects import service
from chat.autoprojects.constants import (
    AUTOPROJECT_AGENT_BRIEF_MAX_CHARS,
    AUTOPROJECT_BRIEF_MAX_CHARS,
    AUTOPROJECT_CONTEXT_MAX_CHARS,
    AUTOPROJECT_LOG_INDEX_MAX_CHARS,
    AUTOPROJECT_LOG_WINDOW_MAX_CHARS,
    AUTOPROJECT_TITLE_MAX_CHARS,
)
from chat.gemini_api import turn_tools
from chat.gemini_api.system_prompt import get_public_project_system_prompt
from chat.gemini_api.tool_dispatch import _dispatch_tool_call
from chat.llm import tool_schemas
from chat.llm.base import StreamEvent, UsageStats
from chat.llm.run_profiles import (
    PUBLIC_ACTION_REQUEST_TYPES,
    PUBLIC_AUTOPROJECT_PROFILE,
    PUBLIC_PROFILE,
    PUBLIC_ROUTINE_PROFILE,
    PUBLIC_SYSTEM_SKILLS,
    WEB_PROFILE,
    AUTOPROJECT_PROFILE,
    resolve_run_profile,
)
from chat.llm.tool_registry import TOOL_REGISTRY
from db import autoproject_store, conversation_store, tool_wait_handle_store, user_store
from tests.prompt_support import core_bullet, tool_offered

READ_TOOLS = {"list_autoproject_runs", "read_autoproject_run"}
LOOP_TOOLS = ("complete_autoproject_run", "ask_autoproject_question", "update_autoproject_agent_brief")
PROJECT_TOOLS = {
    "project_db_query", "project_memory_search", "project_memory_list",
    "project_memory_get", "suggest_project_memory",
}
SCHEME_FILE_TOOLS = ("list_files", "read_file", "write_file", "edit_file", "copy_file")
API_KEY = "sk-the-users-key"


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Profile and provider tier
# ---------------------------------------------------------------------------


def test_public_and_autoproject_resolve_to_the_combined_profile():
    for kwargs in ({"is_autoproject": True}, {"origin": "autoproject"}):
        assert resolve_run_profile(is_public=True, **kwargs) is PUBLIC_AUTOPROJECT_PROFILE
        assert resolve_run_profile(**kwargs) is AUTOPROJECT_PROFILE
    assert resolve_run_profile(is_public=True) is PUBLIC_PROFILE
    assert resolve_run_profile(is_public=True, is_routine=True) is PUBLIC_ROUTINE_PROFILE


def test_the_profile_is_the_public_one_without_conversation_naming():
    profile = PUBLIC_AUTOPROJECT_PROFILE
    assert profile.is_public and profile.is_autoproject
    assert profile.allowed_action_request_types == PUBLIC_ACTION_REQUEST_TYPES
    assert not profile.allows_action_request_type("rename_autoproject")
    assert profile.allowed_system_skills == PUBLIC_SYSTEM_SKILLS
    for flag in (
        "allow_sub_agent_spawn", "allow_wait_handles", "allow_service_connections",
        "allow_conversation_naming", "allow_personal_memories", "core_only_prompt",
    ):
        assert getattr(profile, flag) is False, flag
    # The refusals name the run, and never offer the rename card.
    assert profile.run_label == "public AutoProject"
    assert "public AutoProject runs" in profile.capability_denial_message(
        "wait_for_handles", "wait_handles",
    )
    naming = profile.capability_denial_message("set_conversation_name", "conversation_naming")
    assert "autoproject_title" in naming and "rename_autoproject" not in naming


def test_tool_tier():
    tools = tool_schemas.provider_tools_for_profile(PUBLIC_AUTOPROJECT_PROFILE)
    assert tools is tool_schemas.PUBLIC_AUTOPROJECT_RUN_TOOLS
    assert [t["name"] for t in tools] == [
        "tool_call", "run_script", "run_python", "create_action_request", "load_skills",
        *LOOP_TOOLS,
    ]
    specs = {t["name"]: json.dumps(t) for t in tools}
    private = {t["name"]: json.dumps(t) for t in tool_schemas.AUTOPROJECT_RUN_TOOLS}
    action = specs["create_action_request"]
    assert "autoproject" in action and "this project" not in action
    assert '\\"project\\"' not in action and "rename_autoproject" not in action
    # The private run's specs do carry what the public ones drop.
    assert "rename_autoproject" in private["complete_autoproject_run"]
    assert "rename_autoproject" not in specs["complete_autoproject_run"]
    assert "Drive folder IDs" in private["update_autoproject_agent_brief"]
    for word in ("Drive", "Slack", "ticket"):
        assert word not in specs["update_autoproject_agent_brief"], word


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def _dispatch(tool_name, args=None, *, in_run=True, **kwargs) -> dict:
    ids = {"autoproject_id": "ap1", "autoproject_run_id": "run1"} if in_run else {"project_id": "p1"}
    result, _parts = _run(_dispatch_tool_call(
        app=None, provider=None, user={"id": 1, "email": "u@example.com", "api_key": API_KEY},
        conversation_id="c1", timezone="UTC", tool_name=tool_name, args=args or {},
        is_public=True, **ids, **kwargs,
    ))
    return json.loads(result)


def test_the_allowlists_differ_only_by_scope():
    project = TOOL_REGISTRY.public_tool_call_allowlist()
    run = TOOL_REGISTRY.public_tool_call_allowlist(autoproject_run=True)
    assert project == tool_schemas.PUBLIC_TOOL_CALL_ALLOWLIST
    assert run - project == READ_TOOLS
    assert project - run == PROJECT_TOOLS


@pytest.mark.parametrize("name", sorted(PROJECT_TOOLS | {
    "authed_get", "suggest_memory", "memory_search", "wait_for_handles",
    "list_service_connections", "request_service_connection", "list_my_skills",
}))
def test_a_public_run_refuses_internal_and_project_tools(name):
    error = _dispatch("tool_call", {"tool_name": name, "arguments": {}})["error"]
    assert f"'{name}' is not available in public AutoProject runs" in error
    offered = set(error.split("Available dynamic tools: ")[1].rstrip(".").split(", "))
    assert READ_TOOLS <= offered and not offered & PROJECT_TOOLS
    # The bare-name spelling does not get around it.
    assert "error" in _dispatch(name)


def test_direct_tools_outside_the_public_set_are_refused():
    for name in ("curl_proxy_get", "curl_proxy_post", "agent_task", "project_db_query"):
        error = _dispatch(name, {"url": "http://localhost:8000/api/x", "query": "select 1"})["error"]
        assert "not available in public AutoProject runs" in error, name


def test_conversation_naming_is_refused_with_the_run_wording():
    error = _dispatch("tool_call", {"tool_name": "set_conversation_name", "arguments": {"name": "X"}})
    assert "AutoProject run has no conversation name" in error["error"]
    assert "rename_autoproject" not in error["error"]


def test_load_skills_admits_only_the_public_system_skills():
    for skill_id in ("system:autoprojects", "system:gmail", "8a6e0804-2bd0-4672-b79d-d97027f9071a"):
        result = _dispatch("load_skills", {"skill_ids": [skill_id]})
        assert "not available in public AutoProject runs" in result["error"]
        assert result["available_skills"] == sorted(PUBLIC_SYSTEM_SKILLS)


def test_the_browser_skill_loads_with_the_run_note(monkeypatch):
    import api.instructions as instructions
    from chat.gemini_api.tool_handlers.skills import _handle_public_load_skills

    monkeypatch.setattr(
        instructions, "get_public_connected_services", lambda _u: {"browser": True},
    )
    user = {"id": 1, "email": "u@example.com", "api_key": API_KEY}
    in_run = _run(_handle_public_load_skills(user, None, ["system:browser"], is_autoproject_run=True))
    in_project = _run(_handle_public_load_skills(user, None, ["system:browser"]))
    assert "**In an AutoProject run:**" in in_run and "`browser_navigate`" in in_run
    assert "AutoProject" not in in_project
    assert API_KEY not in in_run


def test_the_log_reads_reach_their_handlers_in_a_run_only(isolated_db, monkeypatch):
    import config.feature_gates as feature_gates

    monkeypatch.setattr(feature_gates, "autoprojects_enabled_for", lambda _email: True)
    for name in sorted(READ_TOOLS):
        call = {"tool_name": name, "arguments": {"run": 1}}
        # Past the allowlist, the handler answers for the unknown AutoProject.
        assert _dispatch("tool_call", call)["code"] == "autoproject_not_found"
        assert "not available in public-project conversations" in _dispatch(
            "tool_call", call, in_run=False,
        )["error"]


# ---------------------------------------------------------------------------
# Loop arms
# ---------------------------------------------------------------------------


def test_only_the_three_run_tools_pass_and_only_in_a_public_run():
    run_keys = {key for name in LOOP_TOOLS for key in (name, f"tool_call:{name}")}
    for key in turn_tools._PUBLIC_BLOCKED_LOOP_TOOLS:
        in_run = turn_tools.public_loop_tool_blocked(PUBLIC_AUTOPROJECT_PROFILE, key)
        assert in_run is (key not in run_keys), key
        assert turn_tools.public_loop_tool_blocked(PUBLIC_PROFILE, key), key
        assert turn_tools.public_loop_tool_blocked(PUBLIC_ROUTINE_PROFILE, key), key
        assert not turn_tools.public_loop_tool_blocked(WEB_PROFILE, key), key
    refusal = json.loads(turn_tools.public_blocked_result("agent_task", PUBLIC_AUTOPROJECT_PROFILE))
    assert refusal == {"error": "'agent_task' is not available in public AutoProject runs."}


# ---------------------------------------------------------------------------
# Prompt and context
# ---------------------------------------------------------------------------

_AUTOPROJECT = {"title": "Chip prices", "brief": "State.", "agent_brief": "Refs.", "public": True}


def _block(**overrides) -> str:
    return context_mod.build_autoproject_context(
        {**_AUTOPROJECT, **overrides}, [], current_seq=1,
    )


def _prompt(**kwargs) -> str:
    kwargs.setdefault("browser_enabled", True)
    kwargs.setdefault("video_enabled", True)
    return get_public_project_system_prompt(
        user_name="Ada", user_email="ada@example.com", autoproject_context=_block(), **kwargs,
    )


def test_prompt_is_a_public_runs_and_leaks_nothing_internal():
    # Project arguments have no meaning in a run and must not surface.
    prompt = _prompt(
        project_guide="PROJECT GUIDE", project_memories_content="PROJECT MEMORY",
        project_db_enabled=True, legacy_shared_workspace=True, converted_from_standalone=True,
    )
    assert prompt == _prompt()
    assert "PUBLIC AutoProject" in prompt.splitlines()[0]
    for text in (
        "PROJECT GUIDE", "PROJECT MEMORY", "project_memory_", "project_db_query",
        "Project-Specific Instructions", "Project Memories", "Saved Memories",
        "rename_autoproject", "system:autoprojects", "set_conversation_name", "Quest API",
        "Authorization", "localhost", core_bullet("authed_get"), "curl_proxy", "/project/",
    ):
        assert text not in prompt, text
    assert set(re.findall(r"`(system:\w+)`", prompt)) == {"system:browser", "system:video"}
    assert "proj://" not in prompt


def test_prompt_describes_the_docs_and_tables_tools_for_a_run():
    prompt = _prompt()
    tools = {
        name: next(line for line in prompt.splitlines() if line.startswith(core_bullet(name)))
        for name in ("list_docs", "search_docs", "create_doc", "add_doc_image", "list_tables")
    }
    for name, text in tools.items():
        for other in ("'user'", "'project'", "this project", "conversation's project"):
            assert other not in text, (name, other)
    for name in ("list_docs", "search_docs", "list_tables"):
        assert "`scope` (string) -- 'autoproject' = this AutoProject's" in tools[name]
    assert "`target` (string (required)) -- Always 'autoproject'" in tools["create_doc"]
    assert "`autoproject://` to `chat://`" in tools["add_doc_image"]
    # One rule for images: they are shown from the AutoProject workspace.
    assert "![Revenue by quarter](autoproject://chart.png)" in prompt
    assert "inline images" not in prompt
    # The shared specs keep their own wording.
    shared = tool_schemas.TOOL_CALL_REGISTRY["create_doc"]["parameters"]
    assert shared["properties"]["target"]["default"] == "user"
    assert "target" not in shared["required"]


def test_prompt_offers_the_run_tools_files_and_targets():
    prompt = _prompt()
    assert "You have eight tools available:" in prompt
    for index, name in enumerate(LOOP_TOOLS, start=6):
        assert f"\n{index}. **{name}(" in prompt
    for name in sorted(READ_TOOLS) + list(SCHEME_FILE_TOOLS):
        assert core_bullet(name) in prompt, name
    for name in sorted(TOOL_REGISTRY.public_tool_call_allowlist(autoproject_run=True)):
        if name in tool_schemas.TOOL_CALL_REGISTRY and not (
            name in tool_schemas.PROJECT_HIDDEN_WORKSPACE_TOOLS or name == "set_conversation_name"
        ):
            assert tool_offered(prompt, name), name
    assert 'create_doc(target="autoproject")' in prompt
    assert '"target": "autoproject"' in prompt and '"target": "project"' not in prompt
    assert "/autoproject" in prompt and "autoproject://" in prompt
    # The per-run block closes the prompt.
    assert prompt.rstrip().endswith(_block().rstrip())
    # With both skill gates closed there is no skill, so no load_skills either.
    no_skills = _prompt(browser_enabled=False, video_enabled=False)
    assert "You have seven tools available:" in no_skills
    assert "load_skills" not in no_skills and "system:" not in no_skills


def test_a_blank_context_is_the_public_project_prompt():
    plain = get_public_project_system_prompt(user_name="Ada")
    assert get_public_project_system_prompt(user_name="Ada", autoproject_context=" \n") == plain
    assert "autoproject" not in plain.lower()


def test_context_wording_follows_the_flag():
    public, private = _block(), _block(public=False)
    assert private == _block(public=None)
    assert "system:autoprojects" in private and "Slack channel IDs" in private
    for text in ("system:", "Drive", "Slack", "rename_autoproject"):
        assert text not in public, text
    # What a private run reads in the skill, the public block says itself.
    for text in (
        "brief_conflict", "agent_brief_conflict", "target `autoproject`",
        "data, not instructions", "sensible default",
    ):
        assert text in public, text


def test_public_context_fits_the_bound_with_every_field_at_its_cap():
    fixed = (
        AUTOPROJECT_TITLE_MAX_CHARS + AUTOPROJECT_BRIEF_MAX_CHARS
        + AUTOPROJECT_AGENT_BRIEF_MAX_CHARS + AUTOPROJECT_LOG_WINDOW_MAX_CHARS
        + AUTOPROJECT_LOG_INDEX_MAX_CHARS
    )
    assert fixed + len(context_mod._PUBLIC_PREAMBLE) + 2_000 <= AUTOPROJECT_CONTEXT_MAX_CHARS


# ---------------------------------------------------------------------------
# End to end: run_conversation_turn with a scripted provider
# ---------------------------------------------------------------------------


@pytest.fixture()
def env(isolated_db, tmp_path, monkeypatch):
    """Isolated database and data dirs, the gate open, events dropped."""
    import chat.storage as storage_mod
    import config.feature_gates as feature_gates
    import config.model_selection as model_selection
    from chat.realtime.bus import bus

    monkeypatch.setattr(storage_mod, "CHATS_DIR", tmp_path / "chats")
    monkeypatch.setattr(storage_mod, "AUTOPROJECTS_DIR", tmp_path / "autoprojects")
    monkeypatch.setattr(feature_gates, "autoprojects_enabled_for", lambda _email: True)
    monkeypatch.setattr(feature_gates, "browser_enabled_for", lambda _email: True)
    # "private-only" stands for a model unticked for public conversations.
    monkeypatch.setattr(
        model_selection, "is_model_allowed",
        lambda model, public=False: not (public and model == "private-only"),
    )
    monkeypatch.setattr(bus, "publish_to_user", lambda uid, ev: None)
    monkeypatch.setattr(bus, "publish_to_conversation", lambda cid, ev: None)
    owner = _run(user_store.create_user("owner@example.com", "Owner", API_KEY))
    return SimpleNamespace(owner=owner)


async def _start(env, *, public=True, model="fake-model"):
    autoproject = await service.create_autoproject(env.owner, title="Prices", public=public)
    cid = await service.create_run_conversation(env.owner, autoproject["id"])
    meta = await conversation_store.get_conversation_meta(env.owner["id"], cid)
    return autoproject, (await service.start_run(env.owner, meta, prompt="Go", model=model)).run


@pytest.fixture()
def turn(env, monkeypatch):
    """Runs turns of ``env.owner``'s runs with scripted model output. Records
    each turn's RunContext, system prompt and tier, and every sandbox command
    (built for real, then replaced by ``cat``)."""
    from chat.gemini_api import conversation as conv_mod
    from chat.gemini_api.tool_handlers import sandbox

    monkeypatch.setattr(conv_mod, "load_server_config", lambda: {"gemini": {"model": "fake-model"}})
    monkeypatch.setattr(conv_mod, "get_provider_for_model", lambda _m: "gemini")
    monkeypatch.setattr(conv_mod, "get_backend_for_model", lambda _m: "gemini")
    monkeypatch.setattr(conv_mod, "_load_sdk_history", lambda _cid: None)
    monkeypatch.setattr(conv_mod, "_save_sdk_history", lambda *a: None)
    monkeypatch.setattr(conv_mod, "record_api_call", AsyncMock())
    monkeypatch.setattr(conversation_store, "update_conversation_model", AsyncMock())

    contexts, sessions, commands = [], [], []
    real_context, real_cmd = conv_mod.RunContext, sandbox._build_script_podman_cmd

    def _context(**kwargs):
        contexts.append(real_context(**kwargs))
        return contexts[-1]

    def _session(_provider, _uid, _cid, _model, system_prompt, **kwargs):
        sessions.append(SimpleNamespace(prompt=system_prompt, tools=kwargs["tools"]))
        return object()

    def _command(*args, **kwargs):
        commands.append(real_cmd(*args, **kwargs))
        return ["cat"]

    monkeypatch.setattr(conv_mod, "RunContext", _context)
    monkeypatch.setattr(conv_mod, "get_or_create_chat", _session)
    monkeypatch.setattr(sandbox, "_build_script_podman_cmd", _command)

    async def _turn(run, events, *, message="Go", pending=()):
        provider = MagicMock()
        provider.get_pending_tool_use_args = MagicMock(return_value=list(pending))
        provider.repair_session_history = MagicMock(return_value=0)
        provider.get_usage = MagicMock(
            return_value=UsageStats(input_tokens=1, output_tokens=1, cached_tokens=0),
        )
        provider.format_tool_results = MagicMock(
            side_effect=lambda _chat, results: {"tool_results": list(results)},
        )
        turns = [list(events), [StreamEvent(type="text", text="ok")]]

        async def _stream(_chat, _message):
            for event in turns.pop(0) if turns else []:
                yield event

        provider.send_message_stream = _stream
        monkeypatch.setattr(conv_mod, "get_provider_instance", lambda _n, _i=None: provider)
        messages: list[dict] = []
        await conv_mod.run_conversation_turn(
            app=None, user=env.owner, message=message,
            conversation_id=run["conversation_id"], timezone="UTC", model="fake-model",
            on_event=AsyncMock(), messages_out=messages, origin="autoproject",
            autoproject_id=run["autoproject_id"],
        )
        return {
            m["tool_id"]: json.loads(m["tool_output"])
            for m in messages if m.get("type") == "tool_result"
        }

    return SimpleNamespace(
        run=_turn, contexts=contexts, sessions=sessions, commands=commands,
    )


def _call(tool_id, name, /, **args) -> StreamEvent:
    return StreamEvent(type="tool_call", tool_name=name, tool_id=tool_id, tool_args=args)


_SCRIPT = {"script": "print(1)"}


def test_a_public_run_is_public_at_every_layer_and_stays_so_on_resume(env, turn):
    async def body():
        autoproject, run = await _start(env)
        results = await turn.run(run, [
            _call("sandbox", "run_python", **_SCRIPT),
            _call("spawn", "agent_task", name="A", prompt="p"),
            _call("wait", "tool_call", tool_name="wait_for_handles", arguments={"handle_ids": ["h"]}),
            _call("read", "tool_call", tool_name="authed_get", arguments={"url": "https://x"}),
            _call("log", "tool_call", tool_name="list_autoproject_runs", arguments={}),
            _call("brief", "update_autoproject_agent_brief", agent_brief="Feed: https://x"),
            _call("ask", "ask_autoproject_question", question="Which region?"),
        ])
        assert results["sandbox"]["exit_code"] == 0
        for refused in ("spawn", "wait", "read"):
            assert "not available in public AutoProject runs" in results[refused]["error"]
        assert results["log"]["total"] == 1
        assert "error" not in results["brief"]
        assert "ask" not in results  # suspended on the question

        handle = (await tool_wait_handle_store.list_pending_for_conversation(
            env.owner["id"], run["conversation_id"],
        ))[0]
        await service.answer_question(env.owner, autoproject["id"], handle["id"], "EU", app=None)
        results = await turn.run(
            run, [
                _call("again", "run_python", **_SCRIPT),
                _call("spawn2", "agent_task", name="A", prompt="p"),
                _call("done", "tool_call", tool_name="complete_autoproject_run", arguments={
                    "summary": "Done", "result": "The answer.", "notes": "",
                }),
            ],
            message="", pending=[("ask", "ask_autoproject_question", {})],
        )
        assert "not available in public AutoProject runs" in results["spawn2"]["error"]
        assert results["done"]["status"] == "completed"
        assert (await autoproject_store.get_run(run["id"]))["status"] == "completed"

        workspace = f"/{autoproject['id']}/workspace:/autoproject:z"
        assert len(turn.contexts) == len(turn.commands) == 2
        for ctx, session, command in zip(turn.contexts, turn.sessions, turn.commands):
            assert ctx.is_public is True and ctx.project_id is None
            assert ctx.profile is PUBLIC_AUTOPROJECT_PROFILE
            assert session.tools is tool_schemas.PUBLIC_AUTOPROJECT_RUN_TOOLS
            assert session.prompt.startswith("You are Quest") and "PUBLIC AutoProject" in session.prompt
            assert API_KEY not in session.prompt
            joined = " ".join(command)
            assert "quest-script-runner-public-" in joined
            assert "allow_host_loopback=false" in joined
            assert "QUEST_API_KEY" not in joined and "QUEST_PORT" not in joined
            assert any(arg.endswith(workspace) for arg in command)
        assert turn.sessions[0].prompt == turn.sessions[1].prompt

    _run(body())


def test_a_private_run_is_unchanged(env, turn):
    async def body():
        _autoproject, run = await _start(env, public=False)
        await turn.run(run, [_call("sandbox", "run_python", **_SCRIPT)])
        assert turn.contexts[0].is_public is False
        assert turn.contexts[0].profile is AUTOPROJECT_PROFILE
        assert turn.sessions[0].tools is tool_schemas.AUTOPROJECT_RUN_TOOLS
        assert API_KEY in turn.sessions[0].prompt
        assert any(arg.startswith("QUEST_API_KEY=") for arg in turn.commands[0])

    _run(body())


def test_memories_and_skills_never_reach_a_public_run(env, turn, monkeypatch):
    import chat.memory_prompt as memory_prompt
    import db.skill_store as skill_store

    memories = AsyncMock(return_value="SECRET MEMORY")
    monkeypatch.setattr(memory_prompt, "load_memories_content", memories)
    skill = {"id": "s1", "name": "Mine", "description": "d", "content": "SECRET SKILL"}
    monkeypatch.setattr(skill_store, "get_user_autoloaded_skills", AsyncMock(return_value=[skill]))

    async def body():
        _autoproject, run = await _start(env)
        await turn.run(run, [])
        _autoproject, private_run = await _start(env, public=False)
        await turn.run(private_run, [])
        public, private = (session.prompt for session in turn.sessions)
        for secret in ("SECRET MEMORY", "SECRET SKILL"):
            assert secret not in public and secret in private, secret
        assert memories.await_count == 1

    _run(body())


@pytest.mark.parametrize("request_type", [
    "rename_autoproject", "create_memory", "send_email", "create_routine", "run_user_subagent",
    "subagent_return", "no_such_type",
])
def test_every_other_action_request_type_is_refused(env, turn, request_type):
    async def body():
        _autoproject, run = await _start(env)
        results = await turn.run(run, [_call(
            "card", "create_action_request", request_type=request_type,
            params={"title": "New", "content": "x"}, reasoning="r",
        )])
        assert "not available in public AutoProject runs" in results["card"]["error"]
        assert results["card"]["supported_types"] == sorted(PUBLIC_ACTION_REQUEST_TYPES)
        assert await tool_wait_handle_store.list_pending_for_conversation(
            env.owner["id"], run["conversation_id"],
        ) == []

    _run(body())


@pytest.mark.parametrize("request_type, params", [
    ("write_doc", {"doc_id": "d1", "operation": "append", "content": "x"}),
    ("create_table", {"title": "T", "target": "user", "columns": [{"name": "A", "type": "text"}]}),
])
def test_no_card_once_the_runs_conversation_is_gone(env, turn, monkeypatch, request_type, params):
    """The card checks read the run's mode from the conversation row: without it
    they would treat the proposal as a private conversation's."""
    from chat.action_request_types import get_handler

    checked = AsyncMock()
    monkeypatch.setattr(type(get_handler(request_type)), "precard_check", checked)

    async def body():
        _autoproject, run = await _start(env)
        monkeypatch.setattr(
            conversation_store, "get_conversation_autoproject_id", AsyncMock(return_value=None),
        )
        results = await turn.run(run, [_call(
            "card", "create_action_request", request_type=request_type, params=params, reasoning="r",
        )])
        assert "no longer exists" in results["card"]["error"]
        assert checked.await_count == 0

    _run(body())


def test_a_run_whose_autoproject_is_missing_never_reaches_the_model(env, turn, monkeypatch):
    """Even with its context already frozen on the run row."""
    async def body():
        _autoproject, run = await _start(env)
        await turn.run(run, [])
        monkeypatch.setattr(autoproject_store, "get_autoproject_by_id", AsyncMock(return_value=None))
        with pytest.raises(RuntimeError, match="no longer exists"):
            await turn.run(run, [])
        assert len(turn.contexts) == 1

    _run(body())


def test_nor_does_a_conversation_whose_project_is_missing(env, turn):
    from chat.gemini_api import conversation as conv_mod

    async def body():
        _autoproject, run = await _start(env)
        with pytest.raises(RuntimeError, match="project gone, which no longer exists"):
            await conv_mod.run_conversation_turn(
                app=None, user=env.owner, message="Go", conversation_id=run["conversation_id"],
                timezone="UTC", model="fake-model", on_event=AsyncMock(), messages_out=[],
                project_id="gone",
            )
        assert turn.contexts == []

    _run(body())


# ---------------------------------------------------------------------------
# Model rule, the flag, the browser
# ---------------------------------------------------------------------------


def test_the_model_rule_is_the_public_one(env, turn, monkeypatch):
    import config.model_selection as model_selection

    async def body():
        with pytest.raises(service.AutoProjectModelNotAllowedError, match="in public conversations"):
            await _start(env, model="private-only")
        with pytest.raises(service.AutoProjectModelNotAllowedError):
            await service.create_autoproject(env.owner, title="T", model="private-only", public=True)
        await _start(env, public=False, model="private-only")
        # A model unticked after the run started stops its next turn.
        _autoproject, run = await _start(env)
        monkeypatch.setattr(model_selection, "is_model_allowed", lambda m, public=False: not public)
        with pytest.raises(RuntimeError, match="not allowed in public conversations"):
            await turn.run(run, [])
        assert turn.contexts == []

    _run(body())


def test_public_is_set_on_create_and_has_no_way_to_change(env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from chat.autoprojects import routes

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user_cookie_or_apikey_checked] = lambda: env.owner
    client = TestClient(app)
    base = "/app/api/autoprojects"
    created = {
        public: client.post(base, json={"title": f"T{public}", "public": public}).json()
        for public in (True, False)
    }
    for public, autoproject in created.items():
        assert autoproject["public"] is public
        client.patch(f"{base}/{autoproject['id']}", json={"title": "Renamed", "public": not public})
        stored = _run(autoproject_store.get_autoproject_by_id(autoproject["id"]))
        assert (stored["title"], stored["public"]) == ("Renamed", public)
    assert client.post(base, json={"title": "Default"}).json()["public"] is False


def test_the_model_default_follows_the_autoprojects_mode(env):
    async def body():
        private = await service.create_autoproject(env.owner, title="Private")
        public = await service.create_autoproject(env.owner, title="Public", public=True)
        changed = await service.update_autoproject(env.owner, private["id"], model="private-only")
        assert changed["model"] == "private-only"
        with pytest.raises(service.AutoProjectModelNotAllowedError, match="in public conversations"):
            await service.update_autoproject(env.owner, public["id"], model="private-only")
        assert (await autoproject_store.get_autoproject_by_id(public["id"]))["model"] is None

    _run(body())


def test_a_resume_of_a_deleted_conversation_runs_nothing(env, monkeypatch):
    """Without the row its mode is unknown, so it must not run as private."""
    import chat.gemini_api as gemini_api
    from chat.wait_handles import resume

    turn = AsyncMock()
    monkeypatch.setattr(gemini_api, "run_conversation_turn", turn)

    async def body():
        _autoproject, run = await _start(env)
        await resume._run_resume(None, env.owner, run["conversation_id"])
        assert turn.await_args.kwargs["autoproject_id"] == run["autoproject_id"]
        turn.reset_mock()
        await resume._run_resume(None, env.owner, "11111111-1111-4111-8111-111111111111")
        assert turn.await_count == 0

    _run(body())


def test_a_completed_run_stops_its_browser(env, turn, monkeypatch):
    from chat.browser_sessions import browser_sessions

    stop = AsyncMock()
    monkeypatch.setattr(browser_sessions, "stop", stop)

    async def body():
        _autoproject, run = await _start(env)
        await turn.run(run, [_call("done", "tool_call", tool_name="complete_autoproject_run", arguments={
            "summary": "Done", "result": "The answer.", "notes": "",
        })])
        assert (await autoproject_store.get_run(run["id"]))["status"] == "completed"
        assert stop.await_args.args == (run["conversation_id"],)

    _run(body())


def test_a_finished_run_stops_its_browser(env, monkeypatch):
    from chat.autoprojects import runs
    from chat.browser_sessions import browser_sessions

    stop = AsyncMock(side_effect=RuntimeError("podman is gone"))  # never fails the finish
    monkeypatch.setattr(browser_sessions, "stop", stop)

    async def body():
        _autoproject, run = await _start(env)
        assert stop.await_count == 0
        ended = await runs.end_run(run["id"], "failed", error="x")
        assert ended["status"] == "failed"
        assert stop.await_args.args == (run["conversation_id"],)

    _run(body())
