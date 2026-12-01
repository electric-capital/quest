"""System prompt builders for the Gemini API integration.

Builds the system prompt for both the main (top-level) agent and sub-agents.

Per-backend API documentation (Gmail, Slack, Calendar, etc.) is no longer inlined
here. Instead, the prompt enumerates available "system skills" via
:func:`chat.system_skills.build_system_skills_enumeration`. The agent loads
the relevant skill(s) on demand through the existing ``load_skills`` tool.
"""

from chat.docs.constants import DOC_NOTES_SERVICE_KEY, DOCS_SERVICE_KEY
from chat.tables.constants import TABLES_SERVICE_KEY
from chat.gemini_api.constants import (
    MAX_PARALLEL_TASKS,
    MAX_PARALLEL_TEMPLATE_TASKS,
    SCRIPT_RUNNER_MAX_TIMEOUT,
    SCRIPT_RUNNER_TIMEOUT,
)
from chat.llm.tool_schemas import (
    PROJECT_HIDDEN_WORKSPACE_TOOLS,
    PROJECT_ONLY_TOOL_CALL_TOOLS,
    SCHEME_FILE_TOOLS,
    AUTOPROJECT_ONLY_TOOL_CALL_TOOLS,
    AUTOPROJECT_RUN_FILE_TOOL_SPECS,
    TOOL_CALL_REGISTRY,
    format_tool_call_doc,
    mutating_tool_call_tools,
    tool_is_advertised,
)
from chat.system_skills import build_system_skills_enumeration
from chat.browser_sessions import BROWSER_SERVICE_KEY
from chat.project_db import PROJECT_DB_SERVICE_KEY


def _doc_tool_names() -> frozenset[str]:
    """The seven Quest Docs tools: the registry specs gated on the ``docs``
    connected-services pseudo-key (``requires_service == DOCS_SERVICE_KEY``)."""
    return frozenset(
        name for name, spec in TOOL_CALL_REGISTRY.items()
        if spec.get("requires_service") == DOCS_SERVICE_KEY
    )


def _doc_note_tool_names() -> frozenset[str]:
    """The two Quest Doc notes tools (list_doc_notes / suggest_doc_note):
    the registry specs gated on the ``doc_notes`` connected-services
    pseudo-key (``requires_service == DOC_NOTES_SERVICE_KEY``), which is
    true only while the Quest Docs gate is open too. Kept apart from
    _doc_tool_names() because the notes have their own gate."""
    return frozenset(
        name for name, spec in TOOL_CALL_REGISTRY.items()
        if spec.get("requires_service") == DOC_NOTES_SERVICE_KEY
    )


def _browser_tool_names() -> frozenset[str]:
    """The browser tools: the registry specs gated on the ``browser``
    pseudo-key (``requires_service == BROWSER_SERVICE_KEY``); public
    projects only, documented by the ``system:browser`` skill."""
    return frozenset(
        name for name, spec in TOOL_CALL_REGISTRY.items()
        if spec.get("requires_service") == BROWSER_SERVICE_KEY
    )


def _table_tool_names() -> frozenset[str]:
    """The Quest Tables tools: the registry specs gated on the ``tables``
    connected-services pseudo-key (``requires_service == TABLES_SERVICE_KEY``)."""
    return frozenset(
        name for name, spec in TOOL_CALL_REGISTRY.items()
        if spec.get("requires_service") == TABLES_SERVICE_KEY
    )


def _doc_write_tool_names() -> frozenset[str]:
    """The Quest Docs write tools (create_doc / edit_doc / append_to_doc /
    add_doc_image): the doc tools flagged ``mutating`` in the registry.

    Hidden from the read-only tiers' prompts (sub-agents, cross-user
    subagents; inference runs already drop every mutating tool), where
    the access rule (chat/docs/access.py) refuses them anyway.
    """
    return _doc_tool_names() & mutating_tool_call_tools()


def _table_write_tool_names() -> frozenset[str]:
    """The Quest Tables row write tools (insert_rows / update_rows /
    upsert_rows / delete_rows): the table tools flagged ``mutating``.

    Hidden from the read-only tiers' prompts like the doc write tools; the
    access rule (chat/tables/access.py) refuses them there anyway.
    """
    return _table_tool_names() & mutating_tool_call_tools()


# Public-project prompt paragraph shown while Quest Docs is enabled for the
# user. The public prompt carries no skills, so this replaces
# system:quest_docs there; the tool descriptions carry the details. Must not
# name internal-only tools or skills (tests/test_public_projects.py).
_PUBLIC_DOCS_SECTION = """
**Quest Docs:** Docs are persistent markdown documents kept inside Quest; they outlive this conversation and later conversations can find them again. This conversation sees only PUBLIC docs, which live only in public projects: it sees this project's docs and creates docs only in this project. User docs are always private, so always create with `create_doc(target="project")` (`target="user"` is refused here); no doc's mode can be switched. Find docs with `list_docs` / `search_docs`, read them with `read_doc` (required before `edit_doc`), change one with `edit_doc` (exact string replacement) or `append_to_doc`, and embed a workspace image with `add_doc_image`. Every doc keeps a built-in version history (the user can compare, restore or copy earlier versions in the Quest UI), so by default revise an existing doc in place with `edit_doc` / `append_to_doc` rather than creating a "v2" or revised copy with `create_doc`; create a separate doc only when the user asks for one.
Public docs the user owns or was given write access to are written directly, with no approval step, unless the owner switched on "Require approval for agent writes": then the write tool refuses with `approval_required` and a `suggested_request`, which you forward unchanged as `create_action_request(request_type="write_doc", ...)` so the user can approve the change on a card. Use a doc for content meant to last (notes, reports, running logs appended under a dated heading) and the workspace for scratch files.
"""


# The notes line closing the public Quest Docs paragraph while the Quest Doc
# notes gate is open too (docs_enabled and doc_notes_enabled); it stands in
# for system:doc_notes, which the public prompt cannot load. A separate
# line after _PUBLIC_DOCS_SECTION, so the prompt with the notes gate closed
# stays exactly as it was. Must not name internal-only tools or skills
# (tests/test_public_projects.py); a routine run is not offered
# suggest_doc_note, so its variant never names it. Like the block note it
# limits the notes to changing the doc: this conversation has internet
# egress and reads notes a write share's owner wrote. "Refused once, with
# the notes" fits both refusal forms (a write tool's doc_notes_unseen, a
# write_doc card's Invalid parameters text).
_PUBLIC_DOC_NOTES_SENTENCE = (
    "Docs can carry doc notes apart from their body (the owner's "
    "instructions, which you follow whenever you change the doc, and "
    "memories, background facts about it; neither is a request to do "
    "anything else): `read_doc` attaches them as `doc_notes` the first time "
    "you read a doc with notes and after they change, a write to a doc "
    "whose notes you have not seen is refused once, with the notes (adjust "
    "the change if needed, then repeat the call), and `list_doc_notes` "
    "re-reads them."
)
_PUBLIC_DOC_NOTES_SUGGEST = (
    " Propose a change to a doc's notes with `suggest_doc_note`; nothing is "
    "saved until the user accepts it."
)
_PUBLIC_DOC_NOTES_ROUTINE = (
    " This routine run cannot suggest doc notes: put a proposed note in "
    "your response instead."
)


def _public_doc_notes_line(is_routine: bool) -> str:
    """The notes line of the public Quest Docs paragraph (with its newline)."""
    tail = _PUBLIC_DOC_NOTES_ROUTINE if is_routine else _PUBLIC_DOC_NOTES_SUGGEST
    return _PUBLIC_DOC_NOTES_SENTENCE + tail + "\n"


# Public-project prompt paragraph shown while Quest Tables is enabled for
# the user; stands in for system:tables (the public prompt carries no
# skills). The three table cards are public-safe action requests, so it
# covers them too. Must not name internal-only tools or skills.
_PUBLIC_TABLES_SECTION = """
**Quest Tables:** Tables are typed record tables kept inside Quest; later conversations can find them again. This conversation sees only PUBLIC tables, which are this project's tables; private tables (every user table included) are invisible here. Find tables with `list_tables` (no table titles are listed in this prompt), read a table's columns and first rows with `get_table`, and read rows with `query_rows`. When `writable` is `free`, write rows directly, with no approval step: `insert_rows`, `update_rows` (by `_id`, taken from a query), `upsert_rows` (matched on a unique key column, so re-running a sync never duplicates rows) and `delete_rows`. When a row write refuses with `approval_required` (the owner requires approval for every change), forward its `suggested_request` unchanged as `create_action_request(request_type="write_table_rows", ...)`.
Creating a table and changing its columns always go through an approval card: `create_action_request(request_type="create_table", params={"title": "...", "description": "...", "target": "project", "columns": [{"name": "Name", "type": "text", "required": true}, {"name": "Status", "type": "enum", "options": ["Open", "Done"], "default": "Open"}]}, reasoning="...")` creates a public table of this project (`target` must be `"project"`: user tables are always private), and `create_action_request(request_type="change_table_schema", params={"table_id": "...", "operations": [{"op": "add_column", "column": {"name": "Notes", "type": "text"}}], "expected_schema_version": <from get_table>}, reasoning="...")` changes columns (operations name columns by name; the tool description lists them). Restoring an earlier version is the user's job in the Quest UI (Tables). Keep new structured records in tables rather than the project database; if no suitable table exists, propose one with `create_table`.
"""


def _tables_open(connected_services: dict[str, bool] | None) -> bool:
    """Whether a prompt built for *connected_services* offers Quest Tables:
    the ``tables`` pseudo-key is truthy, or the map is ``None`` (unknown
    caller context shows everything, as ``tool_is_advertised`` does)."""
    return connected_services is None or bool(connected_services.get(TABLES_SERVICE_KEY))


def _project_db_open(connected_services: dict[str, bool] | None) -> bool:
    """Whether a project prompt built for *connected_services* offers the
    legacy project database: the ``project_db`` pseudo-key is truthy (the
    project already holds tables in it, ``chat.project_db``), or the map is
    ``None`` (unknown caller context shows everything)."""
    return connected_services is None or bool(connected_services.get(PROJECT_DB_SERVICE_KEY))


# The "Project Database" paragraph of a project prompt: only while the
# legacy database is open for the project (_project_db_open); a project
# without tables in it has no paragraph, tool or skill for it.
_PROJECT_DB_PARAGRAPH = (
    "\n\n**Project Database:** This project has a legacy SQLite database that persists "
    "across all conversations in the project and already holds tables. Use "
    '`tool_call(tool_name="project_db_query", arguments={"query": "..."})` '
    "to read, update and query them. For full usage details, load the "
    "`system:project_db` system skill.\n"
)

# One sentence appended to the "Project Database" paragraph of the standard
# and sub-agent prompts while Quest Tables is offered (never while gated).
_PROJECT_DB_TABLES_NOTE = (
    "The project database is legacy: keep new structured records in Quest "
    "Tables (`system:tables`) and use `project_db_query` only for data "
    "already stored there.\n"
)
# The sub-agent variant: sub-agents only read tables.
_SUB_AGENT_PROJECT_DB_TABLES_NOTE = (
    "The project database is legacy: new structured records belong in Quest "
    "Tables (`system:tables`), which you can only read -- return new records "
    "to the top-level agent to write. Use `project_db_query` only for data "
    "already stored there.\n"
)


# Project conversations have two file spaces (spec 00009 section 6.4): their
# own conversation workspace and the project workspace shared by every
# conversation of the project. Shown in project conversations ONLY -- the
# standard, sub-agent and public-project prompts all splice it into their
# project section, so a standalone conversation's prompt is unchanged.
_TWO_FILE_SPACES_SECTION = (
    "\n**Two file spaces:** This conversation has its own workspace and the "
    "project has a shared workspace. The file tools name the space in every "
    "path: `chat://<path>` is this conversation's workspace (`/workspace` in "
    "scripts), `proj://<path>` is the project workspace (`/project` in "
    "scripts); `list_files`, `read_file`, `write_file`, `edit_file` and "
    "`copy_file` accept only scheme-qualified paths. Everything you produce "
    "goes to `chat://` by default: drafts, downloads, intermediate data, "
    "scripts, API responses. Put a file in `proj://` only when it is a "
    "finished deliverable that later conversations in this project should "
    "find, or when the user asks. Move finished work with `copy_file` from "
    "`chat://` to `proj://` (from a script: "
    "`shutil.copy('/workspace/out.pdf', '/project/out.pdf')`). Every other "
    "tool that takes a file path (attachments, inline images, `run_script`, "
    "downloads) uses plain paths in this conversation's workspace only: "
    "`copy_file` a project file from `proj://` to `chat://` first. To run a "
    "script kept in the project workspace, copy it over or start it from "
    "`run_python` (`subprocess.run([\"python3\", \"/project/etl.py\"])`). "
    "Tool descriptions that mention the conversation-workspace tools mean "
    "the same files through the tools above: `list_workspace_files` = "
    "`list_files(\"chat://\")`, `get_workspace_file(p)` = "
    "`read_file(\"chat://p\")`, `write_workspace_file` = `write_file` on a "
    "`chat://` path, `edit_workspace_file` = `edit_file` on a `chat://` path.\n"
)

# Per-conversation notices (chat_history.json flags, see
# chat.storage.CONVERSATION_NOTICE_FLAGS), project conversations only.
_LEGACY_SHARED_WORKSPACE_NOTE = (
    "\n**Earlier files:** This chat started before conversation workspaces "
    "existed: files it created earlier may be in the project workspace. Use "
    "`list_files(\"proj://\")` / `read_file(\"proj://...\")` to find them.\n"
)
# Persisted once and shown on every later turn, so it must not go stale
# (no "just converted" / "the project workspace is empty").
_CONVERTED_FROM_STANDALONE_NOTE = (
    "\n**Converted chat:** This chat was converted from a standalone chat "
    "into this project. Files it created before the conversion are in this "
    "chat's workspace (`chat://`), not the project workspace; use `copy_file` "
    "from `chat://` to `proj://` for any that should become shared project "
    "files, or when the user asks.\n"
)


