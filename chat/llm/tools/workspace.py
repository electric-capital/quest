"""Workspace file tools, scheme-qualified file tools, clock, conversation naming, and legacy project DB."""

import copy

from chat.llm.base import ToolSpec
from chat.llm.tool_registry import ToolDefinition
from chat.project_db import PROJECT_DB_SERVICE_KEY


_LIST_FILES_SPEC: ToolSpec = {
    "name": "list_files",
    "description": (
        "List the files in one of this conversation's two file spaces: "
        "'chat://' is this conversation's own workspace (mounted at /workspace "
        "in scripts), 'proj://' is the project workspace shared by every "
        "conversation of the project (mounted at /project). Pass 'chat://' or "
        "'proj://' for the whole space, or a directory such as "
        "'proj://reports' for that subtree only. Returns an object "
        "{file_count, files} with each file's path, size and modification "
        "time; the paths are relative to the space root (listing "
        "'proj://reports' returns 'reports/q3.md'), so prefix them with the "
        "scheme ('proj://reports/q3.md') to pass them to the other file "
        "tools. Use this to discover files before reading them."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Scheme-qualified directory: 'chat://' or 'proj://' for a whole space, or e.g. 'chat://data', 'proj://reports'. The scheme is required.",
            },
            "intent_message": {
                "type": "string",
                "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'List project files'.",
            },
        },
        "required": ["path"],
    },
}

_READ_FILE_SPEC: ToolSpec = {
    "name": "read_file",
    "description": (
        "Retrieve a file from this conversation's workspace ('chat://...') or "
        "the project workspace ('proj://...'). For small text files (under "
        "100KB), returns the file contents directly. For large or binary "
        "files, makes the file available for you to analyze directly in this "
        "response. Very large files (over the per-model attachment limit) "
        "cannot be attached and return an error suggesting how to split or "
        "reduce them with run_python first (the spaces are at /workspace and "
        "/project there). Do not use it for Office documents (.docx/.xlsx/"
        ".pptx): extract them with run_python. Use list_files first to see "
        "available files."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Scheme-qualified file path, e.g. 'chat://report.pdf', 'proj://data/input.csv'. Use paths from list_files.",
            },
            "intent_message": {
                "type": "string",
                "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Read the CSV file'.",
            },
        },
        "required": ["path"],
    },
}

_WRITE_FILE_SPEC: ToolSpec = {
    "name": "write_file",
    "description": (
        "Write or create a text file in this conversation's workspace "
        "('chat://...') or the project workspace ('proj://...'). Drafts, "
        "intermediate data, scripts and scratch output go to 'chat://'; write "
        "to 'proj://' only for finished deliverables that later conversations "
        "in this project should find, or when the user asks. Overwrites an "
        "existing file; parent directories are created automatically. Maximum "
        "file size is 1MB. To promote an existing file (including binary "
        "files) from 'chat://' to 'proj://', use copy_file instead."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Scheme-qualified file path, e.g. 'chat://src/main.py', 'proj://reports/q3.md'. Parent directories are created automatically.",
            },
            "content": {
                "type": "string",
                "description": "The full file content to write.",
            },
            "intent_message": {
                "type": "string",
                "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Save analysis results'.",
            },
        },
        "required": ["path", "content"],
    },
}

_EDIT_FILE_SPEC: ToolSpec = {
    "name": "edit_file",
    "description": (
        "Perform an exact string replacement in a text file in this "
        "conversation's workspace ('chat://...') or the project workspace "
        "('proj://...'). old_string must match the file contents exactly "
        "(including whitespace and indentation) and must appear exactly once "
        "in the file unless replace_all is true. You must have read the file "
        "with read_file (or written it with write_file) earlier in this "
        "conversation before editing it -- a read in another conversation of "
        "the project does not count; for a chat:// file, a "
        "get_workspace_file / write_workspace_file read counts too. Prefer "
        "this over rewriting the whole "
        "file with write_file when making small changes. Text files only."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Scheme-qualified file path, e.g. 'chat://report.md', 'proj://notes/plan.md'. The file must already exist.",
            },
            "old_string": {
                "type": "string",
                "description": "The exact text to replace. Must match the file contents exactly, including whitespace and indentation.",
            },
            "new_string": {
                "type": "string",
                "description": "The replacement text. Must differ from old_string. May be empty to delete the matched text.",
            },
            "replace_all": {
                "type": "boolean",
                "description": "Replace every occurrence of old_string instead of requiring a unique match. Defaults to false.",
            },
            "intent_message": {
                "type": "string",
                "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Fix typo in report'.",
            },
        },
        "required": ["path", "old_string", "new_string"],
    },
}