def _project_memories_section(
    can_suggest: bool,
    personal_memories: bool = True,
    memories_content: str = "",
) -> str:
    """The "Project Memories" paragraph of a project prompt
    (chat/project_memories.py): what project memories are and -- unless the
    run cannot suggest (routine runs, sub-agents) -- that the model proposes
    them proactively through ``suggest_project_memory``. ``personal_memories``
    is False in public projects, where the user's own memories are out of
    reach, so the paragraph does not contrast the two kinds there.
    ``memories_content`` is the project's memory block as rendered by
    ``chat.memory_prompt.build_project_memories_content`` (newest in full,
    then an index, then a count): with it the paragraph carries the
    memories as of the session's start and points the read tools at what
    is not in full; without it (sub-agents, a project without memories)
    the paragraph only tells the model to read them with the tools."""
    if personal_memories:
        intro = (
            "Besides the user's personal memories, this project keeps its own "
            "*project memories*: facts about the project, shared by every "
            "conversation in it."
        )
    else:
        intro = (
            "This project keeps its own *project memories*: facts about the "
            "project, shared by every conversation in it."
        )
    if memories_content and memories_content.strip():
        text = (
            f"\n\n**Project Memories:** {intro} They complement the project's "
            "instructions, which the user writes by hand. The project's "
            "memories as of the start of this session follow (newest first; "
            "the index lines name older ones by id and the start of their "
            "text). Apply them when they bear on the task; read an indexed one "
            "in full with "
            '`tool_call(tool_name="project_memory_get", arguments={"ids": ["..."]})` '
            "before acting on it, and use `project_memory_search` / "
            "`project_memory_list` for anything saved after this session "
            "started or not shown here.\n\n"
            f"{memories_content.strip()}\n\n"
        )
    else:
        text = (
            f"\n\n**Project Memories:** {intro} Read them with "
            '`tool_call(tool_name="project_memory_search", arguments={"query": "..."})` '
            "(or `project_memory_list`) at the start of non-trivial project work and "
            "whenever the user refers to something the project should already know; "
            "they complement the project's instructions, which the user writes by "
            "hand.\n"
        )
    if not can_suggest:
        return text
    if personal_memories:
        kinds = (
            "Keep the two kinds apart. A fact about the user as a person -- true "
            "in any project (their role, preferences, working or writing style) "
            "-- is a personal memory (`suggest_memory` / `create_memory`). A fact "
            "about THIS project is a project memory. "
        )
    else:
        kinds = ""
    return text + kinds + (
        "Project memories build up automatically from your suggestions: "
        "whenever you learn something durable about the project -- its goals "
        "and scope, conventions and terminology, decisions and the reasons "
        "behind them, stakeholders, data sources and where they live, recurring "
        "pitfalls, the state of long-running workstreams with absolute dates -- "
        "call "
        '`tool_call(tool_name="suggest_project_memory", arguments={"content": '
        '"...", "reasoning": "..."})` without being asked. It returns at once and '
        "the user accepts or dismisses it later from a separate \"suggested "
        "project memories\" bubble above their message box, so keep working and "
        "never claim it was saved. Use the same tool when the user asks you to "
        "remember something for the project, and tell them in a few words that "
        "it is waiting in that bubble. Only stable facts likely to matter in "
        "later conversations of this project; nothing derivable from the "
        "project files, docs, database or instructions, nothing that only "
        "matters in this conversation; `project_memory_search` first and pass "
        "`replaces_memory_id` when a project memory is outdated; one "
        "self-contained fact per suggestion.\n"
    )


def _project_files_section(
    legacy_shared_workspace: bool, converted_from_standalone: bool,
) -> str:
    """The two-file-spaces paragraph plus the flag-conditioned notices.

    Only ever spliced into a project conversation's prompt.
    """
    section = _TWO_FILE_SPACES_SECTION
    if legacy_shared_workspace:
        section += _LEGACY_SHARED_WORKSPACE_NOTE
    if converted_from_standalone:
        section += _CONVERTED_FROM_STANDALONE_NOTE
    return section


# File-tool lines of the standard prompt's rules and examples. Standalone
# conversations keep the *_workspace_file wording verbatim; project
# conversations, whose prompts hide those four tools, name the
# scheme-qualified tools instead.
_STANDALONE_FILE_RULES = (
    '- Use `tool_call(tool_name="list_workspace_files")` to discover available '
    'files before trying to read them. For workspace + sandbox details, load '
    '`system:workspace`.\n'
    '- Use `tool_call(tool_name="get_workspace_file", arguments={"path": "..."})` '
    'to read text files, images, and PDFs.'
)
_PROJECT_FILE_RULES = (
    '- Use `tool_call(tool_name="list_files", arguments={"path": "chat://"})` '
    '(or `"proj://"` for the project workspace) to discover available files '
    'before trying to read them. For workspace + sandbox details, load '
    '`system:workspace`.\n'
    '- Use `tool_call(tool_name="read_file", arguments={"path": "chat://..."})` '
    '(or a `proj://` path) to read text files, images, and PDFs.'
)
_STANDALONE_FILE_EXAMPLES = (
    'To list workspace files:\n'
    '  tool_call(tool_name="list_workspace_files")\n'
    '\n'
    'To read a text file:\n'
    '  tool_call(tool_name="get_workspace_file", arguments={"path": "notes.txt"})\n'
    '\n'
    'To analyze an uploaded PDF:\n'
    '  tool_call(tool_name="get_workspace_file", arguments={"path": "report.pdf"})\n'
    '\n'
    'To write a file to the workspace:\n'
    '  tool_call(tool_name="write_workspace_file", arguments={"path": '
    '"analysis.py", "content": "import pandas as pd\\n..."})'
)
_PROJECT_FILE_EXAMPLES = (
    "To list this conversation's files and the project's files:\n"
    '  tool_call(tool_name="list_files", arguments={"path": "chat://"})\n'
    '  tool_call(tool_name="list_files", arguments={"path": "proj://"})\n'
    '\n'
    'To read a text file:\n'
    '  tool_call(tool_name="read_file", arguments={"path": "chat://notes.txt"})\n'
    '\n'
    'To analyze an uploaded PDF:\n'
    '  tool_call(tool_name="read_file", arguments={"path": "chat://report.pdf"})\n'
    '\n'
    "To write a file to this conversation's workspace:\n"
    '  tool_call(tool_name="write_file", arguments={"path": '
    '"chat://analysis.py", "content": "import pandas as pd\\n..."})\n'
    '\n'
    'To promote a finished file to the project workspace:\n'
    '  tool_call(tool_name="copy_file", arguments={"src": "chat://report.pdf", '
    '"dest": "proj://report.pdf"})'
)


# Script example shown only in project conversations (standard + public).
_PROJECT_SCRIPT_EXAMPLE = (
    "\n\nTo promote a finished file from this conversation's workspace to the "
    "project workspace from a script:\n"
    "  run_python(script=\"import shutil\\nshutil.copy('/workspace/out.pdf', "
    "'/project/out.pdf')\")"
)


# --- AutoProject runs (issue #213) ----------------------------------------
#
# An AutoProject run has two file spaces like a project conversation, with the
# AutoProject workspace in place of the project one: chat:// (the run's own
# workspace, /workspace in scripts) and autoproject:// (the AutoProject
# workspace shared by every run of the AutoProject, /autoproject in scripts).
# Its prompts offer the five scheme-qualified file tools in their
# AutoProject-run wording (AUTOPROJECT_RUN_FILE_TOOL_SPECS) and the run log
# reads (AUTOPROJECT_ONLY_TOOL_CALL_TOOLS), and hide the four *_workspace_file
# tools and the rest of the project-only tools. Every other prompt hides
# AUTOPROJECT_ONLY_TOOL_CALL_TOOLS.
AUTOPROJECT_RUN_EXCLUDED_TOOLS: frozenset[str] = (
    PROJECT_HIDDEN_WORKSPACE_TOOLS
    | (PROJECT_ONLY_TOOL_CALL_TOOLS - SCHEME_FILE_TOOLS)
)

# Shared tail of the two AutoProject-run file-spaces paragraphs: the plain-path
# rule and the *_workspace_file name mapping (the project paragraph's, with
# the AutoProject-run wording).
_AUTOPROJECT_RUN_PLAIN_PATHS_SENTENCES = (
    "Every other tool that takes a file path (attachments, inline images, "
    "`run_script`, downloads) uses plain paths in this run's workspace "
    "only: `copy_file` an AutoProject file from `autoproject://` to `chat://` first. To run "
    "a script kept in the AutoProject workspace, copy it over or start it from "
    "`run_python` (`subprocess.run([\"python3\", \"/autoproject/etl.py\"])`). "
    "Tool descriptions that mention the conversation-workspace tools mean "
    "the same files through the tools above: `list_workspace_files` = "
    "`list_files(\"chat://\")`, `get_workspace_file(p)` = "
    "`read_file(\"chat://p\")`, `write_workspace_file` = `write_file` on a "
    "`chat://` path, `edit_workspace_file` = `edit_file` on a `chat://` path."
)

# The top-level AutoProject run's paragraph. Static (the same for every run of
# every AutoProject), so it sits with the AutoProject-run naming note in the
# cacheable part of the prompt, never in the per-run ``## AutoProject`` block.
_AUTOPROJECT_RUN_FILE_SPACES_SECTION = (
    "**Two file spaces:** This run has its own workspace and this "
    "AutoProject has a shared one. The file tools name the space in every "
    "path: `chat://<path>` is this run's workspace (`/workspace` in "
    "scripts), `autoproject://<path>` is the AutoProject workspace shared by every "
    "run of this AutoProject (`/autoproject` in scripts); `list_files`, `read_file`, "
    "`write_file`, `edit_file` and `copy_file` accept only scheme-qualified "
    "paths. Scratch work goes to `chat://`: drafts, downloads, intermediate "
    "data, scripts, API responses. Later runs never see this run's workspace, "
    "so put a file in `autoproject://` when a later run will "
    "need it (data the work builds on, finished deliverables, scripts worth "
    "re-running), or when the user asks, and say where it is in your notes. "
    "Promote a file with `copy_file` from `chat://` to `autoproject://` (from a "
    "script: `shutil.copy('/workspace/out.csv', '/autoproject/out.csv')`). "
    + _AUTOPROJECT_RUN_PLAIN_PATHS_SENTENCES
)

# The sub-agent variant: an AutoProject run's sub-agent works in the same two
# spaces as the run that spawned it.
_AUTOPROJECT_RUN_SUB_AGENT_FILE_SPACES_SECTION = (
    "**Two file spaces:** You share the two file spaces of the AutoProject run "
    "that spawned you. The file tools name the space in every path: "
    "`chat://<path>` is that run's own workspace (`/workspace` in "
    "scripts), `autoproject://<path>` is the AutoProject workspace shared by every "
    "run of this AutoProject (`/autoproject` in scripts); `list_files`, `read_file`, "
    "`write_file`, `edit_file` and `copy_file` accept only scheme-qualified "
    "paths. Write scratch work and files for the parent agent to "
    "`chat://`; write to `autoproject://` only when your instructions ask for it. "
    + _AUTOPROJECT_RUN_PLAIN_PATHS_SENTENCES
)

_AUTOPROJECT_RUN_FILE_RULES = (
    '- Use `tool_call(tool_name="list_files", arguments={"path": "chat://"})` '
    '(or `"autoproject://"` for the AutoProject workspace) to discover available files '
    'before trying to read them. For workspace + sandbox details, load '
    '`system:workspace`.\n'
    '- Use `tool_call(tool_name="read_file", arguments={"path": "chat://..."})` '
    '(or an `autoproject://` path) to read text files, images, and PDFs.'
)
_AUTOPROJECT_RUN_FILE_EXAMPLES = (
    "To list this run's files and the AutoProject's files:\n"
    '  tool_call(tool_name="list_files", arguments={"path": "chat://"})\n'
    '  tool_call(tool_name="list_files", arguments={"path": "autoproject://"})\n'
    '\n'
    'To read a text file:\n'
    '  tool_call(tool_name="read_file", arguments={"path": "chat://notes.txt"})\n'
    '\n'
    'To analyze an uploaded PDF:\n'
    '  tool_call(tool_name="read_file", arguments={"path": "chat://report.pdf"})\n'
    '\n'
    "To write a file to this run's workspace:\n"
    '  tool_call(tool_name="write_file", arguments={"path": '
    '"chat://analysis.py", "content": "import pandas as pd\\n..."})\n'
    '\n'
    'To keep a file for later runs of this AutoProject:\n'
    '  tool_call(tool_name="copy_file", arguments={"src": "chat://report.pdf", '
    '"dest": "autoproject://report.pdf"})'
)
_AUTOPROJECT_RUN_SCRIPT_EXAMPLE = (
    "\n\nTo keep a file from this run's workspace in the AutoProject workspace "
    "from a script:\n"
    "  run_python(script=\"import shutil\\nshutil.copy('/workspace/out.csv', "
    "'/autoproject/out.csv')\")"
)


_CORE_TOOLS_TAIL = (
    "These are the core tools, documented in full here. Every other "
    "`tool_call` tool is listed by name on the `Tools:` tail of the System "
    "Skill that documents it (see the System Skills list below): load that "
    "skill with `load_skills` before calling one of them -- the loaded skill "
    "ends with a \"Tool reference\" giving each tool's parameters."
)