_COPY_FILE_SPEC: ToolSpec = {
    "name": "copy_file",
    "description": (
        "Copy a file or directory between or within this conversation's "
        "workspace ('chat://...') and the project workspace ('proj://...'). "
        "Use 'chat://' -> 'proj://' to promote finished deliverables that "
        "later conversations should find (or when the user asks), and "
        "'proj://' -> 'chat://' to bring a project file into this "
        "conversation: attachments, inline images, run_script and every "
        "other tool that takes a plain file path read this conversation's "
        "workspace only. Parent directories are created. An existing "
        "destination is an error (destination_exists, nothing written) "
        "unless overwrite is true; with overwrite a file replaces a file and "
        "a directory merges entry by entry. A destination equal to the "
        "source, inside it, or containing it is refused "
        "(invalid_destination). A symlink "
        "or special file named as the source is refused (not_a_regular_file). "
        "When copying a directory, symlinks, special files and (unless "
        "include_hidden is true) hidden dot-prefixed entries are skipped and "
        "counted in the result's 'skipped'. This conversation's "
        "'.responses/', '.subagent_responses/' and 'pasted/' (chat://) "
        "cannot be copied to proj://."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "src": {
                "type": "string",
                "description": "Scheme-qualified source (a file or a directory), e.g. 'chat://out/report.pdf' or 'proj://data'. Use paths from list_files.",
            },
            "dest": {
                "type": "string",
                "description": "Scheme-qualified destination path, e.g. 'proj://reports/report.pdf' or 'chat://data'. Required; give the full destination path, not just a directory to copy into.",
            },
            "overwrite": {
                "type": "boolean",
                "description": "Replace an existing destination file (directories merge entry by entry). Defaults to false.",
            },
            "include_hidden": {
                "type": "boolean",
                "description": "When copying a directory, also copy hidden (dot-prefixed) entries. Defaults to false.",
            },
            "intent_message": {
                "type": "string",
                "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Share report with project'.",
            },
        },
        "required": ["src", "dest"],
    },
}