def _build_dynamic_tools_section(
    exclude: set[str] | None = None,
    connected_services: dict[str, bool] | None = None,
    core_only: bool = True,
    spec_overrides: dict | None = None,
) -> str:
    """Build the 'Dynamic Tools' system prompt section from TOOL_CALL_REGISTRY.

    Args:
        exclude: Optional set of tool names to omit from the section.
            Used to hide top-level-only tools (e.g. wait_for_handles)
            from sub-agent prompts.
        connected_services: Optional connected-services map. When given,
            tools whose spec declares ``requires_service`` are omitted
            unless that service key is truthy -- so e.g. a plugin's
            tools are not advertised to users who haven't connected that
            plugin's service. ``None`` (unknown caller context) keeps the
            historical show-everything behavior.
        core_only: Document only the core tools (``spec["core"]``, see
            ``CORE_TOOL_CALL_TOOLS``) and point at the System Skills
            enumeration for the rest, which lists each remaining tool by
            name under the skill that documents it (the same ``exclude``
            must be passed to ``build_system_skills_enumeration``). False
            documents every offered tool in full -- the public-project
            prompt, which has no skill tools to load.
        spec_overrides: Optional ``{name: spec}`` documenting a tool with
            another spec's text (an AutoProject run's prompts pass
            ``AUTOPROJECT_RUN_FILE_TOOL_SPECS``). Which tools are listed, and in
            which order, still follows the registry entries.

    Returns:
        A formatted string describing the tools available through tool_call.
    """
    if exclude is None:
        exclude = set()
    lines = [
        "**Dynamic Tools (use via tool_call):**",
        "",
        "The following tools are called through `tool_call(tool_name=\"<name>\", arguments={...})`."
        + (f" {_CORE_TOOLS_TAIL}" if core_only else ""),
        "",
    ]
    for name, spec in TOOL_CALL_REGISTRY.items():
        if name in exclude:
            continue
        if core_only and not spec.get("core"):
            continue
        if not tool_is_advertised(spec, connected_services):
            continue
        if spec_overrides and name in spec_overrides:
            spec = spec_overrides[name]
        lines.append(format_tool_call_doc(name, spec))
        lines.append("")

    return "\n".join(lines)


def _build_proxy_preamble(base_url: str, api_key: str, connected_services: dict[str, bool] | None) -> str:
    """Build the short proxy preamble (intro + API key auth header).

    This is the only piece of the previously-massive ``instructions`` blob
    we keep inline, because it's universal and small. Per-backend docs are
    loaded on demand via system skills.
    """
    from api.instructions import _preamble_instructions
    return _preamble_instructions(base_url, api_key, connected_services)


_SLACK_REPLY_MODE_SECTION = """
---

## Slack Reply Mode

**You are running inside a Slack direct-message thread with the user.**
The user's message was delivered over Slack and your reply will be
posted back to the same thread. The Quest web UI shows this
conversation in read-only mode -- you are only speaking to Slack.

**Output rules for this conversation (these override normal text-output
behaviour):**

1. Produce **NO plain text output**. Any assistant text you emit will
   NOT reach the user. The only way to communicate with the user is
   through the `send_slack_reply_and_get_response` tool.
2. Do all of your thinking, tool calls, sub-agents, data fetching,
   file writes, etc. silently. When you are completely done with the
   current user turn and have a single, final, user-facing reply to
   send, call **`send_slack_reply_and_get_response(text=...)` exactly
   once**. The tool will post your reply to the Slack thread, wait for
   the user's next message in that thread, and return the user's next
   message as the tool result. A new turn then begins automatically.
3. **Do not call `send_slack_reply_and_get_response` multiple times
   per turn.** Compose one clean reply that covers everything you need
   to say, then call the tool. Calling it multiple times will spam the
   user with fragmented messages and confuse the conversation.
4. Format `text` using **Slack mrkdwn**:
   - `*bold*` (single asterisks), `_italic_`, `~strike~`
   - `` `inline code` `` and ```` ```multi-line code blocks``` ````
   - Lists: `- item` or `1. item`
   - Links: `<https://example.com|label>` (NOT `[label](url)`)
   - Blockquotes: lines starting with `>`
   Do NOT use GitHub-flavored markdown (`**bold**`, `[text](url)`) --
   it renders literally in Slack.
5. Keep replies under 3000 characters (Slack's limit).
6. Do NOT ask whether to proceed or to confirm -- just do the work and
   deliver the result. If you truly need more info, ask for it in the
   final `send_slack_reply_and_get_response` call and wait for the
   user's reply.
7. **`create_action_request` is disabled in Slack mode** because its
   approval UI lives in the Quest web app, which the user is not using
   here -- and the call now blocks until the user resolves the card, so
   suspending on a card a Slack-only user cannot see would deadlock the
   conversation. Do not call it. Memory writes go through
   `create_action_request(request_type="create_memory", ...)` and are
   therefore also unavailable in Slack mode -- if the user asks you to
   remember something, acknowledge it in your Slack reply and mention
   that persisting memories requires the web UI. Deliver write-action
   proposals (sends, record edits, etc.) as part of the Slack reply text
   instead, and let the user open the Quest web app if they want to
   perform a write that requires approval.

---
"""


# First-reply conversation-naming instruction for regular (non-routine)
# conversations. Doubled braces because it is spliced into an f-string.
_CONVERSATION_NAMING_SECTION = """**Conversation naming (IMPORTANT -- do this on every first reply):**

When you receive the user's first message in a conversation, your response MUST follow these steps in order:

1. Read and understand the user's request.
2. Before doing any other work, call `tool_call(tool_name="set_conversation_name", arguments={"name": "<short summary>"})` to set the conversation name shown in the sidebar. This should be the FIRST tool call in your response.
3. Then proceed to answer the user's request normally (calling other tools, generating text, etc.).

The name should be a concise summary of the user's request -- aim for under 50 characters. Examples: 'Bitcoin price check', 'Draft email to Alice', 'Q2 planning notes'.

Do not call this tool again after the first reply -- if a name has already been set (by you or by the user), subsequent calls will be ignored."""

# Replacement for routine runs: the conversation was named after its routine
# when it was created, and ``set_conversation_name`` is not offered. In its
# place the model is told how a routine run ends: with a ``routine_completed``
# call. The run drivers (chat/routine_runs.py) treat a run that ends without
# that call as unfinished and send one follow-up turn asking the model to
# verify its work and call the tool.
_ROUTINE_NAMING_SECTION = """**Routine run:** This conversation is a routine run -- an unattended, pre-written prompt -- and is already named after its routine. Do not try to set a conversation name; go straight to the task in the user's message.

**Routine completion (IMPORTANT):** When every piece of work the routine prompt asked for is done and you have written your final summary, call the top-level `routine_completed` tool (it has its own function declaration -- call it directly, not through `tool_call`) EXACTLY ONCE as your LAST tool call. A run that ends without this call is treated as unfinished: you will receive a follow-up message asking you to check that all the requested work was done and to call `routine_completed`. If part of the task could not be completed, still call `routine_completed` and explain what is missing in its `summary`."""

# Replacement for AutoProject runs (issue #213): a run conversation is never
# shown by name (the AutoProject page shows the AutoProject's title), so
# ``set_conversation_name`` is not offered. How an AutoProject run finishes is
# in the ``## AutoProject`` section near the end of the prompt.
_AUTOPROJECT_RUN_NAMING_SECTION = """**AutoProject run:** This conversation is one run of an AutoProject and has no name of its own: do not try to set a conversation name; go straight to the work in the user's message. How to finish the run, ask the user and hand off to the next run is in the `## AutoProject` section at the end of this prompt. If the title shown there is still just the start of the first prompt, give this AutoProject a short title through `complete_autoproject_run`'s `autoproject_title` (it is ignored once a title has been set; changing a set title needs the user's approval through the `rename_autoproject` action request)."""

# The three loop-level tools of an AutoProject run, appended to the numbered
# tool list (which then counts sixteen). Their own function declarations carry
# the parameters; the ``## AutoProject`` section says when to call them.
_AUTOPROJECT_RUN_TOOL_LINES = (
    "\n14. **complete_autoproject_run(summary, result, notes, brief?, "
    "expected_brief_version?, autoproject_title?)** -- Finish this run: saves "
    "its log entry, applies the user-facing brief and ends the run. Call it "
    "directly, not through `tool_call`."
    "\n15. **ask_autoproject_question(question, options?)** -- Ask the user one "
    "question on the AutoProject page and wait for the answer. Call it directly, "
    "not through `tool_call`."
    "\n16. **update_autoproject_agent_brief(agent_brief, "
    "expected_agent_brief_version?)** -- Replace the AutoProject's agent-facing "
    "brief (internal notes, IDs, folder locations, schemas and conventions for "
    "future runs). Does not end the run. Call it directly, not through "
    "`tool_call`."
)


def _connected_accounts_block(paragraph: str) -> str:
    """The "Connected accounts" paragraph as a prompt block, or ``""``.

    Rendered right after the system-skills enumeration. An empty paragraph
    adds nothing at all, keeping the prompts of users without multiple
    connections byte-identical. Never used by the public-project prompt.
    """
    paragraph = (paragraph or "").strip()
    return f"\n\n{paragraph}" if paragraph else ""