def _build_autoproject_file_specs(base_specs: dict[str, ToolSpec]) -> dict[str, ToolSpec]:
    """AutoProject-run wording of the five scheme-qualified file tools.

    Same names, parameters and handlers as the registry entries; only the
    descriptions say ``chat://`` (the run's own workspace) and
    ``autoproject://`` (the AutoProject workspace shared by every run of the
    AutoProject) instead of ``chat://`` and ``proj://``. The registry entries stay
    as they are, so project prompts are unchanged.
    """
    specs = {name: copy.deepcopy(base_specs[name]) for name in base_specs}
    texts = {
        "list_files": (
            "List the files in one of this run's two file spaces: "
            "'chat://' is this run's own workspace (mounted at /workspace "
            "in scripts), 'autoproject://' is the AutoProject workspace shared by every "
            "run of this AutoProject (mounted at /autoproject). Pass 'chat://' or "
            "'autoproject://' for the whole space, or a directory such as "
            "'autoproject://reports' for that subtree only. Returns an object "
            "{file_count, files} with each file's path, size and modification "
            "time; the paths are relative to the space root (listing "
            "'autoproject://reports' returns 'reports/q3.md'), so prefix them with the "
            "scheme ('autoproject://reports/q3.md') to pass them to the other file "
            "tools. Use this to discover files before reading them.",
            {
                "path": (
                    "Scheme-qualified directory: 'chat://' or 'autoproject://' for a "
                    "whole space, or e.g. 'chat://data', 'autoproject://reports'. "
                    "The scheme is required."
                ),
            },
        ),
        "read_file": (
            "Retrieve a file from this run's workspace ('chat://...') or "
            "the AutoProject workspace ('autoproject://...'). For small text files (under "
            "100KB), returns the file contents directly. For large or binary "
            "files, makes the file available for you to analyze directly in this "
            "response. Very large files (over the per-model attachment limit) "
            "cannot be attached and return an error suggesting how to split or "
            "reduce them with run_python first (the spaces are at /workspace and "
            "/autoproject there). Do not use it for Office documents (.docx/.xlsx/"
            ".pptx): extract them with run_python. Use list_files first to see "
            "available files.",
            {
                "path": (
                    "Scheme-qualified file path, e.g. 'chat://report.pdf', "
                    "'autoproject://data/input.csv'. Use paths from list_files."
                ),
            },
        ),
        "write_file": (
            "Write or create a text file in this run's workspace "
            "('chat://...') or the AutoProject workspace ('autoproject://...'). Drafts, "
            "intermediate data, scripts and scratch output go to 'chat://'; "
            "write to 'autoproject://' only for durable files that later runs of "
            "this AutoProject should find, or when the user asks. Overwrites an "
            "existing file; parent directories are created automatically. "
            "Maximum file size is 1MB. To promote an existing file (including "
            "binary files) from 'chat://' to 'autoproject://', use copy_file instead.",
            {
                "path": (
                    "Scheme-qualified file path, e.g. 'chat://src/main.py', "
                    "'autoproject://reports/q3.md'. Parent directories are created "
                    "automatically."
                ),
            },
        ),
        "edit_file": (
            "Perform an exact string replacement in a text file in this "
            "run's workspace ('chat://...') or the AutoProject workspace "
            "('autoproject://...'). old_string must match the file contents exactly "
            "(including whitespace and indentation) and must appear exactly once "
            "in the file unless replace_all is true. You must have read the file "
            "with read_file (or written it with write_file) earlier in this "
            "run before editing it -- a read in an earlier run does "
            "not count. Prefer this over rewriting "
            "the whole file with write_file when making small changes. Text "
            "files only.",
            {
                "path": (
                    "Scheme-qualified file path, e.g. 'chat://report.md', "
                    "'autoproject://notes/plan.md'. The file must already exist."
                ),
            },
        ),
        "copy_file": (
            "Copy a file or directory between or within this run's "
            "workspace ('chat://...') and the AutoProject workspace ('autoproject://...'). "
            "Use 'chat://' -> 'autoproject://' to promote durable files that later "
            "runs of this AutoProject should find (or when the user asks), "
            "and 'autoproject://' -> 'chat://' to bring an AutoProject file into this "
            "run: attachments, inline images, run_script and every other tool "
            "that takes a plain file path read this run's workspace only. "
            "Parent directories are created. An existing destination is an "
            "error (destination_exists, nothing written) unless overwrite is "
            "true; with overwrite a file replaces a file and a directory "
            "merges entry by entry. A destination equal to the source, inside "
            "it, or containing it is refused (invalid_destination). A symlink "
            "or special file named as the source is refused (not_a_regular_file). "
            "When copying a directory, symlinks, special files and (unless "
            "include_hidden is true) hidden dot-prefixed entries are skipped and "
            "counted in the result's 'skipped'. This run's "
            "'.responses/', '.subagent_responses/' and 'pasted/' (chat://) "
            "cannot be copied to autoproject://.",
            {
                "src": (
                    "Scheme-qualified source (a file or a directory), e.g. "
                    "'chat://out/report.pdf' or 'autoproject://data'. Use paths "
                    "from list_files."
                ),
                "dest": (
                    "Scheme-qualified destination path, e.g. "
                    "'autoproject://reports/report.pdf' or 'chat://data'. Required; "
                    "give the full destination path, not just a directory to copy "
                    "into."
                ),
                "intent_message": (
                    "A brief, user-friendly summary of your intent (max 50 "
                    "characters). Example: 'Save report to the AutoProject'."
                ),
            },
        ),
    }
    for name, (description, params) in texts.items():
        spec = specs[name]
        spec["description"] = description
        for pname, pdesc in params.items():
            spec["parameters"]["properties"][pname]["description"] = pdesc
    return specs