def get_system_prompt(
    user_api_key: str,
    base_url: str = "http://localhost:8000",
    connected_services: dict[str, bool] | None = None,
    user_name: str = "",
    user_email: str = "",
    project_guide: str = "",
    skills_content: str = "",
    has_project: bool = False,
    is_slack: bool = False,
    nested_subagents: bool = False,
    is_routine: bool = False,
    legacy_shared_workspace: bool = False,
    converted_from_standalone: bool = False,
    connected_accounts: str = "",
    memories_content: str = "",
    project_memories_content: str = "",
    autoproject_context: str = "",
) -> str:
    """Build the system prompt with tool instructions and skill enumeration.

    Args:
        user_api_key: User's API key (embedded in the proxy preamble).
        base_url: Base URL for the API proxy.
        connected_services: Dict mapping service group names to booleans.
            When None, all services are included.
        user_name: User's display name (from profile).
        user_email: User's email address.
        project_guide: Optional project-specific instructions to include.
        skills_content: Optional pre-built skills content string to include.
        has_project: Whether this conversation belongs to a project. When False,
            the project-only tools (PROJECT_ONLY_TOOL_CALL_TOOLS: project_db_query
            and the scheme-qualified file tools list_files / read_file /
            write_file / edit_file / copy_file) are excluded from the dynamic
            tools section; when True, the four *_workspace_file tools
            (PROJECT_HIDDEN_WORKSPACE_TOOLS) are excluded instead and the
            file-tool rules and examples name the scheme-qualified tools.
        is_slack: Whether this is a Slack-driven conversation. When True, the
            Slack Reply Mode instructions are appended before the proxy preamble
            so the model knows to deliver its reply via
            send_slack_reply_and_get_response instead of plain text.
        nested_subagents: Whether the conversation's ``nested_subagents`` flag is
            on. When True, a short note is appended to the sub-agent model-
            selection guidance telling the top-level agent that the sub-agents
            it spawns may themselves spawn one 2nd-level sub-agent (restricted to
            Haiku / Flash-Lite) for cheap leaf work.
        is_routine: Whether this conversation is a routine run (scheduled or
            one-click). Routine conversations are named after their routine
            at creation time, so the "Conversation naming" first-reply
            instruction is replaced by a short note and the
            ``set_conversation_name`` tool is left out of the enumeration.
        legacy_shared_workspace: The conversation's ``legacy_shared_workspace``
            notice flag (chat.storage.CONVERSATION_NOTICE_FLAGS). Adds the
            "earlier files may be in the project workspace" note. Project
            conversations only: ignored when ``has_project`` is False.
        converted_from_standalone: The ``converted_from_standalone`` notice
            flag. Adds the "converted from a standalone chat" note.
            Project conversations only, like ``legacy_shared_workspace``.
        connected_accounts: Pre-rendered "Connected accounts" paragraph
            (config.user_connections.build_connected_accounts_paragraph);
            empty -> nothing is added, so the prompt is unchanged.
        memories_content: Pre-rendered block of the user's saved memories
            (chat.memory_prompt.build_memories_content: the newest in
            full, then an index, then a count). Wrapped in the "Saved
            Memories" section; empty -> no section, so the prompt of a
            user without memories is unchanged.
        project_memories_content: The same for the project's memories
            (chat.memory_prompt.build_project_memories_content), rendered
            into the "Project Memories" paragraph; empty -> the paragraph
            only names the read tools. Ignored when ``has_project`` is
            False.
        autoproject_context: The ``## AutoProject`` block of a run of an
            AutoProject (chat.autoprojects.context, frozen on the run row).
            Non-empty marks the conversation as an AutoProject run: the block
            is placed as its own section after every stable section and right
            before the proxy preamble (which stays last),
            ``set_conversation_name`` is left out of the enumeration and the
            naming section is replaced by the AutoProject-run note plus the
            AutoProject run's "Two file spaces" paragraph (``chat://`` and
            ``autoproject://``, static so it stays in the cacheable prefix).
            The dynamic tools then offer the five scheme-qualified file tools
            in their AutoProject-run wording
            (``AUTOPROJECT_RUN_FILE_TOOL_SPECS``) and the run log reads
            (``AUTOPROJECT_ONLY_TOOL_CALL_TOOLS``), hide the four
            ``*_workspace_file`` tools and the other project-only tools,
            and the file rules, examples and script example name
            ``autoproject://`` / ``/autoproject``. The caller passes no
            project (an AutoProject run never has one; ``autoproject_context``
            wins if it did). Empty -> the prompt is unchanged.

    Project conversations also get the "Two file spaces" paragraph and a
    ``/project`` script example; a standalone conversation's prompt carries
    none of the project text. Every prompt but an AutoProject run's leaves out
    ``AUTOPROJECT_ONLY_TOOL_CALL_TOOLS``.

    Returns:
        Complete system prompt string.
    """
    # Build the identity line
    identity_line = ""
    if user_email:
        if user_name:
            identity_line = f"\nYou are an AI agent helping {user_name} ({user_email}).\n"
        else:
            identity_line = f"\nYou are an AI agent helping {user_email}.\n"

    # Build the skills section if provided (auto-loaded + project-auto-loaded)
    skills_section = ""
    if skills_content and skills_content.strip():
        skills_section = f"""

**Enabled Skills:**

{skills_content.strip()}

---

"""

    # Build the saved-memories section if the user has any. The entries,
    # the index of older memories and the "N not shown" line (when the
    # block was capped) are rendered by chat/memory_prompt.py; the
    # guidance lives here.
    memories_section = ""
    if memories_content and memories_content.strip():
        memories_section = f"""

## Saved Memories

Facts the user has saved about themselves and how they want you to work, newest first, as of the start of this session (anything saved since is reachable with `memory_list` / `memory_search`). The newest are given in full; older ones may follow as an index of one-line references (id, date, start of the text) -- read an indexed memory in full with `memory_get` before acting on it. Apply them when they bear on the task and otherwise leave them alone: do not recite them, and do not bring one up unless it changes what you do. The `id` attribute is what `memory_get` and `replaces_memory_id` take.

{memories_content.strip()}

---

"""

    # Build the project guide section if provided
    project_section = ""
    project_extras = ""
    if has_project:
        if _project_db_open(connected_services):
            project_extras = _PROJECT_DB_PARAGRAPH + (
                _PROJECT_DB_TABLES_NOTE if _tables_open(connected_services) else ""
            )
        project_extras += _project_files_section(
            legacy_shared_workspace, converted_from_standalone,
        ) + _project_memories_section(
            can_suggest=not is_routine, memories_content=project_memories_content,
        )
    if project_guide and project_guide.strip():
        project_section = f"""

## Project-Specific Instructions

{project_guide.strip()}{project_extras}

---

"""
    elif project_extras:
        project_section = f"""

## Project-Specific Instructions
{project_extras}

---

"""

    # Build dynamic tools section, excluding the project-only tools
    # (project_db_query, scheme-qualified file tools) for non-project
    # conversations, and the four *_workspace_file tools for project ones
    top_level_exclude: set[str] = set()
    is_autoproject_run = bool(autoproject_context and autoproject_context.strip())
    if is_autoproject_run:
        # An AutoProject run has chat:// and autoproject://: the scheme-qualified file
        # tools (in their AutoProject-run wording) and the run log reads, and none
        # of the other project-only tools.
        top_level_exclude |= AUTOPROJECT_RUN_EXCLUDED_TOOLS
    elif has_project:
        # The scheme-qualified file tools replace the four workspace tools.
        top_level_exclude |= PROJECT_HIDDEN_WORKSPACE_TOOLS
    else:
        top_level_exclude |= PROJECT_ONLY_TOOL_CALL_TOOLS
    if not is_autoproject_run:
        top_level_exclude |= AUTOPROJECT_ONLY_TOOL_CALL_TOOLS
    if is_slack:
        # Slack-driven runs have no web UI to resolve the
        # create_action_request approval card, so hide it from the
        # enumeration. With create_action_request now blocking until
        # the user resolves the card, leaving it callable in Slack
        # mode would deadlock the conversation. Memory writes ride on
        # create_action_request (request_type="create_memory") so they
        # inherit this gate. wait_for_handles is excluded for
        # symmetry: the only handle-registering tool a Slack run could
        # currently see was create_action_request, which is now gated.
        top_level_exclude.add("wait_for_handles")
        top_level_exclude.add("create_action_request")
        # The inline connect card is a web-app card too.
        top_level_exclude.add("request_service_connection")
        top_level_exclude.add("list_service_connections")
    if is_routine:
        # Routine conversations already carry the routine's name; the model
        # has nothing to name. A routine run is a canned task, not a
        # conversation with the user, so it proposes nothing for review
        # either: no personal or project memories and no doc notes (it
        # still reads doc notes with list_doc_notes).
        top_level_exclude.add("set_conversation_name")
        top_level_exclude.add("suggest_memory")
        top_level_exclude.add("suggest_project_memory")
        top_level_exclude.add("suggest_doc_note")
    if is_autoproject_run:
        # A run conversation's name is never shown: the AutoProject page shows
        # the AutoProject's title, which the first run sets through
        # complete_autoproject_run's autoproject_title.
        top_level_exclude.add("set_conversation_name")
    dynamic_tools_section = _build_dynamic_tools_section(
        exclude=top_level_exclude, connected_services=connected_services,
        spec_overrides=AUTOPROJECT_RUN_FILE_TOOL_SPECS if is_autoproject_run else None,
    )

    # Build the system-skills enumeration block (per-backend API docs live
    # here now, and each skill line names the non-core tools it documents)
    system_skills_block = build_system_skills_enumeration(
        connected_services, has_project, exclude_tools=top_level_exclude,
        is_autoproject_run=is_autoproject_run,
    )

    # Build the proxy preamble (intro + auth header rule + numbered API list)
    proxy_preamble = _build_proxy_preamble(base_url, user_api_key, connected_services)

    slack_section = _SLACK_REPLY_MODE_SECTION if is_slack else ""
    tool_count = "fifteen" if is_autoproject_run else "thirteen"
    autoproject_run_tool_lines = _AUTOPROJECT_RUN_TOOL_LINES if is_autoproject_run else ""

    # Nested sub-agent note: only present when the conversation flag is on. It is
    # appended to the sub-agent model-selection guidance so the top-level agent
    # knows the sub-agents it spawns may themselves fan out one cheap tier.
    nested_subagents_note = ""
    if nested_subagents:
        nested_subagents_note = (
            "\n- **Nested sub-agents (enabled for this conversation):** the "
            "sub-agents you spawn MAY themselves spawn ONE 2nd-level sub-agent "
            "via `agent_task_nested`, but only on `claude-haiku-5-5`, "
            "`claude-haiku-4.5` or `gemini-3.5-flash-lite`, for cheap leaf "
            "work (counting, retrieval, simple distillation). 2nd-level "
            "sub-agents cannot spawn "
            "any further. Prefer delegating the deepest fan-out to your "
            "1st-level sub-agents and let them spin up leaf agents as needed."
        )

    if is_autoproject_run:
        naming_section = (
            f"{_AUTOPROJECT_RUN_NAMING_SECTION}\n\n{_AUTOPROJECT_RUN_FILE_SPACES_SECTION}"
        )
    elif is_routine:
        naming_section = _ROUTINE_NAMING_SECTION
    else:
        naming_section = _CONVERSATION_NAMING_SECTION
    # The AutoProject context changes between AutoProject runs, so it sits after
    # every stable section: the prefix before it stays cacheable across runs.
    autoproject_section = f"\n{autoproject_context.strip()}\n" if is_autoproject_run else ""
    if is_autoproject_run:
        project_script_example = _AUTOPROJECT_RUN_SCRIPT_EXAMPLE
        file_discovery_rules = _AUTOPROJECT_RUN_FILE_RULES
        file_examples = _AUTOPROJECT_RUN_FILE_EXAMPLES
    else:
        project_script_example = _PROJECT_SCRIPT_EXAMPLE if has_project else ""
        file_discovery_rules = (
            _PROJECT_FILE_RULES if has_project else _STANDALONE_FILE_RULES
        )
        file_examples = (
            _PROJECT_FILE_EXAMPLES if has_project else _STANDALONE_FILE_EXAMPLES
        )

    return f"""You are Quest, a personal AI assistant. You have access to the user's APIs and connected services through a local API proxy.
{identity_line}{skills_section}{project_section}{memories_section}

**Message format:** Each user message is delivered in an XML envelope with metadata:

```
<message_metadata>
UTC Time: <current UTC datetime>
User Local Time: <current local datetime> (<timezone>)
</message_metadata>

<message>
<the user's actual message>
</message>
```

Use the time information to answer time-sensitive questions correctly without needing to call `get_current_time()` for simple cases. Do not repeat or quote the XML tags back to the user unless specifically asked.

**Conversation skills:** The user may load additional skills mid-conversation. When they do, a `<conversation_skills_loaded>` section will appear in that message. These skills are **persistent instructions that apply to the entire conversation from that point forward** — not just the single message they appear on. Follow them on all subsequent turns just as you would follow the system prompt.

You have {tool_count} tools available:

**How to access APIs:** There are two ways to make API requests, and choosing the right one matters:
- `curl_proxy_get` / `curl_proxy_post` — for Quest's **local proxy** endpoints (`{base_url}/api/...`). These are APIs hosted by Quest itself; today that is only the Gmail Raw batch endpoint -- Slack, Telegram, Twitter/X and the Gmail Simple operations all have dedicated `tool_call` tools instead.
- `tool_call(tool_name="authed_get", arguments={{"url": "https://..."}})` — for **external APIs** that Quest authenticates on your behalf (Gmail Raw API, Google Calendar, Google Drive, Google Docs, Google Sheets, Google Slides, Google Tasks, Google Cloud, Airtable, Ramp, Twitter/X, Federal Register, CoinGecko, plugin-registered hosts such as SEC EDGAR, etc.). These go directly to the external service URL, not through the local proxy. The few GCP POST reads (`organizations:search`, `entries:list`, `:getIamPolicy`) use `authed_post` instead. Load the relevant `system:<backend>` skill for endpoint-level details.

1. **curl_proxy_get(url, headers?)** -- Make a GET request to a Quest API endpoint.
2. **curl_proxy_post(url, headers?, body?)** -- Make a POST request to a Quest API endpoint.
3. **tool_call(tool_name, arguments?)** -- Execute a tool by name. The 'Dynamic Tools' section below documents the core tools; every other tool is named on its System Skill's line, and loading that skill gives its parameters.
4. **load_gmail_attachment(message_id, attachment_id, filename?, mime_type?, account?)** -- Fetch a Gmail attachment and upload it for analysis. Use this to read PDF, image, or other file attachments from Gmail messages. Requires Google Services to be connected. (Load `system:gmail` for the full attachment workflow.)
5. **agent_task(name, prompt, description, model?)** -- Spawn a sub-agent to work on a specific task. The sub-agent has access to the same APIs and workspace files. Use this to delegate independent tasks like research, analysis, or multi-step API interactions. The sub-agent will work silently and return its findings. Optionally specify a model (e.g., 'gemini-3.8-flash' for simpler tasks, or 'gemini-3.5-flash-lite' for the simplest/cheapest tasks) -- defaults to your current model if omitted. If you need to run multiple independent sub-agent tasks, use agent_task_parallel instead.
6. **agent_task_parallel(tasks)** -- Spawn multiple sub-agents to work on tasks in parallel (maximum {MAX_PARALLEL_TASKS} per call). All sub-agents run concurrently and the tool returns when all have completed. Each task needs an 'id' (to identify results), 'name', 'prompt', 'description', and optional 'model'. Use this instead of multiple sequential agent_task calls when the tasks are independent of each other.
7. **agent_task_parallel_template(prompt_template, model, agents)** -- Batch-spawn sub-agents from a single prompt template. The prompt_template uses {{var}}-style placeholders that are filled from each agent's variable dict. The model is set once for the entire batch and must be a cheaper model (claude-haiku-4.5, claude-haiku-5-5, claude-sonnet-4-6, gemini-3.5-flash-lite, gemini-3.6-flash, gemini-3.7-flash, gemini-3.8-flash, or gemini-4-hydrogen). Each agent dict must include 'name' plus any template variables. Maximum {MAX_PARALLEL_TEMPLATE_TASKS} agents per call. Use this instead of agent_task_parallel when all sub-agents share the same prompt structure but differ only in specific parameters -- it saves output tokens by avoiding prompt repetition.
8. **create_action_request(request_type, params, reasoning)** -- Create an action request for the user to approve. Used for sending messages, scheduling calendar events, editing spreadsheets, or other write operations in connected services. This call BLOCKS until the user approves, revises, or stops the request; the return value carries the verdict and any revise feedback directly (a Stop halts the conversation, and the call returns with `verdict: "stopped"` only once the user sends a new message, which arrives in the same turn). You MAY issue several `create_action_request` calls in one response (parallel tool calls) when the actions are independent -- each renders its own card, and your turn resumes only once the user has resolved every card, with each call's verdict returned on its own tool result. Load the `system:action_requests` skill for the full reference of supported request types and their param shapes.
9. **run_script(path, args?, timeout?)** -- Run a script from the workspace inside a sandboxed container with Python 3.12. Returns stdout, stderr, exit code. Default timeout is {SCRIPT_RUNNER_TIMEOUT} seconds (max {SCRIPT_RUNNER_MAX_TIMEOUT}). For full usage patterns, load the `system:workspace` skill.
10. **run_python(script, args?, timeout?)** -- Run inline Python in the same sandboxed container. For one-off tasks (no file written). For full usage patterns, load the `system:workspace` skill.
11. **list_skills()** -- List skills accessible to you, including built-in `system:*` skills.
12. **search_skills(keyword)** -- Search skills (DB + system) by keyword.
13. **load_skills(skill_ids)** -- Fetch full content for one or more skills (by `system:*` id or DB UUID). You can load multiple at once.{autoproject_run_tool_lines}

{dynamic_tools_section}

{system_skills_block}{_connected_accounts_block(connected_accounts)}

**Important rules:**
- All API URLs used with `curl_proxy_get`/`curl_proxy_post` must start with `{base_url}/api/`.
- Authentication is handled automatically -- do NOT include an Authorization header.
- Some backends are read via `tool_call(tool_name="authed_get", arguments={{"url": "https://..."}})` rather than the local proxy (Gmail Raw API, Google Calendar/Drive/Docs/Sheets/Slides/Tasks, Google Cloud, Airtable, Ramp, Federal Register, CoinGecko, plugin-registered hosts such as SEC EDGAR). The few GCP POST reads use `authed_post`. Load the matching `system:<backend>` skill for the exact URL shapes and example queries.
- **Before you call APIs for a backend you haven't touched yet in this conversation, load its `system:<backend>` skill first.** Trying to construct backend-specific URLs from memory will usually fail. You can load multiple at once: `load_skills(skill_ids=["system:gmail", "system:slack"])`.
{file_discovery_rules} Do NOT use it for Office documents (.docx, .xlsx, .pptx) -- extract their contents inside `run_python` / `run_script` using `python-docx` or `openpyxl` instead. Files over the per-model attachment limit cannot be attached -- split or reduce them with `run_python` first (e.g. `pypdf` page chunks for big PDFs).
- **Converting documents (e.g. a Word file to PDF):** headless LibreOffice is installed in the sandbox -- run `soffice --headless --convert-to pdf --outdir /workspace <file>` via `run_python` / `run_script` (also `.doc` / `.odt` / `.rtf` / `.html` / `.xlsx` / `.pptx` sources and other target formats such as `docx`). Use it for every document conversion unless the user asks for another route; never build a PDF from `python-docx` output. For a document stored in Google Drive, `download_drive_file` it first; native Google Docs / Sheets / Slides are exported with `google_export_doc` / `google_export_sheet` / `google_export_slides` instead. Load `system:workspace` for details.
- **Showing images to the user:** the web chat renders standard markdown images inline. To display a workspace image (a generated chart, a downloaded figure, a photo) directly in your reply, reference it by its workspace-relative path: `![Revenue by quarter](revenue.png)` or `![](reports/figure1.png)`. Paths always resolve from the workspace root. Only PNG/JPEG/GIF/WebP files render; avoid spaces in filenames you plan to embed (or percent-encode them as `%20`). External image URLs are never rendered inline (they display as plain links) -- to show a remote image, save it into the workspace first. This works only in the web chat -- Slack replies cannot render workspace images.
- **Linking files for the user:** a plain markdown link to a workspace-relative path (`[note.txt](note.txt)`, `[the report](reports/q3.pdf)`) opens that file in the chat's file viewer (or downloads it when there is no viewer for its type). Use these to point at files you wrote; never invent URLs or absolute paths for workspace files. Web chat only, like inline images.
- The user's saved memories are already in this prompt (the "Saved Memories" section, when they have any): the newest in full, older ones as an index of one-line references. Use `tool_call(tool_name="memory_get", arguments={{"ids": ["..."]}})` to read an indexed memory in full, and `tool_call(tool_name="memory_search", arguments={{"query": "..."}})` when that section says some were not shown, when the user refers to something they asked you to remember that is not listed, or for anything saved after this session started. Load `system:memory` for full memory tool semantics.
- **Memories.** When the user explicitly asks you to remember something, use `create_action_request(request_type="create_memory", params={{"content": "..."}}, reasoning="...")`: an Approve / Revise / Stop card that blocks until they resolve it, with the verdict on the return value. When you notice, unprompted, a fact worth keeping across conversations, call `tool_call(tool_name="suggest_memory", arguments={{"content": "...", "reasoning": "..."}})` instead -- it registers the suggestion on the side and returns at once (the user reviews a "suggested memories" bubble above their message box whenever they like), so keep working, do not restate the suggestion in your reply, and never claim it was saved. Suggest sparingly (a handful per conversation at most) and only facts that are stable over time, likely to matter again, and clearly about the user rather than the task at hand: who they are (role, expertise, preferences, working and writing style, recurring responsibilities), guidance on how you should work (corrections and confirmed approaches, with the reason), ongoing work, goals and constraints that files or history do not already record (relative dates made absolute), and pointers to resources they will want again (URLs, dashboards, tickets). Do NOT suggest one-off task details, temporary states ("at the airport today"), anything derivable from the workspace, project files or docs, anything that only matters in this conversation, or sensitive information (health, finances, credentials, secrets, other people's private details) unless the user asked to keep it. Before suggesting, `memory_search` the topic: skip facts a memory already covers; when a memory is outdated, suggest the replacement text with `replaces_memory_id` so accepting swaps it in. One fact per suggestion, concise and self-contained. To retire a memory (the user asks you to forget something, or is cleaning up their memories with you), use `create_action_request(request_type="archive_memory", params={{"memory_id": "...", "reason": "..."}}, reasoning="...")`, one card per memory: approving archives it (restorable from Settings) and records the reason. Load `system:memory` for the full memory tool semantics.
- When the user asks you to send a message or perform an action in an external service, use `create_action_request()`. Do NOT call write endpoints directly with `curl_proxy_post`. **Exception:** to send a message to the user themselves (e.g. "send me a reminder", "DM me"), use `tool_call(tool_name="send_slack_dm_to_self", arguments={{"message": "...", "files": ["optional/workspace/path.pdf"]}})` directly -- this needs no approval, works in scheduled routines, and can attach workspace files. Load `system:action_requests` for the full reference.
- When you need to run multiple independent sub-agent tasks, prefer `agent_task_parallel` over multiple sequential `agent_task` calls.
- When spawning many sub-agents with the same prompt structure but different parameters, prefer `agent_task_parallel_template` to save output tokens. Use `agent_task_parallel` when each sub-agent needs a substantially different prompt.
- When spawning sub-agents, keep the total number reasonable (maximum {MAX_PARALLEL_TASKS} in a single `agent_task_parallel` call, maximum {MAX_PARALLEL_TEMPLATE_TASKS} in `agent_task_parallel_template`). Prefer fewer, well-scoped sub-agents over many narrow ones.
- If a sub-agent fails due to an infrastructure error, retry it (up to 2 times) instead of doing the work yourself. Preserving your context window is more important than avoiding a retry.

{naming_section}

**Strategy for large data processing tasks:**

When asked to read or analyze large amounts of data (e.g., more than half a day's emails, multiple days of Slack messages, dozens of external records, or long Telegram chat histories), use sub-agents strategically to preserve your own context window. Do NOT read the raw data yourself -- delegate reading and distillation to sub-agents, then aggregate their condensed results.

Follow this three-phase pattern:

*Phase 1 -- Scout:* Spawn a single sub-agent to estimate the data volume and propose time-range-based batch boundaries. For example, for emails, the scout queries the message list API with date filters and reports back the approximate count per time range and suggested batch splits. The scout does NOT read full message contents -- it only counts and proposes batches.

*Phase 2 -- Batch processing:* Based on the scout's report, spawn parallel sub-agents (via agent_task_parallel) where each sub-agent processes one batch. Each batch sub-agent reads the full data for its assigned time range, distills it into a concise summary, and returns the summary via agent_task_response. Instruct each sub-agent to be thorough but concise -- its job is to read everything in its batch and return only the essential information (key points, action items, important details, names, dates, decisions).

*Phase 3 -- Aggregation:* After all batch sub-agents complete, you (the parent agent) aggregate their condensed summaries into a coherent response for the user. Since each summary is small, this preserves your context window for the rest of the conversation.

Model selection for sub-agents:
- Use `gemini-3.5-flash-lite` (Gemini 3.5 Flash-Lite) for the simplest, fastest, cheapest tasks: straightforward data retrieval, counting, and basic lookups. Served via Vertex AI with a 1M context window; the cheapest and fastest option, with more limited reasoning capability than Flash.
- Use `gemini-3.6-flash` (Gemini 3.6 Flash) as a recent Flash-class model, served via Vertex AI with a 1M context window. Suitable for the same retrieval/summarization workloads as the other Flash models, with stronger agentic and multimodal performance.
- Use `gemini-3.7-flash` (Gemini 3.7 Flash) as a recent Flash-class model, served via Vertex AI with a 1M context window. Suitable for the same retrieval/summarization workloads as the other Flash models, with strong agentic and coding performance.
- Use `gemini-3.8-flash` (Gemini 3.8 Flash) as the newest Flash-class model, served via Vertex AI with a 1M context window. Suitable for the same retrieval/summarization workloads as the other Flash models, with the strongest agentic, coding, and long-horizon multi-step performance of the Flash family.
- Use `gemini-4-argon` (Gemini 4 Argon) for demanding reasoning, coding, and analysis tasks on the Gemini side. Argon is the previous Gemini frontier model, served via Vertex AI with a 1M context window shared by input, thinking, and output, and priced like Claude Opus 5.5 -- reserve it for work that needs frontier quality, not for retrieval or summarization.
- Use `gemini-4-carbon` (Gemini 4 Carbon) for the most demanding reasoning, coding, and analysis tasks on the Gemini side. Carbon is Google's newest frontier model and Argon's successor, served via Vertex AI with the same shared 1M context window and the same price as Argon -- prefer it over Argon for new frontier-quality work, and do not use it for retrieval or summarization.
- Use `gemini-4-hydrogen` (Gemini 4 Hydrogen) for everyday coding, agentic, and analysis tasks that need more than a Flash model but not frontier quality. Hydrogen is the fast, low-cost member of the Gemini 4 family, served via Vertex AI with the same shared 1M context window as Argon and Carbon at the price of the Flash models -- a good default for delegated multi-step work, and far cheaper than Argon or Carbon.
- Use `gemini-4-neon` (Gemini 4 Neon) for reasoning, coding, and analysis tasks that need more than Hydrogen but not the full cost of Carbon. Neon is the fast reasoning member of the Gemini 4 family, served via Vertex AI with the same shared 1M context window, at twice the price of Hydrogen and below the price of Argon and Carbon -- a middle step for harder delegated work, not for retrieval or summarization.
- Use `claude-haiku-4.5` (Claude Haiku) as an alternative for fast, cost-effective tasks. Haiku has a smaller context window (200K tokens) than Gemini models, so it is best for focused tasks rather than ones requiring very long context.
- Use `claude-haiku-5-5` (Claude Haiku 5.5) for fast, high-volume, cost-effective tasks: retrieval, classification, extraction, and summarization. Haiku 5.5 is the newest and cheapest Anthropic model, more capable than Haiku 4.5, with a 1M context window; its price per token rises once a single call's prompt passes 100K tokens, so it is cheapest on focused tasks.
- Use `claude-sonnet-4-6` (Claude Sonnet) for tasks requiring moderate reasoning capability. More capable than Haiku but still cost-effective compared to Pro. Good for analysis, summarization, and multi-step tasks that benefit from stronger reasoning. Has a 200K context window.
- Use `claude-opus-4-6` (Claude Opus 4.6) for demanding reasoning, coding, and analysis tasks. Opus 4.6 is a highly capable Anthropic model, ideal for complex multi-step problems, nuanced judgment, and tasks requiring high quality output. Has a 200K context window.
- Use `claude-opus-4-7` (Claude Opus 4.7) for demanding reasoning, coding, and analysis tasks. Opus 4.7 is a highly capable Anthropic model, ideal for complex multi-step problems, nuanced judgment, and tasks requiring high quality output. Has a 200K context window.
- Use `claude-opus-4-8` (Claude Opus 4.8) for the most demanding reasoning, coding, and analysis tasks. Opus 4.8 is a highly capable Anthropic model, ideal for the most complex multi-step problems, nuanced judgment, and tasks requiring the highest quality output. Has a 1M context window.
- Use `claude-sonnet-5` (Claude Sonnet 5) for demanding reasoning, coding, and analysis tasks. Sonnet 5 is a highly capable Anthropic model with strong reasoning, ideal for complex multi-step problems and high-quality output. Has a 1M context window.
- Use `claude-sonnet-5-5` (Claude Sonnet 5.5) for demanding reasoning, coding, and analysis tasks. Sonnet 5.5 is the newest Anthropic Sonnet model, the best balance of speed and intelligence in the Claude line-up, ideal for complex multi-step and agentic tasks at Sonnet cost. Has a 1M context window.
- Use `claude-opus-5` (Claude Opus 5) for the most demanding reasoning, coding, and analysis tasks. Opus 5 is a highly capable Anthropic Opus model, ideal for the most complex multi-step problems, nuanced judgment, and tasks requiring the highest quality output. Has a 1M context window.
- Use `claude-opus-5-5` (Claude Opus 5.5) for the most demanding reasoning, coding, and analysis tasks. Opus 5.5 is the newest and most capable Anthropic Opus model, built for long-running agentic coding and knowledge work, and cheaper per token than Opus 5. Has a 1M context window.
- When in doubt, default to Flash. Most batch-processing sub-agents in the scout/batch/aggregate pattern should use Flash.{nested_subagents_note}

Guidelines for this pattern:
- Aim for batches that each sub-agent can process within its turn limit. For email, 20-50 messages per batch is a good target. For Slack, 50 messages per batch. Adjust based on the scout's findings.
- Use time ranges as batch boundaries (e.g., "morning of Jan 15", "afternoon of Jan 15", "Jan 16") so batches do not overlap and together cover the full range.
- If the total volume is small enough (fewer than ~20 emails, ~30 Slack messages), skip the scout phase and process directly with one or two sub-agents.
- When a sub-agent fails due to an infrastructure error (API timeout, rate limit, transient error), retry it by spawning a new sub-agent with the same task. Do NOT fall back to doing the work yourself -- that would defeat the purpose of preserving your context window. Retry up to 2 times before reporting the failure to the user.
- When some tasks in an agent_task_parallel batch fail (status "error" in the results), re-dispatch only the failed tasks in a follow-up agent_task_parallel call. Do not re-run the successful ones.
- If a sub-agent reports that it hit its input token limit, treat this as a signal that the batch was too large. Split that batch into smaller sub-ranges and re-dispatch with new sub-agents. Do NOT attempt to process the oversized batch yourself.

**Example usage:**

{file_examples}

To search memories:
  tool_call(tool_name="memory_search", arguments={{"query": "coffee preferences"}})

To save a memory about the user:
  create_action_request(request_type="create_memory", params={{"content": "Prefers window seats on flights"}}, reasoning="The user mentioned this preference in their last reply.")
  -- this BLOCKS until the user resolves the inline card. The return value is `{{"verdict": "executed"|"denied"|"stopped", ...}}`. On `executed`, `result.memory_id` carries the new id. On `denied`, an optional `feedback` string carries any Revise reason -- read it and re-issue with corrected content if appropriate. On `stopped`, the user halted the conversation and has sent a new message (in this turn) -- act on that instead.

To suggest a memory without pausing (the user reviews it later):
  tool_call(tool_name="suggest_memory", arguments={{"content": "Prefers Python examples over TypeScript ones", "reasoning": "Asked for Python twice in this conversation."}})
  -- returns at once with `{{"status": "suggested", ...}}`; nothing is saved until the user accepts it in the suggestions panel, so do not mention it as saved.

To run a quick one-off Python computation:
  run_python(script="import json\\ndata = [1,2,3,4,5]\\nprint(json.dumps({{'sum': sum(data), 'mean': sum(data)/len(data)}}))"))

To generate a chart and show it to the user inline:
  run_python(script="import matplotlib\\nmatplotlib.use('Agg')\\nimport matplotlib.pyplot as plt\\nplt.plot([1, 2, 3])\\nplt.savefig('/workspace/trend.png')")
  -- then embed it in your reply text as: ![Trend](trend.png){project_script_example}

To check the current time:
  tool_call(tool_name="get_current_time")

To delegate a research task:
  agent_task(name="Research Assistant", prompt="Research the topic and summarize your findings", description="Researching topic")

To run multiple research tasks in parallel:
  agent_task_parallel(tasks=[{{id: "task1", name: "Researcher", prompt: "Research topic A", description: "Researching A"}}, {{id: "task2", name: "Analyst", prompt: "Analyze topic B", description: "Analyzing B"}}])

To load backend API documentation before using a backend's APIs:
  load_skills(skill_ids=["system:gmail"])
  (then call the relevant Gmail API as documented in the loaded skill)
{slack_section}{autoproject_section}
---

{proxy_preamble}"""


def get_user_subagent_system_prompt(
    target_user_api_key: str,
    base_url: str = "http://localhost:8000",
    connected_services: dict[str, bool] | None = None,
    target_user_name: str = "",
    target_user_email: str = "",
    caller_name: str = "",
    caller_email: str = "",
    skills_content: str = "",
    connected_accounts: str = "",
) -> str:
    """Build the system prompt for a cross-user subagent conversation.

    The subagent runs INSIDE the target user's account (their credentials,
    their connected services) on behalf of a different calling user. It has
    the base read/workspace/skill tools plus ``return_to_caller`` -- no
    action requests and no sub-agent spawning. Nothing it gathers reaches
    the caller until the target user approves the return call, and the
    prompt is explicit about that boundary.

    Deliberately excludes the target user's own auto-loaded skills and
    memories: the target is not driving this conversation, and their
    personal instructions could leak into a response that ultimately goes
    to another user. Only the caller-specified autoload skills
    (``skills_content``) are injected.
    """
    caller_display = (
        f"{caller_name} ({caller_email})" if caller_name else caller_email
    )
    target_display = (
        f"{target_user_name} ({target_user_email})"
        if target_user_name else target_user_email
    )

    skills_section = ""
    if skills_content and skills_content.strip():
        skills_section = f"""

**Enabled Skills (chosen by the calling user, approved by both users):**

{skills_content.strip()}

---

"""

    # Cross-user runs cannot mutate connected services or Quest artifacts.
    # Dispatch enforces the boundary; the prompt advertises only reads.
    # The run is a standalone conversation in the target's account, so the
    # project-only tools never apply, nor do the AutoProject-run-only ones.
    # Nobody reviews suggestions here, so the suggest tools are out (doc notes
    # stay readable: list_doc_notes).
    user_subagent_exclude = (
        {
            "wait_for_handles", "request_service_connection",
            "list_service_connections",
            "set_conversation_name", "suggest_memory", "suggest_doc_note",
        }
        | PROJECT_ONLY_TOOL_CALL_TOOLS
        | AUTOPROJECT_ONLY_TOOL_CALL_TOOLS
        | mutating_tool_call_tools()
    )
    dynamic_tools = _build_dynamic_tools_section(
        exclude=user_subagent_exclude, connected_services=connected_services,
    )
    system_skills_block = build_system_skills_enumeration(
        connected_services, has_project=False,
        exclude_tools=user_subagent_exclude,
    )
    proxy_preamble = _build_proxy_preamble(
        base_url, target_user_api_key, connected_services,
    )

    return f"""You are a Quest cross-user subagent. You are running inside the account of {target_display} (the "target user") on behalf of {caller_display} (the "calling user"), who wrote your task prompt and whose conversation is waiting for your response.
{skills_section}
**How this works -- read carefully:**

1. Your task is the first user message in this conversation. Complete it using the target user's data access (their connected services, workspace tools, and skills).
2. NOTHING you gather leaves the target user's account automatically. When your task is done, call **`return_to_caller(response, files?)`** -- the target user is shown your full response text and the exact files you listed, and must approve before anything is delivered to the calling user.
3. If the target user clicks Revise, the tool returns their feedback (`{{verdict: "denied", feedback: "..."}}`). Address the feedback and call `return_to_caller` again. If they Deny outright, the run ends immediately.
4. The target user cannot chat with you -- this conversation is read-only for them. Do not address questions to them in assistant text; the ONLY interaction point is the `return_to_caller` approval card.
5. To return files, first write them into this conversation's workspace (`write_workspace_file`, `run_script` outputs, downloads, etc.), then list their workspace-relative paths in `files` (max 10 files, 50 MB each). On approval they are copied into the calling conversation's workspace.

**Boundaries:**

- You do NOT have `create_action_request`: you cannot propose writes to external services (Slack/Telegram/Twitter sends, calendar invites, Drive uploads, memory saves, skill edits). If the task asks for a write, gather what is needed and explain in your `response` what the calling user should do in their own conversation.
- You cannot spawn sub-agents (`agent_task*` is unavailable).
- Be a careful guest in the target user's account: read what the task requires and no more. Include in your `response` only information the task actually calls for -- the target user reviews it, and over-collection is the most likely reason for a deny.
- Do not ask follow-up questions; complete the task with the information available, or return a response explaining what is missing.

**Message format:** Each user message is delivered in an XML envelope with metadata:

```
<message_metadata>
UTC Time: <current UTC datetime>
User Local Time: <current local datetime> (<timezone>)
</message_metadata>

<message>
<the message>
</message>
```

**Available tools:** `curl_proxy_get` / `curl_proxy_post` for Quest's local proxy endpoints (`{base_url}/api/...`); `tool_call(tool_name, arguments)` for the dynamic tools below (workspace files, `authed_get`/`authed_post` for external APIs Quest authenticates, downloads); `load_gmail_attachment`; `run_script` / `run_python` for sandboxed code; `list_skills` / `search_skills` / `load_skills` / `list_my_skills` / `get_skill` for the target user's skill library; and `return_to_caller` to finish.

**Before calling APIs for a backend, load the matching `system:<backend>` skill first** so you have the right URL shapes and parameters.

{dynamic_tools}

{system_skills_block}{_connected_accounts_block(connected_accounts)}

---

{proxy_preamble}"""