_AUTOPROJECT_FILE_SPECS: dict[str, ToolSpec] = _build_autoproject_file_specs({
    "list_files": _LIST_FILES_SPEC,
    "read_file": _READ_FILE_SPEC,
    "write_file": _WRITE_FILE_SPEC,
    "edit_file": _EDIT_FILE_SPEC,
    "copy_file": _COPY_FILE_SPEC,
})

WORKSPACE_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="get_current_time",
        spec={
            "name": "get_current_time",
            "description": (
                "Get the current date and time. Returns both UTC/Unix time and "
                "the time in the user's local timezone. Use this when the user "
                "asks about the current time, date, or when you need to reason "
                "about time-sensitive information (e.g., 'emails from today', "
                "'schedule for tomorrow')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent for checking the time (max 50 characters). Example: 'Check current time'.",
                    },
                },
                "required": [],
            },
        },
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_get_current_time",
        core=True,
        public_allowed=True,
    ),
    ToolDefinition(
        name="list_workspace_files",
        spec={
            "name": "list_workspace_files",
            "description": (
                "List all files in this conversation's workspace. "
                "Returns a JSON array of relative file paths with sizes. "
                "The workspace contains files uploaded by the user and files produced "
                "earlier in this conversation. "
                "Use this to discover what files are available before reading them."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'List uploaded files'.",
                    },
                },
                "required": [],
            },
        },
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_list_workspace_files",
        core=True,
        scope="standalone_workspace",
        public_allowed=True,
    ),
    ToolDefinition(
        name="get_workspace_file",
        spec={
            "name": "get_workspace_file",
            "description": (
                "Retrieve a file from this conversation's workspace. "
                "For small text files (under 100KB), returns the file contents directly. "
                "For large or binary files, makes the file available for you to analyze "
                "directly in this response. "
                "Very large files (over the per-model attachment limit) cannot be "
                "attached and return an error suggesting how to split or reduce them "
                "with run_python first. "
                "Use list_workspace_files first to see available files."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative file path within the workspace (e.g. 'report.pdf', 'data/input.csv'). Use paths from list_workspace_files.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Read the CSV file'.",
                    },
                },
                "required": ["path"],
            },
        },
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_get_workspace_file",
        core=True,
        scope="standalone_workspace",
        public_allowed=True,
    ),
    ToolDefinition(
        name="write_workspace_file",
        spec={
            "name": "write_workspace_file",
            "description": (
                "Write or create a file in this conversation's workspace. "
                "If the file already exists, it will be overwritten. "
                "Parent directories are created automatically. "
                "Use this to save code, text, reports, data files, or any other "
                "text-based output that the user might want to download or reference later. "
                "Maximum file size is 1MB."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative file path within the workspace (e.g. 'output.txt', 'src/main.py', 'data/results.csv'). Parent directories are created automatically.",
                    },
                    "content": {
                        "type": "string",
                        "description": "The full file content to write.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Write Python script', 'Save analysis results'.",
                    },
                },
                "required": ["path", "content"],
            },
        },
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_write_workspace_file",
        core=True,
        scope="standalone_workspace",
        public_allowed=True,
    ),
    ToolDefinition(
        name="edit_workspace_file",
        spec={
            "name": "edit_workspace_file",
            "description": (
                "Perform an exact string replacement in a text file in this "
                "conversation's workspace. old_string must match the file contents "
                "exactly (including whitespace and indentation) and must appear "
                "exactly once in the file unless replace_all is true. "
                "You must have read the file with get_workspace_file (or written "
                "it with write_workspace_file) earlier in this conversation before "
                "editing it. Prefer this over rewriting the whole file with "
                "write_workspace_file when making small changes. Text files only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative file path within the workspace (e.g. 'report.md', 'src/main.py'). The file must already exist.",
                    },
                    "old_string": {
                        "type": "string",
                        "description": "The exact text to replace. Must match the file contents exactly, including whitespace and indentation.",
                    },
                    "new_string": {
                        "type": "string",
                        "description": "The replacement text. Must differ from old_string. May be empty to delete the matched text.",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace every occurrence of old_string instead of requiring a unique match. Defaults to false.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Fix typo in report'.",
                    },
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_edit_workspace_file",
        core=True,
        scope="standalone_workspace",
        public_allowed=True,
    ),
)