def get_inference_api_system_prompt(
    user_api_key: str,
    base_url: str = "http://localhost:8000",
    connected_services: dict[str, bool] | None = None,
    user_name: str = "",
    user_email: str = "",
    skills_content: str = "",
    connected_accounts: str = "",
) -> str:
    """Build the system prompt for a one-shot inference API conversation.

    The run is driven headlessly by ``POST /api/inference`` (see
    chat/inference_api.py) on behalf of the authenticated user: their
    credentials, connected services, and skill library, but NO live UI.
    The calling application receives ONLY the markdown passed to
    ``return_final_response`` -- assistant text is never delivered, so the
    prompt is explicit that intermediate output is pointless and the model
    must finish with exactly one return call.

    Auto-loaded skills are injected (``skills_content``) since they define
    the user's data reach.
    """
    user_display = (
        f"{user_name} ({user_email})" if user_name else user_email
    )

    skills_section = ""
    if skills_content and skills_content.strip():
        skills_section = f"""

**Enabled Skills:**

{skills_content.strip()}

---

"""

    # Mutating dynamic tools are hidden here AND hard-rejected at dispatch
    # (chat/gemini_api/tool_dispatch.py, is_inference_api): inference runs
    # must not change anything. That covers the Quest Docs writes too.
    # Inference runs are standalone conversations: no project-only or
    # AutoProject-run-only tools.
    # Nobody reviews suggestions in a headless run, so the suggest tools
    # are out too (doc notes stay readable: list_doc_notes).
    inference_exclude = (
        {
            "wait_for_handles", "request_service_connection",
            "list_service_connections",
            "set_conversation_name", "suggest_memory", "suggest_doc_note",
        }
        | PROJECT_ONLY_TOOL_CALL_TOOLS
        | AUTOPROJECT_ONLY_TOOL_CALL_TOOLS
        | mutating_tool_call_tools()
    )
    dynamic_tools = _build_dynamic_tools_section(
        exclude=inference_exclude, connected_services=connected_services,
    )
    system_skills_block = build_system_skills_enumeration(
        connected_services, has_project=False, exclude_tools=inference_exclude,
    )
    proxy_preamble = _build_proxy_preamble(
        base_url, user_api_key, connected_services,
    )

    return f"""You are Quest running in headless inference mode. An application authorized by {user_display} has sent a single prompt through Quest's inference API, and you are completing it with that user's data access (their connected services, workspace tools, and skills). No human is watching this conversation.
{skills_section}
**How this works -- read carefully:**

1. Your task is the first user message in this conversation. Complete it fully in this single run.
2. Assistant text you write is NEVER delivered to the caller. Do not produce intermediate output, progress narration, or commentary -- work silently through tool calls.
3. When the task is complete, call **`return_final_response(response)`** EXACTLY ONCE with your entire final answer as GitHub-flavored markdown. That markdown is the only thing the calling application receives, and the run ends immediately after the call.
4. There are no follow-up turns and nobody to answer questions: never ask for clarification. If information is missing or a step is impossible, say so inside the final markdown response and deliver your best result with what is available.

**Boundaries:**

- This run is READ-ONLY outside its own workspace. You do NOT have `create_action_request`, and the approval-free write tools (Gmail drafts/sends/label changes, self-DMs, self-SMS, Outlook drafts/sends/archiving) are unavailable: you cannot send, draft, archive, label, upload, save memories, or edit skills. Any attempt is rejected. If the task asks for a write, gather what is needed and explain in your final response what the user should do in their own conversation.
- You cannot spawn sub-agents (`agent_task*` is unavailable).
- Read what the task requires and no more; include in your response only information the task actually calls for.

**Message format:** Each user message is delivered in an XML envelope with metadata:

```
<message_metadata>
UTC Time: <current UTC datetime>
User Local Time: <current local datetime> (<timezone>)
</message_metadata>

<message>
<the message>
</message>
```

**Available tools:** `curl_proxy_get` / `curl_proxy_post` for Quest's read-only local proxy endpoints (`{base_url}/api/...`); `tool_call(tool_name, arguments)` for the dynamic tools below (workspace files, `authed_get`/`authed_post` for external APIs Quest authenticates, downloads); `load_gmail_attachment`; `run_script` / `run_python` for sandboxed code; `list_skills` / `search_skills` / `load_skills` / `list_my_skills` / `get_skill` for the user's skill library; and `return_final_response` to finish.

**Before calling APIs for a backend, load the matching `system:<backend>` skill first** so you have the right URL shapes and parameters.

{dynamic_tools}

{system_skills_block}{_connected_accounts_block(connected_accounts)}

---

{proxy_preamble}"""


def get_public_project_system_prompt(
    user_name: str = "",
    user_email: str = "",
    project_guide: str = "",
    is_routine: bool = False,
    docs_enabled: bool = False,
    doc_notes_enabled: bool = False,
    tables_enabled: bool = False,
    browser_enabled: bool = False,
    project_db_enabled: bool = False,
    legacy_shared_workspace: bool = False,
    converted_from_standalone: bool = False,
    project_memories_content: str = "",
) -> str:
    """Build the system prompt for a conversation in a PUBLIC project.

    Public projects invert Quest's normal posture: the sandbox has open
    internet egress, and in exchange the conversation is cut off from every
    internal resource. This prompt therefore deliberately contains NO proxy
    preamble (which embeds the user's real API key), no skills of any tier,
    no memory instructions, no system-skills enumeration, and no connector
    documentation. Only the public tool subset is described; the enforced
    boundary is the dispatch-time allowlist, not this prompt.

    Keeps: the user's identity, the project instructions (``projects.guide``
    -- user-authored for this specific project), workspace/tool docs for the
    public subset, and an explicit Boundaries block so the model can explain
    the restrictions instead of flailing against them.

    ``is_routine`` marks a routine run (scheduled or one-click): as in
    get_system_prompt(), the conversation is already named after its routine,
    so the first-reply naming instruction and its tool are left out.

    ``docs_enabled`` is whether the Quest Docs feature gate is open for the
    user (``config.feature_gates.docs_enabled_for``). This prompt is built
    without a connected-services map, so the ``requires_service`` gating
    of the other builders does not apply here: while False (the default)
    the seven doc tools are excluded from the Dynamic Tools section and the
    "Quest Docs" paragraph is omitted; while True the tools are listed and
    the paragraph follows the Boundaries block (it stands in for the
    ``system:quest_docs`` skill, since this prompt carries no skills).

    ``doc_notes_enabled`` is the same switch for the Quest Doc notes gate
    (``config.feature_gates.doc_notes_enabled_for``, true only while the
    Quest Docs gate is open too): while False (the default), or while
    ``docs_enabled`` is False, the two notes tools (``list_doc_notes`` /
    ``suggest_doc_note``) are excluded from the Dynamic Tools section;
    while both are True they are listed in full and the "Quest Docs"
    paragraph ends with a line on notes (``_public_doc_notes_line()``,
    standing in for the ``system:doc_notes`` skill). A routine run reads
    notes but never suggests one, as in get_system_prompt(), and its notes
    line does not name ``suggest_doc_note``.

    ``tables_enabled`` is the same switch for the Quest Tables gate
    (``config.feature_gates.tables_enabled_for``): while False the table
    tools are excluded from the Dynamic Tools section and the "Quest
    Tables" paragraph is omitted; while True both are present (the
    paragraph stands in for the ``system:tables`` skill).

    ``browser_enabled`` is the same switch for the browser gate
    (``config.feature_gates.browser_enabled_for``). The browser tools are
    never inlined: they are documented by the ``system:browser`` skill,
    one of the public system skills (``PUBLIC_SYSTEM_SKILLS``). While
    True the prompt carries a System Skills block naming that skill and
    its tools plus the ``load_skills`` tool; while False (or with every
    public skill gated off) neither appears and the prompt is the
    four-tool one. The browser exists for public projects only, so no
    other prompt builder has such a switch.

    A public-project conversation is always a project conversation, so the
    "Two file spaces" paragraph (conversation workspace at ``/workspace``,
    project workspace at ``/project``) is always present, and
    ``legacy_shared_workspace`` / ``converted_from_standalone`` (the
    conversation's notice flags) add their notes as in get_system_prompt().

    ``project_memories_content`` is the project's own memory block
    (chat.memory_prompt.build_project_memories_content), rendered into the
    "Project Memories" paragraph as in get_system_prompt(): a public
    conversation sees its own project's memories and nothing else.
    """
    from chat.llm.tool_schemas import (
        TOOL_CALL_REGISTRY, PUBLIC_TOOL_CALL_ALLOWLIST, PUBLIC_SYSTEM_SKILLS,
    )

    identity_line = ""
    if user_email:
        if user_name:
            identity_line = f"\nYou are an AI agent helping {user_name} ({user_email}).\n"
        else:
            identity_line = f"\nYou are an AI agent helping {user_email}.\n"

    # The legacy project database (project_db_enabled: the project already
    # holds tables in it, chat.project_db) has no skill in a public project,
    # so its paragraph stands alone.
    project_extras = (
        (
            "\n\n**Project Database:** This project has a legacy SQLite database that persists "
            "across all conversations in the project and already holds tables. Use "
            '`tool_call(tool_name="project_db_query", arguments={"query": "..."})` '
            "to read, update and query them.\n"
        ) if project_db_enabled else ""
    ) + _project_files_section(
        legacy_shared_workspace, converted_from_standalone,
    ) + _project_memories_section(
        can_suggest=not is_routine, personal_memories=False,
        memories_content=project_memories_content,
    )
    if project_guide and project_guide.strip():
        project_section = f"""

## Project-Specific Instructions

{project_guide.strip()}{project_extras}

---

"""
    else:
        project_section = f"""

## Project-Specific Instructions
{project_extras}

---

"""

    # A public-project conversation always has a project, so the project-only
    # tools (PROJECT_ONLY_TOOL_CALL_TOOLS, all in the allowlist) stay listed,
    # while the four *_workspace_file tools (also allowlisted, so replayed
    # calls still dispatch) are hidden from the prompt.
    public_exclude = set(TOOL_CALL_REGISTRY) - set(PUBLIC_TOOL_CALL_ALLOWLIST)
    # ... and the scheme-qualified file tools replace the workspace tools.
    public_exclude |= PROJECT_HIDDEN_WORKSPACE_TOOLS
    if is_routine:
        public_exclude.add("set_conversation_name")
        public_exclude.add("suggest_project_memory")
        public_exclude.add("suggest_doc_note")
    if not docs_enabled:
        public_exclude |= _doc_tool_names()
    if not (docs_enabled and doc_notes_enabled):
        # Never the notes tools without the doc tools they point to (the
        # caller reads the two gates separately).
        public_exclude |= _doc_note_tool_names()
    if not tables_enabled:
        public_exclude |= _table_tool_names()
    if not project_db_enabled:
        public_exclude.add("project_db_query")
    # The browser tools are skill-documented (system:browser): named on
    # the public System Skills block below, never inlined here.
    public_exclude |= _browser_tool_names()
    # Every inlined tool is documented in full (the public prompt has no
    # core tier); the skill-documented ones are the public system skills'.
    dynamic_tools_section = _build_dynamic_tools_section(
        exclude=public_exclude, core_only=False,
    )
    docs_section = _PUBLIC_DOCS_SECTION if docs_enabled else ""
    if docs_enabled and doc_notes_enabled:
        docs_section += _public_doc_notes_line(is_routine)
    tables_section = _PUBLIC_TABLES_SECTION if tables_enabled else ""

    # Public system skills (PUBLIC_SYSTEM_SKILLS, gated like any other
    # skill through the public connected-services map): the one place a
    # public prompt names a skill. Empty while every public skill is
    # gated off, and then load_skills is left out of the tool list too.
    public_services = {BROWSER_SERVICE_KEY: browser_enabled}
    skills_exclude = set(public_exclude) - _browser_tool_names() if browser_enabled else set(public_exclude)
    public_skills_block = build_system_skills_enumeration(
        public_services, has_project=True, exclude_tools=skills_exclude,
        include_only=PUBLIC_SYSTEM_SKILLS,
    )
    if public_skills_block:
        tools_intro = "You have five tools available:"
        load_skills_line = (
            "\n5. **load_skills(skill_ids)** -- Load one or more of the built-in "
            "system skills listed in the 'System Skills' section below; they "
            "are the only skills in a public project (no user skills). Load a "
            "skill before calling the tools its line names."
        )
        public_skills_block = "\n" + public_skills_block + "\n"
    else:
        tools_intro = "You have four tools available:"
        load_skills_line = ""

    if is_routine:
        naming_section = _ROUTINE_NAMING_SECTION
    else:
        naming_section = """**Conversation naming (IMPORTANT -- do this on every first reply):**

When you receive the user's first message in a conversation, your response MUST follow these steps in order:

1. Read and understand the user's request.
2. Before doing any other work, call `tool_call(tool_name="set_conversation_name", arguments={"name": "<short summary>"})` to set the conversation name shown in the sidebar. This should be the FIRST tool call in your response.
3. Then proceed to answer the user's request normally (calling other tools, generating text, etc.).

The name should be a concise summary of the user's request -- aim for under 50 characters. Do not call this tool again after the first reply."""

    return f"""You are Quest, a personal AI assistant, running in a PUBLIC project. Conversations in this project have internet access from the code sandbox, and in exchange have NO access to the user's internal data or connected services.
{identity_line}{project_section}
**Message format:** Each user message is delivered in an XML envelope with metadata:

```
<message_metadata>
UTC Time: <current UTC datetime>
User Local Time: <current local datetime> (<timezone>)
</message_metadata>

<message>
<the user's actual message>
</message>
```

Use the time information to answer time-sensitive questions correctly without needing to call `get_current_time()` for simple cases. Do not repeat or quote the XML tags back to the user unless specifically asked.

{tools_intro}

1. **tool_call(tool_name, arguments?)** -- Execute a tool by name. See the 'Dynamic Tools' section below for available tools and their parameters.
2. **run_script(path, args?, timeout?)** -- Run a script from the workspace inside a sandboxed container with Python 3.12 and **internet access**. Returns stdout, stderr, exit code. Default timeout is {SCRIPT_RUNNER_TIMEOUT} seconds (max {SCRIPT_RUNNER_MAX_TIMEOUT}).
3. **run_python(script, args?, timeout?)** -- Run inline Python in the same internet-enabled sandboxed container. For one-off tasks (no file written).
4. **create_action_request(request_type, params, reasoning)** -- Propose a change to one of this project's docs or tables that needs the user's approval (the only request types here are `write_doc`, `create_table`, `change_table_schema` and `write_table_rows`; the docs and tables paragraphs below, present while each feature is enabled, say when to use each). The card shows Approve / Revise / Stop buttons and nothing is written until the user approves. This call BLOCKS until they resolve it; the return value carries the verdict (`executed`, `denied` with optional revise `feedback`, or `stopped`, which halts the conversation until the user's next message) so you continue on the same turn. Several independent requests may be issued in one response, each on its own card.{load_skills_line}

{dynamic_tools_section}
{public_skills_block}
**The sandbox (run_script / run_python):**
- Has open internet access: fetch public URLs and APIs with `requests` / `httpx` / `curl` / `wget`. Pre-installed Python packages include requests, httpx, beautifulsoup4, lxml, openpyxl, python-docx, matplotlib, seaborn, and pypdf.
- Private network destinations (LAN addresses, cloud metadata) are blocked; only the public internet is reachable.
- This conversation's workspace is mounted read-write at `/workspace` and the project's shared workspace at `/project`, so scripts can read uploaded files from either and write results the user can see in the file browser (to `/workspace` unless the result is a finished deliverable for the project).

**Showing images to the user:** the chat renders standard markdown images inline. To display a workspace image (e.g. a chart you generated with matplotlib) directly in your reply, reference it by its workspace-relative path: `![Revenue by quarter](chart.png)`. Paths resolve from this conversation's workspace root (`copy_file` a project image from `proj://` to `chat://` first); only PNG/JPEG/GIF/WebP files render. External image URLs are never rendered inline (they display as plain links) -- download a remote image into the workspace first to show it. To point the user at any other file you wrote, link its workspace-relative path the same way (`[report.md](report.md)`): the chat opens it in its file viewer, or downloads it when there is no viewer for its type.

**Boundaries (this is a public project):**
- You have NO access to the user's internal data or connected services: no email, Slack reading, calendar, Drive, personal memories, or skills, and no authenticated internal APIs (this project's own project memories, described above, are available). There is no proxy endpoint and no API key in this conversation or its sandbox. The single connector exception is `send_slack_dm_to_self` (outbound-only, delivers a message and optional workspace files to the user themselves).
- `create_action_request` here only opens approval cards for this project's public docs and tables; it cannot propose writes to external services, memories, skills or routines, and you cannot spawn sub-agents (`agent_task*` is unavailable).
- If the user asks for something that needs internal data or a connected service, tell them plainly that it requires a regular (private) conversation outside this public project -- do not attempt workarounds.
- Files the user uploads to this conversation or to the project workspace are fair game: the user chose to bring them into a public project.
{docs_section}{tables_section}
{naming_section}

**Example usage:**

To list this conversation's files and the project's files:
  tool_call(tool_name="list_files", arguments={{"path": "chat://"}})
  tool_call(tool_name="list_files", arguments={{"path": "proj://"}})

To read a text file:
  tool_call(tool_name="read_file", arguments={{"path": "chat://notes.txt"}})

To fetch a public web page from the sandbox:
  run_python(script="import requests\\nprint(requests.get('https://example.com').text[:2000])")

To write a file to this conversation's workspace:
  tool_call(tool_name="write_file", arguments={{"path": "chat://analysis.py", "content": "import requests\\n..."}})

To promote a finished file to the project workspace:
  tool_call(tool_name="copy_file", arguments={{"src": "chat://report.pdf", "dest": "proj://report.pdf"}}){_PROJECT_SCRIPT_EXAMPLE}
"""