PROJECT_WORKSPACE_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="set_conversation_name",
        spec={
            "name": "set_conversation_name",
            "description": (
                "Set the conversation's display name shown in the sidebar navigation. "
                "This sets a custom name for the current conversation. The name will "
                "only be set if no custom name has been set yet (either by the user or "
                "by a previous call). Call this after the user's first message to "
                "summarize their request concisely."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "A short summary of the conversation topic (max 100 characters). "
                            "This will be displayed as the conversation title in the sidebar. "
                            "Keep it concise and descriptive. Examples: 'Bitcoin price analysis', "
                            "'Email draft for Alice', 'Project planning for Q2'."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Name this conversation'."
                        ),
                    },
                },
                "required": ["name"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_set_conversation_name",
        core=True,
        capability="conversation_naming",
        public_allowed=True,
    ),
    ToolDefinition(
        name="project_db_query",
        spec={
            "name": "project_db_query",
            "description": (
                "Execute a SQL query against the project's legacy SQLite database. "
                "This database is private to the project and persists across all conversations "
                "in the project. Use it to read, update and query the tables already stored "
                "there (SELECT, INSERT, UPDATE, DELETE); keep new structured records in Quest "
                "Tables instead. Only available in project conversations whose database "
                "already holds tables. "
                "Only one SQL statement per call is supported; make multiple calls for multiple "
                "statements."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "The SQL query to execute. Supports any valid SQLite SQL "
                            "(CREATE TABLE, INSERT, UPDATE, DELETE, SELECT, etc.). "
                            "One statement per call."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Create tasks table'."
                        ),
                    },
                },
                "required": ["query"],
            },
        },
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_project_db_query",
        skill="system:project_db",
        requires_service=PROJECT_DB_SERVICE_KEY,
        scope="project_only",
        public_allowed=True,
    ),
    ToolDefinition(
        name="list_files",
        spec=_LIST_FILES_SPEC,
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_list_files",
        core=True,
        scope="scheme_file",
        public_allowed=True,
        autoproject_spec=_AUTOPROJECT_FILE_SPECS["list_files"],
    ),
    ToolDefinition(
        name="read_file",
        spec=_READ_FILE_SPEC,
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_read_file",
        core=True,
        scope="scheme_file",
        public_allowed=True,
        autoproject_spec=_AUTOPROJECT_FILE_SPECS["read_file"],
    ),
    ToolDefinition(
        name="write_file",
        spec=_WRITE_FILE_SPEC,
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_write_file",
        core=True,
        scope="scheme_file",
        public_allowed=True,
        autoproject_spec=_AUTOPROJECT_FILE_SPECS["write_file"],
    ),
    ToolDefinition(
        name="edit_file",
        spec=_EDIT_FILE_SPEC,
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_edit_file",
        core=True,
        scope="scheme_file",
        public_allowed=True,
        autoproject_spec=_AUTOPROJECT_FILE_SPECS["edit_file"],
    ),
    ToolDefinition(
        name="copy_file",
        spec=_COPY_FILE_SPEC,
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_copy_file",
        core=True,
        scope="scheme_file",
        public_allowed=True,
        autoproject_spec=_AUTOPROJECT_FILE_SPECS["copy_file"],
    ),
)