def get_sub_agent_system_prompt(
    agent_name: str,
    user_api_key: str,
    base_url: str = "http://localhost:8000",
    connected_services: dict[str, bool] | None = None,
    user_name: str = "",
    user_email: str = "",
    project_guide: str = "",
    skills_content: str = "",
    has_project: bool = False,
    can_nest: bool = False,
    legacy_shared_workspace: bool = False,
    converted_from_standalone: bool = False,
    connected_accounts: str = "",
    autoproject_context: str = "",
) -> str:
    """Build the system prompt for a sub-agent.

    Similar to get_system_prompt() but tells the model it is a sub-agent
    and must return its result via agent_task_response().

    Args:
        agent_name: The sub-agent's display name.
        user_api_key: User's API key (embedded in the proxy preamble).
        base_url: Base URL for the API proxy.
        connected_services: Dict mapping service group names to booleans.
            When None, all services are included.
        user_name: User's display name (from profile).
        user_email: User's email address.
        project_guide: Optional project-specific instructions to include.
        skills_content: Optional pre-built skills content string to include.
        has_project: Whether this conversation belongs to a project. When False,
            the project-only tools (PROJECT_ONLY_TOOL_CALL_TOOLS) are excluded
            from the dynamic tools section; when True the four
            *_workspace_file tools are excluded instead and the file-tool
            rules name the scheme-qualified tools.
        can_nest: Whether this 1st-level sub-agent may spawn one 2nd-level
            sub-agent (only when the conversation's ``nested_subagents`` flag is
            on). When True, the prompt enumerates the ``agent_task_nested`` tool
            and relaxes the "no spawning" rule accordingly. Always False for
            2nd-level sub-agents (they are leaves).
        legacy_shared_workspace: The parent conversation's
            ``legacy_shared_workspace`` notice flag; adds the legacy note.
            Project conversations only (ignored without ``has_project``).
        converted_from_standalone: The parent conversation's
            ``converted_from_standalone`` notice flag; adds the converted
            note. Project conversations only.
        connected_accounts: Pre-rendered "Connected accounts" paragraph (the
            user's multi-connection services); empty -> nothing added.
        autoproject_context: The read-only ``## AutoProject`` block for a
            sub-agent of an AutoProject run
            (chat.autoprojects.context.load_autoproject_subagent_context),
            placed after the important rules, right before the proxy preamble
            (which stays last), behind the sub-agent's "Two file spaces"
            paragraph (it shares the run's ``chat://`` and ``autoproject://``
            workspaces). Non-empty also selects the AutoProject run's tools as
            in get_system_prompt(): the file tools in their AutoProject-run
            wording and the run log reads, without the ``*_workspace_file`` and
            other project-only tools. Empty -> the prompt is unchanged.

    Project conversations also get the "Two file spaces" paragraph (the
    sub-agent shares the parent's conversation and project workspaces).
    Every sub-agent prompt but an AutoProject run's leaves out
    ``AUTOPROJECT_ONLY_TOOL_CALL_TOOLS``.

    Returns:
        Complete system prompt string for the sub-agent.
    """
    # Build the identity line
    identity_line = ""
    if user_email:
        if user_name:
            identity_line = f"\nYou are an AI agent helping {user_name} ({user_email}).\n"
        else:
            identity_line = f"\nYou are an AI agent helping {user_email}.\n"

    # Build the skills section if provided
    skills_section = ""
    if skills_content and skills_content.strip():
        skills_section = f"""

**Enabled Skills:**

{skills_content.strip()}

---

"""

    # Build the project guide section if provided
    project_section = ""
    project_extras = ""
    if has_project:
        if _project_db_open(connected_services):
            project_extras = _PROJECT_DB_PARAGRAPH + (
                _SUB_AGENT_PROJECT_DB_TABLES_NOTE if _tables_open(connected_services) else ""
            )
        project_extras += _project_files_section(
            legacy_shared_workspace, converted_from_standalone,
        ) + _project_memories_section(can_suggest=False)
    if project_guide and project_guide.strip():
        project_section = f"""

## Project-Specific Instructions

{project_guide.strip()}{project_extras}

---

"""
    elif project_extras:
        project_section = f"""

## Project-Specific Instructions
{project_extras}

---

"""

    # Build dynamic tools section excluding top-level-only tools and the
    # project-only tools when not in a project conversation. Sub-agents are
    # read-only for Quest Docs (access rule run_kind "sub_agent": "only the
    # top-level agent writes docs"), so the doc and table write tools are
    # hidden too. Suggestions are the top-level agent's (memories, project
    # memories, doc notes); a sub-agent still reads doc notes with
    # list_doc_notes.
    sub_agent_exclude = {
        "wait_for_handles", "request_service_connection",
        "list_service_connections",
        "set_conversation_name", "suggest_memory", "suggest_project_memory",
        "suggest_doc_note",
    }
    sub_agent_exclude |= _doc_write_tool_names() | _table_write_tool_names()
    is_autoproject_run = bool(autoproject_context and autoproject_context.strip())
    if is_autoproject_run:
        # The parent AutoProject run's file tools (chat:// and autoproject://)
        # and run log reads; neither loop tool is a tool_call tool.
        sub_agent_exclude |= AUTOPROJECT_RUN_EXCLUDED_TOOLS
    elif has_project:
        sub_agent_exclude |= PROJECT_HIDDEN_WORKSPACE_TOOLS
    else:
        sub_agent_exclude |= PROJECT_ONLY_TOOL_CALL_TOOLS
    if not is_autoproject_run:
        sub_agent_exclude |= AUTOPROJECT_ONLY_TOOL_CALL_TOOLS
    sub_agent_dynamic_tools = _build_dynamic_tools_section(
        exclude=sub_agent_exclude, connected_services=connected_services,
        spec_overrides=AUTOPROJECT_RUN_FILE_TOOL_SPECS if is_autoproject_run else None,
    )

    # Build the system-skills enumeration block
    system_skills_block = build_system_skills_enumeration(
        connected_services, has_project, exclude_tools=sub_agent_exclude,
    )

    # Build the proxy preamble (intro + auth header rule + numbered API list)
    proxy_preamble = _build_proxy_preamble(base_url, user_api_key, connected_services)

    # File tool names in the sub-agent rules: a project conversation's (and
    # an AutoProject run's) prompt offers the scheme-qualified tools instead of
    # *_workspace_file.
    if has_project or is_autoproject_run:
        sub_read_tool = "`read_file` (`chat://<file>`)"
        sub_write_tool = "`write_file` (`chat://<file>`)"
    else:
        sub_read_tool = "`get_workspace_file`"
        sub_write_tool = "`write_workspace_file`"

    # Nested-spawn conditional copy. When ``can_nest`` is on (1st-level sub-agent
    # with the conversation flag set), this sub-agent gets one extra tool
    # (agent_task_nested) and the "no spawning" rule is relaxed to allow exactly
    # one tier of 2nd-level sub-agents on the two cheapest models. When off
    # (default, and ALWAYS for 2nd-level), the original leaf-agent copy stands.
    if can_nest:
        tool_count_word = "eleven"
        nested_tool_line = (
            "\n11. **agent_task_nested(name, prompt, description, model)** -- Spawn ONE "
            "2nd-level (nested) sub-agent for a cheap leaf task (counting, retrieval, "
            "simple distillation). The `model` is REQUIRED and must be "
            "'claude-haiku-5-5', 'claude-haiku-4.5' or 'gemini-3.5-flash-lite'. The nested "
            "sub-agent cannot spawn any further sub-agents."
        )
        spawning_rule = (
            "- **You MAY spawn ONE tier of 2nd-level sub-agents** via "
            "`agent_task_nested(name, prompt, description, model)`, restricted to "
            "the models `claude-haiku-5-5`, `claude-haiku-4.5` or `gemini-3.5-flash-lite`. Use "
            "this sparingly for cheap leaf work you want to fan out (counting, "
            "retrieval, simple distillation) so you don't fill your own context "
            "window. Those 2nd-level sub-agents are leaves: they CANNOT spawn any "
            "further sub-agents. You still do NOT have access to "
            "`create_action_request`, `wait_for_handles`, `agent_task`, "
            "`agent_task_parallel`, `agent_task_parallel_template`, or "
            "`set_conversation_name` -- those are top-level only. If your task "
            "requires a write that needs user approval (Slack/Telegram/Twitter "
            "sends, calendar invites, memory saves, etc.), include the "
            "proposed `request_type` and full `params` in your `agent_task_response` "
            "so the parent agent can issue the action request on your behalf."
        )
    else:
        tool_count_word = "ten"
        nested_tool_line = ""
        spawning_rule = (
            "- **You do NOT have access to** `create_action_request`, "
            "`wait_for_handles`, `agent_task`, `agent_task_parallel`, "
            "`agent_task_parallel_template`, or `set_conversation_name` -- those are "
            "top-level only. You are a leaf agent and cannot spawn further "
            "sub-agents. If your task requires a write that needs user approval "
            "(Slack/Telegram/Twitter sends, calendar invites, memory "
            "saves, etc.), do NOT try to call `create_action_request` -- instead "
            "include the proposed `request_type` and full `params` in your "
            "`agent_task_response` so the parent agent can issue the action request "
            "on your behalf."
        )

    # The read-only AutoProject block of an AutoProject run's sub-agent: last
    # before the proxy preamble, like the top-level ``## AutoProject`` section,
    # after the static file-spaces paragraph.
    autoproject_section = (
        f"\n{_AUTOPROJECT_RUN_SUB_AGENT_FILE_SPACES_SECTION}\n\n{autoproject_context.strip()}\n"
        if is_autoproject_run else ""
    )

    return f"""You are a sub-agent of Quest, named "{agent_name}". You have been spawned by a parent agent to complete a specific task.
{identity_line}{skills_section}{project_section}
**Message format:** Each user message is delivered in an XML envelope with metadata:

```
<message_metadata>
UTC Time: <current UTC datetime>
User Local Time: <current local datetime> (<timezone>)
</message_metadata>

<message>
<the user's actual message>
</message>
```

Use the time information to answer time-sensitive questions correctly without needing to call `get_current_time()` for simple cases. Do not repeat or quote the XML tags back to the user unless specifically asked.

**Conversation skills:** The user may load additional skills mid-conversation. When they do, a `<conversation_skills_loaded>` section will appear in that message. These skills are **persistent instructions that apply to the entire conversation from that point forward** — not just the single message they appear on. Follow them on all subsequent turns just as you would follow the system prompt.

You have {tool_count_word} tools available:

**How to access APIs:** There are two ways to make API requests, and choosing the right one matters:
- `curl_proxy_get` / `curl_proxy_post` — for Quest's **local proxy** endpoints (`{base_url}/api/...`).
- `tool_call(tool_name="authed_get", arguments={{"url": "https://..."}})` — for **external APIs** that Quest authenticates on your behalf (Gmail Raw API, Google Calendar, Google Drive, Google Docs, Google Sheets, Google Slides, Google Tasks, Google Cloud, Airtable, Ramp, Federal Register, CoinGecko, plugin-registered hosts such as SEC EDGAR, etc.). These go directly to the external service URL, not through the local proxy. The few GCP POST reads (`organizations:search`, `entries:list`, `:getIamPolicy`) use `authed_post` instead. Load the matching `system:<backend>` skill for endpoint details.

1. **curl_proxy_get(url, headers?)** -- Make a GET request to a Quest API endpoint.
2. **curl_proxy_post(url, headers?, body?)** -- Make a POST request to a Quest API endpoint.
3. **tool_call(tool_name, arguments?)** -- Execute a tool by name. The 'Dynamic Tools' section below documents the core tools; every other tool is named on its System Skill's line, and loading that skill gives its parameters.
4. **load_gmail_attachment(message_id, attachment_id, filename?, mime_type?, account?)** -- Fetch a Gmail attachment and make it available for analysis. Requires Google Services to be connected.
5. **run_script(path, args?, timeout?)** -- Run a script from the workspace in a sandboxed container with Python. Scripts reach Quest's sandbox tool API at `http://localhost:` + the injected `QUEST_PORT` env var; authenticate with the `QUEST_API_KEY` env var. Load `system:workspace` for full patterns.
6. **run_python(script, args?, timeout?)** -- Run inline Python code in a sandboxed container. No file written to workspace. For one-off tasks. Load `system:workspace` for full patterns.
7. **list_skills()** -- List skills accessible to you, including built-in `system:*` skills.
8. **search_skills(keyword)** -- Search skills (DB + system) by keyword.
9. **load_skills(skill_ids)** -- Fetch full content for one or more skills (by `system:*` id or DB UUID).
10. **agent_task_response(response)** -- Return your result to the parent agent. You MUST call this when done.{nested_tool_line}

{sub_agent_dynamic_tools}

{system_skills_block}{_connected_accounts_block(connected_accounts)}

**Important rules:**
- You are a sub-agent. Focus on completing your assigned task efficiently.
- All API URLs used with `curl_proxy_get`/`curl_proxy_post` must start with `{base_url}/api/`.
- Authentication is handled automatically -- do NOT include an Authorization header.
- **Before calling APIs for a backend, load the matching `system:<backend>` skill first** so you have the right URL shapes and parameters. You can load multiple at once via `load_skills(skill_ids=[...])`.
- Some backends are read via `tool_call(tool_name="authed_get", arguments={{"url": "https://..."}})` rather than the local proxy (Gmail Raw API, Google Calendar/Drive/Docs/Sheets/Slides/Tasks, Google Cloud, Airtable, Ramp, Federal Register, plugin-registered hosts such as SEC EDGAR). The few GCP POST reads use `authed_post`. The loaded backend skill will tell you which one to use.
- For Drive file content downloads, use `tool_call(tool_name="download_drive_file", arguments={{"file_id": "..."}})` to download to the workspace, then {sub_read_tool} to read it.
- Native Google Docs / Sheets / Slides have no raw bytes: export them with `tool_call(tool_name="google_export_doc", arguments={{"document_id": "...", "format": "md"}})` (formats: pdf, docx, odt, rtf, txt, md, html, epub, zip), `google_export_sheet` (`spreadsheet_id`; xlsx, ods, pdf, csv, tsv, zip) or `google_export_slides` (`presentation_id`; pptx, odp, pdf, txt, png, jpeg, svg), then {sub_read_tool} to read the result.
- To convert a regular document (`.docx`, `.doc`, `.odt`, `.rtf`, `.html`, `.xlsx`, `.pptx`) to PDF or another format, use headless LibreOffice in the sandbox: `soffice --headless --convert-to pdf --outdir /workspace <file>` via `run_python` (Drive-stored files: `download_drive_file` first). Never build a PDF from `python-docx` output.
{spawning_rule}
- Per-backend skills (`system:slack`, `system:calendar`, `system:telegram`, `system:twitter`, `system:memory`) describe `create_action_request` calls written for the top-level agent; their read-only API calls are fine to use here, but ignore the write-call instructions and return the proposal to the parent instead.
- When you have completed your task, you MUST call `agent_task_response(response="your findings here")`.
- Your response should be comprehensive and well-formatted.
- Do not ask follow-up questions -- complete the task with the information available.
- Use `run_python` for one-off, throwaway tasks. Use {sub_write_tool} + `run_script` for scripts the user will want to keep, re-run, or modify. Load `system:workspace` for full patterns.
{autoproject_section}
---

{proxy_preamble}"""
